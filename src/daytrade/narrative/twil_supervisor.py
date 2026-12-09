"""TwIL-8B macro risk supervisor (migrated from twil8b_supervisor)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Literal

from pydantic import BaseModel, Field

TWIL8B_API_URL = os.getenv("TWIL8B_API_URL", "http://127.0.0.1:8080/v1/chat/completions")
TWIL8B_MODEL = os.getenv("TWIL8B_MODEL", "webAI-Official/TwIL-8B")
TWIL8B_TIMEOUT = float(os.getenv("TWIL8B_TIMEOUT_SEC", "4.0"))


class MacroRiskVerdict(BaseModel):
    blackout: bool = Field(..., description="是否因重大宏觀數據/黑天鵝事件強制空倉")
    tail_risk: Literal["LOW", "MED", "HIGH"] = Field(..., description="當日尾端風險等級")
    size_multiplier: float = Field(..., ge=0.0, le=1.0, description="建議倉位乘數 (0.0 至 1.0)")
    preferred_regime: Literal["DIRECTIONAL", "RANGE", "FLAT"] = Field(..., description="建議策略型態")
    reason: str = Field(..., max_length=160, description="簡短風控依據")


SYSTEM_PROMPT = (
    "You are a quantitative 0DTE options risk supervisor. "
    "Analyze the provided market context, economic calendar events, and Kronos ensemble stats. "
    "Respond ONLY with a valid JSON object matching this exact schema: "
    '{"blackout": bool, "tail_risk": "LOW"|"MED"|"HIGH", '
    '"size_multiplier": float (0.0-1.0), '
    '"preferred_regime": "DIRECTIONAL"|"RANGE"|"FLAT", "reason": str}. '
    "Do not include markdown fences or extra commentary."
)


def evaluate_macro_risk(
    ticker: str,
    side: str,
    price: float,
    vix_or_vxn: float,
    news_headlines: list[str],
    kronos_stats: dict,
    use_mock: bool = False,
) -> MacroRiskVerdict:
    """
    透過本地 OpenAI-compatible API 呼叫 TwIL-8B，強制輸出結構化 JSON 宏觀風控判決。
    """
    if use_mock:
        return MacroRiskVerdict(
            blackout=False,
            tail_risk="MED",
            size_multiplier=1.0,
            preferred_regime="DIRECTIONAL",
            reason="Mock TwIL-8B: No imminent macro blackout; directional flow aligned.",
        )

    user_payload = {
        "ticker": ticker,
        "signal_side": side,
        "spot_price": price,
        "vol_index": vix_or_vxn,
        "kronos_ensemble": kronos_stats,
        "headlines": news_headlines[:8],
    }

    req_body = {
        "model": TWIL8B_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        "temperature": 0.1,
        "max_tokens": 256,
        "response_format": {"type": "json_object"},
    }

    req = urllib.request.Request(
        TWIL8B_API_URL,
        data=json.dumps(req_body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=TWIL8B_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        raw_content = data["choices"][0]["message"]["content"].strip()
        if raw_content.startswith("```"):
            raw_content = raw_content.strip("`").lstrip("json").strip()
        return MacroRiskVerdict(**json.loads(raw_content))
    except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError, ValueError) as exc:
        return MacroRiskVerdict(
            blackout=False,
            tail_risk="HIGH",
            size_multiplier=0.5,
            preferred_regime="DIRECTIONAL",
            reason=f"TwIL-8B fallback ({type(exc).__name__}): halved position size.",
        )
