import pytest

from daytrade.execution.alpaca_paper import AlpacaPaperAdapter
from daytrade.execution.state_machine import DryRunStateMachine, OrderState


def test_auto_paper_path_states():
    sm = DryRunStateMachine(paper_adapter=AlpacaPaperAdapter(dry_run=True))
    decision = {"action": "BUY_BULL_CALL_DEBIT_SPREAD", "ticker": "QQQ"}
    rec = sm.auto_paper_path(decision)
    assert rec.state == OrderState.FILLED
    assert [h["state"] for h in rec.history] == [
        "SUGGESTED",
        "PAPER_SUBMITTED",
        "FILLED",
    ]
    assert rec.block_reason is None


def test_reject_has_block_reason():
    sm = DryRunStateMachine()
    rec = sm.suggest({"action": "X", "ticker": "SPY"})
    rejected = sm.reject(rec.order_id, "news_blackout")
    assert rejected.state == OrderState.REJECTED
    assert rejected.block_reason == "news_blackout"


def test_flatten_after_fill():
    sm = DryRunStateMachine(paper_adapter=AlpacaPaperAdapter())
    rec = sm.auto_paper_path({"action": "Y", "ticker": "QQQ"})
    flat = sm.flatten(rec.order_id)
    assert flat.state == OrderState.FLATTENED


def test_non_dry_run_adapter_forbidden():
    with pytest.raises(ValueError):
        AlpacaPaperAdapter(dry_run=False)
