"""Kronos infer + predict_engine — mocked model path (no GPU / no HF download)."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from daytrade.data.bars import BarsBundle
from daytrade.forecast import kronos_infer
from daytrade.forecast.predict_engine import predict_direction


ET = ZoneInfo("America/New_York")


def _ohlcv(n: int = 80, start: float = 100.0, step: float = 0.1) -> pd.DataFrame:
    idx = pd.date_range("2026-01-02 09:30", periods=n, freq="5min", tz=ET)
    close = pd.Series([start + i * step for i in range(n)], index=idx)
    return pd.DataFrame(
        {
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": [1_000_000] * n,
        }
    )


class _FakePredictor:
    """Mimics KronosPredictor.predict — returns drifting closes."""

    def __init__(self, drift: float = 0.4):
        self.drift = drift
        self.max_context = 512
        self.calls = 0

    def predict(self, df, x_timestamp, y_timestamp, pred_len, **kwargs):
        self.calls += 1
        spot = float(df["close"].iloc[-1])
        # Slight per-call jitter so sample percentiles diverge.
        bump = self.drift + 0.05 * (self.calls - 1)
        closes = [spot + bump * (i + 1) / pred_len for i in range(pred_len)]
        idx = list(y_timestamp)
        return pd.DataFrame(
            {
                "open": closes,
                "high": [c + 0.05 for c in closes],
                "low": [c - 0.05 for c in closes],
                "close": closes,
                "volume": [0.0] * pred_len,
                "amount": [0.0] * pred_len,
            },
            index=idx,
        )


@pytest.fixture(autouse=True)
def _reset_kronos(monkeypatch):
    kronos_infer.reset_kronos_predictor()
    monkeypatch.delenv("KRONOS_ENABLED", raising=False)
    monkeypatch.delenv("KRONOS_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("KRONOS_SAMPLE_COUNT", raising=False)
    yield
    kronos_infer.reset_kronos_predictor()


def test_infer_disabled_returns_no_forecast(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "false")
    out = kronos_infer.infer_direction_probs(_ohlcv())
    assert out["status"] == "NO_FORECAST"
    assert out["prob_up"] == 0.0
    assert out["usable_as_live_gate"] is False


def test_infer_mocked_kronos_success(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_SAMPLE_COUNT", "3")
    fake = _FakePredictor(drift=0.5)

    monkeypatch.setattr(kronos_infer, "get_or_load_predictor", lambda **kw: fake)

    out = kronos_infer.infer_direction_probs(_ohlcv(), horizon_bars=12)
    assert out["status"] == "KRONOS"
    assert out["prob_up"] > out["prob_down"]
    assert out["p10"] <= out["p50"] <= out["p90"]
    assert out["usable_as_live_gate"] is True
    assert fake.calls == 3


def test_infer_timeout_is_no_forecast_not_fake(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_TIMEOUT_SEC", "0.05")

    def _slow(*_a, **_k):
        import time

        time.sleep(2.0)
        return kronos_infer.KronosInferResult(
            status="KRONOS",
            source="kronos",
            p10=1,
            p50=2,
            p90=3,
            prob_up=0.9,
            prob_down=0.05,
            prob_neutral=0.05,
            usable_as_live_gate=True,
            model_id="fake",
        )

    monkeypatch.setattr(kronos_infer, "_infer_sync", _slow)
    out = kronos_infer.infer_direction_probs(_ohlcv())
    assert out["status"] == "NO_FORECAST"
    assert out["error"] == "forecast_timeout"
    assert out["prob_up"] == 0.0  # never silent fake edge


def test_predict_engine_uses_kronos_badge(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_SAMPLE_COUNT", "2")
    fake = _FakePredictor(drift=0.6)
    monkeypatch.setattr(kronos_infer, "get_or_load_predictor", lambda **kw: fake)

    df = _ohlcv(90, step=0.05)
    bundle = BarsBundle(
        symbol="AAPL",
        df_1d=_ohlcv(60, start=90.0, step=0.3),
        df_5m=df,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(df["close"].iloc[-1]),
    )
    pred = predict_direction(bundle)
    assert pred.ok is True
    assert pred.status == "KRONOS"
    assert pred.source_badge == "Kronos"
    assert "非投资建议" in pred.disclaimer


def test_predict_engine_timeout_falls_back_heuristic(monkeypatch):
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_TIMEOUT_SEC", "0.05")

    def _slow(*_a, **_k):
        import time

        time.sleep(1.5)
        raise AssertionError("should have timed out")

    monkeypatch.setattr(kronos_infer, "_infer_sync", _slow)

    df = _ohlcv(90, step=0.12)
    bundle = BarsBundle(
        symbol="MSFT",
        df_1d=_ohlcv(60, start=80.0, step=0.2),
        df_5m=df,
        data_source="fixture",
        as_of=datetime.now(ET),
        last_price=float(df["close"].iloc[-1]),
    )
    pred = predict_direction(bundle)
    assert pred.ok is True
    assert pred.status == "HEURISTIC"
    assert pred.source_badge == "启发式"
    assert "超时" in pred.basis or "回退" in pred.basis


def test_predict_api_kronos_mocked(monkeypatch):
    from fastapi.testclient import TestClient
    import daytrade.app as app_mod
    from daytrade.data.bars import clear_bars_cache

    clear_bars_cache()
    monkeypatch.setenv("KRONOS_ENABLED", "true")
    monkeypatch.setenv("KRONOS_SAMPLE_COUNT", "2")
    fake = _FakePredictor(drift=0.45)
    monkeypatch.setattr(kronos_infer, "get_or_load_predictor", lambda **kw: fake)

    df = _ohlcv(100, step=0.08)

    def _fake_bars(symbol, **kwargs):
        return BarsBundle(
            symbol=symbol,
            df_1d=_ohlcv(55, start=95.0, step=0.25),
            df_5m=df,
            data_source="fixture",
            as_of=datetime.now(ET),
            last_price=float(df["close"].iloc[-1]),
        )

    monkeypatch.setattr(app_mod, "fetch_symbol_bars", _fake_bars)
    client = TestClient(app_mod.app)
    res = client.get("/api/predict?symbol=QQQ")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["status"] == "KRONOS"
    assert body["source_badge"] == "Kronos"
    assert body["prob_up"] + body["prob_down"] + body["prob_neutral"] == pytest.approx(
        1.0, abs=0.02
    )

    health = client.get("/health").json()
    assert health["kronos_enabled"] is True
    assert "kronos_model" in health
