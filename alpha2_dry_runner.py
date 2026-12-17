#!/usr/bin/env python3
"""ALPHA 2 DRY MODE RUNNER - triple-barrier paper (testnet spot, 5m cadence).

Engine: 11_11 production spec (ALPHA2-E001, NkhekheRepository/11_11) â€” 54 assets
(ALPHA3_ASSETS shared universe), momentum-K60 direction, H=100 hold,
TP 2.0% / SL 1.5% market barriers every poll, TIMEOUT at bar 100.
Circuit breaker 6 losses -> 50-bar cooldown. Max 8 concurrent positions.
Staking: plain 12% equity x 20x lev (compounding, NO DD scaling â€” exact
11_11 spec) on a 10 USDT synthetic base. Meta-labeler threshold t=0.61.
Dashboard is the main remote control
(state -> alpha2_state.json, commands <- alpha2_cmd.json).

Paper-only (ALPHA2-E001): DEMO_LIVE and TESTNET_LIVE are forced False below so
Alpha 2 never places live orders on the shared account (no orphan-sweep wars
with the rest of the fleet). Exits always resolve in paper.

Credibility: real-market resolution only â€” no synthetic flip.
Exchange: testnet spot (testnet.binance.vision/api/v3) when BINANCE_USE_TESTNET=true.
"""

import sys, os, json, csv, time, signal, argparse, tempfile
import live_position_registry as _live_reg
from pathlib import Path
import pathlib
from datetime import datetime, timezone
import requests
import joblib
# Phase 0 instrumentation (candidate/trade enrichment) â€” no strategy change
try:
    from candidate_logger import log_candidate, enrich_trade_fields, _model_version
    _CANDIDATE_MODEL_PATH = pathlib.Path(__file__).resolve().parent / 'models' / 'meta_labeler.joblib'
    from scripts.calibrated_predict import calibrated_prob
except Exception:
    log_candidate = enrich_trade_fields = _model_version = None
    calibrated_prob = lambda x: x
    _CANDIDATE_MODEL_PATH = None
import numpy as np

# Shared HTTP session (CPU optimization 2026-09-18): connection pooling and
# keep-alive reuse one TLS connection per host across the ~14-20 polls of
# every 10s cycle instead of a fresh TCP+TLS handshake per request.
_HTTP = requests.Session()
_HTTP.headers.update({'User-Agent': 'alpha-dry-runner/1.0'})

