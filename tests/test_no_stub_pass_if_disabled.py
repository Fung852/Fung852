import os
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from daytrade.forecast import kronos_infer
from daytrade.forecast.kronos_stub import get_forecast, stub_gate_allowed
from daytrade.risk.gates import RiskState
from daytrade.risk.profiles import RiskProfile


ET = ZoneInfo("America/New_York")


def test_stub_gate_default_false(monkeypatch):
    monkeypatch.delenv("ALLOW_STUB_FORECAST_GATE", raising=False)
    assert stub_gate_allowed() is False


def test_stub_forecast_marked_and_not_usable(monkeypatch):
    monkeypatch.setenv("ALLOW_STUB_FORECAST_GATE", "false")
    monkeypatch.setenv("FORECAST_ENABLED", "true")
    fc = get_forecast(side="LONG_CALL", price=100.0, atr_5m=1.0, use_stub=True)
    assert fc.status == "STUB"
    assert fc.usable_as_live_gate is False
    assert fc.prob_up == 0.68  # placeholder exists but must not gate live


def test_no_forecast_when_disabled(monkeypatch):
    monkeypatch.setenv("FORECAST_ENABLED", "false")
    fc = get_forecast(side="LONG_CALL", price=100.0, atr_5m=1.0)
    assert fc.status == "NO_FORECAST"
    assert fc.usable_as_live_gate is False


def test_process_signal_blocks_stub(monkeypatch):
    monkeypatch.setenv("ALLOW_STUB_FORECAST_GATE", "false")
    monkeypatch.setenv("FORECAST_ENABLED", "true")
    monkeypatch.setenv("USE_MOCK_AI", "true")

    # Freeze clock inside entry window
    fixed = datetime(2026, 3, 10, 10, 15, tzinfo=ET)

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is not None:
                return fixed
            return fixed.replace(tzinfo=None)

    import daytrade.app as app_mod

    monkeypatch.setattr(app_mod, "datetime", _FakeDT)
    monkeypatch.setattr(app_mod, "RISK_PROFILE", RiskProfile(name="test"))
    monkeypatch.setattr(app_mod, "GLOBAL_RISK_STATE", RiskState())

    sig = {
        "ticker": "QQQ",
        "side": "LONG_CALL",
        "price": 450.0,
        "atr_5m": 1.2,
        "ob_low": 448.0,
        "ob_high": 452.0,
        "vwap": 449.0,
        "kdj_j": 20.0,
        "timestamp": 0,
    }
    result = app_mod.process_signal_decision(sig)
    assert result["status"] == "filtered_out"
    assert result["block_reason"] == "STUB"
    assert "forecast" in result
    assert result["forecast"]["status"] == "STUB"


def test_kronos_infer_disabled_is_no_forecast_not_stub(monkeypatch):
    """Phase B: disabled Kronos returns explicit NO_FORECAST (never fake probs)."""
    monkeypatch.setenv("KRONOS_ENABLED", "false")
    out = kronos_infer.infer_direction_probs(None)
    assert out["status"] == "NO_FORECAST"
    assert out["prob_up"] == 0.0
    assert out["prob_down"] == 0.0
    assert out["usable_as_live_gate"] is False
