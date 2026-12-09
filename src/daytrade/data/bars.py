"""Any-ticker OHLCV fetch with short TTL cache.

Alpaca IEX is preferred when keys exist; yfinance is an explicit fallback.
Never invent bars — callers must handle missing data honestly.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

ET_TZ = ZoneInfo("America/New_York")
logger = logging.getLogger("daytrade.data.bars")

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_CACHE_TTL_SEC = float(os.getenv("BARS_CACHE_TTL_SEC", "90"))
_cache_lock = threading.Lock()
_bars_cache: dict[str, tuple[float, "BarsBundle"]] = {}


@dataclass
class BarsBundle:
    symbol: str
    df_1d: pd.DataFrame
    df_5m: pd.DataFrame
    data_source: str  # alpaca | yfinance
    as_of: datetime
    last_price: float
    error: str | None = None
    # NO_DATA = unknown / empty ticker; PROVIDER_ERROR = upstream outage/exception
    error_code: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.last_price > 0 and (
            not self.df_1d.empty or not self.df_5m.empty
        )


def normalize_symbol(raw: str | None) -> str | None:
    """Uppercase + strip; reject empty / illegal ticker shapes."""
    if raw is None:
        return None
    symbol = str(raw).strip().upper()
    if not symbol or not _SYMBOL_RE.match(symbol):
        return None
    return symbol


def _empty_ohlcv() -> pd.DataFrame:
    return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])


def _cache_get(symbol: str) -> BarsBundle | None:
    with _cache_lock:
        hit = _bars_cache.get(symbol)
        if not hit:
            return None
        ts, bundle = hit
        if time.monotonic() - ts > _CACHE_TTL_SEC:
            _bars_cache.pop(symbol, None)
            return None
        return bundle


def _cache_set(symbol: str, bundle: BarsBundle) -> None:
    with _cache_lock:
        _bars_cache[symbol] = (time.monotonic(), bundle)


def clear_bars_cache() -> None:
    with _cache_lock:
        _bars_cache.clear()


def _from_alpaca(symbol: str, api_key: str, api_secret: str) -> BarsBundle:
    from daytrade.signal.scanner import fetch_alpaca_bars

    df_1d, df_5m = fetch_alpaca_bars(symbol, api_key, api_secret)
    if df_1d is None:
        df_1d = _empty_ohlcv()
    if df_5m is None:
        df_5m = _empty_ohlcv()
    if df_1d.empty and df_5m.empty:
        return BarsBundle(
            symbol=symbol,
            df_1d=_empty_ohlcv(),
            df_5m=_empty_ohlcv(),
            data_source="alpaca",
            as_of=datetime.now(ET_TZ),
            last_price=0.0,
            error="Alpaca 未返回该代码的行情",
            error_code="NO_DATA",
        )
    last = float(df_5m["close"].iloc[-1]) if not df_5m.empty else float(df_1d["close"].iloc[-1])
    as_of = df_5m.index[-1].to_pydatetime() if not df_5m.empty else df_1d.index[-1].to_pydatetime()
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=ET_TZ)
    return BarsBundle(
        symbol=symbol,
        df_1d=df_1d,
        df_5m=df_5m,
        data_source="alpaca",
        as_of=as_of,
        last_price=last,
        error=None,
    )


def _from_yfinance(symbol: str) -> BarsBundle:
    import yfinance as yf

    ticker = yf.Ticker(symbol)
    df_1d = ticker.history(period="6mo", interval="1d", auto_adjust=True)
    df_5m = ticker.history(period="5d", interval="5m", auto_adjust=True)

    def _normalize(df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return _empty_ohlcv()
        out = df.rename(
            columns={
                "Open": "open",
                "High": "high",
                "Low": "low",
                "Close": "close",
                "Volume": "volume",
            }
        )
        cols = [c for c in ["open", "high", "low", "close", "volume"] if c in out.columns]
        out = out[cols].copy()
        if out.index.tzinfo is None:
            out.index = out.index.tz_localize(ET_TZ)
        else:
            out.index = out.index.tz_convert(ET_TZ)
        return out

    df_1d = _normalize(df_1d)
    df_5m = _normalize(df_5m)
    if df_1d.empty and df_5m.empty:
        return BarsBundle(
            symbol=symbol,
            df_1d=_empty_ohlcv(),
            df_5m=_empty_ohlcv(),
            data_source="yfinance",
            as_of=datetime.now(ET_TZ),
            last_price=0.0,
            error="找不到该代码或暂无行情数据",
            error_code="NO_DATA",
        )
    last = float(df_5m["close"].iloc[-1]) if not df_5m.empty else float(df_1d["close"].iloc[-1])
    as_of = df_5m.index[-1].to_pydatetime() if not df_5m.empty else df_1d.index[-1].to_pydatetime()
    return BarsBundle(
        symbol=symbol,
        df_1d=df_1d,
        df_5m=df_5m,
        data_source="yfinance",
        as_of=as_of,
        last_price=last,
        error=None,
    )


def fetch_symbol_bars(
    symbol: str,
    *,
    api_key: str | None = None,
    api_secret: str | None = None,
    use_cache: bool = True,
) -> BarsBundle:
    """Fetch daily + 5m bars. Alpaca first when keys present; else yfinance."""
    symbol = normalize_symbol(symbol) or ""
    if not symbol:
        return BarsBundle(
            symbol="",
            df_1d=_empty_ohlcv(),
            df_5m=_empty_ohlcv(),
            data_source="none",
            as_of=datetime.now(ET_TZ),
            last_price=0.0,
            error="无效的股票代码",
            error_code="INVALID_SYMBOL",
        )

    if use_cache:
        cached = _cache_get(symbol)
        if cached is not None:
            return cached

    key = api_key if api_key is not None else os.getenv("ALPACA_API_KEY", "")
    secret = api_secret if api_secret is not None else os.getenv("ALPACA_API_SECRET", "")

    bundle: BarsBundle | None = None
    if key and secret:
        try:
            bundle = _from_alpaca(symbol, key, secret)
            if bundle.ok:
                if use_cache:
                    _cache_set(symbol, bundle)
                return bundle
            logger.info("Alpaca miss for %s (%s); trying yfinance", symbol, bundle.error)
        except Exception as exc:  # noqa: BLE001 — fall soft to yfinance
            logger.warning("Alpaca fetch failed for %s: %s; falling back to yfinance", symbol, exc)

    try:
        bundle = _from_yfinance(symbol)
    except Exception as exc:  # noqa: BLE001
        logger.exception("yfinance fetch failed for %s", symbol)
        bundle = BarsBundle(
            symbol=symbol,
            df_1d=_empty_ohlcv(),
            df_5m=_empty_ohlcv(),
            data_source="yfinance",
            as_of=datetime.now(ET_TZ),
            last_price=0.0,
            error=f"行情拉取失败：{exc}",
            error_code="PROVIDER_ERROR",
        )

    if bundle.ok and use_cache:
        _cache_set(symbol, bundle)
    return bundle
