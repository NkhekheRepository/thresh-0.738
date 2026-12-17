# Alpha watchdog â€” process + freshness monitor with self-healing.
#
# Checks, every INTERVAL_SEC: each expected runner/bot process alive AND
# each state file fresh (max STATE_MAX_AGE_SEC). Anything missing/stale is
# relaunched via start_stack.ps1 segments (idempotent). Logs every action
# to dry_data/watchdog.log. The only process it ever kills is a STALE alpha4
# Bybit mirror: start_stack cannot cure an alive-but-wedged process
# ("already up"), so the mirror must be cleared for the healer to relaunch it.
#
# Modes: -Once (single pass; used by scheduled task / manual runs)
#        -Loop (runs forever; used by the logon-shortcut fallback).
# Design: crash-only â€” if the watchdog dies, the next scheduled run or
# logon replaces it. No watchdog-of-watchdog.
param(
    [switch]$Loop,
    [int]$IntervalSec = 300,
    [int]$StateMaxAgeSec = 600
)

$D = "C:\Users\Nkhekhe\alpha_system\dry_data"
$W = "C:\Users\Nkhekhe\alpha_system"
$LOG = "$D\watchdog.log"
$STACK = "$W\start_stack.ps1"
$V = "$W\.venv\Scripts\python.exe"
# OPERATOR 2026-10-22 (SRE fleet trim): sidecars (tracker/omega/calibration/
# edge resolver) are stopped and must stay stopped. Must match
# start_stack.ps1 $SIDECARS_ENABLED or start_stack would relaunch them here.
# 2026-12-14: set to $false to match. While it was $true the tracker check below
# fired "tracker MISSING" on every pass and triggered a start_stack heal each
# time -- 9 alerts and a fleet relaunch every 5 minutes for a bot nobody runs.
$SIDECARS_WATCH_ON = $false

function WLog($m) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $LOG -Value "[$ts] $m"
}

function ProcAlive($pattern) {
    # CIM/WMI fails hard under host memory pressure (observed 2026-10-05:
    # "The paging file is too small for this operation"). With -ErrorAction
    # SilentlyContinue that failure was indistinguishable from "no such
    # process", so a live bot was reported dead and the heal was then
    # suppressed by the fresh-state branch -> never healed. Capture the error
    # and fail SAFE: when liveness cannot be determined, do not claim death.
    $err = $null
    $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue -ErrorVariable err
    if ($err -or ($null -eq $procs)) {
        $script:ProcAliveUnverified = $true
        return $true
    }
    $script:ProcAliveUnverified = $false
    return [bool]($procs | Where-Object { $_.CommandLine -like $pattern } | Select-Object -First 1)
}

function ProcCpuIdle($pattern) {
    # HUNG-DETECTION: process exists but is not burning CPU. A wedged bot that
    # still holds its PID would otherwise satisfy ProcAlive forever while
    # trading nothing (observed 2026-10-04: alpha5 hung 2h15m). Returns $true
    # only when the process is present AND its CPU time is effectively frozen.
    try {
        $err = $null
        $p = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue -ErrorVariable err |
             Where-Object { $_.CommandLine -like $pattern } | Select-Object -First 1
        if ($err -or ($null -eq $p)) { return $false }
        $gp = Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue
        if ($null -eq $gp) { return $false }
        $c1 = $gp.CPU
        Start-Sleep -Seconds 6
        $gp.Refresh()
        return ([math]::Abs($gp.CPU - $c1) -lt 0.05)
    } catch { return $false }
}

function StateAge($name) {
    $p = "$D\$name"
    if (-not (Test-Path -LiteralPath $p)) { return $null }
    return (Get-Date) - (Get-Item -LiteralPath $p).LastWriteTime |
        Select-Object -ExpandProperty TotalSeconds
}

