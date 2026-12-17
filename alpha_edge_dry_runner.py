#!/usr/bin/env python3
"""ALPHA EDGE DRY MODE RUNNER - triple-barrier with E1 day-type entry gate.

Clone of alpha7_dry_runner.py (2026-10-12) re-targeted for the ALPHA EDGE
strategy frozen by scripts/edge_freeze.py -> models/edge_replay_findings.json.

Engine: momentum-K60 direction, H=150 hold, TP 3.0% / SL 2.0% market barriers,
TIMEOUT at bar 150. Entries ONLY while trailing-24h BTC 1m-close return < -0.2%
(E1 day-type gate, scripts/edge_gate.py) — exits always resolve regardless.
Meta-labeler threshold 0.71. $20 synthetic base, 25% margin x 10x staking.

Paper-only by default: DEMO_LIVE/TESTNET_LIVE are gated by USE_LIVE and
TRADING_MODE=live (set by start_stack.ps1), so standalone runs never place
live orders on the shared account.

Credibility: real-market resolution only â€” no synthetic flip.
Exchange: testnet spot (testnet.binance.vision/api/v3) when BINANCE_USE_TESTNET=true.
"""

import sys, os, json, csv, time, signal, argparse, tempfile, threading
import warnings
# OPS: silence DeprecationWarning (datetime.utcnow etc). Unfiltered, these flood
# stderr at ~1.2GB and starve worker threads (MemoryError). Warnings-only, no
# behaviour change. Full utcnow->now(timezone.utc) migration is a separate,
# schema-affecting change â€” do it in a restart window, not here.
warnings.filterwarnings('ignore', category=DeprecationWarning)
from pathlib import Path
from datetime import datetime, timezone
import requests
import joblib
import numpy as np
try:
    import live_position_registry as _live_reg
except Exception:
    _live_reg = None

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

_LOCK = _ensure_single_instance('alpha_edge_dry_runner')
# Deploy guard only: the test suite imports this module with live processes
# running (mutex held). 'pytest' is never imported by production runners.
if _LOCK is None and 'pytest' not in sys.modules:
    print("ERROR: another alpha_edge_dry_runner instance is already running â€” refusing to start a duplicate.")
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
    from scripts.regime import record as record_regime  # shared classifier
except Exception:
    record_regime = None
# ALPHA EDGE (2026-10-12): frozen edge params + day-type gate. Backed by
# scripts/edge_freeze.py -> models/edge_replay_findings.json (OOS replay study).
try:
    from scripts.edge_config import (GATE_BTC_24H, TP_PCT, SL_PCT, TIMEOUT_BARS)
    from scripts.edge_gate import btc_ret_24h_from_closes as _edge_btc24
    from scripts.edge_gate import btc_vol_24h_from_closes as _edge_btcvol
    from scripts.edge_gate import is_armed as _edge_armed_pure
except Exception as _edge_imp_err:
    print(f"  WARNING: edge config/gate import failed: {_edge_imp_err}")
    GATE_BTC_24H = -0.002       # edge_config fallbacks (mirror the shipped cell)
    TP_PCT = 0.03
    SL_PCT = 0.02
    TIMEOUT_BARS = 150
    def _edge_btc24(closes, bars=1440):
        if closes is None or len(closes) <= bars:
            return None
        past = closes[-1 - bars]
        return None if past <= 0 else (closes[-1] - past) / past
    def _edge_btcvol(closes, bars=1440):
        return None
    def _edge_armed_pure(ret, thr):
        return ret is not None and ret < thr
EDGE_SLIP_RATE = 0.0015  # E7: replay/observed live-vs-paper fill wedge per RT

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

# Shared live account â€” alpha7 uses same live.env as 8/x (unified live fleet)
try:
    _p7b = Path(__file__).resolve().parent / 'live.env'
    if _p7b.exists() and os.environ.get('ALPHA_ENABLE_LIVE') == '1':
        for _lb in _p7b.read_text().splitlines():
            if _lb.strip() and not _lb.strip().startswith('#') and '=' in _lb:
                _kkb,_vvb=_lb.split('=',1); _kkb=_kkb.strip(); _vvb=_vvb.strip()
                if _kkb in ('BINANCE_API_KEY','BINANCE_API_SECRET') and _vvb:
                    os.environ[_kkb]=_vvb
        os.environ['BINANCE_USE_LIVE']='true'
        os.environ['BINANCE_DEMO_LIVE']='false'
        # Reload binance_config so USE_LIVE picks up new env (module already cached)
        try:
            import binance_config as _bc7
            import importlib
            importlib.reload(_bc7)
        except Exception:
            pass
except Exception:
    pass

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

# ALPHA_EDGE live enabled when USE_LIVE && TRADING_MODE=live (start_stack.ps1 live block)
# else paper-only. Was forced False for E001 sharing with Alpha3/4; now gated.
from binance_config import USE_LIVE as _USE_LIVE
from binance_config import leverage_targets
TRADING_MODE_LIVE = os.getenv("TRADING_MODE", "testnet").lower() == "live"
DEMO_LIVE = bool(_USE_LIVE and TRADING_MODE_LIVE)
TESTNET_LIVE = False
# ensure live imports are present when gated live flips on (BINANCE_DEMO_LIVE=false in live mode skips import above)
if DEMO_LIVE and place_market_order is None:
    try:
        from demo_trader import place_market_order, place_limit_order, set_leverage_all, set_leverage
    except Exception as e:
        import traceback as _tb
        _DEMO_IMPORT_ERR = f"{e}\n{_tb.format_exc()}"
        DEMO_LIVE = False

BOT_ID = 'ALPHA_EDGE'
STRATEGY_ID = 'ALPHA_EDGE'
CONFIG_EPOCH = 'ALPHA_EDGE-E001'


def _notify(text):
    try:
        send_message(text, bot='alpha_edge')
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
    # open." This function previously had NO ownership guard of any kind â€” any
    # caller could close any symbol on the shared account. Two checks now:
    #   1) only this bot's own paper legs (or its own in-flight closes);
    #   2) registry ownership, when a live owner is recorded.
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
    try:
        if globals().get('SHARED_ACCOUNT') and _live_reg is not None:
            _own = _live_reg.get_owner(symbol)
            _caller = globals().get('BOT_ID', '')
            if _own and isinstance(_caller, str) and _caller and _caller.lower() != _own.lower():
                return (None, None, None, 'REFUSED: live owned by %s' % _own)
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
    _tune_cache["mtime"] = None
    print(f"  tune saved (alpha_edge): threshold={t} reason={payload['reason'][:80]}")


def _tuned_threshold(default):
    """Per-cycle threshold override from the tune file (None-safe)."""
    try:
        mt = os.path.getmtime(TUNE_FILE)
    except OSError:
        return default
    if _tune_cache["mtime"] != mt:
        try:
            tj = json.loads(Path(TUNE_FILE).read_text())
            _tune_cache["threshold"] = float(tj.get("threshold", default))
        except Exception:
            return default
        _tune_cache["mtime"] = mt
        print(f"  tune active (alpha_edge): threshold={_tune_cache['threshold']}")
    v = _tune_cache["threshold"]
    return v if v is not None else default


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
                _notify("\U0001F534 <b>TRADING PAUSED</b> - Alpha Edge: no new entries. Open positions still resolve.")
                try: log_event("alpha_edge", "trading_paused", {"via": "telegram"})
                except Exception: pass
            elif action == 'start' and not state.get('trading_enabled', True):
                state['trading_enabled'] = True
                print(f"  [{ts}] TRADING RESUMED via Telegram")
                _notify("\U0001F7E2 <b>TRADING RESUMED</b> - Alpha Edge active.")
                try: log_event("alpha_edge", "trading_resumed", {"via": "telegram"})
                except Exception: pass
            elif action == 'kill' and not state.get('kill_armed', False):
                engage_kill_switch(state)
            elif action == 'disarm' and state.get('kill_armed', False):
                disarm_kill_switch(state)
            elif action == 'tune':
                _apply_tune(params if isinstance(params, dict) else {})
            elif action == 'halt_live' and state.get('live_trading_enabled', True):
                state['live_trading_enabled'] = False
                print(f"  [{ts}] LIVE HALT via Telegram â€” live entries paused")
                _notify("\U0001F6D1 <b>LIVE HALT</b> - Alpha Edge live entries paused. Send /go_live to re-arm.")
                try: log_event("alpha_edge", "live_halt", {"via": "telegram"})
                except Exception: pass
            elif action == 'go_live' and not state.get('live_trading_enabled', True):
                state['live_trading_enabled'] = True
                if USE_LIVE:
                    try:
                        from demo_trader import get_account_equity
                        bal = get_account_equity()
                        if bal is not None:
                            state['live_session_start'] = float(bal)
                    except Exception:
                        pass
                print(f"  [{ts}] LIVE GO via Telegram â€” live entries re-armed")
                _notify("\U0001F7E2 <b>LIVE GO</b> - Alpha Edge live entries re-armed.")
                try: log_event("alpha_edge", "live_go", {"via": "telegram"})
                except Exception: pass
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
            'exit_time': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        }
        state['trades'].append(trade)
        log_trade(trade, state)
        if DEMO_LIVE or TESTNET_LIVE:
            try:
                from demo_trader import cancel_algo_orders
                if DEMO_LIVE:
                    cancel_algo_orders(s)
                _, _kderr, _, _kterr = _close_live_position(s)
                if _kderr or _kterr:
                    _pc = state.setdefault('pending_live_close', {})
                    _e = _pc.get(s, {'retries': 0})
                    _e['retries'] += 1
                    _e['last_reason'] = 'KILL'
                    _e['direction'] = direction
                    _e['qty'] = pos.get('quantity', 0)
                    _pc[s] = _e
                else:
                    _release_claim(s, 'alpha_edge')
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
        _notify(f"ðŸ›‘ <b>KILL SWITCH ENGAGED</b> â€” Alpha Edge: {closed} position(s) CLOSED (once), "
                f"kill PnL ${kill_pnl:+,.2f}. Runner in COOL. Send /disarm to re-arm.")
    else:
        _notify(f"ðŸ›‘ <b>KILL SWITCH ENGAGED</b> â€” Alpha Edge: no open positions. Runner in COOL.")
    print(f"  [{ts}] KILL SWITCH ENGAGED â€” {closed} closed, kill PnL ${kill_pnl:+,.2f}, runner COOL")
    try: log_event("alpha_edge", "kill_switch_engaged", {"closed": closed, "kill_pnl": round(kill_pnl, 2), "equity_after": round(equity_after, 2)})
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
    _notify("ðŸŸ¢ <b>KILL SWITCH DISARMED</b> â€” Alpha Edge trading re-enabled.")
    print(f"  KILL SWITCH DISARMED â€” trading re-enabled")
    try: log_event("alpha_edge", "kill_switch_disarmed", {})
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
STATE_FILE = DATA_DIR / 'alpha_edge_state.json'
TRADE_LOG = DATA_DIR / 'alpha_edge_trades.csv'
EQUITY_LOG = DATA_DIR / 'alpha_edge_equity.csv'
CMD_FILE = DATA_DIR / 'alpha_edge_cmd.json'
KILL_FILE = DATA_DIR / 'alpha_edge_kill.flag'
KILL_LOG = DATA_DIR / 'alpha_edge_kill_log.csv'
TUNE_FILE = DATA_DIR / 'alpha_edge_tune.json'  # Omega/dashboard threshold override
FLATTEN_ON_SHUTDOWN = True  # systemctl stop / SIGTERM flattens all open positions

