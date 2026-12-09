"""Dry-run execution state machine — no live orders."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from typing import Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger("daytrade.execution.sm")
ET_TZ = ZoneInfo("America/New_York")


class OrderState(str, Enum):
    SUGGESTED = "SUGGESTED"
    PAPER_SUBMITTED = "PAPER_SUBMITTED"
    FILLED = "FILLED"
    REJECTED = "REJECTED"
    FLATTENED = "FLATTENED"


@dataclass
class ExecutionRecord:
    order_id: str
    state: OrderState
    decision: dict
    block_reason: Optional[str] = None
    history: list[dict] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    def as_dict(self) -> dict:
        d = asdict(self)
        d["state"] = self.state.value
        return d


class DryRunStateMachine:
    """SUGGESTED → PAPER_SUBMITTED → FILLED/REJECTED → FLATTENED (paper only)."""

    def __init__(self, paper_adapter=None):
        self._orders: dict[str, ExecutionRecord] = {}
        self.paper_adapter = paper_adapter

    def suggest(self, decision: dict) -> ExecutionRecord:
        now = datetime.now(ET_TZ).isoformat()
        oid = str(uuid.uuid4())
        rec = ExecutionRecord(
            order_id=oid,
            state=OrderState.SUGGESTED,
            decision=decision,
            created_at=now,
            updated_at=now,
            history=[{"state": OrderState.SUGGESTED.value, "at": now}],
        )
        self._orders[oid] = rec
        logger.info("[DRY-RUN] SUGGESTED %s %s", oid, decision.get("action"))
        return rec

    def submit_paper(self, order_id: str) -> ExecutionRecord:
        rec = self._orders[order_id]
        if rec.state != OrderState.SUGGESTED:
            raise ValueError(f"Cannot submit from state {rec.state}")
        now = datetime.now(ET_TZ).isoformat()
        if self.paper_adapter is not None:
            self.paper_adapter.submit(rec.decision)
        rec.state = OrderState.PAPER_SUBMITTED
        rec.updated_at = now
        rec.history.append({"state": OrderState.PAPER_SUBMITTED.value, "at": now})
        logger.info("[DRY-RUN] PAPER_SUBMITTED %s", order_id)
        return rec

    def fill(self, order_id: str) -> ExecutionRecord:
        rec = self._orders[order_id]
        if rec.state != OrderState.PAPER_SUBMITTED:
            raise ValueError(f"Cannot fill from state {rec.state}")
        now = datetime.now(ET_TZ).isoformat()
        rec.state = OrderState.FILLED
        rec.updated_at = now
        rec.history.append({"state": OrderState.FILLED.value, "at": now})
        logger.info("[DRY-RUN] FILLED %s", order_id)
        return rec

    def reject(self, order_id: str, block_reason: str) -> ExecutionRecord:
        rec = self._orders[order_id]
        now = datetime.now(ET_TZ).isoformat()
        rec.state = OrderState.REJECTED
        rec.block_reason = block_reason
        rec.updated_at = now
        rec.history.append(
            {"state": OrderState.REJECTED.value, "at": now, "block_reason": block_reason}
        )
        logger.info("[DRY-RUN] REJECTED %s reason=%s", order_id, block_reason)
        return rec

    def flatten(self, order_id: str) -> ExecutionRecord:
        rec = self._orders[order_id]
        if rec.state not in (OrderState.FILLED, OrderState.PAPER_SUBMITTED):
            raise ValueError(f"Cannot flatten from state {rec.state}")
        now = datetime.now(ET_TZ).isoformat()
        if self.paper_adapter is not None:
            self.paper_adapter.flatten(rec.decision)
        rec.state = OrderState.FLATTENED
        rec.updated_at = now
        rec.history.append({"state": OrderState.FLATTENED.value, "at": now})
        logger.info("[DRY-RUN] FLATTENED %s", order_id)
        return rec

    def auto_paper_path(self, decision: dict) -> ExecutionRecord:
        """Suggest → paper submit → fill (all dry-run / no broker)."""
        rec = self.suggest(decision)
        self.submit_paper(rec.order_id)
        return self.fill(rec.order_id)

    def list_orders(self) -> list[dict]:
        return [r.as_dict() for r in self._orders.values()]
