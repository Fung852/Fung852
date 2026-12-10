"""FastAPI hub for 0DTE paper skeleton (migrated from kronos_0dte_webhook).

Phase 0 safety:
- Stub Kronos marked STUB / NO_FORECAST; ALLOW_STUB_FORECAST_GATE=false blocks live edge.
- Every reject carries observable block_reason.
- Execution is dry-run state machine only (no live orders).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time as time_mod
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from daytrade.data.bars import fetch_symbol_bars, normalize_symbol
from daytrade.execution.alpaca_paper import AlpacaPaperAdapter
from daytrade.execution.state_machine import DryRunStateMachine
from daytrade.forecast.heuristic import DISCLAIMER
from daytrade.forecast.predict_engine import predict_direction
from daytrade.forecast.kronos_stub import get_forecast, stub_gate_allowed, forecast_enabled
from daytrade.forecast import kronos_infer
from daytrade.narrative.finbert_filter import filter_headlines
from daytrade.narrative.news_stream import NEWS_CACHE, run_alpaca_news_stream
from daytrade.pricing.spreads import price_debit_spread
from daytrade.risk.gates import GLOBAL_RISK_STATE, check_risk_gates
from daytrade.risk.profiles import load_risk_profile
from daytrade.signal.scanner import evaluate_latest_signal, fetch_alpaca_bars

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("daytrade.app")

ET_TZ = ZoneInfo("America/New_York")
HK_TZ = ZoneInfo("Asia/Hong_Kong")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "YOUR_WEBHOOK_SECRET")
USE_MOCK_AI = os.getenv("USE_MOCK_AI", "true").lower() == "true"
ALPACA_KEY = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET = os.getenv("ALPACA_API_SECRET", "")
RISK_PROFILE_NAME = os.getenv("RISK_PROFILE", "small_account")
US_SCAN_SYMBOLS = ["QQQ", "SPY"]
FORECAST_THRESHOLD = float(os.getenv("FORECAST_PROB_THRESHOLD", "0.65"))

SIGNAL_LOG: deque[dict] = deque(maxlen=50)
US_LATEST_SCAN: dict[str, dict] = {}
STATIC_DIR = Path(__file__).resolve().parent / "static"
DASHBOARD_PATH = STATIC_DIR / "dashboard.html"
PREDICT_PATH = STATIC_DIR / "predict.html"
PREDICT_RATE_LIMIT = int(os.getenv("PREDICT_RATE_LIMIT_PER_MIN", "30"))
# Comma-separated proxy IPs allowed to set X-Forwarded-For. Empty = never trust XFF.
_TRUST_PROXY_IPS = {
    ip.strip() for ip in os.getenv("TRUST_PROXY_IPS", "").split(",") if ip.strip()
}
_PREDICT_HITS_MAX_KEYS = int(os.getenv("PREDICT_HITS_MAX_KEYS", "4096"))
_predict_hits: dict[str, deque[float]] = {}

try:
    RISK_PROFILE = load_risk_profile(RISK_PROFILE_NAME)
except FileNotFoundError:
    RISK_PROFILE = None
    logger.warning("Risk profile %s not found; using gate defaults", RISK_PROFILE_NAME)

PAPER_ADAPTER = AlpacaPaperAdapter(dry_run=True)
EXEC_SM = DryRunStateMachine(paper_adapter=PAPER_ADAPTER)


def _log_decision(
    *,
    now_et: datetime,
    ticker: str,
    side: str,
    price: float,
    status: str,
    block_reason: str | None,
    detail: str,
    extra: dict | None = None,
) -> dict:
    entry = {
        "time_et": now_et.strftime("%H:%M:%S"),
        "ticker": ticker,
        "side": side,
        "price": price,
        "status": status,
        "block_reason": block_reason,
        "detail": detail,
    }
    if extra:
        entry.update(extra)
    SIGNAL_LOG.appendleft(entry)
    return entry


def process_signal_decision(sig_dict: dict) -> dict:
    """核心 0DTE 決策邏輯 (共用於內建掃描器與 API)。"""
    now_et = datetime.now(ET_TZ)
    ticker = sig_dict["ticker"]
    side = sig_dict["side"]
    price = float(sig_dict["price"])
    atr_5m = float(sig_dict["atr_5m"])
    ob_low = float(sig_dict["ob_low"])
    ob_high = float(sig_dict["ob_high"])

    gate = check_risk_gates(
        now_et, profile=RISK_PROFILE, state=GLOBAL_RISK_STATE, symbol=ticker
    )
    if not gate.allow:
        _log_decision(
            now_et=now_et,
            ticker=ticker,
            side=side,
            price=price,
            status="rejected",
            block_reason=gate.block_reason,
            detail=gate.detail,
        )
        return {
            "status": "rejected",
            "block_reason": gate.block_reason,
            "reason": gate.detail,
        }

    # --- Forecast gate (explicit stub / no silent fake pass) ---
    forecast = get_forecast(side=side, price=price, atr_5m=atr_5m, use_stub=True)
    forecast_meta = forecast.as_dict()

    if forecast.status == "NO_FORECAST" or not forecast_enabled():
        reason = "NO_FORECAST: forecast disabled or unavailable (fail-closed)"
        _log_decision(
            now_et=now_et,
            ticker=ticker,
            side=side,
            price=price,
            status="filtered_out",
            block_reason="NO_FORECAST",
            detail=reason,
            extra={"forecast": forecast_meta},
        )
        return {
            "status": "filtered_out",
            "block_reason": "NO_FORECAST",
            "reason": reason,
            "forecast": forecast_meta,
        }

    if forecast.status == "STUB" and not forecast.usable_as_live_gate:
        reason = (
            "STUB forecast blocked: ALLOW_STUB_FORECAST_GATE=false "
            "(stub probs are not live edge)"
        )
        _log_decision(
            now_et=now_et,
            ticker=ticker,
            side=side,
            price=price,
            status="filtered_out",
            block_reason="STUB",
            detail=reason,
            extra={"forecast": forecast_meta},
        )
        return {
            "status": "filtered_out",
            "block_reason": "STUB",
            "reason": reason,
            "forecast": forecast_meta,
        }

    # Only reached when stub gate explicitly allowed (lab mode) or future LIVE
    prob_match = (
        (side == "LONG_CALL" and forecast.prob_up >= FORECAST_THRESHOLD)
        or (side == "LONG_PUT" and forecast.prob_down >= FORECAST_THRESHOLD)
    )
    if not prob_match:
        reason = f"forecast_prob_below_threshold (<{FORECAST_THRESHOLD})"
        _log_decision(
            now_et=now_et,
            ticker=ticker,
            side=side,
            price=price,
            status="filtered_out",
            block_reason="forecast_prob_below_threshold",
            detail=reason,
            extra={"forecast": forecast_meta},
        )
        return {
            "status": "filtered_out",
            "block_reason": "forecast_prob_below_threshold",
            "reason": reason,
            "forecast": forecast_meta,
        }

    # FinBERT Phase0 passthrough (TwIL still applied for news blackout)
    _ = filter_headlines(NEWS_CACHE.get_recent_headlines())
    verdict = NEWS_CACHE.latest_verdict
    if verdict.blackout or verdict.preferred_regime == "FLAT" or verdict.size_multiplier <= 0.0:
        reason = verdict.reason
        _log_decision(
            now_et=now_et,
            ticker=ticker,
            side=side,
            price=price,
            status="rejected_by_twil8b",
            block_reason="news_blackout",
            detail=reason,
        )
        return {
            "status": "rejected_by_twil8b",
            "block_reason": "news_blackout",
            "reason": reason,
        }

    tp_price = price + 1.5 * atr_5m if side == "LONG_CALL" else price - 1.5 * atr_5m
    sl_price = (
        min(ob_low, price - 1.5 * atr_5m)
        if side == "LONG_CALL"
        else max(ob_high, price + 1.5 * atr_5m)
    )
    action = (
        "BUY_BULL_CALL_DEBIT_SPREAD" if side == "LONG_CALL" else "BUY_BEAR_PUT_DEBIT_SPREAD"
    )
    risk_budget = RISK_PROFILE.risk_budget_usd if RISK_PROFILE else 50.0
    quote = price_debit_spread(
        action=action,
        ticker=ticker,
        entry_ref=price,
        size_multiplier=verdict.size_multiplier,
        risk_budget_usd=risk_budget,
    )
    if quote.contracts <= 0:
        _log_decision(
            now_et=now_et,
            ticker=ticker,
            side=side,
            price=price,
            status="rejected",
            block_reason="risk_budget_zero",
            detail=quote.note,
        )
        return {
            "status": "rejected",
            "block_reason": "risk_budget_zero",
            "reason": quote.note,
        }

    decision = {
        "action": action,
        "ticker": ticker,
        "entry_ref": price,
        "tp_target": round(tp_price, 2),
        "sl_trigger": round(sl_price, 2),
        "size_multiplier": verdict.size_multiplier,
        "twil8b_tail_risk": verdict.tail_risk,
        "force_exit_et": "15:45",
        "forecast": forecast_meta,
        "pricing": quote.as_dict(),
        "mode": "DRY_RUN_PAPER",
    }
    exec_rec = execute_0dte_order(decision)
    GLOBAL_RISK_STATE.record_accepted(ticker)
    _log_decision(
        now_et=now_et,
        ticker=ticker,
        side=side,
        price=price,
        status="accepted",
        block_reason=None,
        detail=(
            f"TP ${decision['tp_target']} / SL ${decision['sl_trigger']} "
            f"({verdict.size_multiplier}x) UNPRICED cap ${quote.max_loss_usd}"
        ),
        extra={"order_id": exec_rec.order_id, "exec_state": exec_rec.state.value},
    )
    return {
        "status": "accepted",
        "block_reason": None,
        "decision": decision,
        "execution": exec_rec.as_dict(),
    }


def scan_us_symbols_sync() -> list[dict]:
    """透過 Alpaca 掃描 QQQ/SPY 5m K 線，免除 TradingView。"""
    results = []
    if not ALPACA_KEY or not ALPACA_SECRET:
        return [{"symbol": s, "error": "Missing ALPACA_API_KEY"} for s in US_SCAN_SYMBOLS]

    now_et = datetime.now(ET_TZ)
    for sym in US_SCAN_SYMBOLS:
        try:
            # Per-symbol daily lock (parity with standalone scanner)
            if GLOBAL_RISK_STATE.trades_by_symbol.get(sym, 0) >= (
                RISK_PROFILE.max_trades_per_symbol_per_day if RISK_PROFILE else 1
            ):
                entry = {
                    "symbol": sym,
                    "price": None,
                    "scanned_at": now_et.strftime("%H:%M:%S ET"),
                    "signal": "LOCKED_TODAY",
                    "block_reason": "max_trades_symbol",
                }
                US_LATEST_SCAN[sym] = entry
                results.append(entry)
                continue

            df_1d, df_5m = fetch_alpaca_bars(sym, ALPACA_KEY, ALPACA_SECRET)
            sig = evaluate_latest_signal(sym, df_1d, df_5m)
            last_px = round(float(df_5m["close"].iloc[-1]), 2) if not df_5m.empty else 0.0
            entry = {
                "symbol": sym,
                "price": last_px,
                "scanned_at": now_et.strftime("%H:%M:%S ET"),
                "signal": sig["side"] if sig else "NO_TRIGGER",
            }
            US_LATEST_SCAN[sym] = entry
            results.append(entry)
            if sig:
                process_signal_decision(sig)
        except Exception as exc:
            err_entry = {
                "symbol": sym,
                "error": str(exc),
                "scanned_at": now_et.strftime("%H:%M:%S ET"),
                "block_reason": "scan_error",
            }
            US_LATEST_SCAN[sym] = err_entry
            results.append(err_entry)
    return results


async def run_internal_us_scanner():
    """完全取代 TradingView：每 5 分鐘於美股黃金時段自動掃描 QQQ / SPY。"""
    while True:
        now_et = datetime.now(ET_TZ)
        in_window = (now_et.time() >= time(9, 50)) and (now_et.time() <= time(11, 30))
        if in_window:
            await asyncio.to_thread(scan_us_symbols_sync)
        next_min = ((now_et.minute // 5) + 1) * 5
        target = now_et.replace(minute=0, second=3, microsecond=0) + timedelta(minutes=next_min)
        await asyncio.sleep(max(5.0, (target - now_et).total_seconds()))


@asynccontextmanager
async def lifespan(app: FastAPI):
    t_news = asyncio.create_task(run_alpaca_news_stream(use_mock_ai=USE_MOCK_AI))
    t_scan = asyncio.create_task(run_internal_us_scanner())
    try:
        yield
    finally:
        t_news.cancel()
        t_scan.cancel()
        # wait=False: timed-out Kronos forwards must not block process exit.
        kronos_infer.shutdown_kronos_runtime(wait=False)


app = FastAPI(
    title="0DTE Fusion Paper Skeleton (Phase 0)",
    description="Paper-only dry-run. Stub Kronos blocked by default. No live orders.",
    lifespan=lifespan,
)


class TVSignal(BaseModel):
    secret: str
    ticker: str
    side: str
    price: float
    atr_5m: float
    vwap: float
    ob_high: float
    ob_low: float
    kdj_j: float
    timestamp: int


def remaining_5m_bars_to_close(now_et: datetime) -> int:
    close_dt = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
    mins = max(5, int((close_dt - now_et).total_seconds() // 60))
    return min(72, max(1, mins // 5))


def execute_0dte_order(decision: dict):
    """Dry-run only: SUGGESTED → PAPER_SUBMITTED → FILLED via state machine."""
    logger.info("[EXECUTION DRY-RUN] %s", decision)
    return EXEC_SM.auto_paper_path(decision)


def round_hk_tick(px: float, tick: float = 0.002) -> float:
    return round(round(px / tick) * tick, 3)


def analyze_hk_symbol(symbol: str) -> dict:
    import yfinance as yf

    tkr = yf.Ticker(symbol)
    df = tkr.history(period="5d", interval="5m")
    if df.empty:
        return {"symbol": symbol, "error": "No data returned"}

    close = df["Close"]
    high = df["High"]
    low = df["Low"]
    last_px = float(close.iloc[-1])

    ema5 = float(close.ewm(span=5, adjust=False).mean().iloc[-1])
    ema10 = float(close.ewm(span=10, adjust=False).mean().iloc[-1])
    ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])

    tr = pd.concat(
        [
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr5m = float(tr.rolling(14).mean().iloc[-1])
    if pd.isna(atr5m) or atr5m <= 0:
        atr5m = last_px * 0.006
    atr5m = max(atr5m, last_px * 0.006)

    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    hist = macd - macd.ewm(span=9, adjust=False).mean()
    macd_up = bool(hist.iloc[-1] > hist.iloc[-2])

    low9 = low.rolling(9).min()
    high9 = high.rolling(9).max()
    rsv = np.where(high9 != low9, 100.0 * (close - low9) / (high9 - low9), 50.0)
    k_val, d_val = 50.0, 50.0
    for r in rsv[-30:]:
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * float(r)
        d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
    j_val = 3.0 * k_val - 2.0 * d_val

    df_d = tkr.history(period="5d", interval="1d")
    prev_close = float(df_d["Close"].iloc[-2]) if len(df_d) >= 2 else float(df["Open"].iloc[0])
    chg_pct = (last_px - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0

    score = 0
    reasons = []
    if last_px > ema20:
        score += 1
        reasons.append(f"✓ 現價 {last_px:.3f} 企穩 5m EMA20 ({ema20:.3f}) 之上")
    else:
        score -= 1
        reasons.append(f"✕ 現價 {last_px:.3f} 受壓於 5m EMA20 ({ema20:.3f}) 之下")

    if ema5 > ema10:
        score += 1
        reasons.append(f"✓ 短線 EMA5 ({ema5:.3f}) > EMA10 ({ema10:.3f}) 多頭排列")
    else:
        score -= 1
        reasons.append(f"✕ 短線 EMA5 ({ema5:.3f}) < EMA10 ({ema10:.3f}) 空頭排列")

    if macd_up:
        score += 1
        reasons.append("✓ 5m MACD 動能柱向上擴張")
    else:
        score -= 1
        reasons.append("✕ 5m MACD 動能柱向下收縮")

    if k_val > d_val:
        score += 1
        warn = "（J>85 短線偏高，宜等回踩）" if j_val > 85 else ""
        reasons.append(f"✓ KDJ 金叉 (K={k_val:.1f} > D={d_val:.1f}, J={j_val:.1f}){warn}")
    else:
        score -= 1
        warn = "（J<15 超賣，防技術反抽）" if j_val < 15 else ""
        reasons.append(f"✕ KDJ 死叉 (K={k_val:.1f} < D={d_val:.1f}, J={j_val:.1f}){warn}")

    bull_pct = int(round((score + 4) / 8.0 * 100))
    if bull_pct >= 75:
        signal, dir_label = "STRONG_BULL", "強烈看漲"
    elif bull_pct >= 60:
        signal, dir_label = "LEAN_BULL", "溫和偏多"
    elif bull_pct <= 25:
        signal, dir_label = "STRONG_BEAR", "強烈看跌"
    elif bull_pct <= 40:
        signal, dir_label = "LEAN_BEAR", "溫和偏空"
    else:
        signal, dir_label = "NEUTRAL", "多空拉鋸"

    if bull_pct >= 50:
        entry_ideal = (
            round_hk_tick(min(last_px, (ema5 + ema10) / 2.0)) if j_val > 85 else round_hk_tick(last_px)
        )
        tp_price = round_hk_tick(entry_ideal + 1.5 * atr5m)
        sl_price = round_hk_tick(entry_ideal - 1.2 * atr5m)
    else:
        entry_ideal = round_hk_tick(last_px)
        tp_price = round_hk_tick(entry_ideal - 1.5 * atr5m)
        sl_price = round_hk_tick(entry_ideal + 1.2 * atr5m)

    last_bar_time = df.index[-1].tz_convert(HK_TZ).strftime("%H:%M HKT")
    return {
        "symbol": symbol,
        "price": round(last_px, 3),
        "chg_pct": round(chg_pct, 2),
        "atr_5m": round(atr5m, 4),
        "ema5": round(ema5, 3),
        "ema10": round(ema10, 3),
        "ema20": round(ema20, 3),
        "kdj_j": round(j_val, 1),
        "macd_slope": "UP" if macd_up else "DOWN",
        "bull_pct": bull_pct,
        "dir_label": dir_label,
        "signal": signal,
        "reasons": reasons,
        "horizon": "5m 級別 · 預計未來 15–45 分鐘有效",
        "last_bar_time": last_bar_time,
        "entry_price": entry_ideal,
        "tp_price": tp_price,
        "sl_price": sl_price,
        "wait_pullback": bool(bull_pct >= 60 and j_val > 85),
    }


def _client_ip(request: Request) -> str:
    """Rate-limit identity: socket peer by default.

    Forwarding headers are ignored unless the direct peer is listed in
    TRUST_PROXY_IPS. When trusted, use only the *rightmost*
    X-Forwarded-For entry (proxy-appended client). Do **not** trust
    X-Real-IP: many reverse proxies forward a client-supplied value
    unchanged, which would let attackers mint new rate-limit buckets.
    Leftmost XFF is likewise attacker-controlled.
    """
    peer = request.client.host if request.client else None
    if peer and _TRUST_PROXY_IPS and peer in _TRUST_PROXY_IPS:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            parts = [p.strip() for p in forwarded.split(",") if p.strip()]
            if parts:
                return parts[-1]
        # No usable XFF from the trusted hop → fall back to the peer itself.
        # Intentionally ignore X-Real-IP (often client-controlled).
    return peer or "unknown"


def _prune_predict_hits(now: float) -> None:
    """Drop expired windows; hard-cap key count to bound memory."""
    stale = [ip for ip, window in _predict_hits.items() if not window or now - window[-1] > 60.0]
    for ip in stale:
        _predict_hits.pop(ip, None)
    overflow = len(_predict_hits) - _PREDICT_HITS_MAX_KEYS
    if overflow <= 0:
        return
    # Evict oldest-activity keys first.
    by_age = sorted(
        _predict_hits.items(),
        key=lambda kv: kv[1][-1] if kv[1] else 0.0,
    )
    for ip, _ in by_age[:overflow]:
        _predict_hits.pop(ip, None)


def _predict_rate_ok(ip: str) -> bool:
    """Soft per-IP limit for /api/predict (default 30/min)."""
    now = time_mod.monotonic()
    _prune_predict_hits(now)
    window = _predict_hits.setdefault(ip, deque())
    while window and now - window[0] > 60.0:
        window.popleft()
    if len(window) >= PREDICT_RATE_LIMIT:
        return False
    window.append(now)
    return True


@app.get("/", response_class=HTMLResponse)
def serve_predict_home():
    """Product surface: any-ticker direction predict (mobile-friendly)."""
    if PREDICT_PATH.exists():
        return HTMLResponse(PREDICT_PATH.read_text(encoding="utf-8"))
    return HTMLResponse("<h3>predict.html not found. Visit <a href='/docs'>/docs</a></h3>")


@app.get("/dashboard", response_class=HTMLResponse)
def serve_dashboard():
    """Legacy 0DTE paper dashboard (optional backend UI)."""
    if DASHBOARD_PATH.exists():
        return HTMLResponse(DASHBOARD_PATH.read_text(encoding="utf-8"))
    return HTMLResponse("<h3>dashboard.html not found. Visit <a href='/docs'>/docs</a></h3>")


@app.get("/api/predict")
async def api_predict(request: Request, symbol: str = "", horizon: str = "1h"):
    """Any US ticker → Kronos (optional) or heuristic direction probs + p10/50/90.

    Honest badges: KRONOS / HEURISTIC / STUB / NO_FORECAST. No fake high confidence.
    Kronos timeout/unavailable → fail-soft heuristic (never silent fake Kronos probs).
    """
    if not _predict_rate_ok(_client_ip(request)):
        return JSONResponse(
            {
                "ok": False,
                "symbol": (symbol or "").strip().upper(),
                "error": "请求过于频繁，请稍后再试",
                "error_code": "RATE_LIMIT",
                "status": "NO_FORECAST",
                "disclaimer": DISCLAIMER,
            },
            status_code=429,
        )

    sym = normalize_symbol(symbol)
    if not sym:
        return JSONResponse(
            {
                "ok": False,
                "symbol": (symbol or "").strip().upper(),
                "error": "无效的股票代码",
                "error_code": "INVALID_SYMBOL",
                "status": "NO_FORECAST",
                "source_badge": "无预测",
                "disclaimer": DISCLAIMER,
            },
            status_code=400,
        )

    bundle = await asyncio.to_thread(
        fetch_symbol_bars, sym, api_key=ALPACA_KEY, api_secret=ALPACA_SECRET
    )
    prediction = await asyncio.to_thread(predict_direction, bundle, horizon=horizon)
    payload = prediction.as_dict()
    if prediction.ok:
        status = 200
    elif prediction.error_code == "PROVIDER_ERROR":
        status = 502
    elif prediction.error_code in {"NO_DATA", "INVALID_SYMBOL"}:
        status = 404 if prediction.error_code == "NO_DATA" else 400
    else:
        status = 502
    return JSONResponse(payload, status_code=status)


@app.get("/health")
def health_check():
    v = NEWS_CACHE.latest_verdict
    return {
        "status": "online",
        "mode": "paper_dry_run",
        "product": "stock_direction_web",
        "scanner": "internal_alpaca_5m",
        "allow_stub_forecast_gate": stub_gate_allowed(),
        "forecast_enabled": forecast_enabled(),
        "kronos_enabled": kronos_infer.kronos_enabled(),
        "kronos_model": kronos_infer.kronos_model_id(),
        "kronos_available": kronos_infer.kronos_available(),
        "kronos_timeout_sec": kronos_infer.kronos_timeout_sec(),
        "cached_news_count": len(NEWS_CACHE.headlines),
        "twil8b_tail_risk": v.tail_risk,
        "paper_adapter": PAPER_ADAPTER.health(),
        "predict_rate_limit_per_min": PREDICT_RATE_LIMIT,
    }


@app.post("/api/scan-us-now")
async def trigger_us_scan_now():
    results = await asyncio.to_thread(scan_us_symbols_sync)
    return JSONResponse({"results": results})


@app.get("/api/orders")
def list_dry_run_orders():
    return JSONResponse({"orders": EXEC_SM.list_orders()})


@app.get("/api/hk-etf")
def get_hk_etf_status():
    now_hk_dt = datetime.now(HK_TZ)
    now_hk = now_hk_dt.strftime("%Y-%m-%d %H:%M:%S HKT")
    t_hk = now_hk_dt.time()
    if t_hk >= time(15, 50) or t_hk < time(9, 30):
        session_note = "已過 15:50 HKT 日內強平線（建議僅作下一交易日開盤參考）"
    elif time(12, 0) <= t_hk < time(13, 0):
        session_note = "港股午休時段（13:15 HKT 復市後再觀察放量方向）"
    else:
        session_note = "港股交易時段內（訊號針對未來 15–45 分鐘有效）"

    try:
        r7226 = analyze_hk_symbol("7226.HK")
        r7552 = analyze_hk_symbol("7552.HK")
    except ImportError:
        return JSONResponse(
            {"error": "Missing yfinance. Run: python -m pip install yfinance", "hk_time": now_hk},
            status_code=500,
        )
    except Exception as exc:
        return JSONResponse({"error": str(exc), "hk_time": now_hk}, status_code=500)

    b26 = r7226.get("bull_pct", 50)
    b52 = r7552.get("bull_pct", 50)
    if b26 > b52 and b26 >= 60:
        preferred = f"偏多買 07226.HK (+2x 恒科) · 信心 {b26}%"
        pref_side = "BULL_7226"
    elif b52 > b26 and b52 >= 60:
        preferred = f"偏空買 07552.HK (-2x 恒科) · 信心 {b52}%"
        pref_side = "BULL_7552"
    else:
        preferred = f"拉鋸觀望 (7226:{b26}% vs 7552:{b52}%)"
        pref_side = "NEUTRAL"

    return JSONResponse(
        {
            "hk_time": now_hk,
            "session_note": session_note,
            "preferred_action": preferred,
            "pref_side": pref_side,
            "items": [r7226, r7552],
        }
    )


@app.get("/api/state")
def get_dashboard_state():
    now_et = datetime.now(ET_TZ)
    gate = check_risk_gates(now_et, profile=RISK_PROFILE, state=GLOBAL_RISK_STATE)
    v = NEWS_CACHE.latest_verdict
    v_dict = v.model_dump() if hasattr(v, "model_dump") else v.dict()
    headlines = [
        {
            "headline": h["headline"],
            "symbols": h.get("symbols", []),
            "time_str": datetime.fromtimestamp(h["ts"], tz=ET_TZ).strftime("%H:%M:%S ET"),
        }
        for h in list(NEWS_CACHE.headlines)
    ]
    return JSONResponse(
        {
            "status": "online",
            "mode": "paper_dry_run",
            "et_time": now_et.strftime("%Y-%m-%d %H:%M:%S"),
            "in_entry_window": gate.allow,
            "gate": gate.as_dict(),
            "allow_stub_forecast_gate": stub_gate_allowed(),
            "cached_news_count": len(NEWS_CACHE.headlines),
            "twil8b_verdict": v_dict,
            "headlines": headlines,
            "recent_signals": list(SIGNAL_LOG),
            "us_scan_status": list(US_LATEST_SCAN.values()),
            "orders": EXEC_SM.list_orders(),
        }
    )


@app.post("/webhook/tv-0dte")
async def receive_tv_signal(sig: TVSignal, background_tasks: BackgroundTasks):
    if sig.secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid secret")
    return process_signal_decision(sig.model_dump() if hasattr(sig, "model_dump") else sig.dict())


def run_5m_history_backtest(symbol: str) -> dict:
    """用真實過去 30-60 日 5m 數據回測 4 因子訊號。"""
    if symbol.endswith(".HK"):
        import yfinance as yf

        df = yf.Ticker(symbol).history(period="60d", interval="5m")
        if df.empty:
            return {"symbol": symbol, "error": "No HK history returned"}
        df = df.rename(
            columns={
                "Open": "open",
                "High": "high",
                "Low": "low",
                "Close": "close",
                "Volume": "volume",
            }
        )
    else:
        _, df = fetch_alpaca_bars(symbol, ALPACA_KEY, ALPACA_SECRET)
        if df.empty:
            return {"symbol": symbol, "error": "No US Alpaca history returned"}

    close, high, low = df["close"], df["high"], df["low"]
    ema5 = close.ewm(span=5, adjust=False).mean()
    ema10 = close.ewm(span=10, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()], axis=1
    ).max(axis=1)
    atr = np.maximum(tr.rolling(14).mean(), close * 0.006)
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    hist = macd - macd.ewm(span=9, adjust=False).mean()
    low9, high9 = low.rolling(9).min(), high.rolling(9).max()
    rsv = np.where(high9 != low9, 100.0 * (close - low9) / (high9 - low9), 50.0)
    k_arr = np.full(len(df), 50.0)
    d_arr = np.full(len(df), 50.0)
    for i in range(1, len(df)):
        k_arr[i] = (2.0 / 3.0) * k_arr[i - 1] + (1.0 / 3.0) * rsv[i]
        d_arr[i] = (2.0 / 3.0) * d_arr[i - 1] + (1.0 / 3.0) * k_arr[i]

    trades = []
    i = 30
    while i < len(df) - 12:
        score = (
            (1 if close.iloc[i] > ema20.iloc[i] else -1)
            + (1 if ema5.iloc[i] > ema10.iloc[i] else -1)
            + (1 if hist.iloc[i] > hist.iloc[i - 1] else -1)
            + (1 if k_arr[i] > d_arr[i] else -1)
        )
        if score >= 2:
            entry = float(close.iloc[i])
            a = float(atr.iloc[i])
            tp, sl = entry + 1.5 * a, entry - 1.2 * a
            exit_px = float(close.iloc[min(i + 12, len(df) - 1)])
            for j in range(i + 1, min(i + 13, len(df))):
                if float(low.iloc[j]) <= sl:
                    exit_px = sl
                    i = j
                    break
                if float(high.iloc[j]) >= tp:
                    exit_px = tp
                    i = j
                    break
            else:
                i += 12
            ret_pct = (exit_px - entry) / entry * 100.0 - 0.08
            trades.append(ret_pct)
        i += 1

    if not trades:
        return {
            "symbol": symbol,
            "trades": 0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "total_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
        }
    arr = np.array(trades)
    eq = np.cumprod(1.0 + arr / 100.0)
    peak = np.maximum.accumulate(eq)
    dd = np.min((eq - peak) / peak) * 100.0
    wins = arr[arr > 0].sum()
    losses = abs(arr[arr < 0].sum())
    return {
        "symbol": symbol,
        "bars_tested": len(df),
        "trades": len(arr),
        "win_rate_pct": round(float((arr > 0).mean() * 100.0), 2),
        "avg_ret_pct": round(float(arr.mean()), 3),
        "profit_factor": round(float(wins / losses) if losses > 0 else 9.99, 2),
        "total_return_pct": round(float((eq[-1] - 1.0) * 100.0), 2),
        "max_drawdown_pct": round(float(dd), 2),
    }


@app.get("/api/backtest")
async def api_backtest(symbol: str = "7552.HK"):
    res = await asyncio.to_thread(run_5m_history_backtest, symbol)
    return JSONResponse(res)
