# Fung852 + Daytrade 0DTE (Phase 0)

本倉庫保留原有學校作業檔案，並在旁新增 **`src/daytrade/`** 紙盤骨架（從 Kronos 0DTE bundle 遷入）。

## 重要聲明（請先讀）

- **Paper / dry-run only**：執行層是狀態機日誌，**不下真實訂單**，也未接通 Alpaca Trading API。
- **預設綁定 localhost**（`WEBHOOK_HOST=127.0.0.1`），勿直接暴露公網。
- **Kronos 為顯式 stub**：預設 `ALLOW_STUB_FORECAST_GATE=false`，stub 概率**不能**當 live edge 過門；決策標記 `STUB` / `NO_FORECAST`。
- Phase 0 **未實作**真實 Kronos、FinBERT、QuantLib、FinRL、TradingAgents。

## 目錄

```text
src/daytrade/     # FastAPI 樞紐 + signal/forecast/narrative/risk/pricing/execution
config/           # risk_small_account.yaml / risk_prop_default.yaml
scripts/          # start_0dte_stack.sh (.ps1)
tests/            # Phase 0 單元測試
src/daytrade/pine/  # TradingView Pine 腳本
```

## 本地啟動（paper stack）

```bash
cd /path/to/Fung852
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填入 ALPACA_*（可選；掃描/新聞需要）與強 WEBHOOK_SECRET
chmod +x scripts/start_0dte_stack.sh
./scripts/start_0dte_stack.sh
```

瀏覽器打開：`http://127.0.0.1:8000/`  
健康檢查：`http://127.0.0.1:8000/health`  
TV webhook：`POST /webhook/tv-0dte`

Windows：`scripts/start_0dte_stack.ps1`

## 測試

```bash
pip install -r requirements.txt
PYTHONPATH=src pytest -q
```

## 安全相關環境變數

| 變數 | 預設 | 含義 |
|------|------|------|
| `ALLOW_STUB_FORECAST_GATE` | `false` | 禁止 stub 概率當 live 門 |
| `FORECAST_ENABLED` | `true` | `false` 時標記 `NO_FORECAST` 並拒單 |
| `WEBHOOK_HOST` | `127.0.0.1` | 僅本機 |
| `RISK_PROFILE` | `small_account` | 風控 YAML |

實驗室若要觀察 stub 過門行為，可臨時設 `ALLOW_STUB_FORECAST_GATE=true`（**禁止用於實盤敘事**）。
