"""Heuristic short-horizon direction estimate for predict MVP.

Honest calibration: probabilities stay in a modest band — never fake high
confidence. Always tagged HEURISTIC (or STUB when history is too thin).
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd

from daytrade.data.bars import BarsBundle

logger = logging.getLogger("daytrade.forecast.heuristic")

DISCLAIMER = "估计值，非投资建议；可能错误。"
HORIZON_LABEL = "未来约 1 小时（约 12 根 5 分钟 K 线）"
# Scale 5m ATR → ~1h band under sqrt-time (12 five-minute bars).
_BARS_PER_HOUR = 12
_ATR_1H_SCALE = math.sqrt(_BARS_PER_HOUR)
# Rough daily ATR → 5m ATR (RTH has ~78 five-minute bars; 8≈sqrt-ish coarse factor).
_DAILY_TO_5M = 8.0


def _atr_5m_from_daily(atr_daily: float) -> float:
    """Unify daily→5m scaling used by stub and heuristic paths."""
    if atr_daily <= 0 or not math.isfinite(atr_daily):
        return 0.0
    return atr_daily / _DAILY_TO_5M


def _band_1h_from_atr_5m(atr_5m: float) -> float:
    if atr_5m <= 0 or not math.isfinite(atr_5m):
        return 0.0
    return atr_5m * _ATR_1H_SCALE


def _clamp_price_band(price: float, p10: float, p50: float, p90: float) -> tuple[float, float, float]:
    """Keep equity-style bands ordered and non-negative at the floor."""
    floor = 0.0
    p10 = max(floor, p10)
    p50 = max(p10, p50)
    p90 = max(p50, p90)
    # If everything collapsed, give a tiny symmetric stub around price.
    if p90 <= p10:
        eps = max(price * 0.001, 0.01)
        p10 = max(floor, price - eps)
        p50 = price
        p90 = price + eps
    return p10, p50, p90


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
    status: str  # KRONOS | HEURISTIC | STUB | NO_FORECAST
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


def _clip(x: float, lo: float, hi: float) -> float | None:
    """NaN-safe clip. Returns None when x is non-finite so callers fail soft."""
    try:
        xf = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(xf):
        return None
    return max(lo, min(hi, xf))


def _softmax3(up: float, down: float, neu: float) -> tuple[float, float, float]:
    arr = np.array([up, down, neu], dtype=float)
    arr = arr - np.max(arr)
    e = np.exp(arr)
    p = e / e.sum()
    return float(p[0]), float(p[1]), float(p[2])


def _same_session_return(close: pd.Series, lookback_bars: int = 12) -> float | None:
    """Return over up to `lookback_bars` within the same calendar session only.

    If the bar `lookback_bars` ago is a different ET date (overnight / weekend
    gap), use the first bar of the current session instead — never score the gap
    as a one-hour move. Returns None if inputs are non-finite.
    """
    if close is None or len(close) < 2:
        return None
    last = close.iloc[-1]
    if not np.isfinite(last) or float(last) == 0.0:
        return None
    last_ts = close.index[-1]
    last_day = last_ts.date() if hasattr(last_ts, "date") else None

    # Prefer exact lookback when same session; else first bar of today.
    target_idx = max(0, len(close) - 1 - lookback_bars)
    if last_day is not None:
        day_mask = np.array(
            [hasattr(t, "date") and t.date() == last_day for t in close.index],
            dtype=bool,
        )
        if day_mask.any():
            session_start = int(np.argmax(day_mask))  # first True
            if target_idx < session_start:
                target_idx = session_start
            if target_idx >= len(close) - 1:
                return 0.0

    base = close.iloc[target_idx]
    if not np.isfinite(base) or float(base) == 0.0:
        return None
    ret = float(last) / float(base) - 1.0
    return ret if math.isfinite(ret) else None


def _no_forecast(
    bundle: BarsBundle,
    *,
    as_of_iso: str,
    as_of_et: str,
    error: str,
    error_code: str,
) -> DirectionPrediction:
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
        error=error,
        error_code=error_code,
    )


def estimate_direction(bundle: BarsBundle) -> DirectionPrediction:
    """Build a direction prediction from bars. Fail soft — never invent edge."""
    as_of = bundle.as_of
    as_of_iso = as_of.isoformat()
    as_of_et = as_of.strftime("%Y-%m-%d %H:%M:%S ET")

    if not bundle.ok:
        code = bundle.error_code or "NO_DATA"
        return _no_forecast(
            bundle,
            as_of_iso=as_of_iso,
            as_of_et=as_of_et,
            error=bundle.error or "无行情数据",
            error_code=code,
        )

    price = float(bundle.last_price)
    if not math.isfinite(price) or price <= 0:
        return _no_forecast(
            bundle,
            as_of_iso=as_of_iso,
            as_of_et=as_of_et,
            error="现价无效",
            error_code="NO_DATA",
        )

    df_5m = bundle.df_5m
    df_1d = bundle.df_1d
    thin = (df_5m is None or len(df_5m) < 20) and (df_1d is None or len(df_1d) < 30)

    if thin:
        # Explicit STUB — flat-ish probs, wide band from coarse ATR guess.
        use_5m = df_5m is not None and len(df_5m) >= 5
        stub_df = df_5m if use_5m else df_1d
        stub_n = len(stub_df) if stub_df is not None else 0
        raw_atr = _atr(stub_df, length=min(14, max(2, stub_n - 1))) if stub_n >= 3 else 0.0
        # Daily bars need the same daily→5m conversion as the heuristic path.
        atr_5m = raw_atr if use_5m else _atr_5m_from_daily(raw_atr)
        if atr_5m <= 0:
            atr_5m = price * 0.008
        atr_1h = _band_1h_from_atr_5m(atr_5m)
        p10, p50, p90 = _clamp_price_band(
            price, price - 1.2 * atr_1h, price, price + 1.2 * atr_1h
        )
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
            p10=round(p10, 4),
            p50=round(p50, 4),
            p90=round(p90, 4),
            status="STUB",
            source_badge="STUB",
            data_source=bundle.data_source,
            basis="历史不足，仅给中性示意区间（非模型）",
            disclaimer=DISCLAIMER,
        )

    # --- Heuristic features (modest signal strength) ---
    score = 0.0
    parts: list[str] = []
    atr_5m = 0.0

    if df_5m is not None and len(df_5m) >= 24:
        close5 = df_5m["close"]
        ret_1h = _same_session_return(close5, lookback_bars=12)
        ema_fast = close5.ewm(span=8, adjust=False).mean()
        ema_slow = close5.ewm(span=21, adjust=False).mean()
        last_close = float(close5.iloc[-1])
        if not math.isfinite(last_close) or last_close == 0.0:
            return _no_forecast(
                bundle,
                as_of_iso=as_of_iso,
                as_of_et=as_of_et,
                error="K 线收盘价无效",
                error_code="NO_DATA",
            )
        ema_gap_raw = (float(ema_fast.iloc[-1]) - float(ema_slow.iloc[-1])) / last_close
        mom = _clip((ret_1h if ret_1h is not None else 0.0) / 0.008, -1.5, 1.5)
        trend = _clip(ema_gap_raw / 0.004, -1.5, 1.5)
        if mom is None or trend is None:
            logger.warning("[NO_FORECAST] non-finite 5m features for %s", bundle.symbol)
            return _no_forecast(
                bundle,
                as_of_iso=as_of_iso,
                as_of_et=as_of_et,
                error="行情特征含缺失值，无法估计",
                error_code="NO_DATA",
            )
        score += 0.55 * mom + 0.45 * trend
        parts.append("5m 动量与均线")
        atr_5m = _atr(df_5m, 14)

    if df_1d is not None and len(df_1d) >= 55:
        close_d = df_1d["close"]
        last_d = float(close_d.iloc[-1])
        if not math.isfinite(last_d) or last_d == 0.0:
            return _no_forecast(
                bundle,
                as_of_iso=as_of_iso,
                as_of_et=as_of_et,
                error="日线收盘价无效",
                error_code="NO_DATA",
            )
        ema20 = close_d.ewm(span=20, adjust=False).mean()
        ema50 = close_d.ewm(span=50, adjust=False).mean()
        daily_gap_raw = (float(ema20.iloc[-1]) - float(ema50.iloc[-1])) / last_d
        daily_ret_raw = (
            float(close_d.iloc[-1]) / float(close_d.iloc[-6]) - 1.0 if len(close_d) >= 6 else 0.0
        )
        daily_gap = _clip(daily_gap_raw / 0.02, -1.2, 1.2)
        daily_ret = _clip(daily_ret_raw / 0.03, -1.2, 1.2)
        if daily_gap is None or daily_ret is None:
            logger.warning("[NO_FORECAST] non-finite daily features for %s", bundle.symbol)
            return _no_forecast(
                bundle,
                as_of_iso=as_of_iso,
                as_of_et=as_of_et,
                error="行情特征含缺失值，无法估计",
                error_code="NO_DATA",
            )
        score += 0.35 * daily_gap
        score += 0.25 * daily_ret
        parts.append("日线趋势")
        if atr_5m <= 0:
            atr_5m = _atr_5m_from_daily(_atr(df_1d, 14))

    if atr_5m <= 0:
        atr_5m = price * 0.006

    atr_1h = _band_1h_from_atr_5m(atr_5m)

    # Soft logits → probs. Cap extremity so we never look "sure".
    score_c = _clip(score, -1.8, 1.8)
    if score_c is None:
        return _no_forecast(
            bundle,
            as_of_iso=as_of_iso,
            as_of_et=as_of_et,
            error="行情特征含缺失值，无法估计",
            error_code="NO_DATA",
        )
    score = score_c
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

    # Price band: ~1h horizon = 5m ATR * sqrt(12); skew p50 slightly with score.
    skew = 0.35 * score * atr_1h
    p10, p50, p90 = _clamp_price_band(
        price,
        price - 1.6 * atr_1h + min(0.0, skew),
        price + skew,
        price + 1.6 * atr_1h + max(0.0, skew),
    )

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
