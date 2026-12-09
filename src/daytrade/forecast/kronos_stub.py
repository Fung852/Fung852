"""Explicit Kronos stub for Phase 0.

Logs STUB on every call. Stub probabilities MUST NOT be treated as live edge
unless ALLOW_STUB_FORECAST_GATE=true (default false).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, asdict

logger = logging.getLogger("daytrade.forecast.stub")


def stub_gate_allowed() -> bool:
    return os.getenv("ALLOW_STUB_FORECAST_GATE", "false").lower() == "true"


def forecast_enabled() -> bool:
    """FORECAST_ENABLED=false → skip forecast gate with NO_FORECAST tag."""
    return os.getenv("FORECAST_ENABLED", "true").lower() == "true"


@dataclass
class StubForecast:
    source: str
    status: str  # STUB | NO_FORECAST | KRONOS (predict path) | LIVE
    p10: float
    p50: float
    p90: float
    prob_up: float
    prob_down: float
    usable_as_live_gate: bool

    def as_dict(self) -> dict:
        return asdict(self)


def get_forecast(
    *,
    side: str,
    price: float,
    atr_5m: float,
    use_stub: bool = True,
) -> StubForecast:
    """Return an explicit stub forecast. Always logs STUB when stubbed."""
    if not forecast_enabled():
        logger.warning("[NO_FORECAST] FORECAST_ENABLED=false — gate skipped / blocked by policy")
        return StubForecast(
            source="disabled",
            status="NO_FORECAST",
            p10=price,
            p50=price,
            p90=price,
            prob_up=0.0,
            prob_down=0.0,
            usable_as_live_gate=False,
        )

    if use_stub:
        # Side-conditioned placeholders — NOT model output. Marked STUB.
        prob_up = 0.68 if side == "LONG_CALL" else 0.32
        prob_down = 0.32 if side == "LONG_CALL" else 0.68
        fc = StubForecast(
            source="kronos_stub",
            status="STUB",
            p10=round(price - 2.0 * atr_5m, 2),
            p50=round(price + 0.5 * atr_5m, 2),
            p90=round(price + 2.8 * atr_5m, 2),
            prob_up=prob_up,
            prob_down=prob_down,
            usable_as_live_gate=stub_gate_allowed(),
        )
        logger.warning(
            "[STUB] Kronos stub forecast for side=%s prob_up=%.2f usable_as_live_gate=%s",
            side,
            fc.prob_up,
            fc.usable_as_live_gate,
        )
        return fc

    # Phase 0 never reaches real infer; callers should use kronos_infer in Phase 1.
    raise RuntimeError("Real Kronos requested but Phase 0 only ships stub; set use_stub=True")