# Shared price cache for watcher thread
_watcher_prices = {}

from binance_config import (BINANCE_API_BASE, ALPHA3_ASSETS,
                            ALPHA7_ASSETS as ALPHA_EDGE_ASSETS,
                            ALPHA7_GROUP as ALPHA_EDGE_GROUP, USE_LIVE)
# Trading mode switch: testnet (default) or live
TRADING_MODE = os.getenv("TRADING_MODE", "testnet").lower()
if TRADING_MODE == "live":
    BINANCE_FAPI_BASE = "https://fapi.binance.com"
else:
    BINANCE_FAPI_BASE = "https://testnet.binancefuture.com"
ASSETS = ALPHA_EDGE_ASSETS
assert set(ASSETS) <= set(ALPHA3_ASSETS), "Alpha Edge universe must stay within the shared 54-symbol universe"
API = BINANCE_API_BASE
INTERVAL = 10  # 10s polls -> 6x more responsive (was 60s); bulk/parallel fetch keeps cycle <5s for <10s Telegram<->Binance sync

K = 60
H = TIMEOUT_BARS  # EDGE freeze: vertical barrier 150 x 1m bars (was alpha7's H=100)
# BARS-UNIT FIX (2026-10-06, fleet-wide). H is a 1m-BAR count (price_history is
# 1m klines) and the label surface uses H=100 bars, but age was counted in POLLS
# (seconds // INTERVAL with INTERVAL=10), so "bar 100" resolved at 16.7 min - a
# 6x shorter vertical barrier than the surface alpha7 is scored against.
BAR_SECONDS = 60
HOLD_SECONDS = H * BAR_SECONDS
# FEAT-E002: keep the entry bar reachable for a full H-bar hold.
_FEATURE_BARS = 200
# EDGE: the day-type gate needs 24h of BTC 1m closes (1440 bars) in memory, so
# the per-symbol window must be >=1441 even though features only use 200.
# 2026-10-12: raised floor 1500 -> 2160 (36h) so the FORWARD outcome resolver can
# recompute the trailing-24h vol regime for any signal whose resolution lags the
# live buffer (1440 lookback + up to ~12h of resolver lag/downtime margin).
_HISTORY_BARS = 2160
_FEATURE_WINDOW = max(200, 2 * H + 1, _HISTORY_BARS)
WARMUP = H + 10
MAX_CONSEC = 5  # fleet standard (was 6): 5 consecutive losses -> 50-bar cooldown
COOLDOWN = 50
# Risk strategy (DD-scaled sizing + halt gate; thresholds mirror analytics.RISK_THRESHOLDS)
RISK_DD_WARN = 0.05       # DD at which stake starts scaling down
RISK_DD_CRITICAL = 1.00    # LIVE (fleet): live entries halt only at 100% drawdown (matches alpha1/2/4/5/8/X; exits always resolve).
RISK_STAKE_FLOOR = 0.05   # minimum effective stake_pct (5% margin)
RISK_MAX_TRADE_RISK = 0.075  # max equity fraction risked per trade (4%; 9%x20x@SL1.5% = 2.7% passes)
MAX_OPEN_POSITIONS = 50  # OPERATOR 2026-10-07: max 50 concurrent (was 20).
CAP = 20.0  # OPERATOR 2026-10-07: base +$10 (was 10.0)
STAKE_PCT = 0.25  # MC-E001b user-raised: $12 notional/trade (1.20x), was 0.015 (0.30x)
STAKE_PCT_TESTNET = 0.25  # MC-E001b user-raised: $12 notional/trade (1.20x), was 0.015 (0.30x)
LEVERAGE = 10.0  # fleet standard 10x, 25% compounding stake (operator 2026-10-07)
# Per-symbol leverage overrides. Demo futures rejects some symbols at high leverage
# (e.g. BICOUSDT rejects 20x -> ERROR 400). Those symbols are capped here; all others
# use --leverage.
LEV_OVERRIDE = {}
FEE_RATE = 0.0005  # 0.05% taker fee per fill (feeTier 0 LIVE USDâ“ˆ-M) â€” fee = qty*(entry+exit)*FEE_RATE = 0.10% round-trip
WIN_PCT = TP_PCT  # EDGE freeze: TP 3.0% (replay OOS-chosen; alpha7 was 2.0%)
# Labels were generated at TP3%/SL1.5%; runtime now matches the tape-verified
# edge cell, which the replay measured positive NET of fee+slip.
LOSS_PCT = -SL_PCT  # EDGE freeze: SL 2.0% (alpha7 was -1.5%)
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
# EDGE freeze: model gate 0.71 (matches the alpha7 tune the edge replay was
# measured on; stricter than alpha1-style 0.63 defaults).
META_THRESHOLD = 0.71
_EDGE_META_OVERRIDE = True
# FIX-E001 directional meta-labeler: artifact-driven expected-value inputs.
_META_EV = {'win_pct': None, 'loss_pct': None, 'cost_rt': None}
_META_IS_DIR = False
# FIX-E001 directional meta-labeler: artifact-driven expected-value inputs.

# --- AUDIT MODE ---
# Forensic guard (Phoenix 419 audit complete 2026-09-15). Default False so
# Alpha Edge runs with AUDIT_MODE=False. Set True only to freeze Alpha Edge
# read-only during a future approved audit.
AUDIT_MODE = False
# --------------------

_orderbook_cache = {}  # {symbol: {'bookTicker': {...}, 'depth': [...], 'ts': timestamp}}

def get_orderbook(symbol):
    """Fetch bookTicker top-of-book. Depth levels dropped (unify O-0):
    shared artifact's 36 features are OHLCV-only, ob guard never fires.
    Returns dict or None."""
    global _orderbook_cache
    now = time.time()
    # Shared futures tape first (rate-limit fix): fresh snapshot, no HTTP.
    snap = _read_tape(symbol)
    if snap:
        b = snap.get('book')
        if isinstance(b, dict) and b.get('bid') is not None and b.get('ask') is not None:
            return {'bookTicker': {'bidPrice': str(b['bid']), 'askPrice': str(b['ask']),
                                   'bidQty': str(b.get('bid_qty', 0)), 'askQty': str(b.get('ask_qty', 0))},
                    'ts': snap.get('ts', now)}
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
        r1 = requests.get(f"{API}/ticker/bookTicker", params={'symbol': symbol}, timeout=5)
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
        model = model_data['model']
        threshold = model_data.get('threshold', META_THRESHOLD)
        features = model_data.get('features')
        _w = model_data.get('win_pct')
        _l = model_data.get('loss_pct')
        _c = model_data.get('cost_rt')
        _META_EV.update(win_pct=(float(_w) if _w is not None else None),
                       loss_pct=(float(_l) if _l is not None else None),
                       cost_rt=(float(_c) if _c is not None else None))
        _META_IS_DIR = True if (model_data.get('win_pct') is not None or
                                (isinstance(model_data.get('label_info'), dict) and
                                 model_data['label_info'].get('net_adjust'))) else False
        print(f"  [meta-labeler] loaded (t={threshold:.2f})")
        return (model, threshold, features)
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
        'price_history': {}, 'open_positions': {}, 'trades': [],
        'pending_live_close': {},
        'regime': 'UNKNOWN', 'regime_confidence': 0.0,
        'consecutive_losses': 0, 'cooldown_remaining': 0,
        'total_trades': 0, 'total_wins': 0, 'total_losses': 0,
        'last_update': None, 'start_time': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        'trading_enabled': True,
        'live_trading_enabled': True,
        'kill_armed': False,
        'best_return_pct': 0.0,
        'worst_drawdown_pct': 0.0,
        'start_capital': CAP, 'stake_pct': None, 'leverage': None,
    }


