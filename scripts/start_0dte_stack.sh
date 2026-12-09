#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# 1. 載入環境變數 (.env)
if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source ".env"
  set +a
  echo "[BOOT] Loaded .env configuration."
else
  echo "[WARN] .env not found, using defaults (USE_MOCK_AI=${USE_MOCK_AI:-true})."
fi

# 2. 檢查核心 Python 套件
python3 - << 'PYEOF'
import importlib
for pkg in ("fastapi", "uvicorn", "pydantic", "websockets", "pandas", "yaml"):
    try:
        importlib.import_module(pkg)
    except ImportError as exc:
        raise SystemExit(
            f"[ERR] Missing Python package '{pkg}'. Run: pip install -r requirements.txt"
        ) from exc
print("[BOOT] Python dependencies verified.")
PYEOF

LLAMA_PID=""
cleanup() {
  echo "[SHUTDOWN] Stopping 0DTE paper stack..."
  if [[ -n "${LLAMA_PID}" ]] && kill -0 "${LLAMA_PID}" 2>/dev/null; then
    kill "${LLAMA_PID}"
  fi
}
trap cleanup EXIT INT TERM

# 3. 可選：本地 TwIL-8B llama-server
if [[ "${USE_MOCK_AI:-true}" == "false" ]] && [[ -n "${TWIL8B_GGUF_PATH:-}" ]]; then
  if ! lsof -i :8080 >/dev/null 2>&1; then
    echo "[BOOT] Starting local TwIL-8B llama-server on port 8080..."
    llama-server \
      -m "${TWIL8B_GGUF_PATH}" \
      --port 8080 \
      -ngl "${TWIL8B_GPU_LAYERS:-99}" \
      -c 4096 \
      >/tmp/twil8b_server.log 2>&1 &
    LLAMA_PID=$!
    sleep 3
  fi
fi

# 4. Paper-only FastAPI (dry-run). Default bind: localhost.
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"
HOST="${WEBHOOK_HOST:-127.0.0.1}"
PORT="${WEBHOOK_PORT:-8000}"
echo "[BOOT] Phase 0 PAPER stack on http://${HOST}:${PORT}/ (dry-run, no live orders)"
echo "[BOOT] ALLOW_STUB_FORECAST_GATE=${ALLOW_STUB_FORECAST_GATE:-false}"
exec python3 -m uvicorn daytrade.app:app --host "${HOST}" --port "${PORT}" --workers 1
