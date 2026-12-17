<#
.SYNOPSIS
  Stop the local Alpha5 + Bybit mirror + Command Center processes.

.NOTES
  This is a hard stop of the local child processes only. It does NOT flatten
  open Bybit positions — the venue TP/SL brackets stay attached to every leg.
  To flatten the book first, use the runner command file (see README "Ops"):
     dry_data/alpha5_cmd.json  {"action":"stop"} -> {"action":"flatten"} -> {"action":"start"}
  and wait ~10s between each.
#>
$ErrorActionPreference = 'Stop'
$patterns = @(
    '*pricefeed.py*--base*fapi.binance*',
    '*alpha5_dry_runner*',
    '*alpha4_bybit_mirror*',
    '*uvicorn*backend:app*',
    '*streamlit*frontend.py*'
)
$killed = 0
$procs = Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue
foreach ($p in $procs) {
    if (-not $p.CommandLine) { continue }
    foreach ($pat in $patterns) {
        if ($p.CommandLine -like $pat) {
            Write-Host "[stop] killing pid=$($p.ProcessId) $($p.CommandLine.Substring(0, [Math]::Min(90, $p.CommandLine.Length)))"
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
            $killed++
            break
        }
    }
}
if ($killed -eq 0) { Write-Host '[stop] nothing matched (stack already down)' }
else { Write-Host "[stop] stopped $killed process(es)" }
