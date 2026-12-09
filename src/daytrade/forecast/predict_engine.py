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
    DirectionPrediction,
    estimate_direction,
)
from daytrade.forecast import kronos_infer

logger = logging.getLogger("daytrade.forecast.predict_engine")

# Kronos (and labels) assume 5-minute bars only — never feed daily into this grid.
_MIN_5M_BARS = 32

_HORIZON_BARS = {
    "1h": 12,
    "30m": 6,
    "2h": 24,
}

_HORIZON_LABELS = {
    "1h": "未来约 1 小时（约 12 根 5 分钟 K 线）",
    "30m": "未来约 30 分钟（约 6 根 5 分钟 K 线）",
    "2h": "未来约 2 小时（约 24 根 5 分钟 K 线）",
}


def _horizon_key(horizon: str) -> str:
    key = (horizon or "1h").strip().lower()
    return key if key in _HORIZON_BARS else "1h"


def _horizon_bars(horizon: str) -> int:
    return _HORIZON_BARS[_horizon_key(horizon)]


def _horizon_label(horizon: str) -> str:
    return _HORIZON_LABELS[_horizon_key(horizon)]


def _ohlcv_for_kronos(bundle: BarsBundle):
    """5m bars only. Short/missing 5m → None (fail soft to heuristic; never daily)."""
    if bundle.df_5m is not None and len(bundle.df_5m) >= _MIN_5M_BARS:
        return bundle.df_5m
    return None


def _from_kronos(
    bundle: BarsBundle,
    kr: dict,
    *,
    as_of_iso: str,
    as_of_et: str,
    horizon: str,
) -> DirectionPrediction:
    return DirectionPrediction(
        symbol=bundle.symbol,
        ok=True,
        price=round(float(bundle.last_price), 4),
        as_of=as_of_iso,
        as_of_et=as_of_et,
        horizon=_horizon_label(horizon),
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
            kronos_note = "Kronos 需要足够 5 分钟 K 线，已回退启发式"
            logger.warning(
                "[HEURISTIC] %s — insufficient 5m bars for Kronos (no daily substitute)",
                bundle.symbol,
            )
        else:
            kr = kronos_infer.infer_direction_probs(
                ohlcv, horizon_bars=_horizon_bars(horizon)
            )
            if kr.get("status") == "KRONOS":
                return _from_kronos(
                    bundle,
                    kr,
                    as_of_iso=as_of_iso,
                    as_of_et=as_of_et,
                    horizon=horizon,
                )
            # Timeout / busy / load fail → fall back. Never interpolate raw err into basis.
            err = str(kr.get("error") or "")
            if err == "forecast_timeout":
                kronos_note = "Kronos 超时，已回退启发式"
            elif err == "model_busy":
                kronos_note = "Kronos 繁忙，已回退启发式"
            else:
                kronos_note = "Kronos 暂不可用，已回退启发式"
            logger.warning(
                "[HEURISTIC] Kronos fail-soft for %s code=%s",
                bundle.symbol,
                err or "unknown",
            )

    pred = estimate_direction(bundle)
    if kronos_note and pred.ok and pred.status in {"HEURISTIC", "STUB"}:
        basis = pred.basis or ""
        pred.basis = f"{basis} · {kronos_note}" if basis else kronos_note
    return pred
