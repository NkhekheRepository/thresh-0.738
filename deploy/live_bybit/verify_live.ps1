<#
.SYNOPSIS
  End-to-end verification of the live Alpha5 + Bybit mirror + Command Center.

.DESCRIPTION
  Read-only. Checks processes, state freshness, the live gate, venue positions
  and brackets, realized PnL, and both dashboard endpoints. Exit code 1 when a
  hard check fails.
#>
$ErrorActionPreference = 'Continue'
$Here = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Here '..\..')).Path
$Data = Join-Path $Root 'dry_data'
$Py = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Py)) { $Py = 'python' }

$fails = 0
function Pass($m) { Write-Host "[ OK ] $m" -ForegroundColor Green }
function Fail($m) { Write-Host "[FAIL] $m" -ForegroundColor Red; $script:fails++ }
function Warn($m) { Write-Host "[WARN] $m" -ForegroundColor Yellow }

Write-Host "== processes =="
$procs = Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue
$checks = @{
    'pricefeed'       = '*pricefeed.py*--base*fapi.binance*'
    'alpha5'          = '*alpha5_dry_runner*'
    'bybit mirror'    = '*alpha4_bybit_mirror*'
    'dashboard api'   = '*uvicorn*backend:app*'
    'dashboard ui'    = '*streamlit*frontend.py*'
}
foreach ($k in $checks.Keys) {
    $hit = $procs | Where-Object { $_.CommandLine -and ($_.CommandLine -like $checks[$k]) }
    if ($hit) { Pass "$k running (pid $($hit[0].ProcessId))" } else { Fail "$k NOT running" }
}

Write-Host "`n== state freshness =="
foreach ($f in 'alpha5_state.json', 'alpha4_bybit_mirror_state.json') {
    $p = Join-Path $Data $f
    if (Test-Path $p) {
        $age = [math]::Round(((Get-Date) - (Get-Item $p).LastWriteTime).TotalSeconds, 1)
        if ($age -lt 180) { Pass "$f fresh (${age}s)" } else { Fail "$f STALE (${age}s)" }
    } else { Fail "$f missing" }
}

Write-Host "`n== full status =="
Push-Location $Root
$env:PYTHONPATH = $Root
& $Py (Join-Path $Here 'verify_status.py')
Pop-Location

Write-Host "`n== endpoints =="
try {
    $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/health' -TimeoutSec 5 -UseBasicParsing
    if ($r.StatusCode -eq 200) { Pass "API /health 200" } else { Fail "API /health $($r.StatusCode)" }
} catch { Fail "API :8000 unreachable ($($_.Exception.Message))" }
try {
    $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8501' -TimeoutSec 8 -UseBasicParsing
    if ($r.StatusCode -eq 200) { Pass "UI :8501 200" } else { Fail "UI :8501 $($r.StatusCode)" }
} catch { Fail "UI :8501 unreachable ($($_.Exception.Message))" }

Write-Host ""
if ($fails -eq 0) { Write-Host "ALL CHECKS PASSED" -ForegroundColor Green; exit 0 }
Write-Host "$fails CHECK(S) FAILED" -ForegroundColor Red; exit 1