def _ensure_single_instance(name):
    """Refuse to start a duplicate. Returns a lock handle when the caller owns
    the instance, or None if another process already holds it.

    Windows: a named mutex (auto-released by the kernel on process death).
    POSIX:  an atomic O_EXCL lock file in the temp dir.
    """
    if os.name == 'nt':
        import ctypes
        HANDLE = ctypes.c_void_p
        ERROR_ALREADY_EXISTS = 183
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, fr"Local\{name}")
        if not handle:
            return None
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        _ensure_single_instance._handles = getattr(_ensure_single_instance, '_handles', [])
        _ensure_single_instance._handles.append(handle)  # keep alive for process lifetime
        return handle
    _lock = Path(tempfile.gettempdir()) / f"{name}.lock"
    try:
        fd = os.open(str(_lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    os.write(fd, str(os.getpid()).encode())
    return fd

_LOCK = _ensure_single_instance('alpha2_dry_runner')
# Deploy guard only: the test suite imports this module with live processes
# running (mutex held). 'pytest' is never imported by production runners.
# if _LOCK is None and 'pytest' not in sys.modules:
#     print("ERROR: another alpha2_dry_runner instance is already running â€” refusing to start a duplicate.")
#     sys.exit(0)

# UTF-8 stdout/stderr: prints contain emoji/box-drawing (notify format).
# When stdout is redirected to a log file on Windows the locale codec
# (cp1252) raises UnicodeEncodeError mid-cycle, which skips save_state.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
del _s

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'nkhekhe_quant_core'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from notify import send_message, notify_trade_open, notify_trade_close, notify_circuit_breaker, notify_daily_summary
try:
    from audit import log_event
except Exception:
    log_event = lambda *a, **k: None  # no-op if audit unavailable
try:
    from scripts.meta_features import compute_orderbook_features_at_index
except Exception:
    def compute_orderbook_features_at_index(*a, **k):
        return None
try:
    import pricefeed as _tape  # shared tape (unify Phase 1); HTTP fallback below
    _tape.TAPE_DIR = _tape.DATA_DIR / 'price_tape' / 'futures'
except Exception:
    _tape = None
try:
    from scripts.regime import record as record_regime  # shared classifier
except Exception:
    record_regime = None
TAPE_MAX_AGE = 30  # seconds; older tape -> HTTP fallback

DEMO_LIVE = os.environ.get('BINANCE_DEMO_LIVE', 'true').lower() in ('1','true','yes','on')
_DEMO_IMPORT_ERR = None
if DEMO_LIVE:
    try:
        from demo_trader import place_market_order, place_limit_order, set_leverage_all, set_leverage
    except Exception as e:
        import traceback as _tb
        _DEMO_IMPORT_ERR = f"{e}\n{_tb.format_exc()}"
        DEMO_LIVE = False
else:
    place_market_order = None
    place_limit_order = None
    set_leverage_all = None
    set_leverage = None

# Testnet futures (https://testnet.binancefuture.com) â€” parallel to demo
TESTNET_LIVE = False
try:
    from binance_config import BINANCE_TESTNET_API_KEY as _TNK, leverage_targets
    if _TNK:
        from demo_trader import place_testnet_market_order, set_testnet_leverage_all
        TESTNET_LIVE = True
    else:
        place_testnet_market_order = None
        set_testnet_leverage_all = None
except Exception:
    TESTNET_LIVE = False
    place_testnet_market_order = None
    set_testnet_leverage_all = None

# ALPHA2-E002 live opt-in (operator 2026-09-24): Alpha 2 may trade the shared
# live account. The paper-only guard is lifted; live placement now follows the
# environment, and the shared-account reconcile guard (SHARED_ACCOUNT, default
# true) prevents cross-bot sweeps.
from binance_config import USE_LIVE as _USE_LIVE
TRADING_MODE_LIVE_A2 = os.getenv("TRADING_MODE", "testnet").lower() == "live"
DEMO_LIVE = bool(_USE_LIVE and TRADING_MODE_LIVE_A2)
TESTNET_LIVE = False
if DEMO_LIVE and place_market_order is None:
    try:
        from demo_trader import place_market_order, place_limit_order, set_leverage_all, set_leverage
    except Exception as e:
        import traceback as _tb
        _DEMO_IMPORT_ERR = f"{e}\n{_tb.format_exc()}"
        DEMO_LIVE = False

BOT_ID = 'ALPHA2'
STRATEGY_ID = 'ALPHA2'
CONFIG_EPOCH = 'ALPHA2-E002'


def _notify(text):
    try:
        send_message(text, bot='alpha2')
    except Exception:
        pass

def _place_live_market(symbol, side, qty, reduce_only=False):
    """Place live market order on demo and testnet (if enabled). Returns (demo_res, testnet_res) for logging."""
    demo_res = demo_err = None
    tn_res = tn_err = None
    if DEMO_LIVE:
        try:
            demo_res, demo_err = place_market_order(symbol, side, qty, reduce_only=reduce_only)
        except Exception as e:
            demo_err = str(e)
    if TESTNET_LIVE:
        try:
            tn_res, tn_err = place_testnet_market_order(symbol, side, qty, reduce_only=reduce_only)
        except Exception as e:
            tn_err = str(e)
    return (demo_res, demo_err, tn_res, tn_err)


def _close_live_position(symbol):
    # REGISTRY (shared): only owner may close live â€” non-owner is paper-only
    try:
        if globals().get('SHARED_ACCOUNT') and _live_reg is not None:
            _own = _live_reg.get_owner(symbol)
            if _own:
                _caller = globals().get('BOT_ID', '')
                if isinstance(_caller, str) and _caller and _caller.lower() != _own.lower():
                    return (None, None, None, None)
    except Exception:
        pass
    """Close the *actual* live position(s) by querying exchange state.
    Derives side/qty from the real position (SELL if long, BUY if short) and
    uses reduce_only so the order never increases size. Handles positions
    larger than MARKET_LOT_SIZE (e.g. STRK 60k > 30k) by chunking into
    marketMax-sized reduce-only orders. Fixes -4118/-2019/-2022/-4005.
    Returns (demo_res, demo_err, tn_res, tn_err) of the last chunk."""
    import math, time
    demo_res = demo_err = tn_res = tn_err = None
    # Demo â€” chunk if needed (refetch each iteration for accuracy)
    if DEMO_LIVE:
        try:
            from demo_trader import get_demo_position_checked, get_symbol_filters
            filt = get_symbol_filters(symbol)
            mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
            last_res = last_err = None
            for _ in range(10):  # safety cap 10 chunks
                amt = get_demo_position_checked(symbol)
                if abs(amt) < 1e-9:
                    last_err = None
                    break
                side = 'SELL' if amt > 0 else 'BUY'
                chunk = min(abs(amt), mmax)
                last_res, last_err = place_market_order(symbol, side, chunk, reduce_only=True)  # type: ignore
                if last_err is not None:
                    break
                time.sleep(0.25)
            demo_res, demo_err = last_res, last_err
            if demo_res is None and demo_err is None:
                demo_err = None  # already flat
        except Exception as e:
            demo_err = str(e)
    # Testnet â€” same chunking
    if TESTNET_LIVE:
        try:
            from demo_trader import get_testnet_position_checked, get_testnet_symbol_filters
            filt = get_testnet_symbol_filters(symbol)
            mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
            last_res = last_err = None
            for _ in range(10):
                amt = get_testnet_position_checked(symbol)
                if abs(amt) < 1e-9:
                    last_err = None
                    break
                side = 'SELL' if amt > 0 else 'BUY'
                chunk = min(abs(amt), mmax)
                last_res, last_err = place_testnet_market_order(symbol, side, chunk, reduce_only=True)  # type: ignore
                if last_err is not None:
                    break
                time.sleep(0.25)
            tn_res, tn_err = last_res, last_err
            if tn_res is None and tn_err is None:
                tn_err = None
        except Exception as e:
            tn_err = str(e)
    return (demo_res, demo_err, tn_res, tn_err)


_tune_cache = {"mtime": None, "threshold": None}

def _apply_tune(params):
    """Persist an Omega/dashboard tune (threshold override, clamped 0.50-0.80)."""
    try:
        t = float(params.get("threshold"))
    except (ValueError, TypeError):
        print("  tune ignored: bad threshold")
        return
    t = min(0.80, max(0.50, t))
    payload = {"threshold": t, "updated_by": params.get("updated_by", "dashboard"),
               "reason": str(params.get("reason", ""))[:200],
               "ts": datetime.utcnow().isoformat()}
    fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix='.tune.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(payload, fh)
        os.replace(tmp, TUNE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _tune_cache["mtime"] = None  # force re-read next cycle
    print(f"  tune saved (alpha2): threshold={t} reason={payload['reason'][:80]}")

def _tuned_threshold(default):
    """Per-cycle threshold override from the tune file (None-safe)."""
    try:
        mt = os.path.getmtime(TUNE_FILE)
    except OSError:
        return default
    if _tune_cache["mtime"] != mt:
        try:
            t = json.loads(Path(TUNE_FILE).read_text())
            _tune_cache["threshold"] = float(t.get("threshold", default))
        except Exception:
            return default
        _tune_cache["mtime"] = mt
        print(f"  tune active (alpha2): threshold={_tune_cache['threshold']}")
    v = _tune_cache["threshold"]
    return v if v is not None else default


# --- LIVE-E002 live safety layer (operator 2026-09-24) ------------------------
LIVE_DD_HALT_PCT = 1.00   # LIVE-E001: must equal RISK_DD_CRITICAL; literal because this
                         # block executes before the config constants are defined
_CLAIM_TTL = 180
_LIVE_FLAG = 'live_trading_enabled'


def _claims_file():
    return DATA_DIR / 'live_entry_claims.json'


def _claim_symbol(symbol, bot, ttl=_CLAIM_TTL):
    """Shared-account entry lock: one live bot per symbol at a time."""
    import os as _os
    import json as _json
    import time as _t
    cf = _claims_file()
    now = _t.time()
    try:
        claims = _json.loads(cf.read_text()) if cf.exists() else {}
    except Exception:
        claims = {}
    if not isinstance(claims, dict):
        claims = {}
    mine = claims.get(symbol)
    # LOCK-E001: accept either age key so alpha/alphax claims interlock.
    if isinstance(mine, dict) and mine.get('bot') not in (None, bot):
        try:
            age = now - max(float(mine.get('ts', 0) or 0), float(mine.get('time', 0) or 0))
        except (TypeError, ValueError):
            return False
        if age < ttl:
            return False
    claims[symbol] = {'bot': bot, 'ts': now, 'time': now}
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix='.claims.', suffix='.tmp')
        with os.fdopen(fd, 'w') as fh:
            _json.dump(claims, fh)
        os.replace(tmp, cf)
    except Exception:
        return False
    # LOCK-E002: all bots run on the same 10s cadence, so gates evaluate in the
    # same second. Wait out the millisecond write race, then confirm we still
    # own the symbol before reporting success.
    try:
        _t.sleep(0.15)
        back = _json.loads(cf.read_text())
        return back.get(symbol, {}).get('bot') == bot
    except Exception:
        return False


def _refresh_claims(state):
    """Roll our own claims forward every cycle for symbols we still hold.

    Without this the TTL expires mid-position and a sibling may open the same
    symbol even though we are already in it (LOCK-E001).
    """
    held = list((state.get('open_positions') or {}).keys())
    if not held:
        return
    try:
        import json as _json
        import time as _t
        cf = _claims_file()
        claims = _json.loads(cf.read_text()) if cf.exists() else {}
        if not isinstance(claims, dict):
            claims = {}
        now = _t.time()
        for s in held:
            # LOCK-E002: never overwrite a fresh foreign claim. If a sibling
            # holds this symbol too (entry race), keep their claim so at least
            # one side sees the conflict and stands down on the next signal.
            cur = claims.get(s)
            if isinstance(cur, dict) and cur.get('bot') not in (None, BOT_ID.lower()):
                try:
                    age = now - max(float(cur.get('ts', 0) or 0),
                                    float(cur.get('time', 0) or 0))
                except (TypeError, ValueError):
                    age = 0
                if age < _CLAIM_TTL:
                    continue
            claims[s] = {'bot': BOT_ID.lower(), 'ts': now, 'time': now}
        fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix='.claims.', suffix='.tmp')
        with os.fdopen(fd, 'w') as fh:
            _json.dump(claims, fh)
        os.replace(tmp, cf)
    except Exception:
        pass


def _release_symbol(symbol, bot):
    try:
        claims = _json.loads(_claims_file().read_text())
        if claims.get(symbol, {}).get('bot') == bot:
            claims.pop(symbol, None)
            _claims_file().write_text(_json.dumps(claims))
    except Exception:
        pass


def live_entry_allowed(state, symbol):
    """Live-only entry gate. Returns (ok, reason)."""
    if symbol in state.get('open_positions', {}):
        return False, f"ONEPOS-SKIP {symbol}: already open - no pyramiding"
    if DEMO_LIVE and not state.get(_LIVE_FLAG, True):
        return False, "LIVE-HALT-SKIP: live entries halted (DD switch) - re-arm via go_live"
    if DEMO_LIVE and not _claim_symbol(symbol, BOT_ID.lower()):
        return False, f"CLAIM-SKIP {symbol}: another live bot holds it"
    # REGISTRY: single live owner per symbol
    try:
        if DEMO_LIVE and _live_reg is not None and _live_reg.is_owned_by_other(symbol, BOT_ID.lower()):
            return False, f"REGISTRY-SKIP {symbol}: live owned by {_live_reg.get_owner(symbol)}"
    except Exception:
        pass
    # FLEET CAP: max 3 concurrent live positions fleet-wide (one symbol each)
    try:
        if DEMO_LIVE and _live_reg is not None:
            _fleet = len(_live_reg.snapshot())
            if _fleet >= 3 and not _live_reg.is_owner(symbol, BOT_ID.lower()):
                return False, f"FLEET-CAP-SKIP {symbol}: {_fleet}/3 live positions"
    except Exception:
        pass
    return True, ""


def _live_eq():
    """Live account equity (totalMarginBalance), or None when unavailable."""
    try:
        from demo_trader import get_account_equity
        v = get_account_equity()
        return float(v) if v is not None and float(v) > 0 else None
    except Exception:
        return None


def live_baseline_sync(state, eq=None):
    """Keep the LIVE drawdown baseline on the live-account basis (LIVE-E003).

    Re-seeds on any deposit/withdrawal newer than the stored watermark, and
    raises live_peak_equity from live readings only. Mixing the paper book into
    this peak is what produced the phantom drawdown.
    """
    if eq is None:
        eq = _live_eq()
    if eq is None or eq <= 0:
        return None
    wm = int(state.get('live_transfer_watermark_ms') or 0)
    if wm <= 0:
        # First live use: adopt "now" as the watermark without re-seeding, so
        # historical transfers are the baseline and only future ones re-seed.
        try:
            import time as _t
            wm = int(_t.time() * 1000)
            state['live_transfer_watermark_ms'] = wm
        except Exception:
            pass
    try:
        from demo_trader import get_recent_transfers
        recent = get_recent_transfers(since_ms=wm) if wm else []
        if recent:
            newest = max(int(t['ts']) for t in recent)
            total = sum(float(t['amount']) for t in recent)
            if wm == 0 or newest > wm:
                state['live_session_start'] = eq
                state['live_peak_equity'] = eq
                state['max_drawdown'] = 0.0
                state['live_transfer_watermark_ms'] = newest
                _notify(f"TRANSFER-REBASELINE {BOT_ID}: {len(recent)} transfer(s) "
                        f"totalling {total:+.2f} - DD baseline re-seeded to ${eq:,.2f}")
                return eq
            state['live_transfer_watermark_ms'] = newest
    except Exception:
        pass
    peak = float(state.get('live_peak_equity') or 0)
    if peak <= 0 or eq > peak:
        state['live_peak_equity'] = eq
    if not state.get('live_session_start') or float(state['live_session_start']) <= 0:
        state['live_session_start'] = eq
    return eq


def live_drawdown_pct(state, eq=None):
    """Drawdown as a fraction, measured live-vs-live. None when unavailable."""
    if eq is None:
        eq = _live_eq()
    if eq is None or eq <= 0:
        return None
    live_baseline_sync(state, eq)
    peak = float(state.get('live_peak_equity') or 0)
    if peak <= 0:
        return 0.0
    return max(0.0, (peak - eq) / peak)


def live_session_dd_check(state):
    """Halt live entries when ACCOUNT equity drops >= LIVE_DD_HALT_PCT below the
    session baseline. Uses total equity, not available margin (other bots'
    margin must not read as a loss)."""
    if not DEMO_LIVE:
        return False
    try:
        from demo_trader import get_account_equity
        eq = get_account_equity()
        if eq is None or float(eq) <= 0:
            return False
        live_baseline_sync(state, float(eq))
        start = state.get('live_session_start')
        if start is None or float(start) <= 0:
            state['live_session_start'] = float(eq)
            return False
        start = float(start)
        if (float(eq) / start - 1.0) <= -abs(LIVE_DD_HALT_PCT):
            if state.get(_LIVE_FLAG, True):
                state[_LIVE_FLAG] = False
                ts = datetime.utcnow().strftime('%H:%M:%S')
                print(f"  [{ts}] LIVE DD HALT: equity ${float(eq):,.2f} from ${start:,.2f} "
                      f"({(float(eq)/start-1)*100:+.1f}% >= {LIVE_DD_HALT_PCT:.0%}) - live entries halted")
                _notify(f"LIVE DD HALT - {BOT_ID} live entries halted. Re-arm with go_live.")
                try: log_event(BOT_ID.lower(), "live_dd_halt",
                               {"equity": round(float(eq), 2), "session_start": round(start, 2)})
                except Exception: pass
            return True
        state['live_peak_equity'] = max(float(state.get('live_peak_equity') or 0), float(eq))
    except Exception:
        return False
    return False


def arm_live(state):
    """Re-arm live entries and re-seed the session from CURRENT account equity.

    A manual transfer/withdrawal shrinks the account without being a trading
    loss. If the stored baseline is far above the live balance the DD switch
    would read a phantom drawdown and latch entries off forever, so a large gap
    is treated as a stale baseline and re-seeded (LIVE-E002).
    """
    state[_LIVE_FLAG] = True
    eq = _live_eq()
    if eq is not None:
        # LIVE-E003: re-seed the live baseline; the paper peak is never
        # consulted, so a stale paper peak cannot manufacture a halt.
        state['live_session_start'] = eq
        state['live_peak_equity'] = max(float(state.get('live_peak_equity') or 0), eq)
    return state


def check_commands(state):
    try:
        # External one-way kill trigger (flag file created by any process / human)
        if KILL_FILE.exists() and not state.get('kill_armed', False):
            engage_kill_switch(state)
        if CMD_FILE.exists():
            cmd = json.loads(CMD_FILE.read_text(encoding='utf-8-sig'))  # utf-8-sig: tolerate PowerShell/Notepad BOMs
            action = cmd.get('action')
            params = cmd.get('params') or {}
            ts = datetime.utcnow().strftime('%H:%M:%S')
            if action == 'stop' and state.get('trading_enabled', True):
                state['trading_enabled'] = False
                print(f"  [{ts}] TRADING PAUSED via dashboard")
                _notify("\U0001F534 <b>TRADING PAUSED</b> - Alpha 2: no new entries. Open positions still resolve.")
                try: log_event("alpha2", "trading_paused", {"via": "dashboard"})
                except Exception: pass
            elif action == 'start' and not state.get('trading_enabled', True):
                state['trading_enabled'] = True
                print(f"  [{ts}] TRADING RESUMED via dashboard")
                _notify("\U0001F7E2 <b>TRADING RESUMED</b> - Alpha 2 active.")
                try: log_event("alpha2", "trading_resumed", {"via": "dashboard"})
                except Exception: pass
            elif action == 'kill' and not state.get('kill_armed', False):
                engage_kill_switch(state)
            elif action == 'disarm' and state.get('kill_armed', False):
                disarm_kill_switch(state)
            elif action == 'halt_live' and state.get('live_trading_enabled', True):
                state['live_trading_enabled'] = False
                print(f"  [{ts}] LIVE HALT via Telegram - alpha2 live entries paused")
                _notify("LIVE HALT - alpha2 live entries paused. Send /go_live to re-arm.")
            elif action == 'go_live' and not state.get('live_trading_enabled', True):
                arm_live(state)
                print(f"  [{ts}] LIVE RE-ARMED via Telegram - alpha2")
                _notify("LIVE RE-ARMED - alpha2 live entries resumed.")
            elif action == 'tune':
                _apply_tune(params)
            CMD_FILE.unlink()
    except Exception:
        pass


def _flatten_positions(state):
    """Close ALL open positions, booking each as a realized trade.

    Shared by the human kill switch and graceful shutdown. Does NOT arm the kill
    switch and resets the circuit-breaker counters â€” a deliberate human close (or
    a shutdown) must not be punished by an extra cooldown. Returns
    (closed, kill_pnl, symbols).
    """
    closed = 0
    kill_pnl = 0.0
    symbols = []
    for s in list(state.get('open_positions', {}).keys()):
        pos = state['open_positions'][s]
        direction = pos.get('direction', 'long')
        entry = pos.get('entry_price', 0.0)
        qty = pos.get('quantity', 0.0)
        try:
            exit_p = get_price(s) or entry
        except Exception:
            exit_p = entry
        if direction == 'long':
            pct = (exit_p - entry) / entry if entry else 0.0
            pnl_d = qty * (exit_p - entry)
        else:
            pct = (entry - exit_p) / entry if entry else 0.0
            pnl_d = qty * (entry - exit_p)
        fee = qty * (entry + exit_p) * FEE_RATE
        pnl_d -= fee
        kill_pnl += pnl_d
        state['capital'] += pnl_d
        state['equity'] = state['capital']
        state['total_trades'] += 1
        if pnl_d > 0:
            state['total_wins'] += 1
        else:
            state['total_losses'] += 1
        trade = {
            'symbol': s, 'direction': direction,
            'entry_price': entry, 'exit_price': exit_p,
            'resolve': 'market', 'pnl_pct': pct,
            'pnl_dollars': pnl_d, 'reason': 'KILL',
            'entry_time': pos.get('entry_time'),
            'exit_time': datetime.utcnow().isoformat(),
        }

        # Phase 0 enrichment â€” gross/fee/holding/MAE/MFE/model_version (backward compatible)
        try:
            _cid_close = pos.get('candidate_id') or pos.get('_candidate_id') or globals().get('_entry_candidate_id','unknown')
            _mv_close = pos.get('model_version') or globals().get('_entry_model_version','unknown')
            _thr_close = pos.get('threshold_at_entry') or globals().get('_entry_threshold', 0.0)
            trade = enrich_trade_fields(trade, pos, float(entry), float(exit_p), float(pos.get('quantity',0)), float(fee), str(_mv_close), float(_thr_close) if _thr_close else 0.0, str(_cid_close), state.get('price_history',{}).get(s, []))
        except Exception: pass
        state['trades'].append(trade)
        log_trade(trade, state)
        if DEMO_LIVE or TESTNET_LIVE:
            try:
                from demo_trader import cancel_algo_orders
                if DEMO_LIVE:
                    cancel_algo_orders(s)
                _close_live_position(s)
            except Exception as e:
                _notify(f"âš ï¸ Kill close {s} failed: {e}")
        del state['open_positions'][s]
        closed += 1
        symbols.append(s)
        _notify(f"{'ðŸŸ¢' if pnl_d > 0 else 'ðŸ”´'} <b>KILL CLOSE {s} {direction.upper()}</b> "
                f"PnL {pct:+.2%} (${pnl_d:+,.2f})")
    state['peak_equity'] = max(state.get('peak_equity', state['equity']), state['equity'])
    dd = (state['peak_equity'] - state['equity']) / state['peak_equity'] if state['peak_equity'] else 0.0
    state['max_drawdown'] = max(state.get('max_drawdown', 0.0), dd)
    # A human kill / shutdown is a deliberate reset: clear the circuit breaker so
    # trading can resume cleanly afterward (do not double-penalize the operator).
    state['consecutive_losses'] = 0
    state['cooldown_remaining'] = 0
    return closed, kill_pnl, symbols


def engage_kill_switch(state):
    """HUMAN-IN-THE-LOOP kill: close ALL open positions exactly once, then COOL.

    Each closed position is BOOKED (PnL realized into equity + trade log) and the
    aggregate kill PnL / metrics are written to the kill ledger. The runner keeps
    running (monitoring / status) but opens no new trades until /disarm.
    """
    ts = datetime.utcnow().strftime('%H:%M:%S')
    equity_before = float(state.get('equity', state.get('capital', CAP)))
    closed, kill_pnl, symbols = _flatten_positions(state)
    state['kill_armed'] = True
    state['trading_enabled'] = False
    equity_after = float(state.get('equity', state['capital']))
    _write_kill_ledger(state, equity_before, equity_after, kill_pnl, closed, symbols)
    if closed:
        _notify(f"ðŸ›‘ <b>KILL SWITCH ENGAGED</b> â€” Alpha 2: {closed} position(s) CLOSED (once), "
                f"kill PnL ${kill_pnl:+,.2f}. Runner in COOL. Disarm via dashboard.")
    else:
        _notify(f"ðŸ›‘ <b>KILL SWITCH ENGAGED</b> â€” Alpha 2: no open positions. Runner in COOL.")
    print(f"  [{ts}] KILL SWITCH ENGAGED â€” {closed} closed, kill PnL ${kill_pnl:+,.2f}, runner COOL")
    try: log_event("alpha2", "kill_switch_engaged", {"closed": closed, "kill_pnl": round(kill_pnl, 2), "equity_after": round(equity_after, 2)})
    except Exception: pass


def _write_kill_ledger(state, equity_before, equity_after, kill_pnl, closed, symbols):
    """Persist every kill engagement: PnL captured, metrics, context."""
    new = not KILL_LOG.exists()
    with open(KILL_LOG, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(['time', 'equity_before', 'equity_after', 'kill_pnl_total',
                        'n_closed', 'symbols', 'best_return_pct', 'worst_drawdown_pct',
                        'total_trades', 'win_rate'])
        wr = 100 * state['total_wins'] / state['total_trades'] if state['total_trades'] else 0.0
        w.writerow([datetime.utcnow().isoformat(), f"{equity_before:.2f}", f"{equity_after:.2f}",
                    f"{kill_pnl:.2f}", closed, "|".join(symbols),
                    f"{state.get('best_return_pct', 0.0) * 100:.2f}",
                    f"{state.get('worst_drawdown_pct', 0.0) * 100:.2f}",
                    state['total_trades'], f"{wr:.1f}"])


def disarm_kill_switch(state):
    """Re-arm after a human kill: clear the cool flag and resume trading."""
    state['kill_armed'] = False
    state['trading_enabled'] = True
    _notify("ðŸŸ¢ <b>KILL SWITCH DISARMED</b> â€” Alpha 2 trading re-enabled.")
    print(f"  KILL SWITCH DISARMED â€” trading re-enabled")
    try: log_event("alpha2", "kill_switch_disarmed", {})
    except Exception: pass


def _track_best_worst(state, effective):
    """Machine-in-the-loop visibility: track peak return and worst drawdown."""
    base = state.get('start_capital', CAP) or CAP
    ret = (effective - base) / base if base else 0.0
    state['best_return_pct'] = max(state.get('best_return_pct', 0.0), ret)
    peak = state.get('peak_equity', effective) or effective
    dd = (peak - effective) / peak if peak else 0.0
    state['worst_drawdown_pct'] = max(state.get('worst_drawdown_pct', 0.0), dd)


def check_daily_summary(state):
    now = datetime.utcnow()
    last = state.get('last_daily_summary')
    if last is None:
        state['last_daily_summary'] = now.isoformat()
        return False
    try:
        last_dt = datetime.fromisoformat(last)
        hours = (now - last_dt).total_seconds() / 3600
        if hours >= 24:
            state['last_daily_summary'] = now.isoformat()
            return True
    except Exception:
        pass
    return False

DATA_DIR = Path(__file__).resolve().parent / 'dry_data'
STATE_FILE = DATA_DIR / 'alpha2_state.json'
TRADE_LOG = DATA_DIR / 'alpha2_trades.csv'
EQUITY_LOG = DATA_DIR / 'alpha2_equity.csv'
CMD_FILE = DATA_DIR / 'alpha2_cmd.json'
KILL_FILE = DATA_DIR / 'alpha2_kill.flag'
KILL_LOG = DATA_DIR / 'alpha2_kill_log.csv'
TUNE_FILE = DATA_DIR / 'alpha2_tune.json'  # Omega/dashboard threshold override (ALPHAO-E001)
FLATTEN_ON_SHUTDOWN = True  # systemctl stop / SIGTERM flattens all open positions

from binance_config import BINANCE_API_BASE, ALPHA3_ASSETS, ALPHA2_ASSETS, ALPHA2_GROUP, USE_LIVE
from binance_config import leverage_targets
# Trading mode switch: testnet (default) or live
TRADING_MODE = os.getenv("TRADING_MODE", "testnet").lower()
if TRADING_MODE == "live":
    BINANCE_FAPI_BASE = "https://fapi.binance.com"
else:
    BINANCE_FAPI_BASE = "https://testnet.binancefuture.com"
ASSETS = ALPHA2_ASSETS[:70]

# SHARED-E001: this account is shared by several bots. Default TRUE so a
# reconcile can never cancel orders or close a live leg that belongs to another
# strategy â€” drift is alerted, never auto-swept.
SHARED_ACCOUNT = os.getenv('ALPHA3_SHARED_ACCOUNT', 'true').lower() in ('1', 'true', 'yes', 'on')
assert set(ASSETS) <= set(ALPHA3_ASSETS), "Alpha2 universe must stay within the shared 54-symbol universe"
API = BINANCE_API_BASE
INTERVAL = 15  # 2026-11-30 OPERATOR: fleet-unified reference spec

# 2026-11-30 OPERATOR: fleet-unified parameter set cloned from the Alpha
# Command Center base (dry_data/alpha5_tune.json). ONLY the meta threshold
# differs per bot (alpha2 t=0.66). See dry_data/alpha2_tune.json mc_params.
K = 60  # 2026-11-30 OPERATOR: fleet-unified reference spec
H = 50000  # 2026-11-30 OPERATOR: fleet-unified reference spec
BAR_SECONDS = 60
HOLD_SECONDS = H * BAR_SECONDS
# FEAT-E002: keep the entry bar reachable for a full H-bar hold.
_FEATURE_BARS = 200
_FEATURE_WINDOW = 200
WARMUP = 200  # 2026-11-30 OPERATOR: fleet-unified reference spec
MAX_CONSEC = 4  # 2026-11-30 OPERATOR: fleet-unified reference spec
COOLDOWN = 50  # 2026-11-30 OPERATOR: fleet-unified reference spec
# Risk strategy (ALPHA2-E001, exact 11_11 spec): plain 12% staking, NO DD
# scaling and NO DD halt gate â€” exits always resolve. Matches the verified
# 11_11 edge (expectancy +$0.1255, PF 1.34, WR 43.9%).
RISK_DD_WARN = 0.05       # display-only (no scaling in Alpha 2)
RISK_DD_CRITICAL = 1.00   # LIVE-E001 (operator 2026-09-24): live entries halt only at 100% equity drawdown (operator 2026-09-25); exits always resolve.
RISK_STAKE_FLOOR = 0.05   # unused in Alpha 2 (plain stake)
RISK_MAX_TRADE_RISK = 0.1  # 2026-11-30 OPERATOR: fleet-unified reference spec
MAX_OPEN_POSITIONS = 10  # 2026-11-30 OPERATOR: fleet-unified reference spec
CAP = 100.0  # 2026-11-30 OPERATOR: fleet-unified reference spec
STAKE_PCT = 0.12  # 2026-11-30 OPERATOR: fleet-unified reference spec
STAKE_PCT_TESTNET = 0.12  # 2026-11-30 OPERATOR: fleet-unified reference spec
LEVERAGE = 20  # 2026-11-30 OPERATOR: fleet-unified reference spec
# Per-symbol leverage overrides. Demo futures rejects some symbols at high leverage
# (e.g. ARK capped 20x->10x by demo fapi on 2026-09-14); all others use --leverage.
LEV_OVERRIDE = {'ARKUSDT': 10}
FEE_RATE = 0.00055  # 2026-11-30 OPERATOR: fleet-unified reference spec
WIN_PCT = 0.08  # 2026-11-30 OPERATOR: fleet-unified reference spec
LOSS_PCT = -0.04  # 2026-11-30 OPERATOR: fleet-unified reference spec

# Meta-labeler config
_META_LABELER_DEFAULT_PATH = Path(__file__).resolve().parent / 'models/meta_labeler.joblib'
META_LABELER_PATH = Path(os.environ.get('ALPHA_META_LABELER_PATH', str(_META_LABELER_DEFAULT_PATH)))
META_THRESHOLD = 0.66  # 2026-11-30 OPERATOR: fleet-unified reference spec

# --- AUDIT MODE ---
# Forensic guard. Default False so Alpha 2 runs normally. Set True only to
# freeze Alpha 2 read-only during a future approved audit.
AUDIT_MODE = False
# --------------------

_orderbook_cache = {}  # {symbol: {'bookTicker': {...}, 'ts': timestamp}}

def get_orderbook(symbol):
    """Fetch bookTicker top-of-book. Depth levels dropped (unify O-0):
    the artifact's 36 features are OHLCV-only (verified: zero ob keys),
    and the len(ob_history) > idx guard never fires (25 < 199), so depth
    snapshots were pure bloat. Returns dict or None."""
    global _orderbook_cache
    now = time.time()
    # Return cached if fresh (< 60s)
    cached = _orderbook_cache.get(symbol)
    if cached and now - cached['ts'] < 60:
        return cached
    try:
        # BAN-SAFE (2026-09-28): paper runners skip bookTicker fetch (cached
        # values still serve). Per-symbol bookTicker across 7 paper bots was
        # part of the sustained load behind the -1003 bans freezing LIVE.
        if not (globals().get('DEMO_LIVE', False) or globals().get('TESTNET_LIVE', False)):
            return cached
        # Fetch bookTicker (top of book)
        r1 = _HTTP.get(f"{API}/ticker/bookTicker", params={'symbol': symbol}, timeout=5)
        if r1.status_code != 200:
            return None
        bt = r1.json()
        ob = {'bookTicker': bt, 'ts': time.time()}
        _orderbook_cache[symbol] = ob
        return ob
    except Exception:
        return None


def load_meta_labeler():
    """Load frozen meta-labeler model.

    Returns (model, threshold, features) where features is the 36-name
    training column order stored in the artifact. Inference MUST select
    exactly these columns: FEATURE_ORDER carries 10 extra live-only
    orderbook keys that the model was never trained on.
    """
    try:
        model_data = joblib.load(META_LABELER_PATH)
        return (model_data['model'],
                model_data.get('threshold', META_THRESHOLD),
                model_data.get('features'))
    except Exception as e:
        print(f"  [meta-labeler] Failed to load: {e}")
        return None, META_THRESHOLD, None


def features_to_model_array(feat_dict, model_order):
    """Build the inference array using ONLY the model's training columns.

    feat_dict carries 46 keys (36 trained + 10 live-only orderbook); the
    model was trained on 36. Selecting model_order keeps train/serve aligned
    and drops the NaN orderbook keys that previously vetoed every vote.
    Returns None if feat_dict is None or any training column is missing/NaN.
    """
    if feat_dict is None or not model_order:
        return None
    vals = [feat_dict.get(f, np.nan) for f in model_order]
    arr = np.array(vals, dtype=np.float32).reshape(1, -1)
    if np.any(np.isnan(arr)):
        return None
    return arr


# Feature computation for meta-labeler (must match training exactly)
def _rolling_mean(x, w):
    out = np.full(len(x), np.nan)
    cs = np.cumsum(np.insert(x, 0, 0))
    out[w-1:] = (cs[w:] - cs[:-w]) / w
    return out


# --- FEAT-E001 ---------------------------------------------------------------
_LAST_CLOSE_TIME = [0]


def _utcnow():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc)


def _time_feats():
    """Wall-clock hour/dow features from the newest bar's close_time.

    Training features were built from kline timestamps. Using the rolling
    buffer index here made every live hour/dow feature wrong.
    """
    ct = _LAST_CLOSE_TIME[0]
    if ct and ct > 0:
        d = datetime.fromtimestamp(ct / 1000.0, timezone.utc)
    else:
        d = _utcnow()
    mod, dow = d.hour * 60 + d.minute, d.weekday()
    return {'hour_sin': float(np.sin(2 * np.pi * (mod % 1440) / 1440)),
            'hour_cos': float(np.cos(2 * np.pi * (mod % 1440) / 1440)),
            'dow_sin': float(np.sin(2 * np.pi * (dow % 7) / 7)),
            'dow_cos': float(np.cos(2 * np.pi * (dow % 7) / 7))}


def _ema(x, span):
    alpha = 2 / (span + 1)
    ema = np.full(len(x), np.nan)
    ema[0] = x[0]
    for i in range(1, len(x)):
        ema[i] = alpha * x[i] + (1 - alpha) * ema[i-1]
    return ema


def compute_meta_features(closes, highs, lows, volumes, idx, ob_history=None):
    """Compute all 36 features at bar index idx (no look-ahead)."""
    n = len(closes)
    if idx < 199 or idx >= n:
        return None
    c = closes[idx-199:idx+1]
    h = highs[idx-199:idx+1]
    l = lows[idx-199:idx+1]
    v = volumes[idx-199:idx+1]
    i = 199

    feat = {}

    # Momentum
    for w in [5, 10, 20, 50]:
        feat[f'ret_{w}'] = (c[i] - c[i-w]) / c[i-w]

    # RSI
    for period in [7, 14]:
        deltas = np.diff(c[i-period:i+1])
        gains = np.where(deltas > 0, deltas, 0.0)
        losses = np.where(deltas < 0, -deltas, 0.0)
        avg_gain = _ema(gains, period)[-1]
        avg_loss = _ema(losses, period)[-1]
        rs = avg_gain / (avg_loss + 1e-10)
        feat[f'rsi_{period}'] = 100 - (100 / (1 + rs))

    # MACD
    ema12 = _ema(c, 12)
    ema26 = _ema(c, 26)
    macd_line = ema12 - ema26
    signal_line = _ema(macd_line, 9)
    feat['macd'] = macd_line[-1] / c[-1]
    feat['macd_signal'] = signal_line[-1] / c[-1]
    feat['macd_hist'] = (macd_line[-1] - signal_line[-1]) / c[-1]

    # Volatility
    for w in [10, 20, 50]:
        feat[f'vol_{w}'] = np.std(c[i-w+1:i+1]) / c[i]

    # ATR (14)
    tr = np.zeros(len(c))
    tr[1:] = np.maximum(h[1:] - l[1:],
                         np.maximum(np.abs(h[1:] - c[:-1]),
                                    np.abs(l[1:] - c[:-1])))
    atr = _rolling_mean(tr, 14)[-1]
    feat['atr_14'] = atr / c[-1]

    # BB
    ma20 = np.mean(c[-20:])
    std20 = np.std(c[-20:])
    if std20 > 0 and ma20 > 0:
        upper = ma20 + 2 * std20
        lower = ma20 - 2 * std20
        feat['bb_pos'] = (c[-1] - lower) / (upper - lower)
        feat['bb_width'] = (upper - lower) / ma20
    else:
        feat['bb_pos'] = 0.5
        feat['bb_width'] = 0

    # Range/close pos
    hl = h[-1] - l[-1]
    feat['range_ratio'] = hl / c[-1] if c[-1] > 0 else 0
    feat['close_position'] = (c[-1] - l[-1]) / hl if hl > 0 else 0.5

    # Volume
    for w in [10, 20, 50]:
        ma = np.mean(v[-w:])
        feat[f'vol_ratio_{w}'] = v[-1] / ma if ma > 0 else 1
    ma50 = np.mean(v[-50:])
    feat['vol_spike'] = v[-1] / ma50 if ma50 > 0 else 1

    # Regime
    for w in [20, 50, 100, 200]:
        ma = np.mean(c[-w:])
        feat[f'price_vs_ma{w}'] = (c[-1] - ma) / ma if ma > 0 else 0

    # MA crosses
    ma20v = np.mean(c[-20:])
    ma50v = np.mean(c[-50:])
    ma100v = np.mean(c[-100:])
    feat['ma50_ma20_cross'] = (ma20v - ma50v) / ma50v if ma50v > 0 else 0
    feat['ma100_ma50_cross'] = (ma50v - ma100v) / ma100v if ma100v > 0 else 0

    # Trend slope
    ma50_vals = [np.mean(c[j-50:j]) for j in range(len(c)-20, len(c))]
    if len(ma50_vals) > 1 and ma50_vals[0] > 0:
        feat['trend_slope'] = (ma50_vals[-1] - ma50_vals[0]) / ma50_vals[0]
    else:
        feat['trend_slope'] = 0

    # Microstructure
    consec = 0
    if i > 0:
        sign = np.sign(c[i] - c[i-1])
        for j in range(i, max(0, i-20), -1):
            if j > 0 and np.sign(c[j] - c[j-1]) == sign:
                consec += 1
            else:
                break
        feat['consec_direction'] = consec * sign
    else:
        feat['consec_direction'] = 0

    feat['hh_streak_5'] = sum(1 for j in range(i-4, i+1) if h[j] > h[j-1])
    feat['ll_streak_5'] = sum(1 for j in range(i-4, i+1) if l[j] < l[j-1])

    d1 = c[-1] - c[-6]
    d2 = c[-6] - c[-11]
    feat['momentum_accel'] = (d1 - d2) / c[-1]

    # Time â€” FEAT-E001: from the bar's real timestamp, NOT the rolling buffer
    # index. The buffer is re-based every cycle, so `idx % 1440` measured buffer
    # position instead of wall-clock time and the live hour/dow features did not
    # match the training surface. Measured impact: logged-prob AUC 0.52 vs
    # recomputed 0.67 on live trades.
    feat.update(_time_feats())

    # Orderbook microstructure features (always present, NaN for historical data)
    feat['spread_bps'] = np.nan
    feat['imb_1'] = np.nan
    feat['imb_5'] = np.nan
    feat['depth_5'] = np.nan
    feat['depth_10'] = np.nan
    feat['vwap_mid_5'] = np.nan
    feat['kyle_lambda_5'] = np.nan
    feat['spread_roll_10'] = np.nan
    feat['imb_5_roll_20'] = np.nan
    feat['spread_bps_dup'] = np.nan

    # If orderbook history is available, compute actual values
    if ob_history is not None and len(ob_history) > idx:
        ob_feat = compute_orderbook_features_at_index(ob_history, idx)
        if ob_feat:
            feat.update(ob_feat)

    return feat


FEATURE_ORDER = [
    'ret_5', 'ret_10', 'ret_20', 'ret_50',
    'rsi_7', 'rsi_14',
    'macd', 'macd_signal', 'macd_hist',
    'vol_10', 'vol_20', 'vol_50',
    'atr_14', 'bb_pos', 'bb_width',
    'range_ratio', 'close_position',
    'vol_ratio_10', 'vol_ratio_20', 'vol_ratio_50', 'vol_spike',
    'price_vs_ma20', 'price_vs_ma50', 'price_vs_ma100', 'price_vs_ma200',
    'ma50_ma20_cross', 'ma100_ma50_cross', 'trend_slope',
    'consec_direction', 'hh_streak_5', 'll_streak_5', 'momentum_accel',
    'hour_sin', 'hour_cos', 'dow_sin', 'dow_cos',
    # Orderbook microstructure features (10) - NaN for training, live at inference
    'spread_bps', 'imb_1', 'imb_5', 'depth_5', 'depth_10',
    'vwap_mid_5', 'kyle_lambda_5', 'spread_roll_10', 'imb_5_roll_20',
    'spread_bps_dup',
]


# ---------------------------------------------------------------------------
# ALPHA12-R001 (2026-10-18): local capital-protection brakes for THIS bot only.
# Data basis: the Oct-07..15 book peaked at +284% then round-tripped to <=$0
# with NO brake (the master halt switch zeroes cooldown_remaining per the
# owner 2026-09-29 "COMPLETELY REMOVE HALTING" directive; the kill switch is
# operator-armed only). Two brakes, operator-switchable, read EVERY cycle from
# dry_data/alpha2_risk.json (edit the file to change - no restart needed):
#   1) EQUITY FLOOR   - pause new entries when equity <= max(min_equity_abs,
#      peak_equity * trailing_floor_pct). Exits still resolve; resume only via
#      {action:"start"} AND a risk level the equity can satisfy (this check
#      re-pauses next cycle otherwise, one notice per /start attempt).
#   2) SYMBOL SL COOLDOWN - after sym_sl_streak_n consecutive losing closes on
#      ONE symbol, block that symbol for sym_cooldown_min minutes (stops the
#      Oct-13 01:01Z GTC-style re-entry cascades).
# Independent of scripts/halt_control.py: that owner directive and the rest of
# the fleet stay untouched. Sizing (stake/leverage) is deliberately unchanged.
RISK_FILE = DATA_DIR / 'alpha2_risk.json'
RISK_DEFAULTS = {
    'enabled': True,            # master switch for both brakes
    'trailing_floor_pct': 0.5,  # pause entries at <= 50% of peak equity
    'min_equity_abs': 5.0,      # and never open when equity <= $5
    'sym_sl_streak_n': 2,       # consecutive losing closes on one symbol
    'sym_cooldown_min': 45.0,   # minutes that symbol is then blocked
}


def _risk_config():
    cfg = dict(RISK_DEFAULTS)
    try:
        if RISK_FILE.exists():
            with open(RISK_FILE, 'r', encoding='utf-8-sig') as fh:
                _vals = json.load(fh)
            if isinstance(_vals, dict):
                cfg.update(_vals)
    except Exception as e:
        print(f"  [risk] {RISK_FILE.name} unreadable ({e}) - defaults apply")
    return cfg


def default_state():
    return {
        'capital': CAP, 'equity': CAP, 'effective_equity': CAP,
        'peak_equity': CAP, 'max_drawdown': 0.0,
        'price_history': {}, 'open_positions': {}, 'trades': [],
        'pending_live_close': {},
        'regime': 'UNKNOWN', 'regime_confidence': 0.0,
        'sym_sl_streak': {}, 'sym_cooldown_until': {}, 'halt_reason': '',
        'consecutive_losses': 0, 'cooldown_remaining': 0,
        'total_trades': 0, 'total_wins': 0, 'total_losses': 0,
        'last_update': None, 'start_time': datetime.utcnow().isoformat(),
        'trading_enabled': True,
        'kill_armed': False,
        'best_return_pct': 0.0,
        'worst_drawdown_pct': 0.0,
        'start_capital': CAP, 'stake_pct': None, 'leverage': None,
    }


def load_state(stake_pct, leverage):
    state = default_state()
    state['stake_pct'] = stake_pct
    state['leverage'] = leverage
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, 'r') as fh:
                saved = json.load(fh)
            # DONT reset DB on stake change â€” migrate preserves equity/trades
            if saved.get('stake_pct') == stake_pct and saved.get('leverage') == leverage:
                state.update(saved)
            else:
                # migrate: keep all DB fields, only update stake/leverage
                print(f"  [migrate] stake {saved.get('stake_pct')}->{stake_pct} lev {saved.get('leverage')}->{leverage} â€” preserving DB ({saved.get('total_trades',0)}t, ${saved.get('equity',0):.2f})")
                state.update(saved)
                state['stake_pct'] = stake_pct
                state['leverage'] = leverage
                try: log_event("alpha2", "stake_migrated", {"old_stake": saved.get('stake_pct'), "new_stake": stake_pct, "old_lev": saved.get('leverage'), "new_lev": leverage, "equity": round(saved.get('equity',0),2), "trades": saved.get('total_trades',0)})
                except Exception: pass
            if abs(state['capital'] - state['equity']) > 1e-9:
                state['capital'] = state['equity']
            # One-time W/L backfill (2026-09-15): run_cycle previously never
            # incremented total_losses, so counters can read e.g. 13W/0L over
            # a 13W/11L trade list. Recompute from the recorded trades when
            # they disagree; idempotent and a no-op for fresh/consistent
            # states. Equity, peak, drawdown, and the trade log are untouched.
            _past = state.get('trades') or []
            if _past and not state.get('_trades_capped'):
                _w = sum(1 for t in _past if isinstance(t, dict) and t.get('pnl_dollars', 0) > 0)
                _l = len(_past) - _w
                if (state.get('total_trades') != len(_past)
                        or state.get('total_wins') != _w
                        or state.get('total_losses') != _l):
                    print(f"  [migrate] W/L backfill {state.get('total_trades',0)}t "
                          f"{state.get('total_wins',0)}W/{state.get('total_losses',0)}L -> "
                          f"{len(_past)}t {_w}W/{_l}L from recorded trades")
                    state['total_trades'] = len(_past)
                    state['total_wins'] = _w
                    state['total_losses'] = _l
            # Purge phantom positions (entry_prob only) to un-stick the system
            state['open_positions'] = {k: v for k, v in state.get('open_positions', {}).items()
                                       if isinstance(v, dict) and 'entry_price' in v}
            for _sym, _pos in state['open_positions'].items():
                if isinstance(_pos, dict) and 'age' not in _pos:
                    _pos['age'] = 0
            # Backfill kill-switch visibility from historical peak/drawdown
            _base = state.get('start_capital', CAP) or CAP
            _peak = state.get('peak_equity', state.get('equity', CAP)) or CAP
            _best = (state.get('best_return_pct', 0.0)
                     if isinstance(state.get('best_return_pct'), (int, float)) else 0.0)
            state['best_return_pct'] = max(_best, (_peak - _base) / _base if _base else 0.0)
            _worst = (state.get('worst_drawdown_pct', 0.0)
                      if isinstance(state.get('worst_drawdown_pct'), (int, float)) else 0.0)
            state['worst_drawdown_pct'] = max(_worst, state.get('max_drawdown', 0.0))
        except Exception as e:
            print(f"  [load_state warn] {e}")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return state


