"""Unified MTF/ICT parameter single source (strategy-aligned)."""

from __future__ import annotations

from dataclasses import dataclass, asdict


@dataclass(frozen=True)
class SignalRules:
    """Single source of truth for scanner / Pine-aligned thresholds."""

    ema_fast: int = 20
    ema_slow: int = 50
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    atr_len: int = 14
    ob_lookback: int = 20
    disp_mult_qqq: float = 1.8
    disp_mult_default: float = 1.5
    kdj_len: int = 9
    kdj_gold_j_max: float = 25.0
    kdj_dead_j_min: float = 75.0
    vwap_atr_band: float = 0.8
    vol_mult: float = 1.2
    squeeze_bb_mult: float = 2.0
    squeeze_kc_mult: float = 1.5
    scan_window_start: tuple[int, int] = (9, 50)
    scan_window_end: tuple[int, int] = (11, 30)
    entry_window_start: tuple[int, int] = (9, 45)
    entry_window_end: tuple[int, int] = (14, 30)
    force_flat_et: tuple[int, int] = (15, 45)
    max_trades_per_symbol_per_day: int = 1
    max_trades_global_per_day: int = 2

    def disp_mult_for(self, symbol: str) -> float:
        return self.disp_mult_qqq if symbol.upper() == "QQQ" else self.disp_mult_default

    def as_dict(self) -> dict:
        return asdict(self)


DEFAULT_RULES = SignalRules()
