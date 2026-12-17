#!/usr/bin/env python3
"""ALPHA 5 DRY MODE RUNNER - triple-barrier paper (testnet spot, 5m cadence).

Engine: Alpha 3 clone (ALPHA5-E001) â€” 54 assets (ALPHA5_ASSETS = ALPHA3_ASSETS),
momentum-K60 direction, TP +8% / SL -4% market barriers every poll.
Vertical barrier H=2500 bars (~41.7h) — a non-resolving position times out.
Circuit breaker 3 losses -> 50-bar cooldown. Staking: 12% margin x 20x lev (compounding)
on a 10 USDT synthetic base. Meta-labeler threshold t=0.61. Telegram bot is
the main remote control (state -> alpha5_state.json, commands <- alpha5_cmd.json).

Paper-only (ALPHA5-E001): DEMO_LIVE and TESTNET_LIVE are forced False below so
Alpha 5 never places live orders on the shared account (no orphan-sweep wars
with Alpha 3 / Alpha 4). Exits always resolve in paper.

Credibility: real-market resolution only â€” no synthetic flip.
Exchange: testnet spot (testnet.binance.vision/api/v3) when BINANCE_USE_TESTNET=true.
"""

import sys, os, json, csv, time, signal, argparse, tempfile
import warnings
# OPS (2026-10-04): suppress the sklearn `parallel.delayed` UserWarning. Same
# flood as unified_runner.py â€” raised by sklearn/utils/parallel.py:144, no call
# site in our code, cosmetic, emitted per-prediction (it produced multi-GB stderr
# logs). Scoped by message+module so real UserWarnings still surface.
warnings.filterwarnings(
    'ignore',
    message=r'.*`sklearn\.utils\.parallel\.delayed` should be used with.*',
    category=UserWarning,
    module=r'sklearn\.utils\.parallel',
)
warnings.filterwarnings('ignore', category=DeprecationWarning)
# OPS: silence DeprecationWarning (datetime.utcnow etc). Unfiltered, these flood
# stderr at ~1.4GB and starve worker threads (MemoryError). Warnings-only, no
# behaviour change. Full utcnow->now(timezone.utc) migration is a separate,
# schema-affecting change â€” do it in a restart window, not here.
warnings.filterwarnings('ignore', category=DeprecationWarning)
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

_LOCK = _ensure_single_instance('alpha5_dry_runner')
# Deploy guard only: the test suite imports this module with live processes
# running (mutex held). 'pytest' is never imported by production runners.
if _LOCK is None and 'pytest' not in sys.modules:
    print("ERROR: another alpha5_dry_runner instance is already running â€” refusing to start a duplicate.")
    sys.exit(0)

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
    # BAN-SAFE (2026-09-28): bots must read the FUTURES tape. alpha5 was pinned
    # to the testnet tape, which has no writer since the spot feeds were retired
    # â€” so every symbol fell through to HTTP: 75 klines + 75 bookTicker per 10s
    # cycle = ~900 req/min from this bot alone, which re-banned the IP within
    # 3 minutes.
    #
    # BUG FIX (2026-10-06): the tape choice was gated on the LIVE gate
    # (TRADING_MODE=live AND BINANCE_USE_LIVE). That inverts the protection -
    # a NON-live alpha5 read price_tape/testnet, which has had no writer since
    # 2026-09-26, so it logged "No OHLCV data, skip" every cycle AND then
    # flooded the HTTP fallback, which is precisely the -1003 cause above. It
    # also meant alpha5 produced ZERO trades while alpha9 (which always reads
    # 'futures', line ~1973) traded normally from the same feed.
    #
    # 'futures' is the ONLY tape with a live writer (pricefeed fapi, 20s), so it
    # is correct for every venue. Venue only decides ORDER placement, never
    # which market data to read.
    _tape.TAPE_DIR = _tape.DATA_DIR / 'price_tape' / 'futures'
except Exception:
    _tape = None
try:
    from scripts.regime import record as record_regime  # shared classifier
except Exception:
    record_regime = None
TAPE_MAX_AGE = 30  # seconds; older tape -> HTTP fallback
# HTTP-FALLBACK CIRCUIT BREAKER (2026-09-28): if the shared tape goes stale,
# the per-symbol HTTP fallback fires for the whole universe every cycle and
# re-trips the -1003 ban. After _FB_FAIL_MAX consecutive failures, disable the
# fallback entirely for _FB_COOLDOWN_S so the bot degrades to "no price, skip"
# instead of flooding the API.
_FB_FAIL_MAX = 3
_FB_COOLDOWN_S = 300
_fb_state = {'fails': 0, 'open_until': 0.0}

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

# ALPHA5-E003 (operator 2026-09-25): Alpha 5 is now a LIVE bot on the shared
# account. The paper-only override is replaced by the standard shared-account
# contract: alert-only reconcile (never sweep a sibling's leg), a real halt gate,
# and a cross-bot symbol claim lock. Live follows the environment, matching
# alpha1/2/4, and refuses to trade without credentials.
from binance_config import USE_LIVE as _USE_LIVE_A5
_ALPHA5_TRADING_LIVE = os.getenv("TRADING_MODE", "testnet").lower() == "live"
_ALPHA5_DEMO_LIVE = bool(_USE_LIVE_A5 and _ALPHA5_TRADING_LIVE)
if _ALPHA5_DEMO_LIVE:
    try:
        from demo_trader import has_live_credentials as _a5_creds
        if not _a5_creds():
            _ALPHA5_DEMO_LIVE = False
    except Exception:
        pass

DEMO_LIVE = _ALPHA5_DEMO_LIVE
TESTNET_LIVE = False

# The order/leverage import block above runs against the OLD DEMO_LIVE value, so
# when live is enabled here the clients are still None. Re-import after the flag
# is final (mirrors alpha1). Without this, main() dies with
# TypeError: 'NoneType' object is not callable on set_leverage.
if DEMO_LIVE and place_market_order is None:
    try:
        from demo_trader import (place_market_order, place_limit_order,
                                 set_leverage_all, set_leverage)
    except Exception as e:
        import traceback as _tb
        _DEMO_IMPORT_ERR = f"{e}\n{_tb.format_exc()}"
        DEMO_LIVE = False

BOT_ID = 'ALPHA5'
STRATEGY_ID = 'ALPHA5'
CONFIG_EPOCH = 'ALPHA5-E003'


def _notify(text):
    try:
        send_message(text, bot='alpha5')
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
    # OWNER DIRECTIVE 2026-09-28: "never close or time out trades you did not
    # open." Defence in depth at the single choke point every live close goes
    # through: only this bot's own paper legs (or its own in-flight closes).
    try:
        if symbol in _protected_symbols():
            return (None, None, None, 'REFUSED: %s is PROTECTED â€” never close '
                                       'what you did not open' % symbol)
    except Exception:
        pass
    try:
        if symbol not in _OWNED_LEGS['syms']:
            return (None, None, None, 'REFUSED: no local paper leg for %s '
                                       '(never close what you did not open)' % symbol)
    except Exception:
        pass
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
                if amt is None:
                    # READ-FAIL (ban/API down): positionRisk unavailable. Do NOT
                    # treat as flat (that would book a phantom close) and do NOT
                    # crash on abs(None) â€” report cleanly so the caller queues a
                    # retry instead of dropping the live leg.
                    last_err = "positionRisk unavailable (read failed)"
                    break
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
                if amt is None:
                    # READ-FAIL: see demo leg above â€” never treat as flat.
                    last_err = "positionRisk unavailable (read failed)"
                    break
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
               "ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat()}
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
    print(f"  tune saved (alpha5): threshold={t} reason={payload['reason'][:80]}")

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
        print(f"  tune active (alpha5): threshold={_tune_cache['threshold']}")
    v = _tune_cache["threshold"]
    return v if v is not None else default


_CLAIM_TTL = 180
_LIVE_FLAG = 'live_trading_enabled'


def _claims_file():
    return DATA_DIR / 'live_entry_claims.json'


