"""Economic calendar adapter interface (Phase 0: static / env-backed)."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Protocol, Iterable


class EconomicCalendar(Protocol):
    def is_blackout(self, now_et: datetime) -> tuple[bool, str | None]:
        """Return (blocked, reason) for the given ET timestamp."""
        ...


class StaticDateCalendar:
    """Simple date-set blackout (migrated MACRO_BLACKOUT_DATES + env extend)."""

    def __init__(self, dates: Iterable[str] | None = None):
        base = set(dates or {"2026-11-18", "2026-12-16"})
        extra = os.getenv("MACRO_BLACKOUT_DATES", "")
        if extra.strip():
            base |= {d.strip() for d in extra.split(",") if d.strip()}
        self.dates = base

    def is_blackout(self, now_et: datetime) -> tuple[bool, str | None]:
        date_str = now_et.strftime("%Y-%m-%d")
        if date_str in self.dates:
            return True, f"calendar_blackout:{date_str}"
        return False, None


DEFAULT_CALENDAR = StaticDateCalendar()
