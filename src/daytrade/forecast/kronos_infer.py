"""Real Kronos (shiyu-coder/Kronos) inference for Stock Direction Web.

Phase B: optional live path. Prefer mini/small on CPU. Timeouts and load
failures return NO_FORECAST — never silent fake probabilities. Callers should
fall back to heuristic and keep the badge honest (HEURISTIC / NO_FORECAST).
"""

from __future__ import annotations

import logging
import math
import os
import sys
import threading
import atexit
import weakref
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeout
from concurrent.futures.thread import _threads_queues, _worker
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger("daytrade.forecast.kronos")

# Defaults tuned for CPU-friendly mini; override via env.
_DEFAULT_MODEL = "NeoQuasar/Kronos-mini"
_DEFAULT_TOKENIZER = "NeoQuasar/Kronos-Tokenizer-2k"
_MODEL_TOKENIZER = {
    "NeoQuasar/Kronos-mini": "NeoQuasar/Kronos-Tokenizer-2k",
    "NeoQuasar/Kronos-small": "NeoQuasar/Kronos-Tokenizer-base",
    "NeoQuasar/Kronos-base": "NeoQuasar/Kronos-Tokenizer-base",
}

# Client-safe error codes only — never put str(exc) / paths / HF blobs in API JSON.
_PUBLIC_ERROR_DETAIL = {
    "disabled": "KRONOS_ENABLED=false",
    "forecast_timeout": "Kronos timed out",
    "model_busy": "Kronos busy",
    "model_unavailable": "Kronos model unavailable",
    "model_load_failed": "Kronos model unavailable",
    "inference_error": "Kronos inference error",
    "empty_result": "Kronos returned no result",
    "invalid_input": "Invalid OHLCV for Kronos",
}


@dataclass
class KronosInferResult:
    status: str  # KRONOS | NO_FORECAST
    source: str
    p10: float
    p50: float
    p90: float
    prob_up: float
    prob_down: float
    prob_neutral: float
    usable_as_live_gate: bool
    model_id: str
    detail: str = ""
    error: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


_predictor_lock = threading.Lock()
# Serialize model forwards when max concurrent > 1.
_infer_lock = threading.Lock()
_predictor: Any = None
_predictor_model_id: str | None = None
# Sticky failure is a *public code* only (never raw exception text / paths).
_load_error: str | None = None

_runtime_lock = threading.Lock()
_job_slots: threading.Semaphore | None = None
_pool: ThreadPoolExecutor | None = None


