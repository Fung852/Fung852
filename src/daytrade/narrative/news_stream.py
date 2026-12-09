"""Alpaca news WebSocket stream (migrated from news_ws_stream)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import deque

from daytrade.narrative.twil_supervisor import MacroRiskVerdict, evaluate_macro_risk

ALPACA_WS_URL = os.getenv("ALPACA_NEWS_WS_URL", "wss://stream.data.alpaca.markets/v1beta1/news")
ALPACA_KEY = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET = os.getenv("ALPACA_API_SECRET", "")
WATCH_SYMBOLS = {"SPY", "QQQ", "NVDA", "AAPL", "MSFT", "TSLA", "META", "AMZN"}
MACRO_PATTERN = re.compile(
    r"\b(FOMC|CPI|NFP|FED|POWELL|INTEREST RATE|RATE HIKE|RATE CUT|TARIFF|GDP|PCE)\b"
)


class ZeroLatencyNewsCache:
    """常駐記憶體的零延時新聞環形緩衝區 + 背景 TwIL-8B 預先評分快取。"""

    def __init__(self, maxlen: int = 20):
        self.headlines: deque[dict] = deque(maxlen=maxlen)
        self.latest_verdict: MacroRiskVerdict = MacroRiskVerdict(
            blackout=False,
            tail_risk="LOW",
            size_multiplier=1.0,
            preferred_regime="DIRECTIONAL",
            reason="Initial state: no breaking risk event.",
        )
        self.last_updated_ts: float = time.time()

    def push_article(self, headline: str, symbols: list[str], source: str = "alpaca_ws") -> bool:
        upper_h = headline.upper()
        is_relevant = bool(set(symbols) & WATCH_SYMBOLS) or bool(MACRO_PATTERN.search(upper_h))
        if not is_relevant:
            return False
        self.headlines.appendleft(
            {
                "headline": headline,
                "symbols": symbols,
                "source": source,
                "ts": time.time(),
            }
        )
        return True

    def get_recent_headlines(self, limit: int = 8) -> list[str]:
        return [item["headline"] for item in list(self.headlines)[:limit]]

    def refresh_verdict_sync(self, ticker: str = "QQQ", price: float = 0.0, use_mock: bool = False):
        recent = self.get_recent_headlines()
        if not recent:
            return
        self.latest_verdict = evaluate_macro_risk(
            ticker=ticker,
            side="PRE_SCREEN",
            price=price,
            vix_or_vxn=22.0,
            news_headlines=recent,
            kronos_stats={},
            use_mock=use_mock,
        )
        self.last_updated_ts = time.time()


NEWS_CACHE = ZeroLatencyNewsCache()


async def run_alpaca_news_stream(use_mock_ai: bool = True):
    if not ALPACA_KEY or not ALPACA_SECRET:
        print("[NEWS_WS] 未設定 ALPACA_API_KEY / ALPACA_API_SECRET，暫不啟動即時串流。")
        return

    import websockets

    backoff = 1.0
    while True:
        try:
            async with websockets.connect(ALPACA_WS_URL, ping_interval=20, ping_timeout=10) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "action": "auth",
                            "key": ALPACA_KEY,
                            "secret": ALPACA_SECRET,
                        }
                    )
                )
                await ws.send(
                    json.dumps(
                        {
                            "action": "subscribe",
                            "news": ["*"],
                        }
                    )
                )
                backoff = 1.0
                print("[NEWS_WS] Connected to Alpaca Real-Time News WebSocket.")

                async for raw_msg in ws:
                    events = json.loads(raw_msg)
                    if not isinstance(events, list):
                        events = [events]
                    triggered = False
                    for ev in events:
                        if ev.get("T") == "n":
                            headline = ev.get("headline", "")
                            symbols = ev.get("symbols", [])
                            if NEWS_CACHE.push_article(headline, symbols):
                                triggered = True
                    if triggered:
                        await asyncio.to_thread(
                            NEWS_CACHE.refresh_verdict_sync, "QQQ", 0.0, use_mock_ai
                        )
        except Exception as exc:
            print(f"[NEWS_WS] Stream error ({exc}), reconnecting in {backoff:.1f}s...")
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 2.0)
