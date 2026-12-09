$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
if (-not $Root) { $Root = (Resolve-Path "$PSScriptRoot\..").Path }
Set-Location $Root

# 1. 載入環境變數 (.env)
if (Test-Path ".env") {
    Get-Content ".env" | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $parts = $line.Split("=", 2)
            $key = $parts[0].Trim()
            $val = $parts[1].Trim().Trim('"').Trim("'")
            [System.Environment]::SetEnvironmentVariable($key, $val, "Process")
        }
    }
    Write-Host "[BOOT] Loaded .env configuration." -ForegroundColor Green
} else {
    $mockFlag = if ($env:USE_MOCK_AI) { $env:USE_MOCK_AI } else { "true" }
    Write-Host "[WARN] .env not found, using defaults (USE_MOCK_AI=$mockFlag)." -ForegroundColor Yellow
}

# 2. 檢查核心 Python 套件
$checkScript = @"
import importlib
for pkg in ("fastapi", "uvicorn", "pydantic", "websockets", "pandas", "yaml"):
    try:
        importlib.import_module(pkg)
    except ImportError as exc:
        raise SystemExit(f"[ERR] Missing Python package '{pkg}'. Run: pip install -r requirements.txt") from exc
print("[BOOT] Python dependencies verified.")
"@
$checkScript | python -
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$llamaProc = $null
try {
    $useMock = if ($env:USE_MOCK_AI) { $env:USE_MOCK_AI.ToLower() } else { "true" }
    if ($useMock -eq "false" -and $env:TWIL8B_GGUF_PATH) {
        $portBusy = Get-NetTCPConnection -LocalPort 8080 -ErrorAction SilentlyContinue
        if (-not $portBusy) {
            $gpuLayers = if ($env:TWIL8B_GPU_LAYERS) { $env:TWIL8B_GPU_LAYERS } else { "99" }
            Write-Host "[BOOT] Starting local TwIL-8B llama-server on port 8080..." -ForegroundColor Cyan
            $llamaProc = Start-Process -FilePath "llama-server.exe" `
                -ArgumentList "-m `"$($env:TWIL8B_GGUF_PATH)`" --port 8080 -ngl $gpuLayers -c 4096" `
                -RedirectStandardOutput "$env:TEMP\twil8b_server.log" `
                -RedirectStandardError "$env:TEMP\twil8b_server_err.log" `
                -PassThru -NoNewWindow
            Start-Sleep -Seconds 3
        }
    }

    $env:PYTHONPATH = Join-Path $Root "src"
    if ($env:PYTHONPATH_EXTRA) { $env:PYTHONPATH = "$($env:PYTHONPATH);$($env:PYTHONPATH_EXTRA)" }
    $hostIp = if ($env:WEBHOOK_HOST) { $env:WEBHOOK_HOST } else { "127.0.0.1" }
    $port   = if ($env:WEBHOOK_PORT) { $env:WEBHOOK_PORT } else { "8000" }
    Write-Host "[BOOT] Phase 0 PAPER stack on http://${hostIp}:${port}/ (dry-run, no live orders)" -ForegroundColor Green
    python -m uvicorn daytrade.app:app --host $hostIp --port $port --workers 1
}
finally {
    Write-Host "[SHUTDOWN] Stopping 0DTE paper stack..." -ForegroundColor Yellow
    if ($llamaProc -and -not $llamaProc.HasExited) {
        Stop-Process -Id $llamaProc.Id -Force -ErrorAction SilentlyContinue
    }
}