def _claim_symbol(symbol, bot, ttl=_CLAIM_TTL):
    """Shared-account entry lock: one live bot per symbol at a time.

    LOCK-E001: writes BOTH 'ts' and 'time' and reads either, so claims taken by
    alpha1/2/4 interlock with alphax (which originally used a different key).
    """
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
    """Roll our own claims forward each cycle for symbols we still hold."""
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

    A deposit/withdrawal moves equity with no trade P&L behind it, so it
    re-seeds the session baseline rather than reading as profit or drawdown.
    """
    if eq is None:
        eq = _live_eq()
    if eq is None or eq <= 0:
        return None
    wm = int(state.get('live_transfer_watermark_ms') or 0)
    if wm <= 0:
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
            newest = max(int(x['ts']) for x in recent)
            total = sum(float(x['amount']) for x in recent)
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
    """Halt live entries when ACCOUNT equity falls >= LIVE_DD_HALT_PCT below the
    session baseline. Uses total equity, not available margin."""
    if not DEMO_LIVE:
        return False
    eq = _live_eq()
    if eq is None or eq <= 0:
        return False
    live_baseline_sync(state, eq)
    start = state.get('live_session_start')
    if start is None or float(start) <= 0:
        state['live_session_start'] = eq
        return False
    start = float(start)
    if (eq / start - 1.0) <= -abs(LIVE_DD_HALT_PCT):
        if state.get(_LIVE_FLAG, True):
            state[_LIVE_FLAG] = False
            ts = datetime.now(timezone.utc).replace(tzinfo=None).strftime('%H:%M:%S')
            print(f"  [{ts}] LIVE DD HALT: equity ${eq:,.2f} from ${start:,.2f} "
                  f"({(eq/start-1)*100:+.1f}%) - live entries halted")
            _notify(f"LIVE DD HALT - {BOT_ID} live entries halted. Re-arm with go_live.")
        return True
    return False


def arm_live(state):
    """Re-arm live entries and re-seed the session from current account equity."""
    state[_LIVE_FLAG] = True
    eq = _live_eq()
    if eq is not None:
        state['live_session_start'] = eq
        state['live_peak_equity'] = max(float(state.get('live_peak_equity') or 0), eq)
    return state


_alloc_cache = {'ts': 0, 'targets': None}
_pf_cache = {'ts': 0, 'veto': False, 'reason': ''}


def _time_filter_blocked():
    """True when the time-of-day entry filter blocks new entries now (UTC).

    Reads dry_data/time_filter.json per call so the operator can flip it
    live without restart: {"enabled": bool, "blocked_hours_utc": [h]}.
    Missing/corrupt file = filter OFF (fail-open; never silently halt).
    """
    try:
        cfg = json.loads((DATA_DIR / 'time_filter.json').read_text())
    except Exception:
        return False
    try:
        # MASTER HALT SWITCH: the time filter is an entry throttle; bypassed
        # entirely when halts are disabled (2026-09-29).
        from scripts.halt_control import halts_enabled as _halts_on_tf
        if not _halts_on_tf():
            return False
    except Exception:
        pass
    try:
        if not cfg.get('enabled', False):
            return False
        hrs = cfg.get('blocked_hours_utc') or []
        return datetime.now(timezone.utc).hour in set(int(h) for h in hrs)
    except Exception:
        return False


def _allocation_slots(bot):
    """Kelly slot cap for this bot from portfolio_targets.json (Edge 3).

    Cached 60s so the allocator's daily recompute (and a manual edit) takes
    effect without restart. Returns None = no constraint. Missing/disabled/
    corrupt file = fail-open (trade normally).
    """
    try:
        now = time.time()
        if now - _alloc_cache['ts'] > 60:
            cfg = json.loads((DATA_DIR / 'portfolio_targets.json').read_text())
            _alloc_cache.update(ts=now, targets=cfg)
        cfg = _alloc_cache.get('targets') or {}
        if not cfg.get('enforce_alloc_caps', False):
            return None
        slots = ((cfg.get('targets') or {}).get(bot) or {}).get('slots')
        return int(slots) if slots else None
    except Exception:
        return None


def _portfolio_gate():
    """Fund-level veto from portfolio_state.json + kill flag (Edge 6).

    Returns (vetoed, reason). Cached 60s. Kill flag present and active =>
    veto everything (fail-closed). Missing/disabled/corrupt state => no veto
    (fail-open). Never touches the network.
    """
    try:
        try:
            # MASTER HALT SWITCH (2026-09-29, "COMPLETELY REMOVE HALTING"):
            # bypass all portfolio vetoes (kill flag, gross cap, concentration).
            from scripts.halt_control import halts_enabled as _halts_on
            if not _halts_on():
                _pf_cache.update(ts=time.time(), veto=False, reason='')
                return False, ''
        except Exception:
            pass
        try:
            _k = json.loads((DATA_DIR / 'portfolio_kill.flag').read_text())
            if isinstance(_k, dict) and _k.get('active', True):
                return True, 'KILL active'
        except Exception:
            pass
        now = time.time()
        if now - _pf_cache['ts'] > 60:
            veto, reason = False, ''
            try:
                _st = json.loads((DATA_DIR / 'portfolio_state.json').read_text())
                if _st.get('enforce', True):
                    _eq = float(_st.get('equity', 0) or 0)
                    # OWNERSHIP SPLIT (2026-09-29): the entry cap applies to
                    # BOT-OWNED notional only. An unowned foreign leg (XRPUSDT)
                    # once held 100% of fund gross and vetoed every entry in the
                    # fleet via 'gross cap' even though no bot opened it and we
                    # are forbidden from touching it. Fall back to account-wide
                    # `gross` only if the field is absent (older state file).
                    _gr = float(_st.get('gross_owned', _st.get('gross', 0)) or 0)
                    if _eq > 0 and _gr > float(_st.get('max_gross_mult', 3.0)) * _eq:
                        veto, reason = True, 'gross cap (owned)'
                    _shr = float(_st.get('max_symbol_share_owned',
                                         _st.get('max_symbol_share', 0)) or 0)
                    if not veto and _shr > float(_st.get('max_symbol_cap', 0.5)):
                        veto, reason = True, 'concentration cap'
            except Exception:
                veto, reason = False, ''
            _pf_cache.update(ts=now, veto=veto, reason=reason)
        return _pf_cache['veto'], _pf_cache['reason']
    except Exception:
        return False, ''


def _sibling_holds(s, bot):
    """Name of the sibling live bot whose state file shows s open, else None.

    Same-disk check: covers the whole holding period (claims only cover the
    flight window between decision and the owner's state save). A paper-only
    sibling must NOT count â€” only defer when the registry confirms that
    sibling owns the live position. Otherwise a paper leg masks a genuinely
    unmanaged live leg and suppresses the STRANGER alarm.
    """
    import json as _json
    for _ob, _sf in (('alpha7', 'alpha7_state.json'),
                     ('alpha8', 'alpha8_state.json'),
                     ('alpha5', 'alpha5_state.json')):
        if _ob == bot:
            continue
        try:
            _st = _json.loads((DATA_DIR / _sf).read_text())
        except Exception:
            continue
        if s in _st.get('open_positions', {}):
            try:
                _lr = globals().get('_live_reg')
                if _lr is not None and _lr.is_owner(s, _ob):
                    return _ob
            except Exception:
                return _ob
    return None


def live_entry_allowed(state, symbol):
    """Live-only entry gate. Returns (ok, reason)."""
    if symbol in state.get('open_positions', {}):
        return False, f"ONEPOS-SKIP {symbol}: already open - no pyramiding"
    # SHARED BOOK: a sibling live bot already holds this symbol (net-position
    # account â€” one symbol, one position). Defer rather than double-enter.
    _sib = _sibling_holds(symbol, BOT_ID.lower())
    if _sib:
        return False, f"SHARED-SKIP {symbol}: held live by sibling {_sib}"
    if DEMO_LIVE and not state.get(_LIVE_FLAG, True):
        return False, "LIVE-HALT-SKIP: live entries halted - re-arm via go_live"
    if DEMO_LIVE and not _claim_symbol(symbol, BOT_ID.lower()):
        return False, f"CLAIM-SKIP {symbol}: another live bot holds it"
    # REGISTRY: single live owner per symbol
    try:
        if DEMO_LIVE and _live_reg is not None and _live_reg.is_owned_by_other(symbol, BOT_ID.lower()):
            return False, f"REGISTRY-SKIP {symbol}: live owned by {_live_reg.get_owner(symbol)}"
    except Exception:
        pass
    # FLEET CAP: max 8 concurrent live positions fleet-wide (one symbol each)
    try:
        if DEMO_LIVE and _live_reg is not None:
            _fleet = len(_live_reg.snapshot())
            if _fleet >= 8 and not _live_reg.is_owner(symbol, BOT_ID.lower()):
                return False, f"FLEET-CAP-SKIP {symbol}: {_fleet}/8 live positions"
    except Exception:
        pass
    # TIME FILTER (Edge 2): veto entries during bleed hours (UTC).
    # Flag-gated via dry_data/time_filter.json â€” flip "enabled" to false to
    # disable instantly, no restart.
    if _time_filter_blocked():
        return False, f"TIME-SKIP {symbol}: hour {datetime.now(timezone.utc).hour:02d} UTC blocked"
    # PROTECTED (owner directive 2026-09-28, LINKUSDT included): never OPEN a
    # protected symbol â€” the close choke would refuse it even with a paper
    # leg, stranding an unclosable leg.
    if symbol in _protected_symbols():
        return False, f"PROTECTED-SKIP {symbol}: never open what is off-limits"
    # ALLOC CAP (Edge 3): Kelly slot cap from portfolio_targets.json.
    # MASTER HALT SWITCH: slot caps are entry throttles â€” bypassed when off.
    try:
        from scripts.halt_control import halts_enabled as _halts_alloc
        if _halts_alloc():
            _acap = _allocation_slots(BOT_ID.lower())
            if _acap is not None and len(state.get('open_positions', {})) >= _acap:
                return False, f"ALLOC-SKIP {symbol}: Kelly cap {_acap} slot(s) reached"
    except Exception:
        pass
    # PORTFOLIO GATE (Edge 6): fund-level kill + exposure caps.
    try:
        _veto, _reason = _portfolio_gate()
        if _veto:
            return False, f"PORTFOLIO-SKIP {symbol}: {_reason}"
    except Exception:
        pass
    return True, ""


def check_commands(state):
    try:
        # External one-way kill trigger (flag file created by any process / human)
        if KILL_FILE.exists() and not state.get('kill_armed', False):
            engage_kill_switch(state)
        if CMD_FILE.exists():
            cmd = json.loads(CMD_FILE.read_text())
            action = cmd.get('action')
            params = cmd.get('params') or {}
            ts = datetime.now(timezone.utc).replace(tzinfo=None).strftime('%H:%M:%S')
            if action == 'stop' and state.get('trading_enabled', True):
                state['trading_enabled'] = False
                print(f"  [{ts}] TRADING PAUSED via Telegram")
                _notify("\U0001F534 <b>TRADING PAUSED</b> - Alpha 5: no new entries. Open positions still resolve.")
                try: log_event("alpha5", "trading_paused", {"via": "telegram"})
                except Exception: pass
            elif action == 'start' and not state.get('trading_enabled', True):
                state['trading_enabled'] = True
                print(f"  [{ts}] TRADING RESUMED via Telegram")
                _notify("\U0001F7E2 <b>TRADING RESUMED</b> - Alpha 5 active.")
                try: log_event("alpha5", "trading_resumed", {"via": "telegram"})
                except Exception: pass
            elif action == 'kill' and not state.get('kill_armed', False):
                engage_kill_switch(state)
            elif action == 'disarm' and state.get('kill_armed', False):
                disarm_kill_switch(state)
            elif action == 'halt_live' and state.get('live_trading_enabled', True):
                state['live_trading_enabled'] = False
                print(f"  [{ts}] LIVE HALT via Telegram - {BOT_ID}")
                _notify(f"\U0001f534 <b>LIVE HALT</b> - {BOT_ID}: no new live entries. Open positions still resolve.")
                try: log_event("alpha5", "live_halt", {"via": "telegram"})
                except Exception: pass
            elif action == 'go_live' and not state.get('live_trading_enabled', True):
                arm_live(state)
                print(f"  [{ts}] LIVE RE-ARMED via Telegram - {BOT_ID}")
                _notify(f"\U0001f7e2 <b>LIVE RE-ARMED</b> - {BOT_ID}")
                try: log_event("alpha5", "live_rearmed", {"via": "telegram"})
                except Exception: pass
            elif action == 'flatten':
                # OPERATOR 2026-12-14 ("always clear and allow trades to open"):
                # book every open leg at market and free all slots so the next
                # fresh signal can open. Deliberately does NOT arm the kill
                # switch and does not pause trading -- this is a clear, not a halt.
                _closed, _fpnl, _fsyms = _flatten_positions(state)
                print(f"  [{ts}] FLATTEN via cmd - closed {_closed} legs "
                      f"(${_fpnl:+.2f}): {', '.join(_fsyms) or 'none'}")
                _notify(f"\u267b\ufe0f <b>FLATTEN</b> - {BOT_ID}: {_closed} leg(s) "
                        f"closed, ${_fpnl:+,.2f}. Slots free, trading continues.")
                try:
                    log_event("alpha5", "flatten",
                              {"closed": _closed, "pnl": round(_fpnl, 2),
                               "symbols": _fsyms})
                except Exception:
                    pass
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
        _kill_dt = datetime.now(timezone.utc)
        _funding = _funding_cost(s, direction, qty * entry, pos.get('entry_time'), _kill_dt.isoformat())
        pnl_d -= _funding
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
            'exit_time': _kill_dt.replace(tzinfo=None).isoformat(),
            'funding_dollar': _funding,
        }

        # Phase 0 enrichment â€” gross/fee/holding/MAE/MFE/model_version (backward compatible)
        try:
            _cid_close = pos.get('candidate_id') or pos.get('_candidate_id') or locals().get('_entry_candidate_id','unknown')
            _mv_close = pos.get('model_version') or locals().get('_entry_model_version','unknown')
            _thr_close = pos.get('threshold_at_entry') or locals().get('_entry_threshold', 0.0)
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
    ts = datetime.now(timezone.utc).replace(tzinfo=None).strftime('%H:%M:%S')
    equity_before = float(state.get('equity', state.get('capital', CAP)))
    closed, kill_pnl, symbols = _flatten_positions(state)
    state['kill_armed'] = True
    state['trading_enabled'] = False
    equity_after = float(state.get('equity', state['capital']))
    _write_kill_ledger(state, equity_before, equity_after, kill_pnl, closed, symbols)
    if closed:
        _notify(f"ðŸ›‘ <b>KILL SWITCH ENGAGED</b> â€” Alpha 5: {closed} position(s) CLOSED (once), "
                f"kill PnL ${kill_pnl:+,.2f}. Runner in COOL. Send /disarm to re-arm.")
    else:
        _notify(f"ðŸ›‘ <b>KILL SWITCH ENGAGED</b> â€” Alpha 5: no open positions. Runner in COOL.")
    print(f"  [{ts}] KILL SWITCH ENGAGED â€” {closed} closed, kill PnL ${kill_pnl:+,.2f}, runner COOL")
    try: log_event("alpha5", "kill_switch_engaged", {"closed": closed, "kill_pnl": round(kill_pnl, 2), "equity_after": round(equity_after, 2)})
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
        w.writerow([datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), f"{equity_before:.2f}", f"{equity_after:.2f}",
                    f"{kill_pnl:.2f}", closed, "|".join(symbols),
                    f"{state.get('best_return_pct', 0.0) * 100:.2f}",
                    f"{state.get('worst_drawdown_pct', 0.0) * 100:.2f}",
                    state['total_trades'], f"{wr:.1f}"])


def disarm_kill_switch(state):
    """Re-arm after a human kill: clear the cool flag and resume trading."""
    state['kill_armed'] = False
    state['trading_enabled'] = True
    _notify("ðŸŸ¢ <b>KILL SWITCH DISARMED</b> â€” Alpha 5 trading re-enabled.")
    print(f"  KILL SWITCH DISARMED â€” trading re-enabled")
    try: log_event("alpha5", "kill_switch_disarmed", {})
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
    now = datetime.now(timezone.utc).replace(tzinfo=None)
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
STATE_FILE = DATA_DIR / 'alpha5_state.json'
TRADE_LOG = DATA_DIR / 'alpha5_trades.csv'
EQUITY_LOG = DATA_DIR / 'alpha5_equity.csv'
CMD_FILE = DATA_DIR / 'alpha5_cmd.json'
KILL_FILE = DATA_DIR / 'alpha5_kill.flag'
CRASH_LOG = DATA_DIR / 'alpha5_crash.log'
KILL_LOG = DATA_DIR / 'alpha5_kill_log.csv'
TUNE_FILE = DATA_DIR / 'alpha5_tune.json'  # Omega/dashboard threshold override (ALPHAO-E001)
FLATTEN_ON_SHUTDOWN = True  # systemctl stop / SIGTERM flattens all open positions

from binance_config import BINANCE_API_BASE, ALPHA3_ASSETS, ALPHA5_ASSETS, ALPHA5_GROUP, USE_LIVE
from binance_config import leverage_targets
# Trading mode switch: testnet (default) or live
TRADING_MODE = os.getenv("TRADING_MODE", "testnet").lower()
if TRADING_MODE == "live":
    BINANCE_FAPI_BASE = "https://fapi.binance.com"
else:
    BINANCE_FAPI_BASE = "https://testnet.binancefuture.com"
ASSETS = ALPHA5_ASSETS
assert set(ASSETS) <= set(ALPHA5_ASSETS), "Alpha5 universe must equal ALPHA5_ASSETS"
API = BINANCE_API_BASE
INTERVAL = 15  # 2026-11-30 OPERATOR: fleet-unified reference spec

K = 60  # 2026-11-30 OPERATOR: fleet-unified reference spec
H = 2500  # 2026-12-03 OPERATOR: vertical barrier reinstated — 2500 bars ~= 41.7h.
# A TIMEOUT fires once a position's age (in 1m BARS) reaches H, so a position
# that never touches TP or SL resolves after ~1.7 days instead of riding
# forever. Upper (TP) and lower (SL) barriers still resolve every poll via
# scripts/barrier.py. This also unfreezes outcome telemetry: the candidate
# tracker resolves a candidate after H bars, so H=2500 lets candidate_resolved
# fill daily instead of waiting 50000 bars (~34.7 days).
# Age is counted in BARS against the 1m pricefeed bar width (pricefeed.py:131
# interval='1m'), not polls, so retuning INTERVAL can never move this threshold.
BAR_SECONDS = 60
# FEAT-E002: keep the entry bar reachable for a full H-bar hold.
_FEATURE_BARS = 200
_FEATURE_WINDOW = 200
WARMUP = 200  # 2026-11-30 OPERATOR: fleet-unified reference spec
MAX_CONSEC = 3  # OPERATOR 2026-12-16: cooldown after 3 consecutive losses (was 4)
COOLDOWN = 50  # 2026-11-30 OPERATOR: fleet-unified reference spec
# Risk strategy (DD-scaled sizing + halt gate; thresholds mirror analytics.RISK_THRESHOLDS)
RISK_DD_WARN = 1e9  # 2026-11-30 OPERATOR: DD scaling disabled - flat staking       # DD at which stake starts scaling down
RISK_DD_CRITICAL = 1.00    # LIVE-E003 (operator 2026-09-25): live entries halt only at 100% equity drawdown; exits still resolve.
RISK_STAKE_FLOOR = 0.05   # minimum effective stake_pct (5% margin)
RISK_MAX_TRADE_RISK = 0.1  # 2026-11-30 OPERATOR: fleet-unified reference spec
LIVE_DD_HALT_PCT = 1.00   # LIVE-E003: must equal RISK_DD_CRITICAL
MAX_OPEN_POSITIONS = 10  # 2026-11-30 OPERATOR: fleet-unified reference spec
# OPERATOR 2026-12-06: when selection is constrained, prefer the assets most
# LIKELY TO PERFORM. A full book no longer refuses a stronger signal outright:
# if the candidate's calibrated probability beats the weakest held leg by this
# margin, the weak leg is rotated out and the slot is handed over. The margin
# is hysteresis - without it, near-ties would churn fees on every cycle.
ROTATE_MARGIN = 0.05
# OPERATOR 2026-12-06 (2): rank by "likely to perform" = meta probability PLUS
# a volume-ramp bonus. A name whose tape volume is rising is where the move is
# starting; one trading at its own average is late. VOL_BONUS is the rank
# points one full doubling of short-term volume is worth.
VOL_BONUS = 0.05
# OPERATOR 2026-12-06 (3): high-frequency assets get the slots. FREQ_BONUS is
# what 2x the universe-median trade count is worth in rank points.
FREQ_BONUS = 0.03
_FREQ_CACHE = {'ts': 0.0, 'rel': {}}
VOL_LOOKBACK = 30   # bars examined for the ramp
VOL_RECENT = 5      # bars treated as "now"
# A leg that is already working is never rotated out - it is the evidence the
# thesis was right. Only flat/red legs give up their slot.
ROTATE_MAX_UNREALIZED = 0.002
# One handover per cycle: mass rotation closed four winners in a single second.
_ROT_GUARD = {'ts': None, 'n': 0}


def _vol_ramp(volumes):
    """Recent volume vs the prior baseline. 1.0 = flat, 2.0 = doubled."""
    try:
        v = volumes[-VOL_LOOKBACK:]
        if len(v) < VOL_RECENT * 2:
            return 1.0
        base = float(sum(v[:-VOL_RECENT]) / max(1, len(v) - VOL_RECENT))
        rec = float(sum(v[-VOL_RECENT:]) / VOL_RECENT)
        if base <= 0:
            return 1.0
        return rec / base
    except Exception:
        return 1.0


def _rank_score(prob, volumes, symbol=None):
    """Selection score: probability, tilted by the volume ramp.

    log2 keeps it scale-free: doubling volume adds VOL_BONUS, halving it
    subtracts the same, and the clamp stops one illiquid bar from dominating.
    """
    import math as _m
    ramp = _vol_ramp(volumes)
    tilt = 0.0
    if ramp > 0:
        tilt = _m.log2(ramp)
    tilt = max(-1.0, min(1.0, tilt))
    score = float(prob) + VOL_BONUS * tilt
    # OPERATOR 2026-12-06 (3): prefer the high-frequency tape. A name trading
    # 4x the universe median fills and exits cleanly; a thin one slips.
    rel = _freq_rel(symbol) if symbol else 1.0
    f_tilt = _m.log2(rel) if rel > 0 else 0.0
    f_tilt = max(-1.0, min(1.0, f_tilt))
    return score + FREQ_BONUS * f_tilt


def _freq_rel(symbol):
    """24h trade count vs the universe median, from universe_freq.json.

    Refreshed hourly; a missing/old file reads as neutral (1.0) so ranking
    degrades to probability+ramp instead of failing.
    """
    import time as _t
    if _t.time() - _FREQ_CACHE['ts'] > 3600:
        _FREQ_CACHE['ts'] = _t.time()
        try:
            import json as _j
            _d = _j.load(open(DATA_DIR / 'universe_freq.json', encoding='utf-8'))
            _FREQ_CACHE['rel'] = {str(k).upper(): float(v.get('freq_rel') or 1.0)
                                  for k, v in (_d.get('symbols') or {}).items()}
        except Exception:
            _FREQ_CACHE['rel'] = {}
    return _FREQ_CACHE['rel'].get(str(symbol).upper(), 1.0)


def _maybe_rotate(state, symbol, rank, prob, prices, ts):
    """Hand a full book's weakest slot to a stronger candidate.

    OPERATOR 2026-12-06: asset selection must favour the names most likely to
    perform, not whichever sorts first alphabetically. Never raises - a
    rotation failure must not block the entry loop.
    """
    try:
        # OPERATOR 2026-12-09: rotation DISABLED so the H=2500 vertical
        # timeout binds (legs exit only on TP/SL/TIMEOUT). Re-enable with
        # ALPHA5_ALLOW_ROTATE=1.
        if os.getenv("ALPHA5_ALLOW_ROTATE", "0").strip().lower() not in ("1", "true", "yes", "on"):
            return False
        book = state.get('open_positions') or {}
        if len(book) < MAX_OPEN_POSITIONS:
            return False
        if _ROT_GUARD['ts'] != ts:
            _ROT_GUARD['ts'] = ts
            _ROT_GUARD['n'] = 0
        if _ROT_GUARD['n'] >= 1:
            return False
        weakest_s, weakest_r = None, None
        for s_, p_ in book.items():
            p_ = p_ or {}
            if s_ == symbol or p_.get('force_close'):
                continue
            entry = float(p_.get('entry_price') or 0.0)
            last = float((prices or {}).get(s_) or 0.0)
            if entry > 0 and last > 0:
                upnl = ((last - entry) / entry if p_.get('direction') == 'long'
                        else (entry - last) / entry)
                if upnl > ROTATE_MAX_UNREALIZED:
                    continue  # working trade - keep it
            r_ = float(p_.get('entry_rank') or p_.get('entry_prob') or 0.0)
            if weakest_r is None or r_ < weakest_r:
                weakest_s, weakest_r = s_, r_
        if weakest_s is None:
            return False
        if float(rank) < float(weakest_r) + ROTATE_MARGIN:
            return False
        book[weakest_s]['force_close'] = 'ROTATE'
        _ROT_GUARD['n'] += 1
        print(f"  [{ts}] ROTATE-OUT {weakest_s}: rank={weakest_r:.3f} "
              f"< {symbol} rank={float(rank):.3f} (prob={float(prob):.3f}) "
              f"- slot handed over")
        return True
    except Exception:
        return False
# NOTE (2026-10-02): raising this is a POLICY cap only. Two economic caps still
# bind and will prevent 8 concurrent positions in practice:
#   1) live free margin - observed $4.71 available vs ~$1.70 margin per ~$17
#      ticket => the exchange rejects entries below ~$5 available (risk.py:372).
#   2) portfolio gross cap - 3.0x equity on gross_owned (portfolio_state.json).
# Also note FLEET CAP at line ~705 is 8 fleet-wide, so Alpha 5 holding 8
# consumes the entire fleet allowance. RISK_MAX_TRADE_RISK (4%) is PER-TRADE and
# does NOT cap aggregate exposure across concurrent positions.
CAP = 100.0  # 2026-11-30 OPERATOR: fleet-unified reference spec
STAKE_PCT = 0.12  # 2026-11-30 OPERATOR: fleet-unified reference spec
STAKE_PCT_TESTNET = 0.12  # 2026-11-30 OPERATOR: fleet-unified reference spec
LEVERAGE = 20  # 2026-11-30 OPERATOR: fleet-unified reference spec
# Per-symbol leverage overrides. Demo futures rejects some symbols at high leverage
# (e.g. BICOUSDT rejects 20x -> ERROR 400). Those symbols are capped here; all others
# use --leverage.
LEV_OVERRIDE = {}
FEE_RATE = 0.00055  # 2026-11-30 OPERATOR: fleet-unified reference spec
WIN_PCT = 0.053  # operator 2026-12-08: TP 5.3% with SL 2.8% (1.89:1)
# HISTORY: 2026-09-24 E-TP2A set 2.0% on backtest evidence (models/mc_tp_threshold_sweep.json, K60/H100/54
# assets): at t=0.61, TP2.0% gave Sharpe 5.32 vs 5.07 and lower median DD (0.220 vs 0.239). 2026-09-28
# reverted to 3.0% on live evidence (PF 0.74 alpha4 / 0.81 alpha5 on 2%-TP vs >1.0 on all 3%-TP bots).
# 2026-10-05 operator restores 2.0% anyway.
# CAVEATS measured 2026-10-05: alpha5 realised WR 40.2% (n=859) sits BELOW the 2%-TP breakeven of 45.7%
# (net win +1.9% / net loss -1.6% after the 0.10% round-trip fee) and ABOVE the 3%-TP breakeven of 35.6%.
# Training labels are still generated at TP3%/SL1.5%, so the runtime barrier now differs from the label
# definition the meta-labeler was fitted to. Unobservable until the entry gate clears: 0 of 10,960 signals
# reached the 0.68 gate on 2026-10-05 (max prob 0.647).
LOSS_PCT = -0.028  # operator 2026-12-08: SL 2.8% paired with TP 5.3% (1.89:1)
# ---- Funding cost in the paper ledger (2026-12-16 meta-filter audit) ----
# The ledger was net of fees only. The live mirror leg pays Bybit funding, so
# the paper brain must too or its labels/equity drift from the venue. The
# runner is ban-safe (no per-symbol HTTP here): scripts/fetch_funding_rates.py
# caches public Bybit funding history to dry_data/funding_rates_cache.json and
# this process only reads that local file.
FUNDING_CACHE_FILE = DATA_DIR / 'funding_rates_cache.json'
_FUNDING_CACHE = {'mtime': None, 'symbols': {}}


def _load_funding_cache():
    try:
        st = FUNDING_CACHE_FILE.stat()
        if _FUNDING_CACHE['mtime'] != st.st_mtime:
            raw = json.loads(FUNDING_CACHE_FILE.read_text(encoding='utf-8'))
            _FUNDING_CACHE['symbols'] = raw.get('symbols') or {}
            _FUNDING_CACHE['mtime'] = st.st_mtime
    except Exception:
        pass
    return _FUNDING_CACHE['symbols']


def _funding_cost(symbol, direction, notional, entry_time, exit_time):
    """Signed funding paid over the hold (positive = cost, reduces PnL).

    Longs pay when the funding rate is positive; shorts receive it (and the
    reverse when negative). Uses settled rates from the local cache; returns
    0.0 when the cache has no coverage so a missing sidecar never blocks or
    corrupts a close.
    """
    try:
        a = datetime.fromisoformat(str(entry_time))
        b = datetime.fromisoformat(str(exit_time))
        if a.tzinfo is None:
            a = a.replace(tzinfo=timezone.utc)
        if b.tzinfo is None:
            b = b.replace(tzinfo=timezone.utc)
        ams = int(a.timestamp() * 1000)
        bms = int(b.timestamp() * 1000)
        if bms <= ams:
            return 0.0
        # Bybit settles at 4h/8h UTC boundaries (00/04/08/12/16/20). Same 4h
        # block = no boundary crossed = no funding event possible.
        if ams // 14400000 == bms // 14400000:
            return 0.0
        events = _load_funding_cache().get(symbol)
        if not events:
            return 0.0
        rate_sum = 0.0
        for ev in events:
            try:
                ts, rate = int(ev[0]), float(ev[1])
            except (TypeError, ValueError, IndexError):
                continue
            if ams < ts <= bms:
                rate_sum += rate
        if direction == 'short':
            rate_sum = -rate_sum
        return float(notional or 0.0) * rate_sum
    except Exception:
        return 0.0


# SHARED ACCOUNT (owner directive 2026-09-28: "never close or time out trades
# you did not open"). Was never defined here, so globals().get('SHARED_ACCOUNT')
# guards were dead code. Default TRUE = protective.
SHARED_ACCOUNT = os.getenv('ALPHA3_SHARED_ACCOUNT', 'true').lower() in ('1', 'true', 'yes', 'on')
# Symbols this bot legitimately owns (own paper legs + in-flight closes). Synced
# each cycle; the live-close choke point refuses anything outside this set.
_OWNED_LEGS = {'syms': set()}
# PROTECTED SYMBOLS (owner directive 2026-09-28, LINKUSDT included): never
# closed, timed out, adopted, claimed or stopped by any bot. Cached 300s.
_PROT = {'ts': 0, 'syms': set()}


def _protected_symbols():
    try:
        now = time.time()
        if now - _PROT['ts'] > 300:
            cfg = json.loads((DATA_DIR / 'protected_symbols.json').read_text())
            _PROT.update(ts=now, syms=set(cfg.get('protected') or []))
        return _PROT['syms']
    except Exception:
        return _PROT.get('syms') or set()

# Meta-labeler config
_META_LABELER_DEFAULT_PATH = Path(__file__).resolve().parent / 'models/meta_labeler.joblib'
META_LABELER_PATH = Path(os.environ.get('ALPHA_META_LABELER_PATH', str(_META_LABELER_DEFAULT_PATH)))
META_THRESHOLD = 0.738  # 2026-12-16 OPERATOR: 0.64 -> 0.70 -> 0.68 -> 0.725 -> 0.738
# OPERATOR 2026-12-06: both sides trade; the probability decides, not the
# direction. Shorts use their own bar because the meta-labeler has far fewer
# short labels (2.6k vs 86k), so their scores are less trustworthy. Default
# is symmetric - set ALPHA5_SHORT_MIN_PROB to demand more conviction.
SHORT_MIN_PROB = float(os.environ.get("ALPHA5_SHORT_MIN_PROB") or META_THRESHOLD)
TRADE_BOTH_SIDES = str(os.environ.get("ALPHA5_BOTH_SIDES", "0")).lower() not in ("0", "false", "no")
# WHY 0.68 â€” fee-drag analysis on the CURRENT TP3% regime (post 2026-09-28, n=373),
# not a probability-curve peak. Restoring pnl_pct by adding back the 0.10% round-trip
# fee (FEE_RATE 0.0005 x2) shows the strategy DOES have a gross edge, but fees are
# 1.05x larger than it:
#     net  -0.0049 pp/trade | gross +0.0951 pp/trade | fee 0.100 pp/trade
# The 0.61 gate admitted ~199 trades with essentially ZERO gross edge
# (prob 0.61-0.64: gross +0.0025 pp/trade = pure fee burn). Raising the gate keeps
# only trades that clear the fee break-even:
#     prob 0.61-0.64: n=199  net -0.0975 pp/trade  gross +0.0025  BELOW FEE
#     prob >=0.65:    n=174  net +0.1011 pp/trade  gross +0.2011  EDGE > FEE
# Retrospective gate sweep on those 373 trades:
#     0.61 n=373 net -3.78 t=-0.73 PF 0.894 | 0.65 n=174 +2.62 t=+0.61 PF 1.139
#     0.68 n=119 +4.52 t=+1.25 PF 1.376 | 0.70 n=102 +2.95 t=+0.85 PF 1.256
#     0.72 n=64  +0.20 t=+0.08 PF 1.025
# H stays 100. H is NOT the constraint: every barrier-resolved trade closes inside
# 15 min, all 138 TIMEOUTs run the full 16.7 min clock, 39.8% of TIMEOUTs never
# moved 0.3%, and only 0.9% (4/455) ended in the +2..3% near-miss band â€” so a
# longer H has no trapped upside to release.
# CAVEAT: 0.68 was chosen on the same 373 trades, so t=+1.25 is IN-SAMPLE and does
# not clear significance. Bar before believing it: n>=150 post-change, PF>1.10, t>2.0.

# --- AUDIT MODE ---
# Forensic guard (Phoenix 419 audit complete 2026-09-15). Default False so
# Alpha5 runs with AUDIT_MODE=False. Set True only to freeze Alpha5
# read-only during a future approved audit.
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


def default_state():
    return {
        'capital': CAP, 'equity': CAP, 'effective_equity': CAP,
        'peak_equity': CAP, 'max_drawdown': 0.0,
        'price_history': {}, 
        'open_positions': {}, 'trades': [],
        'pending_live_close': {},
        'regime': 'UNKNOWN', 'regime_confidence': 0.0,
        'consecutive_losses': 0, 'cooldown_remaining': 0,
        'total_trades': 0, 'total_wins': 0, 'total_losses': 0,
        'last_update': None, 'start_time': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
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
                try: log_event("alpha5", "stake_migrated", {"old_stake": saved.get('stake_pct'), "new_stake": stake_pct, "old_lev": saved.get('leverage'), "new_lev": leverage, "equity": round(saved.get('equity',0),2), "trades": saved.get('total_trades',0)})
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
    state['last_update'] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    if isinstance(state.get('trades'), list) and len(state['trades']) > 200:
        # RAM/disk cap: CSV ledger is the source of truth; state keeps tail.
        # Marker disables the legacy W/L backfill (list legitimately shorter).
        state['trades'] = state['trades'][-200:]
        state['_trades_capped'] = True
    # Atomic write: write to a temp file in the same directory then os.replace.
    # Previously this truncated the state file in place, so a crash mid-write
    # (or the bot/reconciler reading during truncate) saw a truncated/corrupt
    # JSON and load_state hard-failed, silently resetting the trading DB.
    fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix='.alpha5_state.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(state, fh, separators=(',', ':'), default=str)
            fh.flush()
            if do_fsync:
                os.fsync(fh.fileno())
        # Windows: a concurrent reader (mirror/reconciler) opened without
        # FILE_SHARE_DELETE makes os.replace fail with WinError 5. Retrying
        # briefly clears it; a whole-cycle save failure used to skip the write.
        for _attempt in range(6):
            try:
                os.replace(tmp, STATE_FILE)
                break
            except PermissionError:
                if _attempt == 5:
                    raise
                time.sleep(0.08)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_TRADE_LOG_HEADER = ['time', 'symbol', 'dir', 'entry', 'exit', 'resolve',
                     'pnl_pct', 'pnl_dollar', 'reason', 'equity', 'trades', 'wr', 'probability',
                     'regime', 'mfe', 'mae', 'barrier_source',
                     'entry_time', 'funding_dollar']


def _migrate_trade_log_header():
    """Rewrite an older/short CSV header once so appended 19-col rows align.

    Rows written before 2026-12-16 lack entry_time/funding_dollar; pad them
    with empty strings. No values in existing columns are altered.
    """
    with open(TRADE_LOG, newline='', encoding='utf-8', errors='replace') as fh:
        old = list(csv.reader(fh))
    if not old:
        return
    if old[0] == _TRADE_LOG_HEADER and all(len(r) == len(_TRADE_LOG_HEADER) for r in old[1:]):
        return
    rows = old[1:] if old[0] and old[0][0] == 'time' else old
    width = len(_TRADE_LOG_HEADER)
    tmp = str(TRADE_LOG) + '.migrating'
    with open(tmp, 'w', newline='', encoding='utf-8') as fh:
        w = csv.writer(fh)
        w.writerow(_TRADE_LOG_HEADER)
        for r in rows:
            if len(r) < width:
                r = r + [''] * (width - len(r))
            elif len(r) > width:
                r = r[:width]
            w.writerow(r)
    os.replace(tmp, TRADE_LOG)


def log_trade(trade, state):
    new = not TRADE_LOG.exists()
    if not new:
        _migrate_trade_log_header()
    with open(TRADE_LOG, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(_TRADE_LOG_HEADER)
        w.writerow([trade['exit_time'], trade['symbol'], trade['direction'],
                    f"{trade['entry_price']:.2f}", f"{trade['exit_price']:.2f}",
                    trade['resolve'], f"{trade['pnl_pct']:.6f}",
                    f"{trade['pnl_dollars']:.6f}", trade['reason'],
                    f"{state['equity']:.2f}", state['total_trades'],
                    f"{100*state['total_wins']/state['total_trades']:.1f}",
                    f"{trade.get('probability', 0.0):.4f}",
                    trade.get('regime', 'UNKNOWN'),
                    f"{trade.get('mfe', 0.0):.6f}",
                    f"{trade.get('mae', 0.0):.6f}",
                    trade.get('barrier_source', ''),
                    trade.get('entry_time', ''),
                    f"{trade.get('funding_dollar', 0.0):.6f}"])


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
        w.writerow([datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), f"{state['equity']:.2f}", f"{eff:.2f}",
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
        # keep the fallback so exits still resolve if a feed dies â€” but it is
        # circuit-broken so a stale tape can't flood the API.
        if not (globals().get('DEMO_LIVE', False) or globals().get('TESTNET_LIVE', False)):
            return None
        if time.time() < _fb_state['open_until']:
            return None
        r = _HTTP.get(f"{API}/klines", params={'symbol': symbol, 'interval': '1m', 'limit': 1}, timeout=5)
        if r.status_code != 200:
            _fb_state['fails'] += 1
            if _fb_state['fails'] >= _FB_FAIL_MAX:
                _fb_state['open_until'] = time.time() + _FB_COOLDOWN_S
                print(f"  HTTP-fallback circuit OPEN for {_FB_COOLDOWN_S}s "
                      f"(HTTP {r.status_code}, tape stale) â€” no direct fetches until it closes")
            return None
        _fb_state['fails'] = 0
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
    """Realized drawdown vs peak equity (0.0 at/above peak)."""
    peak = state.get('peak_equity', state.get('equity', CAP))
    if peak is None:
        peak = CAP
    eq = state.get('equity', CAP)
    if eq is None:
        eq = CAP
    return max(0.0, (peak - eq) / peak) if peak else 1.0


def effective_stake_pct(state):
    """DD-scaled stake: full base at dd=0, linear ramp down as dd rises.
    The floor never lifts a base that is already below it."""
    base = state.get('stake_pct', STAKE_PCT) or STAKE_PCT
    dd = current_drawdown(state)
    floor = min(base, RISK_STAKE_FLOOR)
    return max(floor, base * (1.0 - dd / RISK_DD_WARN))


def capped_stake_pct(state, eff_lev):
    """Cap stake so worst-case SL loss stays within RISK_MAX_TRADE_RISK of equity."""
    stake = effective_stake_pct(state)
    sl = abs(LOSS_PCT)
    if eff_lev and sl:
        stake = min(stake, RISK_MAX_TRADE_RISK / (sl * eff_lev))
    return stake


def entries_halted(state):
    """True when the risk halt engages (dd >= critical). Exits always resolve.

    LIVE-E003: in live mode this is measured against live account equity, never
    the paper book mixed with a live-balance peak.
    """
    if DEMO_LIVE:
        _dd = live_drawdown_pct(state)
        if _dd is not None:
            return _dd >= RISK_DD_CRITICAL
    return current_drawdown(state) >= RISK_DD_CRITICAL


def _attempt_live_open(symbol, direction, qty):
    """Place the live entry order. Returns True only when an order exists.

    ORDER-FIRST (qnt1.txt Â§2/Â§4): this runs BEFORE the caller writes
    state['open_positions'][symbol]. Previously the paper position was written
    and persisted first, so a failed live order left a persisted paper leg with
    no live hedge â€” the paper/live state divergence this function exists to
    prevent. Nothing is persisted here; on failure the caller must not commit
    a position.

    Handles every failure form the order boundary can produce: returned
    (None, err), falsey order payload, and raised exceptions (API, timeout,
    malformed response). Never raises to the caller.
    """
    side = 'BUY' if direction == 'long' else 'SELL'
    try:
        order, err = place_market_order(symbol, side, qty)
    except Exception as e:
        print(f"  âš ï¸ LIVE open {symbol} exception: {e}")
        _notify(f"âš ï¸ Live open {symbol} exception: {e}")
        try:
            log_event("alpha5", "trade_open_failed", {
                "symbol": symbol, "order_attempted": True,
                "order_failed": True, "failure": f"exception: {e}",
                "paper_position_rolled_back": "none_written",
                "state_persisted": False,
                "live_registry_not_registered": True})
        except Exception:
            pass
        return False
    if not order:
        msg = err or "no order and no error (unknown)"
        print(f"  âš ï¸ LIVE open {symbol} failed: {msg}")
        _notify(f"âš ï¸ Live open {symbol} failed: {msg}")
        try:
            log_event("alpha5", "trade_open_failed", {
                "symbol": symbol, "order_attempted": True,
                "order_failed": True, "failure": str(msg),
                "paper_position_rolled_back": "none_written",
                "state_persisted": False,
                "live_registry_not_registered": True})
        except Exception:
            pass
        return False
    print(f"  ðŸ“¡ LIVE open {symbol}: {side} {qty:.6f} @ market -> "
          f"{order.get('orderId')} {order.get('status')}")
    _notify(f"ðŸ“¡ Live open {symbol}: {side} {qty:.6f} @ market")
    try:
        if _live_reg is not None:
            _live_reg.register(symbol, BOT_ID.lower())
    except Exception:
        pass
    return True


def run_cycle(state, meta_model=None, meta_threshold=META_THRESHOLD, meta_features=None):
    check_commands(state)
    _refresh_claims(state)
    live_session_dd_check(state)
    meta_threshold = _tuned_threshold(meta_threshold)  # Omega/dashboard live tune
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ts = now.strftime('%H:%M:%S')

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
        # OPERATOR 2026-12-06 (3): a symbol dropped from the universe may still
        # be HELD. Keep pricing it so the exit loop can resolve the leg - it
        # simply never qualifies for a new entry (entries iterate ASSETS).
        try:
            for _held in (state.get('open_positions') or {}):
                if _held not in ASSETS and _is_feed_symbol(_held):
                    _feed_assets.append(_held)
        except Exception:
            pass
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
    # PENDING LIVE CLOSE RETRY: a mainnet close that failed last cycle left no
    # paper leg (it was deleted) and no registry claim, so without this loop the
    # position would be orphaned on the exchange forever. Mirrors alpha7:198-206.
    if (DEMO_LIVE or TESTNET_LIVE) and state.get('pending_live_close'):
        try:
            from demo_trader import cancel_symbol_orders, get_live_holdings
            _hold = get_live_holdings()
            for _pcs in list(state['pending_live_close'].keys()):
                _pe = state['pending_live_close'].get(_pcs, {})
                try:
                    if _hold is None:
                        print(f"  [{ts}] PENDING CLOSE {_pcs}: account query failed, will retry")
                        continue
                    _amt = _hold.get(_pcs, 0.0)
                    _qdir = _pe.get('direction')
                    if _qdir is not None:
                        _same = (_amt > 0 and _qdir == 'long') or (_amt < 0 and _qdir == 'short')
                        if abs(_amt) <= 1e-9 or not _same:
                            state['pending_live_close'].pop(_pcs, None)
                            print(f"  [{ts}] PENDING CLOSE {_pcs}: STALE (flat/sibling) â€” dropped")
                            continue
                    try:
                        cancel_symbol_orders(_pcs)
                    except Exception:
                        pass
                    _, _pde, _, _pte = _close_live_position(_pcs)
                    if not _pde and not _pte:
                        state['pending_live_close'].pop(_pcs, None)
                        print(f"  [{ts}] PENDING CLOSE {_pcs}: resolved")
                        try:
                            log_event("alpha5", "pending_close_resolved", {"symbol": _pcs})
                        except Exception:
                            pass
                    else:
                        _pe['retries'] = int(_pe.get('retries', 0)) + 1
                        _pe['last_error'] = str(_pde or _pte or 'unknown')
                        if _pe['retries'] >= 10:
                            state['pending_live_close'].pop(_pcs, None)
                            print(f"  [{ts}] PENDING CLOSE {_pcs}: GIVING UP after "
                                  f"{_pe['retries']} retries â€” MANUAL CHECK REQUIRED")
                            _notify(f"ðŸ”´ðŸ”´ UNRESOLVED LIVE CLOSE {_pcs} after "
                                    f"{_pe['retries']} retries: {_pe['last_error']}. "
                                    f"Position may still be open â€” check manually.")
                except Exception as _pce:
                    print(f"  [{ts}] PENDING CLOSE {_pcs}: retry error {_pce}")
        except Exception as _pce0:
            print(f"  [{ts}] PENDING CLOSE sweep error: {_pce0}")

    for s in list(state['open_positions'].keys()):
        pos = state['open_positions'][s]
        if 'entry_price' not in pos:
            continue
        # Wall-clock age in BARS (not polls): robust to failed polls / cooldown
        # cycles, and decoupled from INTERVAL so poll cadence can be retuned
        # without silently moving the vertical barrier.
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
        # TRIPLE-BARRIER FIX (2026-10-05): resolve against real intrabar ranges
        # (closed 1m high/low from price_history), not a single polled tick.
        # Previously `last = prices[s]` was compared to tp/sl directly, so a
        # trade that ran to +4% and reverted inside one minute was booked
        # TIMEOUT instead of TP - which is how 51-73% of trades came to be
        # mis-attributed to the vertical barrier.
        #
        # Tick is still checked FIRST inside resolve(), so a live exit is never
        # delayed by this change; the bars only ADD detections a poll missed.
        # MFE/MAE are now recorded on every exit so barrier reachability is
        # auditable for the first time.
        _bh_source = 'tick'
        try:
            from scripts.barrier import (resolve as _bresolve,
                                         fractions as _brfrac)
            _bars = state.get('price_history', {}).get(s) or []
            _since = pos.get('bars_scanned_ct')
            if _since is None:
                # LEGACY position (opened before this fix). Seed the scanner to
                # the newest bar rather than 0: scanning from 0 would walk the
                # entire 201-bar buffer and fire on barriers that predate the
                # trade. Costs intrabar detection for this one position only.
                _since = int((_bars[-1] if _bars else {}).get('close_time') or 0)
            _since = int(_since or 0)
            # THRESHOLD FIX: derive tp/sl fractions from THIS position's barrier
            # prices. Previously we passed barrier.py's TP_FRAC=3.0% while the
            # runtime TP is WIN_PCT=2.0%, so intrabar scanning under-detected
            # every TP wick between 2% and 3% - the only range that can matter.
            # One source of truth now: the same tp/sl the tick check uses.
            _TPF, _SLF = _brfrac(entry, tp, sl, direction)
            _br = _bresolve(entry, tp, sl, direction, last,
                            bars=_bars, since_ct=_since,
                            tp_frac=_TPF, sl_frac=_SLF)
            # Resume from the newest bar consumed so a position is never
            # re-scanned against bars that predate it.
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
            # Never let barrier plumbing strand a position: fall back to the
            # original tick check, which is the behaviour we had before.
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
        # CONVICTION ROTATION (operator 2026-12-06). Set by the entry block when
        # a stronger candidate needs this slot; the full close/ledger/notify
        # path below handles it exactly like a normal market exit.
        if close_reason is None and pos.get('force_close'):
            close_reason, exit_p, resolve = str(pos['force_close']), last, 'market'
            pct = ((exit_p - entry) / entry if direction == 'long'
                   else (entry - exit_p) / entry)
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
        _exit_dt = datetime.now(timezone.utc)
        _funding = _funding_cost(s, direction, pos['quantity'] * entry,
                                 pos.get('entry_time'), _exit_dt.isoformat())
        pnl_d -= _funding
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
                notify_circuit_breaker(state, bot='alpha5')
                try: log_event("alpha5", "circuit_breaker", {"equity": round(state['equity'],2), "cooldown": COOLDOWN})
                except Exception: pass
        
        trade = {
            'symbol': s, 'direction': direction,
            'entry_price': entry, 'exit_price': exit_p,
            'resolve': resolve, 'pnl_pct': pct,
            'pnl_dollars': pnl_d, 'reason': close_reason,
            'entry_time': pos['entry_time'],
            'exit_time': _exit_dt.replace(tzinfo=None).isoformat(),
            'funding_dollar': _funding,
            'probability': pos.get('entry_prob', 0.0),
            'regime': pos.get('entry_regime', 'UNKNOWN'),
            # TRIPLE-BARRIER FIX (2026-10-05): record how far price actually
            # travelled, and which detector fired the exit. Without MFE/MAE a
            # TIMEOUT was indistinguishable from "never went anywhere", which
            # is why barrier reachability could not be audited before.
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
        notify_trade_close(trade, state, bot='alpha5')
        try: log_event("alpha5", "trade_close", {"symbol": s, "direction": direction, "reason": close_reason, "pnl_pct": round(pct,6), "pnl_dollars": round(pnl_d,2), "equity": round(state['equity'],2)})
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
            _close_failed = False
            try:
                _, d_err, _, t_err = _close_live_position(s)
                if d_err and t_err:
                    _close_failed = True
                    print(f"  [{ts}] LIVE CLOSE {s} FAILED: demo {d_err} | testnet {t_err}")
                    _notify(f"ðŸ”´ Live close {s} FAILED (both legs): demo {d_err} | testnet {t_err}")
                elif d_err:
                    # PARTIAL means the MAINNET leg is still open. That is real
                    # money, so queue a retry rather than dropping it silently.
                    _close_failed = True
                    print(f"  [{ts}] LIVE CLOSE {s} PARTIAL: demo FAILED {d_err} | testnet OK")
                    _notify(f"ðŸ”´ Live close {s} partial: MAINNET leg failed ({d_err}) â€” "
                            f"retry queued, position may still be open")
                elif t_err:
                    print(f"  [{ts}] LIVE CLOSE {s} PARTIAL: demo OK | testnet FAILED {t_err}")
                    _notify(f"âš ï¸ Live close {s} partial: mainnet flattened | testnet failed ({t_err})")
                else:
                    print(f"  [{ts}] LIVE CLOSE {s} flattened (demo+testnet)")
                    # Only release the shared-book claim after an INDEPENDENT
                    # confirmation that the position is actually flat. A failed
                    # read (ban/API down) must NOT release the claim - otherwise
                    # a sibling bot sees a free symbol and can open a second
                    # position while this leg is still live on the exchange.
                    _confirmed_flat = False
                    _confirm_err = None
                    try:
                        from demo_trader import get_demo_position_checked as _gpc
                        _amt = _gpc(s)
                        if _amt is None:
                            _confirm_err = 'positionRisk unavailable (read failed)'
                        else:
                            _confirmed_flat = abs(float(_amt)) < 1e-9
                    except Exception as _ce:
                        _confirm_err = str(_ce)
                    try:
                        if _live_reg is not None:
                            _bot = globals().get('BOT_ID', '')
                            if isinstance(_bot, str) and _bot:
                                if _confirmed_flat:
                                    _live_reg.release(s, _bot.lower())
                                else:
                                    # Claim retained on purpose: the live leg may
                                    # still exist. Surface it loudly.
                                    print(f"  [{ts}] LIVE CLOSE {s} CLAIM RETAINED "
                                          f"(cannot confirm flat: {_confirm_err or 'still open'})")
                                    _notify(f"âš ï¸ Live close {s}: claim RETAINED - could not "
                                            f"confirm flat ({_confirm_err or 'position still open'}). "
                                            f"Sibling bots stay blocked on {s}.")
                    except Exception:
                        pass
                    if DEMO_LIVE and TESTNET_LIVE:
                        _notify(f"ðŸ“¡ Live close {s}: fully flattened (demo+testnet)")
                    elif DEMO_LIVE:
                        _notify(f"ðŸ“¡ Demo close {s}: fully flattened")
                    else:
                        _notify(f"ðŸ“¡ Testnet close {s}: fully flattened")
            except Exception as e:
                _close_failed = True
                print(f"  [{ts}] LIVE CLOSE {s} EXCEPTION: {e}")
                _notify(f"ðŸ”´ Live close {s} EXCEPTION: {e} â€” retry queued")
            if _close_failed:
                # The paper leg was already removed from open_positions above, so
                # without this queue a failed mainnet close is dropped forever.
                _pc = state.setdefault('pending_live_close', {})
                _e = _pc.get(s, {'retries': 0})
                _e['retries'] += 1
                _e['last_reason'] = close_reason
                _e['direction'] = direction
                _e['qty'] = pos.get('quantity', 0)
                _e['last_error'] = str(d_err or t_err or 'exception')
                _pc[s] = _e
                print(f"  [{ts}] QUEUED pending live close: {s} (retry {_e['retries']})")

    # MASTER HALT SWITCH (2026-09-29): cooldowns are entry throttles; when
    # halts are disabled they are zeroed. Exits already evaluated above.
    try:
        from scripts.halt_control import halts_enabled as _halts_on5
        _halts_active = _halts_on5()
    except Exception:
        _halts_active = True
    if not _halts_active:
        state['cooldown_remaining'] = 0
    elif state['cooldown_remaining'] > 0:
        state['cooldown_remaining'] -= 1
        print(f"  [{ts}] Cooldown: {state['cooldown_remaining']} remaining")

    _dd_now = current_drawdown(state)
    risk_halted = entries_halted(state) if _halts_active else False
    if risk_halted:
        print(f"  [{ts}] RISK-HALT: dd={_dd_now:.2%} >= {RISK_DD_CRITICAL:.0%} â€” entries paused, exits still resolve")

    try:
        import omega_governor as _GOV
    except Exception:
        _GOV = None
    for s in ASSETS:
        if _GOV is not None and _GOV.is_blacklisted("alpha5", s):
            continue
        if s not in state['open_positions'] and s in prices \
                and state['cooldown_remaining'] == 0 and not risk_halted:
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
            if state.get('trading_enabled', True) and not state.get('kill_armed', False) and d is not None and (TRADE_BOTH_SIDES or d == "long") and len(state['price_history'][s]) >= WARMUP:
                # Meta-labeler filter (hot-reloadable via omega_governor)
                _mm, _mf = _GOV.get_model() if _GOV is not None else (None, None)
                if _mm is None:
                    _mm, _mf = meta_model, meta_features
                feat_arr = None  # fail-open init: filter skipped gracefully when model absent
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
                        prob = _cal('alpha5', p_raw)  # CALIB-E001 per-bot Platt (replaces disabled bias shim)
                        # Phase 0: candidate log (independent outcome, never changes pass/fail)
                        _mv = _model_version(_CANDIDATE_MODEL_PATH) if _model_version and _CANDIDATE_MODEL_PATH else "unknown"
                        _reg = state.get('regime','UNKNOWN') if isinstance(state.get('regime'), str) else str(state.get('regime','UNKNOWN'))
                        _dir = d if 'd' in locals() else (pos.get('direction','long') if 'pos' in locals() else 'long')
                        # Side-aware bar: shorts must clear SHORT_MIN_PROB.
                        _thr = (SHORT_MIN_PROB if _dir == 'short' else float(meta_threshold))
                        # log reject
                        if prob < _thr:
                            try:
                                _cid = log_candidate(bot="alpha5", symbol=s, direction=_dir, entry_price=float(prices[s]) if s in prices else 0.0, prob=float(prob), threshold=float(_thr), meta_pass=False, model_version=_mv, K=K, H=H, TP_PCT=WIN_PCT, SL_PCT=LOSS_PCT, regime=_reg)
                            except Exception: _cid = "err"
                            print(f"  [{ts}] META-FILTER {s}: {_dir} prob={prob:.3f} < {_thr} â€” SKIP (cid={_cid})")
                            continue
                        try:
                            _cid_pass = log_candidate(bot="alpha5", symbol=s, direction=_dir, entry_price=float(prices[s]) if s in prices else 0.0, prob=float(prob), threshold=float(_thr), meta_pass=True, model_version=_mv, K=K, H=H, TP_PCT=WIN_PCT, SL_PCT=LOSS_PCT, regime=_reg)
                        except Exception: _cid_pass = "err"
                        print(f"  [{ts}] META-PASS {s}: {_dir} prob={prob:.3f} >= {_thr} â€” ENTER (cid={_cid_pass})")
                        _entry_candidate_id = _cid_pass
                        # Operator rule: rank = probability tilted by volume ramp.
                        _rank_v = _rank_score(prob, volumes, s)
                        _maybe_rotate(state, s, _rank_v, prob, prices, ts)
                        _entry_model_version = _mv
                        # Side-aware threshold actually applied at entry
                        # (shorts use SHORT_MIN_PROB). Before 2026-12-16 this
                        # persisted as 0.0 and made gate attribution impossible.
                        _entry_threshold = float(_thr)
                        if len(state['open_positions']) >= MAX_OPEN_POSITIONS:
                            print(f"  [{ts}] MAXPOS-SKIP {s}: {len(state['open_positions'])}/{MAX_OPEN_POSITIONS} open â€” SKIP")
                            continue
                        if DEMO_LIVE:
                            _ok, _why = live_entry_allowed(state, s)
                            if not _ok:
                                print(f"  [{ts}] {_why}")
                                continue
                eff_lev = LEV_OVERRIDE.get(s, state['leverage'])
                _risk_stake = capped_stake_pct(state, eff_lev)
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
                _pos_candidate_id = locals().get('_entry_candidate_id', 'unknown')
                _pos_model_version = locals().get('_entry_model_version', 'unknown')
                _pos_threshold = locals().get('_entry_threshold', 0.0)
                # paper and live both use 12% staking (STAKE_PCT == STAKE_PCT_TESTNET) so Telegram and testnet identical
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
                                max_not_t = min(max_not_t, max(8000, bal_t * 0.5 * LEVERAGE))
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
                    intended_notional = actual_notional  # pre-rounding target; oversize guard below needs it
                    # if rounding changed qty, update notional
                    if DEMO_LIVE:
                        demo_notional = demo_qty * prices[s]
                        actual_notional = demo_notional
                        actual_qty = demo_qty
                except Exception:
                    pass
                # NOTIONAL CAP (2026-10-04, quant report section 6): skip symbols whose
                # rounded notional exceeds 1.25x the intended ticket. Quantity step-size
                # rounding (demo_trader.round_qty + PHANTOM-QTY FIX) forces high-price
                # assets far above target â€” measured QNTUSDT at ~$26.5 vs ~$10.6 target
                # (2.4x), single-handedly flipping window signs both ways.
                # RISK_MAX_TRADE_RISK is evaluated pre-rounding and cannot see this.
                # Fail-open: any unreadable value means no skip.
                try:
                    _intended = float(intended_notional)
                    _actual = float(actual_notional)
                    if _intended > 0 and _actual > 1.25 * _intended:
                        print(f"  [{ts}] SKIP {s}: notional ${_actual:.2f} > 1.25x intended ${_intended:.2f} after qty rounding")
                        continue
                except Exception:
                    pass
                tp_p = prices[s] * (1 - WIN_PCT if d == 'short' else 1 + WIN_PCT)
                sl_p = prices[s] * (1 - LOSS_PCT if d == 'short' else 1 + LOSS_PCT)
                # REGISTRY: block qty-0 phantom legs
                if actual_qty is not None and float(actual_qty) <= 1e-9:
                    print(f"  [{ts}] SKIP {s}: qty 0 after rounding â€” phantom")
                    continue
                # ORDER-FIRST (qnt1.txt Â§4 invariant): attempt the live order
                # BEFORE writing/persisting the paper position, so a failed
                # order can never leave an active persisted paper position
                # with no corresponding live leg. Paper mode has no order to
                # place and is therefore unchanged.
                if DEMO_LIVE or TESTNET_LIVE:
                    if not _attempt_live_open(s, d, qty):
                        continue
                state['open_positions'][s] = {'candidate_id': _pos_candidate_id, 'model_version': _pos_model_version, 'threshold_at_entry': _pos_threshold, 
                    'symbol': s, 'direction': d,
                    'entry_price': prices[s], 'quantity': actual_qty,
                    'notional': actual_notional, 'age': 0,
                    'tp_price': tp_p, 'sl_price': sl_p,
                    'entry_time': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                    'entry_prob': entry_prob,
                    'entry_rank': (_rank_v if '_rank_v' in locals() else entry_prob),
                    'entry_regime': state.get('regime', 'UNKNOWN'),
                    # TRIPLE-BARRIER FIX: intrabar scanning starts from the newest
                    # bar that existed AT ENTRY. Without this the scanner would
                    # walk the whole 201-bar buffer and fire on a TP/SL that
                    # happened before the trade existed.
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
                notify_trade_open(trade_open, state, bot='alpha5')
                save_state(state, full=True)
                try: log_event("alpha5", "trade_open", {"symbol": s, "direction": d, "entry": round(prices[s],2), "notional": round(actual_notional,2), "tp": round(tp_p,2), "sl": round(sl_p,2)})
                except Exception: pass

    # Update effective equity (capital + unrealized) like Alpha 1
    eff = get_effective_equity(state, prices)
    state['effective_equity'] = eff
    state['peak_equity'] = max(state.get('peak_equity', eff), eff)
    _track_best_worst(state, eff)

    log_equity(state)
    if check_daily_summary(state):
        print(f"  [{ts}] DAILY SUMMARY SENT")
        notify_daily_summary(state, bot='alpha5')
        try: log_event("alpha5", "daily_summary", {"equity": round(state['equity'],2), "trades": state['total_trades'], "wr": round(wr,1)})
        except Exception: pass
    # REGISTRY HEARTBEAT: refresh our live claims while paper legs exist so
    # the TTL (live_position_registry.OWNERSHIP_TTL) never expires a held
    # position. A crashed bot stops refreshing and its claims die instead
    # of wedging the fleet cap.
    try:
        if (DEMO_LIVE or TESTNET_LIVE) and _live_reg is not None:
            _live_reg.refresh_owned(BOT_ID.lower(), list(state.get('open_positions', {}).keys()))
    except Exception:
        pass
    # OWNERSHIP SET (owner directive 2026-09-28): publish this bot's own legs
    # (plus in-flight closes) for the live-close choke point to police.
    try:
        _OWNED_LEGS['syms'] = (set(state.get('open_positions', {}).keys())
                               | set(state.get('pending_live_close', {}).keys()))
    except Exception:
        pass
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
    ts = datetime.now(timezone.utc).replace(tzinfo=None).strftime('%H:%M:%S')
    try:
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

        # 2) paper is source of truth â€” live must follow paper (user: "align binance testnet to telegram bot not the other way round")
        # For each paper position, ensure demo/testnet have the same live position
        # LIVE-E003 (shared account): NEVER auto-open a live leg for a paper
        # position. Stale paper legs (e.g. from paper-trading days) would otherwise
        # open real positions on boot with no signal behind them. Live entries go
        # only through the entry gate (live_entry_allowed + claim lock).
        for s in list(state.get('open_positions', {}).keys()):
            p = state['open_positions'][s]
            if DEMO_LIVE and s not in demo:
                paper_dir = p.get('direction', 'long')
                print(f"  [{ts}] RECONCILE (shared): {s} paper {paper_dir} has no live leg â€” NOT auto-opening (entries go through the live gate)")
                continue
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

        # 3) live position with no alpha5 paper leg.
        # LIVE-E003 (shared account): this is a SIBLING bot's leg, not an orphan.
        # ALERT ONLY â€” sweeping here would close alpha1/2/4/X live positions.
        live_union = set(list(demo.keys()) + list(testnet.keys()))
        for s in sorted(live_union):
            if s in state.get('open_positions', {}):
                continue
            amt = float(demo.get(s, {}).get('positionAmt') or testnet.get(s, {}).get('positionAmt') or 0)
            print(f"  [{ts}] RECONCILE (shared): {s} live {amt:+g} has no alpha5 paper leg â€” ALERT ONLY, no close")
            _notify(f"âš ï¸ <b>RECONCILE {s}</b>: live {amt:+g} has no alpha5 paper leg (held by another bot) â€” not touching it")
            try: log_event("alpha5", "reconcile_shared_alert", {"symbol": s, "amount": amt})
            except Exception: pass

        # REGISTRY phantom cleanup: drop paper legs that are qty-0 or owned elsewhere
        try:
            if _live_reg is not None and 'missing' in locals():
                for s in list(missing):
                    p = state.get('open_positions', {}).get(s) or {}
                    qty0=False
                    try: qty0=float(p.get('quantity',0) or 0) <= 1e-9
                    except Exception: qty0=False
                    other=_live_reg.get_owner(s)
                    if qty0 or (other and other.lower()!='alpha5'):
                        print(f"  [{ts}] RECONCILE (shared): {s} phantom (qty0={qty0} owner={other}) â€” dropping paper")
                        state['open_positions'].pop(s, None)
        except Exception:
            pass
        save_state(state, full=True)
    except Exception as e:
        print(f"  [{ts}] RECONCILE skipped: {e}")


def reconcile_orphans_periodic(state):
    """Lightweight periodic sweep: close any live leg with no paper counterpart.

    Called from the main loop (not only at boot) so a missed exit close can
    never leave a live position stranded. Only closes orphans â€” never opens.
    Telegram is notified mandatorily on every sweep outcome.
    """
    if not (DEMO_LIVE or TESTNET_LIVE):
        return
    ts = datetime.now(timezone.utc).replace(tzinfo=None).strftime('%H:%M:%S')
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
            # LIVE-E003 (shared account): a live leg with no alpha5 paper leg is a
            # SIBLING's position. ALERT ONLY â€” sweeping would close alpha1/2/4/X
            # holdings on every cycle.
            print(f"  [{ts}] PERIODIC (shared): {s} held by another bot â€” ALERT ONLY, no close")
            try: log_event("alpha5", "periodic_shared_alert", {"symbol": s})
            except Exception: pass
    except Exception as e:
        print(f"  [{ts}] PERIODIC SHARED-CHECK skipped: {e}")


# OPS (2026-10-01): DeprecationWarning filter lives HERE, after every import.
# The identical call near the top of this file demonstrably does not hold:
# stderr still grew 137 MB/h with it in place, and nothing in alpha_system
# calls simplefilter/resetwarnings â€” so a third-party import must re-arm
# warnings after that line executes. This placement runs after every import
# has settled. Warnings-only, no behaviour change. Durable fix = migrate
# datetime.now(timezone.utc).replace(tzinfo=None) (a schema change) in a restart window.
warnings.filterwarnings('ignore', category=DeprecationWarning)
# OPS (2026-10-09): re-assert the sklearn `parallel.delayed` UserWarning filter
# HERE, after every import. The identical scoped call near the top of this file
# does not hold: sklearn/joblib imports at lines 37-52 re-arm the filter list
# after it executes — proven by the 3.0 GB stderr flood of that single message
# at ~7 MB/min (sklearn/utils/parallel.py:144). Scoped message+module first so
# only THIS warning is silenced, broad module second as backstop. Warnings-only,
# no strategy/exit/sizing behaviour touched.
warnings.filterwarnings(
    'ignore',
    message=r'.*`sklearn\.utils\.parallel\.delayed` should be used with.*',
    category=UserWarning,
    module=r'sklearn\.utils\.parallel',
)
warnings.filterwarnings('ignore', category=UserWarning, module='sklearn')
# OPS (2026-10-09, part 2): the filter above does NOT hold at runtime.
# Fresh-process measurement: 7,494 identical warnings / 5.5 min (0.43 MB/min)
# with the filters in place. Cause, read in sklearn/utils/parallel.py: the
# `delayed`-outside-Parallel warn fires per-predict, and concurrent predict
# threads run `catch_warnings()+resetwarnings()` which wipes the global filter
# list mid-flight (race) — plus any third-party `simplefilter('always')`
# prepends ahead of our ignores. Filters are therefore advisory only here.
# This showwarning guard drops the single cosmetic message at the final
# dispatch point instead, which no filter-list mutation can bypass. Delegates
# every non-matching warning to the original handler. Warnings-only.
_orig_showwarning = warnings.showwarning


def _alpha_silence_sklearn_delayed(message, category, filename, lineno,
                                   file=None, line=None):
    try:
        if (issubclass(category, UserWarning)
                and 'sklearn.utils.parallel.delayed' in str(message)):
            return
    except Exception:
        pass
    return _orig_showwarning(message, category, filename, lineno, file, line)


warnings.showwarning = _alpha_silence_sklearn_delayed


def _install_crash_handling():
    """Make logging failures survivable and every crash attributable.

    2026-12-13: the disk filled, `print()` raised OSError, the except-handler
    printed the error and raised again, and the process died with an empty
    stderr. Trading must never depend on a write to stdout succeeding.
    """
    from log_maintenance import install_stream_guard, free_mb
    def _note():
        _record_crash('stdout-write-failed (disk full?)')
    for name in ('stdout', 'stderr'):
        setattr(sys, name, install_stream_guard(getattr(sys, name, None), on_error=_note))
    mb = free_mb(CRASH_LOG.parent)
    if mb < 512:
        try:
            print(f"  WARNING: only {mb:.0f} MB free on C: - logging may be lost", file=sys.stderr)
        except Exception:
            pass


def _record_crash(reason: str):
    """Append a crash record without relying on stdout."""
    import traceback
    try:
        with open(CRASH_LOG, 'a', encoding='utf-8') as fh:
            fh.write(f"\n[{datetime.now(timezone.utc).isoformat()}] {reason}\n")
            fh.write(traceback.format_exc())
    except Exception:
        pass


def main():
    _install_crash_handling()
    ap = argparse.ArgumentParser(description='Alpha 5 Dry Mode Runner')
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
        print("Kill flag set. The running Alpha 5 daemon will flatten all open positions "
              "and enter COOL (no new entries). Send /disarm to re-arm.")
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
        print(f"Alpha5 DRY (SIM) stake={args.stake*100:g}% x {args.leverage:g}x | equity ${s['equity']:,.2f} | "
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
        print("  âš ï¸  KILL SWITCH ARMED â€” runner is COOL (no new entries). Send /disarm to re-arm.")
    # LIVE-E003: size from the live account balance. Uses totalMarginBalance, not
    # available margin, which shrinks whenever a sibling bot locks margin.
    if DEMO_LIVE:
        try:
            from demo_trader import get_account_equity
            _bal = get_account_equity()
            if _bal is not None:
                state['capital'] = _bal
                state['equity'] = _bal
                state['live_peak_equity'] = max(float(state.get('live_peak_equity') or 0), float(_bal))
                if state.get('total_trades', 0) == 0:
                    state['peak_equity'] = _bal
                    state['start_capital'] = _bal
                    state['max_drawdown'] = 0.0
                print(f"  Live equity sourced from exchange: ${float(_bal):,.2f}")
        except Exception as e:
            print(f"  WARNING: Could not fetch live balance for sizing: {e}")
    # Load meta-labeler
    meta_model, meta_threshold, meta_features = load_meta_labeler()
    # ALPHA5-E001: operator spec t=0.61 wins over the artifact-stored 0.59.
    meta_threshold = META_THRESHOLD
    if meta_model:
        print(f"  Meta-labeler: LOADED (threshold={meta_threshold:.2f} ALPHA5-E001 override, features={len(meta_features) if meta_features else '?'})")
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
    print("  ALPHA 5 DRY MODE RUNNER - TRIPLE-BARRIER (TP/SL/TIMEOUT)")
    print("=" * 60)
    print(f"  Assets:   {' + '.join([s.replace('USDT','') for s in ASSETS])} (60s polls, {len(ASSETS)} assets)")
    print(f"  Group:    {ALPHA5_GROUP}")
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
    try:
        main()
    except KeyboardInterrupt:
        pass
    except BaseException:
        _record_crash('fatal: unhandled exception in main()')
        raise


