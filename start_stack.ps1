# Alpha stack launcher ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â idempotent, log-redirected, safe to run at boot.
# Starts: pricefeeds (both venues), unified runners (all 6 bots paper),
# unified dashboard
# pair (:8000/:8501). Existing instances are left alone (runners self-guard
# via mutex; dashboards bind-fail if ports are taken). Every launch is
# gated by a per-role import smoke test (Test-Interpreter) so a wrong
# interpreter can never spawn corpse processes. Run: powershell
# -ExecutionPolicy Bypass -File start_stack.ps1. Survives reboot via the
# logon shortcut (AlphaStack.lnk) + AlphaWatchdog scheduled task.
# O1 (REVERTED 2026-09-17): base interpreter lacks streamlit/plotly/
# matplotlib/telegram ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â direct launch killed frontend + tg bots. Back to
# venv python (shim overhead ~30MB, harmless). NEVER change $V without
# running the per-role import smoke test below on the new interpreter.
$ErrorActionPreference = "Continue"
$V = "C:\Users\Nkhekhe\alpha_system\.venv\Scripts\python.exe"
$W = "C:\Users\Nkhekhe\alpha_system"
$D = "$W\dry_data"
$WD = "C:\Users\Nkhekhe\web_dashboard"
$LOG = "$D\start_stack.log"

function Log($m) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $LOG -Value "[$ts] $m"
}

function Running($pattern) {
    # Canonical-interpreter guard: only the venv python.exe (the shim) counts.
    # The shim spawns base python.exe as child with same cmdline ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â filter by
    # ExecutablePath to avoid double-counting. Strays reaped by Stop-Strays.
    return [bool](Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like $pattern -and $_.ExecutablePath -like "*\.venv\Scripts\python.exe" } | Select-Object -First 1)
}

function RunningAny($pattern) {
    # Liveness check that ignores the interpreter. Use for standalone paper books:
    # the venv python.exe is a redirector shim and the real worker is a base
    # python.exe, so Running() (venv-only) reports "not up" whenever the shim has
    # exited -> the launcher launches a SECOND copy on every run. Duplicates then
    # race on the same state file.
    return [bool](Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like $pattern } | Select-Object -First 1)
}

function Stop-Strays() {
    # Reap non-venv stack processes (wrong interpreter = stale duplicate
    # writer). Surgical: only stack-role command lines, never other work.
    $roles = "*pricefeed.py*", "*unified_runner*", "*backend:app*", "*frontend.py*",
             "*alpha_omega*", "*alpha*_dry_runner.py", "*tg_bot_*"
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $c = $_.CommandLine
            ($_.ExecutablePath -notlike "*\.venv\Scripts\python.exe") -and ($roles | Where-Object { $c -like $_ } | Select-Object -First 1)
        } | ForEach-Object {
            try {
                Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop
                Log ("reaped stray pid={0} cmd={1}" -f $_.ProcessId, $_.CommandLine.Substring(0, [Math]::Min(100, $_.CommandLine.Length)))
            } catch { Log ("reap-failed pid={0} : {1}" -f $_.ProcessId, $_) }
        }
}

$ROLE_DEPS = @{
    "runner"    = @("requests", "numpy", "joblib");
    "unified"   = @("requests", "numpy", "joblib");
    "omega"     = @();
    "bot"       = @("requests", "telegram");
    "pricefeed" = @("requests");
    "funding-cache" = @("requests");
    "backend"   = @("fastapi", "uvicorn", "pandas");
    "frontend"  = @("streamlit", "plotly", "pandas");
}

function Test-Interpreter($file, $role) {
    # Pre-launch smoke test: refuse to spawn a corpse. Returns $true if the
    # interpreter at $V imports every module the role needs. Logs LOUDLY.
    $mods = $ROLE_DEPS[$role]
    if (-not $mods) { return $true }
    try {
        $probe = "import " + ($mods -join ", ")
        & $V -c $probe 2>&1 | Out-Null
    } catch {
        Log "SMOKE-FAIL $file ($role): interpreter probe crashed: $_"
        return $false
    }
    if ($LASTEXITCODE -ne 0) {
        Log "SMOKE-FAIL $file ($role): missing module (exit $LASTEXITCODE)"
        return $false
    }
    return $true
}

# OPERATOR 2026-12-14 (LIVE-ONLY): the Bybit account runs ONE bot. Everything
# that is not the live path is refused at this single chokepoint, which is also
# what the 5-minute watchdog heals through -- so a heal pass can never resurrect
# the paper fleet. Revert by setting $LIVE_ONLY = $false.
$LIVE_ONLY = $true
$LIVE_ONLY_FILES = @('pricefeed.py', 'alpha5_dry_runner.py', 'alpha4_bybit_mirror.py')
# Launch() takes a TAG, not a filename ($LIVE_ONLY_FILES therefore never
# matched and refused the live path too -> after the 2026-12-15 reboot the whole
# stack stayed down). Allow-list by the tags the live Launch lines actually use.
$LIVE_ONLY_TAGS = @('pricefeed-futures', 'alpha5-live', 'alpha4-bybit-mirror', 'alpha5-paper', 'funding-cache')
# 'alpha5-paper' is the brain the Bybit mirror reads (alpha5 never trades live
# itself in this setup) -- refusing it starves the mirror.

