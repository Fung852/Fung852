"""Debit-spread pricing placeholder (Phase 0). Annotated UNPRICED + risk cap."""

from __future__ import annotations

from dataclasses import dataclass, asdict


@dataclass
class SpreadQuote:
    status: str  # UNPRICED
    action: str
    ticker: str
    contracts: int
    max_loss_usd: float
    risk_cap_usd: float
    note: str

    def as_dict(self) -> dict:
        return asdict(self)


def price_debit_spread(
    *,
    action: str,
    ticker: str,
    entry_ref: float,
    size_multiplier: float = 1.0,
    risk_budget_usd: float = 50.0,
) -> SpreadQuote:
    """Phase 0: no QuantLib. Return UNPRICED quote capped by risk_budget.

    Real strike selection / debit / Greeks arrive in Phase 2.
    """
    capped = round(risk_budget_usd * max(0.0, min(1.0, size_multiplier)), 2)
    contracts = 1 if capped > 0 else 0
    return SpreadQuote(
        status="UNPRICED",
        action=action,
        ticker=ticker,
        contracts=contracts,
        max_loss_usd=capped,
        risk_cap_usd=risk_budget_usd,
        note=(
            f"Phase0 UNPRICED placeholder @ spot={entry_ref}; "
            f"risk capped at ${capped} (budget ${risk_budget_usd}). "
            "Not a live option quote."
        ),
    )