function Check-Once {
    $actions = @()
    # RAM unification 2026-09-18: alpha3-6, alpha8/alphax/alpha2 in unified;
# alpha7 runs standalone LIVE (its own mutex). Process liveness =
# unified alive; per-bot health = state-file freshness.
    $liveIsOn = (Test-Path "$W\live.env") -and ((Get-Content "$W\live.env" | Where-Object { $_ -match '^\s*BINANCE_API_KEY\s*=' } | Measure-Object).Count -gt 0)
    if ($liveIsOn) {
        # alpha5/alpha7/alpha8 are the LIVE fleet and run STANDALONE (own
        # mutex + live.env), NOT inside unified_runner. Do not add
        # "<bot> (unified)" rows for them: the live unified_runner is started
        # with an explicit --bots list that omits them, so a "*unified_runner*"
        # pattern can never be satisfied for their state file and it produced
        # phantom "state stale" alerts that healed the whole stack for nothing.
        # OPERATOR DIRECTIVE 2026-10-05: fleet narrowed to alpha1/alpha5, then extended
        # to alpha1/alpha5/alpha7/alpha9. DISABLED_BOTS is the single source of truth:
        # a bot listed here is excluded from the unified --bots list AND dropped from
        # the watchdog watch list, so nothing will restart it. State for the disabled
        # bots was archived to dry_data/archive_disabled_<ts>/ before this change.
        # To re-enable a bot, add it back here and remove it from $DISABLED_BOTS.
        #
        # alpha9 VENUE-AWARE STATE FILE (2026-10-05): the generic venue layer writes
        # venue-scoped paths (scripts/live_venue.bot_state_paths). On Bybit, alpha9
        # writes alpha9_testnet_state.json, NOT alpha9_state.json. Watching the paper
        # name while alpha9 runs on Bybit would alert MISSING forever and heal-loop,
        # so resolve the same env source start_stack.ps1 uses and follow the venue.
        $a9State = "alpha9_state.json"; $a9Label = "alpha9 (PAPER, standalone)"
        foreach ($cf in @("$W\bybit_alpha9_test.env", "$W\bybit_test.env")) {
            if (Test-Path $cf) {
                $a9kv = @{}
                try {
                    # [A-Z0-9_] MUST include digits: bot keys are ALPHA9_*.
                    # A [A-Z_] class skipped them, so the venue never resolved and
                    # the watchdog watched the paper state file while alpha9 ran
                    # on Bybit -- a permanent false MISSING plus a heal loop.
                    Get-Content $cf | ForEach-Object {
                        if ($_ -match '^\s*([A-Z0-9_]+)\s*=\s*(.*)$') { $a9kv[$Matches[1]] = $Matches[2].Trim() }
                    }
                } catch {}
                if ($a9kv['ALPHA9_EXCHANGE'] -eq 'bybit') {
                    # "bybit_<env>" must match scripts/live_venue.bybit_suffix(),
                    # or this watches a file the runner never writes.
                    if ($a9kv['BYBIT_ENV'] -eq 'mainnet') { $a9Suffix = 'bybit_mainnet' }
                    else { $a9Suffix = 'bybit_testnet' }
                    $a9State = "alpha9_${a9Suffix}_state.json"
                    $a9Label = "alpha9 (BYBIT $a9Suffix, standalone)"
                }
                break
            }
        }
        # OPERATOR 2026-10-22 (SRE fleet trim): ONLY alpha4 (signal+mirror) and
        # alpha8 are watched. Everything else was stopped and disabled for RAM
        # and disk; watching a disabled bot would make this watchdog relaunch it
        # every pass. start_stack.ps1 $DISABLED_BOTS mirrors this list.
        $runners = @(
            # alpha8 removed 2026-12-14: start_stack has $ALPHA8_LIVE = $false
            # (LIVE paused 2026-11-18), so its state file can never freshen.
            # Watching it guaranteed one alert + one start_stack heal per pass.
        )
    } else {
        # See the operator directive above: same active set here.
        $runners = @(
            # alpha8 removed 2026-12-14: start_stack has $ALPHA8_LIVE = $false
            # (LIVE paused 2026-11-18), so its state file can never freshen.
            # Watching it guaranteed one alert + one start_stack heal per pass.
        )
    }
    $runners += @{pat='*unified_runner*'; state='alpha1_state.json'; label='alpha1 (unified, paper)'}
    $runners += @{pat='*unified_runner*'; state='alpha2_state.json'; label='alpha2 (unified, paper)'}
    $runners += @{pat='*unified_runner*'; state='alpha3_state.json'; label='alpha3 (unified, paper)'}
    $runners += @{pat='*unified_runner*'; state='alpha6_state.json'; label='alpha6 (unified, paper)'}
    $runners += @{pat='*unified_runner*'; state='alpha7_state.json'; label='alpha7 (unified, paper)'}
    $runners += @{pat='*unified_runner*'; state='alphax_state.json'; label='alphax (unified, paper)'}
    $runners += @{pat='*alpha5_dry_runner*'; state='alpha5_state.json'; label='alpha5 (standalone, paper)'}
    $runners += @{pat='*alpha9_dry_runner*'; state='alpha9_state.json'; label='alpha9 (standalone, paper)'}
    # alpha4 Bybit mirror (LIVE MAINNET, operator directive 2026-10-13): runs
    # independently of the Binance live.env switch; start_stack launches it
    # whenever bybit_alpha4.env exists (fail closed otherwise), so watch it
    # only then - watching a file that will never be written alerts forever.
    if (Test-Path -LiteralPath "$W\bybit_alpha4.env") {
        $runners += @{pat = "*alpha4_live_signal_runner*"; state = "alpha4_live_signal_state.json"; label = "alpha4 signal (paper brain, Bybit live)"}
        $runners += @{pat = "*alpha4_bybit_mirror*"; state = "alpha4_bybit_mirror_state.json"; label = "alpha4 (Bybit mirror, LIVE MAINNET)"}
    }
    foreach ($r in $runners) {
        $script:ProcAliveUnverified = $false
        $alive = ProcAlive $r.pat
        $age = StateAge $r.state
        if (-not $alive) {
            # A process-not-seen with a FRESH state file is a transient
            # detection blip (proven 2026-09-26: full-stack false MISSING
            # that duplicated the fleet). Heal only when the state is also
            # stale â€” a genuinely dead bot stops saving within a cycle.
            if (($null -eq $age) -or ($age -gt 180)) {
                $actions += "$($r.label) process MISSING + state stale"
            } else {
                WLog ("NOTE: {0} process not seen but state fresh ({1:N0}s) - transient, skip heal" -f $r.label, $age)
            }
        } elseif ($script:ProcAliveUnverified) {
            # Liveness could not be determined (CIM/WMI unavailable). Say so
            # explicitly instead of implying the bot is healthy.
            WLog ("WARN: {0} liveness UNVERIFIABLE (CIM/WMI unavailable) - assuming alive, no heal" -f $r.label)
        } elseif ((ProcCpuIdle $r.pat) -and ($null -ne $age) -and ($age -gt 120)) {
            # HUNG: PID exists but CPU is frozen AND state has stopped
            # advancing. Neither the "dead" nor the "alive" path caught this
            # before; it is the 2026-10-04 alpha5 outage signature.
            $actions += "$($r.label) HUNG (process present, CPU idle, state stale $([math]::Round($age))s)"
        } elseif ($null -eq $age) {
            $actions += "$($r.label) state file MISSING"
        } elseif ($age -gt $StateMaxAgeSec) {
            $actions += "$($r.label) STALE ($([math]::Round($age))s > ${StateMaxAgeSec}s)"
        }
    }
    # tracker sidecar: DISABLED 2026-10-22 (operator fleet trim, RAM). Keeping
    # this check would fire "tracker MISSING" every pass and heal-loop start_stack
    # forever. Re-enable together with $SIDECARS_ENABLED in start_stack.ps1.
    if ($SIDECARS_WATCH_ON -and -not (ProcAlive "*track_candidate_outcomes_live*")) { $actions += "tracker MISSING" }
    foreach ($port in @(8000, 8501)) {
        $l = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if (-not $l) { $actions += "dashboard port $port NOT LISTENING" }
    }
    # Portfolio risk snapshot (Edge 6): refreshes fund exposure/VaR/high-water
    # and owns the 40% kill switch. Ban-aware internally (skips cleanly on
    # -1003). Runs every pass regardless of heal actions.
    try {
        & $V "$W\portfolio\risk.py" --check 2>&1 | Select-Object -Last 1 | ForEach-Object { WLog "risk: $_" }
    } catch { WLog "risk check failed: $_" }
    if ($actions.Count -eq 0) {
        WLog "ok - all runners fresh, dashboards listening"
        return
    }
    foreach ($a in $actions) { WLog "ALERT: $a" }
    # BAN DEFER (2026-09-28, permanent ban fix): relaunching live bots fires
    # ~75 leverage-setup calls each; doing that into an active -1003 renews
    # it. If the shared ban flag is set, defer the entire heal â€” the tape
    # guard below already covers the stale-feed case; this covers bans with
    # a fresh tape. Re-check next pass; nothing is lost by waiting 5 min.
    try {
        $banf = "$D\api_ban.json"
        if (Test-Path -LiteralPath $banf) {
            $bj = Get-Content -LiteralPath $banf -Raw | ConvertFrom-Json
            $bu = [double]($bj.banned_until)
            $nowEp = ([DateTimeOffset]::UtcNow).ToUnixTimeSeconds()
            if ($bu -gt $nowEp) {
                WLog ("heal DEFERRED: shared IP ban active until {0} - no relaunches (would renew it)" -f ([DateTimeOffset]::FromUnixTimeSeconds([long]$bu).ToString("HH:mm:ss")))
                WLog "feed pass done (ban-deferred)"
                return
            }
        }
    } catch {}
    # FEED-GUARD (2026-09-28): do NOT heal while the shared price tape is
    # stale. A dead/stale tape means (a) the live bots cannot trade, and (b)
    # their boot-time leverage setup fires ~75 signed calls per bot, which
    # extends an active -1003 ban. Proven 2026-09-28: the watchdog healed the
    # live fleet at 14:55 during a ban. Healing here is pure downside.
    $tapeFresh = $false
    try {
        $tf = Get-ChildItem "$D\price_tape\futures\*.json" -ErrorAction Stop |
              Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($tf -and ((Get-Date) - $tf.LastWriteTime).TotalSeconds -lt 60) { $tapeFresh = $true }
    } catch {}
    if (-not $tapeFresh) {
        WLog "heal SKIPPED: futures price tape stale/dead - live bots would burn API on boot and cannot trade anyway"
        WLog "feed pass done (no heal)"
        return
    }
    # Alive-but-wedged mirror cannot be cured by start_stack ("already up"):
    # clear a stale one here so the alpha4 segment relaunches it. 120s matches
    # the HUNG threshold; the mirror writes its state every ~11s.
    $mirAge = StateAge "alpha4_bybit_mirror_state.json"
    if (($null -eq $mirAge) -or ($mirAge -gt 120)) {
        $mirAgeTxt = if ($null -eq $mirAge) { "missing" } else { [math]::Round($mirAge) }
        $mirKilled = $false
        Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -like "*alpha4_bybit_mirror*" } |
            ForEach-Object {
                Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
                $mirKilled = $true
            }
        if ($mirKilled) { WLog "killed stale alpha4 Bybit mirror (state age ${mirAgeTxt}s) - healer relaunches it" }
    }
    WLog "healing via start_stack.ps1"
    # Start-Process -Wait waits on the PROCESS, not on stdout handles. The old
    # `powershell.exe ... | Out-Null` form wedged this watchdog twice on
    # 2026-10-15 (11:21 for 12h, 23:23): any process the stack launched kept
    # the pipe's write end open, so this parent never saw EOF even after the
    # stack finished - and MultipleInstances=IgnoreNew then refused every
    # subsequent scheduled run while the wedged instance "held" the task.
    $heal = Start-Process -FilePath "powershell.exe" `
        -ArgumentList "-ExecutionPolicy Bypass -File `"$STACK`"" `
        -WorkingDirectory $W -WindowStyle Hidden -PassThru
    # SRE 2026-10-15 defense-in-depth on top of the pipe fix above: even a
    # healthy start_stack can hang, and an unbounded wait silently freezes
    # heals until a human notices. Cap at 5 min (longest legit pass: ~2-3 min
    # because of the live-launch 90 s staggers). Children it started persist.
    if (-not $heal.WaitForExit(300000)) {
        WLog "heal pass exceeded 300s - killing hung start_stack child"
        Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -like "*start_stack.ps1*" } |
            ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    }
    WLog "heal pass done"
}

if ($Loop) {
    WLog "watchdog loop started (every ${IntervalSec}s)"
    while ($true) {
        try { Check-Once } catch { WLog "ERROR: $_" }
        Start-Sleep -Seconds $IntervalSec
    }
} else {
    Check-Once
}
