"""Session / blackout / kill-switch / trade-count gates with observable block_reason."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Optional

from daytrade.risk.calendar import DEFAULT_CALENDAR, EconomicCalendar
from daytrade.risk.profiles import RiskProfile


@dataclass
class GateResult:
    allow: bool
    block_reason: Optional[str] = None
    detail: str = "OK"

    def as_dict(self) -> dict:
        return {
            "allow": self.allow,
            "block_reason": self.block_reason,
            "detail": self.detail,
        }


@dataclass
class RiskState:
    """Mutable intraday risk counters (process-local)."""

    kill_switch: bool = False
    kill_reason: str = ""
    trades_today: int = 0
    trades_by_symbol: dict[str, int] = field(default_factory=dict)
    realized_pnl_usd: float = 0.0
    day_key: str = ""

    def reset_if_new_day(self, now_et: datetime) -> None:
        key = now_et.strftime("%Y-%m-%d")
        if self.day_key != key:
            self.day_key = key
            self.trades_today = 0
            self.trades_by_symbol.clear()
            self.realized_pnl_usd = 0.0
            # kill_switch persists until operator clears; do not auto-clear

    def record_accepted(self, symbol: str) -> None:
        self.trades_today += 1
        self.trades_by_symbol[symbol] = self.trades_by_symbol.get(symbol, 0) + 1

    def trip_kill(self, reason: str) -> None:
        self.kill_switch = True
        self.kill_reason = reason


GLOBAL_RISK_STATE = RiskState()


def _parse_hhmm(s: str) -> time:
    hh, mm = s.split(":")
    return time(int(hh), int(mm))


def check_risk_gates(
    now_et: datetime,
    *,
    profile: RiskProfile | None = None,
    calendar: EconomicCalendar | None = None,
    state: RiskState | None = None,
    symbol: str | None = None,
) -> GateResult:
    """Evaluate hard gates. Every reject includes block_reason."""
    cal = calendar or DEFAULT_CALENDAR
    st = state or GLOBAL_RISK_STATE
    st.reset_if_new_day(now_et)

    if st.kill_switch:
        return GateResult(
            allow=False,
            block_reason="kill_switch",
            detail=st.kill_reason or "Kill switch active",
        )

    blocked, cal_reason = cal.is_blackout(now_et)
    if blocked:
        return GateResult(
            allow=False,
            block_reason=cal_reason or "calendar_blackout",
            detail=f"Blocked by Economic Calendar Filter ({now_et.strftime('%Y-%m-%d')})",
        )

    if profile is not None:
        start = _parse_hhmm(profile.entry_window_start)
        end = _parse_hhmm(profile.entry_window_end)
        t = now_et.time()
        if t < start or t >= end:
            return GateResult(
                allow=False,
                block_reason="outside_entry_window",
                detail=f"Outside 0DTE entry window ({t.strftime('%H:%M')} ET)",
            )
        if st.trades_today >= profile.max_trades_global_per_day:
            return GateResult(
                allow=False,
                block_reason="max_trades_global",
                detail=f"Global daily trade cap reached ({profile.max_trades_global_per_day})",
            )
        if symbol is not None:
            n = st.trades_by_symbol.get(symbol, 0)
            if n >= profile.max_trades_per_symbol_per_day:
                return GateResult(
                    allow=False,
                    block_reason="max_trades_symbol",
                    detail=f"Per-symbol daily trade cap reached for {symbol}",
                )
        return GateResult(allow=True, block_reason=None, detail="OK")

    # Legacy defaults when no profile loaded
    t = now_et.time()
    if t < time(9, 45) or t >= time(14, 30):
        return GateResult(
            allow=False,
            block_reason="outside_entry_window",
            detail=f"Outside 0DTE entry window ({t.strftime('%H:%M')} ET)",
        )
    return GateResult(allow=True, block_reason=None, detail="OK")
