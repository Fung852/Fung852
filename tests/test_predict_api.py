"""Tests for /api/predict — any-ticker heuristic/stub direction MVP."""

from __future__ import annotations

from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from daytrade.data.bars import BarsBundle, clear_bars_cache, normalize_symbol
from daytrade.forecast.heuristic import (
    _ATR_1H_SCALE,
    _atr_5m_from_daily,
    _clip,
    _same_session_return,
    estimate_direction,
)


ET = ZoneInfo("America/New_York")


def _ohlcv(n: int = 80, start: float = 100.0, step: float = 0.1) -> pd.DataFrame:
    idx = pd.date_range("2026-01-02 09:30", periods=n, freq="5min", tz=ET)
    close = pd.Series([start + i * step for i in range(n)], index=idx)
    high = close + 0.2
    low = close - 0.2
    open_ = close.shift(1).fillna(close.iloc[0])
    vol = pd.Series([1_000_000] * n, index=idx)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol}
    )


def _ohlcv_two_sessions() -> pd.DataFrame:
    """Previous RTH close then next-day open — overnight gap for lookback tests."""
    day1 = pd.date_range("2026-01-02 15:00", periods=6, freq="5min", tz=ET)
    day2 = pd.date_range("2026-01-05 09:30", periods=6, freq="5min", tz=ET)
    idx = day1.union(day2)
    # Day1 ~100, day2 opens at 110 (gap) then drifts
    closes = [100.0] * 6 + [110.0, 110.2, 110.4, 110.6, 110.8, 111.0]
    close = pd.Series(closes, index=idx)
    return pd.DataFrame(
        {
            "open": close.shift(1).fillna(100.0),
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": [1_000_000] * len(idx),
        }
    )


def test_normalize_symbol():
    assert normalize_symbol(" aapl ") == "AAPL"
    assert normalize_symbol("BRK.B") == "BRK.B"
    assert normalize_symbol("") is None
    assert normalize_symbol("bad ticker!") is None
    assert normalize_symbol(None) is None


def test_heuristic_from_bars_is_calibrated():
    df_5m = _ohlcv(80, start=100.0, step=0.15)  # mild uptrend
    df_1d = _ohlcv(60, start=90.0, step=0.4)
    # daily needs day frequency-ish; reuse values is fine for unit test
    bundle = BarsBundle(
        symbol="TEST",
        df_1d=df_1d,
        df_5m=df_5m,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(df_5m["close"].iloc[-1]),
    )
    pred = estimate_direction(bundle)
    assert pred.ok is True
    assert pred.status == "HEURISTIC"
    assert pred.source_badge == "启发式"
    assert pred.prob_up + pred.prob_down + pred.prob_neutral == pytest.approx(1.0, abs=0.01)
    assert pred.prob_up <= 0.68 + 1e-9
    assert pred.prob_down <= 0.68 + 1e-9
    assert pred.p10 < pred.p50 < pred.p90
    assert "非投资建议" in pred.disclaimer


def test_thin_history_is_stub_not_fake_edge():
    df = _ohlcv(8, start=50.0, step=0.0)
    bundle = BarsBundle(
        symbol="THIN",
        df_1d=pd.DataFrame(columns=["open", "high", "low", "close", "volume"]),
        df_5m=df,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=50.0,
    )
    pred = estimate_direction(bundle)
    assert pred.ok is True
    assert pred.status == "STUB"
    assert abs(pred.prob_up - pred.prob_down) < 0.05


