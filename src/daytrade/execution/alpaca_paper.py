"""Alpaca paper adapter — Phase 0 no-op / log only (no live or paper API calls)."""

from __future__ import annotations

import logging

logger = logging.getLogger("daytrade.execution.alpaca_paper")


class AlpacaPaperAdapter:
    """Interface for Alpaca paper trading. Phase 0: log-only dry-run."""

    def __init__(self, dry_run: bool = True):
        self.dry_run = dry_run
        if not dry_run:
            raise ValueError("Phase 0 forbids non-dry-run AlpacaPaperAdapter")

    def submit(self, decision: dict) -> None:
        logger.info("[PAPER-NOOP] submit decision=%s", decision)

    def flatten(self, decision: dict) -> None:
        logger.info("[PAPER-NOOP] flatten decision=%s", decision)

    def health(self) -> dict:
        return {"adapter": "alpaca_paper", "mode": "dry_run_noop", "live": False}
