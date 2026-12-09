"""Heuristic short-horizon direction estimate for predict MVP.

Honest calibration: probabilities stay in a modest band — never fake high
confidence. Always tagged HEURISTIC (or STUB when history is too thin).
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd

from daytrade.data.bars import BarsBundle

logger = logging.getLogger("daytrade.forecast.heuristic")

DISCLAIMER = "估计值，非投资建议；可能错误。"
HORIZON_LABEL = "未来约 1 小时（约 12 根 5 分钟 K 线）"


@dataclass
class DirectionPrediction:
    symbol: str
    ok: bool
    price: float
    as_of: str
    as_of_et: str
    horizon: str
    prob_up: float
    prob_down: float
    prob_neutral: float
    p10: float
    p50: float
    p90: float
    status: str  # HEURISTIC | STUB | NO_FORECAST
    source_badge: str
    data_source: str
    basis: str
    disclaimer: str
    error: str | None = None
    error_code: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _atr(df: pd.DataFrame, length: int = 14) -> float:
    if df is None or len(df) < length + 1:
        return 0.0
    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat(
        [
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    val = float(tr.rolling(length).mean().iloc[-1])
    return val if np.isfinite(val) and val > 0 else 0.0


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _softmax3(up: float, down: float, neu: float) -> tuple[float, float, float]:
    arr = np.array([up, down, neu], dtype=float)
    arr = arr - np.max(arr)
    e = np.exp(arr)
    p = e / e.sum()
    return float(p[0]), float(p[1]), float(p[2])


def estimate_direction(bundle: BarsBundle) -> DirectionPrediction:
    """Build a direction prediction from bars. Fail soft — never invent edge."""
    as_of = bundle.as_of
    as_of_iso = as_of.isoformat()
    as_of_et = as_of.strftime("%Y-%m-%d %H:%M:%S ET")

    if not bundle.ok:
        return DirectionPrediction(
            symbol=bundle.symbol or "",
            ok=False,
            price=0.0,
            as_of=as_of_iso,
            as_of_et=as_of_et,
            horizon=HORIZON_LABEL,
            prob_up=0.0,
            prob_down=0.0,
            prob_neutral=0.0,
            p10=0.0,
            p50=0.0,
            p90=0.0,
            status="NO_FORECAST",
            source_badge="无预测",
            data_source=bundle.data_source,
            basis="",
            disclaimer=DISCLAIMER,
            error=bundle.error or "无行情数据",
            error_code="NO_DATA",
        )

    price = float(bundle.last_price)
    df_5m = bundle.df_5m
    df_1d = bundle.df_1d
    thin = (df_5m is None or len(df_5m) < 20) and (df_1d is None or len(df_1d) < 30)

    if thin:
        # Explicit STUB — flat-ish probs, wide band from coarse ATR guess.
        stub_df = df_5m if df_5m is not None and len(df_5m) >= 5 else df_1d
        stub_n = len(stub_df) if stub_df is not None else 0
        atr = _atr(stub_df, length=min(14, max(2, stub_n - 1))) if stub_n >= 3 else 0.0
        if atr <= 0:
            atr = price * 0.008
        logger.warning("[STUB] thin history for %s — neutral stub band", bundle.symbol)
        return DirectionPrediction(
            symbol=bundle.symbol,
            ok=True,
            price=round(price, 4),
            as_of=as_of_iso,
            as_of_et=as_of_et,
            horizon=HORIZON_LABEL,
            prob_up=0.34,
            prob_down=0.34,
            prob_neutral=0.32,
            p10=round(price - 1.2 * atr, 4),
            p50=round(price, 4),
            p90=round(price + 1.2 * atr, 4),
            status="STUB",
            source_badge="STUB",
            data_source=bundle.data_source,
            basis="历史不足，仅给中性示意区间（非模型）",
            disclaimer=DISCLAIMER,
        )

    # --- Heuristic features (modest signal strength) ---
    score = 0.0
    parts: list[str] = []

    if df_5m is not None and len(df_5m) >= 24:
        close5 = df_5m["close"]
        ret_1h = float(close5.iloc[-1] / close5.iloc[-13] - 1.0) if len(close5) >= 13 else 0.0
        ema_fast = close5.ewm(span=8, adjust=False).mean()
        ema_slow = close5.ewm(span=21, adjust=False).mean()
        ema_gap = float((ema_fast.iloc[-1] - ema_slow.iloc[-1]) / close5.iloc[-1])
        mom = _clip(ret_1h / 0.008, -1.5, 1.5)  # ~0.8% move → unit
        trend = _clip(ema_gap / 0.004, -1.5, 1.5)
        score += 0.55 * mom + 0.45 * trend
        parts.append("5m 动量与均线")
        atr = _atr(df_5m, 14)
    else:
        atr = 0.0

    if df_1d is not None and len(df_1d) >= 55:
        close_d = df_1d["close"]
        ema20 = close_d.ewm(span=20, adjust=False).mean()
        ema50 = close_d.ewm(span=50, adjust=False).mean()
        daily_gap = float((ema20.iloc[-1] - ema50.iloc[-1]) / close_d.iloc[-1])
        daily_ret = float(close_d.iloc[-1] / close_d.iloc[-6] - 1.0) if len(close_d) >= 6 else 0.0
        score += 0.35 * _clip(daily_gap / 0.02, -1.2, 1.2)
        score += 0.25 * _clip(daily_ret / 0.03, -1.2, 1.2)
        parts.append("日线趋势")
        if atr <= 0:
            atr = _atr(df_1d, 14) / 8.0  # rough 5m scale from daily

    if atr <= 0:
        atr = price * 0.006

    # Soft logits → probs. Cap extremity so we never look "sure".
    score = _clip(score, -1.8, 1.8)
    up_logit = 0.55 * score
    down_logit = -0.55 * score
    neu_logit = 0.35 - 0.25 * abs(score)
    prob_up, prob_down, prob_neutral = _softmax3(up_logit, down_logit, neu_logit)

    # Hard ceiling: no side above 0.68 in heuristic MVP.
    if prob_up > 0.68:
        excess = prob_up - 0.68
        prob_up = 0.68
        prob_neutral += excess * 0.6
        prob_down += excess * 0.4
    if prob_down > 0.68:
        excess = prob_down - 0.68
        prob_down = 0.68
        prob_neutral += excess * 0.6
        prob_up += excess * 0.4
    total = prob_up + prob_down + prob_neutral
    prob_up, prob_down, prob_neutral = prob_up / total, prob_down / total, prob_neutral / total

    # Price band: ~1h horizon using ATR; skew p50 slightly with score.
    skew = 0.35 * score * atr
    p10 = price - 1.6 * atr + min(0.0, skew)
    p50 = price + skew
    p90 = price + 1.6 * atr + max(0.0, skew)

    basis = "基于近期动量与波动（" + "、".join(parts) + "）" if parts else "基于近期动量与波动"
    logger.info(
        "[HEURISTIC] %s score=%.2f up=%.2f down=%.2f source=%s",
        bundle.symbol,
        score,
        prob_up,
        prob_down,
        bundle.data_source,
    )

    return DirectionPrediction(
        symbol=bundle.symbol,
        ok=True,
        price=round(price, 4),
        as_of=as_of_iso,
        as_of_et=as_of_et,
        horizon=HORIZON_LABEL,
        prob_up=round(prob_up, 3),
        prob_down=round(prob_down, 3),
        prob_neutral=round(prob_neutral, 3),
        p10=round(p10, 4),
        p50=round(p50, 4),
        p90=round(p90, 4),
        status="HEURISTIC",
        source_badge="启发式",
        data_source=bundle.data_source,
        basis=basis,
        disclaimer=DISCLAIMER,
    )
