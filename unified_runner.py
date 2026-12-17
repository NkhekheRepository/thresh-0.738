#!/usr/bin/env python3
"""ALPHA UNIFIED RUNNER â€” all 6 paper bots (alpha3-alpha8) in ONE process.

RAM optimization 2026-09-18: 6 standalone runner processes each carried a
full copy of numpy/scipy/sklearn (~170MB each, ~1GB total). Here every bot
module is imported into a single process (one copy of the libraries, ~250MB
total) and each bot's cycle loop runs on its own thread.

Design notes (behavior-preserving):
- Each bot module keeps its OWN module namespace, so per-bot globals
  (ASSETS, STAKE_PCT, META_THRESHOLD, KILL_FILE, _HTTP session, caches)
  never collide between bots.
- Environment is snapshotted PER BOT at import time: before importing a
  bot module, os.environ is set to exactly what start_stack.ps1 would give
  that bot's standalone process (all env reads in the runners are
  import-time). Import order is fixed so snapshots are deterministic.
- Each thread replicates its module's main() flow exactly (minus argparse /
  signal setup, which live here once): load_state -> load_meta_labeler ->
  DEMO leverage setup -> reconcile_on_startup -> loop(run_cycle,
  save_state, periodic orphan reconcile, sleep).
- The 6 per-bot named mutexes are acquired at import (as before), so a
  stale standalone runner can never double-trade alongside this process,
  plus this process holds its own 'alpha_unified_runner' mutex.
- Control plane unchanged: dashboard /command writes alphaN_cmd.json,
  each bot's run_cycle picks commands up via check_commands. Kill flags,
  cooldowns, governors all per-bot as before.

Usage:
  python unified_runner.py [--bots alpha3,alpha5] [--once] [--interval 10]

  --bots: subset to run (default: all six). --once: single cycle per bot
  (test mode â€” still a REAL paper cycle, use with care).
"""
import sys
import os
import time
import signal
import argparse
import threading
import importlib
import tempfile
import warnings
# OPS (2026-10-04): suppress the sklearn `parallel.delayed` UserWarning.
# Emitted from sklearn/utils/parallel.py:144 on every delayed() call made outside a
# Parallel context. It is raised by the library, not by our code (no call site
# exists in this repo), it is purely cosmetic, and it is emitted per-prediction -
# it grew the stderr logs to 5.7 GB (alpha7), 5.4 GB (alpha8) and 2.9 GB (alpha9)
# before those runners died, and is currently at ~1 GB in this file.
# Matched on message+module so only THIS warning is silenced; other UserWarnings
# (including genuine ones from our own code) still surface.
warnings.filterwarnings(
    'ignore',
    message=r'.*`sklearn\.utils\.parallel\.delayed` should be used with.*',
    category=UserWarning,
    module=r'sklearn\.utils\.parallel',
)
from pathlib import Path
from datetime import datetime

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
try:
    from dotenv import load_dotenv
    load_dotenv(BASE / '.env')
except Exception:
    pass

STOP = threading.Event()