function Launch($file, $cmdArgs, $out, $err, $envExtra) {
    if ($LIVE_ONLY -and ($LIVE_ONLY_TAGS -notcontains $file) -and ($LIVE_ONLY_FILES -notcontains $file)) {
        Log "LIVE-ONLY: refused $file (paper fleet disabled)"
        return
    }
    if (-not (Test-Interpreter $file $file)) {
        Log "REFUSED $file : interpreter at $V lacks required modules (see SMOKE-FAIL above)"
        return
    }
    $envBak = @{}
    foreach ($k in $envExtra.Keys) { $envBak[$k] = (Get-Item "Env:$k" -ErrorAction SilentlyContinue).Value; Set-Item "Env:$k" $envExtra[$k] }
    try {
        Start-Process -FilePath $V -ArgumentList $cmdArgs -WorkingDirectory $W `
            -RedirectStandardOutput $out -RedirectStandardError $err -WindowStyle Hidden
        Log "launched $file $cmdArgs"
    } catch {
        Log "FAILED $file : $_"
    } finally {
        foreach ($k in $envBak.Keys) {
            if ($null -eq $envBak[$k]) { Remove-Item "Env:$k" -ErrorAction SilentlyContinue }
            else { Set-Item "Env:$k" $envBak[$k] }
        }
    }
}

# SRE 2026-10-15: serialize launcher runs (mutex held for this process).
# On 2026-10-15 11:18-11:22 stacked heal passes ran start_stack concurrently;
# they raced the Running() checks and duplicated the calibration +
# forward-resolve sidecars. A named mutex makes concurrent runs impossible:
# a late run exits immediately instead of double-launching anything.
$stackMutex = $null
try { $stackMutex = New-Object System.Threading.Mutex($false, 'Global\AlphaStackLauncher') }
catch {
    try { $stackMutex = New-Object System.Threading.Mutex($false, 'Local\AlphaStackLauncher') }
    catch { $stackMutex = $null }
}
if ($stackMutex -and -not $stackMutex.WaitOne(0)) {
    Log "another start_stack run is in progress - exiting this run"
    exit 0
}

Log "=== stack start ==="
# Stop-Strays DISABLED 2026-09-20: the venv python.exe is a redirector shim ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â
# every venv launch spawns its real worker as base-interpreter python.exe
# (same CLI, child of the shim). The old (*.venv*-negative) filter matched
# those WORKERS and every heal pass murdered the live fleet (incl. live
# alpha7's worker). Running() now filters on ExecutablePath (shim-aware);
# keep Stop-Strays off unless re-enabled with the same shim-aware filter.
# Stop-Strays
$base = @{
    "TRADING_MODE" = "testnet"; "BINANCE_USE_LIVE" = "false";
    "BINANCE_USE_TESTNET" = "true"; "PYTHONUNBUFFERED" = "1"; "PYTHONPATH" = "."
}
# SRO 2026-10-06: BLAS/OpenMP thread caps. UNSET by default, so OpenBLAS and
# friends size their pools to core count (8) PER PROCESS Ã¢â‚¬â€ and unified_runner
# runs 5 bots in one process, so one interpreter can hold dozens of spinning
# worker threads for numpy/sklearn work that is genuinely single-threaded here
# (JSON + REST at 0.1-0.4 cores). The cost is stack memory, context switches and
# scheduler pressure, not throughput. Cap = 2: above the ~1 core of real work,
# far below the oversubscribed default. Inherited by every role via $urun/$base
# clones. Launcher-level only Ã¢â‚¬â€ no strategy, sizing or exit logic touched.
$base['OMP_NUM_THREADS'] = '2'
$base['OPENBLAS_NUM_THREADS'] = '2'
$base['MKL_NUM_THREADS'] = '2'
$base['NUMEXPR_NUM_THREADS'] = '2'
$base['VECLIB_MAXIMUM_THREADS'] = '2'
# Phase 1 price tape: FUTURES ONLY at 20s. PROVEN 2026-09-26: restoring
# mainnet+testnet feeds re-triggered -1003 within ~15 min (true weight well
# above the naive estimate once klines/bookTicker weights + bot polling +
# restart churn are counted). Paper bots use HTTP fallback. Running() guard +
# the python-level mutex each prevent duplicates; both must agree, neither
# alone is trusted after the 2026-09-26 duplicate-generation incident.
# FUTURES FEED: throttled REST at 20s keeps tape age under the runners'
# TAPE_MAX_AGE=25s so entries do not trip the stale-tape halt. A 30s interval
# would breach that threshold and silently halt trading. Do NOT shorten this
# interval or re-add venues without re-checking total weight against a live
# ban-free soak. fapi WebSocket currently completes the handshake but
# delivers zero bytes on this IP (connect-but-silent), so WS cannot replace
# this feed yet.
$pff = Running "*pricefeed.py*--base*fapi.binance*"
if (-not $pff) { Launch "pricefeed-futures" @("pricefeed.py", "--base", "https://fapi.binance.com/fapi/v1", "--interval", "20") "$D\pricefeed_futures_stdout.log" "$D\pricefeed_futures_stderr.log" $base } else { Log "pricefeed futures already up" }
# WS-FEED disabled (connect-but-silent on this IP; adds weight for no data)
# WEIGHT BUDGET (fapi ~2400/min shared IP limit; 2026-09-28 audit after 3rd ban):
#   futures pricefeed 20s (70 klines + books) ......... ~420/min
#   2 live bots signed polling (positionRisk+account/10s) ~120/min
#   paper bots direct HTTP ............................ 0 (BAN-SAFE gated 2026-09-28;
#     7 paper bots x 70 symbols/10s was sustaining the bans ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â tapes only now)
#   TCA/manual diagnostics ............................ by hand, <=170 req/run max,
#     NEVER during an active ban (every served request renews the expiry).
#   Typical steady-state total ....................... ~550/min (~23%, 4x headroom)
# Restart bursts (leverage setup, imports) spike briefly ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â never restart the
# whole stack twice within 5 minutes, and never run TCA + restart together.
$a4 = $base.Clone()
foreach ($kv in @{"ALPHA4_TESTNET_LIVE" = "false"; "BINANCE_DEMO_LIVE" = "false";
    "ALPHA4_PRICE_BASE" = "https://api.binance.com/api/v3"; "ALPHA4_MAINNET_PRICE" = "true"}.GetEnumerator()) {
    $a4[$kv.Key] = $kv.Value
}

# Unified runner (2026-09-18, RAM optimization): all 6 bots in ONE process.
# Each bot module snapshots its own env at import (see unified_runner.py
# BOT_ENV ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â values mirrored from $base/$a4/$paper below), so the union env
# here never leaks across bots. Standalone alpha*_dry_runner processes are
# obsolete: their per-bot mutexes are held by the unified process, which
# also refuses duplicates via its own mutex.
$urun = @{
    "TRADING_MODE" = "testnet"; "BINANCE_USE_LIVE" = "false";
    "BINANCE_USE_TESTNET" = "true"; "BINANCE_DEMO_LIVE" = "false";
    "ALPHA4_TESTNET_LIVE" = "false";
    "ALPHA4_PRICE_BASE" = "https://api.binance.com/api/v3";
    "ALPHA4_MAINNET_PRICE" = "true";
    "PYTHONUNBUFFERED" = "1"; "PYTHONPATH" = "."
}
# SRO 2026-10-06: BLAS/OpenMP thread caps (rationale above $base). $urun is the
# clone source for unified, alpha5, alpha9 and the sidecars, so capping here
# covers every process that loads numpy/sklearn. Set explicitly rather than
# inherited so $paper/$a4 cannot reintroduce the default.
$urun['OMP_NUM_THREADS'] = '2'
$urun['OPENBLAS_NUM_THREADS'] = '2'
$urun['MKL_NUM_THREADS'] = '2'
$urun['NUMEXPR_NUM_THREADS'] = '2'
$urun['VECLIB_MAXIMUM_THREADS'] = '2'
# Funding-rate cache sidecar (2026-12-16 meta-filter audit): downloads public
# Bybit funding history to dry_data/funding_rates_cache.json. Read-only HTTP,
# no trading; alpha5 reads the local cache offline for its paper PnL labels.
$fcache = Running "*fetch_funding_rates.py*"
if (-not $fcache) {
    Launch "funding-cache" @("scripts/fetch_funding_rates.py", "--loop", "3600") "$D\funding_cache_stdout.log" "$D\funding_cache_stderr.log" $urun
} else { Log "funding cache already up" }
# Live keys (must be read before unified bot list so live bots can be excluded)
$live_keys = @{}
if (Test-Path "$W\live.env") {
    try {
        Get-Content "$W\live.env" | ForEach-Object {
            # Digits included for ALPHA9_*/ALPHA5_* style keys (see note below).
            if ($_ -match '^\s*([A-Z0-9_]+)\s*=\s*(.+)$') {
                $live_keys[$Matches[1]] = $Matches[2].Trim()
            }
        }
    } catch {}
}
# alpha5/7/8 run standalone live; they MUST stay out of the unified list ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â
# unified imports runner modules in-process, so a shared bot would hold one
# state file from two processes AND trip the per-bot mutex on import.
# (alpha4 was live 2026-09-25/26, removed 2026-09-26 ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â back in unified.
# alphax was live, replaced by alpha7 2026-09-28 ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â back in unified.
# alpha5 joined live 2026-09-28 on a 1-slot PROBATION ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â see
# portfolio/allocator.py PROBATION_SLOTS for the pre-registered exit gates.)
# LIVE fleet = 1 bot (alpha5) ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â operator decision 2026-10-02. Alpha 8 was
# removed from live (flattened first: ZAMAUSDT live-closed 03:12Z, no orphan
# legs) and Alpha 9 was never live. Alpha 8 now runs PAPER via the unified
# runner. Do NOT re-add alpha8/alpha9 here without re-adding a Launch line below.
# STANDALONE bots: these run as their OWN process and MUST stay out of the
# unified --bots list (unified imports runner modules in-process, so a bot in
# both places would hold one state file from two processes AND trip the
# per-bot mutex on import).
# OPERATOR DIRECTIVE 2026-10-06: ALPHA5 LIVE DISABLED. Alpha 5 was the sole live
# Binance bot and had an orphaned live VTHOUSDT long; it was flattened
# (reduceOnly SELL, verified flat via positionRisk) before this change. Alpha 5
# now runs non-live. It stays standalone, so $liveBots is no longer a function of
# whether live.env happens to have keys -- keeping alpha5 out of unified must not
# depend on credential presence, or deleting live.env would silently put alpha5 in
# unified and collide with its standalone launch.
$liveBots = @("alpha8","alpha5")
$ALPHA5_LIVE = $false
# OPERATOR 2026-10-15 (SWAP): ALPHA8 takes the Binance live slot running the
# alpha4 parameter clone (ALPHA8-E002); ALPHA7 live is DISABLED and returns to
# the unified paper fleet. alpha8 runs as its OWN process against the live
# account, so it MUST be excluded from the unified --bots list: unified imports
# runner modules in-process, so a bot in both places would hold one state file
# from two processes AND trip the per-bot mutex on import. Its own Launch line
# lives in the ALPHA8 LIVE block below; the ALPHA7 LIVE block is now inert.
$ALPHA7_LIVE = $false
$ALPHA8_LIVE = $false  # operator 2026-11-18: LIVE paused; zero positions verified
$BYBIT_MIRROR_LIVE = $true  # OPERATOR 2026-12-02: Bybit mainnet mirror ENABLED ($10 total notional cap)
$unifiedBots = @("alpha1","alpha2","alpha3","alpha4","alpha5","alpha6","alpha7","alpha8","alpha9","alphax") | Where-Object { $_ -notin $liveBots } | Where-Object { $_ -ne "alpha9" }
# OPERATOR DIRECTIVE 2026-10-05: fleet narrowed to alpha1/alpha5, then extended
# to alpha1/alpha5/alpha7/alpha9, extended 2026-10-06 to include alpha2,
# then alpha3 (K80/TP2/0.68) and alpha4 (K100/TP2/0.68, 75-symbol universe).
# DISABLED_BOTS controls the unified --bots list. The watchdog has its own
# watch list and does NOT filter this array, so remove the bot's watchdog
# entries separately. State for disabled bots was archived before this change.
# To re-enable a bot, remove it from $DISABLED_BOTS below and restore its
# watchdog entry.
# OPERATOR 2026-10-22 (SRE fleet trim): ONLY alpha4 (signal+mirror) and alpha8
# (Binance live) may run. Every other bot is disabled here so neither this
# launcher nor the watchdog can bring it back. watchdog.ps1 mirrors this list.
$DISABLED_BOTS = @("alpha4")
$unifiedBots = $unifiedBots | Where-Object { $_ -notin $DISABLED_BOTS }
if ($DISABLED_BOTS.Count) {
    Log "DISABLED by operator 2026-10-21: $($DISABLED_BOTS -join ',') (unified active: $($unifiedBots -join ','))"
}
# alpha9 excluded: runs standalone via restart-alpha9.ps1 (paper A/B with per-bot
# model override, 2026-10-04). Its module-level mutex would refuse a second copy
# inside unified AND block the standalone launch ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â so it must live in exactly one place.
$unifiedList = ($unifiedBots -join ",")
# OPERATOR 2026-10-22 (SRE RAM/TRIM): unified paper fleet OFF. Only Alpha 4
# (Bybit signal+mirror) and Alpha 8 (Binance live) are allowed to run. Set to
# 'true' to bring the 6-bot paper fleet back (also clear $DISABLED_BOTS).
$PAPER_ENABLED = 'true'  # unified paper runner disabled by operator 2026-10-22
# SRE 2026-10-22: advisory/sidecar launches below are gated by this one flag so
# the fleet trim is a single switch instead of 6 scattered edits.
$SIDECARS_ENABLED = $true
$ur = Running "*unified_runner*"
if ($PAPER_ENABLED -ne 'true') {
    $upList = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*unified_runner*" }
    foreach ($up in $upList) {
        Stop-Process -Id $up.ProcessId -Force -ErrorAction SilentlyContinue
        Log "paper runner disabled (live-only mode) - stopped unified PID"
    }
    Log "paper runner disabled (live-only mode) - skipping unified"
} elseif (-not $ur) { Launch "unified" @("unified_runner.py", "--bots", $unifiedList) "$D\unified_runner_stdout.log" "$D\unified_runner_stderr.log" $urun } else { Log "unified runner already up (bots=$unifiedList live=$($liveBots -join ','))" }
# Alpha 9 (PAPER, standalone - re-enabled by operator 2026-10-05). It is
# deliberately NOT in $unifiedList: alpha9's module-level mutex would refuse a
# second copy inside unified AND block this standalone launch, so it must live
# in exactly one place. $urun is paper/testnet env (no live keys), and the
# runner additionally hard-defaults to paper when BINANCE_API_* are absent.
# --- Alpha 9 VENUE SWITCH -------------------------------------------------
# alpha9 is the first consumer of the generic venue layer (scripts/live_venue.py).
# ALPHA9_EXCHANGE = paper (default) | binance | bybit. Exactly ONE live venue per
# process: alpha9 never trades on Binance and Bybit at once.
#
# Bybit branch reads bybit_alpha9_test.env (gitignored) and falls back to the
# shared bybit_test.env so ANY bot can later reuse the same launcher with
# <BOT>_EXCHANGE / bybit_<bot>_test.env. Credentials are passed via envExtra,
# which Launch() restores after Start-Process, so Bybit secrets never leak into
# the Binance launches below or into the parent shell.
#
# PHASE GATE: BYBIT_AUTOTRADE / ALPHA9_BYBIT_AUTOTRADE must stay false until a
# controlled-execution canary has passed. false = read-only connectivity only
# (balances/positions/orders); the runner refuses every write.
$a9r = Running "*alpha9_dry_runner*"
if (-not $a9r -and -not $SIDECARS_ENABLED) {
    Log "alpha9 DISABLED by operator 2026-10-22 (only alpha4 + alpha8 may run)"
} elseif (-not $a9r) {
    # SRO 2026-10-06: stderr leak is NOT suppressed from here. A third-party
    # import re-arms the warnings filters after interpreter start (proved by
    # the operator's own finding at alpha5_dry_runner.py:2564), so
    # PYTHONWARNINGS=... in the child env cannot win - verified empirically
    # three ways (module-scoped, message-scoped, bare ignore) at ~1.2 MB/min.
    # The durable fix is an in-file warnings.filterwarnings() placed AFTER all
    # imports, as alpha5 already does. alpha9_dry_runner.py is trading code and
    # was out of scope, so no filter was added. Containment instead comes from
    # rotate_logs.ps1 (daily 04:00 scheduled task) capping dry_data/*.log.
    $a9env = @{}
    $bybitEnvFile = $null
    foreach ($cf in @("$W\bybit_alpha9_test.env", "$W\bybit_test.env")) {
        if (Test-Path $cf) { $bybitEnvFile = $cf; break }
    }
    if ($bybitEnvFile) {
        try {
            Get-Content $bybitEnvFile | ForEach-Object {
                # [A-Z0-9_] MUST include digits: bot keys are ALPHA9_* / ALPHA5_*.
                # A [A-Z_] class silently skips them, so ALPHA9_EXCHANGE=bybit would
                # never parse and this bot would quietly keep running on paper.
                if ($_ -match '^\s*([A-Z0-9_]+)\s*=\s*(.*)$') {
                    $val = $Matches[2].Trim()
                    if ($val -ne "" -and -not $val.StartsWith("#")) { $a9env[$Matches[1]] = $val }
                }
            }
        } catch { Log "alpha9 bybit env read failed: $($_.Exception.Message)" }
    }
    $a9Venue = $a9env['ALPHA9_EXCHANGE']
    if (-not $a9Venue) { $a9Venue = $urun['ALPHA9_EXCHANGE'] }
    if ($a9Venue -eq 'bybit') {
        # Bybit was REQUESTED. It is only honoured when it is actually usable.
        # An unusable Bybit config degrades to PAPER rather than skipping the
        # launch: paper never touches an exchange, so it is the safe default,
        # and a bot that silently stops running is a worse outcome than a bot
        # running on paper. Every degradation is logged so it is never silent.
        $bybitBlocked = $null
        if (-not $a9env['BYBIT_API_KEY'] -or -not $a9env['BYBIT_API_SECRET']) {
            $bybitBlocked = "no BYBIT_API_KEY/SECRET in $bybitEnvFile"
        } elseif ($a9env['BYBIT_ENV'] -and $a9env['BYBIT_ENV'] -ne 'testnet') {
            $bybitBlocked = "BYBIT_ENV=$($a9env['BYBIT_ENV']) is not testnet"
        }
        if ($bybitBlocked) {
            Log "alpha9 bybit UNAVAILABLE ($bybitBlocked) - falling back to PAPER"
            Launch "alpha9-paper" @("-u", "alpha9_dry_runner.py", "--stake", "0.12", "--leverage", "20", "--interval", "15") "$D\alpha9_live_stdout.log" "$D\alpha9_live_stderr.log" $a9p
        } else {
            $a9b = $urun.Clone()
            foreach ($kv in $a9env.GetEnumerator()) { $a9b[$kv.Key] = $kv.Value }
            $a9b['ALPHA9_EXCHANGE'] = 'bybit'
            # Hard-off every Binance execution switch so a misconfigured host
            # cannot leave a second live path open behind the Bybit one.
            $a9b['BINANCE_USE_LIVE'] = 'false'
            $a9b['BINANCE_DEMO_LIVE'] = 'false'
            $a9b['ALPHA9_TESTNET_LIVE'] = 'false'
            $a9b['ALPHA9_LIVE'] = 'false'
            Launch "alpha9-bybit" @("-u", "alpha9_dry_runner.py", "--stake", "0.12", "--leverage", "20", "--interval", "15") "$D\alpha9_bybit_stdout.log" "$D\alpha9_bybit_stderr.log" $a9b
            Log "alpha9 launched on BYBIT ($bybitEnvFile, autotrade=$($a9env['ALPHA9_BYBIT_AUTOTRADE']))"
        }
    } else {
        Launch "alpha9-paper" @("-u", "alpha9_dry_runner.py", "--stake", "0.12", "--leverage", "20", "--interval", "15") "$D\alpha9_live_stdout.log" "$D\alpha9_live_stderr.log" $a9p
    }
} else {
        # Already running: log the venue we actually see, so an operator can tell
        # paper from Bybit without cross-referencing the env file.
        $a9v = 'unknown'
        if ($a9r -and $a9r.CommandLine -match 'alpha9_dry_runner') {
            $a9pid = ($a9r | Select-Object -First 1).ProcessId
            $a9cmd = (Get-CimInstance Win32_Process -Filter "ProcessId=$a9pid" -ErrorAction SilentlyContinue).CommandLine
            if ($a9cmd) { $a9v = 'paper/binance (bybit writes a distinct log name)' }
        }
        Log "alpha9 already up (venue=$a9v)"
    }
# Alpha Omega advisor (hourly, advisory-only, ~50MB stdlib-only). No trading.
$om = Running "*alpha_omega*"
if (-not $om -and -not $SIDECARS_ENABLED) { Log "omega DISABLED by operator 2026-10-22 (RAM trim)" }
elseif (-not $om) { Launch "omega" @("alpha_omega.py") "$D\alpha_omega_stdout.log" "$D\alpha_omega_stderr.log" $urun } else { Log "omega already up" }
# Candidate outcome tracker (always-on sidecar, ~10MB, polls every 60s)
$tr = Running "*track_candidate_outcomes_live*"
if (-not $tr -and -not $SIDECARS_ENABLED) { Log "tracker DISABLED by operator 2026-10-22 (RAM trim)" }
elseif (-not $tr) { Launch "tracker" @("scripts/track_candidate_outcomes_live.py", "--loop") "$D\track_outcomes_stdout.log" "$D\track_outcomes_stderr.log" $urun } else { Log "tracker already up" }
# Per-bot calibration sidecar (CALIB-E002). Fits a Platt map on each bot's OWN
# closed trades once it has 200, so per-bot gates read that bot's own win
# probability instead of one fleet-wide curve. Idempotent: refuses to refit
# while a map is active, so the transform cannot compound.
$cal = Running "*per_bot_calibration_live*"
if (-not $cal -and -not $SIDECARS_ENABLED) { Log "per-bot calibration DISABLED by operator 2026-10-22 (RAM trim)" }
elseif (-not $cal) { Launch "calibration" @("scripts/per_bot_calibration_live.py", "--loop") "$D\per_bot_calibration_stdout.log" "$D\per_bot_calibration_stderr.log" $urun } else { Log "per-bot calibration already up" }
# LIVE-E002 (operator 2026-09-25; alpha4 REMOVED 2026-09-26 ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â PF 0.94,
# worst of the live fleet; back to paper in unified): Alpha 8 + Alpha X trade
# the shared live account; Alpha 1/2/4/5/6 run paper via unified. Each live bot
# runs as its own process so it binds live.env keys cleanly into
# demo_trader/binance_config (the unified process cannot isolate per-bot
# keys). Both share one wallet: their reconcile paths are alert-only
# (SHARED_ACCOUNT default true) so no bot can close another bot's position.
$liveKeysPresent = ($live_keys['BINANCE_API_KEY'] -and $live_keys['BINANCE_API_SECRET'])
if ($ALPHA5_LIVE -and -not $liveKeysPresent) {
    # Fail CLOSED: an intended live launch with no keys would boot, fail every
    # read, and look like a silent halt rather than a misconfiguration.
    Log "alpha5 LIVE requested but live.env keys missing - NOT launching live"
} elseif ($ALPHA5_LIVE -and $liveKeysPresent) {
    $al = $urun.Clone()
    $al['BINANCE_USE_LIVE'] = 'true'
    $al['TRADING_MODE'] = 'live'
    $al['BINANCE_DEMO_LIVE'] = 'false'
    # VISIBILITY (2026-09-29): redirected stdout to a file is block-buffered
    # (~8KB), so live logs appeared frozen for 2h+ while the bots traded
    # normally ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â which read as "no trades are opening". -u forces line
    # buffering so every cycle is visible immediately. Also lets us run
    # `python -u` semantics for the live fleet without touching paper.
    $al['PYTHONUNBUFFERED'] = '1'
    $al['ALPHA3_SHARED_ACCOUNT'] = 'true'
    $al['ALPHA8_LIVE'] = 'true'
    $al['BINANCE_API_KEY'] = $live_keys['BINANCE_API_KEY']
    $al['BINANCE_API_SECRET'] = $live_keys['BINANCE_API_SECRET']
    # LIVE fleet = 2 bots (alpha5/alpha8) ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â alpha1/2/3/4/6/7/x run paper
    # via unified. alpha5 is a 1-slot PROBATION (allocator PROBATION_SLOTS).
    # alpha7 REMOVED from live 2026-10-01 (operator) ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â do not relaunch it here;
    # if it ever returns, re-add to $liveBots AND a Launch line below.
    # Fleet sizing is 0.1755/10x (raised +35% from 0.13/10x 2026-10-01 ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â sanctioned
    # in this block; ALL live launches go through here, no hand launches).
    # POLICY 2026-09-28: tickets follow CURRENT live wallet balance every entry
    # (notional = 0.13 x live_balance x 10, recomputed per signal from
    # get_demo_usdt_balance; no restart needed). Funding the futures wallet IS
    # resizing: ~$4.40 -> ~$5.70/ticket, ~$12.30 -> ~$16/ticket. Unbounded by
    # design (winners compound, drawdowns shrink tickets); guards are the $5
    # available-margin skip, fleet cap 8, and DD halts ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â not a notional clamp.
    # STAGGER (2026-09-28, permanent ban fix): each live boot fires ~75
    # leverage-setup calls plus sync reads. Three simultaneous boots = ~225
    # requests in seconds, which repeatedly tripped -1003 by itself. 90s gaps
    # keep each boot's burst isolated. Never remove these sleeps to "speed up"
    # a restart ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â that is exactly how bans 3 and 4 happened.
    # -u on every live runner: without it, redirected stdout block-buffers and
    # the logs lie about what the bots are doing (see VISIBILITY note above).
    $a5r = Running "*alpha5_dry_runner*"
    if (-not $a5r) { Launch "alpha5-live" @("-u", "alpha5_dry_runner.py", "--stake", "0.12", "--leverage", "20") "$D\alpha5_live_stdout.log" "$D\alpha5_live_stderr.log" $al; Start-Sleep -Seconds 90 } else { Log "alpha5-live already up" }
    # alpha7 REMOVED from live 2026-10-01, alpha8 REMOVED 2026-10-02 (operator).
    # Neither has a Launch line on purpose: a stale relaunch here would put a
    # second brain on the shared account. Both run paper in the unified runner.
    # Re-adding either needs $liveBots AND a Launch line in this block.
} elseif ($DISABLED_BOTS -notcontains "alpha5") {
    # NON-LIVE ALPHA 5 (operator 2026-10-06). Live is off; alpha5 runs standalone.
    # Venue resolution: Binance TESTNET futures when testnet/demo keys are present
    # in .env, else PAPER. Testnet still places real API orders against Binance's
    # sandbox wallet, so it is selected explicitly by key presence rather than
    # assumed - with no keys the runner would fail every read and look halted.
    $tnKeys = @{}
    if (Test-Path "$W\.env") {
        try {
            Get-Content "$W\.env" | ForEach-Object {
                # [A-Z0-9_] includes digits (ALPHA9_* style keys); a [A-Z_] class
                # would silently skip them.
                if ($_ -match '^\s*([A-Z0-9_]+)\s*=\s*(.*)$') {
                    $val = $Matches[2].Trim().Trim('"')
                    if ($val -ne "" -and -not $Matches[1].StartsWith('#')) { $tnKeys[$Matches[1]] = $val }
                }
            }
        } catch { Log "alpha5 .env read failed: $($_.Exception.Message)" }
    }
    $a5 = $urun.Clone()
    # Hard-off every live switch regardless of which non-live venue we pick, so
    # no code path can fall through to mainnet.
    $a5['BINANCE_USE_LIVE'] = 'false'
    $a5['BINANCE_DEMO_LIVE'] = 'false'
    $a5['ALPHA5_LIVE'] = 'false'
    $a5['ALPHA5_TESTNET_LIVE'] = 'false'
    $venueLabel = 'paper'
    $hasTnKey = ($tnKeys['BINANCE_TESTNET_API_KEY'] -and $tnKeys['BINANCE_TESTNET_API_SECRET'])
    $hasDemoKey = ($tnKeys['BINANCE_DEMO_API_KEY'] -and $tnKeys['BINANCE_DEMO_API_SECRET'])
    if ($hasTnKey -or $hasDemoKey) {
        $a5['BINANCE_USE_TESTNET'] = 'true'
        $a5['TRADING_MODE'] = 'testnet'
        foreach ($k in @('BINANCE_TESTNET_API_KEY', 'BINANCE_TESTNET_API_SECRET',
                         'BINANCE_DEMO_API_KEY', 'BINANCE_DEMO_API_SECRET')) {
            if ($tnKeys[$k]) { $a5[$k] = $tnKeys[$k] }
        }
        $venueLabel = $(if ($hasDemoKey) { 'testnet (demo futures)' } else { 'testnet (spot)' })
    } else {
        # No sandbox credentials: paper only. Placing real orders is impossible
        # here by construction - no keys are exported to the child process.
        $a5['BINANCE_USE_TESTNET'] = 'false'
        $a5['TRADING_MODE'] = 'paper'
    }
    $a5r = Running "*alpha5_dry_runner*"
    if (-not $a5r) {
        Launch "alpha5-$venueLabel" @("-u", "alpha5_dry_runner.py", "--stake", "0.12", "--leverage", "20") "$D\alpha5_live_stdout.log" "$D\alpha5_live_stderr.log" $a5
        Log "alpha5 launched NON-LIVE on $venueLabel (live disabled by operator 2026-10-06)"
    } else { Log "alpha5 already up ($venueLabel)" }
}
else {
    Log "alpha5 DISABLED by operator 2026-10-21 (removed from live fleet; state left archived)"
}

# --- ALPHA7 LIVE (operator 2026-10-11; DISABLED 2026-10-15: live slot -> alpha8)
# alpha7 is a STANDALONE live process. It is excluded from unified (see
# $liveBots above) because two processes must never hold alpha7_state.json or
# live_entry_claims.json at once - that is the duplicate-bot incident recorded at
# restart-alpha5.ps1:1-17. Fail CLOSED without both keys for the same reason as
# alpha5: a keyless live boot looks like a silent halt, not a misconfiguration.
if ($ALPHA7_LIVE -and -not $liveKeysPresent) {
    Log "alpha7 LIVE requested but live.env keys missing - NOT launching live"
} elseif ($ALPHA7_LIVE -and $liveKeysPresent) {
    $a7 = $urun.Clone()
    $a7['BINANCE_USE_LIVE'] = 'true'
    $a7['TRADING_MODE'] = 'live'
    $a7['BINANCE_DEMO_LIVE'] = 'false'
    # -u: redirected stdout is block-buffered, so live logs would look frozen
    # while the bot trades normally (see VISIBILITY note in the alpha5 block).
    $a7['PYTHONUNBUFFERED'] = '1'
    # Shared wallet: reconcile is alert-only, so alpha7 never closes another
    # bot's leg. It must NOT set ALPHA3_SHARED_ACCOUNT - that is alpha3's own knob.
    $a7['ALPHA7_LIVE'] = 'true'
    $a7['ALPHA7_TESTNET_LIVE'] = 'false'
    $a7['BINANCE_API_KEY'] = $live_keys['BINANCE_API_KEY']
    $a7['BINANCE_API_SECRET'] = $live_keys['BINANCE_API_SECRET']
    # STAGGER (permanent ban fix): a live boot fires ~75 leverage-setup calls plus
    # sync reads. Never remove this sleep to "speed up" a restart - that is how
    # bans 3 and 4 happened (2026-09-28).
    $a7r = Running "*alpha7_dry_runner*"
    if (-not $a7r) {
        Launch "alpha7-live" @("-u", "alpha7_dry_runner.py", "--stake", "0.12", "--leverage", "20") "$D\alpha7_live_stdout.log" "$D\alpha7_live_stderr.log" $a7
        Log "alpha7 launched LIVE (operator 2026-10-11)"
        Start-Sleep -Seconds 90
    } else { Log "alpha7-live already up" }
} else {
    Log "alpha7 LIVE disabled by operator - alpha7 not launched standalone (must run in unified)"
}
# --- ALPHA8 LIVE (operator 2026-10-15 SWAP: took the Binance live slot from
# alpha7, running the alpha4 parameter clone, full 75-symbol universe since
# ALPHA8-E003/2026-10-16, TP2/SL1.5 barrier since ALPHA8-E004/2026-10-17).
# STANDALONE process,
# excluded from unified via $liveBots above. Fail CLOSED without both keys for
# the same reason as alpha5/alpha7: a keyless live boot looks like a silent
# halt, not a misconfiguration.
if ($ALPHA8_LIVE -and -not $liveKeysPresent) {
    Log "alpha8 LIVE requested but live.env keys missing - NOT launching live"
} elseif ($ALPHA8_LIVE -and $liveKeysPresent) {
    $a8 = $urun.Clone()
    $a8['BINANCE_USE_LIVE'] = 'true'
    $a8['TRADING_MODE'] = 'live'
    $a8['BINANCE_DEMO_LIVE'] = 'false'
    # -u: redirected stdout is block-buffered, so live logs would look frozen
    # while the bot trades normally (see VISIBILITY note in the alpha5 block).
    $a8['PYTHONUNBUFFERED'] = '1'
    # Shared wallet: reconcile is alert-only, so alpha8 never closes another
    # bot's leg. It must NOT set ALPHA3_SHARED_ACCOUNT - that is alpha3's own knob.
    $a8['ALPHA8_LIVE'] = 'true'
    $a8['BINANCE_API_KEY'] = $live_keys['BINANCE_API_KEY']
    $a8['BINANCE_API_SECRET'] = $live_keys['BINANCE_API_SECRET']
    # STAGGER (permanent ban fix): a live boot fires ~75 leverage-setup calls
    # plus sync reads. Never remove this sleep to "speed up" a restart.
    $a8r = Running "*alpha8_dry_runner*"
    if (-not $a8r) {
        Launch "alpha8-live" @("-u", "alpha8_dry_runner.py", "--stake", "0.25", "--leverage", "10") "$D\alpha8_live_stdout.log" "$D\alpha8_live_stderr.log" $a8
        Log "alpha8 launched LIVE with alpha4 params, full-75 universe (E004 TP2/SL1.5, operator 2026-10-17)"
        Start-Sleep -Seconds 90
    } else { Log "alpha8-live already up" }
} else {
    Log "alpha8 LIVE disabled by operator - alpha8 not launched standalone (must run in unified)"
}
# --- ALPHA4 -> BYBIT MIRROR (operator 2026-10-13, venue two = MAINNET) -------
# alpha4 stays PAPER in unified; this process mirrors the paper leg set onto
# real Bybit mainnet. It reads dry_data/alpha4_state.json as the source of TRUTH
# for WHAT to hold, sizes against the real available balance for HOW MUCH, and
# verifies every fill. It never sizes from the paper ledger.
#
# AUTOTRADE lives in bybit_alpha4.env (operator 2026-10-13, set to true after the
# read-only probe + DOTUSDT open/close canary both passed). It is passed here
# EXPLICITLY as well so the mirror can never start read-only just because someone
# re-edits that file or launches from a shell without it.
#
# FAILS CLOSED on a missing env file: without credentials the mirror would boot,
# find nothing to do, and look healthy while silently managing no live money.
# Single-instance is additionally guarded by dry_data/alpha4_bybit_mirror.lock
# (pid + 120s heartbeat, heartbeat added 2026-10-17 after a watchdog-spawned
# duplicate traded alongside the original for ~26h).
# ALPHA4 LIVE-BYBIT SIGNAL (operator 2026-10-21): isolated paper signal brain.
# It writes only dry_data/alpha4_live_signal_state.json; the fleet paper ledger
# (alpha4_state.json / alpha4_trades.csv) stays frozen and untouched.
if (Test-Path (Join-Path $W 'bybit_alpha4.env')) {
    $sg = $urun.Clone()
    $sg['PYTHONUNBUFFERED'] = '1'
    $sgr = Running "*alpha4_live_signal_runner*"
    if (-not $sgr) {
        Launch "alpha4-live-signal" @("-u", "alpha4_live_signal_runner.py", "--stake", "0.25", "--leverage", "10") "$D\alpha4_live_signal_stdout.log" "$D\alpha4_live_signal_stderr.log" $sg
        Log "alpha4 live signal (paper brain) launched for Bybit mirror"
    } else { Log "alpha4 live signal already up" }
}

if ($BYBIT_MIRROR_LIVE -and (Test-Path (Join-Path $W 'bybit_alpha4.env'))) {
    $am = $urun.Clone()
    $am['ALPHA4_BYBIT_AUTOTRADE'] = 'true'  # OPERATOR 2026-12-02: live enabled
    $am['ALPHA4_SIGNAL_STATE'] = "$D\alpha5_state.json"  # follow ALPHA5's brain
    $am['ALPHA4_BYBIT_LEVERAGE'] = '20'
    # +$5/win target: $3.125 margin x 20x = $62.50 notional/leg; $250 cap = 4 legs.
    $am['ALPHA4_BYBIT_MARGIN_PER_LEG'] = '0'   # OPERATOR 2026-12-09: compounding ON (per-leg % of equity below)
    $am['ALPHA4_BYBIT_MARGIN_BUFFER'] = '0.30'
    $am['ALPHA4_BYBIT_PER_LEG_PCT'] = '0.25'   # OPERATOR 2026-12-15: ticket = 25% of equity per leg (was 0.12)
    $am['ALPHA4_BYBIT_MAX_TOTAL_NOTIONAL'] = '500'
    # OPERATOR 2026-12-03: live book runs its OWN bracket, inside liquidation.
    $am['ALPHA4_BYBIT_TP_PCT'] = '0.03'   # OPERATOR 2026-12-16: live TP 10% -> 6% -> 4% -> 3.5% -> 2.5% -> 2% -> 3% (SL stays 2%)
    $am['ALPHA4_BYBIT_SL_PCT'] = '0.02'   # OPERATOR 2026-12-09: sl=2
    # OPERATOR 2026-12-04: no drawdown halt and no exchange_closed cooldown.
    $am['ALPHA4_BYBIT_DD_HALT_PCT'] = '2.0'
    $am['ALPHA4_EXTERNAL_CLOSED_TTL'] = '900'  # OPERATOR 2026-12-16: 0 -> 900s (TTL 0 re-bought the same paper symbol seconds after every venue stop: BANK reopened 5x in 12 min, -$11 realized in 30 min)
    # Match the canonical run_mirror_nohalt2.bat guard values (these were missing
    # here, so a stack-launched mirror fell back to the 120s code default and
    # refused every signal as late).
    $am['ALPHA4_MAX_SIGNAL_AGE_S'] = '3600'
    $am['ALPHA4_MAX_ENTRY_DRIFT_PCT'] = '0.005'
    $am['PYTHONUNBUFFERED'] = '1'
    $amr = Running "*alpha4_bybit_mirror*"
    if (-not $amr) {
        Launch "alpha4-bybit-mirror" @("-u", "alpha4_bybit_mirror.py") "$D\alpha4_bybit_mirror_stdout.log" "$D\alpha4_bybit_mirror_stderr.log" $am
        Log "alpha4 bybit mirror launched MAINNET autotrade from isolated signal state (operator 2026-10-21)"
    } else { Log "alpha4 bybit mirror already up" }
} elseif (-not $BYBIT_MIRROR_LIVE) {
    Log "alpha4 bybit mirror PAUSED by operator 2026-11-18 - NOT relaunched"
} else {
    Log "alpha4 bybit mirror NOT launched - bybit_alpha4.env missing (fail closed)"
}
# --- ALPHA EDGE PAPER (2026-10-12) ------------------------------------------
# Day-type-gated strategy, cloned from alpha7 (E1 gate / TP3% / SL2% / to150,
# frozen by scripts/edge_freeze.py -> models/edge_replay_findings.json). Runs
# STANDALONE PAPER for forward validation (ladder: replay -> paper -> live $20).
# Excluded from unified AND live; its own named mutex refuses duplicates.
# ALPHA_ENABLE_LIVE=0 is the FAIL-CLOSED pin: paper validation must never load
# live.env keys, so no live order path can exist in this process.
$ae = Running "*alpha_edge_dry_runner*"
if (-not $ae -and -not $SIDECARS_ENABLED) { Log "alpha_edge DISABLED by operator 2026-10-22 (RAM trim)" }
elseif (-not $ae) {
    $aep = $urun.Clone()
    $aep['ALPHA_ENABLE_LIVE'] = '0'   # paper validation must never see live keys
    $aep['BINANCE_USE_LIVE'] = 'false'
    $aep['BINANCE_DEMO_LIVE'] = 'false'
    Launch "alpha-edge-paper" @("-u", "alpha_edge_dry_runner.py", "--stake", "0.25", "--leverage", "10", "--interval", "10") "$D\alpha_edge_live_stdout.log" "$D\alpha_edge_live_stderr.log" $aep
    Log "alpha_edge launched PAPER (operator 2026-10-12) for forward validation"
} else {
    Log "alpha_edge paper already up"
}
# ALPHA EDGE forward signal outcome resolver (2026-10-12). Fills outcome/net in
# dry_data/alpha_edge_forward_signals.csv from the runner's LIVE 1m price_history
# (models/kline_data is a static archive ending 2026-10-11 and cannot resolve
# forward signals). Loop, 300s. Observation only; never touches trading.
$fr = Running "*alpha_edge_forward_resolve*"
if (-not $fr -and -not $SIDECARS_ENABLED) { Log "edge forward resolver DISABLED by operator 2026-10-22 (RAM trim)" }
elseif (-not $fr) {
    Launch "edge-fwd-resolver" @("-u", "scripts/alpha_edge_forward_resolve.py", "--loop", "--interval", "300") "$D\alpha_edge_forward_resolve_stdout.log" "$D\alpha_edge_forward_resolve_stderr.log" $urun
    Log "edge forward resolver launched"
} else { Log "edge forward resolver already up" }
# --- ALPHA DIR15 / LONG96 PAPER BOOKS (2026-11-14) --------------------------
# Two standalone paper books on the frozen 15m artifact (models/meta_labeler_15m.joblib),
# forward-collecting the evidence the backtests could not supply. See
# EDGE_FALSIFICATION_LEDGER.md F10 (horizon) and F11 (ranking).
#   dir15  : hold 12 bars (3h). PROVEN NEGATIVE net of 0.10% fees. Kept as the
#            CONTROL arm so the horizon comparison keeps a live baseline.
#   long96 : hold 96 bars (24h), p >= 0.70, max 4 concurrent. The only non-null
#            hypothesis: vol-matched excess ~+0.49%/trade, but concentrated in
#            5 of 24 blind months, so it is paper until it reproduces forward.
# Both PAPER ONLY: ALPHA_ENABLE_LIVE=0 + testnet pins, so no live order path can
# exist in either process. Own state/trades/heartbeat files (dry_data/alpha_<tag>_*).
# NOTE: these are LAUNCHED BY THIS SCRIPT on purpose. Without an entry here the
# books only exist as hand-started processes and nothing brings them back after
# a reboot or shell death - DIR15 died silently at 2026-11-14T10:15Z (frozen
# heartbeat) and stayed dead for 2.5h. Stop-Strays is NOT the culprit: it is
# disabled at line ~124 (shim-blind filter killed live fleet workers on
# 2026-09-20), and the stack log shows zero reaps. Entry exists for restart
# coverage, not reap protection.
foreach ($b in @(
    @{ name = "alpha-dir15-paper";  script = "alpha_dir15_dry_runner.py";  tag = "dir15" },
    @{ name = "alpha-long96-paper"; script = "alpha_long96_dry_runner.py"; tag = "long96" },
    # dip48 = market-drawdown timing rule (F12). p>=0.6979, 48h hold, traded only
    # while the equal-weight market proxy's 7d return is negative. The measured
    # edge is the TIMING component, not the model (same-bar cross-sectional
    # excess +0.13%/trade, CI [-0.64%, +0.81%]). PAPER until forward evidence.
    @{ name = "alpha-dip48-paper";  script = "alpha_dip48_dry_runner.py";  tag = "dip48" }
)) {
    if (RunningAny ("*" + $b.script + "*")) { Log ($b.tag + " paper already up"); continue }
    $bpaper = $urun.Clone()
    $bpaper['ALPHA_ENABLE_LIVE'] = '0'
    $bpaper['BINANCE_USE_LIVE'] = 'false'
    $bpaper['BINANCE_DEMO_LIVE'] = 'false'
    Launch $b.name @("-u", $b.script) "$D\alpha_$($b.tag)_stdout.log" "$D\alpha_$($b.tag)_stderr.log" $bpaper
    Log ($b.tag + " paper launched for forward validation")
}
# Alpha 5-8 standalone runners retired 2026-09-18 (unified runner above
# owns all bots EXCEPT alpha7; per-bot mutexes held by the unified process
# refuses any stale standalone duplicate). Telegram bots removed (dashboard-only).
$paper = @{
    "BINANCE_DEMO_LIVE" = "false"; "BINANCE_USE_LIVE" = "false";
    "BINANCE_USE_TESTNET" = "true"; "TRADING_MODE" = "testnet";
    "PYTHONUNBUFFERED" = "1"; "PYTHONPATH" = "."
}

foreach ($b in @("unified")) {
    try {
        $t = Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -TimeoutSec 5
        Log "dashboard unified backend already up ($($t.status))"
    } catch {
        Log "starting unified dashboard backend :8000"
        # alpha5 is the sole LIVE bot and the default board view. Was "alpha3",
        # which the operator disabled on 2026-10-05 -> /health returned 400.
        $env:DASH_BOT = "alpha5"
        $env:DASH_BOT_NAME = "Alpha Command Center"
        if (Test-Interpreter "backend" "backend") {
            Start-Process -FilePath $V -ArgumentList "-m", "uvicorn", "backend:app", "--host", "127.0.0.1", "--port", "8000" -WorkingDirectory $WD -RedirectStandardOutput "$WD\backend_unified.log" -RedirectStandardError "$WD\backend_unified_err.log" -WindowStyle Hidden
        } else {
            Log "REFUSED backend : interpreter lacks required modules"
        }
    }
    try {
        $u = Invoke-WebRequest -Uri "http://127.0.0.1:8501" -TimeoutSec 5 -UseBasicParsing
        Log "dashboard unified frontend already up ($($u.StatusCode))"
    } catch {
        Log "starting unified dashboard frontend :8501"
        $env:DASH_BOT = "alpha5"
        $env:DASH_BOT_NAME = "Alpha Command Center"
        $env:DASH_API_BASE = "http://127.0.0.1:8000"
        if (Test-Interpreter "frontend" "frontend") {
            Start-Process -FilePath $V -ArgumentList "-m", "streamlit", "run", "frontend.py", "--server.port", "8501", "--server.headless", "true", "--server.address", "0.0.0.0" -WorkingDirectory $WD -RedirectStandardOutput "$WD\streamlit_unified.log" -RedirectStandardError "$WD\streamlit_unified_err.log" -WindowStyle Hidden
        } else {
            Log "REFUSED frontend : interpreter lacks required modules"
        }
    }
    try {
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:8080/api/status" -TimeoutSec 5
        Log "dashboard RSI-X Observatory already up ($($r.status))"
    } catch {
        Log "starting RSI-X Observatory :8080"
        Start-Process -FilePath $V -ArgumentList "$W\web\server.py" -WorkingDirectory $W -RedirectStandardOutput "$D\rsi_dashboard_stdout.log" -RedirectStandardError "$D\rsi_dashboard_stderr.log" -WindowStyle Hidden
    }
}
Log "=== stack start done ==="
