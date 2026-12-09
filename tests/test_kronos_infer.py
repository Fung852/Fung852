"""Kronos infer + predict_engine — mocked model path (no GPU / no HF download)."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from daytrade.data.bars import BarsBundle
from daytrade.forecast import kronos_infer
from daytrade.forecast.kronos_infer import _future_timestamps
from daytrade.forecast.predict_engine import (
    _horizon_label,
    _ohlcv_for_kronos,
    predict_direction,
)


ET = ZoneInfo("America/New_York")


def _ohlcv(n: int = 80, start: float = 100.0, step: float = 0.1) -> pd.DataFrame:
    idx = pd.date_range("2026-01-02 09:30", periods=n, freq="5min", tz=ET)
    close = pd.Series([start + i * step for i in range(n)], index=idx)
    return pd.DataFrame(
        {
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": [1_000_000] * n,
        }
    )


def _daily(n: int = 60, start: float = 90.0, step: float = 0.3) -> pd.DataFrame:
    idx = pd.date_range("2025-10-01", periods=n, freq="B", tz=ET)
    close = pd.Series([start + i * step for i in range(n)], index=idx)
    return pd.DataFrame(
        {
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": [2_000_000] * n,
        }
    )


class _FakePredictor:
    """Mimics KronosPredictor.predict — asserts Series `.dt` like real Kronos."""

    def __init__(self, drift: float = 0.4):
        self.drift = drift
        self.max_context = 512
        self.calls = 0
        self.last_y_timestamp = None
        self.last_x_timestamp = None

    def predict(self, df, x_timestamp, y_timestamp, pred_len, **kwargs):
        self.calls += 1
        self.last_x_timestamp = x_timestamp
        self.last_y_timestamp = y_timestamp
        # Real Kronos calc_time_stamps uses .dt — Index would raise AttributeError.
        assert isinstance(x_timestamp, pd.Series), type(x_timestamp)
        assert isinstance(y_timestamp, pd.Series), type(y_timestamp)
        _ = x_timestamp.dt.minute
        _ = y_timestamp.dt.hour
        assert len(y_timestamp) == pred_len

        spot = float(df["close"].iloc[-1])
        bump = self.drift + 0.05 * (self.calls - 1)
        closes = [spot + bump * (i + 1) / pred_len for i in range(pred_len)]
        idx = list(y_timestamp)
        return pd.DataFrame(
            {
                "open": closes,
                "high": [c + 0.05 for c in closes],
                "low": [c - 0.05 for c in closes],
                "close": closes,
                "volume": [0.0] * pred_len,
                "amount": [0.0] * pred_len,
            },
            index=idx,
        )


@pytest.fixture(autouse=True)
def _reset_kronos(monkeypatch):
    kronos_infer.reset_kronos_predictor()
    monkeypatch.delenv("KRONOS_ENABLED", raising=False)
    monkeypatch.delenv("KRONOS_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("KRONOS_SAMPLE_COUNT", raising=False)
    monkeypatch.delenv("KRONOS_MAX_CONCURRENT", raising=False)
    yield
    kronos_infer.reset_kronos_predictor()


def test_future_timestamps_are_series_with_dt():
    last = pd.Timestamp("2026-01-02 15:00", tz=ET)
    y = _future_timestamps(last, 12)
    assert isinstance(y, pd.Series)
    assert hasattr(y, "dt")
    assert len(y.dt.minute) == 12
    assert y.iloc[0] > last


def test_infer_disabled_returns_no_forecast(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "false")
    out = kronos_infer.infer_direction_probs(_ohlcv())
    assert out["status"] == "NO_FORECAST"
    assert out["prob_up"] == 0.0
    assert out["usable_as_live_gate"] is False


def test_infer_mocked_kronos_passes_series_timestamps(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_SAMPLE_COUNT", "3")
    fake = _FakePredictor(drift=0.5)
    monkeypatch.setattr(kronos_infer, "get_or_load_predictor", lambda **kw: fake)

    out = kronos_infer.infer_direction_probs(_ohlcv(), horizon_bars=12)
    assert out["status"] == "KRONOS"
    assert out["prob_up"] > out["prob_down"]
    assert out["p10"] <= out["p50"] <= out["p90"]
    assert out["usable_as_live_gate"] is True
    assert fake.calls == 3
    assert isinstance(fake.last_y_timestamp, pd.Series)
    assert isinstance(fake.last_x_timestamp, pd.Series)


def test_kronos_jobs_run_on_daemon_threads(monkeypatch):
    """Jobs use threading.Thread(daemon=True) — no ThreadPoolExecutor subclass."""
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_SAMPLE_COUNT", "1")
    seen: list[bool] = []

    def _capture(*_a, **_k):
        seen.append(threading.current_thread().daemon)
        return kronos_infer.KronosInferResult(
            status="KRONOS",
            source="kronos",
            p10=1,
            p50=2,
            p90=3,
            prob_up=0.55,
            prob_down=0.25,
            prob_neutral=0.2,
            usable_as_live_gate=True,
            model_id="fake",
        )

    monkeypatch.setattr(kronos_infer, "_infer_sync", _capture)
    out = kronos_infer.infer_direction_probs(_ohlcv())
    assert out["status"] == "KRONOS"
    assert seen == [True]


def test_infer_timeout_returns_promptly_not_after_worker(monkeypatch):
    """Timeout must not block on ThreadPoolExecutor shutdown(wait=True)."""
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_TIMEOUT_SEC", "0.08")

    def _slow(*_a, **_k):
        time.sleep(2.0)
        return kronos_infer.KronosInferResult(
            status="KRONOS",
            source="kronos",
            p10=1,
            p50=2,
            p90=3,
            prob_up=0.9,
            prob_down=0.05,
            prob_neutral=0.05,
            usable_as_live_gate=True,
            model_id="fake",
        )

    monkeypatch.setattr(kronos_infer, "_infer_sync", _slow)
    t0 = time.monotonic()
    out = kronos_infer.infer_direction_probs(_ohlcv())
    elapsed = time.monotonic() - t0
    assert out["status"] == "NO_FORECAST"
    assert out["error"] == "forecast_timeout"
    assert out["prob_up"] == 0.0
    assert elapsed < 0.6, f"timeout blocked too long: {elapsed:.2f}s"


def test_ohlcv_for_kronos_rejects_daily_only():
    short_5m = _ohlcv(20)
    daily = _daily(60)
    bundle = BarsBundle(
        symbol="THIN5",
        df_1d=daily,
        df_5m=short_5m,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(short_5m["close"].iloc[-1]),
    )
    assert _ohlcv_for_kronos(bundle) is None


def test_short_5m_falls_back_heuristic_never_calls_kronos(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    fake = _FakePredictor(drift=0.5)
    monkeypatch.setattr(kronos_infer, "get_or_load_predictor", lambda **kw: fake)

    short_5m = _ohlcv(20, step=0.1)
    daily = _daily(60)
    bundle = BarsBundle(
        symbol="MSFT",
        df_1d=daily,
        df_5m=short_5m,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(short_5m["close"].iloc[-1]),
    )
    pred = predict_direction(bundle)
    assert fake.calls == 0
    assert pred.ok is True
    assert pred.status in {"HEURISTIC", "STUB"}
    assert "5 分钟" in pred.basis or "回退" in pred.basis


def test_horizon_label_matches_request(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_SAMPLE_COUNT", "1")
    fake = _FakePredictor(drift=0.4)
    monkeypatch.setattr(kronos_infer, "get_or_load_predictor", lambda **kw: fake)

    df = _ohlcv(90, step=0.05)
    bundle = BarsBundle(
        symbol="AAPL",
        df_1d=_daily(55),
        df_5m=df,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(df["close"].iloc[-1]),
    )
    pred_30 = predict_direction(bundle, horizon="30m")
    assert pred_30.status == "KRONOS"
    assert pred_30.horizon == _horizon_label("30m")
    assert "30 分钟" in pred_30.horizon

    pred_2h = predict_direction(bundle, horizon="2h")
    assert pred_2h.status == "KRONOS"
    assert "2 小时" in pred_2h.horizon


def test_predict_engine_uses_kronos_badge(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_SAMPLE_COUNT", "2")
    fake = _FakePredictor(drift=0.6)
    monkeypatch.setattr(kronos_infer, "get_or_load_predictor", lambda **kw: fake)

    df = _ohlcv(90, step=0.05)
    bundle = BarsBundle(
        symbol="AAPL",
        df_1d=_daily(60),
        df_5m=df,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(df["close"].iloc[-1]),
    )
    pred = predict_direction(bundle)
    assert pred.ok is True
    assert pred.status == "KRONOS"
    assert pred.source_badge == "Kronos"
    assert "非投资建议" in pred.disclaimer
    assert "1 小时" in pred.horizon


def test_predict_engine_timeout_falls_back_heuristic(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_TIMEOUT_SEC", "0.05")

    def _slow(*_a, **_k):
        time.sleep(1.5)
        raise AssertionError("should have timed out")

    monkeypatch.setattr(kronos_infer, "_infer_sync", _slow)

    df = _ohlcv(90, step=0.12)
    bundle = BarsBundle(
        symbol="MSFT",
        df_1d=_daily(60),
        df_5m=df,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(df["close"].iloc[-1]),
    )
    t0 = time.monotonic()
    pred = predict_direction(bundle)
    assert time.monotonic() - t0 < 0.6
    assert pred.ok is True
    assert pred.status == "HEURISTIC"
    assert pred.source_badge == "启发式"
    assert "超时" in pred.basis or "回退" in pred.basis


def test_predict_api_kronos_mocked(monkeypatch):
    from fastapi.testclient import TestClient
    import daytrade.app as app_mod
    from daytrade.data.bars import clear_bars_cache

    clear_bars_cache()
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_SAMPLE_COUNT", "2")
    fake = _FakePredictor(drift=0.45)
    monkeypatch.setattr(kronos_infer, "get_or_load_predictor", lambda **kw: fake)

    df = _ohlcv(100, step=0.08)

    def _fake_bars(symbol, **kwargs):
        return BarsBundle(
            symbol=symbol,
            df_1d=_daily(55),
            df_5m=df,
            data_source="fixture",
            as_of=datetime.now(ET),
            last_price=float(df["close"].iloc[-1]),
        )

    monkeypatch.setattr(app_mod, "fetch_symbol_bars", _fake_bars)
    client = TestClient(app_mod.app)
    res = client.get("/api/predict?symbol=QQQ&horizon=30m")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["status"] == "KRONOS"
    assert body["source_badge"] == "Kronos"
    assert "30 分钟" in body["horizon"]
    assert body["prob_up"] + body["prob_down"] + body["prob_neutral"] == pytest.approx(
        1.0, abs=0.02
    )

    health = client.get("/health").json()
    assert health["kronos_enabled"] is True
    assert "kronos_model" in health


def test_path_like_errors_never_leak_to_client(monkeypatch):
    """Security: forged path / HF text must not appear in infer JSON or basis."""
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    leak = "/home/secret/KRONOS_REPO_PATH/.cache/huggingface/hub/models--evil"

    def _boom(*_a, **_k):
        raise OSError(f"cannot load weights from {leak}")

    monkeypatch.setattr(kronos_infer, "_infer_sync", _boom)
    out = kronos_infer.infer_direction_probs(_ohlcv())
    blob = str(out)
    assert leak not in blob
    assert "/home/secret" not in blob
    assert "NeoQuasar--evil" not in blob
    assert out["status"] == "NO_FORECAST"
    assert out["error"] == "inference_error"
    assert out["detail"] == "Kronos inference error"

    df = _ohlcv(80, step=0.1)
    bundle = BarsBundle(
        symbol="LEAK",
        df_1d=_daily(55),
        df_5m=df,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(df["close"].iloc[-1]),
    )
    pred = predict_direction(bundle)
    assert leak not in pred.basis
    assert "/home/secret" not in pred.basis
    assert leak not in str(pred.as_dict())
    assert pred.status == "HEURISTIC"
    assert "暂不可用" in pred.basis


def test_sticky_load_error_stores_code_not_exception_text(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    leak = "/opt/hidden/kronos-weights/secret.bin"

    def _boom():
        raise FileNotFoundError(f"No such file: {leak}")

    monkeypatch.setattr(kronos_infer, "_load_predictor_unlocked", _boom)
    out = kronos_infer.infer_direction_probs(_ohlcv())
    assert leak not in str(out)
    assert out["error"] in {"model_load_failed", "model_unavailable"}
    # Sticky must remain a public code.
    assert kronos_infer._load_error == "model_load_failed"
    out2 = kronos_infer.infer_direction_probs(_ohlcv())
    assert leak not in str(out2)
    assert out2["error"] in {"model_load_failed", "model_unavailable"}


def test_model_busy_when_slot_held_no_unbounded_waiters(monkeypatch):
    """Second request while slot held → model_busy immediately (no new waiter pile)."""
    import threading

    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_TIMEOUT_SEC", "0.15")
    monkeypatch.setenv("KRONOS_MAX_CONCURRENT", "1")
    kronos_infer.reset_kronos_predictor()

    started = threading.Event()

    def _slow(*_a, **_k):
        started.set()
        time.sleep(1.2)
        return kronos_infer.KronosInferResult(
            status="KRONOS",
            source="kronos",
            p10=1,
            p50=2,
            p90=3,
            prob_up=0.6,
            prob_down=0.2,
            prob_neutral=0.2,
            usable_as_live_gate=True,
            model_id="fake",
        )

    monkeypatch.setattr(kronos_infer, "_infer_sync", _slow)

    first: dict = {}

    def _run_first():
        first["out"] = kronos_infer.infer_direction_probs(_ohlcv())

    t = threading.Thread(target=_run_first, name="kronos-first")
    t.start()
    assert started.wait(timeout=1.0)
    t0 = time.monotonic()
    second = kronos_infer.infer_direction_probs(_ohlcv())
    elapsed = time.monotonic() - t0
    assert second["error"] == "model_busy"
    assert second["status"] == "NO_FORECAST"
    assert elapsed < 0.4, f"busy check blocked: {elapsed:.2f}s"
    t.join(timeout=3.0)
    assert first["out"]["error"] == "forecast_timeout"


def test_api_json_hides_forged_path_errors(monkeypatch):
    from fastapi.testclient import TestClient
    import daytrade.app as app_mod
    from daytrade.data.bars import clear_bars_cache

    clear_bars_cache()
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    leak = "/home/ubuntu/.cache/huggingface/hub/NeoQuasar--secret"

    def _boom(*_a, **_k):
        raise RuntimeError(f"HF hub error downloading {leak}")

    monkeypatch.setattr(kronos_infer, "_infer_sync", _boom)

    df = _ohlcv(90, step=0.05)

    def _fake_bars(symbol, **kwargs):
        return BarsBundle(
            symbol=symbol,
            df_1d=_daily(55),
            df_5m=df,
            data_source="fixture",
            as_of=datetime.now(ET),
            last_price=float(df["close"].iloc[-1]),
        )

    monkeypatch.setattr(app_mod, "fetch_symbol_bars", _fake_bars)
    client = TestClient(app_mod.app)
    res = client.get("/api/predict?symbol=AAPL")
    assert res.status_code == 200
    body = res.json()
    raw = res.text
    assert leak not in raw
    assert "/home/ubuntu" not in raw
    assert body["status"] == "HEURISTIC"
    assert "暂不可用" in body.get("basis", "")
