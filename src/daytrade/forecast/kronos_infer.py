"""Phase 1 Kronos inference interface (not implemented in Phase 0)."""

from __future__ import annotations

from typing import Any


def infer_direction_probs(ohlcv: Any, horizon_bars: int = 12) -> dict:
    """Run real Kronos inference.

    Phase 0: intentionally unimplemented. Wire shiyu-coder/Kronos in Phase 1.
    """
    raise NotImplementedError(
        "kronos_infer.infer_direction_probs is Phase 1. "
        "Phase 0 uses daytrade.forecast.kronos_stub.get_forecast with STUB marking."
    )
