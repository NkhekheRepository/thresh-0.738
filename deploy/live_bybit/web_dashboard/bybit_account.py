"""Bybit account snapshot for Alpha Command Center — alpha4 (mirror-reported).

alpha4 runs as a paper brain; alpha4_bybit_mirror.py replicates its book on
Bybit MAINNET and writes dry_data/alpha4_bybit_mirror_state.json. This module
maps that file to the SAME snapshot contract live_account.get_live_snapshot()
returns for the Binance live path, so the backend's live overlay is uniform
across venues.

File-based by design: the dashboard makes NO signed exchange calls, so it can
never consume Bybit rate limits or renew a ban. Staleness is surfaced so a dead
mirror cannot masquerade as a fresh account.

No runner import — backend must stay decoupled from dry_runner mutexes.
"""
import json
import os
from portable_paths import DRY_DATA, MODELS, ROOT  # portable path shim (deploy bundle)
import time

MIRROR_STATE = str(DRY_DATA / "alpha4_bybit_mirror_state.json")
STALE_SEC = 120  # mirror writes ~every 10s; >2 min means it is not updating

_cache = {"ts": 0.0, "data": None, "err": None}
TTL_SEC = 5


def _load_mirror():
    try:
        with open(MIRROR_STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def get_bybit_snapshot(force: bool = False):
    """Return a live-snapshot-shaped dict, or None if unavailable.

    Keys mirror live_account: {equity, wallet, available, unrealized,
    positions[], fetched_at}. Plus {state_age_sec, stale, sync, autotrade}.
    positions[] carry symbol, positionAmt (signed), entryPrice, markPrice,
    unRealizedProfit, notional, leverage, positionSide.
    """
    now = time.time()
    if not force and _cache["data"] is not None and (now - _cache["ts"]) < TTL_SEC:
        return _cache["data"]
    if not force and _cache["err"] is not None and (now - _cache["ts"]) < TTL_SEC:
        return None

    if not os.path.exists(MIRROR_STATE):
        _cache.update({"ts": now, "data": None, "err": "mirror state file not found"})
        return None
    try:
        age = now - os.path.getmtime(MIRROR_STATE)
        raw = _load_mirror()
        if not isinstance(raw, dict):
            _cache.update({"ts": now, "data": None, "err": "mirror state unreadable"})
            return None
        acct = raw.get("account") or {}
        equity = float(acct.get("equity") or 0.0)
        available = float(acct.get("available") or 0.0)
        live_positions = raw.get("live_positions") or {}
        unrealized = acct.get("unrealized")
        if unrealized is None:
            unrealized = sum(float(p.get("unrealized_pnl") or 0.0)
                             for p in live_positions.values())
        unrealized = float(unrealized or 0.0)
        # Bybit walletBalance excludes unrealized PnL; the Binance contract's
        # "wallet" is the same concept, so derive it back out of equity.
        wallet = equity - unrealized

        positions = []
        for sym, p in live_positions.items():
            try:
                direction = str(p.get("direction") or "").lower()
                size = float(p.get("size") or 0.0)
                if size == 0 or direction not in ("long", "short"):
                    continue
                amt = size if direction == "long" else -size
                entry = float(p.get("entry_price") or 0.0)
                mark = float(p.get("mark_price") or entry or 0.0)
                positions.append({
                    "symbol": str(sym),
                    "positionAmt": amt,
                    "entryPrice": entry,
                    "markPrice": mark,
                    "unRealizedProfit": float(p.get("unrealized_pnl") or 0.0),
                    "notional": abs(amt) * (mark or entry),
                    "leverage": float(p.get("leverage") or 0.0),
                    "tp": float(p.get("tp") or 0.0),
                    "sl": float(p.get("sl") or 0.0),
                    "isolated": False,
                    "positionSide": "LONG" if amt > 0 else "SHORT",
                    "updateTime": None,
                })
            except Exception:
                continue

        snap = {
            "equity": equity,
            "wallet": wallet,
            "available": available,
            "unrealized": unrealized,
            "positions": positions,
            "fetched_at": str(raw.get("ts") or ""),
            "state_age_sec": round(age, 1),
            "stale": age > STALE_SEC,
            "sync": raw.get("sync") or {},
            "autotrade": bool(raw.get("autotrade")),
            "env": raw.get("env"),
        }
        _cache.update({"ts": now, "data": snap, "err": None})
        return snap
    except Exception as e:
        _cache.update({"ts": now, "data": None, "err": str(e)[:300]})
        return None


# --- Live session stats for alpha4 (NOT the paper ledger) --------------------
#
# The paper brain and the real Bybit book have different bases (paper peak
# ~$64 vs live ~$17), so any hero number that mixes them (session P&L,
# VS PEAK) is fiction. The mirror state has no time series, so the dashboard
# samples live equity into a small local file while it polls — no exchange
# calls, no runner coupling — and derives session P&L / peak / drawdown
# from that curve alone.

CURVE_FILE = str(DRY_DATA / "alpha4_live_curve.json")
SAMPLE_SEC = 60  # at most one equity sample per minute
CURVE_MAX_POINTS = 20000  # ~2 weeks at 1/min


def _load_curve():
    try:
        with open(CURVE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return [p for p in data if isinstance(p, dict) and p.get("t")]
    except Exception:
        pass
    return []


def _save_curve(points):
    try:
        tmp = CURVE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(points[-CURVE_MAX_POINTS:], fh)
        os.replace(tmp, CURVE_FILE)
    except Exception:
        pass


def _append_sample(equity):
    """Best-effort sampling of live equity while the dashboard is polling."""
    now = time.time()
    pts = _load_curve()
    if pts:
        try:
            if (now - float(pts[-1].get("t") or 0)) < SAMPLE_SEC:
                return pts
        except Exception:
            pass
    pts.append({"t": round(now, 1), "e": round(float(equity), 8)})
    _save_curve(pts)
    return pts


def get_bybit_session():
    """LIVE session stats for alpha4 from the sampled equity curve.

    session_pnl = live equity now - first sample of the current UTC day;
    peak/drawdown over ALL live samples. None when the mirror is missing.
    """
    snap = get_bybit_snapshot()
    if not snap:
        return None
    equity = float(snap.get("equity") or 0.0)
    pts = _append_sample(equity)
    if not pts:
        return None
    try:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        todays = [p for p in pts
                  if time.strftime("%Y-%m-%d",
                                   time.gmtime(float(p.get("t") or 0))) == day]
    except Exception:
        todays = []
    start_eq = float(todays[0]["e"]) if todays else equity
    peak = max([float(p["e"]) for p in pts] + [equity])
    dd = max(0.0, (peak - equity) / peak) if peak else 0.0
    pnl = equity - start_eq
    return {
        "live": True,
        "equity": round(equity, 6),
        "session_pnl": round(pnl, 6),
        "session_pct": round(pnl / start_eq * 100, 4) if start_eq else 0.0,
        "session_start_equity": round(start_eq, 6),
        "session_start_ts": todays[0]["t"] if todays else None,
        "session_samples": len(todays),
        "peak_equity": round(peak, 6),
        "drawdown": round(dd, 6),
        "stale": bool(snap.get("stale")),
        "state_age_sec": snap.get("state_age_sec"),
        "curve": [{"t": p["t"], "e": p["e"]} for p in pts[-2000:]],
    }


# --- Real venue trade ledger ------------------------------------------------
#
# The mirror writes no fills ledger, so alpha4's trade/history pages used to
# show the PAPER signal book ($0.03, 3,000+ paper trades) while the hero NAV
# showed the real Bybit account. These helpers read the venue's own
# /v5/position/closed-pnl (read-only) so history means what it says.
#
# Deliberately cached and failure-tolerant: the backend must never go blank or
# block on a signed call, so any error falls back to the caller's paper path.

VENUE_PNL_TTL = 90.0
VENUE_PNL_PAGES = 6
VENUE_PNL_LOOKBACK_S = 7 * 24 * 3600
_vpnl = {"ts": 0.0, "data": None, "err": None}


def _build_adapter():
    """Lazily import the mirror's Bybit adapter (same env file, read-only use)."""
    import sys
    root = os.environ.get("ALPHA_SYSTEM_DIR") or str(ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    cwd = os.getcwd()
    try:
        os.chdir(root)
        import alpha4_bybit_mirror as M
        _cfg, adapter = M.build_adapter()
        return adapter
    finally:
        try:
            os.chdir(cwd)
        except Exception:
            pass


def get_venue_closed_pnl(force: bool = False):
    """Real closed Bybit legs, normalized to the dashboard trade-row contract.

    Newest last. None when the venue is unreachable so callers keep their
    existing (paper) behaviour instead of showing an empty page.
    """
    now = time.time()
    if not force:
        if _vpnl["data"] is not None and (now - _vpnl["ts"]) < VENUE_PNL_TTL:
            return _vpnl["data"]
        if _vpnl["err"] is not None and (now - _vpnl["ts"]) < VENUE_PNL_TTL:
            return None
    try:
        adapter = _build_adapter()
        start_ms = int((now - VENUE_PNL_LOOKBACK_S) * 1000)
        rows = []
        cursor = None
        for _ in range(VENUE_PNL_PAGES):
            params = {"category": "linear", "limit": 100, "startTime": start_ms}
            if cursor:
                params["cursor"] = cursor
            res = adapter._request("GET", "/v5/position/closed-pnl",
                                   params=params, signed=True, allow_failure=True)
            if not res:
                break
            rows.extend(res.get("list") or [])
            cursor = res.get("nextPageCursor")
            if not cursor:
                break
        rows.sort(key=lambda r: int(r.get("updatedTime") or 0))
        out = []
        wins = 0
        for i, r in enumerate(rows, 1):
            try:
                pnl = float(r.get("closedPnl") or 0.0)
            except (TypeError, ValueError):
                pnl = 0.0
            if pnl > 0:
                wins += 1
            try:
                entry = float(r.get("avgEntryPrice") or 0.0)
                exit_ = float(r.get("avgExitPrice") or 0.0)
            except (TypeError, ValueError):
                entry = exit_ = 0.0
            # 'Sell' closes a long, 'Buy' closes a short.
            direction = "long" if str(r.get("side", "")).lower() == "sell" else "short"
            pct = ((exit_ - entry) / entry * 100.0) if entry else 0.0
            if direction == "short":
                pct = -pct
            ts = int(r.get("updatedTime") or 0) / 1000.0
            out.append({
                "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) if ts else "",
                "bot_id": "ALPHA4",
                "strategy_id": "BYBIT_LIVE",
                "config_epoch": "",
                "symbol": str(r.get("symbol") or ""),
                "dir": direction,
                "entry": entry,
                "exit": exit_,
                "resolve": "market",
                "pnl_pct": round(pct, 4),
                "pnl_dollar": round(pnl, 6),
                "pnl": round(pnl, 6),
                "qty": r.get("qty"),
                "leverage": r.get("leverage"),
                "reason": "VENUE",
                "risk_budget": "",
                "equity": "",
                "trades": i,
                "wr": round(wins / i * 100.0, 2) if i else 0.0,
                "probability": 0.0,
                "governor_state": "",
                "regime": "",
                "venue": "bybit",
            })
        _vpnl.update({"ts": now, "data": out, "err": None})
        return out
    except Exception as e:
        _vpnl.update({"ts": now, "data": None, "err": str(e)[:300]})
        return None


def clear_cache():
    _cache.update({"ts": 0.0, "data": None, "err": None})
    _vpnl.update({"ts": 0.0, "data": None, "err": None})
