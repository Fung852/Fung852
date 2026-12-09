"""FinBERT fast filter — Phase 0 passthrough; real model in Phase 1."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class FinBertScore:
    label: str  # PASS | LOW | MID | HIGH (Phase0 always PASS)
    size_mult: float
    source: str
    note: str


def score_headline(headline: str) -> FinBertScore:
    """Phase 0: passthrough — does not classify; FinBERT lands in Phase 1."""
    _ = headline
    return FinBertScore(
        label="PASS",
        size_mult=1.0,
        source="finbert_passthrough",
        note="Phase0 passthrough; no FinBERT weights loaded",
    )


def filter_headlines(headlines: list[str]) -> FinBertScore:
    """Aggregate passthrough for a batch of headlines."""
    for h in headlines:
        score_headline(h)
    return FinBertScore(
        label="PASS",
        size_mult=1.0,
        source="finbert_passthrough",
        note="Phase0 batch passthrough",
    )
