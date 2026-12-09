from datetime import datetime
from zoneinfo import ZoneInfo

from daytrade.risk.calendar import StaticDateCalendar
from daytrade.risk.gates import RiskState, check_risk_gates
from daytrade.risk.profiles import RiskProfile

ET = ZoneInfo("America/New_York")


def test_outside_entry_window_has_block_reason():
    profile = RiskProfile(
        name="t",
        entry_window_start="09:45",
        entry_window_end="14:30",
        max_trades_global_per_day=2,
        max_trades_per_symbol_per_day=1,
    )
    now = datetime(2026, 3, 10, 9, 0, tzinfo=ET)
    gate = check_risk_gates(now, profile=profile, state=RiskState(), symbol="QQQ")
    assert gate.allow is False
    assert gate.block_reason == "outside_entry_window"


def test_calendar_blackout_block_reason():
    cal = StaticDateCalendar({"2026-03-10"})
    profile = RiskProfile(name="t")
    now = datetime(2026, 3, 10, 10, 0, tzinfo=ET)
    gate = check_risk_gates(
        now, profile=profile, calendar=cal, state=RiskState(), symbol="QQQ"
    )
    assert gate.allow is False
    assert gate.block_reason == "calendar_blackout:2026-03-10"


def test_kill_switch_block_reason():
    st = RiskState()
    st.trip_kill("daily_loss")
    now = datetime(2026, 3, 10, 10, 0, tzinfo=ET)
    gate = check_risk_gates(now, profile=RiskProfile(name="t"), state=st)
    assert gate.allow is False
    assert gate.block_reason == "kill_switch"


def test_max_trades_symbol():
    profile = RiskProfile(name="t", max_trades_per_symbol_per_day=1, max_trades_global_per_day=5)
    st = RiskState()
    now = datetime(2026, 3, 10, 10, 0, tzinfo=ET)
    st.reset_if_new_day(now)
    st.record_accepted("QQQ")
    gate = check_risk_gates(now, profile=profile, state=st, symbol="QQQ")
    assert gate.allow is False
    assert gate.block_reason == "max_trades_symbol"


def test_allow_inside_window():
    profile = RiskProfile(name="t")
    now = datetime(2026, 3, 10, 10, 15, tzinfo=ET)
    gate = check_risk_gates(now, profile=profile, state=RiskState(), symbol="SPY")
    assert gate.allow is True
    assert gate.block_reason is None