def test_stub_daily_atr_scaled_like_heuristic_not_multi_day_band():
    """Thin 5m + daily ATR must daily→5m before sqrt(12); p10 >= 0."""
    # Wide daily ranges (~$8 TR) would explode if treated as 5m then *sqrt(12).
    # Keep daily < 30 so the thin/stub branch is taken.
    idx = pd.date_range("2025-06-01", periods=25, freq="B", tz=ET)
    close = pd.Series([20.0 + i * 0.05 for i in range(25)], index=idx)
    df_1d = pd.DataFrame(
        {
            "open": close,
            "high": close + 4.0,
            "low": close - 4.0,
            "close": close,
            "volume": [1_000_000] * 25,
        }
    )
    df_5m = _ohlcv(3, start=float(close.iloc[-1]), step=0.0)  # <5 bars → stub uses daily ATR
    price = float(close.iloc[-1])
    bundle = BarsBundle(
        symbol="STUBD",
        df_1d=df_1d,
        df_5m=df_5m,
        data_source="fixture",
        as_of=df_1d.index[-1].to_pydatetime(),
        last_price=price,
    )
    pred = estimate_direction(bundle)
    assert pred.ok is True
    assert pred.status == "STUB"
    assert pred.p10 >= 0.0
    half = (pred.p90 - pred.p10) / 2.0
    # Unscaled bug: daily ATR(~8) * sqrt(12) * 1.2 ≈ 33 → multi-day span on a ~$21 name.
    # Correct: (8/8)*sqrt(12)*1.2 ≈ 4.2 — still modest vs price.
    assert half < price * 0.5
    expected_5m = _atr_5m_from_daily(8.0)
    assert expected_5m * _ATR_1H_SCALE * 1.2 < price


def test_missing_data_no_forecast():
    bundle = BarsBundle(
        symbol="ZZZZ",
        df_1d=pd.DataFrame(columns=["open", "high", "low", "close", "volume"]),
        df_5m=pd.DataFrame(columns=["open", "high", "low", "close", "volume"]),
        data_source="none",
        as_of=datetime.now(ET),
        last_price=0.0,
        error="找不到该代码或暂无行情数据",
        error_code="NO_DATA",
    )
    pred = estimate_direction(bundle)
    assert pred.ok is False
    assert pred.status == "NO_FORECAST"
    assert pred.error_code == "NO_DATA"


def test_clip_nan_is_none_not_bullish():
    assert _clip(float("nan"), -1.5, 1.5) is None
    assert _clip(float("inf"), -1.5, 1.5) is None
    assert _clip(0.5, -1.5, 1.5) == 0.5


def test_nan_bars_fail_soft_not_heuristic_bull():
    df_5m = _ohlcv(40, start=100.0, step=0.1)
    df_5m.loc[df_5m.index[-1], "close"] = float("nan")
    df_1d = _ohlcv(60, start=90.0, step=0.3)
    bundle = BarsBundle(
        symbol="NANX",
        df_1d=df_1d,
        df_5m=df_5m,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=100.0,
    )
    pred = estimate_direction(bundle)
    assert pred.ok is False
    assert pred.status == "NO_FORECAST"
    assert pred.error_code == "NO_DATA"
    assert pred.prob_up == 0.0


def test_same_session_return_ignores_overnight_gap():
    df = _ohlcv_two_sessions()
    ret = _same_session_return(df["close"], lookback_bars=12)
    assert ret is not None
    # Anchored at day2 open 110 → last 111, not day1 100.
    assert ret == pytest.approx(111.0 / 110.0 - 1.0, abs=1e-9)
    # Must not look like the +11% gap as a 1h move.
    assert abs(ret) < 0.05


def test_hourly_band_scales_5m_atr():
    df_5m = _ohlcv(80, start=100.0, step=0.0)
    # Force a known ATR-ish range via high/low width already 0.4
    df_1d = _ohlcv(60, start=100.0, step=0.0)
    bundle = BarsBundle(
        symbol="BAND",
        df_1d=df_1d,
        df_5m=df_5m,
        data_source="fixture",
        as_of=df_5m.index[-1].to_pydatetime(),
        last_price=100.0,
    )
    pred = estimate_direction(bundle)
    assert pred.ok is True
    # Half-width should reflect sqrt(12) scaling vs raw 5m ATR (~0.4 TR).
    half = (pred.p90 - pred.p10) / 2.0
    assert half > 1.0  # much wider than a single 5m bar range


