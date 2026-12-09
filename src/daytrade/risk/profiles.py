"""Risk profile loader (YAML)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"


@dataclass
class RiskProfile:
    name: str
    max_risk_per_trade_pct: float = 1.0
    max_daily_risk_pct: float = 3.0
    max_drawdown_pct: float = 15.0
    max_trades_per_symbol_per_day: int = 1
    max_trades_global_per_day: int = 2
    entry_window_start: str = "09:45"
    entry_window_end: str = "14:30"
    force_flat_et: str = "15:45"
    news_fail_closed: bool = True
    forecast_fail_closed: bool = True
    allow_averaging_losers: bool = False
    risk_budget_usd: float = 50.0
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RiskProfile":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        kwargs = {k: v for k, v in data.items() if k in known and k != "extra"}
        extra = {k: v for k, v in data.items() if k not in known}
        kwargs["extra"] = extra
        return cls(**kwargs)


def load_risk_profile(name: str = "small_account", config_dir: Path | None = None) -> RiskProfile:
    root = config_dir or CONFIG_DIR
    mapping = {
        "small_account": "risk_small_account.yaml",
        "prop_default": "risk_prop_default.yaml",
        "prop": "risk_prop_default.yaml",
    }
    fname = mapping.get(name, f"risk_{name}.yaml")
    path = root / fname
    if not path.exists():
        raise FileNotFoundError(f"Risk profile not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    data.setdefault("name", name)
    return RiskProfile.from_dict(data)