def reconcile_live_positions(state):
    """Sync state with the shared live account (one positionRisk call).
    Shared-book rule: NEVER adopt a live position this bot did not open â€”
    it belongs to a sibling bot. Own positions are managed by the barrier
    loop; strangers are only logged and skipped.
    """
    if not DEMO_LIVE:
        return state

    print("  [SYNC] Synchronizing open positions with Binance Live account...")
    try:
        from demo_trader import get_live_holdings
        holdings = get_live_holdings()
        if holdings is None:
            print("  [SYNC] reconcile skipped: account query failed (ban/unknown)")
            return state
        for s in ASSETS:
            amt = holdings.get(s, 0.0)
            if abs(amt) > 1e-9 and s not in state['open_positions']:
                print(f"  [SYNC] {s} held live by sibling ({amt:+g}) â€” shared book, skipping")
    except Exception as e:
        print(f"  [SYNC] Reconciliation failed: {e}")

    return state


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
                try: log_event("alpha_edge", "stake_migrated", {"old_stake": saved.get('stake_pct'), "new_stake": stake_pct, "old_lev": saved.get('leverage'), "new_lev": leverage, "equity": round(saved.get('equity',0),2), "trades": saved.get('total_trades',0)})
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
                          f"{_w}W/{_l}L from recorded trades")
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
    
    # SYNC: Import orphaned positions from Binance Live account
    state = reconcile_live_positions(state)
    
    return state


_save_counter = 0

def save_state(state, full=False):
    """Atomic state write (unify O-0 slimdown): compact JSON, fsync on
    full/event saves or every 6th cycle. Trades list capped at 200
    (CSV ledger is source of truth; marker guards legacy W/L backfill)."""
    global _save_counter
    _save_counter += 1
    do_fsync = full or (_save_counter % 6 == 0)
    state['last_update'] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    if isinstance(state.get('trades'), list) and len(state['trades']) > 200:
        state['trades'] = state['trades'][-200:]
        state['_trades_capped'] = True
    # Atomic write: write to a temp file in the same directory then os.replace.
    # Previously this truncated the state file in place, so a crash mid-write
    # (or the bot/reconciler reading during truncate) saw a truncated/corrupt
    # JSON and load_state hard-failed, silently resetting the trading DB.
    fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix='.alpha_edge_state.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(state, fh, separators=(',', ':'), default=str)
            fh.flush()
            if do_fsync:
                os.fsync(fh.fileno())
        # Windows: os.replace fails with WinError 5 when another process
        # (dashboard, old unified shutting down, AV indexer) holds the
        # destination open. Retry with backoff instead of crashing on boot.
        for _attempt in range(8):
            try:
                os.replace(tmp, STATE_FILE)
                break
            except PermissionError:
                if _attempt == 7:
                    raise
                time.sleep(0.05 * (2 ** _attempt))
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
        w.writerow([datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), f"{state['equity']:.2f}", f"{eff:.2f}",
                    state['total_trades'], f"{wr:.1f}", state['cooldown_remaining']])


_FUTURES_TAPE = 'futures'
_TAPE_MAX_AGE = 25  # seconds; older/missing tape falls back to direct fetch
# HTTP-FALLBACK CIRCUIT BREAKER (2026-09-28): a stale shared feed must not turn
# the direct per-symbol fetch into an API flood (alpha5 re-banned the IP in 3
# min doing exactly that). After _FB_FAIL_MAX consecutive failures, disable the
# direct path for _FB_COOLDOWN_S so the bot degrades to "no price, skip".
_FB_FAIL_MAX = 3
_FB_COOLDOWN_S = 300
_fb_state = {'fails': 0, 'open_until': 0.0}


def _read_tape(symbol):
    """Fresh shared-tape snapshot dict or None (rate-limit fix).

    One futures-tape daemon serves all bots; runners read instead of
    re-fetching identical klines. Stale/missing/corrupt snapshots fall
    through to direct fetch â€” a dead feed degrades, never stalls.
    """
    import json as _json
    import time as _t
    try:
        p = DATA_DIR / 'price_tape' / _FUTURES_TAPE / f"{symbol}.json"
        snap = _json.loads(p.read_text())
    except Exception:
        return None
    if not isinstance(snap, dict):
        return None
    try:
        if _t.time() - float(snap.get('ts', 0)) > _TAPE_MAX_AGE:
            return None
    except Exception:
        return None
    return snap


def get_ohlcv(symbol):
    """Latest 1m kline: shared futures tape first, direct fetch fallback."""
    snap = _read_tape(symbol)
    if snap:
        o = snap.get('ohlcv')
        if isinstance(o, dict) and o.get('close') is not None:
            try:
                return {'open': float(o['open']), 'high': float(o['high']),
                        'low': float(o['low']), 'close': float(o['close']),
                        'volume': float(o.get('volume', 0.0)),
                        'close_time': o.get('close_time', 0)}
            except Exception:
                pass
    try:
        # BAN-SAFE (2026-09-28): no direct HTTP for paper runners. Shared
        # tapes are served by pricefeed; paper fallback per symbol per cycle
        # sustained the -1003 bans freezing LIVE on this IP. Live runners
        # keep the fallback so exits still resolve if a feed dies â€” but it is
        # circuit-broken so a stale feed can't flood the API (the alpha5
        # 2026-09-28 re-ban: 75 symbols x 2 calls x 6 cycles/min = ~900/min).
        if not (globals().get('DEMO_LIVE', False) or globals().get('TESTNET_LIVE', False)):
            return None
        if time.time() < _fb_state['open_until']:
            return None
        r = requests.get(f"{API}/klines", params={'symbol': symbol, 'interval': '1m', 'limit': 1}, timeout=5)
        if r.status_code != 200:
            _fb_state['fails'] += 1
            if _fb_state['fails'] >= _FB_FAIL_MAX:
                _fb_state['open_until'] = time.time() + _FB_COOLDOWN_S
                print(f"  HTTP-fallback circuit OPEN for {_FB_COOLDOWN_S}s "
                      f"(HTTP {r.status_code}, feed stale) â€” no direct fetches until it closes")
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
    """True when the risk halt engages (dd >= critical). Exits always resolve."""
    return current_drawdown(state) >= RISK_DD_CRITICAL


# ---------------------------------------------------------------------------
# LIVE GUARDS (ALPHA_EDGE-E002): native TP/SL brackets, heat caps,
# live DD kill-switch. All pure/testable; exchange calls happen only in the
# wiring below, gated on ALPHA_EDGE_LIVE. Paper path untouched.
# ---------------------------------------------------------------------------
LIVE_MAX_NOTIONAL_PCT = 1.10  # OPERATOR 2026-10-11: raised from 1.0 so a $20-base ticket
                              # (20*0.25*10 = $50 notional) clears against the ~$48 live
                              # balance. At 1.0 EVERY entry was HEAT-SKIPPED because one
                              # ticket ($50) exceeded the whole account. Aggregate exposure
                              # is still bounded by MAX_OPEN_POSITIONS and, decisively, by
                              # the live margin guard (~$5 margin/ticket), so only ~9
                              # concurrent positions are fundable on a $48 balance.
LIVE_DD_HALT_PCT = 0.08       # halt live entries at -8% session DD (manual re-arm)
LIVE_WATCHER_SECS = 5         # fast-path watcher cadence (exits + bracket repair)
_EXIT_LOCK = threading.Lock()  # serializes exits+booking (main cycle vs watcher)


def compute_bracket(entry, direction):
    """(tp, sl) matching the entry barrier code (TP WIN_PCT / SL 1.5%).

    Derived from the module constants so the helper can never drift from the
    barrier the entry path actually writes (was hardcoded 2.5%/1.5% while
    WIN_PCT was 3.0%).
    """
    entry = float(entry)
    if direction == 'short':
        return entry * (1 - WIN_PCT), entry * (1 - LOSS_PCT)
    return entry * (1 + WIN_PCT), entry * (1 + LOSS_PCT)


def bracket_close_side(direction):
    """Both bracket legs close against the entry direction (reduce-only)."""
    return 'SELL' if direction == 'long' else 'BUY'


def live_entry_gate(state, symbol, notional, live_equity=None):
    """Live-only entry gates. Returns (ok_bool, reason_str). Pure."""
    if symbol in state.get('open_positions', {}):
        return False, f"ONEPOS-SKIP {symbol}: already open â€” no pyramiding"
    if USE_LIVE and not state.get('live_trading_enabled', True):
        return False, "LIVE-HALT-SKIP: live entries halted (DD kill-switch) â€” re-arm via cmd"
    eq = float(live_equity) if live_equity else float(state.get('capital', CAP) or CAP)
    if eq > 0 and float(notional) > eq * LIVE_MAX_NOTIONAL_PCT:
        return False, (f"HEAT-SKIP {symbol}: notional ${float(notional):,.2f} > "
                       f"{LIVE_MAX_NOTIONAL_PCT:.0%} of equity ${eq:,.2f}")
    return True, ""


def live_dd_tripped(live_equity, session_start, pct=LIVE_DD_HALT_PCT):
    """True when live equity fell pct below session start. Pure."""
    try:
        live_equity = float(live_equity)
        session_start = float(session_start)
    except (TypeError, ValueError):
        return False
    if session_start <= 0:
        return False
    return (live_equity / session_start - 1.0) <= -abs(float(pct))


_CLAIM_TTL = 180  # seconds: a claim outlives crashes but never wedges a symbol


def _claims_file():
    return DATA_DIR / 'live_entry_claims.json'