_save_counter = 0

def save_state(state, full=False):
    """Atomic state write (unify O-0 slimdown).

    Compact JSON (no indent: ~50% smaller than indent=2); fsync only on
    full/event saves or every 6th cycle â€” the close cadence matches the
    60s orderbook/bookTicker TTL, so crash exposure is bounded and the
    CSV ledgers (trades/equity) remain the source of truth regardless.
    Event call sites (open/close/circuit/shutdown) pass full=True.
    """
    global _save_counter
    _save_counter += 1
    do_fsync = full or (_save_counter % 6 == 0)
    state['last_update'] = datetime.utcnow().isoformat()
    if isinstance(state.get('trades'), list) and len(state['trades']) > 200:
        # RAM/disk cap: CSV ledger is the source of truth; state keeps tail.
        # Marker disables the legacy W/L backfill (list legitimately shorter).
        state['trades'] = state['trades'][-200:]
        state['_trades_capped'] = True
    # Atomic write: write to a temp file in the same directory then os.replace.
    # Previously this truncated the state file in place, so a crash mid-write
    # (or the dashboard reading during truncate) saw a truncated/corrupt
    # JSON and load_state hard-failed, silently resetting the trading DB.
    fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix='.alpha2_state.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(state, fh, separators=(',', ':'), default=str)
            fh.flush()
            if do_fsync:
                os.fsync(fh.fileno())
        os.replace(tmp, STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def log_trade(trade, state):
    new = not TRADE_LOG.exists()
    with open(TRADE_LOG, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(['time', 'symbol', 'dir', 'entry', 'exit', 'resolve',
                        'pnl_pct', 'pnl_dollar', 'reason', 'equity', 'trades', 'wr', 'probability',
                        'regime'])
        w.writerow([trade['exit_time'], trade['symbol'], trade['direction'],
                    f"{trade['entry_price']:.2f}", f"{trade['exit_price']:.2f}",
                    trade['resolve'], f"{trade['pnl_pct']:.4f}",
                    f"{trade['pnl_dollars']:.2f}", trade['reason'],
                    f"{state['equity']:.2f}", state['total_trades'],
                    f"{100*state['total_wins']/state['total_trades']:.1f}",
                    f"{trade.get('probability', 0.0):.4f}",
                    trade.get('regime', 'UNKNOWN')])


def get_effective_equity(state, prices):
    """Capital + unrealized P&L from open positions (mirrors Alpha 1)."""
    cap = float(state.get('capital', CAP))
    unrealized = 0.0
    positions = state.get('open_positions')
    if not isinstance(positions, dict):
        return cap
    for sym, pos in positions.items():
        if not isinstance(pos, dict):
            continue
        if sym not in prices:
            continue
        entry = pos.get('entry_price')
        qty = pos.get('quantity', 0)
        if entry is None or qty is None or qty <= 0:
            continue
        unrealized += (prices[sym] - float(entry)) * float(qty)
    return cap + unrealized


def log_equity(state):
    new = not EQUITY_LOG.exists()
    with open(EQUITY_LOG, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(['time', 'equity', 'effective_equity', 'trades', 'wr', 'cooldown'])
        wr = 100*state['total_wins']/state['total_trades'] if state['total_trades'] else 0.0
        eff = state.get('effective_equity', state['equity'])
        w.writerow([datetime.utcnow().isoformat(), f"{state['equity']:.2f}", f"{eff:.2f}",
                    state['total_trades'], f"{wr:.1f}", state['cooldown_remaining']])


def get_ohlcv(symbol):
    """Latest 1m kline: shared tape first (unify Phase 1b), HTTP fallback.
    Tape snapshot carries the identical OHLCV dict shape. Orderbook stays
    on HTTP bookTicker (depth dropped O-0; artifact is OHLCV-only)."""
    if _tape is not None:
        try:
            snap = _tape.load_tape(symbol)
            if snap and snap.get('ohlcv'):
                if time.time() - snap.get('ts', 0) <= TAPE_MAX_AGE:
                    return dict(snap['ohlcv'])
        except Exception:
            pass
    try:
        # BAN-SAFE (2026-09-28): no direct HTTP for paper runners. Shared
        # tapes are served by pricefeed; paper fallback per symbol per cycle
        # sustained the -1003 bans freezing LIVE on this IP. Live runners
        # keep the fallback so exits still resolve if a feed dies.
        if not (globals().get('DEMO_LIVE', False) or globals().get('TESTNET_LIVE', False)):
            return None
        r = _HTTP.get(f"{API}/klines", params={'symbol': symbol, 'interval': '1m', 'limit': 1}, timeout=5)
        data = r.json()
        if data:
            k = data[0]
            return {
                'open': float(k[1]),
                'high': float(k[2]),
                'low': float(k[3]),
                'close': float(k[4]),
                'volume': float(k[5]),
                'close_time': k[6],
            }
    except Exception:
        pass
    return None


def _bootstrap_local(symbol, window):
    """Seed price_history from models/kline_data/<sym>_1m.csv (zero API calls).

    Mirrors alpha3/alpha4 BAN-SAFE pattern: HTTP warm-up is dead while the
    testnet venue 502s, so prefer local CSVs; HTTP only if no local file.
    """
    try:
        p = Path(__file__).resolve().parent / 'models' / 'kline_data' / f'{symbol}_1m.csv'
        if not p.exists():
            return None
        import pandas as pd
        df = pd.read_csv(p, usecols=['open_time', 'open', 'high', 'low',
                                     'close', 'volume'])
        df = df.sort_values('open_time')
        return [{'open': float(r.open), 'high': float(r.high),
                 'low': float(r.low), 'close': float(r.close),
                 'volume': float(r.volume),
                 'close_time': int(r.open_time) + 59999}
                for r in df.tail(window).itertuples(index=False)]
    except Exception:
        return None


def get_price(symbol):
    """Backward compatibility â€” return close price."""
    ohlcv = get_ohlcv(symbol)
    return ohlcv['close'] if ohlcv else None


def momentum_direction(ph):
    """ph is list of OHLCV dicts or close prices."""
    if len(ph) < K + 1:
        return None
    # Extract close prices
    closes = [c['close'] if isinstance(c, dict) else c for c in ph]
    return 'long' if closes[-1] > closes[-1 - K] else 'short'


def current_drawdown(state):
    """Realized drawdown vs peak equity (0.0 at/above peak). Display-only in Alpha 2."""
    peak = state.get('peak_equity', state.get('equity', CAP))
    if peak is None:
        peak = CAP
    eq = state.get('equity', CAP)
    if eq is None:
        eq = CAP
    return max(0.0, (peak - eq) / peak) if peak else 1.0


def entries_halted(state):
    """True when the drawdown kill-switch engages. Exits still resolve.

    LIVE-E003: live mode measures account equity vs live_peak_equity, never the
    paper book mixed with a live-balance peak.
    """
    if DEMO_LIVE:
        _dd = live_drawdown_pct(state)
        if _dd is not None:
            return _dd >= RISK_DD_CRITICAL
    return current_drawdown(state) >= RISK_DD_CRITICAL


def run_cycle(state, meta_model=None, meta_threshold=META_THRESHOLD, meta_features=None):
    check_commands(state)
    live_session_dd_check(state)
    meta_threshold = _tuned_threshold(meta_threshold)  # Omega/dashboard live tune
    now = datetime.utcnow()
    ts = now.strftime('%H:%M:%S')
    # ALPHA12-R001: per-bot risk config read once per cycle (operator file edit
    # applies without restart); seed symbol-brake keys defensively for any
    # state saved before this change.
    state.setdefault('sym_sl_streak', {})
    state.setdefault('sym_cooldown_until', {})
    _risk = _risk_config()

    # KILL SWITCH (human-in-the-loop): if armed, flatten stragglers, take no new
    # trades, but keep the runner alive/monitoring with refreshed equity.
    if AUDIT_MODE:
        return state
    if state.get('kill_armed', False):
        if state.get('open_positions'):

            engage_kill_switch(state)
        ohlcv_data = {}
        for s in ASSETS:
            o = get_ohlcv(s)
            if o is not None:
                ohlcv_data[s] = o
        prices = {s: o['close'] for s, o in ohlcv_data.items()}
        eff = get_effective_equity(state, prices)
        state['effective_equity'] = eff
        state['peak_equity'] = max(state.get('peak_equity', eff), eff)
        _track_best_worst(state, eff)
        log_equity(state)
        return state

    # parallel fetch for 7 assets -> ~2-3s vs 14s sequential (needed for <10s sync)
    ohlcv_data = {}
    orderbook_data = {}
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        def _fetch_one(sym):
            return sym, get_ohlcv(sym), get_orderbook(sym)
        try:
            from binance_config import is_feed_symbol as _is_feed_symbol
        except ImportError:
            _is_feed_symbol = lambda s: True
        _feed_assets = [s for s in ASSETS if _is_feed_symbol(s)]
        with ThreadPoolExecutor(max_workers=7) as ex:
            futs = {ex.submit(_fetch_one, s): s for s in _feed_assets}
            for fut in as_completed(futs):
                sym, o, ob = fut.result()
                if o is not None:
                    ohlcv_data[sym] = o
                if ob is not None:
                    orderbook_data[sym] = ob
    except Exception:
        # fallback sequential (feed-valid symbols only)
        for s in _feed_assets if '_feed_assets' in dir() else ASSETS:
            o = get_ohlcv(s)
            if o is not None:
                ohlcv_data[s] = o
            ob = get_orderbook(s)
            if ob is not None:
                orderbook_data[s] = ob
    if not ohlcv_data:
        print(f"  [{ts}] No OHLCV data, skip")
        return state

    # Extract close prices for backward compatibility
    prices = {s: o['close'] for s, o in ohlcv_data.items()}

    # Bootstrap OHLCV history if price_history has < 200 bars (need 200 for features)
    try:
        from binance_config import is_feed_symbol as _is_feed_symbol
    except ImportError:
        _is_feed_symbol = lambda s: True
    for s in ASSETS:
        if not _is_feed_symbol(s):
            continue  # not listed on the price feed â€” skip, no retry spam
        ph = state['price_history'].get(s, [])
        if len(ph) < _FEATURE_BARS:
            # Local CSV first (zero API); HTTP only if no local file exists.
            new_ph = _bootstrap_local(s, _FEATURE_WINDOW)
            if new_ph:
                state['price_history'][s] = new_ph[-_FEATURE_WINDOW:]
                print(f"  [{ts}] BOOTSTRAP DONE {s} ({len(new_ph)} bars, local csv)")
                continue
            print(f"  [{ts}] BOOTSTRAP START {s} ({len(ph)} bars)...")
            try:
                r = _HTTP.get(f"{API}/klines", params={'symbol': s, 'interval': '1m', 'limit': 201}, timeout=10)
                klines = r.json()
                new_ph = []
                for k in klines:
                    new_ph.append({
                        'open': float(k[1]),
                        'high': float(k[2]),
                        'low': float(k[3]),
                        'close': float(k[4]),
                        'volume': float(k[5]),
                        'close_time': k[6],
                    })
                state['price_history'][s] = new_ph[-_FEATURE_WINDOW:]
                print(f"  [{ts}] BOOTSTRAP DONE {s} ({len(new_ph)} bars)")
            except Exception as e:
                print(f"  [{ts}] BOOTSTRAP FAIL {s}: {e}")

    # Continuous OHLCV history â€” momentum stays fresh even with open positions
    for s in ASSETS:
        if s in ohlcv_data:
            ph = state['price_history'].setdefault(s, [])
            ct = ohlcv_data[s].get('close_time')
            # Dedup: the API returns the in-progress (not-yet-closed) 1m bar
            # repeatedly, and the runner may poll more than once within the same
            # 1m bucket. Never append a bar whose close_time is already present;
            # replace the last bar in place instead (it is the same bucket).
            # FEAT-E002: only CLOSED bars enter the feature buffer. The
            # in-progress 1m bar (limit=1 fetch / shared tape) has a truncated
            # high/low and a mid-minute close; training used closed bars only.
            from bar_cache import append_closed_bar as _append_closed
            _append_closed(ph, ohlcv_data[s], window=_FEATURE_WINDOW)

    # Continuous orderbook history â€” bookTicker-only snapshots (unify O-0:
    # depth dropped; artifact uses 36 OHLCV features, ob guard never fires).
    # Capped at 25 snapshots/symbol.
    for s in ASSETS:
        if s in orderbook_data:
            ob_hist = state.setdefault('orderbook_history', {}).setdefault(s, [])
            ob_hist.append(orderbook_data[s])
            if len(ob_hist) > 25:
                ob_hist[:] = ob_hist[-25:]

    # Exit evaluation ALWAYS runs, even during cooldown (cooldown gates entries only)
    # Regime snapshot (shared classifier; observational only, never gates entries)
    if record_regime is not None:
        try:
            record_regime(state)
        except Exception:
            pass
    for s in list(state['open_positions'].keys()):
        pos = state['open_positions'][s]
        if 'entry_price' not in pos:
            continue
        # Wall-clock age: robust to failed polls / cooldown cycles
        try:
            wc_age = int((now - datetime.fromisoformat(pos['entry_time'])).total_seconds() // BAR_SECONDS)
        except Exception:
            wc_age = pos.get('age', 0)
        pos['age'] = max(pos.get('age', 0), wc_age)
        if s not in prices:
            continue
        # Back-compat: legacy positions lacking tp/sl get the WIN_PCT / SL 1.5% barriers
        if 'tp_price' not in pos:
            pos['tp_price'] = pos['entry_price'] * (1 - WIN_PCT if pos['direction'] == 'short' else 1 + WIN_PCT)
            pos['sl_price'] = pos['entry_price'] * (1 - LOSS_PCT if pos['direction'] == 'short' else 1 + LOSS_PCT)
        direction = pos['direction']
        entry = pos['entry_price']
        tp = pos['tp_price']
        sl = pos['sl_price']
        last = prices[s]
        close_reason = None
        exit_p = None
        resolve = None
        pct = None
        # TRIPLE-BARRIER FIX (2026-10-06, fleet-wide): resolve against real
        # intrabar ranges (closed 1m high/low from price_history), not a single
        # polled tick. A trade that ran to +2% and reverted inside one minute was
        # previously booked TIMEOUT instead of TP. The tick is still checked FIRST
        # inside resolve(), so a live exit is never delayed; the bars only ADD
        # detections a poll missed. Thresholds come from THIS position's own
        # tp/sl via fractions(), not barrier.py's 3.0% TP_FRAC default, which
        # would under-detect every touch in the real 2.0% band.
        _bh_source = 'tick'
        try:
            from scripts.barrier import resolve as _bresolve, fractions as _brfrac
            _bars = state.get('price_history', {}).get(s) or []
            _since = pos.get('bars_scanned_ct')
            if _since is None:
                # LEGACY position (pre-fix): seed to the newest bar rather than 0,
                # or the scanner walks the whole buffer and fires on barriers that
                # predate the trade.
                _since = int((_bars[-1] if _bars else {}).get('close_time') or 0)
            _since = int(_since or 0)
            _TPF, _SLF = _brfrac(entry, tp, sl, direction)
            _br = _bresolve(entry, tp, sl, direction, last,
                            bars=_bars, since_ct=_since,
                            tp_frac=_TPF, sl_frac=_SLF)
            pos['bars_scanned_ct'] = int(_br.get('last_ct') or _since)
            close_reason = _br['reason']
            if close_reason:
                exit_p = _br['exit_p']
                resolve = 'market'
                pct = ((exit_p - entry) / entry if direction == 'long'
                       else (entry - exit_p) / entry)
                _bh_source = _br['source']
            # MFE/MAE are RUNNING MAXIMA across cycles. scan_bars() only
            # reports excursions for bars NEWER than the cursor, so assigning
            # the per-cycle value reset them to 0.0 on every poll where no new
            # bar had closed - which is how a +1.90% TP win was audited as
            # "MFE +0.00%" and barrier reachability became unmeasurable.
            pos['mfe'] = max(float(pos.get('mfe') or 0.0),
                             float(_br.get('mfe') or 0.0))
            pos['mae'] = max(float(pos.get('mae') or 0.0),
                             float(_br.get('mae') or 0.0))
        except Exception as _be:
            # Never let barrier plumbing strand a position: fall back to tick.
            print(f"  [{ts}] BARRIER fallback for {s}: {_be}")
            pos['mfe'] = 0.0
            pos['mae'] = 0.0
            if direction == 'long':
                if last >= tp:
                    close_reason, exit_p, resolve, pct = 'TP', tp, 'market', (tp - entry) / entry
                elif last <= sl:
                    close_reason, exit_p, resolve, pct = 'SL', sl, 'market', (sl - entry) / entry
            else:
                if last <= tp:
                    close_reason, exit_p, resolve, pct = 'TP', tp, 'market', (entry - tp) / entry
                elif last >= sl:
                    close_reason, exit_p, resolve, pct = 'SL', sl, 'market', (entry - sl) / entry
        if close_reason is None:
            if pos['age'] < H:
                continue
            close_reason, exit_p, resolve = 'TIMEOUT', last, 'market'
            pct = ((exit_p - entry) / entry if direction == 'long' else (entry - exit_p) / entry)
        del state['open_positions'][s]
        pnl_d = pos['quantity'] * ((exit_p - entry) if direction == 'long'
                                   else (entry - exit_p))
        fee = pos['quantity'] * (entry + exit_p) * FEE_RATE
        pnl_d -= fee
        pct = pnl_d / (pos['quantity'] * entry) if entry and pos['quantity'] else 0.0
        state['capital'] += pnl_d
        state['equity'] = state['capital']
        state['peak_equity'] = max(state['peak_equity'], state['equity'])
        dd = (state['peak_equity'] - state['equity']) / state['peak_equity']
        state['max_drawdown'] = max(state['max_drawdown'], dd)
        state['total_trades'] += 1
        if pnl_d > 0:
            state['total_wins'] += 1
            state['consecutive_losses'] = 0
        else:
            state['total_losses'] += 1
            state['consecutive_losses'] += 1
            if state['consecutive_losses'] >= MAX_CONSEC:
                state['cooldown_remaining'] = COOLDOWN
                state['consecutive_losses'] = 0
                print(f"  [{ts}] CIRCUIT BREAKER: {COOLDOWN}-bar cooldown")
                save_state(state, full=True)
                notify_circuit_breaker(state, bot='alpha2')
                try: log_event("alpha2", "circuit_breaker", {"equity": round(state['equity'],2), "cooldown": COOLDOWN})
                except Exception: pass
        # ALPHA12-R001: per-symbol losing-streak cooldown (anti re-entry cascade).
        # Book-level data: 26 straight losing closes 2026-10-13 01:01-01:26Z,
        # 38/40 shorts, GTCUSDT alone re-entered 11 times in that window.
        if pnl_d > 0:
            state['sym_sl_streak'][s] = 0
        elif pnl_d < 0:
            _sc_n = int(float(_risk.get('sym_sl_streak_n', 2)))
            _cool_min = float(_risk.get('sym_cooldown_min', 45.0))
            _streak = int(state['sym_sl_streak'].get(s, 0) or 0) + 1
            state['sym_sl_streak'][s] = _streak
            if _sc_n > 0 and _cool_min > 0 and _streak >= _sc_n:
                state['sym_cooldown_until'][s] = time.time() + _cool_min * 60.0
                state['sym_sl_streak'][s] = 0
                print(f"  [{ts}] SYMBOL COOLDOWN {s} - {_streak} consecutive losses "
                      f"-> blocked {_cool_min:.0f} min")
                try: log_event("alpha2", "symbol_cooldown", {"symbol": s, "streak": _streak, "cooldown_min": _cool_min, "equity": round(state['equity'], 2)})
                except Exception: pass

        trade = {
            'symbol': s, 'direction': direction,
            'entry_price': entry, 'exit_price': exit_p,
            'resolve': resolve, 'pnl_pct': pct,
            'pnl_dollars': pnl_d, 'reason': close_reason,
            'entry_time': pos['entry_time'],
            'exit_time': datetime.utcnow().isoformat(),
            'probability': pos.get('entry_prob', 0.0),
            'regime': pos.get('entry_regime', 'UNKNOWN'),
            # Barrier audit trail: realised excursion and which detector fired.
            'mfe': round(float(pos.get('mfe') or 0.0), 6),
            'mae': round(float(pos.get('mae') or 0.0), 6),
            'barrier_source': _bh_source,
        }
        state['trades'].append(trade)
        log_trade(trade, state)
        print(f"  [{ts}] CLOSED {s} {direction.upper()}: {close_reason} ({_bh_source}) | "
              f"PnL {pct:+.2%} (${pnl_d:+,.2f}) | MFE {pos.get('mfe') or 0:+.2%} "
              f"MAE {pos.get('mae') or 0:+.2%} | Equity ${state['equity']:,.2f}")
        emoji = 'ðŸŸ¢' if pnl_d > 0 else 'ðŸ”´'
        how = f"{close_reason} (market) at bar {pos['age']}"
        save_state(state, full=True)
        notify_trade_close(trade, state, bot='alpha2')
        try: log_event("alpha2", "trade_close", {"symbol": s, "direction": direction, "reason": close_reason, "pnl_pct": round(pct,6), "pnl_dollars": round(pnl_d,2), "equity": round(state['equity'],2)})
        except Exception: pass
        if (DEMO_LIVE or TESTNET_LIVE) and close_reason in ('TP','SL','TIMEOUT'):
            try:
                from demo_trader import cancel_algo_orders
                if DEMO_LIVE:
                    try:
                        cancel_algo_orders(s)
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                _, d_err, _, t_err = _close_live_position(s)
                if d_err and t_err:
                    print(f"  [{ts}] LIVE CLOSE {s} FAILED: demo {d_err} | testnet {t_err}")
                    _notify(f"âš ï¸ Live close {s} failed: demo {d_err} | testnet {t_err}")
                elif d_err:
                    print(f"  [{ts}] LIVE CLOSE {s} PARTIAL: demo FAILED {d_err} | testnet OK")
                    _notify(f"âš ï¸ Live close {s} partial: demo failed ({d_err}) | testnet flattened")
                elif t_err:
                    print(f"  [{ts}] LIVE CLOSE {s} PARTIAL: demo OK | testnet FAILED {t_err}")
                    _notify(f"âš ï¸ Live close {s} partial: demo flattened | testnet failed ({t_err})")
                else:
                    print(f"  [{ts}] LIVE CLOSE {s} flattened (demo+testnet)")
                    try:
                        if _live_reg is not None:
                            _bot = globals().get('BOT_ID','')
                            if isinstance(_bot, str) and _bot:
                                from demo_trader import get_demo_position
                                if abs(float(get_demo_position(s) or 0)) < 1e-9:
                                    _live_reg.release(s, _bot.lower())
                    except Exception:
                        pass
                    if DEMO_LIVE and TESTNET_LIVE:
                        _notify(f"ðŸ“¡ Live close {s}: fully flattened (demo+testnet)")
                    elif DEMO_LIVE:
                        _notify(f"ðŸ“¡ Demo close {s}: fully flattened")
                    else:
                        _notify(f"ðŸ“¡ Testnet close {s}: fully flattened")
            except Exception as e:
                print(f"  [{ts}] LIVE CLOSE {s} EXCEPTION: {e}")
                _notify(f"âš ï¸ Live close {s} exception: {e}")

    # Cooldown gates NEW ENTRIES only â€” exits were already evaluated above
    # MASTER HALT SWITCH (owner directive 2026-09-29, "COMPLETELY REMOVE
    # HALTING"): the loss-streak cooldown is an entry throttle, so it is bypassed
    # when the switch is off. Exits were already evaluated above and always
    # resolve. Mirrors alpha5/alpha7/alpha9, which have honoured this switch
    # since 2026-09-29 - alpha2 previously ran its own cooldown logic and
    # ignored it entirely.
    # NOTE: the operator kill switch (kill_armed / KILL_FILE) is deliberately NOT
    # routed through this switch, matching alpha5 - a human emergency brake must
    # stay available regardless of the automated-throttle setting.
    try:
        from scripts.halt_control import halts_enabled as _halts_on2
        _halts_active2 = _halts_on2()
    except Exception:
        _halts_active2 = True
    if not _halts_active2:
        state['cooldown_remaining'] = 0
    elif state['cooldown_remaining'] > 0:
        state['cooldown_remaining'] -= 1
        print(f"  [{ts}] Cooldown: {state['cooldown_remaining']} remaining")

    # ALPHA12-R001 equity floor: capital protection independent of the master
    # halt switch. The pause fires only on a True->False transition of
    # trading_enabled, so each operator /start during a breach yields exactly
    # one notice instead of per-cycle spam.
    _now_t = time.time()
    if _risk.get('enabled', True):
        try:
            _eq = float(state.get('equity') or 0.0)
            _pk = max(float(state.get('peak_equity') or 0.0), _eq)
            _lvl = max(float(_risk.get('min_equity_abs', RISK_DEFAULTS['min_equity_abs'])),
                       _pk * float(_risk.get('trailing_floor_pct', RISK_DEFAULTS['trailing_floor_pct'])))
            if _lvl > 0.0 and _eq < _lvl and state.get('trading_enabled', True):
                state['trading_enabled'] = False
                state['halt_reason'] = (f"equity_floor ${_eq:,.2f} <= ${_lvl:,.2f} "
                                        f"(peak ${_pk:,.2f})")
                print(f"  [{ts}] EQUITY FLOOR - {state['halt_reason']} - new entries paused")
                _notify(f"\U0001F6D1 <b>EQUITY FLOOR - ALPHA 2</b>\n"
                        f"{state['halt_reason']}\n"
                        f"No new entries. Exits still resolve.")
                try: log_event("alpha2", "equity_floor_pause", {"equity": round(_eq, 2), "level": round(_lvl, 2), "peak": round(_pk, 2)})
                except Exception: pass
            elif state.get('trading_enabled', True) and str(state.get('halt_reason') or '').startswith('equity_floor'):
                state['halt_reason'] = ''
                print(f"  [{ts}] EQUITY FLOOR clear - equity ${_eq:,.2f} above level ${_lvl:,.2f}")
        except Exception as e:
            print(f"  [{ts}] EQUITY FLOOR check error: {e}")

    try:
        import omega_governor as _GOV
    except Exception:
        _GOV = None
    for s in ASSETS:
        if _GOV is not None and _GOV.is_blacklisted("alpha2", s):
            continue
        if s not in state['open_positions'] and s in prices \
                and state['cooldown_remaining'] == 0:
            # ALPHA12-R001 symbol cooldown: skip re-entry into a symbol that
            # just armed its losing-streak block (expired entries self-clean).
            _uct = float(state['sym_cooldown_until'].get(s, 0.0) or 0.0)
            if _uct and _now_t >= _uct:
                state['sym_cooldown_until'].pop(s, None)
            elif _uct:
                continue
            # staking guard: don't open if available margin is too low (prevents -2019/-2027 spam when fully invested)
            if DEMO_LIVE or TESTNET_LIVE:
                try:
                    from demo_trader import get_demo_usdt_balance, get_testnet_usdt_balance
                    avail = 0
                    if DEMO_LIVE:
                        avail = max(avail, get_demo_usdt_balance())
                    if TESTNET_LIVE:
                        avail = max(avail, get_testnet_usdt_balance())
                    if avail is not None and avail != 0 and avail < 5:  # synthetic SIM: 0 = no live balance -> allow paper entries
                        print(f"  [{ts}] SKIP {s}: available ${avail:.2f} < $5 â€” insufficient margin for new position")
                        continue
                except Exception:
                    pass
            d = momentum_direction(state['price_history'][s])
            if state.get('trading_enabled', True) and not state.get('kill_armed', False) and d == "long" and d is not None and len(state['price_history'][s]) >= WARMUP:
                # Meta-labeler filter (hot-reloadable via omega_governor)
                _mm, _mf = _GOV.get_model() if _GOV is not None else (None, None)
                if _mm is None:
                    _mm, _mf = meta_model, meta_features
                if _mm is not None:
                    ph = state['price_history'][s]
                    idx = len(ph) - 1
                    # Extract OHLCV arrays
                    closes = np.array([c['close'] for c in ph])
                    highs = np.array([c['high'] for c in ph])
                    lows = np.array([c['low'] for c in ph])
                    volumes = np.array([c['volume'] for c in ph])
                    # Get orderbook history for this symbol (if available)
                    ob_history = state.get('orderbook_history', {}).get(s, [])
                    try:
                        _LAST_CLOSE_TIME[0] = int(ph[idx].get('close_time') or 0)
                    except Exception:
                        _LAST_CLOSE_TIME[0] = 0
                    feat = compute_meta_features(closes, highs, lows, volumes, idx, ob_history)
                    if feat is not None:
                        order = _mf or FEATURE_ORDER[:36]
                        feat_arr = features_to_model_array(feat, order)
                        n_exp = getattr(_mm, 'n_features_in_', len(order))
                        if feat_arr is not None and feat_arr.shape[1] != n_exp:
                            print(f"  [{ts}] META-SHAPE {s}: got {feat_arr.shape[1]} cols, model expects {n_exp} â€” SKIP (fail-open)")
                            feat_arr = None
                    if feat_arr is not None:
                        p_raw = _mm.predict_proba(feat_arr)[0, 1]
                        from scripts.per_bot_calibration import apply_calibration as _cal
                        prob = _cal('alpha2', p_raw)  # CALIB-E001 per-bot Platt (replaces disabled bias shim)
                        # Phase 0: candidate log (independent outcome, never changes pass/fail)
                        _mv = _model_version(_CANDIDATE_MODEL_PATH) if _model_version and _CANDIDATE_MODEL_PATH else "unknown"
                        _reg = state.get('regime','UNKNOWN') if isinstance(state.get('regime'), str) else str(state.get('regime','UNKNOWN'))
                        _dir = d if 'd' in locals() else (pos.get('direction','long') if 'pos' in locals() else 'long')
                        # log reject
                        if prob < meta_threshold:
                            try:
                                _cid = log_candidate(bot="alpha2", symbol=s, direction=_dir, entry_price=float(prices[s]) if s in prices else 0.0, prob=float(prob), threshold=float(meta_threshold), meta_pass=False, model_version=_mv, K=K, H=H, TP_PCT=WIN_PCT, SL_PCT=LOSS_PCT, regime=_reg)
                            except Exception: _cid = "err"
                            print(f"  [{ts}] META-FILTER {s}: prob={prob:.3f} < {meta_threshold} â€” SKIP (cid={_cid})")
                            continue
                        try:
                            _cid_pass = log_candidate(bot="alpha2", symbol=s, direction=_dir, entry_price=float(prices[s]) if s in prices else 0.0, prob=float(prob), threshold=float(meta_threshold), meta_pass=True, model_version=_mv, K=K, H=H, TP_PCT=WIN_PCT, SL_PCT=LOSS_PCT, regime=_reg)
                        except Exception: _cid_pass = "err"
                        print(f"  [{ts}] META-PASS {s}: prob={prob:.3f} >= {meta_threshold} â€” ENTER (cid={_cid_pass})")
                        _entry_candidate_id = _cid_pass
                        _entry_model_version = _mv
                        _entry_threshold = float(meta_threshold)
                        _live_ok, _live_why = live_entry_allowed(state, s)
                        if not _live_ok:
                            print(f"  [{ts}] {_live_why}")
                            continue
                        if len(state['open_positions']) >= MAX_OPEN_POSITIONS:
                            print(f"  [{ts}] MAXPOS-SKIP {s}: {len(state['open_positions'])}/{MAX_OPEN_POSITIONS} open â€” SKIP")
                            continue
                        # MASTER HALT SWITCH: the drawdown halt is an entry
                        # throttle, bypassed when halts are off (2026-09-29).
                        if entries_halted(state) and _halts_active2:
                            print(f"  [{ts}] RISK-HALT-SKIP {s}: dd={current_drawdown(state):.2%} "
                                  f">= {RISK_DD_CRITICAL:.0%} - entries paused, exits resolve")
                            continue
                eff_lev = LEV_OVERRIDE.get(s, state['leverage'])
                # 11_11 exact spec: plain stake sizing (no DD scaling, no risk cap)
                _risk_stake = state.get('stake_pct', STAKE_PCT) or STAKE_PCT
                pos_val = state['capital'] * _risk_stake * eff_lev
                # Live margin guard: keep paper/live synced â€” don't open paper if live would fail margin
                # Use actual leverage after fallback (10x for capped symbols needs $4, 20x needs $2)
                if DEMO_LIVE:
                    try:
                        from demo_trader import get_balance as _gb
                        _bal = _gb('USDT')
                        # Estimate required margin at actual leverage (capped symbols need double)
                        _is_capped = s in ('BTRUSDT',)
                        _eff_for_margin = 10 if _is_capped else eff_lev
                        _need = pos_val / _eff_for_margin
                        # For capped 10x: pos_val $40 at 10x needs $4; for 20x: $2
                        if _bal is not None and _bal != 0 and _bal < _need:
                            print(f"  [{ts}] MARGIN-SKIP {s}: need ${float(_need):.2f} have ${float(_bal):.2f} â€” SKIP (keeps paper/live synced)")
                            continue
                    except Exception:
                        pass
                qty = pos_val / prices[s]
                _pos_candidate_id = globals().get('_entry_candidate_id','unknown')
                _pos_model_version = globals().get('_entry_model_version','unknown')
                _pos_threshold = globals().get('_entry_threshold', 0.0)
                # paper and live both use 12% staking (STAKE_PCT == STAKE_PCT_TESTNET) so paper and testnet identical
                actual_qty = qty
                actual_notional = pos_val
                demo_qty = testnet_qty = qty
                demo_notional = testnet_notional = pos_val
                # Extract the probability stored during entry
                entry_prob = prob if 'prob' in locals() else state['open_positions'][s].get('entry_prob', 0.0) if s in state['open_positions'] else 0.0

                # Now perform the actual entry logic
                if DEMO_LIVE or TESTNET_LIVE:
                    try:
                        # demo at 12%
                        if DEMO_LIVE:
                            try:
                                bal_d = get_demo_usdt_balance()
                                max_not_d = bal_d * STAKE_PCT * LEVERAGE
                                max_not_d = min(max_not_d, max(8000, bal_d * 0.5 * LEVERAGE))
                                max_qty_d = max_not_d / prices[s] if prices[s] else qty
                                dq = min(qty, max_qty_d)
                                # market lot size
                                try:
                                    filt = get_symbol_filters(s)
                                    mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
                                    if dq > mmax: dq = mmax
                                except: pass
                                demo_qty = dq
                                demo_notional = dq * prices[s]
                            except: pass
                        # testnet at <20% (10%) as requested
                        if TESTNET_LIVE:
                            try:
                                bal_t = get_testnet_usdt_balance()
                                max_not_t = bal_t * STAKE_PCT_TESTNET * LEVERAGE
                                max_qty_t = max_not_t / prices[s] if prices[s] else qty
                                tq = min(qty, max_qty_t)
                                try:
                                    filt = get_symbol_filters(s)
                                    mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
                                    if tq > mmax: tq = mmax
                                except: pass
                                testnet_qty = tq
                                testnet_notional = tq * prices[s]
                            except: pass
                        # paper follows demo (20%) for display, live testnet will be placed with its own smaller qty
                        actual_qty = demo_qty if DEMO_LIVE else testnet_qty
                        actual_notional = demo_notional if DEMO_LIVE else testnet_notional
                    except Exception:
                        pass
                try:
                    from demo_trader import round_qty as _rq
                    # round both qtys
                    if DEMO_LIVE:
                        demo_qty = _rq(s, demo_qty)
                    if TESTNET_LIVE:
                        # testnet qty also rounded
                        testnet_qty = _rq(s, testnet_qty)
                    # paper uses demo qty (20%)
                    qty = demo_qty if DEMO_LIVE else testnet_qty
                    actual_qty = qty
                    actual_notional = demo_notional if DEMO_LIVE else testnet_notional
                    # if rounding changed qty, update notional
                    if DEMO_LIVE:
                        demo_notional = demo_qty * prices[s]
                        actual_notional = demo_notional
                        actual_qty = demo_qty
                except Exception:
                    pass
                tp_p = prices[s] * (1 - WIN_PCT if d == 'short' else 1 + WIN_PCT)
                sl_p = prices[s] * (1 - LOSS_PCT if d == 'short' else 1 + LOSS_PCT)
                # REGISTRY: block qty-0 phantom legs
                if actual_qty is not None and float(actual_qty) <= 1e-9:
                    print(f"  [{ts}] SKIP {s}: qty 0 after rounding â€” phantom")
                    continue
                state['open_positions'][s] = {'candidate_id': _pos_candidate_id, 'model_version': _pos_model_version, 'threshold_at_entry': _pos_threshold, 
                    'symbol': s, 'direction': d,
                    'entry_price': prices[s], 'quantity': actual_qty,
                    'notional': actual_notional, 'age': 0,
                    'tp_price': tp_p, 'sl_price': sl_p,
                    'entry_time': datetime.utcnow().isoformat(),
                    'entry_prob': entry_prob,
                    'entry_regime': state.get('regime', 'UNKNOWN'),
                    # Intrabar scanning starts at the newest CLOSED bar at entry;
                    # without this seed the scanner walks the whole buffer and
                    # fires on barriers that predate the trade.
                    'bars_scanned_ct': int((state.get('price_history', {}).get(s) or [{}])[-1].get('close_time') or 0),
                    'mfe': 0.0, 'mae': 0.0,
                    'barrier_source': 'tick',
                }
                print(f"  [{ts}] OPENED {s}: {d.upper()} @ ${prices[s]:,.2f} | "
                       f"stake ${pos_val:,.2f} (margin ${state['capital']*_risk_stake:,.2f} x {eff_lev:g}x) "
                       f"| TP ${tp_p:,.2f} SL ${sl_p:,.2f} | TIMEOUT bar {H}")
                trade_open = {
                    'symbol': s,
                    'entry_price': prices[s],
                    'direction': d,
                    'tp_price': tp_p,
                    'sl_price': sl_p,
                    'quantity': qty,
                }
                notify_trade_open(trade_open, state, bot='alpha2')
                save_state(state, full=True)
                try: log_event("alpha2", "trade_open", {"symbol": s, "direction": d, "entry": round(prices[s],2), "notional": round(actual_notional,2), "tp": round(tp_p,2), "sl": round(sl_p,2)})
                except Exception: pass
                if DEMO_LIVE or TESTNET_LIVE:
                    try:
                        side = 'BUY' if d == 'long' else 'SELL'
                        # Use MARKET order for entry to match paper fill assumption.
                        # NOTE: no server-side bracket TP/SL â€” exits are enforced
                        # solely by this runner's barrier poll. Dual-exit (local +
                        # exchange algos) caused paper/demo divergence when an
                        # algo fired between polls while paper stayed open.
                        order, err = place_market_order(s, side, qty)
                        if order:
                            print(f"  ðŸ“¡ LIVE open {s}: {side} {qty:.6f} @ market -> {order.get('orderId')} {order.get('status')}")
                            _notify(f"ðŸ“¡ Live open {s}: {side} {qty:.6f} @ market")
                            try:
                                if _live_reg is not None:
                                    _live_reg.register(s, BOT_ID.lower())
                            except Exception:
                                pass
                        elif err:
                            print(f"  âš ï¸ LIVE open {s} failed: {err}")
                            _notify(f"âš ï¸ Live open {s} failed: {err}")
                        else:
                            print(f"  âš ï¸ LIVE open {s}: no order and no error (unknown)")
                    except Exception as e:
                        print(f"  âš ï¸ LIVE open {s} exception: {e}")
                        _notify(f"âš ï¸ Live open {s} exception: {e}")

    # Update effective equity (capital + unrealized) like Alpha 1
    eff = get_effective_equity(state, prices)
    state['effective_equity'] = eff
    state['peak_equity'] = max(state.get('peak_equity', eff), eff)
    _track_best_worst(state, eff)

    log_equity(state)
    if check_daily_summary(state):
        print(f"  [{ts}] DAILY SUMMARY SENT")
        notify_daily_summary(state, bot='alpha2')
        try: log_event("alpha2", "daily_summary", {"equity": round(state['equity'],2), "trades": state['total_trades'], "wr": round(wr,1)})
        except Exception: pass
    return state


def _signed_get(path, params=''):
    import hmac, hashlib
    from binance_config import ACTIVE_API_KEY, ACTIVE_API_SECRET, server_timestamp_testnet
    ts = server_timestamp_testnet()
    q = f"timestamp={ts}&recvWindow=50000"
    if params:
        q += "&" + params
    sig = hmac.new(ACTIVE_API_SECRET.encode(), q.encode(), hashlib.sha256).hexdigest()
    r = _HTTP.get(f"{BINANCE_FAPI_BASE}{path}", params=f"{q}&signature={sig}",
                     headers={'X-MBX-APIKEY': ACTIVE_API_KEY}, timeout=10)
    return (r.json() if r.status_code == 200 else None)


def reconcile_on_startup(state):
    """Boot-time paper/demo reconciliation.

    The paper ledger is the strategy source of truth; the demo-fapi hedge must
    mirror it. After any crash/kill they can drift, so on every boot:
      1. Cancel ALL resting algo orders on managed assets (exits are enforced
         by this runner's poll only).
      2. Paper leg with NO demo position  -> close paper at market, booking
         realized PnL with reason RECONCILE.
      3. Demo position with NO paper leg -> reduce-only market close (orphan).
    Never raises: a failed reconcile logs and continues (boot must survive).
    """
    if not (DEMO_LIVE or TESTNET_LIVE):
        return
    ts = datetime.utcnow().strftime('%H:%M:%S')
    try:
        # SHARED ACCOUNT: never cancel orders, never close, never open â€” only
        # detect drift vs this bot's paper ledger and alert so the human decides.
        if SHARED_ACCOUNT:
            pos = _signed_get('/fapi/v2/positionRisk')
            if pos is None:
                print(f"  [{ts}] RECONCILE (shared): positionRisk unavailable â€” alert skip")
                return
            live = {p['symbol'] for p in pos
                     if abs(float(p.get('positionAmt', 0))) > 0 and p['symbol'] in ASSETS}
            paper = set((state.get('open_positions') or {}).keys())
            orphans = sorted(live - paper)
            missing = sorted(paper - live)
            if orphans:
                print(f"  [{ts}] RECONCILE (shared): {len(orphans)} live position(s) "
                      f"with no alpha2 paper leg â€” {', '.join(orphans)} (ALERT ONLY, no close)")
                _notify("âš ï¸ <b>SHARED-ACCT drift</b>: live position(s) with no alpha2 "
                        f"paper leg: {', '.join(orphans)} â€” NOT auto-closed")
                try: log_event("alpha2", "shared_acct_orphan_alert", {"symbols": orphans})
                except Exception: pass
            if missing:
                print(f"  [{ts}] RECONCILE (shared): {len(missing)} paper position(s) "
                      f"with no live leg â€” {', '.join(missing)} (ALERT ONLY)")
            # REGISTRY phantom cleanup: drop paper legs that are qty-0 or owned elsewhere
            try:
                if _live_reg is not None:
                    for s in list(missing):
                        p = state.get('open_positions', {}).get(s) or {}
                        qty0=False
                        try: qty0=float(p.get('quantity',0) or 0) <= 1e-9
                        except Exception: qty0=False
                        other=_live_reg.get_owner(s)
                        if qty0 or (other and other.lower()!=globals().get('BOT_ID','').lower()):
                            print(f"  [{ts}] RECONCILE (shared): {s} phantom (qty0={qty0} owner={other}) â€” dropping paper")
                            state['open_positions'].pop(s, None)
            except Exception:
                pass
            save_state(state)
            return

        # 1) cancel resting algo orders for managed assets
        try:
            from demo_trader import cancel_algo_orders
            for s in ASSETS:
                try:
                    cancel_algo_orders(s)
                except Exception:
                    pass
        except Exception:
            pass

        pos = _signed_get('/fapi/v2/positionRisk')
        if pos is None:
            # NEVER treat an API failure as "demo flat" â€” that would close
            # every paper leg against a hedge that still exists.
            print(f"  [{ts}] RECONCILE skipped: positionRisk unavailable")
            return
        demo = {p['symbol']: p for p in pos if abs(float(p.get('positionAmt', 0))) > 0 and p['symbol'] in ASSETS}
        # Testnet leg: fetch separately (was undefined `testnet` -> NameError killed reconcile)
        testnet = {}
        if TESTNET_LIVE:
            try:
                from demo_trader import get_testnet_position
                for s in ASSETS:
                    try:
                        amt = float(get_testnet_position_checked(s) or 0.0)
                    except Exception:
                        amt = 0.0
                    if abs(amt) > 0:
                        testnet[s] = {'positionAmt': str(amt)}
            except Exception:
                testnet = {}
        # Only reconcile our own universe â€” never touch the other Alpha's wallet (shared account)
        from demo_trader import place_market_order, round_qty as _rq

        # 2) paper is source of truth â€” live must follow paper (user: "align binance testnet to dashboard not the other way round")
        # For each paper position, ensure demo/testnet have the same live position
        for s in list(state.get('open_positions', {}).keys()):
            p = state['open_positions'][s]
            demo_amt = float(demo[s]['positionAmt']) if s in demo else 0.0
            tn_amt = float(testnet[s]['positionAmt']) if s in testnet else 0.0
            paper_dir = p.get('direction', 'long')
            paper_qty = float(p.get('quantity', 0.0))
            has_demo = abs(demo_amt) > 0
            has_testnet = abs(tn_amt) > 0
            need_demo = DEMO_LIVE and (not has_demo or ('long' if demo_amt>0 else 'short') != paper_dir)
            need_testnet = TESTNET_LIVE and (not has_testnet or ('long' if tn_amt>0 else 'short') != paper_dir)
            if not need_demo and not need_testnet:
                continue  # already identical
            # need to place live order(s) to make live follow paper
            try:
                # if live has opposite direction, first flatten it
                if has_demo and ('long' if demo_amt>0 else 'short') != paper_dir:
                    print(f"  [{ts}] RECONCILE {s}: demo live {('long' if demo_amt>0 else 'short')} vs paper {paper_dir} -> flatten demo then re-open")
                    _close_live_position(s)
                    has_demo = False
                if has_testnet and ('long' if tn_amt>0 else 'short') != paper_dir:
                    print(f"  [{ts}] RECONCILE {s}: testnet live {('long' if tn_amt>0 else 'short')} vs paper {paper_dir} -> flatten")
                    _close_live_position(s)
                    has_testnet = False
                # now place missing live leg(s) to match paper
                side = 'BUY' if paper_dir == 'long' else 'SELL'
                qty = paper_qty
                # use live-capped qty for the order (paper qty is already capped, but ensure it respects marketMax)
                if need_demo or need_testnet:
                    _, d_err, _, t_err = _place_live_market(s, side, qty)
                    if d_err is None or t_err is None:
                        print(f"  [{ts}] RECONCILE {s}: live now follows paper {paper_dir} qty {qty}")
                    else:
                        print(f"  [{ts}] RECONCILE {s}: live follow paper FAILED demo {d_err} testnet {t_err} â€” will retry next cycle")
                continue
            except Exception as e:
                print(f"  [{ts}] RECONCILE {s} paper->live failed: {e}")
                continue

        # 3) live position with no paper leg -> orphan sweep (demo + testnet)
        live_union = set(list(demo.keys()) + list(testnet.keys()))
        for s in sorted(live_union):
            if s in state.get('open_positions', {}):
                continue
            # prefer demo amt for reporting but _close_live_position handles both venues
            _, d_err, _, t_err = _close_live_position(s)
            if d_err is None or t_err is None:
                print(f"  [{ts}] RECONCILE {s}: orphan live leg swept (demo+testnet) reduce-only")
                _notify(f"ðŸ§¹ <b>RECONCILE {s}</b>: orphan live position closed")
                try: log_event("alpha2", "reconcile_orphan_sweep", {"symbol": s})
                except Exception: pass
            else:
                print(f"  [{ts}] RECONCILE {s}: orphan sweep FAILED (demo {d_err} | testnet {t_err})")
                # suppress spam if one venue succeeded

        save_state(state, full=True)
    except Exception as e:
        print(f"  [{ts}] RECONCILE skipped: {e}")


def reconcile_orphans_periodic(state):
    if SHARED_ACCOUNT:
        try:
            pos = _signed_get('/fapi/v2/positionRisk')
            if pos is None:
                return
            paper = set((state.get('open_positions') or {}).keys())
            others = sorted({p['symbol'] for p in pos
                             if abs(float(p.get('positionAmt', 0))) > 0
                             and p['symbol'] in ASSETS} - paper)
            if others:
                print(f"  [{datetime.utcnow().strftime('%H:%M:%S')}] PERIODIC (shared): "
                      f"{', '.join(others)} held by another bot â€” ALERT ONLY, no close")
        except Exception:
            pass
        return
    """Lightweight periodic sweep: close any live leg with no paper counterpart.

    Called from the main loop (not only at boot) so a missed exit close can
    never leave a live position stranded. Only closes orphans â€” never opens.
    Dashboard is notified mandatorily on every sweep outcome.
    """
    if not (DEMO_LIVE or TESTNET_LIVE):
        return
    ts = datetime.utcnow().strftime('%H:%M:%S')
    try:
        pos = _signed_get('/fapi/v2/positionRisk')
        if pos is None:
            return
        demo = {p['symbol'] for p in pos if abs(float(p.get('positionAmt', 0))) > 0 and p['symbol'] in ASSETS}
        live = set(demo)
        if TESTNET_LIVE:
            try:
                from demo_trader import get_testnet_position
                for s in ASSETS:
                    try:
                        if abs(float(get_testnet_position_checked(s) or 0.0)) > 0:
                            live.add(s)
                    except Exception:
                        pass
            except Exception:
                pass
        for s in sorted(live):
            if s in state.get('open_positions', {}):
                continue
            _, d_err, _, t_err = _close_live_position(s)
            if d_err and t_err:
                print(f"  [{ts}] PERIODIC SWEEP {s}: FAILED (demo {d_err} | testnet {t_err})")
                _notify(f"âš ï¸ <b>SWEEP {s} failed</b>: demo {d_err} | testnet {t_err} â€” will retry")
            elif d_err or t_err:
                print(f"  [{ts}] PERIODIC SWEEP {s}: partial (demo {d_err or 'OK'} | testnet {t_err or 'OK'})")
                _notify(f"ðŸ§¹ <b>SWEEP {s}</b>: partial close (demo {d_err or 'OK'} | testnet {t_err or 'OK'})")
            else:
                print(f"  [{ts}] PERIODIC SWEEP {s}: orphan live leg closed")
                _notify(f"ðŸ§¹ <b>SWEEP {s}</b>: orphan live position closed (no paper leg)")
                try: log_event("alpha2", "periodic_orphan_sweep", {"symbol": s})
                except Exception: pass
    except Exception as e:
        print(f"  [{ts}] PERIODIC SWEEP skipped: {e}")


def main():
    ap = argparse.ArgumentParser(description='Alpha 2 Dry Mode Runner')
    ap.add_argument('--once', action='store_true', help='Single cycle')
    ap.add_argument('--status', action='store_true', help='Show status')
    ap.add_argument('--interval', type=int, default=INTERVAL, help='Poll seconds')
    ap.add_argument('--seed', type=int, default=None,
                    help='RNG seed (default: OS entropy; fixed seed reproduces a run)')

    ap.add_argument('--stake', type=float, default=STAKE_PCT,
                    help='Margin fraction of equity per trade')
    ap.add_argument('--leverage', type=float, default=LEVERAGE,
                    help='Leverage multiplier on margin')
    ap.add_argument('--kill', action='store_true',
                    help='Set kill flag (running daemon flattens all positions + goes COOL) then exit')
    ap.add_argument('--disarm', action='store_true',
                    help='Clear kill switch and re-enable trading then exit')
    args = ap.parse_args()

    # Kill switch CLI (human-in-the-loop). The running daemon picks up the flag.
    if args.kill:
        KILL_FILE.touch()
        print("Kill flag set. The running Alpha 2 daemon will flatten all open positions "
              "and enter COOL (no new entries). Disarm via dashboard.")
        return
    if args.disarm:
        if KILL_FILE.exists():
            KILL_FILE.unlink()
        s = load_state(args.stake, args.leverage)
        disarm_kill_switch(s)
        save_state(s)
        print("Kill switch disarmed. Trading re-enabled.")
        return

    print(f"  RNG seed:  {args.seed if args.seed is not None else 'OS-entropy (non-repeating)'}")

    if args.status:
        s = load_state(args.stake, args.leverage)
        wr = 100*s['total_wins']/s['total_trades'] if s['total_trades'] else 0.0
        print(f"Alpha2 DRY (SIM) stake={args.stake*100:g}% x {args.leverage:g}x | equity ${s['equity']:,.2f} | "
              f"trades {s['total_trades']} ({s['total_wins']}W/{s['total_losses']}L, WR {wr:.1f}%) | "
              f"open {list(s['open_positions'].keys())} | cooldown {s['cooldown_remaining']} | trading {'ON' if s.get('trading_enabled', True) else 'PAUSED'}")
        return

    state = load_state(args.stake, args.leverage)
    # Source real equity from exchange when live (for correct position sizing)
    # DISABLED for paper run with fixed capital; to enable real balance sourcing, uncomment below
    # if USE_LIVE:
    #     try:
    #         from demo_trader import get_balance
    #         bal = get_balance()
    #         if bal is not None:
    #             state['capital'] = bal
    #             state['equity'] = bal
    #             print(f"  Live equity sourced from exchange: ${bal:,.2f}")
    #     except Exception as e:
    #         print(f"  WARNING: Could not fetch live balance for sizing: {e}")
    if state.get('kill_armed', False):
        print("  âš ï¸  KILL SWITCH ARMED â€” runner is COOL (no new entries). Disarm via dashboard.")
    # Load meta-labeler
    meta_model, meta_threshold, meta_features = load_meta_labeler()
    # ALPHA2-E001: 11_11 production spec t=0.61 wins over the artifact-stored 0.59.
    meta_threshold = META_THRESHOLD
    if meta_model:
        print(f"  Meta-labeler: LOADED (threshold={meta_threshold:.2f} ALPHA2-E001 override, features={len(meta_features) if meta_features else '?'})")
    else:
        print(f"  Meta-labeler: NOT LOADED (running without filter)")
    # Set demo leverage (per-symbol overrides applied where the exchange rejects --leverage)
    print(f"  DEMO_LIVE={DEMO_LIVE} BASE={BINANCE_FAPI_BASE if DEMO_LIVE else 'N/A'} USE_LIVE={USE_LIVE}")
    if _DEMO_IMPORT_ERR:
        print(f"  DEMO import failed: {_DEMO_IMPORT_ERR[:800]}")
    if DEMO_LIVE:
        # idempotent leverage: fetch once, skip symbols already at target (cuts 38-call burst)
        _cur_lev = {}
        try:
            _pos = _signed_get('/fapi/v2/positionRisk')
            if isinstance(_pos, list):
                for _p in _pos:
                    try:
                        if _p.get('symbol') in ASSETS:
                            _cur_lev[_p['symbol']] = int(float(_p.get('leverage', 0) or 0))
                    except Exception:
                        pass
        except Exception:
            pass
        for _sym in leverage_targets(ASSETS):
            _lev = LEV_OVERRIDE.get(_sym, args.leverage)
            if _cur_lev.get(_sym) == int(_lev):
                print(f"  Set leverage {_sym} {_lev:g}x -> SKIP already {_lev:g}x")
                continue
            res, err = set_leverage(_sym, _lev)
            if err:
                print(f"  Set leverage {_sym} {_lev:g}x -> FAILED {err}")
            else:
                print(f"  Set leverage {_sym} {_lev:g}x -> OK {res}")
            try: __import__('time').sleep(0.25)
            except Exception: pass
    # Paper/demo reconciliation BEFORE trading (cancels stale algos, closes
    # paper legs whose demo hedge vanished, sweeps demo orphans).
    reconcile_on_startup(state)
    stake = state['capital'] * args.stake * args.leverage
    print("=" * 60)
    print("  ALPHA 2 DRY MODE RUNNER - TRIPLE-BARRIER (TP/SL/TIMEOUT)")
    print("=" * 60)
    print(f"  Assets:   {' + '.join([s.replace('USDT','') for s in ASSETS])} (60s polls, {len(ASSETS)} assets)")
    print(f"  Group:    {ALPHA2_GROUP}")
    print(f"  Engine:   momentum-K{K} direction, H={H} hold, CB {MAX_CONSEC}/{COOLDOWN}")
    print(f"  Exits:    TP {WIN_PCT*100:g}% / SL {abs(LOSS_PCT)*100:g}% market | TIMEOUT at bar {H} (market price)")
    print(f"  Capital:  ${CAP:,.0f} USDT (synthetic)")
    print(f"  Staking:  {args.stake*100:g}% margin (${state['capital']*args.stake:,.2f}) x {args.leverage:g}x = ${stake:,.2f}/trade (compounding)")
    print(f"  Interval: {args.interval}s")
    from binance_config import BINANCE_API_BASE, USE_TESTNET
    print(f"  Binance:  {'TESTNET' if USE_TESTNET else 'MAINNET'} ({BINANCE_API_BASE})")
    print("=" * 60)
    sys.stdout.flush()

    running = True

    def handler(sig, frame):
        nonlocal running
        if FLATTEN_ON_SHUTDOWN:
            try:
                _flatten_positions(state)  # close positions, do NOT arm kill switch
                save_state(state, full=True)
            except Exception:
                pass
        print("\n  Shutting down...")
        running = False
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)

    cycle = 0
    while running:
        cycle += 1
        try:
            state = run_cycle(state, meta_model, meta_threshold, meta_features)
            save_state(state, full=(cycle % 6 == 0))
            if cycle % 60 == 0:
                reconcile_orphans_periodic(state)
            if args.once:
                print("  Single cycle done.")
                break
            time.sleep(args.interval)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"  ERROR cycle {cycle}: {e}")
            time.sleep(30)
    save_state(state, full=True)
    print(f"  Stopped. Equity: ${state['equity']:,.2f} | Trades: {state['total_trades']}")


if __name__ == '__main__':
    main()


