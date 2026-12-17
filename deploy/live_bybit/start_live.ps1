<#
.SYNOPSIS
  Start the live Alpha5 -> Bybit mirror stack + Alpha Command Center.

.DESCRIPTION
  Idempotent: each role is only launched if no matching process is already
  running. Mirrors the environment of the reference machine's
  start_stack.ps1 / run_mirror_nohalt2.bat exactly (see params.json).
  The mirror FAILS CLOSED if bybit_alpha4.env is missing or has empty keys.

.PARAMETER NoDashboard
  Skip the Command Center (uvicorn :8000 + streamlit :8501).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File deploy\live_bybit\start_live.ps1
#>
param([switch]$NoDashboard)
$ErrorActionPreference = 'Stop'
$Here = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Here '..\..')).Path
$Data = Join-Path $Root 'dry_data'
$Web  = Join-Path $Here 'web_dashboard'
New-Item -ItemType Directory -Force -Path $Data | Out-Null

$Py = Join-Path $Root '.venv\Scripts\python.exe'
if (Test-Path $Py) { $script:python = $Py } else { $script:python = 'python' }
Log "interpreter: $script:python"

function Log($m) { Write-Host "[start] $m" }

function Test-Running($pattern) {
    $p = Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
         Where-Object { $_.CommandLine -and ($_.CommandLine -like $pattern) }
    return [bool]$p
}

function Launch($tag, $argsList, $outLog, $errLog, $wd) {
    $p = Start-Process -FilePath $script:python -ArgumentList $argsList -WorkingDirectory $wd `
        -RedirectStandardOutput (Join-Path $Data $outLog) `
        -RedirectStandardError  (Join-Path $Data $errLog) `
        -WindowStyle Hidden -PassThru
    Log "$tag launched pid=$($p.Id) log=$outLog"
}

# ---- Common env --------------------------------------------------------------
$env:PYTHONUNBUFFERED = '1'
$env:PYTHONPATH = '.'
$env:OMP_NUM_THREADS = '2'
$env:OPENBLAS_NUM_THREADS = '2'
$env:MKL_NUM_THREADS = '2'

# ---- 1. pricefeed (Binance fapi public tape, 20s) ---------------------------
if (-not (Test-Running '*pricefeed.py*--base*fapi.binance*')) {
    Launch 'pricefeed-futures' @('pricefeed.py', '--base', 'https://fapi.binance.com/fapi/v1', '--interval', '20') `
        'pricefeed_futures_stdout.log' 'pricefeed_futures_stderr.log' $Root
    Start-Sleep -Seconds 5
} else { Log 'pricefeed-futures already up' }

# ---- 2. Alpha 5 (paper brain, signal source) --------------------------------
if (-not (Test-Running '*alpha5_dry_runner*')) {
    $env:TRADING_MODE            = 'paper'
    $env:BINANCE_USE_LIVE        = 'false'
    $env:BINANCE_USE_TESTNET     = 'false'
    $env:BINANCE_DEMO_LIVE       = 'false'
    $env:ALPHA5_LIVE             = 'false'
    $env:ALPHA5_TESTNET_LIVE     = 'false'
    $env:ALPHA4_TESTNET_LIVE     = 'false'
    $env:ALPHA5_ALLOW_ROTATE     = '0'
    Launch 'alpha5-live' @('-u', 'alpha5_dry_runner.py', '--stake', '0.12', '--leverage', '20') `
        'alpha5_live_stdout.log' 'alpha5_live_stderr.log' $Root
    Log 'waiting 15s for alpha5 warmup before mirror'
    Start-Sleep -Seconds 15
} else { Log 'alpha5 already up' }

# ---- 3. Alpha 4 -> Bybit mirror (real money) ---------------------------------
$envFile = Join-Path $Root 'bybit_alpha4.env'
$keysOk = $false
if (Test-Path $envFile) {
    $lines = Get-Content $envFile -ErrorAction SilentlyContinue
    $k = $lines | Where-Object { $_ -match '^\s*BYBIT_API_KEY\s*=\s*(.+)$' } | Select-Object -First 1
    $s = $lines | Where-Object { $_ -match '^\s*BYBIT_API_SECRET\s*=\s*(.+)$' } | Select-Object -First 1
    $keysOk = [bool]($k -and $s)
}
if (-not $keysOk) {
    Write-Warning "bybit_alpha4.env missing or BYBIT_API_KEY/SECRET empty -> mirror NOT started (fail closed)"
} elseif (Test-Running '*alpha4_bybit_mirror*') {
    Log 'alpha4 bybit mirror already up'
} else {
    $env:ALPHA4_BYBIT_AUTOTRADE       = 'true'
    $env:ALPHA4_SIGNAL_STATE          = 'dry_data\alpha5_state.json'
    $env:ALPHA4_BYBIT_LEVERAGE        = '20'
    $env:ALPHA4_BYBIT_MARGIN_PER_LEG  = '0'
    $env:ALPHA4_BYBIT_MARGIN_BUFFER   = '0.30'
    $env:ALPHA4_BYBIT_PER_LEG_PCT     = '0.25'
    $env:ALPHA4_BYBIT_MAX_TOTAL_NOTIONAL = '500'
    $env:ALPHA4_BYBIT_MAX_TICKET_MARGIN  = '0'
    $env:ALPHA4_BYBIT_TP_PCT          = '0.03'
    $env:ALPHA4_BYBIT_SL_PCT          = '0.02'
    $env:ALPHA4_BYBIT_DD_HALT_PCT     = '2.0'
    $env:ALPHA4_EXTERNAL_CLOSED_TTL   = '900'
    $env:ALPHA4_MAX_SIGNAL_AGE_S      = '3600'
    $env:ALPHA4_MAX_ENTRY_DRIFT_PCT   = '0.005'
    $env:ALPHA4_NO_SHORTS             = '1'
    Launch 'alpha4-bybit-mirror' @('-u', 'alpha4_bybit_mirror.py') `
        'alpha4_bybit_mirror_stdout.log' 'alpha4_bybit_mirror_stderr.log' $Root
    Start-Sleep -Seconds 3
}

# ---- 4. Alpha Command Center (backend :8000, frontend :8501) -----------------
if (-not $NoDashboard) {
    $env:PYTHONPATH = $Web
    $env:ALPHA_SYSTEM_ROOT = $Root
    $env:DASH_BOT = 'alpha5'
    $env:DASH_BOT_NAME = 'Alpha 5'
    $env:DASH_API_BASE = 'http://127.0.0.1:8000'
    if (-not (Test-Running '*uvicorn*backend:app*')) {
        Launch 'dashboard-api' @('-m', 'uvicorn', 'backend:app', '--host', '127.0.0.1', '--port', '8000') `
            'dashboard_backend_stdout.log' 'dashboard_backend_stderr.log' $Web
        Start-Sleep -Seconds 4
    } else { Log 'dashboard api already up' }
    if (-not (Test-Running '*streamlit*frontend.py*')) {
        Launch 'dashboard-ui' @('-m', 'streamlit', 'run', 'frontend.py', '--server.port', '8501', '--server.headless', 'true', '--server.address', '0.0.0.0') `
            'dashboard_frontend_stdout.log' 'dashboard_frontend_stderr.log' $Web
        Start-Sleep -Seconds 3
    } else { Log 'dashboard ui already up' }
}

Log 'stack start done'
Log 'Command Center: http://127.0.0.1:8501   API: http://127.0.0.1:8000/health'