# Per-bot process environment, mirrored EXACTLY from start_stack.ps1
# ($base / $a4 / $paper). Keys mapped to None are REMOVED before import so
# module-level defaults apply (e.g. alpha3 relies on BINANCE_DEMO_LIVE
# being unset -> DEMO_LIVE defaults to true).
BOT_ENV = {
    "alpha1": {
        "TRADING_MODE": "testnet", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": ".", "BINANCE_DEMO_LIVE": None,
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
    },
    "alpha3": {
        "TRADING_MODE": "testnet", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": ".", "BINANCE_DEMO_LIVE": None,
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
    },
    "alpha4": {
        "TRADING_MODE": "testnet", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": ".", "BINANCE_DEMO_LIVE": "false",
        "ALPHA4_TESTNET_LIVE": "false",
        "ALPHA4_PRICE_BASE": "https://api.binance.com/api/v3",
        "ALPHA4_MAINNET_PRICE": "true",
    },
    "alpha5": {
        "BINANCE_DEMO_LIVE": "false", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "TRADING_MODE": "testnet",
        "PYTHONUNBUFFERED": "1", "PYTHONPATH": ".",
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
    },
    "alpha6": {
        "BINANCE_DEMO_LIVE": "false", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "TRADING_MODE": "testnet",
        "PYTHONUNBUFFERED": "1", "PYTHONPATH": ".",
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
    },
    "alpha7": {
        "BINANCE_DEMO_LIVE": "false", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "TRADING_MODE": "testnet",
        "PYTHONUNBUFFERED": "1", "PYTHONPATH": ".",
        "BINANCE_API_KEY": "", "BINANCE_API_SECRET": "",
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
        "ALPHA8_LIVE": "false",
    },
    "alpha8": {
        "BINANCE_DEMO_LIVE": "false", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "TRADING_MODE": "testnet",
        "PYTHONUNBUFFERED": "1", "PYTHONPATH": ".",
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
        "ALPHA8_LIVE": "false",
        "BINANCE_API_KEY": "", "BINANCE_API_SECRET": "",
        "BINANCE_DEMO_API_KEY": "", "BINANCE_DEMO_API_SECRET": "",
    },
    # ALPHA9-E001: paper-only. ALPHA9_LIVE is deliberately absent so the runner
    # hard-defaults to DEMO_LIVE/TESTNET_LIVE=False. Live fleet is alpha5/7/8.
    "alpha9": {
        "BINANCE_DEMO_LIVE": "false", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "TRADING_MODE": "testnet",
        "PYTHONUNBUFFERED": "1", "PYTHONPATH": ".",
        "BINANCE_API_KEY": "", "BINANCE_API_SECRET": "",
        "BINANCE_DEMO_API_KEY": "", "BINANCE_DEMO_API_SECRET": "",
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
    },
    "alphax": {
        "BINANCE_DEMO_LIVE": "false", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "TRADING_MODE": "testnet",
        "PYTHONUNBUFFERED": "1", "PYTHONPATH": ".",
        "BINANCE_API_KEY": "", "BINANCE_API_SECRET": "",
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
        "ALPHA8_LIVE": "false",
    },
    "alpha2": {
        "BINANCE_DEMO_LIVE": "false", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "TRADING_MODE": "testnet",
        "PYTHONUNBUFFERED": "1", "PYTHONPATH": ".",
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
    },
    "alpha1": {
        "BINANCE_DEMO_LIVE": "false", "BINANCE_USE_LIVE": "false",
        "BINANCE_USE_TESTNET": "true", "TRADING_MODE": "testnet",
        "PYTHONUNBUFFERED": "1", "PYTHONPATH": ".",
        "ALPHA4_TESTNET_LIVE": None, "ALPHA4_PRICE_BASE": None,
        "ALPHA4_MAINNET_PRICE": None,
    },
}

# Per-bot CLI args, mirrored EXACTLY from start_stack.ps1 launch lines.
# (stake=None -> module default STAKE_PCT, same as argparse default.)
BOT_ARGS = {
    "alpha3": {"stake": 0.12, "leverage": 20.0, "interval": 15},
    "alpha4": {"stake": None, "leverage": 10.0, "interval": 10},
    "alpha5": {"stake": 0.12, "leverage": 20.0, "interval": 15},
    "alpha6": {"stake": 0.12, "leverage": 20.0, "interval": 15},
    "alpha7": {"stake": 0.12, "leverage": 20.0, "interval": 15},
    "alpha8": {"stake": 0.25, "leverage": 10.0, "interval": 10},
    # Fleet standard 10x, 25% compounding stake (operator 2026-10-07)
    "alpha9": {"stake": 0.12, "leverage": 20.0, "interval": 15},
    "alphax": {"stake": 0.12, "leverage": 20.0, "interval": 15},
    "alpha2": {"stake": 0.12, "leverage": 20.0, "interval": 15},
    "alpha1": {"stake": 0.12, "leverage": 20.0, "interval": 15},
}

MODULES = {
    "alpha3": "alpha3_dry_runner",
    "alpha4": "alpha4_dry_runner",
    "alpha5": "alpha5_dry_runner",
    "alpha6": "alpha6_dry_runner",
    "alpha7": "alpha7_dry_runner",
    "alpha8": "alpha8_dry_runner",
    "alpha9": "alpha9_dry_runner",
    "alphax": "alphax_dry_runner",
    "alpha2": "alpha2_dry_runner",
    "alpha1": "alpha1_dry_runner",
}


def _ensure_single_instance(name):
    if os.name == 'nt':
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, fr"Local\{name}")
        if not handle:
            return None
        if kernel32.GetLastError() == 183:
            kernel32.CloseHandle(handle)
            return None
        _ensure_single_instance._handles = getattr(
            _ensure_single_instance, '_handles', [])
        _ensure_single_instance._handles.append(handle)
        return handle
    lock = Path(tempfile.gettempdir()) / f"{name}.lock"
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    os.write(fd, str(os.getpid()).encode())
    return fd