def _claim_symbol(s, bot, ttl=_CLAIM_TTL):
    """Atomic claim-and-verify: True only if WE own the symbol now.

    Shared-account entry lock: exactly one live bot may open a symbol at a
    time. Writes our claim, re-reads, and yields on a lost race. A foreign
    claim older than ttl is treated as crashed-owner debris and taken over.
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
    mine = claims.get(s)
    if isinstance(mine, dict) and mine.get('bot') not in (None, bot):
        try:
            if now - float(mine.get('time', 0)) < ttl:
                return False
        except Exception:
            return False
    claims[s] = {'bot': bot, 'time': now}
    try:
        tmp = cf.with_suffix('.tmp')
        tmp.write_text(_json.dumps(claims))
        _os.replace(tmp, cf)
    except Exception:
        return False
    try:
        back = _json.loads(cf.read_text()).get(s, {})
        return back.get('bot') == bot
    except Exception:
        return False


def _release_claim(s, bot):
    """Drop our claim (post-close). Never touches a sibling's claim."""
    import os as _os
    import json as _json
    cf = _claims_file()
    try:
        claims = _json.loads(cf.read_text()) if cf.exists() else {}
    except Exception:
        return
    if not isinstance(claims, dict):
        return
    if isinstance(claims.get(s), dict) and claims[s].get('bot') == bot:
        claims.pop(s, None)
        try:
            tmp = cf.with_suffix('.tmp')
            tmp.write_text(_json.dumps(claims))
            _os.replace(tmp, cf)
        except Exception:
            pass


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
        # MASTER HALT SWITCH: the time filter is an entry throttle, so it is
        # bypassed entirely when halts are disabled.
        from scripts.halt_control import halts_enabled as _halts_on3
        if not _halts_on3():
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


_edge_gate_log = {'last_armed': None, 'last_ret': None, 'last_thr': None}


def _edge_gate_armed(state):
    """E1 day-type entry gate. Returns (armed, btc_ret_24h, threshold).

    Entries ONLY when trailing-24h BTC 1m-close return < threshold (frozen from
    the OOS replay; models/edge_replay_findings.json). EXITS are unaffected --
    the gate filters entries, never open positions. Fail-closed: without 24h of
    BTC closes the gate is NOT armed (a gated strategy must not trade blind).

    Operator override dry_data/edge_gate.json:
        {"enabled": false}              -> always armed (manual control)
        {"threshold": -0.005}           -> override the frozen threshold
        {"enabled": false, ...}         -> both honored, disable wins
    Missing/corrupt file -> frozen threshold, enabled. NOTE: unlike safety
    throttles (time filter, DD halt), the day-type gate is the STRATEGY and is
    deliberately NOT bypassed by the MASTER HALT SWITCH -- halts being disabled
    restores drawdown/cooldown throttles, but it must not re-enable entries on
    up-days. Operator takes manual control via edge_gate.json enabled=false.
    """
    thr = GATE_BTC_24H
    try:
        cfg = json.loads((DATA_DIR / 'edge_gate.json').read_text())
        if not cfg.get('enabled', True):
            _edge_gate_log.update(last_armed=True, last_thr=thr, last_ret=None)
            return True, None, thr
        t = cfg.get('threshold')
        if isinstance(t, (int, float)):
            thr = float(t)
    except Exception:
        pass
    ph = state.get('price_history', {}).get('BTCUSDT', [])
    try:
        closes = [float(c['close']) for c in ph if isinstance(c, dict) and c.get('close')]
    except Exception:
        closes = []
    ret = _edge_btc24(closes) if len(closes) > 1440 else None
    armed = _edge_armed_pure(ret, thr)
    _edge_gate_log.update(last_armed=armed, last_ret=ret, last_thr=thr)
    return armed, ret, thr


_alloc_cache = {'ts': 0, 'targets': None}


def _allocation_slots(bot):
    """Kelly slot cap for this bot from portfolio_targets.json (Edge 3).

    Cached 60s so the allocator's daily recompute (and a manual edit)
    takes effect without restart. Returns None = no constraint.
    Missing/disabled/corrupt file = fail-open (trade normally).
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


_pf_cache = {'ts': 0, 'veto': False, 'reason': ''}


def _portfolio_gate():
    """Fund-level veto from portfolio_state.json + kill flag (Edge 6).

    Returns (vetoed: bool, reason: str). Cached 60s. Kill flag present and
    active => veto everything (fail-closed). Missing/disabled/corrupt state
    => no veto (fail-open). Never touches the network.
    """
    try:
        # MASTER HALT SWITCH (2026-09-29, "COMPLETELY REMOVE HALTING").
        try:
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
                    # OWNERSHIP SPLIT (2026-09-29): entry cap uses BOT-OWNED
                    # notional only â€” see alpha5 for the full rationale.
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
    flight window between decision and the owner's state save).

    A paper-only sibling must NOT count: only defer when the registry
    confirms that sibling owns the live position. Otherwise a paper leg
    masks a genuinely unmanaged live leg and suppresses the STRANGER alarm.
    """
    import json as _json
    for _ob, _sf in (('alpha_edge', 'alpha_edge_state.json'),
                     ('alphax', 'alphax_state.json'),
                     ('alpha8', 'alpha8_state.json')):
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


def _alarm_stranger(state, s, ts, bot):
    """Telegram-once alarm for live legs owned by NO bot (no stops!)."""
    _al = state.setdefault('stranger_alerted', [])
    if s in _al:
        return
    _al.append(s)
    print(f"  [{ts}] STRANGER {s}: live leg with no owner â€” NO STOPS, close manually!")
    _notify(f"STRANGER {s}: unmanaged live leg, no stops. Close manually or adopt.")
    try: log_event(bot, "stranger_leg", {"symbol": s})
    except Exception: pass


def _prune_strangers(state, live_syms):
    if state.get('stranger_alerted'):
        keep = set(live_syms or [])
        state['stranger_alerted'] = [x for x in state['stranger_alerted'] if x in keep]


def slip_pct(trigger, fill, direction, kind):
    """Signed exit slippage fraction. Positive = adverse (worse than trigger).

    kind: 'TP' | 'SL' | 'TIMEOUT'. Pure.
    """
    try:
        trigger = float(trigger)
        fill = float(fill)
    except (TypeError, ValueError):
        return 0.0
    if not trigger:
        return 0.0
    if direction == 'long':
        return (trigger - fill) / trigger
    return (fill - trigger) / trigger


def infer_conditional_reason(fill_price, tp, sl, direction):
    """Which native conditional filled? Closest barrier wins. Pure."""
    try:
        fill_price = float(fill_price)
        tp = float(tp)
        sl = float(sl)
    except (TypeError, ValueError):
        return 'SL'
    if direction == 'short':
        return 'TP' if abs(fill_price - tp) <= abs(fill_price - sl) else 'SL'
    return 'TP' if abs(fill_price - tp) <= abs(fill_price - sl) else 'SL'


def live_watcher(state, stop_event):
    """Background thread: watches live exits, slip, bracket repair (live only)."""
    while not stop_event.is_set():
        time.sleep(LIVE_WATCHER_SECS)
        if not (DEMO_LIVE or TESTNET_LIVE):
            continue
        try:
            prices = _watcher_prices
            for s in list(state.get('open_positions', {}).keys()):
                pos = state['open_positions'].get(s)
                if not pos:
                    continue
                direction = pos.get('direction')
                entry = float(pos.get('entry_price', 0) or 0)
                tp = float(pos.get('tp_price', 0) or 0)
                sl = float(pos.get('sl_price', 0) or 0)
                last = prices.get(s)
                if not last or last <= 0:
                    continue
                filled = False
                reason = None
                exit_price = None
                if direction == 'long':
                    if last >= tp:
                        filled, reason, exit_price = True, 'TP', tp
                    elif last <= sl:
                        filled, reason, exit_price = True, 'SL', sl
                else:
                    if last <= tp:
                        filled, reason, exit_price = True, 'TP', tp
                    elif last >= sl:
                        filled, reason, exit_price = True, 'SL', sl
                if filled and exit_price:
                    try:
                        from demo_trader import cancel_symbol_orders
                        cancel_symbol_orders(s)
                    except Exception:
                        pass
                    pct = ((exit_price - entry) / entry) if direction == 'long' else ((entry - exit_price) / entry)
                    trade = {
                        'symbol': s,
                        'direction': direction,
                        'entry_price': entry,
                        'exit_price': exit_price,
                        'resolve': 'market',
                        'pnl_pct': pct,
                        'pnl_dollars': pos['quantity'] * ((exit_price - entry) if direction == 'long'
                                                            else (entry - exit_price)),
                        'reason': reason,
                        'entry_time': pos.get('entry_time'),
                        'exit_time': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                        'probability': pos.get('entry_prob', 0.0),
                        'entry_regime': pos.get('entry_regime', 'UNKNOWN'),
                    }
                    if s in state.get('open_positions', {}):
                        _EXIT_LOCK.acquire()
                        try:
                            state['trades'].append(trade)
                            state['capital'] += trade['pnl_dollars']
                            state['equity'] = state['capital']
                            state['total_trades'] += 1
                            if trade['pnl_dollars'] > 0:
                                state['total_wins'] += 1
                                state['consecutive_losses'] = 0
                            else:
                                state['total_losses'] += 1
                                state['consecutive_losses'] += 1
                            del state['open_positions'][s]
                        finally:
                            _EXIT_LOCK.release()
                        try:
                            log_trade(trade, state)
                            notify_trade_close(trade, state, bot='alpha_edge')
                            log_event("alpha_edge", "trade_close", {
                                "symbol": s,
                                "direction": direction,
                                "reason": reason,
                                "pnl_pct": round(pct, 6),
                                "pnl_dollars": round(trade['pnl_dollars'], 2),
                                "equity": round(state['equity'], 2)
                            })
                        except Exception:
                            pass
                        print(f"  [{datetime.now(timezone.utc).replace(tzinfo=None).strftime('%H:%M:%S')}] WATCHER CLOSE {s}: {reason} | "
                              f"PnL {pct:+.2%} (${trade['pnl_dollars']:+,.2f}) | Equity ${state['equity']:,.2f}")
        except Exception as e:
            try:
                print(f"  [{datetime.now(timezone.utc).replace(tzinfo=None).strftime('%H:%M:%S')}] WATCHER ERROR: {e}")
            except Exception:
                pass


