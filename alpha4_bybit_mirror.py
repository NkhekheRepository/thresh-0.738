"""Alpha 4 -> Bybit mirror executor (operator 2026-10-13).

alpha4 keeps running UNCHANGED as the strategy brain (paper) inside
unified_runner. This standalone sidecar reads alpha4's paper ledger
(``dry_data/alpha4_state.json``) and replicates its open positions on Bybit
using the verified lifecycle in :mod:`scripts.bybit_trading`.

Design
------
* The paper ledger is the source of truth for WHAT to hold (symbol + direction).
* This process decides HOW MUCH (sized to the live Bybit available balance).
* Every fill is verified by re-reading Bybit; each live leg carries its own
  exchange-side TP/SL bracket (+6% / -2.5%), which sits INSIDE the ~3%
  liquidation boundary at 20x, so it fires before the venue liquidates.
* Autotrade is gated by ``ALPHA4_BYBIT_AUTOTRADE`` (default false). With it
  false, every read/reconcile runs but NO order write is attempted - the
  process reports what it *would* do (dry-run posture).
* It never modifies alpha4_state.json and never touches Binance.

Safety invariants
-----------------
* One process (lock file).
* Stale paper ledger (> PAPER_STALE_MS) => no new opens (brain may be down);
  orphans are still closed so the exchange never holds an untracked leg.
* Symbols that are not tradable Bybit USDT linear perps are skipped + alerted.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DATA_DIR = ROOT / "dry_data"
# ALPHA4_SIGNAL_STATE lets the live Bybit mirror read an isolated signal ledger
# (e.g. alpha4_live_signal_state.json) instead of the frozen fleet paper ledger.
PAPER_STATE = Path(os.getenv("ALPHA4_SIGNAL_STATE", str(DATA_DIR / "alpha4_state.json")))
MIRROR_STATE = Path(os.getenv("ALPHA4_MIRROR_STATE", str(DATA_DIR / "alpha4_bybit_mirror_state.json")))
ENV_FILE = Path(os.getenv("ALPHA4_MIRROR_ENV_FILE", str(ROOT / "bybit_alpha4.env")))
LOCK_FILE = Path(os.getenv("ALPHA4_MIRROR_LOCK", str(DATA_DIR / "alpha4_bybit_mirror.lock")))
LOCK_STALE_SECONDS = 120  # lock mtime older than this = owner presumed dead (heartbeat below)
# An exchange_closed mark is a cooldown, not a life sentence: our OWN TP/SL
# bracket closes a leg while the paper book still holds it, which would
# otherwise pin that symbol forever. Expire the mark so the slot can reopen.
EXTERNAL_CLOSED_TTL = float(os.getenv("ALPHA4_EXTERNAL_CLOSED_TTL", "900"))

PAPER_STALE_MS = int(os.getenv("ALPHA4_MIRROR_STALE_MS", "180000"))  # 3 min
POLL_SECONDS = int(os.getenv("ALPHA4_MIRROR_INTERVAL", "10"))
LEVERAGE = float(os.getenv("ALPHA4_BYBIT_LEVERAGE", "10"))
STAKE_PCT = float(os.getenv("ALPHA4_BYBIT_STAKE_PCT", "0.25"))
PER_LEG_PCT = float(os.getenv("ALPHA4_BYBIT_PER_LEG_PCT", "0"))  # >0 (with MARGIN_PER_LEG=0): compounding ticket = PER_LEG_PCT * equity per leg (operator 2026-12-09)
MAX_TICKET_MARGIN_USD = float(os.getenv("ALPHA4_BYBIT_MAX_TICKET_MARGIN", "0"))  # 0=no cap; when >0 caps per-leg margin so more equity => more legs (dynamic)
# Hard TOTAL live-notional ceiling across all mirrored legs (USD). 0 = unlimited.
# OPERATOR 2026-12-02: $10 cap so a $10 account can never stack >$10 of exposure
# (at 10x a per-leg ticket alone is ~$10 notional; without a total cap several
# legs would sum to many multiples of the account).
MAX_TOTAL_NOTIONAL_USD = float(os.getenv("ALPHA4_BYBIT_MAX_TOTAL_NOTIONAL", "0"))
# Fixed initial margin per NEW live ticket (USD). 0 = legacy book-share sizing.
# OPERATOR 2026-10-21: $2.00 margin per ticket on the Alpha4 Bybit mirror.
MARGIN_PER_LEG = float(os.getenv("ALPHA4_BYBIT_MARGIN_PER_LEG", "2"))
# Keep a little free margin above the fixed ticket for fees/maintenance. Without
# this, a $2 ticket against ~$2.20 free gets rejected 110007 "ab not enough".
MARGIN_BUFFER_USD = float(os.getenv("ALPHA4_BYBIT_MARGIN_BUFFER", "0.30"))
# Live protective bracket (OPERATOR 2026-12-03): the real Bybit book runs its
# OWN TP/SL, independent of the paper brain (alpha5 uses +8%/-4%). At 20x the
# venue liquidates ~3% away, so a 4% stop can never fire; a 2.5% SL sits INSIDE
# liquidation and actually protects the position. Applied on open and
# re-asserted every cycle (drift/missing only, no redundant writes).
TP_PCT = float(os.getenv("ALPHA4_BYBIT_TP_PCT", "0.10"))
SL_PCT = float(os.getenv("ALPHA4_BYBIT_SL_PCT", "0.025"))
BRACKET_TOL = float(os.getenv("ALPHA4_BYBIT_BRACKET_TOL", "0.0008"))
# OPERATOR 2026-12-06: shorts paused. Shorts are dropped from the desired book,
# so the mirror neither opens them nor keeps a live short (an existing one is
# treated as an orphan and closed). Re-enable without a code change:
#   set ALPHA4_NO_SHORTS=0
PAUSE_SHORTS = str(os.getenv("ALPHA4_NO_SHORTS", "1")).lower() not in ("0", "false", "no")
# Live drawdown circuit breaker (OPERATOR 2026-12-03): the mirror stops opening
# NEW legs once live equity falls DD_HALT_PCT below its own session peak. Exits,
# orphan closes and bracket re-arms still run. Auto-resumes when equity recovers
# above the line, or on manual re-arm (create the re-arm file). Independent of
# the paper brain, whose breaker is driven by paper P&L at a different SL.
DD_HALT_PCT = float(os.getenv("ALPHA4_BYBIT_DD_HALT_PCT", "0.25"))
REARM_FILE = Path(os.getenv("ALPHA4_BREAKER_REARM",
                            str(DATA_DIR / "alpha4_breaker_rearm.json")))
_EQUITY_PEAK = {"v": 0.0}
_BREAKER = {"halted": False, "since": None}
LINK_PREFIX = os.getenv("ALPHA4_MIRROR_LINK_PREFIX", "a4")

# Symbols alpha4 holds on paper but that are not tradable Bybit USDT linear
# perps (or otherwise permanently un-sizable). Retried every SKIP_RETRY_S in
# case a listing appears, but excluded from the drift check and logged once
# instead of every cycle (a paper leg we CANNOT mirror is not a mirror defect).
SKIP_RETRY_S = int(os.getenv("ALPHA4_MIRROR_SKIP_RETRY_S", "3600"))
_SKIP = {}  # SYMBOL -> (reason, recorded_at)


def _skip_reason(symbol):
    """Return the active skip reason for a symbol, or None (and clear if stale).

    Temporary margin blocks expire in TEMP_FAIL_S so a slot freed by a closing
    leg is picked up within a minute; permanent skips (symbol not a Bybit perp)
    keep the full SKIP_RETRY_S backoff.
    """
    rec = _SKIP.get(symbol.upper())
    if not rec:
        return None
    reason, at = rec
    ttl = TEMP_FAIL_S if any(t in str(reason) for t in TEMP_FAIL_REASONS) else SKIP_RETRY_S
    if time.time() - at > ttl:
        _SKIP.pop(symbol.upper(), None)
        return None
    return reason


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


MIRROR_LOG = DATA_DIR / "alpha4_bybit_mirror.log"


def _log(msg: str) -> None:
    """Console + file. The file matters: the launcher runs the mirror without
    a redirect, so bracket failures were invisible after the fact (2026-12-06).

    Neither sink may raise. On 2026-12-13 a full disk made ``print`` throw
    OSError inside a cycle, the error handler logged through this function and
    threw again, and the process exited with nothing on stderr. Losing a log
    line is acceptable; losing the mirror is not.
    """
    line = f"[{_ts()}] {msg}"
    try:
        print(line, flush=True)
    except (OSError, ValueError):
        pass
    try:
        with open(MIRROR_LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def acquire_lock() -> bool:
    """Single-instance guard. Returns False if another live mirror holds the lock.

    2026-10-17 fix: the old guard required a SUCCESSFUL os.kill(pid, 0) probe,
    which raises for every non-console process on Windows (the mirror runs
    detached), so a live owner was misread as dead and duplicates spawned by
    CIM-blind watchdog passes stole the lock and traded alongside the original
    for ~26h. Now a fresh heartbeat (lock mtime < LOCK_STALE_SECONDS, refreshed
    every cycle by refresh_lock) is itself proof of life; the pid probe is only
    used to break ties on an aged lock.
    """
    try:
        if LOCK_FILE.exists():
            parts = LOCK_FILE.read_text(encoding="utf-8").split()
            pid = int(parts[0]) if parts else 0
            age = time.time() - LOCK_FILE.stat().st_mtime
            if pid and pid != os.getpid():
                alive = age < LOCK_STALE_SECONDS
                if not alive:
                    try:
                        os.kill(pid, 0)  # POSIX existence probe (unreliable on Windows)
                        alive = True
                    except OSError:
                        alive = False
                if alive:
                    _log(f"another mirror is alive (pid={pid}, lock_age={int(age)}s); exiting")
                    return False
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        LOCK_FILE.write_text(f"{os.getpid()} {_ts()}", encoding="utf-8")
        return True
    except Exception as exc:  # never block on the lock layer
        _log(f"lock check skipped ({exc})")
        return True


def refresh_lock() -> bool:
    """Heartbeat: keep the lock mtime fresh; exit if another pid stole it.

    Returns False when the lock is owned by a different pid (another mirror
    started and won the race) so the caller can stop trading immediately.
    """
    try:
        if not LOCK_FILE.exists():
            LOCK_FILE.write_text(f"{os.getpid()} {_ts()}", encoding="utf-8")
            return True
        parts = LOCK_FILE.read_text(encoding="utf-8").split()
        if parts and parts[0].isdigit() and int(parts[0]) != os.getpid():
            _log(f"lock stolen by pid={parts[0]}; exiting to avoid double trading")
            return False
        os.utime(LOCK_FILE)
        return True
    except Exception as exc:
        _log(f"lock heartbeat skipped ({exc})")
        return True


def release_lock() -> None:
    try:
        if LOCK_FILE.exists():
            parts = LOCK_FILE.read_text(encoding="utf-8").split()
            if parts and int(parts[0]) == os.getpid():
                LOCK_FILE.unlink()
    except Exception:
        pass


def build_adapter():
    """Construct the Bybit adapter + config from bybit_alpha4.env."""
    from scripts.exchanges.bybit_adapter import BybitConfig
    from scripts.exchanges import get_exchange
    cfg = BybitConfig.from_env(
        env_file=str(ENV_FILE),
        autotrade_keys=("ALPHA4_BYBIT_AUTOTRADE", "BYBIT_AUTOTRADE"))
    return cfg, get_exchange("bybit", config=cfg)


def load_paper_desired():
    """Return ({SYMBOL: direction}, age_ms) or (None, None) when unreadable."""
    try:
        raw = json.loads(PAPER_STATE.read_text(encoding="utf-8"))
    except Exception as exc:
        _log(f"paper state unreadable ({exc})")
        return None, None
    age_ms = (time.time() - PAPER_STATE.stat().st_mtime) * 1000.0
    desired = {}
    _ENTRY_PROB.clear()
    _PAPER_META.clear()
    for sym, pos in (raw.get("open_positions") or {}).items():
        direction = str((pos or {}).get("direction") or "").lower()
        if direction == "short" and PAUSE_SHORTS:
            continue
        if direction in ("long", "short"):
            key = str(sym).upper()
            desired[key] = direction
            try:
                _ENTRY_PROB[key] = float((pos or {}).get("entry_rank")
                                         or (pos or {}).get("entry_prob") or 0.0)
            except Exception:
                _ENTRY_PROB[key] = 0.0
            try:
                _PAPER_META[key] = (
                    (pos or {}).get("entry_time"),
                    float((pos or {}).get("entry_price") or 0.0))
            except Exception:
                _PAPER_META[key] = (None, 0.0)
    return desired, age_ms, bool(raw.get("trading_enabled", True))


def load_live(adapter):
    """Return ({SYMBOL: Position}) from Bybit, or None on read failure."""
    from scripts.exchanges.base import VenueError
    try:
        positions = adapter.get_positions()
    except VenueError as exc:
        _log(f"bybit position read FAILED: {exc}")
        return None
    if positions is None:
        _log("bybit position read returned None (unknown)")
        return None
    out = {}
    for p in positions:
        out[str(p.symbol).upper()] = p
    return out


def load_account(adapter, live):
    """Real account numbers for the dashboard. Best-effort; None where unknown.

    available = TRUE free margin (equity - committed initial margin) so the
    Command Center's "free" is real. The raw adapter figure is wallet-inclusive
    on this UNIFIED account and is reported separately as available_reported.
    """
    acct = {"equity": None, "available": None, "unrealized": None,
            "free_margin": None, "available_reported": None}
    try:
        v = adapter.get_equity()
        acct["equity"] = float(v) if v is not None else None
    except Exception:
        pass
    try:
        v = adapter.get_available_balance()
        acct["available_reported"] = float(v) if v is not None else None
    except Exception:
        pass
    _fm = _free_margin(adapter)
    if _fm is not None:
        acct["free_margin"] = float(_fm)
        acct["available"] = float(_fm)
    try:
        acct["unrealized"] = sum(float(getattr(p, "unrealized_pnl", 0.0) or 0.0)
                                 for p in (live or {}).values())
    except Exception:
        pass
    return acct


FM_TTL_SEC = 5.0
MIN_NOTIONAL_USD = float(os.getenv("ALPHA4_BYBIT_MIN_NOTIONAL", "5"))
# Size above the venue minimum: the lot-size rounding in size_market_order can
# shave a $5.00 target to $4.95 and Bybit then rejects it (notional_too_small).
MIN_NOTIONAL_PAD = float(os.getenv("ALPHA4_BYBIT_MIN_NOTIONAL_PAD", "1.4"))
# A free-margin block is TEMPORARY (a closing leg frees margin), so it must
# not be cached like a permanent "not listed on Bybit" skip.
TEMP_FAIL_S = int(os.getenv("ALPHA4_MIRROR_TEMP_RETRY_S", "60"))
TEMP_FAIL_REASONS = ("insufficient_free_margin", "notional_too_small",
                     "ab_not_enough", "insufficient_margin",
                     "total_notional_cap",
                     # OPERATOR 2026-12-15: qty_invalid comes from a zero
                     # available-balance read while a just-closed leg's margin
                     # is still releasing. Caching it for SKIP_RETRY_S (1h)
                     # silently froze a symbol for an hour with no log line.
                     "qty_invalid")
_FM_CACHE = {"ts": 0.0, "eq": None, "free": None}
# Freshness guard (operator 2026-12-11). A paper leg that sat in the margin queue
# is not the signal that was scored: the move it predicted may already have
# happened. Measured 2026-12-11: median 411s from signal to Bybit fill, with
# entry drift up to +1.96%/-1.62% against a 6%/2% bracket — the fill, not the
# signal, was wrong. Refuse a late entry instead of chasing it.
#   0 = disabled. Age is measured from the paper ledger's entry_time (UTC).
MAX_SIGNAL_AGE_S = float(os.getenv("ALPHA4_MAX_SIGNAL_AGE_S", "120"))
# Absolute price drift vs the paper entry price, e.g. 0.005 = 0.50%.
MAX_ENTRY_DRIFT_PCT = float(os.getenv("ALPHA4_MAX_ENTRY_DRIFT_PCT", "0.005"))
_INTENDED = {"n": 0}  # paper legs we intend to mirror (set once per cycle)
# Notional opened so far THIS cycle. The `live` snapshot is taken once at cycle
# start, so a second leg opened in the same pass would otherwise still see the
# old (pre-open) book and bypass MAX_TOTAL_NOTIONAL_USD. Reset each cycle.
_CYCLE_NOTIONAL = {"v": 0.0}
# Entry conviction per symbol (from the paper brain's entry_prob). When the
# notional cap can only fund a subset of the desired book, open the HIGHEST
# conviction legs first instead of alphabetically. Refreshed every cycle in
# load_paper_desired(); empty -> alphabetical fallback.
_ENTRY_PROB = {}
# Freshness metadata per desired symbol: (entry_time_iso, paper_entry_price).
# A leg that waited minutes for free margin is no longer the signal we scored —
# opening it at market pays the drift. Refreshed every cycle in
# load_paper_desired(); the guard reads it in _entry_staleness().
_PAPER_META = {}
# External-close handling: a symbol the mirror held last cycle that is now flat
# on the venue while the paper brain still wants it was closed OUTSIDE the
# mirror (manual close / liquidation / venue stop). Do not fight it — mark it
# exchange_closed and skip it, so the freed notional opens a DIFFERENT alpha5
# asset. The mark clears once the paper leg itself closes.
_PREV_LIVE = set()
_EXTERNAL_CLOSED = {}


def _ticket_margin(equity, free, n, leverage):
    """Initial margin for one new leg.

    MARGIN_PER_LEG > 0 is a fixed per-ticket budget and wins over the legacy
    book-share model. With 0, split the configured total book stake across the
    desired legs, floored at the venue minimum. Returns None when free margin
    cannot fund the required fixed ticket.
    """
    if MARGIN_PER_LEG > 0:
        if float(free) < MARGIN_PER_LEG + MARGIN_BUFFER_USD:
            return None
        return MARGIN_PER_LEG
    if PER_LEG_PCT > 0:
        # Compounding per-leg ticket: scales with equity (operator 2026-12-09).
        share = float(equity) * PER_LEG_PCT
        min_leg = MIN_NOTIONAL_USD * MIN_NOTIONAL_PAD
        floor_margin = min_leg / leverage if leverage else min_leg
        ticket = max(share, floor_margin)
        # Dynamic legs: cap ticket so depositing more equity increases leg count
        # instead of making each leg larger. 0 = no cap (legacy behavior).
        if MAX_TICKET_MARGIN_USD > 0:
            ticket = max(min(ticket, float(MAX_TICKET_MARGIN_USD)), floor_margin)
        if float(free) < ticket + MARGIN_BUFFER_USD:
            return None
        return ticket
    n = max(int(n or 0), 1)
    share = (float(equity) * STAKE_PCT) / n
    min_leg = MIN_NOTIONAL_USD * MIN_NOTIONAL_PAD
    floor_margin = min_leg / leverage if leverage else min_leg
    return min(max(share, floor_margin), float(free))


def _margin_state(adapter):
    """(equity, free_margin) cached ~5s. free = equity - committed initial margin.

    WHY (operator 2026-10-17): get_available_balance() returns the UNIFIED
    account's wallet-inclusive totalAvailableBalance, so it never falls as
    legs open. Every leg was sized at STAKE_PCT of the WHOLE wallet (~$50
    notional / ~$5 margin), 4 legs consumed the $20 account and Bybit refused
    every further leg with "ab not enough for new order" while the mirror
    retried all afternoon. True free margin lets the mirror size each new leg
    against what is actually free.
    """
    now = time.time()
    if _FM_CACHE["eq"] is not None and (now - _FM_CACHE["ts"]) < FM_TTL_SEC:
        return _FM_CACHE["eq"], _FM_CACHE["free"]
    eq = None
    try:
        v = adapter.get_equity()
        eq = float(v) if v is not None else None
    except Exception:
        eq = None
    free = None
    if eq is not None:
        used = 0.0
        try:
            for p in (adapter.get_positions() or []):
                im = None
                raw = getattr(p, "raw", None) or {}
                for key in ("initialMargin", "positionIM", "positionInitialMargin"):
                    v = raw.get(key)
                    if v not in (None, ""):
                        try:
                            im = float(v)
                            break
                        except (TypeError, ValueError):
                            continue
                if im is None:
                    lev = float(getattr(p, "leverage", 0.0) or 0.0)
                    if lev > 0:
                        im = (abs(float(getattr(p, "size", 0.0) or 0.0))
                              * float(getattr(p, "mark_price", 0.0) or 0.0) / lev)
                used += abs(float(im or 0.0))
        except Exception:
            used = 0.0
        free = max(0.0, eq - used)
    _FM_CACHE.update({"ts": now, "eq": eq, "free": free})
    return eq, free


def _free_margin(adapter):
    """True free margin only (None when equity is unreadable)."""
    return _margin_state(adapter)[1]


def _live_notional(live):
    """Sum abs(size * price) across live Bybit positions, in USD notional."""
    total = 0.0
    for p in (live or {}).values():
        try:
            size = abs(float(getattr(p, "size", 0.0) or 0.0))
            px = float(getattr(p, "mark_price", 0.0) or 0.0) \
                or float(getattr(p, "entry_price", 0.0) or 0.0)
            total += size * px
        except (TypeError, ValueError):
            continue
    return total


def _bracket_target(entry, direction):
    """(take_profit, stop_loss) price for a leg at the configured live TP/SL."""
    if direction == "long":
        return entry * (1.0 + TP_PCT), entry * (1.0 - SL_PCT)
    return entry * (1.0 - TP_PCT), entry * (1.0 + SL_PCT)


def _bracket_ok(p):
    """True when the position already carries the live TP/SL (within tolerance)."""
    raw = getattr(p, "raw", None) or {}
    try:
        cur_sl = float(raw.get("stopLoss") or 0.0)
        cur_tp = float(raw.get("takeProfit") or 0.0)
    except (TypeError, ValueError):
        return False
    entry = float(getattr(p, "entry_price", 0.0) or 0.0)
    direction = str(getattr(p, "side", "") or "").lower()
    if entry <= 0 or direction not in ("long", "short") or cur_sl <= 0 or cur_tp <= 0:
        return False
    tp, sl = _bracket_target(entry, direction)
    tol = entry * BRACKET_TOL
    if abs(cur_sl - sl) > tol:
        return False
    if abs(cur_tp - tp) <= tol:
        return True
    # TP missing but mark already past it -> nothing left to arm on that side.
    mark = float(getattr(p, "mark_price", 0.0) or 0.0)
    if mark > 0:
        if direction == "long" and mark >= tp:
            return True
        if direction == "short" and mark <= tp:
            return True
    return False


def _set_bracket(adapter, symbol, direction, entry, do_trade, mark=None):
    """Attach the live TP/SL bracket (mark-price trigger) to one position.

    Skips a side whose target is already on the wrong side of the mark (Bybit
    rejects a TP below the mark for a long, etc.). At least one side must remain.
    """
    if direction not in ("long", "short") or not entry or entry <= 0:
        return
    tp, sl = _bracket_target(float(entry), direction)
    if mark and mark > 0:
        if direction == "long":
            if tp <= mark:
                tp = None
            if sl >= mark:
                sl = None
        else:
            if tp >= mark:
                tp = None
            if sl <= mark:
                sl = None
    # NEVER CLEAR AN EXISTING STOP (2026-12-06). Bybit's trading-stop endpoint
    # replaces the whole config: passing stop_loss=None wipes the live stop.
    # A leg that had already traded through its target therefore came back
    # with TP only - naked at 20x - and one CKB leg ran 5% (-100% of margin)
    # before the mirror closed it. Keep whatever the venue already holds.
    _cur_sl = _cur_tp = 0.0
    try:
        _p = adapter.get_position(symbol)
        _raw = (getattr(_p, "raw", None) or {}) if _p is not None else {}
        _cur_sl = float(_raw.get("stopLoss") or 0.0)
        _cur_tp = float(_raw.get("takeProfit") or 0.0)
    except Exception:
        pass
    if sl is None and _cur_sl > 0:
        sl = _cur_sl
    if tp is None and _cur_tp > 0:
        tp = _cur_tp
    if sl is None:
        # Could not arm a stop and none exists: do not ride an unprotected leg.
        _log(f"{symbol}: no stop could be armed (mark={mark}); closing unprotected")
        try:
            _close_one(adapter, symbol, do_trade, "unprotected: no stop")
        except Exception as exc:
            _log(f"{symbol}: unprotected close failed ({exc})")
        return
    if tp is None and sl is None:
        return
    if not do_trade:
        _log(f"DRY would set bracket {symbol} TP={tp} SL={sl}")
        return
    try:
        adapter.set_position_stop(symbol, take_profit=tp, stop_loss=sl)
        parts = []
        if tp is not None:
            parts.append(f"TP={tp:.6g} (+{TP_PCT*100:g}%)")
        if sl is not None:
            parts.append(f"SL={sl:.6g} (-{SL_PCT*100:g}%)")
        _log(f"BRACKET {symbol} {direction} " + " ".join(parts))
        # VERIFY the venue now holds a stop at the distance we asked for.
        # A silently-unarmed stop is how the CKB leg ran 5% naked.
        try:
            _vp = adapter.get_position(symbol)
            _vr = (getattr(_vp, "raw", None) or {}) if _vp is not None else {}
            _vsl = float(_vr.get("stopLoss") or 0.0)
            _ventry = float(getattr(_vp, "entry_price", 0.0) or 0.0) if _vp else 0.0
            if _vsl <= 0:
                _log(f"{symbol}: stop did not stick - closing unprotected")
                _close_one(adapter, symbol, do_trade, "unprotected: stop not applied")
            elif _ventry > 0:
                got = (abs(_vsl - _ventry) / _ventry) * 100.0
                if abs(got - SL_PCT * 100.0) > 0.35:
                    _log(f"{symbol}: stop distance {got:.2f}% != policy "
                         f"{SL_PCT*100:g}% (entry {_ventry:.6g} sl {_vsl:.6g})")
        except Exception as exc:
            _log(f"{symbol}: bracket verify skipped ({exc})")
    except Exception as exc:
        msg = str(exc)
        if "not modified" in msg.lower() or "34040" in msg:
            _log(f"BRACKET {symbol} already set (no change)")
        else:
            _log(f"BRACKET {symbol} FAILED: {exc}")


def _entry_staleness(symbol, adapter):
    """Is this paper leg still worth opening? Returns (reason, detail) or (None, "").

    Two independent ways an entry goes bad while it waits for margin:
      * AGE    - the brain's read is old; its edge decays within minutes.
      * DRIFT  - price has already travelled, so a market fill buys the move's
                 tail while the 2% stop stays anchored to the new, worse price.
    Both are hard skips: no fill is strictly better than a late fill here.
    """
    ts, ref_px = _PAPER_META.get(symbol, (None, 0.0))
    age = None
    if ts:
        try:
            t = datetime.fromisoformat(str(ts))
            if t.tzinfo is None:            # the brain writes naive UTC
                t = t.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - t).total_seconds()
        except Exception:
            age = None
    if age is not None and MAX_SIGNAL_AGE_S > 0 and age > MAX_SIGNAL_AGE_S:
        return (f"signal_age_{age:.0f}s",
                f"signal is {age:.0f}s old (> {MAX_SIGNAL_AGE_S:.0f}s)")
    if ref_px and ref_px > 0 and MAX_ENTRY_DRIFT_PCT > 0:
        try:
            px = adapter.last_price(symbol)
        except Exception:
            px = None
        if px:
            drift = float(px) / float(ref_px) - 1.0
            if abs(drift) > MAX_ENTRY_DRIFT_PCT:
                return (f"entry_drift_{drift * 100:+.2f}pct",
                        f"price moved {drift * 100:+.2f}% from signal entry "
                        f"{ref_px:g} (limit {MAX_ENTRY_DRIFT_PCT * 100:.2f}%)")
    return None, ""


def _open_one(adapter, symbol, direction, do_trade, live=None):
    """Size to the live FREE margin and open a verified Bybit market position.

    Returns a reason string when the symbol could not be sized (so the caller
    can cache a permanent skip), else None.
    """
    from scripts.bybit_trading import size_market_order, open_execution_outcome
    from scripts.exchanges.base import VenueError
    eq, free = _margin_state(adapter)
    if eq is None or free is None:
        try:
            eq = float(adapter.get_equity() or 0.0)
            free = float(adapter.get_available_balance() or 0.0)
        except VenueError as exc:
            _log(f"{symbol}: balance read failed ({exc}); skip")
            return None
    # Clamp leverage to the instrument's max (some Bybit perps cap at 5x).
    lev = LEVERAGE
    try:
        inst = adapter.get_instrument(symbol)
        if inst is not None and getattr(inst, "max_leverage", None):
            lev = min(LEVERAGE, float(inst.max_leverage))
    except VenueError:
        pass
    # Per-leg BUDGET (operator 2026-10-17): split the account across the paper
    # book instead of demanding STAKE_PCT of the WHOLE wallet per leg (which
    # capped the mirror at 4 fat legs on a $20 account). STAKE_PCT is now the
    # TOTAL margin the book may use - the same footprint alpha8 runs live
    # (~25% of equity across ~8 legs) - floored at the venue's minimum leg so
    # small books still trade, and capped by true free margin so we never
    # over-commit.
    n = max(int(_INTENDED.get("n") or 0), 1)
    min_leg = MIN_NOTIONAL_USD * MIN_NOTIONAL_PAD
    per_leg_margin = _ticket_margin(eq, free, n, lev)
    if per_leg_margin is None:
        # Show the ticket actually required (per-leg % of equity, but never
        # below the venue min leg) -- printing the raw share logged "$0.00
        # cannot fund ticket $0.00" on a swept wallet, which read as broken
        # sizing when it was really an empty account.
        _floor = (MIN_NOTIONAL_USD * MIN_NOTIONAL_PAD) / lev if lev else 0.0
        _req = (MARGIN_PER_LEG if MARGIN_PER_LEG > 0
                else max(float(eq) * PER_LEG_PCT, _floor))
        _log(f"{symbol}: free margin ${free:,.2f} cannot fund ticket "
             f"${_req:,.2f} + ${MARGIN_BUFFER_USD:,.2f} buffer "
             f"(book {n} legs); skip")
        return "insufficient_free_margin"
    target = per_leg_margin * lev
    if target < min_leg:
        _log(f"{symbol}: free margin ${free:,.2f} cannot fund a "
             f"${min_leg:,.2f} min leg (book {n} legs, target "
             f"${target:,.2f}); skip")
        return "insufficient_free_margin"
    if MAX_TOTAL_NOTIONAL_USD > 0 and live is not None:
        live_notional = _live_notional(live) + _CYCLE_NOTIONAL["v"]
        remaining = MAX_TOTAL_NOTIONAL_USD - live_notional
        if remaining < min_leg:
            _log(f"{symbol}: total notional cap ${MAX_TOTAL_NOTIONAL_USD:,.2f} "
                 f"reached (live ${live_notional:,.2f}); skip")
            return "total_notional_cap"
        if target > remaining:
            _log(f"{symbol}: capping notional ${target:,.2f} -> ${remaining:,.2f} "
                 f"(total cap ${MAX_TOTAL_NOTIONAL_USD:,.2f}, live ${live_notional:,.2f})")
            target = remaining
    if MARGIN_PER_LEG > 0:
        _log(f"{symbol}: fixed ticket ${per_leg_margin:,.2f} margin "
             f"-> ${target:,.2f} notional at {lev:g}x (free ${free:,.2f})")
    try:
        sized = size_market_order(adapter, symbol, direction, target, lev)
    except VenueError as exc:
        reason = str(getattr(exc, "reason", exc))
        _log(f"{symbol}: cannot size ({reason}); skip")
        return reason
    if not do_trade:
        _log(f"DRY would OPEN {symbol} {direction} qty={sized.qty} "
             f"@ {sized.execution_price} (notional ${sized.notional:,.2f} lev={lev:g})")
        return None
    out = open_execution_outcome(adapter, symbol, direction, sized.qty,
                                 lev, link_prefix=LINK_PREFIX,
                                 catastrophic_fraction=SL_PCT)
    if out.ok:
        try:
            _CYCLE_NOTIONAL["v"] += float(getattr(sized, "notional", 0.0) or target or 0.0)
        except (TypeError, ValueError):
            _CYCLE_NOTIONAL["v"] += float(target or 0.0)
        oid = getattr(getattr(out, "order", None), "order_id", None)
        _log(f"OPENED {symbol} {direction} qty={sized.qty} "
             f"@ ~{sized.execution_price} order={oid}")
        # Arm the live TP/SL bracket on the VENUE'S AVERAGE ENTRY, never on the
        # pre-trade reference price (2026-12-06). sized.execution_price is
        # adapter.last_price() taken before the order; on a fast tape the fill
        # can land several percent away, which arms the stop at the WRONG
        # distance - a CKB leg was stopped 5% away instead of 0.7%.
        fill_px = float(getattr(getattr(out, "fill", None), "vwap", 0.0) or 0.0) \
            or float(sized.execution_price or 0.0)
        entry_px = 0.0
        try:
            _pos = adapter.get_position(symbol)
            if _pos is not None:
                entry_px = float(getattr(_pos, "entry_price", 0.0) or 0.0)
        except Exception:
            entry_px = 0.0
        if entry_px > 0 and fill_px > 0:
            drift = (entry_px / fill_px - 1.0) * 100.0
            if abs(drift) > 0.20:
                _log(f"{symbol}: reference {fill_px:.6g} vs venue entry "
                     f"{entry_px:.6g} ({drift:+.2f}%) - bracketing on venue entry")
        if entry_px > 0:
            fill_px = entry_px
        _set_bracket(adapter, symbol, direction, fill_px, do_trade, mark=fill_px)
    else:
        _log(f"OPEN {symbol} FAILED: {out.error} ({out.reason})")
    return None


def _close_one(adapter, symbol, do_trade, why):
    """Close and verify a Bybit position as flat."""
    from scripts.bybit_trading import close_execution_outcome
    if not do_trade:
        _log(f"DRY would CLOSE {symbol} ({why})")
        return
    out = close_execution_outcome(adapter, symbol, link_prefix=LINK_PREFIX)
    if out.ok:
        _log(f"CLOSED {symbol} ({why})")
    else:
        _log(f"CLOSE {symbol} FAILED: {out.error} ({out.reason})")


def _touch_state() -> None:
    """Refresh the mirror-state mtime while a long open/close cycle is running.

    The watchdog treats a >120s-old state file as a wedged mirror and kills it.
    Opening a large book (one venue round-trip per leg) can legitimately take
    longer than that, so heartbeat the mtime between legs; the content is still
    rewritten atomically at the end of the cycle.
    """
    try:
        if MIRROR_STATE.exists():
            os.utime(MIRROR_STATE)
    except Exception:
        pass


def cycle(cfg, adapter, do_trade):
    desired, age_ms, signal_trading = load_paper_desired()
    if desired is None:
        return None
    # Per-leg margin budget is split across the book we intend to mirror.
    _INTENDED["n"] = len(desired)
    live = load_live(adapter)
    if live is None:
        return None
    _CYCLE_NOTIONAL["v"] = 0.0  # fresh budget for this cycle's opens
    stale = age_ms is not None and age_ms > PAPER_STALE_MS
    _touch_state()

    # External-close detection (before we decide what to open this cycle).
    _mark_external_closes(live, desired)

    # Live drawdown breaker: halt NEW opens once equity is DD_HALT_PCT below the
    # session peak. Exits, orphan closes and bracket re-arms still run.
    _eq_now, _free_now = _margin_state(adapter)
    breaker_halted = _breaker_tick(_eq_now)

    def _dir(p):
        return str(getattr(p, "side", "") or "").lower()

    # Enforce the live TP/SL bracket on every held leg we intend to keep. This
    # re-arms legs opened before the bracket policy and corrects drift; a leg
    # already at target costs no API write. Protective, so it runs even when
    # entries are paused or the paper ledger is stale.
    for sym, p in sorted(live.items()):
        if sym not in desired or _bracket_ok(p):
            continue
        _set_bracket(adapter, sym, _dir(p),
                     float(getattr(p, "entry_price", 0.0) or 0.0), do_trade,
                     mark=float(getattr(p, "mark_price", 0.0) or 0.0))
        _touch_state()

    actions = []
    if not signal_trading:
        _log("signal trading PAUSED: no new opens; exits still resolve")
    # 1) Orphans: held on Bybit but not in the paper ledger -> close.
    for sym in sorted(live):
        if sym not in desired:
            _close_one(adapter, sym, do_trade, "orphan: no paper leg")
            _touch_state()
            actions.append(f"close-orphan:{sym}")

    # 2) Desired: open what is missing, fix an opposite leg.
    #    Cap-limited books open the highest-conviction legs first (entry_prob),
    #    never alphabetical, so a tight total-notional cap keeps the best legs.
    unmirrorable = {}
    for sym in sorted(desired, key=lambda s: -_ENTRY_PROB.get(s, 0.0)):
        want = desired[sym]
        have = live.get(sym)
        if have is not None and _dir(have) == want:
            continue
        if sym in _EXTERNAL_CLOSED:
            # Closed on the venue while paper still holds it — do not reopen
            # this symbol; let a different desired asset use the slot.
            unmirrorable[sym] = "exchange_closed"
            continue
        if not signal_trading:
            if have is not None and _dir(have) != want:
                _close_one(adapter, sym, do_trade, "paused: close opposite leg")
                _touch_state()
                actions.append(f"close-paused:{sym}")
            else:
                unmirrorable[sym] = "signal_paused"
                actions.append(f"skip-paused:{sym}")
            continue
        if breaker_halted:
            # Live drawdown breaker: no new exposure; let the book recover.
            unmirrorable[sym] = "breaker_halted"
            actions.append(f"skip-breaker:{sym}")
            continue
        reason = _skip_reason(sym)
        if reason:
            unmirrorable[sym] = reason
            continue
        if stale:
            _log(f"{sym}: paper ledger stale ({age_ms/1000:.0f}s); no new opens")
            break
        late, why = _entry_staleness(sym, adapter)
        if late:
            _log(f"{sym}: late entry blocked ({why}); no open")
            unmirrorable[sym] = late
            actions.append(f"skip-late:{sym}")
            continue
        if have is not None and _dir(have) != want:
            _close_one(adapter, sym, do_trade, f"flip {_dir(have)}->{want}")
            actions.append(f"flip:{sym}")
        fail = _open_one(adapter, sym, want, do_trade, live)
        _touch_state()
        if fail:
            # Permanent-ish (e.g. not a Bybit linear perp): remember so we do
            # not retry/log every cycle, and keep it out of the drift check.
            _SKIP[sym.upper()] = (fail, time.time())
            unmirrorable[sym] = fail
            actions.append(f"skip:{sym}:{fail}")
        else:
            actions.append(f"open:{sym}:{want}")

    acct = load_account(adapter, live)
    missing = sorted(s for s in desired if s not in live and s not in unmirrorable)
    extra = sorted(s for s in live if s not in desired)
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "env": cfg.env,
        "autotrade": cfg.autotrade,
        "margin_per_leg": MARGIN_PER_LEG,
        "margin_buffer": MARGIN_BUFFER_USD,
        "stake_pct": STAKE_PCT,
        "per_leg_pct": PER_LEG_PCT,
        "paper_age_s": round((age_ms or 0) / 1000.0, 1),
        "paper_positions": desired,
        "live_positions": {k: {"direction": _dir(p), "size": float(p.size or 0.0),
                               "entry_price": float(getattr(p, "entry_price", 0.0) or 0.0),
                               "mark_price": float(getattr(p, "mark_price", 0.0) or 0.0),
                               "unrealized_pnl": float(getattr(p, "unrealized_pnl", 0.0) or 0.0),
                               "leverage": float(getattr(p, "leverage", 0.0) or 0.0),
                               "tp": float((getattr(p, "raw", None) or {}).get("takeProfit") or 0.0),
                               "sl": float((getattr(p, "raw", None) or {}).get("stopLoss") or 0.0)}
                           for k, p in live.items()},
        "account": acct,
        "sync": {"missing_live": missing, "extra_live": extra,
                 "unmirrorable": unmirrorable,
                 "in_sync": not missing and not extra},
        "external_closed": {k: v for k, v in _EXTERNAL_CLOSED.items()},
        "equity_peak": _EQUITY_PEAK["v"],
        "breaker": {"halted": _BREAKER["halted"], "since": _BREAKER["since"],
                    "dd_halt_pct": DD_HALT_PCT},
        "actions": actions,
    }


def write_status(snapshot) -> None:
    if snapshot is None:
        return
    try:
        MIRROR_STATE.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    except Exception:
        pass


def _mark_external_closes(live, desired) -> None:
    """Flag legs that vanished from the venue while the paper book still holds them.

    A symbol held at the start of the previous cycle that is now flat on Bybit,
    but still listed by the paper brain, was closed OUTSIDE the mirror (manual
    close, liquidation, venue stop). Mark it exchange_closed so the open loop
    skips reopening it and the freed notional funds a different asset. Marks
    clear as soon as the paper leg itself closes.
    """
    now_s = time.time()
    cur_live = set(live)
    if _PREV_LIVE:
        for sym in sorted(_PREV_LIVE - cur_live):
            if sym in desired:
                _EXTERNAL_CLOSED[sym] = now_s
                _log(f"{sym}: flat on exchange but still in paper book -> "
                     f"exchange_closed (skip reopen; another asset takes the slot)")
    for sym in [s for s in _EXTERNAL_CLOSED if s not in desired]:
        _EXTERNAL_CLOSED.pop(sym, None)
    for sym, ts in list(_EXTERNAL_CLOSED.items()):
        if (now_s - float(ts or 0)) > EXTERNAL_CLOSED_TTL:
            _EXTERNAL_CLOSED.pop(sym, None)
            _log(f"{sym}: exchange_closed cooldown expired "
                 f"({EXTERNAL_CLOSED_TTL:.0f}s) -> eligible to reopen")
    _PREV_LIVE.clear()
    _PREV_LIVE.update(cur_live)


def _breaker_tick(eq):
    """Update the live drawdown breaker; return True when new opens are halted.

    Peak is the mirror's own session high-water mark (persisted across restarts).
    A manual re-arm file resets the peak to current equity and clears the halt.
    """
    if eq is None or float(eq) <= 0:
        return bool(_BREAKER["halted"])
    eq = float(eq)
    if REARM_FILE.exists():
        try:
            REARM_FILE.unlink()
        except Exception:
            pass
        _EQUITY_PEAK["v"] = eq
        _BREAKER.update({"halted": False, "since": None})
        _log(f"BREAKER RE-ARM: peak reset to live equity ${eq:.2f}")
    if eq > _EQUITY_PEAK["v"]:
        _EQUITY_PEAK["v"] = eq
    peak = _EQUITY_PEAK["v"]
    dd = (peak - eq) / peak if peak else 0.0
    if not _BREAKER["halted"] and dd >= DD_HALT_PCT:
        _BREAKER.update({"halted": True,
                         "since": datetime.now(timezone.utc).isoformat()})
        _log(f"BREAKER HALT: live equity ${eq:.2f} is {dd:.1%} below peak "
             f"${peak:.2f} (>= {DD_HALT_PCT:.0%}); no new opens, exits still run")
    elif _BREAKER["halted"] and dd < DD_HALT_PCT:
        _BREAKER.update({"halted": False, "since": None})
        _log(f"BREAKER RESUME: live equity ${eq:.2f} recovered to {dd:.1%} below peak")
    return bool(_BREAKER["halted"])


def hydrate_state() -> None:
    """Restore cross-restart memory of the live book + exchange-closed marks.

    The mirror restarts (watchdog/crash) between cycles. Without this, a leg
    that vanished from the venue while the process was down would be reopened
    instead of treated as exchange_closed. Read-only; never writes orders.
    """
    try:
        raw = json.loads(MIRROR_STATE.read_text(encoding="utf-8"))
    except Exception:
        return
    try:
        _PREV_LIVE.clear()
        _PREV_LIVE.update(str(k).upper() for k in (raw.get("live_positions") or {}))
    except Exception:
        pass
    try:
        for k, v in (raw.get("external_closed") or {}).items():
            _EXTERNAL_CLOSED[str(k).upper()] = float(v)
    except Exception:
        pass
    try:
        _EQUITY_PEAK["v"] = float(raw.get("equity_peak") or 0.0)
    except Exception:
        pass
    try:
        _b = raw.get("breaker") or {}
        _BREAKER["halted"] = bool(_b.get("halted"))
        _BREAKER["since"] = _b.get("since")
    except Exception:
        pass


def main() -> int:
    from log_maintenance import install_stream_guard  # local: keep import cost off hot paths
    for _name in ("stdout", "stderr"):
        setattr(sys, _name, install_stream_guard(getattr(sys, _name, None)))
    ap = argparse.ArgumentParser(description="Alpha 4 -> Bybit mirror executor")
    ap.add_argument("--once", action="store_true", help="Run one reconcile cycle")
    ap.add_argument("--interval", type=int, default=POLL_SECONDS)
    ap.add_argument("--status", action="store_true", help="Print status and exit")
    ap.add_argument("--no-trade", action="store_true",
                    help="Force read-only (never write orders)")
    args = ap.parse_args()

    if not ENV_FILE.exists():
        _log(f"FATAL: {ENV_FILE.name} not found; cannot bind Bybit")
        return 2

    cfg, adapter = build_adapter()
    _log(f"bybit mirror starting: env={cfg.env} base={cfg.base_url} "
         f"autotrade={cfg.autotrade} creds={cfg.has_credentials} "
         f"leverage={LEVERAGE:g} stake={STAKE_PCT:g} "
         f"margin_per_leg={MARGIN_PER_LEG:g} margin_buffer={MARGIN_BUFFER_USD:g} "
         f"per_leg_pct={PER_LEG_PCT:g}")

    hydrate_state()

    if args.status:
        snap = cycle(cfg, adapter, do_trade=False)
        print(json.dumps(snap, indent=2))
        return 0

    do_trade = bool(cfg.autotrade) and not args.no_trade
    if not do_trade:
        _log("READ-ONLY posture (ALPHA4_BYBIT_AUTOTRADE=false or --no-trade). "
             "No orders will be written.")

    if not acquire_lock():
        return 3

    try:
        if args.once:
            write_status(cycle(cfg, adapter, do_trade))
            return 0
        while True:
            try:
                if not refresh_lock():
                    break
                write_status(cycle(cfg, adapter, do_trade))
            except Exception as exc:
                _log(f"cycle error: {exc}")
            time.sleep(max(2, args.interval))
    except KeyboardInterrupt:
        _log("interrupted")
    finally:
        release_lock()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
