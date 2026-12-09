import argparse
import numpy as np
import pandas as pd


def resample_rth_bars(df_1m: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    將 1 分鐘數據轉換為美東正規盤 (09:30 - 16:00 ET) 的 5m、1H 與 1D K 線。
    df_1m 需包含欄位: ['timestamp', 'open', 'high', 'low', 'close', 'volume']
    """
    df = df_1m.copy()
    dt = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("America/New_York")
    df["dt_et"] = dt
    df = df.set_index("dt_et").sort_index()

    # 嚴格過濾正規交易時段 (RTH: 09:30 <= t < 16:00)
    df = df.between_time("09:30", "15:59")

    agg = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }
    df_5m = df.resample("5min", label="left", closed="left").agg(agg).dropna()
    df_1h = df.resample("60min", offset="30min", label="left", closed="left").agg(agg).dropna()
    df_1d = df.resample("1D").agg(agg).dropna()
    return df_5m, df_1h, df_1d


def compute_indicators(df_5m: pd.DataFrame, df_1h: pd.DataFrame, df_1d: pd.DataFrame) -> pd.DataFrame:
    """
    完全對齊 mtf_ict_0dte_signal.pine 的無重繪多週期指標計算：
    - 1D: EMA20 / EMA50 + MACD(12, 26, 9)，使用 shift(1) 確保只讀已收盤日線
    - 1H: ICT Bullish / Bearish Order Block (位移 > 1.5 * ATR14)，含 20 根過期與失效機制
    - 5m: 當日 VWAP、KDJ(9,3,3)、MACD Histogram 與 ATR(14)
    """
    # --- 1. 宏觀趨勢層 (1D) ---
    d = df_1d.copy()
    d["ema20"] = d["close"].ewm(span=20, adjust=False).mean()
    d["ema50"] = d["close"].ewm(span=50, adjust=False).mean()
    ema12 = d["close"].ewm(span=12, adjust=False).mean()
    ema26 = d["close"].ewm(span=26, adjust=False).mean()
    d["macd"] = ema12 - ema26
    d["macd_sig"] = d["macd"].ewm(span=9, adjust=False).mean()
    d["macro_bull"] = (d["ema20"] > d["ema50"]) & (d["macd"] > 0) & (d["macd"] > d["macd_sig"])
    d["macro_bear"] = (d["ema20"] < d["ema50"]) & (d["macd"] < 0) & (d["macd"] < d["macd_sig"])
    # 防重繪：當日只讀取前一日收盤確認的 1D 狀態
    d["macro_bull"] = d["macro_bull"].shift(1, fill_value=False)
    d["macro_bear"] = d["macro_bear"].shift(1, fill_value=False)

    # --- 2. 中觀結構層 (1H ICT Order Block) ---
    h = df_1h.copy()
    tr_h = pd.concat([
        h["high"] - h["low"],
        (h["high"] - h["close"].shift(1)).abs(),
        (h["low"] - h["close"].shift(1)).abs(),
    ], axis=1).max(axis=1)
    h["atr14"] = tr_h.rolling(14).mean()

    bull_ob_hi = np.full(len(h), np.nan)
    bull_ob_lo = np.full(len(h), np.nan)
    bear_ob_hi = np.full(len(h), np.nan)
    bear_ob_lo = np.full(len(h), np.nan)

    cur_bull_hi, cur_bull_lo, bull_age = np.nan, np.nan, 0
    cur_bear_hi, cur_bear_lo, bear_age = np.nan, np.nan, 0

    for i in range(2, len(h)):
        bull_age += 1
        bear_age += 1
        if bull_age > 20:
            cur_bull_hi, cur_bull_lo = np.nan, np.nan
        if bear_age > 20:
            cur_bear_hi, cur_bear_lo = np.nan, np.nan

        # 讀取已收盤的 [i-1] 與 [i-2]
        o1, c1, atr1 = h["open"].iloc[i - 1], h["close"].iloc[i - 1], h["atr14"].iloc[i - 1]
        o2, h2, l2, c2 = h["open"].iloc[i - 2], h["high"].iloc[i - 2], h["low"].iloc[i - 2], h["close"].iloc[i - 2]

        if pd.notna(atr1):
            if (c2 < o2) and (c1 > o1) and ((c1 - o1) > 1.5 * atr1):
                cur_bull_hi, cur_bull_lo, bull_age = h2, l2, 0
            if (c2 > o2) and (c1 < o1) and ((o1 - c1) > 1.5 * atr1):
                cur_bear_hi, cur_bear_lo, bear_age = h2, l2, 0

        if pd.notna(cur_bull_lo) and c1 < cur_bull_lo:
            cur_bull_hi, cur_bull_lo = np.nan, np.nan
        if pd.notna(cur_bear_hi) and c1 > cur_bear_hi:
            cur_bear_hi, cur_bear_lo = np.nan, np.nan

        bull_ob_hi[i], bull_ob_lo[i] = cur_bull_hi, cur_bull_lo
        bear_ob_hi[i], bear_ob_lo[i] = cur_bear_hi, cur_bear_lo

    h["bull_ob_hi"], h["bull_ob_lo"] = bull_ob_hi, bull_ob_lo
    h["bear_ob_hi"], h["bear_ob_lo"] = bear_ob_hi, bear_ob_lo

    # --- 3. 微觀觸發層 (5m VWAP + KDJ + MACD + ATR) ---
    m5 = df_5m.copy()
    m5["trade_date"] = m5.index.date
    tp = (m5["high"] + m5["low"] + m5["close"]) / 3.0
    m5["vwap"] = (tp * m5["volume"]).groupby(m5["trade_date"]).cumsum() / m5["volume"].groupby(m5["trade_date"]).cumsum().replace(0, np.nan)

    tr5 = pd.concat([
        m5["high"] - m5["low"],
        (m5["high"] - m5["close"].shift(1)).abs(),
        (m5["low"] - m5["close"].shift(1)).abs(),
    ], axis=1).max(axis=1)
    m5["atr5m"] = tr5.rolling(14).mean()

    # KDJ (9, 3, 3)
    low9 = m5["low"].rolling(9).min()
    high9 = m5["high"].rolling(9).max()
    rsv = np.where(high9 != low9, 100.0 * (m5["close"] - low9) / (high9 - low9), 50.0)
    k_arr = np.full(len(m5), 50.0)
    d_arr = np.full(len(m5), 50.0)
    for i in range(1, len(m5)):
        k_arr[i] = (2.0 / 3.0) * k_arr[i - 1] + (1.0 / 3.0) * rsv[i]
        d_arr[i] = (2.0 / 3.0) * d_arr[i - 1] + (1.0 / 3.0) * k_arr[i]
    m5["k"] = k_arr
    m5["d"] = d_arr
    m5["j"] = 3.0 * k_arr - 2.0 * d_arr

    # 5m MACD Histogram
    m_e12 = m5["close"].ewm(span=12, adjust=False).mean()
    m_e26 = m5["close"].ewm(span=26, adjust=False).mean()
    m_macd = m_e12 - m_e26
    m5["hist"] = m_macd - m_macd.ewm(span=9, adjust=False).mean()

    # 對齊 1D 與 1H 至 5m (merge_asof backward 確保零未來函數)
    d_map = d[["macro_bull", "macro_bear"]].copy()
    d_map["trade_date"] = d_map.index.date
    m5 = m5.reset_index().merge(d_map, on="trade_date", how="left").set_index("dt_et")

    h_map = h[["bull_ob_hi", "bull_ob_lo", "bear_ob_hi", "bear_ob_lo"]].sort_index()
    m5 = pd.merge_asof(m5.sort_index(), h_map, left_index=True, right_index=True, direction="backward")

    # 觸發條件
    in_session = (m5.index.time >= pd.Timestamp("09:45").time()) & (m5.index.time <= pd.Timestamp("14:30").time())
    in_bull_ob = m5["bull_ob_lo"].notna() & (m5["low"] <= m5["bull_ob_hi"]) & (m5["close"] >= m5["bull_ob_lo"])
    in_bear_ob = m5["bear_ob_hi"].notna() & (m5["high"] >= m5["bear_ob_lo"]) & (m5["close"] <= m5["bear_ob_hi"])

    kdj_gold = (m5["k"] > m5["d"]) & (m5["k"].shift(1) <= m5["d"].shift(1)) & (m5["j"].shift(1) < 25.0)
    kdj_dead = (m5["k"] < m5["d"]) & (m5["k"].shift(1) >= m5["d"].shift(1)) & (m5["j"].shift(1) > 75.0)

    macd_bull = m5["hist"] > m5["hist"].shift(1)
    macd_bear = m5["hist"] < m5["hist"].shift(1)

    m5["long_sig"] = in_session & m5["macro_bull"].fillna(False) & in_bull_ob & kdj_gold & macd_bull & (m5["close"] > m5["vwap"])
    m5["short_sig"] = in_session & m5["macro_bear"].fillna(False) & in_bear_ob & kdj_dead & macd_bear & (m5["close"] < m5["vwap"])
    return m5


def run_underlying_backtest(m5: pd.DataFrame, tp_atr: float = 2.0, sl_atr: float = 1.5) -> dict:
    """
    以標的現貨/ETF 模擬 0DTE 日內規則：
    - 同日最多 1 筆訊號
    - 2.0x ATR 止盈 / 1.5x ATR 止損
    - 美東 15:45 強制平倉
    """
    trades = []
    for t_date, day_df in m5.groupby("trade_date"):
        sigs = day_df[day_df["long_sig"] | day_df["short_sig"]]
        if sigs.empty:
            continue
        entry_idx = sigs.index[0]
        row = sigs.loc[entry_idx]
        side = 1 if row["long_sig"] else -1
        entry_px = row["close"]
        atr = row["atr5m"]
        if pd.isna(atr) or atr <= 0:
            continue

        tp_px = entry_px + side * tp_atr * atr
        sl_px = entry_px - side * sl_atr * atr

        future_bars = day_df.loc[entry_idx:].iloc[1:]
        future_bars = future_bars[future_bars.index.time <= pd.Timestamp("15:45").time()]
        if future_bars.empty:
            continue

        exit_px = future_bars["close"].iloc[-1]
        exit_reason = "TIME_1545"
        for _, bar in future_bars.iterrows():
            if side == 1:
                if bar["low"] <= sl_px:
                    exit_px, exit_reason = sl_px, "SL"
                    break
                if bar["high"] >= tp_px:
                    exit_px, exit_reason = tp_px, "TP"
                    break
            else:
                if bar["high"] >= sl_px:
                    exit_px, exit_reason = sl_px, "SL"
                    break
                if bar["low"] <= tp_px:
                    exit_px, exit_reason = tp_px, "TP"
                    break

        ret_pct = side * (exit_px - entry_px) / entry_px * 100.0
        trades.append({"date": t_date, "side": side, "ret_pct": ret_pct, "reason": exit_reason})

    if not trades:
        return {"total_trades": 0}
    res = pd.DataFrame(trades)
    wins = res[res["ret_pct"] > 0]["ret_pct"]
    losses = res[res["ret_pct"] < 0]["ret_pct"]
    pf = wins.sum() / abs(losses.sum()) if len(losses) > 0 else np.inf
    return {
        "total_trades": len(res),
        "win_rate_pct": round(float((res["ret_pct"] > 0).mean() * 100), 2),
        "avg_ret_pct": round(float(res["ret_pct"].mean()), 4),
        "profit_factor": round(float(pf), 2),
        "tp_rate_pct": round(float((res["reason"] == "TP").mean() * 100), 2),
        "sl_rate_pct": round(float((res["reason"] == "SL").mean() * 100), 2),
    }


def load_hf_ohlcv_1m(symbol: str = "SPY", local_parquet: str | None = None) -> pd.DataFrame:
    """
    從 Hugging Face (mito0o852/OHLCV-1m) 或本地 Parquet 讀取 1m 數據。
    使用前請先安裝: pip install datasets huggingface_hub pyarrow
    """
    if local_parquet:
        df = pd.read_parquet(local_parquet)
    else:
        from datasets import load_dataset
        ds = load_dataset("mito0o852/OHLCV-1m", split="train", streaming=True)
        rows = [r for r in ds if r.get("symbol") == symbol]
        df = pd.DataFrame(rows)
    return df


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Back-check MTF ICT + KDJ/VWAP signals on 1m OHLCV data")
    parser.add_argument("--symbol", default="SPY")
    parser.add_argument("--parquet", default=None, help="本地 1m Parquet 路徑 (若留空則從 Hugging Face 串流讀取)")
    parser.add_argument("--self-test", action="store_true", help="使用合成 1m 測試數據驗證管線是否正常運作")
    args = parser.parse_args()

    if args.self_test:
        np.random.seed(7)
        dates = pd.date_range("2025-01-02 09:30", "2025-06-30 15:59", freq="1min", tz="America/New_York")
        dates = dates[dates.dayofweek < 5]
        dates = dates[(dates.time >= pd.Timestamp("09:30").time()) & (dates.time <= pd.Timestamp("15:59").time())]
        px = 580.0 * np.exp(np.cumsum(np.random.normal(0.00001, 0.00045, len(dates))))
        df_raw = pd.DataFrame({
            "timestamp": dates.tz_convert("UTC"),
            "open": px,
            "high": px * (1 + np.abs(np.random.normal(0, 0.0003, len(dates)))),
            "low": px * (1 - np.abs(np.random.normal(0, 0.0003, len(dates)))),
            "close": px,
            "volume": np.random.randint(50000, 300000, len(dates)),
        })
    else:
        df_raw = load_hf_ohlcv_1m(symbol=args.symbol, local_parquet=args.parquet)

    df_5m, df_1h, df_1d = resample_rth_bars(df_raw)
    m5_signals = compute_indicators(df_5m, df_1h, df_1d)
    stats = run_underlying_backtest(m5_signals)
    print(f"[{args.symbol}] MTF+ICT+KDJ/VWAP Back-Check Summary:", stats)