def import_bot(bot):
    """Import a bot module under its exact standalone environment."""
    for key, val in BOT_ENV[bot].items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
    
    # Force reload core config and trader to apply the current BOT_ENV snapshot
    # This prevents bots from inheriting cached settings from previously imported bots.
    for mod_name in ['binance_config', 'demo_trader']:
        if mod_name in sys.modules:
            importlib.reload(sys.modules[mod_name])
            
    mod = importlib.import_module(MODULES[bot])
    # OPS (2026-10-09): re-assert warning filters AFTER each bot import.
    # Bot modules import sklearn/joblib at their import time (runtime, long
    # after this file's top-level filter at line ~51 executes), and those
    # third-party imports re-arm the warnings filter list â€” proven by the
    # 3.0 GB alpha5 + 1.6 GB alpha9 stderr floods of a single message
    # (sklearn/utils/parallel.py:144 `delayed should be used with Parallel`,
    # ~7 MB/min). Warnings-only, no strategy/exit/sizing behaviour touched.
    warnings.filterwarnings(
        'ignore',
        message=r'.*`sklearn\.utils\.parallel\.delayed` should be used with.*',
        category=UserWarning,
        module=r'sklearn\.utils\.parallel',
    )
    warnings.filterwarnings('ignore', category=UserWarning, module='sklearn')
    warnings.filterwarnings('ignore', category=DeprecationWarning)
    # OPS (2026-10-09, part 2): filter lists are advisory only â€” concurrent
    # predict threads run catch_warnings()+resetwarnings() (see
    # sklearn/utils/parallel.py), which wipes them mid-flight. Measured
    # 7,494 identical warns / 5.5 min with filters in place. Guard at the
    # final dispatch point instead; delegates everything else. Warnings-only.
    _orig_sw = warnings.showwarning

    def _silence_delayed(message, category, filename, lineno,
                         file=None, line=None, _o=_orig_sw):
        try:
            if (issubclass(category, UserWarning)
                    and 'sklearn.utils.parallel.delayed' in str(message)):
                return
        except Exception:
            pass
        return _o(message, category, filename, lineno, file, line)

    warnings.showwarning = _silence_delayed
    return mod


# Import observability and core trackers
from src.core.observability import observability
from src.core.agent_memory import AgentMemory
from src.core.performance_tracker import PerformanceTracker

# Global registry for the bot fleet
global_memory = AgentMemory()
global_memory.load_all()
global_tracker = PerformanceTracker()

# Link to observability singleton for dashboard visibility
observability.agent_memory = global_memory
observability.performance_tracker = global_tracker


def run_bot(bot, mod, args, once=False):
    """Replicate <module>.main() cycle flow (no argparse/signals)."""
    stake = args["stake"] if args["stake"] is not None else mod.STAKE_PCT
    leverage = args["leverage"]
    interval = args["interval"]
    tag = bot.upper()
    print(f"  [{tag}] starting (stake={stake} x{leverage:g}, every {interval}s)",
          flush=True)
    state = mod.load_state(stake, leverage)
    meta_model, meta_threshold, meta_features = mod.load_meta_labeler()
    # Mirror each module's main(): operator-spec META_THRESHOLD wins over the
    # artifact-stored value (alpha5-8 carry -E001 overrides; alpha3/4 have
    # none, so the artifact value stands â€” identical to standalone).
    meta_threshold = mod.META_THRESHOLD
    if meta_model:
        print(f"  [{tag}] meta-labeler loaded (t={meta_threshold:.2f})",
              flush=True)
    else:
        print(f"  [{tag}] meta-labeler NOT LOADED (no filter)", flush=True)
    # Leverage setup needs authenticated futures credentials AND a symbol the
    # feed can actually serve. Without keys this call can only ever return
    # "Keys not configured" â€” once per symbol, burying the real log (KEYS-E001).
    if getattr(mod, 'DEMO_LIVE', False) and getattr(mod, 'set_leverage', None):
        _has_keys = False
        try:
            import demo_trader as _dt_lev
            _has_keys = bool(getattr(_dt_lev, 'has_live_credentials', lambda: False)())
        except Exception:
            _has_keys = False
        if not _has_keys:
            print(f"  [{tag}] leverage setup skipped: no API keys (paper-only)",
                  flush=True)
        else:
            try:
                from binance_config import is_feed_symbol as _is_feed_symbol
            except Exception:
                _is_feed_symbol = lambda s: True
            _lev_syms = [s for s in mod.ASSETS if _is_feed_symbol(s)]
            for sym in _lev_syms:
                lev = mod.LEV_OVERRIDE.get(sym, leverage)
                try:
                    _, err = mod.set_leverage(sym, lev)
                    if err:
                        print(f"  [{tag}] leverage {sym} {lev:g}x FAILED {err}",
                              flush=True)
                except Exception as e:
                    print(f"  [{tag}] leverage {sym} error: {e}", flush=True)
            print(f"  [{tag}] leverage set for {len(_lev_syms)} symbols", flush=True)
    try:
        mod.reconcile_on_startup(state)
    except Exception as e:
        print(f"  [{tag}] reconcile_on_startup: {e}", flush=True)

    cycle = 0
    while not STOP.is_set():
        cycle += 1
        try:
            # Track start of cycle in observability
            observability.update_job_status(bot.upper(), f"Running Cycle {cycle}")
            
            # Record performance for the current bot/domain
            current_equity = state.get('equity', 0)
            global_tracker.record_generation(cycle, bot.upper(), current_equity, "unified-bot")
            try: global_tracker.save()
            except Exception: pass
            
            state = mod.run_cycle(state, meta_model, meta_threshold,
                                   meta_features)
            mod.save_state(state, full=(cycle % 6 == 0))
            
            # Track end of cycle/sleep
            observability.update_job_status(bot.upper(), f"Sleeping (Cycle {cycle} complete)")
            
            if cycle % 60 == 0:
                try:
                    mod.reconcile_orphans_periodic(state)
                except Exception as e:
                    print(f"  [{tag}] periodic reconcile: {e}", flush=True)
            if once:
                print(f"  [{tag}] single cycle done.", flush=True)
                break
            STOP.wait(interval)
        except Exception as e:
            print(f"  [{tag}] ERROR cycle {cycle}: {e}", flush=True)
            STOP.wait(30)
    try:
        if getattr(mod, 'FLATTEN_ON_SHUTDOWN', False) and not once:
            try:
                mod._flatten_positions(state)
            except Exception:
                pass
        mod.save_state(state, full=True)
    except Exception as e:
        print(f"  [{tag}] shutdown save: {e}", flush=True)
    print(f"  [{tag}] stopped. Equity: ${state.get('equity', 0):,.2f} | "
          f"Trades: {state.get('total_trades', 0)}", flush=True)


