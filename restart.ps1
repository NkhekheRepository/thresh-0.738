$env:BINANCE_DEMO_LIVE='false'
$env:BINANCE_USE_LIVE='true'
$env:BINANCE_USE_TESTNET='false'
$env:TRADING_MODE='testnet'
$env:PYTHONUNBUFFERED='1'

# Web dashboard disabled by default (temporary). Set to $true to auto-start
# the FastAPI backend + Streamlit frontend as part of a full restart.
$DASHBOARD_ENABLED = $false  # unified dashboard :8000/:8501 covers all bots; per-bot dashboards retired 2026-09-18

# Kill any stale runner/bot instances — match by command line, not install path,
# so duplicates outside the .venv (e.g. base Python) are caught too.
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object {
    $_.CommandLine -like "*unified_runner.py*" -or $_.CommandLine -like "*alpha3_dry_runner.py*" -or $_.CommandLine -like "*tg_bot_alpha2.py*"
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2

# Unified runner (2026-09-18, RAM optimization): all 6 bots in ONE process.
Start-Process -FilePath "C:\Users\Nkhekhe\alpha_system\.venv\Scripts\python.exe" -ArgumentList "unified_runner.py" -WorkingDirectory "C:\Users\Nkhekhe\alpha_system" -RedirectStandardOutput "C:\Users\Nkhekhe\alpha_system\dry_data\unified_runner_stdout.log" -RedirectStandardError "C:\Users\Nkhekhe\alpha_system\dry_data\unified_runner_stderr.log" -WindowStyle Hidden

Start-Sleep -Seconds 2

# Telegram removed 2026-09-18 (dashboard-only management) — bot launch disabled.

Write-Output "Restarted unified runner (all 6 bots)"
Start-Sleep -Seconds 5

# Verify exactly one instance of each is alive
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object {
    $_.CommandLine -like "*unified_runner.py*" -or $_.CommandLine -like "*alpha3_dry_runner.py*" -or $_.CommandLine -like "*tg_bot_alpha2.py*"
} | Select-Object ProcessId, Name, CommandLine

# Bring up the web dashboard (FastAPI :8000 + Streamlit :8501) only if enabled
if ($DASHBOARD_ENABLED) {
    & "C:\Users\Nkhekhe\web_dashboard\start_dashboard.ps1"
}