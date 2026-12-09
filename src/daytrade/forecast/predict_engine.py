"""Orchestrate Kronos → heuristic fallback for /api/predict.

Badge honesty:
- KRONOS only when live model output is used
- HEURISTIC / STUB when falling back (incl. Kronos timeout)
- NO_FORECAST when data/model path yields nothing usable
Never silent fake high-confidence probs.
"""

from __future__ import annotations

import logging

from daytrade.data.bars import BarsBundle
from daytrade.forecast.heuristic import (
    DISCLAIMER,
    HORIZON_LABEL,
    DirectionPrediction,
    estimate_direction,
)
from daytrade.forecast import kronos_infer

logger = logging.getLogger("daytrade.forecast.predict_engine")

_HORIZON_BARS = {
    "1h": 12,
    "30m": 6,
    "2h": 24,
}


def _horizon_bars(horizon: str) -> int:
    key = (horizon or "1h").strip().lower()
    return _HORIZON_BARS.get(key, 12)


def _ohlcv_for_kronos(bundle: BarsBundle):
    """Prefer 5m bars; fall back to daily if that is all we have."""
    if bundle.df_5m is not None and len(bundle.df_5m) >= 32:
        return bundle.df_5m
    if bundle.df_1d is not None and len(bundle.df_1d) >= 32:
        return bundle.df_1d
    return None


def _from_kronos(
    bundle: BarsBundle,
    kr: dict,
    *,
    as_of_iso: str,
    as_of_et: str,
) -> DirectionPrediction:
    return DirectionPrediction(
        symbol=bundle.symbol,
        ok=True,
        price=round(float(bundle.last_price), 4),
        as_of=as_of_iso,
        as_of_et=as_of_et,
        horizon=HORIZON_LABEL,
        prob_up=float(kr["prob_up"]),
        prob_down=float(kr["prob_down"]),
        prob_neutral=float(kr.get("prob_neutral") or 0.0),
        p10=float(kr["p10"]),
        p50=float(kr["p50"]),
        p90=float(kr["p90"]),
        status="KRONOS",
        source_badge="Kronos",
        data_source=bundle.data_source,
        basis=kr.get("detail") or f"Kronos 模型估计（{kr.get('model_id', '')}）",
        disclaimer=DISCLAIMER,
    )


def predict_direction(bundle: BarsBundle, *, horizon: str = "1h") -> DirectionPrediction:
    """Main predict path: try Kronos when enabled, else/fallback heuristic."""
    as_of = bundle.as_of
    as_of_iso = as_of.isoformat()
    as_of_et = as_of.strftime("%Y-%m-%d %H:%M:%S ET")

    # Always need usable bars first — Kronos cannot invent quotes.
    if not bundle.ok:
        return estimate_direction(bundle)

    kronos_note: str | None = None
    if kronos_infer.kronos_enabled():
        ohlcv = _ohlcv_for_kronos(bundle)
        if ohlcv is None:
            kronos_note = "Kronos 需要更多 K 线，已回退启发式"
            logger.warning("[HEURISTIC] %s — insufficient bars for Kronos", bundle.symbol)
        else:
            kr = kronos_infer.infer_direction_probs(
                ohlcv, horizon_bars=_horizon_bars(horizon)
            )
            if kr.get("status") == "KRONOS":
                return _from_kronos(
                    bundle, kr, as_of_iso=as_of_iso, as_of_et=as_of_et
                )
            # Timeout / load fail / empty → fall back, never return fake KRONOS.
            err = kr.get("error") or kr.get("detail") or "unavailable"
            if err == "forecast_timeout" or "timeout" in str(err).lower():
                kronos_note = "Kronos 超时，已回退启发式"
            else:
                kronos_note = f"Kronos 不可用（{err}），已回退启发式"
            logger.warning(
                "[HEURISTIC] Kronos fail-soft for %s: %s", bundle.symbol, kronos_note
            )

    pred = estimate_direction(bundle)
    if kronos_note and pred.ok and pred.status in {"HEURISTIC", "STUB"}:
        basis = pred.basis or ""
        pred.basis = f"{basis} · {kronos_note}" if basis else kronos_note
    return pred