@pytest.fixture()
def client(monkeypatch):
    clear_bars_cache()
    import daytrade.app as app_mod

    monkeypatch.setenv("ALPACA_API_KEY", "")
    monkeypatch.setenv("ALPACA_API_SECRET", "")
    app_mod.ALPACA_KEY = ""
    app_mod.ALPACA_SECRET = ""
    app_mod._predict_hits.clear()

    df_5m = _ohlcv(60, start=180.0, step=0.05)
    df_1d = _ohlcv(60, start=150.0, step=0.3)

    def fake_fetch(symbol, api_key=None, api_secret=None, use_cache=True):
        if symbol == "BADX":
            return BarsBundle(
                symbol=symbol,
                df_1d=pd.DataFrame(columns=["open", "high", "low", "close", "volume"]),
                df_5m=pd.DataFrame(columns=["open", "high", "low", "close", "volume"]),
                data_source="yfinance",
                as_of=datetime.now(ET),
                last_price=0.0,
                error="找不到该代码或暂无行情数据",
                error_code="NO_DATA",
            )
        if symbol == "DOWN":
            return BarsBundle(
                symbol=symbol,
                df_1d=pd.DataFrame(columns=["open", "high", "low", "close", "volume"]),
                df_5m=pd.DataFrame(columns=["open", "high", "low", "close", "volume"]),
                data_source="yfinance",
                as_of=datetime.now(ET),
                last_price=0.0,
                error="行情拉取失败：upstream timeout",
                error_code="PROVIDER_ERROR",
            )
        return BarsBundle(
            symbol=symbol,
            df_1d=df_1d,
            df_5m=df_5m,
            data_source="yfinance",
            as_of=df_5m.index[-1].to_pydatetime(),
            last_price=float(df_5m["close"].iloc[-1]),
        )

    monkeypatch.setattr(app_mod, "fetch_symbol_bars", fake_fetch)
    return TestClient(app_mod.app)


def test_api_predict_ok(client):
    res = client.get("/api/predict", params={"symbol": "aapl"})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["symbol"] == "AAPL"
    assert body["status"] in {"HEURISTIC", "STUB"}
    assert body["source_badge"]
    assert "p10" in body and "p50" in body and "p90" in body
    assert body["prob_up"] <= 0.68
    assert "非投资建议" in body["disclaimer"]


def test_api_predict_invalid_symbol(client):
    res = client.get("/api/predict", params={"symbol": "!!!"})
    assert res.status_code == 400
    body = res.json()
    assert body["ok"] is False
    assert body["error_code"] == "INVALID_SYMBOL"
    assert body["status"] == "NO_FORECAST"


def test_api_predict_not_found(client):
    res = client.get("/api/predict", params={"symbol": "BADX"})
    assert res.status_code == 404
    body = res.json()
    assert body["ok"] is False
    assert body["status"] == "NO_FORECAST"
    assert body["error_code"] == "NO_DATA"


def test_api_predict_provider_error_is_502(client):
    res = client.get("/api/predict", params={"symbol": "DOWN"})
    assert res.status_code == 502
    body = res.json()
    assert body["ok"] is False
    assert body["error_code"] == "PROVIDER_ERROR"
    assert body["status"] == "NO_FORECAST"


def test_home_serves_predict_shell(client):
    res = client.get("/")
    assert res.status_code == 200
    assert "北星" in res.text
    assert "/api/predict" in res.text


def test_dashboard_still_available(client):
    res = client.get("/dashboard")
    assert res.status_code == 200


def test_spoofed_xff_does_not_bypass_rate_limit(client, monkeypatch):
    """Untrusted peers cannot mint new buckets via X-Forwarded-For."""
    import daytrade.app as app_mod

    monkeypatch.setattr(app_mod, "PREDICT_RATE_LIMIT", 3)
    monkeypatch.setattr(app_mod, "_TRUST_PROXY_IPS", set())
    monkeypatch.setattr(app_mod, "_PREDICT_HITS_MAX_KEYS", 4096)
    app_mod._predict_hits.clear()

    statuses = []
    for i in range(5):
        res = client.get(
            "/api/predict",
            params={"symbol": "AAPL"},
            headers={"X-Forwarded-For": f"203.0.113.{i}", "X-Real-IP": f"198.51.100.{i}"},
        )
        statuses.append(res.status_code)

    assert statuses[:3] == [200, 200, 200]
    assert statuses[3:] == [429, 429]
    # All hits attributed to the socket peer (testclient), not spoofed headers.
    assert list(app_mod._predict_hits.keys()) == ["testclient"]
    assert len(app_mod._predict_hits["testclient"]) == 3


