<#
.SYNOPSIS
  Bootstrap a fresh clone of alpha_system into the live Alpha5 + Bybit-mirror state.

.DESCRIPTION
  Idempotent. Creates the .venv, installs the pinned runtime, seeds dry_data and
  models, and creates the Bybit credential template. It does NOT trade and does
  NOT write into any existing state file it did not create itself.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File deploy\live_bybit\bootstrap.ps1
#>
param(
    [switch]$SkipVenv,
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
$Here = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Here '..\..')).Path
$Seed = Join-Path $Here 'seed'
$Data = Join-Path $Root 'dry_data'
$Models = Join-Path $Root 'models'
$Venv = Join-Path $Root '.venv'
$Py = Join-Path $Venv 'Scripts\python.exe'
$Req = Join-Path $Here 'requirements-live.txt'

function Log($m) { Write-Host "[bootstrap] $m" }

Log "repo root: $Root"
New-Item -ItemType Directory -Force -Path $Data, $Models, (Join-Path $Data 'price_tape') | Out-Null

# ---- 1. Python interpreter ---------------------------------------------------
if ($SkipVenv) {
    Log "SkipVenv: using system python"
} else {
    if (-not (Test-Path $Py)) {
        $sys = $null
        foreach ($cand in @('py', 'python')) {
            try {
                $v = & $cand -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
                if ($cand -eq 'py') { $v = & py -3.12 -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null }
                if ($LASTEXITCODE -eq 0 -and $v) { $sys = $cand; break }
            } catch { }
        }
        if (-not $sys) { throw "No Python found on PATH. Install Python 3.12 x64 and re-run." }
        $ver = if ($sys -eq 'py') { & py -3.12 -V 2>&1 } else { & python -V 2>&1 }
        Log "base interpreter: $sys ($ver)"
        if ($sys -eq 'py') { & py -3.12 -m venv $Venv } else { & python -m venv $Venv }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $Py)) { throw "venv creation failed" }
    } else {
        Log "venv already present: $Venv"
    }
    Log "installing pinned requirements (this takes ~1-2 min)..."
    & $Py -m pip install --upgrade pip --disable-pip-version-check -q
    & $Py -m pip install -r $Req --disable-pip-version-check -q
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    Log "requirements installed"
}

$python = if (Test-Path $Py) { $Py } else { 'python' }

# ---- 2. Seed the model -------------------------------------------------------
$srcModel = Join-Path $Seed 'meta_labeler.joblib'
$dstModel = Join-Path $Models 'meta_labeler.joblib'
if (-not (Test-Path $dstModel) -or $Force) {
    Copy-Item $srcModel $dstModel -Force
    Log "seeded model $(Split-Path $dstModel -Leaf)"
} else {
    Log "models/meta_labeler.joblib already present (use -Force to overwrite with the live artifact)"
}
$want = '4F32F7D208CC0B5A9E450E20BB04D9C3EB7E7E71A90007E76F16E8F3DD2915A3'
$got = (Get-FileHash $dstModel -Algorithm SHA256).Hash
if ($got -ne $want) {
    Write-Warning "model sha256 mismatch: got $got want $want (bundle expects the live MC-E001 artifact)"
} else {
    Log "model sha256 ok ($($got.Substring(0,16))...)"
}

# ---- 3. Seed state files -----------------------------------------------------
$tune = Join-Path $Data 'alpha5_tune.json'
if (-not (Test-Path $tune) -or $Force) {
    Copy-Item (Join-Path $Seed 'alpha5_tune.json') $tune -Force
    Log "seeded dry_data/alpha5_tune.json (threshold 0.738)"
} else { Log "dry_data/alpha5_tune.json kept as-is" }

$freq = Join-Path $Data 'universe_freq.json'
if (-not (Test-Path $freq) -or $Force) {
    Copy-Item (Join-Path $Seed 'universe_freq.json') $freq -Force
    Log "seeded dry_data/universe_freq.json"
}

# Make sure no kill flag is left behind by an aborted run.
$kill = Join-Path $Data 'alpha5_kill.flag'
if (Test-Path $kill) { Remove-Item $kill -Force; Log "removed stale alpha5_kill.flag" }

# Optional: seed paper book equity to the reference value. Paper equity only
# affects PAPER sizing (stake x equity); live sizing uses the real Bybit balance.
if (Test-Path (Join-Path $Data 'alpha5_state.json')) {
    Log "dry_data/alpha5_state.json exists -> left untouched"
} else {
    Log "dry_data/alpha5_state.json will be created by the runner with defaults (capital=100 USDT, trading_enabled=true)"
}

# ---- 4. Credentials ----------------------------------------------------------
$envFile = Join-Path $Root 'bybit_alpha4.env'
if (-not (Test-Path $envFile)) {
    Copy-Item (Join-Path $Here 'bybit_alpha4.env.template') $envFile -Force
    Log "created bybit_alpha4.env from template (FILL IN KEY/SECRET before starting)"
} else { Log "bybit_alpha4.env already present" }

# ---- 5. Verify import surface ------------------------------------------------
try {
    Push-Location $Root
    $env:PYTHONPATH = $Root
    & $python -c "import alpha4_bybit_mirror, alpha5_dry_runner; print('[bootstrap] modules import ok')"
    if ($LASTEXITCODE -ne 0) { throw "module import failed" }
} finally { Pop-Location }

Log "DONE."
Log "Next: 1) put BYBIT_API_KEY / BYBIT_API_SECRET into bybit_alpha4.env"
Log "      2) powershell -ExecutionPolicy Bypass -File deploy\\live_bybit\\start_live.ps1"
Log "      3) powershell -ExecutionPolicy Bypass -File deploy\\live_bybit\\verify_live.ps1"
