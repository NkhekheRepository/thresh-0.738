"""Live account snapshot for Alpha Command Center — alpha7 / alphax only.

Read-only, shared account. Fetches real Binance USDT-M futures account
via signed GET /fapi/v2/account using keys from live.env. Short TTL cache
prevents rate-limit; failures fall back to paper state (caller must handle None).

No runner import — backend must stay decoupled from dry_runner mutexes.
"""
import hashlib
import hmac
import os
import time
from pathlib import Path
from urllib.parse import urlencode

import requests

from portable_paths import DRY_DATA, MODELS, ROOT  # portable path shim (deploy bundle)

LIVE_ENV = ROOT / "live.env"
LIVE_FAPI_BASE = "https://fapi.binance.com"
TTL_SEC = 10  # cache
BAN_ERR_TTL_SEC = 300  # after a ban/rate-limit, back off hard
TIME_SYNC_INTERVAL = 30 * 60  # 30 min

_cache = {"ts": 0.0, "data": None, "err": None}
_time_offset_ms = None
_time_sync_at = 0.0


def _shared_ban_active():
    """Cross-process ban flag (alpha_system/scripts/ban_guard.py). The dashboard
    polls on a fixed cadence with no trading need, so it must never be the
    process that renews a ban — check the shared flag before any call."""
    try:
        import sys as _sys
        if str(ROOT) not in _sys.path:
            _sys.path.insert(0, str(ROOT))
        from scripts import ban_guard as _bg
        return _bg.is_banned()
    except Exception:
        return False


def _shared_note_ban(text):
    try:
        import sys as _sys
        if str(ROOT) not in _sys.path:
            _sys.path.insert(0, str(ROOT))
        from scripts import ban_guard as _bg
        _bg.note_ban_message(text, "dashboard")
    except Exception:
        pass


def _read_live_keys():
    """Parse live.env for BINANCE_API_KEY / SECRET. Return (key, secret) or (None,None)."""
    try:
        if not LIVE_ENV.exists():
            return None, None
        kv = {}
        for line in LIVE_ENV.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            kv[k] = v
        key = (kv.get("BINANCE_API_KEY") or "").strip()
        sec = (kv.get("BINANCE_API_SECRET") or "").strip()
        if len(key) < 20 or len(sec) < 20:
            return None, None
        return key, sec
    except Exception:
        return None, None


def _live_server_offset():
    global _time_offset_ms, _time_sync_at
    now = time.time()
    if _time_offset_ms is not None and (now - _time_sync_at) < TIME_SYNC_INTERVAL:
        return _time_offset_ms
    if _shared_ban_active():
        return _time_offset_ms if _time_offset_ms is not None else 0
    try:
        r = requests.get(f"{LIVE_FAPI_BASE}/fapi/v1/time", timeout=5)
        if r.status_code == 200:
            server_ms = int(r.json().get("serverTime", 0))
            if server_ms:
                _time_offset_ms = server_ms - int(time.time() * 1000)
                _time_sync_at = now
                return _time_offset_ms
    except Exception:
        pass
    # if sync fails, keep prior offset or 0
    return _time_offset_ms if _time_offset_ms is not None else 0


def _live_timestamp_ms():
    return int(time.time() * 1000) + (_live_server_offset() or 0)


def _sign(params: dict, secret: str) -> str:
    qs = urlencode(params)
    return hmac.new(secret.encode(), qs.encode(), hashlib.sha256).hexdigest()


def _fetch_account(api_key: str, api_secret: str):
    ts = _live_timestamp_ms()
    params = {"timestamp": ts, "recvWindow": 50000}
    qs = urlencode(params)
    sig = hmac.new(api_secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
    url = f"{LIVE_FAPI_BASE}/fapi/v2/account?{qs}&signature={sig}"
    r = requests.get(url, headers={"X-MBX-APIKEY": api_key}, timeout=8)
    if r.status_code != 200:
        if r.status_code in (418, 429):
            _shared_note_ban(r.text)
        raise RuntimeError(f"fapi account {r.status_code}: {r.text[:300]}")
    return r.json()


def get_live_snapshot(force: bool = False):
    """Fetch and cache live account snapshot. Returns dict or None on error.

    Dict: {equity, wallet, available, unrealized, positions[], fetched_at}
    positions: filtered to abs(positionAmt)>0 with normalized fields.
    """
    now = time.time()
    if not force and _cache["data"] is not None and (now - _cache["ts"]) < TTL_SEC:
        return _cache["data"]
    # Also cache errors for TTL to avoid hammering on bad keys
    if not force and _cache["err"] is not None and (now - _cache["ts"]) < TTL_SEC:
        return None
    # Never probe during a known shared ban — a dashboard refresh must not be
    # the request that renews it. Serve stale cache instead.
    if not force and _shared_ban_active():
        if _cache["data"] is not None:
            return _cache["data"]
        _cache.update({"ts": now, "data": None, "err": "shared IP ban active"})
        return None

    api_key, api_secret = _read_live_keys()
    if not api_key or not api_secret:
        _cache.update({"ts": now, "data": None, "err": "no keys"})
        return None
    try:
        j = _fetch_account(api_key, api_secret)
        # Parse balances
        try:
            equity = float(j.get("totalMarginBalance", j.get("totalWalletBalance", 0)) or 0)
        except Exception:
            equity = 0.0
        try:
            wallet = float(j.get("totalWalletBalance", 0) or 0)
        except Exception:
            wallet = equity
        try:
            available = float(j.get("availableBalance", 0) or 0)
        except Exception:
            available = 0.0
        try:
            unrealized = float(j.get("totalUnrealizedProfit", 0) or 0)
        except Exception:
            unrealized = 0.0

        raw_positions = j.get("positions") or []
        positions = []
        for p in raw_positions:
            try:
                amt = float(p.get("positionAmt", 0) or 0)
            except Exception:
                continue
            if abs(amt) == 0:
                continue
            try:
                entry = float(p.get("entryPrice", 0) or 0)
            except Exception:
                entry = 0.0
            try:
                mark = float(p.get("markPrice", p.get("entryPrice", 0)) or 0)
            except Exception:
                mark = entry
            try:
                upnl = float(p.get("unRealizedProfit", p.get("unrealizedProfit", 0)) or 0)
            except Exception:
                upnl = 0.0
            try:
                notional = float(p.get("notional", 0) or 0)
                if notional == 0 and entry and amt:
                    notional = abs(amt) * (mark or entry)
            except Exception:
                notional = 0.0
            try:
                lev = int(float(p.get("leverage", 20)))
            except Exception:
                lev = 20
            positions.append({
                "symbol": str(p.get("symbol", "")),
                "positionAmt": amt,
                "entryPrice": entry,
                "markPrice": mark,
                "unRealizedProfit": upnl,
                "notional": notional,
                "leverage": lev,
                "isolated": bool(p.get("isolated", False)),
                "positionSide": str(p.get("positionSide", "BOTH")),
                "updateTime": p.get("updateTime"),
            })

        snap = {
            "equity": equity,
            "wallet": wallet,
            "available": available,
            "unrealized": unrealized,
            "positions": positions,
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _cache.update({"ts": now, "data": snap, "err": None})
        return snap
    except Exception as e:
        _cache.update({"ts": now, "data": None, "err": str(e)[:300]})
        return None


def clear_cache():
    _cache.update({"ts": 0.0, "data": None, "err": None})