class _DaemonThreadPoolExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor with daemon workers.

    Stdlib pool threads are non-daemon and are joined at interpreter shutdown,
    so a Kronos forward that overran `KRONOS_TIMEOUT_SEC` would block process
    exit / restarts. Daemon workers let the process leave; overrun jobs are
    abandoned on kill / hard exit (see README).
    """

    def _adjust_thread_count(self) -> None:  # noqa: PLR0915 — mirror stdlib
        if self._idle_semaphore.acquire(timeout=0):
            return

        def weakref_cb(_, q=self._work_queue):
            q.put(None)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = "%s_%d" % (self._thread_name_prefix or self, num_threads)
            t = threading.Thread(
                name=thread_name,
                target=_worker,
                args=(
                    weakref.ref(self, weakref_cb),
                    self._work_queue,
                    self._initializer,
                    self._initargs,
                ),
                daemon=True,
            )
            t.start()
            self._threads.add(t)
            _threads_queues[t] = self._work_queue


def kronos_enabled() -> bool:
    return os.getenv("KRONOS_ENABLED", "false").lower() == "true"


def kronos_model_id() -> str:
    return os.getenv("KRONOS_MODEL", _DEFAULT_MODEL).strip() or _DEFAULT_MODEL


def kronos_tokenizer_id() -> str:
    explicit = os.getenv("KRONOS_TOKENIZER", "").strip()
    if explicit:
        return explicit
    model = kronos_model_id()
    return _MODEL_TOKENIZER.get(model, _DEFAULT_TOKENIZER)


def kronos_timeout_sec() -> float:
    return float(os.getenv("KRONOS_TIMEOUT_SEC", "8"))


def kronos_device() -> str:
    raw = os.getenv("KRONOS_DEVICE", "auto").strip().lower()
    if raw and raw != "auto":
        return raw
    try:
        import torch

        if torch.cuda.is_available():
            return "cuda:0"
        if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            return "mps"
    except Exception:
        pass
    return "cpu"


def kronos_lookback() -> int:
    return max(32, int(os.getenv("KRONOS_LOOKBACK", "256")))


def kronos_sample_count() -> int:
    return max(1, min(8, int(os.getenv("KRONOS_SAMPLE_COUNT", "3"))))


def kronos_max_concurrent() -> int:
    """In-flight Kronos job cap (1–2, default 1).

    Timed-out jobs keep their slot until the pool worker finishes, so later
    requests get `model_busy` immediately instead of queuing abandoned full
    inferences behind `_infer_lock`.
    """
    return max(1, min(2, int(os.getenv("KRONOS_MAX_CONCURRENT", "1"))))


def kronos_repo_path() -> str | None:
    path = os.getenv("KRONOS_REPO_PATH", "").strip()
    return path or None


def _public_error(code: str) -> KronosInferResult:
    """NO_FORECAST with allowlisted code/detail only (safe for API / basis)."""
    safe = code if code in _PUBLIC_ERROR_DETAIL else "inference_error"
    return KronosInferResult(
        status="NO_FORECAST",
        source="kronos",
        p10=0.0,
        p50=0.0,
        p90=0.0,
        prob_up=0.0,
        prob_down=0.0,
        prob_neutral=0.0,
        usable_as_live_gate=False,
        model_id=kronos_model_id(),
        detail=_PUBLIC_ERROR_DETAIL[safe],
        error=safe,
    )


def _no_forecast(*, detail: str, error: str | None = None) -> KronosInferResult:
    """Prefer `_public_error(code)`. Kept for callers that pass known codes."""
    code = error or detail
    if code in _PUBLIC_ERROR_DETAIL:
        return _public_error(code)
    logger.warning("[NO_FORECAST] non-public detail suppressed: %s", detail)
    return _public_error("inference_error")


def _ensure_repo_on_path() -> None:
    """Allow `from model import Kronos…` when KRONOS_REPO_PATH points at the clone."""
    repo = kronos_repo_path()
    if not repo:
        return
    root = os.path.abspath(repo)
    if root not in sys.path:
        sys.path.insert(0, root)


def _import_kronos_classes():
    _ensure_repo_on_path()
    try:
        from model import Kronos, KronosPredictor, KronosTokenizer  # type: ignore

        return Kronos, KronosTokenizer, KronosPredictor
    except Exception:
        # Optional install layout: daytrade.vendor.kronos or package name kronos_model
        try:
            from kronos_model import Kronos, KronosPredictor, KronosTokenizer  # type: ignore

            return Kronos, KronosTokenizer, KronosPredictor
        except Exception as exc:
            raise ImportError(
                "Kronos package not importable. Clone shiyu-coder/Kronos and set "
                "KRONOS_REPO_PATH to its root, or install torch + model deps."
            ) from exc


def shutdown_kronos_runtime(*, wait: bool = False) -> None:
    """Drop the Kronos pool without hanging on timed-out forwards.

    Always prefer ``wait=False`` at app/interpreter exit so overrun jobs cannot
    block restarts. Those jobs are abandoned when the process is killed.
    """
    global _pool, _job_slots
    with _runtime_lock:
        if _pool is not None:
            try:
                _pool.shutdown(wait=wait, cancel_futures=False)
            except TypeError:
                # Python <3.9 has no cancel_futures
                _pool.shutdown(wait=wait)
            _pool = None
        _job_slots = None


def reset_kronos_predictor() -> None:
    """Test helper: drop cached predictor / load error / job pool."""
    global _predictor, _predictor_model_id, _load_error
    with _predictor_lock:
        _predictor = None
        _predictor_model_id = None
        _load_error = None
    shutdown_kronos_runtime(wait=False)


def _ensure_runtime() -> tuple[threading.Semaphore, ThreadPoolExecutor]:
    """Lazy singleton daemon pool + job slots (bounded concurrency)."""
    global _pool, _job_slots
    with _runtime_lock:
        n = kronos_max_concurrent()
        if _pool is None or _job_slots is None:
            _job_slots = threading.Semaphore(n)
            _pool = _DaemonThreadPoolExecutor(
                max_workers=n, thread_name_prefix="kronos"
            )
        assert _job_slots is not None and _pool is not None
        return _job_slots, _pool


atexit.register(lambda: shutdown_kronos_runtime(wait=False))


def _load_predictor_unlocked():
    global _predictor, _predictor_model_id, _load_error
    model_id = kronos_model_id()
    if _predictor is not None and _predictor_model_id == model_id:
        return _predictor
    Kronos, KronosTokenizer, KronosPredictor = _import_kronos_classes()
    tok_id = kronos_tokenizer_id()
    device = kronos_device()
    # mini context is 2048; small/base 512 — keep env override for RAM.
    max_context = int(os.getenv("KRONOS_MAX_CONTEXT", "512" if "mini" not in model_id else "2048"))
    logger.info(
        "[KRONOS] loading model=%s tokenizer=%s device=%s max_context=%s",
        model_id,
        tok_id,
        device,
        max_context,
    )
    tokenizer = KronosTokenizer.from_pretrained(tok_id)
    model = Kronos.from_pretrained(model_id)
    predictor = KronosPredictor(model, tokenizer, device=device, max_context=max_context)
    _predictor = predictor
    _predictor_model_id = model_id
    _load_error = None
    return predictor


def get_or_load_predictor(*, force: bool = False):
    """Lazy-load singleton predictor. Returns None on failure (sets sticky code)."""
    global _load_error
    if force:
        reset_kronos_predictor()
    with _predictor_lock:
        if _predictor is not None and _predictor_model_id == kronos_model_id():
            return _predictor
        if _load_error is not None and not force:
            return None
        try:
            return _load_predictor_unlocked()
        except Exception as exc:
            # Sticky code only — log raw paths/HF text server-side, never store them.
            _load_error = "model_load_failed"
            logger.warning("[NO_FORECAST] Kronos load failed: %s", exc, exc_info=True)
            return None


def kronos_available() -> bool:
    """True when enabled and predictor can be imported/loaded (may still fail at infer)."""
    if not kronos_enabled():
        return False
    if _predictor is not None:
        return True
    if _load_error is not None:
        return False
    try:
        _import_kronos_classes()
        return True
    except Exception:
        return False


def _prepare_ohlcv(ohlcv: Any) -> pd.DataFrame:
    if ohlcv is None:
        raise ValueError("ohlcv is required")
    if isinstance(ohlcv, pd.DataFrame):
        df = ohlcv.copy()
    else:
        df = pd.DataFrame(ohlcv)
    cols = {c.lower(): c for c in df.columns}
    need = ["open", "high", "low", "close"]
    rename = {}
    for n in need + ["volume", "amount"]:
        if n in cols:
            rename[cols[n]] = n
        elif n.title() in df.columns:
            rename[n.title()] = n
    df = df.rename(columns=rename)
    missing = [c for c in need if c not in df.columns]
    if missing:
        raise ValueError(f"ohlcv missing columns: {missing}")
    if "volume" not in df.columns:
        df["volume"] = 0.0
    if "amount" not in df.columns:
        df["amount"] = df["volume"] * df[["open", "high", "low", "close"]].mean(axis=1)
    df = df[["open", "high", "low", "close", "volume", "amount"]].astype(float)
    if df.isnull().values.any():
        df = df.dropna()
    if len(df) < 32:
        raise ValueError(f"need >=32 bars for Kronos, got {len(df)}")
    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError("ohlcv index must be a DatetimeIndex of bar timestamps")
    if df.index.tz is None:
        df.index = df.index.tz_localize("America/New_York")
    return df


def _future_timestamps(
    last_ts: pd.Timestamp, pred_len: int, freq: str = "5min"
) -> pd.Series:
    """Future bar stamps as a Series so Kronos `calc_time_stamps` can use `.dt`."""
    start = last_ts + pd.Timedelta(freq)
    idx = pd.date_range(start=start, periods=pred_len, freq=freq)
    return pd.Series(idx)


def _probs_from_closes(
    closes: list[float],
    spot: float,
    *,
    neutral_frac: float,
) -> tuple[float, float, float]:
    if not closes or not math.isfinite(spot) or spot <= 0:
        return 0.0, 0.0, 1.0
    up = down = neu = 0
    for c in closes:
        if not math.isfinite(c):
            neu += 1
            continue
        ret = c / spot - 1.0
        if abs(ret) < neutral_frac:
            neu += 1
        elif ret > 0:
            up += 1
        else:
            down += 1
    total = max(1, up + down + neu)
    return up / total, down / total, neu / total


def _infer_sync(ohlcv: Any, horizon_bars: int) -> KronosInferResult:
    """Run one Kronos forecast on a pool worker.

    `_infer_lock` serializes forwards on the shared predictor.
    """
    with _infer_lock:
        predictor = get_or_load_predictor()
        if predictor is None:
            # Sticky `_load_error` is already a public code; never echo raw exc.
            return _public_error(_load_error or "model_unavailable")

        try:
            df = _prepare_ohlcv(ohlcv)
        except Exception as exc:
            logger.warning("[NO_FORECAST] invalid Kronos OHLCV: %s", exc, exc_info=True)
            return _public_error("invalid_input")

        lookback = min(
            kronos_lookback(), len(df), int(getattr(predictor, "max_context", 512))
        )
        x_df = df.iloc[-lookback:].copy()
        # Kronos `calc_time_stamps` requires Series (.dt), not DatetimeIndex.
        x_timestamp = pd.Series(pd.DatetimeIndex(x_df.index))
        pred_len = max(1, int(horizon_bars))
        y_timestamp = _future_timestamps(x_df.index[-1], pred_len)
        spot = float(x_df["close"].iloc[-1])
        bar_range = float((x_df["high"] - x_df["low"]).tail(20).mean())
        neutral_frac = max(
            0.0008, min(0.006, (0.25 * bar_range / spot) if spot else 0.0015)
        )

        n_samples = kronos_sample_count()
        final_closes: list[float] = []
        path_closes: list[np.ndarray] = []
        for _ in range(n_samples):
            pred_df = predictor.predict(
                df=x_df,
                x_timestamp=x_timestamp,
                y_timestamp=y_timestamp,
                pred_len=pred_len,
                T=float(os.getenv("KRONOS_TEMPERATURE", "1.0")),
                top_p=float(os.getenv("KRONOS_TOP_P", "0.9")),
                sample_count=1,
                verbose=False,
            )
            closes = pred_df["close"].astype(float).values
            path_closes.append(closes)
            final_closes.append(float(closes[-1]))

        stacked = np.vstack(path_closes)  # (samples, pred_len)
        term = np.array(final_closes, dtype=float)
        p10_t, p50_t, p90_t = (float(x) for x in np.percentile(term, [10, 50, 90]))
        path_p10 = float(np.percentile(stacked, 10))
        path_p90 = float(np.percentile(stacked, 90))
        p10 = min(p10_t, path_p10)
        p90 = max(p90_t, path_p90)
        p50 = p50_t
        p10 = max(0.0, p10)
        p50 = max(p10, p50)
        p90 = max(p50, p90)

        prob_up, prob_down, prob_neutral = _probs_from_closes(
            final_closes, spot, neutral_frac=neutral_frac
        )
        cap = float(os.getenv("KRONOS_PROB_CAP", "0.85"))
        if prob_up > cap:
            excess = prob_up - cap
            prob_up = cap
            prob_neutral += excess * 0.6
            prob_down += excess * 0.4
        if prob_down > cap:
            excess = prob_down - cap
            prob_down = cap
            prob_neutral += excess * 0.6
            prob_up += excess * 0.4
        total = prob_up + prob_down + prob_neutral
        if total <= 0:
            return _public_error("empty_result")
        prob_up, prob_down, prob_neutral = (
            prob_up / total,
            prob_down / total,
            prob_neutral / total,
        )

        logger.info(
            "[KRONOS] model=%s horizon=%s samples=%s up=%.2f down=%.2f p50=%.4f",
            kronos_model_id(),
            pred_len,
            n_samples,
            prob_up,
            prob_down,
            p50,
        )
        return KronosInferResult(
            status="KRONOS",
            source="kronos",
            p10=round(p10, 4),
            p50=round(p50, 4),
            p90=round(p90, 4),
            prob_up=round(prob_up, 3),
            prob_down=round(prob_down, 3),
            prob_neutral=round(prob_neutral, 3),
            usable_as_live_gate=True,
            model_id=kronos_model_id(),
            detail=f"Kronos {kronos_model_id()} · {pred_len} bars · {n_samples} samples",
        )


def infer_direction_probs(ohlcv: Any, horizon_bars: int = 12) -> dict:
    """Run Kronos inference with a hard timeout and bounded concurrency.

    Returns a dict always. On disable / timeout / busy / error → status=NO_FORECAST
    with zeroed probs and *public* error codes only (never fabricated edge,
    never raw exception text).

    Concurrency: non-blocking job slot (Semaphore). If busy → `model_busy` and
    no new thread. Timed-out jobs keep the slot until the pool worker finishes
    (done-callback release) so waiters cannot pile unboundedly.
    """
    if not kronos_enabled():
        return _public_error("disabled").as_dict()

    timeout = kronos_timeout_sec()
    slots, pool = _ensure_runtime()
    if not slots.acquire(blocking=False):
        logger.warning("[NO_FORECAST] Kronos busy — refusing new job")
        return _public_error("model_busy").as_dict()

    release_lock = threading.Lock()
    released = False

    def _release_slot() -> None:
        nonlocal released
        with release_lock:
            if released:
                return
            released = True
            slots.release()

    fut: Future = pool.submit(_infer_sync, ohlcv, horizon_bars)

    def _on_done(done: Future) -> None:
        try:
            done.exception()
        except Exception:
            pass
        _release_slot()

    try:
        result = fut.result(timeout=timeout)
    except FuturesTimeout:
        # Keep slot until worker completes; do not spawn another waiter thread.
        fut.add_done_callback(_on_done)
        logger.warning(
            "[NO_FORECAST] Kronos inference timed out after %.1fs (slot held until done)",
            timeout,
        )
        return _public_error("forecast_timeout").as_dict()
    except Exception as exc:
        _release_slot()
        logger.warning("[NO_FORECAST] Kronos inference error: %s", exc, exc_info=True)
        return _public_error("inference_error").as_dict()

    _release_slot()
    if not isinstance(result, KronosInferResult):
        return _public_error("empty_result").as_dict()
    return result.as_dict()