def run_cycle(state, meta_model=None, meta_threshold=META_THRESHOLD, meta_features=None):
    check_commands(state)
    meta_threshold = _tuned_threshold(meta_threshold)  # Omega/dashboard live tune
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ts = now.strftime('%H:%M:%S')

    # Retry any live closes that failed on an earlier cycle (e.g. IP ban) so a
    # barrier exit is never silently lost. Drop each once the exchange is flat.
    # Shared-book guard: only retry when the live position still matches OUR
    # queued direction â€” a flat/flipped book means a sibling owns it now.
    if (DEMO_LIVE or TESTNET_LIVE) and state.get('pending_live_close'):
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
                        _release_claim(_pcs, 'alpha_edge')
                        print(f"  [{ts}] PENDING CLOSE {_pcs}: STALE (sibling/flat) â€” dropped")
                        continue
                try:
                    cancel_symbol_orders(_pcs)
                except Exception:
                    pass
                _, _pde, _, _pte = _close_live_position(_pcs)
                if not _pde and not _pte:
                    state['pending_live_close'].pop(_pcs, None)
                    _release_claim(_pcs, 'alpha_edge')
                    print(f"  [{ts}] PENDING CLOSE {_pcs}: resolved")
                    try: log_event("alpha_edge", "pending_close_resolved", {"symbol": _pcs})
                    except Exception: pass
            except Exception as _pce:
                print(f"  [{ts}] PENDING CLOSE {_pcs}: retry error {_pce}")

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
                r = requests.get(f"{API}/klines", params={'symbol': s, 'interval': '1m', 'limit': 201}, timeout=10)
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
        if not pos.get('entry_price') or pos['entry_price'] <= 0:
            # Corrupted entry (zero/bad feed at open): flatten the live leg via
            # the pending queue and drop locally â€” never divide by zero.
            # Runs before the price-feed check so a dead feed can't strand it.
            _cdir = pos.get('direction', 'long')
            try:
                from demo_trader import cancel_symbol_orders
                try:
                    cancel_symbol_orders(s)
                except Exception:
                    pass
            except Exception:
                pass
            del state['open_positions'][s]
            _pc = state.setdefault('pending_live_close', {})
            _e = _pc.get(s, {'retries': 0})
            _e['direction'] = _cdir
            _e['qty'] = pos.get('quantity', 0)
            _e['last_reason'] = 'CORRUPT'
            _pc[s] = _e
            print(f"  [{ts}] CORRUPT {s}: zero entry â€” queued live flatten, dropped locally")
            try: log_event("alpha_edge", "corrupt_entry", {"symbol": s, "direction": _cdir})
            except Exception: pass
            save_state(state, full=True)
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
            pos['sl_price'] = pos['entry_price'] * (1.015 if pos['direction'] == 'short' else 0.985)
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
                notify_circuit_breaker(state, bot='alpha_edge')
                try: log_event("alpha_edge", "circuit_breaker", {"equity": round(state['equity'],2), "cooldown": COOLDOWN})
                except Exception: pass
        
        trade = {
            'symbol': s, 'direction': direction,
            'entry_price': entry, 'exit_price': exit_p,
            'resolve': resolve, 'pnl_pct': pct,
            'pnl_dollars': pnl_d, 'reason': close_reason,
            'entry_time': pos['entry_time'],
            'exit_time': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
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
        notify_trade_close(trade, state, bot='alpha_edge')
        try: log_event("alpha_edge", "trade_close", {"symbol": s, "direction": direction, "reason": close_reason, "pnl_pct": round(pct,6), "pnl_dollars": round(pnl_d,2), "equity": round(state['equity'],2)})
        except Exception: pass
        if (DEMO_LIVE or TESTNET_LIVE) and close_reason in ('TP','SL','TIMEOUT'):
            try:
                from demo_trader import cancel_symbol_orders, get_recent_trades
                # 1) Cancel any resting bracket legs (our STOP_MARKET/TAKE_PROFIT_MARKET + algos)
                cancel_symbol_orders(s)
                # 2) Flatten with market order (reduceOnly)
                _, d_err, _, t_err = _close_live_position(s)
                # 3) Get actual fill from exchange (most recent trade) for slip logging & actual-fill booking
                fill_price = None
                try:
                    fills = get_recent_trades(s, limit=1)
                    if fills:
                        # get_recent_trades returns newest last per docstring
                        fill_price = float(fills[-1].get('price', 0))
                except Exception:
                    pass
                # Slip logging & conditional-fill booking (only if we got a fill)
                if fill_price and fill_price > 0:
                    try:
                        # Compute slip for both TP and SL
                        if direction == 'long':
                            tp_slip = slip_pct(tp, fill_price, 'long', 'TP')
                            sl_slip = slip_pct(sl, fill_price, 'long', 'SL')
                        else:
                            tp_slip = slip_pct(tp, fill_price, 'short', 'TP')
                            sl_slip = slip_pct(sl, fill_price, 'short', 'SL')
                        # Which conditional likely filled? closest barrier
                        reason_filled = infer_conditional_reason(fill_price, tp, sl, direction)
                        slip_to_log = tp_slip if reason_filled == 'TP' else sl_slip
                        print(f"  [{ts}] SLIP {s}: {reason_filled} slip {slip_to_log:+.2%} (trigger {tp if reason_filled=='TP' else sl:.5f} -> fill {fill_price:.5f})")
                        try: log_event("alpha_edge", "bracket_slip", {"symbol": s, "direction": direction, "reason": reason_filled, "slip_pct": round(slip_to_log,6), "trigger": tp if reason_filled=='TP' else sl, "fill": fill_price})
                        except Exception: pass
                        # Book paper leg at actual fill price (exchange is source of truth for live legs)
                        # Overwrite exit_p/resolve/pct with actual fill
                        exit_p = fill_price
                        resolve = 'market'
                        if direction == 'long':
                            pct = (exit_p - entry) / entry
                        else:
                            pct = (entry - exit_p) / entry
                        # Overwrite reason with which conditional filled
                        close_reason = reason_filled
                    except Exception as e:
                        print(f"  [{ts}] SLIP LOG {s}: exception {e}")
            except Exception:
                fill_price = None
            close_failed = True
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
                    # Confirm flat before releasing any claim. A failed read
                    # (ban/API down) must NOT free the symbol for siblings while
                    # this leg may still be live on the exchange.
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
                    if _confirmed_flat:
                        close_failed = False
                        _release_claim(s, 'alpha_edge')
                        try:
                            if _live_reg is not None:
                                _bot = globals().get('BOT_ID', '')
                                if isinstance(_bot, str) and _bot:
                                    _live_reg.release(s, _bot.lower())
                        except Exception:
                            pass
                    else:
                        print(f"  [{ts}] LIVE CLOSE {s} CLAIM RETAINED "
                              f"(cannot confirm flat: {_confirm_err or 'still open'})")
                        _notify(f"âš ï¸ Live close {s}: claim RETAINED - could not confirm "
                                f"flat ({_confirm_err or 'position still open'}). "
                                f"Sibling bots stay blocked on {s}.")
                    if DEMO_LIVE and TESTNET_LIVE:
                        _notify(f"ðŸ“¡ Live close {s}: fully flattened (demo+testnet)")
                    elif DEMO_LIVE:
                        _notify(f"ðŸ“¡ Demo close {s}: fully flattened")
                    else:
                        _notify(f"ðŸ“¡ Testnet close {s}: fully flattened")
            except Exception as e:
                print(f"  [{ts}] LIVE CLOSE {s} EXCEPTION: {e}")
                _notify(f"âš ï¸ Live close {s} exception: {e}")
            if close_failed:
                _pc = state.setdefault('pending_live_close', {})
                _e = _pc.get(s, {'retries': 0})
                _e['retries'] += 1
                _e['last_reason'] = close_reason
                _e['direction'] = direction
                _e['qty'] = pos.get('quantity', 0)
                _pc[s] = _e
                print(f"  [{ts}] QUEUED pending live close: {s} (retry {_e['retries']})")

    # MASTER HALT SWITCH (2026-09-29, "COMPLETELY REMOVE HALTING"): cooldowns
    # and the drawdown entry-pause are entry throttles. Bypassed entirely when
    # halts are disabled. Exits were already evaluated above and are unaffected.
    try:
        from scripts.halt_control import halts_enabled as _halts_on4
        _halts_active = _halts_on4()
    except Exception:
        _halts_active = True
    # Cooldown gates NEW ENTRIES only â€” exits were already evaluated above
    if not _halts_active:
        state['cooldown_remaining'] = 0
    elif state['cooldown_remaining'] > 0:
        state['cooldown_remaining'] -= 1
        print(f"  [{ts}] Cooldown: {state['cooldown_remaining']} remaining")

    _dd_now = current_drawdown(state)
    risk_halted = entries_halted(state) if _halts_active else False
    if risk_halted:
        print(f"  [{ts}] RISK-HALT: dd={_dd_now:.2%} >= {RISK_DD_CRITICAL:.0%} â€” entries paused, exits still resolve")

    # LIVE DD KILL-SWITCH (ALPHA_EDGE-E002): halt live entries if session equity dropped >= LIVE_DD_HALT_PCT
    if DEMO_LIVE or TESTNET_LIVE:
        if state.get('live_trading_enabled', True):
            try:
                from demo_trader import get_account_equity
                live_eq = get_account_equity()
                if live_eq is not None and live_eq > 0:
                    # TRANSFER REBASELINE (2026-09-28): a deposit/withdrawal
                    # moves account equity without any trade P&L. Left
                    # unadjusted it reads as pure drawdown â€” an $90 withdrawal
                    # on 2026-09-28 tripped a FALSE 11.2% DD halt here and
                    # froze entries while the account was actually flat and
                    # profitable. Re-seed the session baseline whenever a
                    # transfer lands (mirrors alpha1/2/4/5/alphax).
                    try:
                        import time as _t
                        _wm = int(state.get('live_transfer_watermark_ms') or 0)
                        if _wm <= 0:
                            _wm = int(_t.time() * 1000)
                            state['live_transfer_watermark_ms'] = _wm
                        # THROTTLE (2026-09-28): this is a SIGNED call. Running
                        # it every 10s cycle added ~18 extra signed calls/min
                        # fleet-wide and contributed to a -1003 ban. Check at most
                        # every 5 min; a withdrawal is detected within 5 min,
                        # which is far faster than the 8% halt needs to act.
                        _last_chk = float(state.get('live_transfer_checked_at') or 0)
                        _recent = []
                        if (_t.time() - _last_chk) >= 300:
                            state['live_transfer_checked_at'] = _t.time()
                            from demo_trader import get_recent_transfers
                            _recent = get_recent_transfers(since_ms=_wm) or []
                        if _recent:
                            _newest = max(int(x['ts']) for x in _recent)
                            if _newest > _wm:
                                _total = sum(float(x['amount']) for x in _recent)
                                state['live_session_start'] = float(live_eq)
                                state['live_peak_equity'] = float(live_eq)
                                state['max_drawdown'] = 0.0
                                state['live_trading_enabled'] = True
                                state['live_transfer_watermark_ms'] = _newest
                                print(f"  [{ts}] TRANSFER-REBASELINE: {len(_recent)} transfer(s) "
                                      f"totalling {_total:+.2f} - DD baseline re-seeded to ${live_eq:,.2f}")
                                try:
                                    _notify(f"TRANSFER-REBASELINE: {_total:+.2f} moved out of/into the "
                                            f"futures wallet â€” drawdown baseline reset to ${live_eq:,.2f}, "
                                            f"entries stay armed")
                                except Exception: pass
                                try: log_event("alpha_edge", "transfer_rebaseline", {"equity": round(live_eq,2), "total": round(_total,2)})
                                except Exception: pass
                    except Exception:
                        pass
                    session_start = state.get('live_session_start')
                    if session_start is None or session_start <= 0:
                        session_start = float(live_eq)
                        state['live_session_start'] = session_start
                    # E6 RATCHET (2026-10-12): the baseline only ever moves UP to
                    # a real new equity high. The old guard re-seeded whenever
                    # equity sat INSIDE the halt band, which turned the -8% trip
                    # into a rolling roof: a slow bleed re-seeded every cycle and
                    # could never latch. Now a genuine >=8% drop below the highest
                    # session start latches entries off until /go_live re-arms them.
                    if live_eq > session_start:
                        print(f"  [{ts}] DD BASELINE RATCHET: equity ${live_eq:,.2f} new high vs "
                              f"${session_start:,.2f} â€” re-seeding (fresh baseline)")
                        state['live_session_start'] = float(live_eq)
                        state['live_peak_equity'] = float(live_eq)
                        state['max_drawdown'] = 0.0
                        state['live_trading_enabled'] = True
                        session_start = float(live_eq)
                        try: log_event("alpha_edge", "dd_baseline_reseeded",
                                       {"equity": round(live_eq, 2), "old_baseline": round(session_start, 2)})
                        except Exception: pass
                    if live_dd_tripped(live_eq, session_start):
                        # MASTER HALT SWITCH: never latch entries off.
                        try:
                            from scripts.halt_control import halts_enabled as _halts_on
                            _honour = _halts_on()
                        except Exception:
                            _honour = True
                        if _honour:
                            state['live_trading_enabled'] = False
                            print(f"  [{ts}] LIVE DD HALT: equity ${live_eq:,.2f} from ${session_start:,.2f} "
                                  f"({(live_eq/session_start-1)*100:+.1f}% >= {LIVE_DD_HALT_PCT:.0%}) â€” live entries halted")
                        else:
                            state['live_trading_enabled'] = True
                            print(f"  [{ts}] DD BREACH IGNORED (halts disabled): "
                                  f"{(live_eq/session_start-1)*100:+.1f}% â€” entries stay armed")
                        _notify(f"\U0001F6D1 <b>LIVE DD HALT</b> - equity ${live_eq:,.2f} "
                                f"({(live_eq/session_start-1)*100:+.1f}% drop). Send /go_live to re-arm.")
                        try: log_event("alpha_edge", "live_dd_halt", {"equity": round(live_eq,2), "session_start": round(session_start,2), "dd_pct": round((live_eq/session_start-1)*100,2)})
                        except Exception: pass
            except Exception:
                pass

    # HEARTBEAT (2026-09-29): entries frozen is the SILENT failure mode â€” when
    # live_trading_enabled was False the entire print loop was skipped, so the
    # bot produced NO output for hours and looked dead while still running. Log
    # a periodic state line whenever we are not actively evaluating entries, so
    # "frozen" is always distinguishable from "hung" in the log.
    try:
        import time as _hb_t
        _hb_last = float(state.get('_hb_at') or 0)
        if (_hb_t.time() - _hb_last) >= 300:
            _why = []
            if not state.get('live_trading_enabled', True):
                _why.append('dd-halt')
            if state.get('cooldown_remaining'):
                _why.append('cooldown')
            if _why:
                state['_hb_at'] = _hb_t.time()
                print(f"  [{ts}] HEARTBEAT: entries FROZEN ({'/'.join(_why)}) "
                      f"equity=${float(state.get('equity', 0) or 0):,.2f} "
                      f"open={len(state.get('open_positions') or {})} â€” alive, not hung")
    except Exception:
        pass

    _acct_ok = True
    _acct_err = None
    # MASTER HALT SWITCH (2026-09-29): with halts disabled the account-probe
    # freeze cannot block entries. A failed probe means "we cannot confirm",
    # not "the account is broken" â€” the venue itself rejects orders it cannot
    # fill, so pre-emptively freezing here only ever costs us trades.
    # MASTER HALT SWITCH: when halts are off the account probe is skipped
    # ENTIRELY. It cannot block entries in that mode, and during an IP ban it is
    # pure request weight that RENEWS the ban â€” this probe re-armed the -1003
    # every 10s cycle, which is why the ban never lifted.
    _skip_acct_probe = False
    try:
        from scripts.halt_control import halts_enabled as _halts_on2
        _skip_acct_probe = not _halts_on2()
    except Exception:
        pass
    # Account availability only matters when a live account is actually
    # configured. With no API key there is no account to protect and the
    # probe's 401 is expected â€” freezing paper entries on it would silently
    # stop a paper-only deployment (FEED-E001 / acct-gate semantics).
    _acct_configured = False
    if not _skip_acct_probe:
        try:
            import demo_trader as _dt_mod
            _acct_configured = bool(
                getattr(_dt_mod, '_API_KEY', '') and getattr(_dt_mod, '_API_SECRET', ''))
        except Exception:
            _acct_configured = False
    if (DEMO_LIVE or TESTNET_LIVE) and _acct_configured:
        try:
            # Prefer the cached /account equity probe (already fetched above
            # for the DD switch â€” no extra HTTP): freeze only if BOTH the
            # equity probe and the /balance probe fail (real outage/ban).
            from demo_trader import account_query_ok, get_account_equity, get_last_account_error
            _eq_probe = get_account_equity()
            if _eq_probe is not None and _eq_probe > 0:
                _acct_ok = True
            else:
                _acct_ok = account_query_ok()
                if not _acct_ok:
                    _acct_err = get_last_account_error()
        except Exception:
            _acct_ok = True
    if not _acct_ok:
        print(f"  [{ts}] ACCOUNT-UNAVAILABLE: freezing new entries ({_acct_err or 'query failed'})")
    # E1 DAY-TYPE GATE (2026-10-12): compute ONCE per cycle from the live BTC
    # 1m buffer. When un-armed we still resolve exits (handled above) but take
    # no new entries. Log on state CHANGE only, so a 10s poll doesn't spam.
    try:
        _edge_armed, _edge_ret, _edge_thr = _edge_gate_armed(state)
    except Exception:
        _edge_armed, _edge_ret, _edge_thr = False, None, GATE_BTC_24H
    # BTC trailing-24h realized vol (regime reporting only; never gates entries).
    try:
        _ph_btc = state.get('price_history', {}).get('BTCUSDT', [])
        _btc_closes = [float(c['close']) for c in _ph_btc
                       if isinstance(c, dict) and c.get('close')]
        _edge_vol = _edge_btcvol(_btc_closes)
    except Exception:
        _edge_vol = None
    _egl = _edge_gate_log
    _changed = (not _edge_armed) != (not _egl['last_armed'])
    if not _edge_armed or _changed:
        _tag = ("UNARMED" if not _edge_armed else "ARMED")
        _rng = f"{_edge_ret*100:+.2f}%" if _edge_ret is not None else "N/A (need 24h BTC)"
        print(f"  [{ts}] EDGE-GATE {_tag}: BTC24h={_rng} thr={_edge_thr*100:+.2f}% "
              f"-> {'entries ON' if _edge_armed else 'entries HELD (exits resolve)'}")
    for s in ASSETS:
        if s not in state['open_positions'] and s in prices and prices[s] > 0 and _acct_ok \
                and state['cooldown_remaining'] == 0 and not risk_halted \
                and state.get('live_trading_enabled', True):
            # shared-book pre-checks (read-only): sibling state files, then
            # live holdings. The binding claim happens at commit (below).
            if DEMO_LIVE or TESTNET_LIVE:
                _owner = _sibling_holds(s, 'alpha_edge')
                if _owner:
                    print(f"  [{ts}] SKIP {s}: open in {_owner} state â€” shared book")
                    continue
                try:
                    from demo_trader import get_live_holdings as _glh
                    _sh = _glh()
                    if _sh is not None and abs(_sh.get(s, 0.0)) > 1e-9:
                        _release_claim(s, 'alpha_edge')
                        print(f"  [{ts}] SKIP {s}: held live by sibling â€” shared book")
                        continue
                except Exception:
                    pass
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
                # Meta-labeler filter
                feat_arr = None  # fail-open init: filter skipped gracefully when model absent
                if meta_model is not None:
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
                        order = meta_features or FEATURE_ORDER[:36]
                        feat_arr = features_to_model_array(feat, order)
                        n_exp = getattr(meta_model, 'n_features_in_', len(order))
                        if feat_arr is not None and feat_arr.shape[1] != n_exp:
                            print(f"  [{ts}] META-SHAPE {s}: got {feat_arr.shape[1]} cols, model expects {n_exp} â€” SKIP (fail-open)")
                            feat_arr = None
                    if feat_arr is not None:
                        prob = meta_model.predict_proba(feat_arr)[0, 1]
                        from scripts.per_bot_calibration import apply_calibration as _cal
                        prob = _cal('alpha_edge', prob) if not _META_IS_DIR else float(prob)  # CALIB-E001 / FIX-E001
                        if prob < meta_threshold:
                            print(f"  [{ts}] META-FILTER {s}: prob={prob:.3f} < {meta_threshold} â€” SKIP")
                            continue
                        # E4 COST-HURDLE (2026-10-12): reject entries whose modeled
                        # EV does not clear the all-in cost (0.10% RT fee + 0.15%
                        # slip haircut). The edge replay froze a positive-NET cell;
                        # this enforces it live, per-signal, on the calibrated prob.
                        _ev_w = _META_EV.get('win_pct')
                        _ev_l = _META_EV.get('loss_pct')
                        _ev_c = _META_EV.get('cost_rt')
                        if _ev_w is None or _ev_l is None or _ev_c is None:
                            _ev_w, _ev_l, _ev_c = WIN_PCT, abs(LOSS_PCT), (2 * FEE_RATE + EDGE_SLIP_RATE)
                        _ev_edge = prob * float(_ev_w) - (1 - prob) * float(_ev_l) - float(_ev_c)
                        if _ev_edge <= 0:
                            print(f"  [{ts}] EV-SKIP {s}: prob={prob:.3f} EV={_ev_edge*100:+.3f}% <= cost â€” SKIP")
                            continue
                        print(f"  [{ts}] META-PASS {s}: prob={prob:.3f} >= {meta_threshold} "
                              f"(EV={_ev_edge*100:+.3f}%) â€” ENTER")
                        # prospective signal ledger (append-only, no strategy effect)
                        try:
                            from scripts.alpha_edge_signal_logger import log_signal as _lsig
                            _lsig(s, d, prices[s], prob, _edge_ret, _edge_armed,
                                  _edge_thr, fired=bool(_edge_armed),
                                  bar_ts=int(_LAST_CLOSE_TIME[0] or 0),
                                  vol24=_edge_vol)
                        except Exception:
                            pass
                        if len(state['open_positions']) >= MAX_OPEN_POSITIONS:
                            print(f"  [{ts}] MAXPOS-SKIP {s}: {len(state['open_positions'])}/{MAX_OPEN_POSITIONS} open â€” SKIP")
                            continue
                # E1 gate: entry-only veto (also covers the fail-open meta-absent path)
                if not _edge_armed:
                    print(f"  [{ts}] GATE-HELD {s}: accepted, BTC gate unarmed - logged, no entry")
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
                # paper and live both use 9% staking (STAKE_PCT == STAKE_PCT_TESTNET) so Telegram and testnet identical
                actual_qty = qty
                actual_notional = pos_val
                demo_qty = testnet_qty = qty
                demo_notional = testnet_notional = pos_val
                # Extract the probability stored during entry
                entry_prob = prob if 'prob' in locals() else state['open_positions'][s].get('entry_prob', 0.0) if s in state['open_positions'] else 0.0
                
                # LIVE ENTRY GATES (ALPHA_EDGE-E002): one-position-per-symbol, notional cap, isolated margin
                if s in state.get('open_positions', {}):
                    print(f"  [{ts}] ONEPOS-SKIP {s}: already open â€” no pyramiding")
                    continue
                if DEMO_LIVE or TESTNET_LIVE:
                    try:
                        from demo_trader import get_account_equity, set_margin_type_isolated
                        live_eq = get_account_equity()
                        if live_eq is not None and live_eq > 0:
                            max_notional = live_eq * LIVE_MAX_NOTIONAL_PCT
                            if actual_notional > max_notional:
                                print(f"  [{ts}] HEAT-SKIP {s}: notional ${actual_notional:,.2f} > {LIVE_MAX_NOTIONAL_PCT:.0%} of equity ${live_eq:,.2f}")
                                continue
                        ok, err = set_margin_type_isolated(s)
                        if not ok and "already isolated" not in (err or ""):
                            print(f"  [{ts}] ISOLATED-SET {s}: {err}")
                    except Exception as e:
                        print(f"  [{ts}] LIVE-GATE {s}: exception {e}")
                
                # Now perform the actual entry logic
                if DEMO_LIVE or TESTNET_LIVE:
                    try:
                        # demo at 9%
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
                    # if rounding changed qty, update notional
                    if DEMO_LIVE:
                        demo_notional = demo_qty * prices[s]
                        actual_notional = demo_notional
                        actual_qty = demo_qty
                except Exception:
                    pass
                tp_p = prices[s] * (1 - WIN_PCT if d == 'short' else 1 + WIN_PCT)
                sl_p = prices[s] * (1 + abs(LOSS_PCT) if d == 'short' else 1 - abs(LOSS_PCT))
                # cross-bot entry lock (last gate before commit): claim now or
                # skip â€” a sibling is opening/holding this symbol. No release
                # needed on skip: we never held the claim.
                # TIME FILTER (Edge 2): veto entries during bleed hours (UTC).
                # Flag-gated via dry_data/time_filter.json â€” flip "enabled" to
                # false to disable instantly, no restart. Placed before the
                # entry claim so blocked signals hold nothing.
                if _time_filter_blocked():
                    print(f"  [{ts}] SKIP {s}: time filter (hour {datetime.now(timezone.utc).hour:02d} UTC blocked)")
                    continue
                # PROTECTED (owner directive 2026-09-28, LINKUSDT included):
                # never OPEN a protected symbol. The close choke refuses
                # protected symbols even with a paper leg, so opening one
                # would strand an unclosable leg.
                if s in _protected_symbols():
                    print(f"  [{ts}] SKIP {s}: PROTECTED â€” never open what is off-limits")
                    continue
                if DEMO_LIVE or TESTNET_LIVE:
                    if not _claim_symbol(s, 'alpha_edge'):
                        print(f"  [{ts}] SKIP {s}: claimed by sibling â€” shared book")
                        continue
                # REGISTRY: block qty-0 and registry-owned symbols
                if actual_qty is not None and float(actual_qty) <= 1e-9:
                    print(f"  [{ts}] SKIP {s}: qty 0 after rounding â€” phantom")
                    continue
                try:
                    if _live_reg is not None and _live_reg.is_owned_by_other(s, BOT_ID.lower()):
                        print(f"  [{ts}] SKIP {s}: live owned by {_live_reg.get_owner(s)} â€” registry")
                        continue
                except Exception:
                    pass
                # FLEET CAP (operator 2026-10-11): alpha7's live cap is tied to
                # MAX_OPEN_POSITIONS instead of a separate fleet-wide 8. The live
                # margin guard (~$5/ticket) and LIVE_MAX_NOTIONAL_PCT remain the
                # real ceilings; this only removes the redundant 8-position gate.
                try:
                    if _live_reg is not None and len(_live_reg.snapshot()) >= MAX_OPEN_POSITIONS and not _live_reg.is_owner(s, BOT_ID.lower()):
                        print(f"  [{ts}] SKIP {s}: fleet cap {len(_live_reg.snapshot())}/{MAX_OPEN_POSITIONS}")
                        continue
                except Exception:
                    pass
                # ALLOC CAP (Edge 3): Kelly slot cap from portfolio_targets.json.
                # MASTER HALT SWITCH: entry throttle â€” bypassed when halts off.
                try:
                    from scripts.halt_control import halts_enabled as _halts_alloc7
                    if _halts_alloc7():
                        _acap = _allocation_slots(BOT_ID.lower())
                        if _acap is not None and len(state.get('open_positions', {})) >= _acap:
                            print(f"  [{ts}] SKIP {s}: alloc cap {_acap} (Kelly)")
                            continue
                except Exception:
                    pass
                # PORTFOLIO GATE (Edge 6): fund-level kill + exposure caps from
                # portfolio_state.json (written by portfolio/risk.py --check).
                # Kill flag is fail-CLOSED; everything else fail-open. The
                # state file may lag reality by minutes â€” caps are guardrails,
                # the kill flag is the backstop.
                try:
                    _pveto, _preason = _portfolio_gate()
                    if _pveto:
                        print(f"  [{ts}] SKIP {s}: portfolio gate ({_preason})")
                        continue
                except Exception:
                    pass
                state['open_positions'][s] = {
                    'symbol': s, 'direction': d,
                    'entry_price': prices[s], 'quantity': actual_qty,
                    'notional': actual_notional, 'age': 0,
                    'tp_price': tp_p, 'sl_price': sl_p,
                    'entry_time': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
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
                notify_trade_open(trade_open, state, bot='alpha_edge')
                save_state(state, full=True)
                try: log_event("alpha_edge", "trade_open", {"symbol": s, "direction": d, "entry": round(prices[s],2), "notional": round(actual_notional,2), "tp": round(tp_p,2), "sl": round(sl_p,2)})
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
                            # Catastrophic backstop (user 2026-09-22): wide -4%
                            # STOP_MARKET closePosition survives runner death;
                            # the 1.5% poll-SL remains primary. Never fails entry.
                            try:
                                from demo_trader import place_stop_market
                                _cside = 'SELL' if d == 'long' else 'BUY'
                                _cstop = prices[s] * (0.96 if d == 'long' else 1.04)
                                _, _cerr = place_stop_market(s, _cside, _cstop, close_position=True)
                                if _cerr:
                                    print(f"  [{ts}] CATASTOP {s} placement failed: {_cerr}")
                                    _notify(f"CATASTOP {s} placement failed: {_cerr}")
                                else:
                                    print(f"  [{ts}] CATASTOP {s} armed")
                            except Exception as _ce:
                                print(f"  [{ts}] CATASTOP {s} exception: {_ce}")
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
        notify_daily_summary(state, bot='alpha_edge')
        try: log_event("alpha_edge", "daily_summary", {"equity": round(state['equity'],2), "trades": state['total_trades'], "wr": round(wr,1)})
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
    r = requests.get(f"{BINANCE_FAPI_BASE}{path}", params=f"{q}&signature={sig}",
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
        for s in list(state.get('open_positions', {}).keys()):
            p = state['open_positions'][s]
            demo_amt = float(demo[s]['positionAmt']) if s in demo else 0.0
            tn_amt = float(testnet[s]['positionAmt']) if s in testnet else 0.0
            paper_dir = p.get('direction', 'long')
            paper_qty = float(p.get('quantity', 0.0))
            has_demo = abs(demo_amt) > 0
            has_testnet = abs(tn_amt) > 0
            _live_dir = ('long' if demo_amt>0 else 'short') if has_demo else (('long' if tn_amt>0 else 'short') if has_testnet else None)
            if _live_dir is not None and _live_dir != paper_dir:
                print(f"  [{ts}] RECONCILE {s}: live {_live_dir} vs paper {paper_dir} â€” sibling leg, shared book, skipping")
                continue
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
            if s not in state.get('pending_live_close', {}):
                if _sibling_holds(s, 'alpha_edge') is None:
                    _alarm_stranger(state, s, ts, 'alpha_edge')
                else:
                    print(f"  [{ts}] RECONCILE {s}: live leg not ours (shared book) â€” skipping")
                continue
            # prefer demo amt for reporting but _close_live_position handles both venues
            _, d_err, _, t_err = _close_live_position(s)
            if d_err is None or t_err is None:
                print(f"  [{ts}] RECONCILE {s}: orphan live leg swept (demo+testnet) reduce-only")
                _notify(f"ðŸ§¹ <b>RECONCILE {s}</b>: orphan live position closed")
                try: log_event("alpha_edge", "reconcile_orphan_sweep", {"symbol": s})
                except Exception: pass
            else:
                print(f"  [{ts}] RECONCILE {s}: orphan sweep FAILED (demo {d_err} | testnet {t_err})")
                # suppress spam if one venue succeeded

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
            if s not in state.get('pending_live_close', {}):
                # shared book: sibling-owned legs stay silent; a leg owned by
                # NO bot is unmanaged (no stops!) â€” alarm once, never sweep.
                if _sibling_holds(s, 'alpha_edge') is None:
                    _alarm_stranger(state, s, ts, 'alpha_edge')
                continue  # shared book: sibling's live leg, never sweep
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
                try: log_event("alpha_edge", "periodic_orphan_sweep", {"symbol": s})
                except Exception: pass
        _prune_strangers(state, live)
    except Exception as e:
        print(f"  [{ts}] PERIODIC SWEEP skipped: {e}")


LEVERAGE_CACHE_FILE = DATA_DIR / 'alpha_edge_leverage_cache.json'


def _load_leverage_cache():
    try:
        return json.loads(LEVERAGE_CACHE_FILE.read_text())
    except Exception:
        return {}


def _save_leverage_cache(cache):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        LEVERAGE_CACHE_FILE.write_text(json.dumps(cache))
    except Exception:
        pass


def apply_leverage(leverage):
    """Set per-symbol leverage once; skip symbols already at the desired value
    in a prior run (persisted cache). Throttled, and aborts the sweep when the
    IP is banned (418) so a restart never worsens a ban. Successes are cached
    immediately so partial progress survives a crash."""
    if not DEMO_LIVE:
        return
    cache = _load_leverage_cache()
    for _sym in leverage_targets(ASSETS):
        _lev = LEV_OVERRIDE.get(_sym, leverage)
        if cache.get(_sym) == _lev:
            continue
        res, err = set_leverage(_sym, _lev)
        if err:
            print(f"  Set leverage {_sym} {_lev:g}x -> FAILED {err}")
            if 'banned' in str(err) or '-1003' in str(err):
                print("  Set leverage: IP banned â€” skipping remaining symbols (resume next run)")
                break
            time.sleep(0.2)
            continue
        print(f"  Set leverage {_sym} {_lev:g}x -> OK {res}")
        cache[_sym] = _lev
        _save_leverage_cache(cache)
        time.sleep(0.15)


# OPS (2026-10-01): DeprecationWarning filter lives HERE, after every import.
# The identical call near the top of this file demonstrably does not hold
# (alpha5 stderr still grew 137 MB/h with it in place). Warnings-only, no
# behaviour change. Durable fix = migrate datetime.now(timezone.utc).replace(tzinfo=None) in a restart window.
warnings.filterwarnings('ignore', category=DeprecationWarning)


def main():
    ap = argparse.ArgumentParser(description='Alpha Edge Dry Mode Runner')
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
        print("Kill flag set. The running Alpha Edge daemon will flatten all open positions "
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
        print(f"Alpha Edge DRY (SIM) stake={args.stake*100:g}% x {args.leverage:g}x | equity ${s['equity']:,.2f} | "
              f"trades {s['total_trades']} ({s['total_wins']}W/{s['total_losses']}L, WR {wr:.1f}%) | "
              f"open {list(s['open_positions'].keys())} | cooldown {s['cooldown_remaining']} | trading {'ON' if s.get('trading_enabled', True) else 'PAUSED'}")
        return

    state = load_state(args.stake, args.leverage)
    save_state(state)  # early heartbeat: keep dashboard fresh during bootstrap
    # LIVE BALANCE (operator 2026-10-11): alpha7 allocates a FIXED $20 base and
    # sizes off that, even on live - it must NOT re-base to the exchange balance,
    # or tickets would silently scale up to the whole wallet (capital drives
    # pos_val at ~2359). The exchange balance is read for visibility and for
    # live_peak_equity only. Margin safety is enforced separately by the live
    # margin guard and LIVE_MAX_NOTIONAL_PCT cap, which both read the real account.
    if DEMO_LIVE:
        try:
            from demo_trader import get_account_equity
            _bal = get_account_equity()
            if _bal is not None:
                # Live halt peak tracks live readings only, so the fixed $20 base
                # can never trip the live -8% drawdown halt on its own.
                state['live_peak_equity'] = max(float(state.get('live_peak_equity') or 0), float(_bal))
                print(f"  Live account balance ${float(_bal):,.2f} | sizing off fixed base "
                      f"${CAP:,.2f} (capital=${float(state.get('capital') or CAP):,.2f})")
        except Exception as e:
            print(f"  WARNING: Could not fetch live balance: {e}")
    if state.get('kill_armed', False):
        print("  âš ï¸  KILL SWITCH ARMED â€” runner is COOL (no new entries). Send /disarm to re-arm.")
    # Load meta-labeler
    meta_model, meta_threshold, meta_features = load_meta_labeler()
    # EDGE freeze: model gate 0.71 (OOS-replay thresholds) always wins over the
    # artifact-stored default.
    meta_threshold = META_THRESHOLD
    if meta_model:
        print(f"  Meta-labeler: LOADED (threshold={meta_threshold:.2f} EDGE freeze override, features={len(meta_features) if meta_features else '?'})")
    else:
        print(f"  Meta-labeler: NOT LOADED (running without filter)")
    # Set demo leverage (per-symbol overrides applied where the exchange rejects --leverage)
    print(f"  DEMO_LIVE={DEMO_LIVE} BASE={BINANCE_FAPI_BASE if DEMO_LIVE else 'N/A'} USE_LIVE={USE_LIVE}")
    if _DEMO_IMPORT_ERR:
        print(f"  DEMO import failed: {_DEMO_IMPORT_ERR[:800]}")
    apply_leverage(args.leverage)
    # Paper/demo reconciliation BEFORE trading (cancels stale algos, closes
    # paper legs whose demo hedge vanished, sweeps demo orphans).
    reconcile_on_startup(state)
    stake = state['capital'] * args.stake * args.leverage
    print("=" * 60)
    print("  ALPHA EDGE DRY MODE RUNNER - TRIPLE-BARRIER + DAY-TYPE GATE")
    print("=" * 60)
    print(f"  Assets:   {' + '.join([s.replace('USDT','') for s in ASSETS])} (60s polls, {len(ASSETS)} assets)")
    print(f"  Group:    {ALPHA_EDGE_GROUP}")
    print(f"  Engine:   momentum-K{K} direction, H={H} hold, CB {MAX_CONSEC}/{COOLDOWN}")
    print(f"  Exits:    TP {WIN_PCT*100:.1f}% / SL {abs(LOSS_PCT)*100:.1f}% market | TIMEOUT at bar {H} (market price)")
    print(f"  Entries:  EDGE day-gate BTC24h < {GATE_BTC_24H*100:.1f}% (both directions) + EV-hurdle")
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

    # Start live watcher thread if in live/testnet mode
    watcher_stop = threading.Event()
    watcher_thread = None
    if DEMO_LIVE or TESTNET_LIVE:
        watcher_thread = threading.Thread(target=live_watcher, args=(state, watcher_stop), daemon=True)
        watcher_thread.start()
        print(f"  Live watcher thread started (interval {LIVE_WATCHER_SECS}s)")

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


