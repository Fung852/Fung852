"""Alpaca MTF/ICT scanner (migrated from local_alpaca_scanner)."""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from daytrade.signal.rules import DEFAULT_RULES, SignalRules

ET_TZ = ZoneInfo("America/New_York")


def load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def fetch_alpaca_bars(symbol: str, api_key: str, api_secret: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """透過 alpaca-py 拉取 1D (120 日) 與 5m (15 日 RTH) K 線。"""
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.enums import DataFeed
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    client = StockHistoricalDataClient(api_key=api_key, secret_key=api_secret)
    now_et = datetime.now(ET_TZ)

    req_1d = StockBarsRequest(
        symbol_or_symbols=[symbol],
        timeframe=TimeFrame.Day,
        start=now_et - timedelta(days=180),
        end=now_et,
        feed=DataFeed.IEX,
    )
    df_1d = client.get_stock_bars(req_1d).df
    if isinstance(df_1d.index, pd.MultiIndex):
        df_1d = df_1d.xs(symbol, level="symbol")
    df_1d.index = df_1d.index.tz_convert(ET_TZ)

    req_5m = StockBarsRequest(
        symbol_or_symbols=[symbol],
        timeframe=TimeFrame(5, TimeFrameUnit.Minute),
        start=now_et - timedelta(days=15),
        end=now_et,
        feed=DataFeed.IEX,
    )
    df_5m = client.get_stock_bars(req_5m).df
    if isinstance(df_5m.index, pd.MultiIndex):
        df_5m = df_5m.xs(symbol, level="symbol")
    df_5m.index = df_5m.index.tz_convert(ET_TZ)
    df_5m = df_5m.between_time("09:30", "15:59")
    return df_1d[["open", "high", "low", "close", "volume"]], df_5m[["open", "high", "low", "close", "volume"]]


def evaluate_latest_signal(
    symbol: str,
    df_1d: pd.DataFrame,
    df_5m: pd.DataFrame,
    disp_mult: float | None = None,
    rules: SignalRules = DEFAULT_RULES,
) -> dict | None:
    """計算無重繪 1D EMA/MACD + 1H ICT OB + 5m TTM Squeeze/RangeFilter/KDJ/VWAP/ATR。"""
    if len(df_1d) < 55 or len(df_5m) < 60:
        return None

    if disp_mult is None:
        disp_mult = rules.disp_mult_for(symbol)

    d = df_1d.copy()
    d["ema20"] = d["close"].ewm(span=rules.ema_fast, adjust=False).mean()
    d["ema50"] = d["close"].ewm(span=rules.ema_slow, adjust=False).mean()
    macd_d = d["close"].ewm(span=rules.macd_fast, adjust=False).mean() - d["close"].ewm(
        span=rules.macd_slow, adjust=False
    ).mean()
    sig_d = macd_d.ewm(span=rules.macd_signal, adjust=False).mean()
    macro_bull = bool(
        (d["ema20"].iloc[-2] > d["ema50"].iloc[-2])
        and (macd_d.iloc[-2] > 0)
        and (macd_d.iloc[-2] > sig_d.iloc[-2])
    )
    macro_bear = bool(
        (d["ema20"].iloc[-2] < d["ema50"].iloc[-2])
        and (macd_d.iloc[-2] < 0)
        and (macd_d.iloc[-2] < sig_d.iloc[-2])
    )
    if not (macro_bull or macro_bear):
        return None

    h = (
        df_5m.resample("60min", offset="30min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna()
    )
    tr_h = pd.concat(
        [
            h["high"] - h["low"],
            (h["high"] - h["close"].shift(1)).abs(),
            (h["low"] - h["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    h["atr14"] = tr_h.rolling(rules.atr_len).mean()

    bull_ob_hi, bull_ob_lo, bull_age = np.nan, np.nan, 0
    bear_ob_hi, bear_ob_lo, bear_age = np.nan, np.nan, 0
    for i in range(2, len(h)):
        bull_age += 1
        bear_age += 1
        if bull_age > rules.ob_lookback:
            bull_ob_hi, bull_ob_lo = np.nan, np.nan
        if bear_age > rules.ob_lookback:
            bear_ob_hi, bear_ob_lo = np.nan, np.nan
        o1, c1, atr1 = h["open"].iloc[i - 1], h["close"].iloc[i - 1], h["atr14"].iloc[i - 1]
        o2, h2, l2, c2 = h["open"].iloc[i - 2], h["high"].iloc[i - 2], h["low"].iloc[i - 2], h["close"].iloc[i - 2]
        if pd.notna(atr1):
            if (c2 < o2) and (c1 > o1) and ((c1 - o1) > disp_mult * atr1):
                bull_ob_hi, bull_ob_lo, bull_age = h2, l2, 0
            if (c2 > o2) and (c1 < o1) and ((o1 - c1) > disp_mult * atr1):
                bear_ob_hi, bear_ob_lo, bear_age = h2, l2, 0
        if pd.notna(bull_ob_lo) and c1 < bull_ob_lo:
            bull_ob_hi, bull_ob_lo = np.nan, np.nan
        if pd.notna(bear_ob_hi) and c1 > bear_ob_hi:
            bear_ob_hi, bear_ob_lo = np.nan, np.nan

    m5 = df_5m.copy()
    m5["date"] = m5.index.date
    tp = (m5["high"] + m5["low"] + m5["close"]) / 3.0
    m5["vwap"] = (tp * m5["volume"]).groupby(m5["date"]).cumsum() / m5["volume"].groupby(
        m5["date"]
    ).cumsum().replace(0, np.nan)

    tr5 = pd.concat(
        [
            m5["high"] - m5["low"],
            (m5["high"] - m5["close"].shift(1)).abs(),
            (m5["low"] - m5["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    m5["atr5m"] = tr5.rolling(rules.atr_len).mean()

    basis = m5["close"].rolling(20).mean()
    std20 = m5["close"].rolling(20).std(ddof=0)
    kc_rng = rules.squeeze_kc_mult * tr5.rolling(20).mean()
    sqz_on = ((basis - rules.squeeze_bb_mult * std20) > (basis - kc_rng)) & (
        (basis + rules.squeeze_bb_mult * std20) < (basis + kc_rng)
    )

    low9 = m5["low"].rolling(rules.kdj_len).min()
    high9 = m5["high"].rolling(rules.kdj_len).max()
    rsv = np.where(high9 != low9, 100.0 * (m5["close"] - low9) / (high9 - low9), 50.0)
    k_arr = np.full(len(m5), 50.0)
    d_arr = np.full(len(m5), 50.0)
    for i in range(1, len(m5)):
        k_arr[i] = (2.0 / 3.0) * k_arr[i - 1] + (1.0 / 3.0) * rsv[i]
        d_arr[i] = (2.0 / 3.0) * d_arr[i - 1] + (1.0 / 3.0) * k_arr[i]
    j_arr = 3.0 * k_arr - 2.0 * d_arr

    macd5 = m5["close"].ewm(span=rules.macd_fast, adjust=False).mean() - m5["close"].ewm(
        span=rules.macd_slow, adjust=False
    ).mean()
    hist5 = macd5 - macd5.ewm(span=rules.macd_signal, adjust=False).mean()
    vol_sma20 = m5["volume"].rolling(20).mean()

    c = float(m5["close"].iloc[-1])
    l_px = float(m5["low"].iloc[-1])
    h_px = float(m5["high"].iloc[-1])
    vwap_val = float(m5["vwap"].iloc[-1])
    atr_val = float(m5["atr5m"].iloc[-1])
    vol_ok = bool(m5["volume"].iloc[-1] > rules.vol_mult * vol_sma20.iloc[-1])
    sqz_released = bool(not sqz_on.iloc[-1])

    kdj_gold = (
        (k_arr[-1] > d_arr[-1])
        and (k_arr[-2] <= d_arr[-2])
        and (j_arr[-2] < rules.kdj_gold_j_max)
    )
    kdj_dead = (
        (k_arr[-1] < d_arr[-1])
        and (k_arr[-2] >= d_arr[-2])
        and (j_arr[-2] > rules.kdj_dead_j_min)
    )
    macd_bull = hist5.iloc[-1] > hist5.iloc[-2]
    macd_bear = hist5.iloc[-1] < hist5.iloc[-2]

    in_bull_ob = pd.notna(bull_ob_lo) and (l_px <= bull_ob_hi) and (c >= bull_ob_lo)
    in_bear_ob = pd.notna(bear_ob_hi) and (h_px >= bear_ob_lo) and (c <= bear_ob_hi)
    vwap_bull_ok = (c > vwap_val) and ((c - vwap_val) <= rules.vwap_atr_band * atr_val)
    vwap_bear_ok = (c < vwap_val) and ((vwap_val - c) <= rules.vwap_atr_band * atr_val)

    side = None
    ob_hi, ob_lo = c, c
    if macro_bull and in_bull_ob and kdj_gold and macd_bull and vwap_bull_ok and vol_ok and sqz_released:
        side = "LONG_CALL"
        ob_hi, ob_lo = float(bull_ob_hi), float(bull_ob_lo)
    elif macro_bear and in_bear_ob and kdj_dead and macd_bear and vwap_bear_ok and vol_ok and sqz_released:
        side = "LONG_PUT"
        ob_hi, ob_lo = float(bear_ob_hi), float(bear_ob_lo)

    if side is None:
        return None

    return {
        "ticker": symbol,
        "side": side,
        "price": round(c, 2),
        "atr_5m": round(atr_val, 4),
        "vwap": round(vwap_val, 2),
        "ob_high": round(ob_hi, 2),
        "ob_low": round(ob_lo, 2),
        "kdj_j": round(float(j_arr[-1]), 2),
        "timestamp": int(time.time() * 1000),
    }


def post_to_local_webhook(payload: dict, webhook_url: str, secret: str) -> dict:
    body = {**payload, "secret": secret}
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def sleep_until_next_5m() -> None:
    now = datetime.now(ET_TZ)
    next_min = ((now.minute // 5) + 1) * 5
    target = now.replace(minute=0, second=3, microsecond=0) + timedelta(minutes=next_min)
    wait_sec = max(1.0, (target - now).total_seconds())
    time.sleep(wait_sec)


if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description="Zero-cost local Alpaca 5m scanner replacing TradingView Webhooks")
    parser.add_argument("--symbols", nargs="+", default=["QQQ", "SPY"])
    parser.add_argument("--once", action="store_true", help="掃描一次即結束")
    parser.add_argument("--self-test", action="store_true", help="離線測試指標計算管線")
    args = parser.parse_args()

    webhook_url = f"http://127.0.0.1:{os.getenv('WEBHOOK_PORT', '8000')}/webhook/tv-0dte"
    secret = os.getenv("WEBHOOK_SECRET", "YOUR_WEBHOOK_SECRET")
    api_key = os.getenv("ALPACA_API_KEY", "")
    api_secret = os.getenv("ALPACA_API_SECRET", "")

    if args.self_test:
        np.random.seed(1)
        d_idx = pd.date_range("2026-07-01", periods=90, freq="B", tz=ET_TZ)
        px_d = 650.0 * np.exp(np.cumsum(np.random.normal(0.0005, 0.01, len(d_idx))))
        df_d = pd.DataFrame(
            {"open": px_d, "high": px_d * 1.005, "low": px_d * 0.995, "close": px_d, "volume": 1e7},
            index=d_idx,
        )
        m_idx = pd.date_range("2026-11-10 09:30", periods=400, freq="5min", tz=ET_TZ)
        m_idx = m_idx[(m_idx.time >= pd.Timestamp("09:30").time()) & (m_idx.time <= pd.Timestamp("15:59").time())]
        px_m = 665.0 * np.exp(np.cumsum(np.random.normal(0.0, 0.001, len(m_idx))))
        df_m = pd.DataFrame(
            {"open": px_m, "high": px_m * 1.001, "low": px_m * 0.999, "close": px_m, "volume": 2e5},
            index=m_idx,
        )
        res = evaluate_latest_signal("QQQ", df_d, df_m, disp_mult=1.8)
        print("[SELF-TEST] Pipeline OK. Sample signal:", res)
        raise SystemExit(0)

    traded_today: dict[str, object] = {}
    print(f"[SCANNER] Started for {args.symbols} -> {webhook_url}")
    while True:
        now_et = datetime.now(ET_TZ)
        today = now_et.date()
        in_window = (now_et.time() >= pd.Timestamp("09:50").time()) and (
            now_et.time() <= pd.Timestamp("11:30").time()
        )

        if in_window or args.once:
            for sym in args.symbols:
                if traded_today.get(sym) == today and not args.once:
                    continue
                try:
                    df_1d, df_5m = fetch_alpaca_bars(sym, api_key, api_secret)
                    sig = evaluate_latest_signal(sym, df_1d, df_5m)
                    print(
                        f"[{now_et.strftime('%H:%M:%S')} ET] {sym} -> "
                        f"{'SIGNAL ' + sig['side'] if sig else 'No trigger'}"
                    )
                    if sig:
                        resp = post_to_local_webhook(sig, webhook_url, secret)
                        print(f"[WEBHOOK RESP] {sym}: {resp}")
                        if resp.get("status") == "accepted":
                            traded_today[sym] = today
                except Exception as exc:
                    print(f"[ERR] {sym}: {exc}")

        if args.once:
            break
        sleep_until_next_5m()