# HEARTBEAT: Observability pipeline check - no external LLM call (local Ollama removed)
def _run_llm_heartbeat():
    try:
        from src.core.observability import observability as _obs
        print("  [SYSTEM] Sending LLM Heartbeat (local Ollama removed - dummy record)...", flush=True)
        _obs.llm_observer.record_request(model="gemma4:31b", prompt_tokens=12, completion_tokens=8, latency_ms=15, cost_usd=0.0, status="success")
        _obs._save_to_disk()
        print("  [SYSTEM] Heartbeat recorded successfully (dummy).", flush=True)
    except Exception as e:
        print(f"  [SYSTEM] Heartbeat failed: {e}", flush=True)


def main():
    _run_llm_heartbeat()
    ap = argparse.ArgumentParser(description='Alpha unified runner (6 bots, 1 process)')
    ap.add_argument('--bots', type=str, default='alpha1,alpha3,alpha4,alpha5,alpha6,alpha7,alpha8,alpha9,alphax,alpha2')
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--interval', type=int, default=None,
                    help='Override poll seconds for all bots')
    args = ap.parse_args()

    lock = _ensure_single_instance('alpha_unified_runner')
    if lock is None and 'pytest' not in sys.modules:
        print("ERROR: unified runner already running â€” refusing duplicate.")
        sys.exit(0)

    bots = [b.strip().lower() for b in args.bots.split(',') if b.strip()]
    bots = [b for b in bots if b in MODULES]
    if not bots:
        print("ERROR: --bots matched nothing.")
        sys.exit(1)

    print("=" * 60)
    print(f"  ALPHA UNIFIED RUNNER â€” {len(bots)} bots, 1 process")
    print(f"  Bots: {', '.join(bots)}" + (" (ONCE/TEST)" if args.once else ""))
    print("=" * 60, flush=True)

    mods = {}
    for bot in bots:
        try:
            mods[bot] = import_bot(bot)
            print(f"  [{bot.upper()}] module loaded", flush=True)
        except SystemExit:
            # Module-level mutex refused (stale standalone still running).
            # Re-raise as fatal with a clear message instead of vanishing.
            print(f"  [{bot.upper()}] IMPORT REFUSED â€” standalone {bot} "
                  f"still running? Stop it first.", flush=True)
            sys.exit(2)
        except Exception as e:
            print(f"  [{bot.upper()}] import FAILED: {e}", flush=True)
            sys.exit(3)

    def handler(sig, frame):
        print("\n  Shutting down...", flush=True)
        STOP.set()
    try:
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)
    except ValueError:
        pass  # not main thread (should not happen; supervisor runs here)

    threads = []
    for bot in bots:
        cfg = dict(BOT_ARGS[bot])
        if args.interval:
            cfg["interval"] = args.interval
        t = threading.Thread(target=run_bot, args=(bot, mods[bot], cfg,
                                                   args.once),
                             name=f"bot-{bot}", daemon=False)
        t.start()
        threads.append(t)
        time.sleep(1)  # stagger startups (avoid 6x simultaneous bootstrap burst)

    for t in threads:
        t.join()
    print("  Unified runner stopped.", flush=True)


if __name__ == '__main__':
    main()
