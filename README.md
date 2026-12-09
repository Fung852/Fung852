# Fung852 + 北星股价方向 Web（MVP + Kronos）+ Daytrade Phase 0

本倉庫保留原有學校作業檔案，並在 **`src/daytrade/`** 提供：

1. **產品面**：任意美股代碼 → 短期方向概率 / 價格區間（**Kronos** 可選；否則啟發式 / STUB，誠實徽章）
2. **可選後端**：0DTE 紙盤骨架（掃描、風控、dry-run 狀態機）— 不擋預測產品首發

## 重要聲明（請先讀）

- **估計值，非投資建議**；可能錯誤。主信息是概率 + 區間，不是喊單。
- 來源徽章必顯：`Kronos` / `启发式` / `STUB` / `无预测`——超時或模型不可用會 **fail-soft 回退啟發式**，**不會**靜默偽造 Kronos 概率。
- **Paper / dry-run only**：執行層是狀態機日誌，**不下真實訂單**。
- **未做**：交易 UI、QuantLib 定倉、FinRL、TradingAgents。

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

## 啟用真實 Kronos（Phase B）

預設 **`KRONOS_ENABLED=false`**：`/api/predict` 走啟發式（CI / 無 GPU 友善）。要接 [shiyu-coder/Kronos](https://github.com/shiyu-coder/Kronos)：

```bash
git clone https://github.com/shiyu-coder/Kronos.git /path/to/Kronos
pip install torch einops huggingface_hub safetensors tqdm
# CPU 建議 mini；有 GPU 可改 NeoQuasar/Kronos-small
export KRONOS_ENABLED=true
export KRONOS_REPO_PATH=/path/to/Kronos
export KRONOS_MODEL=NeoQuasar/Kronos-mini
export KRONOS_DEVICE=cpu          # 或 auto / cuda:0
export KRONOS_TIMEOUT_SEC=8       # 超時 → 啟發式 + 徽章仍為「启发式」
export KRONOS_MAX_CONCURRENT=1    # 同時推理上限；繁忙則啟發式
```

首次運行會從 Hugging Face 拉權重。`/health` 可看 `kronos_enabled` / `kronos_available`。

推理超時後 HTTP 已返回啟發式結果，後台 `threading.Thread(daemon=True)` 可能仍短暫跑完當前 forward；**進程退出 / 重啟不會等待它**（`atexit` + FastAPI lifespan `shutdown_kronos_runtime(wait=False)`）。硬殺掉進程時未完成的 overrun 任務會被放棄。不依賴 ThreadPoolExecutor 私有 API。

## 安全 / 行為相關環境變數

| 變數 | 預設 | 含義 |
|------|------|------|
| `ALLOW_STUB_FORECAST_GATE` | `false` | 禁止 stub 概率當 0DTE live 門 |
| `FORECAST_ENABLED` | `true` | `false` 時 0DTE 標記 `NO_FORECAST` |
| `KRONOS_ENABLED` | `false` | 開啟後 `/api/predict` 優先真 Kronos |
| `KRONOS_REPO_PATH` | 空 | 本地 Kronos 倉庫根目錄（提供 `model` 包） |
| `KRONOS_MODEL` | `NeoQuasar/Kronos-mini` | HF 模型 id（CPU 用 mini） |
| `KRONOS_TOKENIZER` | （依模型） | 可覆寫；mini→Tokenizer-2k |
| `KRONOS_DEVICE` | `auto` | `cpu` / `cuda:0` / `mps` |
| `KRONOS_TIMEOUT_SEC` | `8` | 推理超時秒數 → fail-soft 啟發式 |
| `KRONOS_MAX_CONCURRENT` | `1` | 同時 Kronos 任務上限（1–2）；滿則 `model_busy` → 啟發式 |
| `KRONOS_LOOKBACK` | `256` | 輸入 K 線根數 |
| `KRONOS_SAMPLE_COUNT` | `3` | 採樣次數（分位 / 方向概率） |
| `WEBHOOK_HOST` | `127.0.0.1` | 僅本機 |
| `RISK_PROFILE` | `small_account` | 風控 YAML |
| `PREDICT_RATE_LIMIT_PER_MIN` | `30` | `/api/predict` 每 IP 軟限流 |
| `TRUST_PROXY_IPS` | 空 | 僅列表內直連 peer 可信任 **rightmost** `X-Forwarded-For`；**不**信 `X-Real-IP`；空則只用 socket peer |
| `PREDICT_HITS_MAX_KEYS` | `4096` | 限流桶硬上限（TTL 過期 + 淘汰） |
| `BARS_CACHE_TTL_SEC` | `90` | bars 進程內緩存 TTL |
| `ALPACA_API_KEY` / `ALPACA_API_SECRET` | 空 | 有則優先 Alpaca；否則 yfinance |

實驗室若要觀察 stub 過門行為，可臨時設 `ALLOW_STUB_FORECAST_GATE=true`（**禁止用於實盤敘事**）。
