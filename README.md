# Fung852 + 北星股价方向 Web（MVP）+ Daytrade Phase 0

本倉庫保留原有學校作業檔案，並在 **`src/daytrade/`** 提供：

1. **產品面（MVP）**：任意美股代碼 → 短期方向概率 / 價格區間（啟發式或 STUB，誠實徽章）
2. **可選後端**：0DTE 紙盤骨架（掃描、風控、dry-run 狀態機）— 不擋預測產品首發

## 重要聲明（請先讀）

- **估計值，非投資建議**；可能錯誤。主信息是概率 + 區間，不是喊單。
- Stub / 啟發式會**標明來源**（`STUB` / `启发式`），不會假裝已是真 Kronos。
- **Paper / dry-run only**：執行層是狀態機日誌，**不下真實訂單**。
- Phase 0 / MVP **未實作**真實 Kronos GPU、QuantLib、FinRL、TradingAgents。

## 目錄

```text
src/daytrade/           # FastAPI + predict / signal / forecast / …
src/daytrade/static/    # predict.html（產品首頁）+ dashboard.html（0DTE）
config/                 # risk YAML
scripts/                # start_0dte_stack.sh (.ps1)
tests/
```

## 本地啟動

```bash
cd /path/to/Fung852
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 可選填 ALPACA_*；無 key 時 predict 走 yfinance 回退
chmod +x scripts/start_0dte_stack.sh
./scripts/start_0dte_stack.sh
```

或直接：

```bash
export PYTHONPATH=src
uvicorn daytrade.app:app --host 127.0.0.1 --port 8000
```

| 入口 | URL |
|------|-----|
| **預測 Web（產品）** | `http://127.0.0.1:8000/` |
| 預測 API | `http://127.0.0.1:8000/api/predict?symbol=AAPL` |
| 健康檢查 | `http://127.0.0.1:8000/health` |
| 0DTE 紙盤儀表 | `http://127.0.0.1:8000/dashboard` |
| TV webhook | `POST /webhook/tv-0dte` |

Windows：`scripts/start_0dte_stack.ps1`

## 測試

```bash
pip install -r requirements.txt
PYTHONPATH=src pytest -q
```

## 安全 / 行為相關環境變數

| 變數 | 預設 | 含義 |
|------|------|------|
| `ALLOW_STUB_FORECAST_GATE` | `false` | 禁止 stub 概率當 0DTE live 門 |
| `FORECAST_ENABLED` | `true` | `false` 時 0DTE 標記 `NO_FORECAST` |
| `WEBHOOK_HOST` | `127.0.0.1` | 僅本機 |
| `RISK_PROFILE` | `small_account` | 風控 YAML |
| `PREDICT_RATE_LIMIT_PER_MIN` | `30` | `/api/predict` 每 IP 軟限流 |
| `TRUST_PROXY_IPS` | 空 | 僅列表內直連 peer 可信任 **rightmost** `X-Forwarded-For`；**不**信 `X-Real-IP`；空則只用 socket peer |
| `PREDICT_HITS_MAX_KEYS` | `4096` | 限流桶硬上限（TTL 過期 + 淘汰） |
| `BARS_CACHE_TTL_SEC` | `90` | bars 進程內緩存 TTL |
| `ALPACA_API_KEY` / `ALPACA_API_SECRET` | 空 | 有則優先 Alpaca；否則 yfinance |

實驗室若要觀察 stub 過門行為，可臨時設 `ALLOW_STUB_FORECAST_GATE=true`（**禁止用於實盤敘事**）。