def test_predict_hits_hard_cap_evicts(monkeypatch):
    import daytrade.app as app_mod

    monkeypatch.setattr(app_mod, "_PREDICT_HITS_MAX_KEYS", 2)
    app_mod._predict_hits.clear()
    now = 1_000_000.0
    app_mod._predict_hits["a"] = deque([now - 10])
    app_mod._predict_hits["b"] = deque([now - 5])
    app_mod._predict_hits["c"] = deque([now - 1])
    app_mod._prune_predict_hits(now)
    assert len(app_mod._predict_hits) == 2
    assert "a" not in app_mod._predict_hits  # oldest activity evicted


def test_trusted_proxy_uses_rightmost_xff_not_leftmost(client, monkeypatch):
    """When peer is trusted, rate-limit on proxy-appended (rightmost) client IP."""
    import daytrade.app as app_mod

    monkeypatch.setattr(app_mod, "PREDICT_RATE_LIMIT", 2)
    monkeypatch.setattr(app_mod, "_TRUST_PROXY_IPS", {"testclient"})
    app_mod._predict_hits.clear()

    # Attacker rotates leftmost; proxy always appends real 198.51.100.10
    for i in range(3):
        res = client.get(
            "/api/predict",
            params={"symbol": "AAPL"},
            headers={"X-Forwarded-For": f"203.0.113.{i}, 198.51.100.10"},
        )
        if i < 2:
            assert res.status_code == 200
        else:
            assert res.status_code == 429

    assert list(app_mod._predict_hits.keys()) == ["198.51.100.10"]
    assert "203.0.113.0" not in app_mod._predict_hits
    assert "203.0.113.1" not in app_mod._predict_hits


def test_trusted_proxy_ignores_spoofed_x_real_ip(client, monkeypatch):
    """X-Real-IP must not key buckets — many proxies forward it untouched."""
    import daytrade.app as app_mod

    monkeypatch.setattr(app_mod, "PREDICT_RATE_LIMIT", 2)
    monkeypatch.setattr(app_mod, "_TRUST_PROXY_IPS", {"testclient"})
    app_mod._predict_hits.clear()

    for i in range(3):
        res = client.get(
            "/api/predict",
            params={"symbol": "AAPL"},
            headers={
                # Proxy appends real client; attacker rotates X-Real-IP + leftmost XFF
                "X-Forwarded-For": f"203.0.113.{i}, 198.51.100.99",
                "X-Real-IP": f"203.0.113.{i + 50}",
            },
        )
        if i < 2:
            assert res.status_code == 200
        else:
            assert res.status_code == 429

    assert list(app_mod._predict_hits.keys()) == ["198.51.100.99"]
    assert "203.0.113.50" not in app_mod._predict_hits


def test_trusted_proxy_without_xff_falls_back_to_peer(client, monkeypatch):
    import daytrade.app as app_mod

    monkeypatch.setattr(app_mod, "PREDICT_RATE_LIMIT", 2)
    monkeypatch.setattr(app_mod, "_TRUST_PROXY_IPS", {"testclient"})
    app_mod._predict_hits.clear()

    for i in range(3):
        res = client.get(
            "/api/predict",
            params={"symbol": "AAPL"},
            headers={"X-Real-IP": f"203.0.113.{i}"},
        )
        if i < 2:
            assert res.status_code == 200
        else:
            assert res.status_code == 429

    assert list(app_mod._predict_hits.keys()) == ["testclient"]
