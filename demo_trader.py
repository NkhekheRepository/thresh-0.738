#!/usr/bin/env python3
"""
Demo Futures trader — places real orders on https://demo-fapi.binance.com
Uses BINANCE_DEMO_API_KEY / BINANCE_DEMO_API_SECRET from .env
Only active when BINANCE_USE_DEMO=true (or explicit flag).
"""

import hmac, hashlib, time, requests, os, json
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / '.env')
except Exception:
    pass

from binance_config import (
    BINANCE_DEMO_FAPI_BASE, BINANCE_DEMO_API_KEY, BINANCE_DEMO_API_SECRET,
    BINANCE_LIVE_FAPI_BASE, BINANCE_API_KEY, BINANCE_API_SECRET,
    USE_LIVE,
)

# Route to live USDT-M futures when USE_LIVE, else demo futures.
if USE_LIVE:
    BASE = BINANCE_LIVE_FAPI_BASE
    _API_KEY = BINANCE_API_KEY
    _API_SECRET = BINANCE_API_SECRET
else:
    BASE = BINANCE_DEMO_FAPI_BASE
    _API_KEY = BINANCE_DEMO_API_KEY
    _API_SECRET = BINANCE_DEMO_API_SECRET

_lot_cache = {}
_filter_cache = {}  # symbol -> {step, maxQty, minQty, tick}
_balance_cache = {'ts': 0, 'val': None}

# BAN-AWARE (2026-09-27): the fleet shares one API key on a shared carrier-NAT
# IP, so a `-1003` ban hits every process at once. Worse, every failed call a
# bot makes *while banned* counts as a further violation and extends the ban —
# and a ban means no exit can fire, which is how a poll-only-stop strategy gets
# liquidated. So every signed/request path in this module consults banned_now()
# FIRST and returns the safe failure value without touching the network.
# Ban state comes from two sources: this process's own failed calls
# (_ban_until) and the shared poller's snapshot (ban_until_ms), so a ban the
# poller discovers propagates to all runners without each of them failing once.
_ban_until = 0.0


def _note_ban(text):
    """Record a ban lift timestamp from a `-1003` message. Returns True if banned."""
    global _ban_until
    try:
        import re as _re
        import time as _t
        m = _re.search(r'banned until (\d+)', str(text or ''))
        if m:
            _ban_until = max(_ban_until, int(m.group(1)) / 1000.0)
            try:
                from scripts import ban_guard as _bg
                _bg.note_ban_until(int(m.group(1)) / 1000.0, "demo_trader")
            except Exception:
                pass
            return True
        if '-1003' in str(text or ''):
            _ban_until = max(_ban_until, _t.time() + 600.0)
            try:
                from scripts import ban_guard as _bg
                _bg.note_ban_until(_t.time() + 600.0, "demo_trader")
            except Exception:
                pass
            return True
    except Exception:
        pass
    return False


def banned_now():
    """True while a known IP ban is in force. No API call should be attempted."""
    import time as _t
    now = _t.time()
    if now < _ban_until:
        return True
    # shared cross-process flag (scripts/ban_guard.py) — any process that hits
    # a ban publishes it; everyone else honours it without burning a call.
    try:
        from scripts import ban_guard as _bg
        if _bg.is_banned():
            return True
    except Exception:
        pass
    # poller's discovery (shared_feed snapshot) — no failed call needed
    try:
        import shared_feed as _sf
        d = _sf.load_snapshot()
        if d:
            bu = int(d.get('ban_until_ms') or 0)
            if bu / 1000.0 > now:
                return True
    except Exception:
        pass
    return False

    def get_demo_usdt_balance():
        """Fetch demo USDT available balance, cached 30s."""
        import time
        now = time.time()
        if now - _balance_cache['ts'] < 30 and _balance_cache['val'] is not None:
            return _balance_cache['val']
        if banned_now():
            # BAN-AWARE (2026-09-29): signed call, fired every cycle. Renewing
            # the -1003 here is what kept the ban permanently alive.
            return _balance_cache['val'] if _balance_cache['val'] is not None else 0.0
        try:
            from binance_config import sign_query
            p = sign_query({}, secret=_API_SECRET)
            r = requests.get(f"{BASE}/fapi/v2/balance", params=p, headers=_headers(), timeout=5)
            if r.status_code == 200:
                for b in r.json():
                    if b.get('asset') == 'USDT':
                        v = float(b.get('availableBalance', 0) or b.get('balance', 0))
                        _balance_cache['ts'] = now
                        _balance_cache['val'] = v
                        return v
            else:
                _note_ban(getattr(r, 'text', ''))
        except Exception:
            pass
    return _balance_cache['val'] if _balance_cache['val'] is not None else 4888.0

def _sign(params):
    """Sign a fapi request with a SERVER-SYNCED timestamp + recvWindow.

    The previous implementation signed with the raw local clock and no
    recvWindow. Local clock ran ~1s ahead of fapi.binance.com, so every live
    order was rejected with -1021 "Timestamp for this request was 1000ms ahead
    of the server's time". Production and demo fapi are different servers with
    different clocks, so the live signer is used when USE_LIVE.
    """
    if USE_LIVE:
        from binance_config import sign_live_query
        return sign_live_query(params, _API_SECRET)
    from binance_config import sign_query
    return sign_query(params, secret=_API_SECRET)

def _headers():
    return {'X-MBX-APIKEY': _API_KEY}


# GLOBAL BAN INTERCEPTOR (2026-09-29). Every signed Binance call in this process
# goes through requests.get/post. A -1003 is RENEWED by any request served while
# banned, so during a ban the only correct action is to send nothing. Individual
# function-level guards kept missing new callers (get_balance, the equity probe,
# the account gate) and the ban never lapsed. This wraps the transport instead,
# so it holds no matter who calls. Public market data (klines/ticker) is
# untouched — those carry no API key and are needed to keep the tape fresh.
_BAN_INTERCEPT_INSTALLED = False


def _install_ban_interceptor():
    global _BAN_INTERCEPT_INSTALLED
    if _BAN_INTERCEPT_INSTALLED:
        return
    try:
        import requests as _rq
    except Exception:
        return
    _orig_get = _rq.get
    _orig_post = _rq.post

    def _blocked(url):
        try:
            u = str(url)
            if not u.startswith('http'):
                return False
            if 'binance.com' not in u:
                return False
            # public data endpoints carry no signature and are not rate-limited
            # the way signed calls are; let them through.
            for pub in ('/fapi/v1/klines', '/fapi/v1/ticker', '/fapi/v1/depth',
                        '/fapi/v1/exchangeInfo', '/fapi/v1/time',
                        '/fapi/v1/premiumIndex', '/fapi/v1/openInterest'):
                if pub in u:
                    return False
            return banned_now()
        except Exception:
            return False

    def _guarded_get(url, *a, **kw):
        if _blocked(url):
            raise RuntimeError('IP ban active - request suppressed (would renew ban)')
        return _orig_get(url, *a, **kw)

    def _guarded_post(url, *a, **kw):
        if _blocked(url):
            raise RuntimeError('IP ban active - request suppressed (would renew ban)')
        return _orig_post(url, *a, **kw)

    _rq.get = _guarded_get
    _rq.post = _guarded_post
    _BAN_INTERCEPT_INSTALLED = True

    def get_balance(asset='USDT'):
        """Get available balance for a asset on futures account."""
        if not _API_KEY or not _API_SECRET:
            return None
        if banned_now():
            # BAN-AWARE (2026-09-29): this is a SIGNED call fired on every bot
            # cycle. During a -1003 it was one of the main things RENEWING the
            # ban, so the expiry never lapsed. Callers treat None as unknown.
            return None
        params = {'timestamp': int(time.time()*1000)}
        params = _sign(params)
        try:
            r = requests.get(f"{BASE}/fapi/v2/balance", params=params, headers=_headers(), timeout=10)
            r.raise_for_status()
            data = r.json()
            for b in data:
                if b['asset'] == asset:
                    return float(b['availableBalance'])
        except Exception:
            return None
        return None

_exchange_info_cache = {'ts': 0.0, 'data': None}
_EXCHANGE_INFO_TTL = 24 * 3600
_EXCHANGE_INFO_FILE = Path(__file__).resolve().parent / 'dry_data' / 'exchange_info_cache.json'


def _load_exchange_info_offline():
    """Last-known exchangeInfo from disk, so filter lookups survive a ban."""
    try:
        if time.time() - _exchange_info_cache['ts'] < _EXCHANGE_INFO_TTL:
            return _exchange_info_cache['data']
    except Exception:
        pass
    try:
        if _EXCHANGE_INFO_FILE.exists() and \
                time.time() - _EXCHANGE_INFO_FILE.stat().st_mtime < _EXCHANGE_INFO_TTL:
            data = json.loads(_EXCHANGE_INFO_FILE.read_text())
            _exchange_info_cache.update({'ts': time.time(), 'data': data})
            return data
    except Exception:
        pass
    return None


def _get_exchange_info():
    """Cached exchangeInfo (weight 20 per call) backed by a 24h disk cache."""
    if time.time() - _exchange_info_cache['ts'] < _EXCHANGE_INFO_TTL and \
            _exchange_info_cache['data'] is not None:
        return _exchange_info_cache['data']
    try:
        r = requests.get(f"{BASE}/fapi/v1/exchangeInfo", timeout=10)
        r.raise_for_status()
        data = r.json()
        _exchange_info_cache.update({'ts': time.time(), 'data': data})
        try:
            _EXCHANGE_INFO_FILE.parent.mkdir(parents=True, exist_ok=True)
            _EXCHANGE_INFO_FILE.write_text(json.dumps(data))
        except Exception:
            pass
        return data
    except Exception:
        return _load_exchange_info_offline()


def get_symbol_filters(symbol):
    if symbol in _filter_cache:
        return _filter_cache[symbol]
    data = _get_exchange_info()
    if data:
        for s in data.get('symbols', []):
            if s['symbol'] == symbol:
                lot = next((f for f in s['filters'] if f['filterType'] == 'LOT_SIZE'), None)
                mlot = next((f for f in s['filters'] if f['filterType'] == 'MARKET_LOT_SIZE'), None)
                pricef = next((f for f in s['filters'] if f['filterType'] == 'PRICE_FILTER'), None)
                min_not = next((f for f in s['filters'] if f['filterType'] == 'MIN_NOTIONAL'), None)
                if lot:
                    filt = {
                        'stepSize': lot['stepSize'],
                        'maxQty': lot['maxQty'],
                        'minQty': lot['minQty'],
                        'tickSize': pricef['tickSize'] if pricef else '0.01',
                        'minNotional': min_not['notional'] if min_not else '5',
                        'marketMaxQty': mlot['maxQty'] if mlot else lot['maxQty'],
                        'marketMinQty': mlot['minQty'] if mlot else lot['minQty'],
                        'marketStep': mlot['stepSize'] if mlot else lot['stepSize'],
                    }
                    _filter_cache[symbol] = filt
                    _lot_cache[symbol] = float(lot['stepSize'])
                    return filt
    filt = {'stepSize': '1', 'maxQty': '1000000', 'minQty': '1', 'tickSize': '0.01', 'minNotional': '5', 'marketMaxQty': '30000', 'marketMinQty': '1', 'marketStep': '1'}
    _filter_cache[symbol] = filt
    return filt

def get_step_size(symbol):
    if symbol in _lot_cache:
        return float(_lot_cache[symbol])
    return float(get_symbol_filters(symbol)['stepSize'])

def get_demo_position(symbol):
    """Return signed demo position amt for symbol (0 if flat)."""
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_API_SECRET)
        r = requests.get(f"{BASE}/fapi/v2/positionRisk", params=p, headers=_headers(), timeout=5)
        if r.status_code == 200:
            for pos in r.json():
                if pos.get('symbol') == symbol:
                    return float(pos.get('positionAmt', 0) or 0)
    except Exception:
        pass
    return 0.0

def get_demo_position_checked(symbol):
    """Signed live position amount, or None when the query itself failed
    (non-200/exception, e.g. an IP ban). Never conflates failure with flat."""
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_API_SECRET)
        r = requests.get(f"{BASE}/fapi/v2/positionRisk", params=p, headers=_headers(), timeout=5)
        if r.status_code == 200:
            for pos in r.json():
                if pos.get('symbol') == symbol:
                    return float(pos.get('positionAmt', 0) or 0)
            return 0.0
        return None
    except Exception:
        return None

_hold_cache = {'ts': 0.0, 'data': None}

def get_live_holdings(ttl=9):
    """{SYMBOL: signed positionAmt} for the whole live account in ONE
    positionRisk call (cached `ttl` secs). Returns None when the query itself
    failed (ban/exception) so callers never conflate failure with flat.
    Shared-account helper: lets sibling bots see each other's live positions
    without one HTTP call per symbol."""
    import time as _t
    now = _t.time()
    if _hold_cache['data'] is not None and now - _hold_cache['ts'] < ttl:
        return _hold_cache['data']
    # SHARED-FEED: one positionRisk read for the whole fleet (see get_account_equity).
    try:
        import shared_feed as _sf
        _p = _sf.get_positions(max_age=max(ttl * 2, 20))
        if _p is not None:
            _hold_cache['ts'] = now
            _hold_cache['data'] = _p
            return _p
    except Exception:
        pass
    if banned_now():
        # BAN-AWARE: a call now would fail AND extend the ban. The poller will
        # refresh the snapshot when the ban lifts; until then behave as no-data.
        return None
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_API_SECRET)
        r = requests.get(f"{BASE}/fapi/v2/positionRisk", params=p, headers=_headers(), timeout=5)
        if r.status_code != 200:
            _note_ban(getattr(r, 'text', ''))
            return None
        out = {}
        for pos in r.json():
            try:
                amt = float(pos.get('positionAmt', 0) or 0)
            except Exception:
                continue
            if abs(amt) > 1e-9:
                out[pos.get('symbol')] = amt
        _hold_cache['ts'] = now
        _hold_cache['data'] = out
        return out
    except Exception:
        return None

_acct_ok_cache = {'ts': 0.0, 'ok': True, 'err': None}

_equity_cache = {'ts': 0.0, 'val': None}


def get_account_equity(ttl=10):
    """Shared-account total equity (totalMarginBalance, incl. unrealized).

    Unlike get_balance() (availableBalance, shrinks when ANY bot on the
    shared account locks margin), this only moves with PnL/deposits — safe
    for the LIVE DD kill-switch, session-start baseline, and HEAT cap.
    Returns None when the query fails (callers must skip the gate, not halt).
    """
    import time as _t
    now = _t.time()
    if _equity_cache['val'] is not None and now - _equity_cache['ts'] < ttl:
        return _equity_cache['val']
    # SHARED-FEED: prefer the fleet-wide poller's snapshot. Every bot reading
    # equity independently is what burns request weight and trips IP bans on a
    # shared NAT IP; one poller serves them all. Falls through to a direct call
    # when the poller is not running or its snapshot is stale.
    try:
        import shared_feed as _sf
        _v = _sf.get_equity(max_age=max(ttl * 2, 20))
        if _v is not None and _v > 0:
            _equity_cache['ts'] = now
            _equity_cache['val'] = float(_v)
            return float(_v)
    except Exception:
        pass
    if not _API_KEY or not _API_SECRET:
        return None
    if banned_now():
        # BAN-AWARE: do not extend the ban; behave as no-data (callers skip).
        return _equity_cache['val']
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_API_SECRET)
        r = requests.get(f"{BASE}/fapi/v2/account", params=p, headers=_headers(), timeout=8)
        if r.status_code == 200:
            j = r.json()
            v = float(j.get("totalMarginBalance", j.get("totalWalletBalance", 0)) or 0)
            if v > 0:
                _equity_cache['ts'] = now
                _equity_cache['val'] = v
                return v
        else:
            _note_ban(getattr(r, 'text', ''))
    except Exception:
        pass
    return _equity_cache['val']


def get_recent_transfers(since_ms=0, limit=100):
    """Deposits/withdrawals affecting the futures wallet (read-only).

    A transfer moves account equity without any trade P&L. Left unaccounted it
    reads as pure profit (deposit) or pure drawdown (withdrawal), which silently
    corrupts the live drawdown baseline. Returns a list of
    {'ts', 'amount', 'asset'} for incomeType=TRANSFER newer than since_ms.
    """
    if not _API_KEY or not _API_SECRET:
        return []
    if banned_now():
        # BAN-AWARE: transfers can wait; do not extend the ban.
        return []
    try:
        p = _sign({'incomeType': 'TRANSFER', 'limit': int(limit), 'startTime': int(since_ms)})
        r = requests.get(f"{BASE}/fapi/v1/income", params=p, headers=_headers(), timeout=10)
        if r.status_code != 200:
            _note_ban(getattr(r, 'text', ''))
            return []
        out = []
        for i in r.json():
            out.append({
                'ts': int(i.get('time', 0) or 0),
                'amount': float(i.get('income', 0) or 0),
                'asset': i.get('asset', ''),
            })
        return out
    except Exception:
        return []

def account_query_ok(ttl=30):
    """True only when a lightweight signed account call succeeds. Cached for
    `ttl` seconds so entry-gating adds no ban pressure. Used to freeze new
    entries while the account cannot be verified (e.g. IP ban).

    BAN LOOP FIX (2026-09-29): this probe had no `banned_now()` gate and only a
    30s negative cache, so during an active -1003 it re-fired every 30s, got
    418'd, and `_note_ban` pushed the expiry out again — ~28 renewals, the ban
    never lifted. Two changes: never probe while banned, and on a ban response
    hold the negative result until the ban actually expires.
    """
    now = time.time()
    if now - _acct_ok_cache['ts'] < ttl:
        return _acct_ok_cache['ok']
    if banned_now():
        # No HTTP. Entries stay frozen (the safe direction) for free.
        _acct_ok_cache['ts'] = now
        _acct_ok_cache['ok'] = False
        _acct_ok_cache['err'] = _acct_ok_cache.get('err') or 'IP ban active'
        return False
    ok = False
    err = None
    negative_ttl = ttl
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_API_SECRET)
        r = requests.get(f"{BASE}/fapi/v2/balance", params=p, headers=_headers(), timeout=10)
        ok = (r.status_code == 200)
        if not ok:
            err = f"balance {r.status_code}: {r.text[:120]}"
            if r.status_code in (418, 429) or _note_ban(getattr(r, 'text', '')):
                # hold this verdict until the ban lifts, not 30s
                try:
                    from scripts import ban_guard as _bg
                    negative_ttl = max(ttl, _bg.ban_remaining() + 5.0)
                except Exception:
                    negative_ttl = max(ttl, 660.0)
    except Exception as e:
        ok = False
        err = f"balance exc: {str(e)[:120]}"
    _acct_ok_cache['ts'] = now - max(0.0, ttl - negative_ttl)
    _acct_ok_cache['ok'] = ok
    _acct_ok_cache['err'] = err
    return ok


def get_last_account_error():
    """Short reason for the last failed account probe (None when last ok)."""
    try:
        return _acct_ok_cache.get('err')
    except Exception:
        return None

def _cap_qty_by_balance(symbol, qty, price=None, is_market=True, for_close=False):
    """Cap qty so notional does not exceed demo balance * leverage * stake. Also respects maxQty.
    When for_close=True the balance-based cap is skipped — closes must use the
    full live position size to avoid residual holdings and -4118/-2019 errors."""
    if for_close:
        # still enforce marketMaxQty for market closes (live position is already within it)
        if is_market:
            try:
                filt = get_symbol_filters(symbol)
                mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
                if qty > mmax:
                    qty = mmax
            except Exception:
                pass
        return qty
    try:
        from decimal import Decimal
        filt = get_symbol_filters(symbol)
        if price is None:
            try:
                r = requests.get(f"{BASE}/fapi/v1/ticker/price", params={'symbol': symbol}, timeout=3)
                if r.status_code == 200:
                    price = float(r.json().get('price', 0))
            except:
                price = None
        if price and price > 0:
            bal = get_demo_usdt_balance()
            # use actual STAKE_PCT (0.12) for live compounding; cap at 50% of wallet*leverage to allow compounding beyond 8000 as equity grows
            # NOTE: alpha3_dry_runner import removed to avoid mutex conflict when running alongside unified runner
            _SP, _LEV = 0.12, 20.0
            max_notional = bal * _SP * _LEV
            # allow compounding: cap scales with balance, but keep a hard max of 20000 to avoid exchange max-position errors
            max_notional = min(max_notional, max(8000, bal * 0.5 * _LEV))
            max_qty_by_notional = max_notional / price
            if qty > max_qty_by_notional:
                qty = max_qty_by_notional
            try:
                min_not = float(filt.get('minNotional', '5'))
                min_qty_by_notional = min_not / price * 1.01
                if qty < min_qty_by_notional:
                    qty = min_qty_by_notional
            except:
                pass
        # also enforce marketMaxQty for market orders
        if is_market:
            try:
                mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
                if qty > mmax:
                    qty = mmax
            except:
                pass
    except Exception:
        pass
    return qty

def _format_qty(symbol, qty, price=None, is_market=True, for_close=False):
    """Format qty as decimal string with correct precision, no scientific notation, floor to step, enforce minNotional.
    When for_close=True the balance cap and min-notional bump are skipped."""
    from decimal import Decimal, ROUND_DOWN, ROUND_UP, InvalidOperation
    qty = _cap_qty_by_balance(symbol, qty, price, is_market=is_market, for_close=for_close)
    filt = get_symbol_filters(symbol)
    step_s = filt['marketStep'] if is_market else filt['stepSize']
    max_s = filt['marketMaxQty'] if is_market else filt['maxQty']
    min_notional_s = filt.get('minNotional', '5')
    try:
        d_qty = Decimal(str(qty))
        d_step = Decimal(step_s)
        d_max = Decimal(max_s)
        if d_qty > d_max:
            d_qty = d_max
        if d_step != 0:
            steps = (d_qty // d_step)
            d_qty = steps * d_step
        dec = len(step_s.split('.')[1].rstrip('0')) if '.' in step_s else 0
        if dec > 0:
            exp = Decimal('1e-%d' % dec)
            d_qty = d_qty.quantize(exp, rounding=ROUND_DOWN)
            s = format(d_qty, 'f')
        else:
            d_qty = d_qty.quantize(Decimal('1'), rounding=ROUND_DOWN)
            s = format(d_qty, 'f').split('.')[0]
        if '.' in s:
            if dec == 0:
                s = s.split('.')[0]
            else:
                intp, decp = s.split('.')
                decp = (decp + '0'*dec)[:dec]
                s = intp + '.' + decp
        if 'E' in s or 'e' in s:
            s = format(d_qty, 'f')
        try:
            if Decimal(s) > d_max:
                s = format(d_max, 'f')
        except:
            pass
        if Decimal(s) == 0:
            s = filt['marketMinQty'] if is_market else filt['minQty']
            d_qty = Decimal(s)
        if not for_close:
            try:
                if price and price > 0:
                    min_not = Decimal(min_notional_s)
                    d_price = Decimal(str(price))
                    notional = Decimal(s) * d_price
                    if notional < min_not:
                        needed = (min_not / d_price)
                        if d_step != 0:
                            steps_needed = (needed / d_step).to_integral_value(rounding=ROUND_UP)
                            d_qty_needed = steps_needed * d_step
                            if d_qty_needed > d_max:
                                d_qty_needed = d_max
                            if dec > 0:
                                exp = Decimal('1e-%d' % dec)
                                d_qty_needed = d_qty_needed.quantize(exp, rounding=ROUND_UP)
                                s = format(d_qty_needed, 'f')
                            else:
                                d_qty_needed = d_qty_needed.quantize(Decimal('1'), rounding=ROUND_UP)
                                s = format(d_qty_needed, 'f').split('.')[0]
            except:
                pass
        return s
    except (InvalidOperation, ValueError, Exception):
        try:
            s = ('%.8f' % float(qty)).rstrip('0').rstrip('.')
            if s == '-0' or s == '':
                s = '0'
            return s
        except:
            return str(qty)

def round_qty(symbol, qty):
    # Backward compat: uses _lot_cache if set (tests), else live filters
    step = get_step_size(symbol)
    if step == 0:
        return float(qty)
    # mimic original simple floor behavior (used by tests)
    q = float(qty)
    # also respect maxQty if we have filters (but don't break test expectations)
    try:
        filt = get_symbol_filters(symbol) if symbol not in _lot_cache else None
        if filt is not None:
            max_q = float(filt['maxQty'])
        if q > max_q:
            q = max_q
    except Exception:
        pass
    # PHANTOM-QTY FIX (2026-09-29): a pure floor turns any qty below one
    # stepSize into 0 (e.g. QNTUSDT at ~0.083 vs step 0.1), which the
    # runners then reject as a "phantom" leg -- so live entries never
    # placed an order. Round UP to one step instead of down to zero when
    # the requested qty is nonzero, then re-apply the hard maxQty cap.
    out = int(q / step) * step
    if out <= 0 and q > 0:
        out = step
        try:
            filt2 = get_symbol_filters(symbol) if symbol not in _lot_cache else None
            if filt2 is not None:
                mq = float(filt2['maxQty'])
                if out > mq:
                    out = mq
        except Exception:
            pass
    return round(out, 8)

def place_limit_order(symbol, side, quantity, price, reduce_only=False):
    """Place LIMIT order at exact price to match paper entry. Returns (order_json, error)."""
    if not _API_KEY or not _API_SECRET:
        return None, f"Keys not configured (USE_LIVE={USE_LIVE}, BASE={BASE})"
    try:
        qty_str = _format_qty(symbol, quantity, price, is_market=False)
        try:
            if float(qty_str) <= 0:
                filt = get_symbol_filters(symbol)
                qty_str = filt['stepSize']
                if float(qty_str) <= 0:
                    return None, f"qty {quantity} -> 0 after rounding"
        except:
            pass
        ts = int(time.time() * 1000)
        params = {
            'symbol': symbol,
            'side': side.upper(),
            'type': 'LIMIT',
            'quantity': qty_str,
            'price': round(float(price), 2),
            'timeInForce': 'GTC',
            'timestamp': ts,
        }
        if reduce_only:
            params['reduceOnly'] = 'true'
        signed = _sign(params)
        r = requests.post(f"{BASE}/fapi/v1/order", params=signed, headers=_headers(), timeout=10)
        j = r.json()
        if r.status_code == 200:
            return j, None
        # suppress -1111 spam after fix: log but don't spam if it's precision (should not happen now)
        print(f"[demo_trader] ORDER FAIL {r.status_code}: {j} (symbol={symbol} side={side} qty={qty_str})")
        return None, f"{r.status_code}: {j.get('msg','')} {j}"
    except Exception as e:
        return None, str(e)

def place_market_order(symbol, side, quantity, reduce_only=False):
    """Place MARKET order on futures. Returns (order_json, error)."""
    if not _API_KEY or not _API_SECRET:
        return None, f"Keys not configured (USE_LIVE={USE_LIVE}, BASE={BASE})"
    if banned_now():
        # BAN-AWARE: an order now would fail AND extend the ban. The caller
        # logs the failure and the position simply isn't opened/closed this
        # cycle; the poll loop retries after the ban lifts.
        return None, "IP banned (known ban window) — order skipped, not sent"
    try:
        # Use price hint for notional capping if available via ticker
        price_hint = None
        try:
            r0 = requests.get(f"{BASE}/fapi/v1/ticker/price", params={'symbol': symbol}, timeout=3)
            if r0.status_code == 200:
                price_hint = float(r0.json().get('price', 0))
        except:
            pass
        qty_try = quantity
        last_err = None
        for attempt in range(3):
            qty_str = _format_qty(symbol, qty_try, price_hint, is_market=True, for_close=reduce_only)
            try:
                if float(qty_str) <= 0:
                    filt = get_symbol_filters(symbol)
                    qty_str = filt['stepSize']
                    if float(qty_str) <= 0:
                        return None, f"qty {quantity} -> 0 after rounding"
            except:
                pass
            ts = int(time.time() * 1000)
            params = {
                'symbol': symbol,
                'side': side.upper(),
                'type': 'MARKET',
                'quantity': qty_str,
                'timestamp': ts,
            }
            if reduce_only:
                params['reduceOnly'] = 'true'
            signed = _sign(params)
            r = requests.post(f"{BASE}/fapi/v1/order", params=signed, headers=_headers(), timeout=10)
            j = r.json()
            if r.status_code == 200:
                return j, None
            print(f"[demo_trader] ORDER FAIL {r.status_code}: {j} (symbol={symbol} side={side} qty={qty_str})")
            code = j.get('code')
            _note_ban(j.get('msg', ''))
            # retry on margin/leverage errors with smaller size
            if code in (-2019, -2027) and attempt < 2 and not reduce_only:
                # try halving qty (for -2019) or lowering leverage (for -2027)
                if code == -2027:
                    try:
                        set_leverage(symbol, 10)
                        print(f"[demo_trader] retry {symbol} with 10x leverage after -2027")
                    except: pass
                qty_try = qty_try * 0.5
                last_err = f"{r.status_code}: {j.get('msg','')} {j}"
                time.sleep(0.3)
                continue
            return None, f"{r.status_code}: {j.get('msg','')} {j}"
        return None, last_err or f"failed after 3 attempts"
    except Exception as e:
        return None, str(e)

def place_bracket_orders(symbol, entry_side, quantity, tp_price, sl_price):
    """Place TP/SL bracket via AlgoOrder (CONDITIONAL) — survives runner death."""
    if not _API_KEY or not _API_SECRET:
        return
    try:
        close_side = 'SELL' if entry_side == 'BUY' else 'BUY'
        qty_str = _format_qty(symbol, quantity)
        h = {'X-MBX-APIKEY': _API_KEY}
        # Signed with a server-synced timestamp via _sign. This previously
        # hand-rolled HMAC and sent NO timestamp at all, so every TP/SL bracket
        # was silently rejected — leaving live positions with no stop.
        tp_params = {
            'symbol': symbol,
            'side': close_side,
            'type': 'TAKE_PROFIT_MARKET',
            'quantity': qty_str,
            'triggerPrice': round(tp_price, 2),
            'algoType': 'CONDITIONAL',
        }
        requests.post(f"{BASE}/fapi/v1/algoOrder", params=_sign(tp_params), headers=h, timeout=10)
        time.sleep(0.15)
        sl_params = {
            'symbol': symbol,
            'side': close_side,
            'type': 'STOP_MARKET',
            'quantity': qty_str,
            'triggerPrice': round(sl_price, 2),
            'algoType': 'CONDITIONAL',
        }
        requests.post(f"{BASE}/fapi/v1/algoOrder", params=_sign(sl_params), headers=h, timeout=10)
    except Exception:
        pass


def _round_to_tick(price, tick):
    """Round price to exchange tickSize (down). Never raises."""
    try:
        from decimal import Decimal, ROUND_DOWN
        t = Decimal(str(tick))
        p = (Decimal(str(price)) / t).to_integral_value(rounding=ROUND_DOWN) * t
        return float(p)
    except Exception:
        return float(price)


def place_conditional_order(symbol, side, order_type, stop_price, close_position=True):
    """Place STOP_MARKET / TAKE_PROFIT_MARKET (reduce-only bracket leg).

    workingType=MARK_PRICE (wick-proof), priceProtect on. Routes to live fapi
    when USE_LIVE else demo. Returns (order_json, error). Never raises.
    """
    if not _API_KEY or not _API_SECRET:
        return None, f"Keys not configured (USE_LIVE={USE_LIVE}, BASE={BASE})"
    try:
        filt = get_symbol_filters(symbol)
        sp = _round_to_tick(stop_price, filt.get('tickSize', '0.01'))
        if sp <= 0:
            return None, f"stop price {stop_price} rounds to 0"
        ts = int(time.time() * 1000)
        params = {
            'symbol': symbol,
            'side': side.upper(),
            'type': order_type,
            'stopPrice': repr(sp),
            'workingType': 'MARK_PRICE',
            'priceProtect': 'TRUE',
            'timestamp': ts,
        }
        if close_position:
            params['closePosition'] = 'true'
        signed = _sign(params)
        r = requests.post(f"{BASE}/fapi/v1/order", params=signed, headers=_headers(), timeout=10)
        j = r.json()
        if r.status_code == 200:
            return j, None
        _note_ban(j.get('msg', ''))
        return None, f"{r.status_code}: {j.get('msg','')} {j}"
    except Exception as e:
        return None, str(e)


def place_stop_market(symbol, side, stop_price, close_position=True):
    """Native SL backstop. Returns (order_json, error)."""
    return place_conditional_order(symbol, side, 'STOP_MARKET', stop_price, close_position)


def place_take_profit_market(symbol, side, stop_price, close_position=True):
    """Native TP lock. Returns (order_json, error)."""
    return place_conditional_order(symbol, side, 'TAKE_PROFIT_MARKET', stop_price, close_position)


def get_open_orders(symbol=None):
    """List resting orders (incl. conditional STOP/TP). Returns list (never raises)."""
    if not _API_KEY or not _API_SECRET:
        return []
    try:
        ts = int(time.time() * 1000)
        params = {'timestamp': ts}
        if symbol:
            params['symbol'] = symbol
        signed = _sign(params)
        r = requests.get(f"{BASE}/fapi/v1/openOrders", params=signed, headers=_headers(), timeout=10)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return []


def cancel_symbol_orders(symbol):
    """Cancel ALL resting orders for symbol (conditional bracket + algos).

    Returns (cancelled_count, error). Never raises.
    """
    if not _API_KEY or not _API_SECRET:
        return 0, "Keys not configured"
    n = 0
    try:
        for o in get_open_orders(symbol):
            try:
                ts = int(time.time() * 1000)
                params = {'symbol': symbol, 'orderId': o.get('orderId'), 'timestamp': ts}
                signed = _sign(params)
                r = requests.delete(f"{BASE}/fapi/v1/order", params=signed, headers=_headers(), timeout=10)
                if r.status_code == 200:
                    n += 1
            except Exception:
                pass
        try:
            cancel_algo_orders(symbol)
        except Exception:
            pass
        return n, None
    except Exception as e:
        return n, str(e)


def get_recent_trades(symbol, limit=5):
    """Recent fills for symbol, newest last. Returns list (never raises)."""
    if not _API_KEY or not _API_SECRET:
        return []
    try:
        ts = int(time.time() * 1000)
        params = {'symbol': symbol, 'limit': int(limit), 'timestamp': ts}
        signed = _sign(params)
        r = requests.get(f"{BASE}/fapi/v1/userTrades", params=signed, headers=_headers(), timeout=10)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return []


def set_margin_type_isolated(symbol):
    """Set ISOLATED margin for symbol (bounds worst case to isolated margin).

    Best-effort: fails if a position is open (-4046) or already isolated.
    Returns (ok_bool, error_or_None). Never raises.
    """
    if not _API_KEY or not _API_SECRET:
        return False, "Keys not configured"
    try:
        ts = int(time.time() * 1000)
        params = {'symbol': symbol, 'marginType': 'ISOLATED', 'timestamp': ts}
        signed = _sign(params)
        r = requests.post(f"{BASE}/fapi/v1/marginType", params=signed, headers=_headers(), timeout=10)
        j = r.json()
        if r.status_code == 200:
            return True, None
        return False, f"{r.status_code}: {j.get('msg','')} {j}"
    except Exception as e:
        return False, str(e)

def cancel_algo_orders(symbol):
    """Cancel all open algo orders for symbol."""
    if not _API_KEY or not _API_SECRET:
        return
    try:
        h = {'X-MBX-APIKEY': _API_KEY}
        r = requests.get(f"{BASE}/fapi/v1/openAlgoOrders", params=_sign({}), headers=h, timeout=10)
        if r.status_code != 200:
            _note_ban(getattr(r, 'text', ''))
            return
        for o in r.json():
            if o.get('symbol') == symbol:
                algo_id = o.get('algoId')
                requests.delete(f"{BASE}/fapi/v1/algoOrder", params=_sign({'algoId': algo_id}), headers=h, timeout=10)
                time.sleep(0.1)
    except Exception:
        pass


def has_live_credentials():
    """True when futures API credentials are configured.

    Callers use this to skip authenticated setup (leverage, reconcile, order
    placement) in paper-only deployments. Without it, every authenticated call
    returns "Keys not configured" — correct, but as a *log line per symbol* that
    buries real output (KEYS-E001).
    """
    return bool(_API_KEY and _API_SECRET)


def set_leverage(symbol, leverage=50):
    """Set leverage for a symbol on futures. Falls back to max allowed if requested leverage invalid."""
    if not _API_KEY or not _API_SECRET:
        return None, f"Keys not configured (USE_LIVE={USE_LIVE}, BASE={BASE})"
    if banned_now():
        # BAN-AWARE: skip silently-ish; the bootstrap retries on the next boot.
        return None, "IP banned (known ban window) — set_leverage skipped"
    try:
        ts = int(time.time() * 1000)
        params = {
            'symbol': symbol,
            'leverage': int(leverage),
            'timestamp': ts,
        }
        signed = _sign(params)
        r = requests.post(f"{BASE}/fapi/v1/leverage", params=signed, headers=_headers(), timeout=10)
        j = r.json()
        if r.status_code == 200:
            return j, None
        # Fallback: if leverage not valid, query max and retry once
        if 'Leverage' in j.get('msg','') and 'not valid' in j.get('msg',''):
            try:
                q2 = _sign({'symbol': symbol})
                q2.pop('recvWindow', None)
                q2.pop('signature', None)
                rb = requests.get(f"{BASE}/fapi/v1/leverageBracket", params=q2, headers=_headers(), timeout=10)
                if rb.status_code==200:
                    maxLev = rb.json()[0]['brackets'][0]['initialLeverage']
                    if int(maxLev) != int(leverage):
                        ts3 = int(time.time()*1000)
                        p2 = {'symbol': symbol, 'leverage': int(maxLev), 'timestamp': ts3}
                        s2 = _sign(p2)
                        r2 = requests.post(f"{BASE}/fapi/v1/leverage", params=s2, headers=_headers(), timeout=10)
                        j2 = r2.json()
                        if r2.status_code==200:
                            return j2, None
            except Exception:
                pass
        _note_ban(j.get('msg', ''))
        return None, f"{r.status_code}: {j.get('msg','')} {j}"
    except Exception as e:
        return None, str(e)


def get_current_leverage(symbol):
    """Read the symbol's current leverage, or None if unavailable."""
    if not _API_KEY or not _API_SECRET:
        return None
    try:
        q = _sign({'symbol': symbol})
        r = requests.get(f"{BASE}/fapi/v1/symbolConfig", params=q,
                         headers=_headers(), timeout=8)
        if r.status_code == 200:
            j = r.json()
            for s in (j if isinstance(j, list) else [j]):
                if s.get('symbol') == symbol:
                    return int(s.get('leverage', 0) or 0)
    except Exception:
        pass
    return None


def set_leverage_all(symbols, leverage=50):
    """Set leverage for all symbols.

    Idempotent + paced: a symbol already at the target leverage costs no
    request, and a small jittered delay between the remaining calls keeps
    N bots x 38 symbols from tripping the IP ban (-1003) in a burst.
    """
    import random
    results = {}
    for sym in symbols:
        if get_current_leverage(sym) == int(leverage):
            results[sym] = ({'leverage': int(leverage), 'skipped': 'already-set'}, None)
            continue
        res, err = set_leverage(sym, leverage)
        results[sym] = (res, err)
        if err:
            print(f"  Leverage set {sym}: ERROR {err}")
        else:
            print(f"  Leverage set {sym}: {res.get('leverage', 'OK')}")
        time.sleep(0.12 + random.uniform(0, 0.18))
    return results

# ---------------------------------------------------------------------------
# Testnet Futures trader (https://testnet.binancefuture.com) — mirrors demo
# Uses BINANCE_TESTNET_API_KEY/SECRET, same 7 assets. Provides parallel
# execution path so paper trades can be hedged on both demo and testnet.
# ---------------------------------------------------------------------------
TESTNET_FAPI_BASE = 'https://testnet.binancefuture.com'
try:
    from binance_config import BINANCE_TESTNET_API_KEY as _TN_KEY, BINANCE_TESTNET_API_SECRET as _TN_SEC
except Exception:
    _TN_KEY = _TN_SEC = ''

_testnet_filter_cache = {}
_testnet_balance_cache = {'ts': 0, 'val': None}

def _sign_testnet(params):
    from binance_config import sign_query
    return sign_query(params, secret=_TN_SEC)

def _headers_testnet():
    return {'X-MBX-APIKEY': _TN_KEY}

def get_demo_position(symbol):
    """(duplicate alias for runner use; see top-level definition)."""
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_API_SECRET)
        r = requests.get(f"{BASE}/fapi/v2/positionRisk", params=p, headers=_headers(), timeout=5)
        if r.status_code == 200:
            for pos in r.json():
                if pos.get('symbol') == symbol:
                    return float(pos.get('positionAmt', 0) or 0)
    except Exception:
        pass
    return 0.0

def get_testnet_position(symbol):
    """Return signed testnet position amt for symbol (0 if flat)."""
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_TN_SEC)
        r = requests.get(f"{TESTNET_FAPI_BASE}/fapi/v2/positionRisk", params=p, headers=_headers_testnet(), timeout=5)
        if r.status_code == 200:
            for pos in r.json():
                if pos.get('symbol') == symbol:
                    return float(pos.get('positionAmt', 0) or 0)
    except Exception:
        pass
    return 0.0

def get_testnet_position_checked(symbol):
    """Signed testnet position amount, or None when the query failed."""
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_TN_SEC)
        r = requests.get(f"{TESTNET_FAPI_BASE}/fapi/v2/positionRisk", params=p, headers=_headers_testnet(), timeout=5)
        if r.status_code == 200:
            for pos in r.json():
                if pos.get('symbol') == symbol:
                    return float(pos.get('positionAmt', 0) or 0)
            return 0.0
        return None
    except Exception:
        return None

def get_testnet_usdt_balance():
    import time
    now = time.time()
    if now - _testnet_balance_cache['ts'] < 30 and _testnet_balance_cache['val'] is not None:
        return _testnet_balance_cache['val']
    try:
        from binance_config import sign_query
        p = sign_query({}, secret=_TN_SEC)
        r = requests.get(f"{TESTNET_FAPI_BASE}/fapi/v2/balance", params=p, headers=_headers_testnet(), timeout=5)
        if r.status_code == 200:
            for b in r.json():
                if b.get('asset') == 'USDT':
                    v = float(b.get('availableBalance', 0) or b.get('balance', 0))
                    _testnet_balance_cache['ts'] = now
                    _testnet_balance_cache['val'] = v
                    return v
    except Exception:
        pass
    return _testnet_balance_cache['val'] if _testnet_balance_cache['val'] is not None else 4884.0

def get_testnet_symbol_filters(symbol):
    if symbol in _testnet_filter_cache:
        return _testnet_filter_cache[symbol]
    try:
        r = requests.get(f"{TESTNET_FAPI_BASE}/fapi/v1/exchangeInfo", timeout=10)
        r.raise_for_status()
        for s in r.json()['symbols']:
            if s['symbol'] == symbol:
                lot = next((f for f in s['filters'] if f['filterType'] == 'LOT_SIZE'), None)
                mlot = next((f for f in s['filters'] if f['filterType'] == 'MARKET_LOT_SIZE'), None)
                pricef = next((f for f in s['filters'] if f['filterType'] == 'PRICE_FILTER'), None)
                min_not = next((f for f in s['filters'] if f['filterType'] == 'MIN_NOTIONAL'), None)
                if lot:
                    filt = {
                        'stepSize': lot['stepSize'],
                        'maxQty': lot['maxQty'],
                        'minQty': lot['minQty'],
                        'tickSize': pricef['tickSize'] if pricef else '0.01',
                        'minNotional': min_not['notional'] if min_not else '5',
                        'marketMaxQty': mlot['maxQty'] if mlot else lot['maxQty'],
                        'marketMinQty': mlot['minQty'] if mlot else lot['minQty'],
                        'marketStep': mlot['stepSize'] if mlot else lot['stepSize'],
                    }
                    _testnet_filter_cache[symbol] = filt
                    return filt
    except Exception:
        pass
    filt = {'stepSize': '1', 'maxQty': '1000000', 'minQty': '1', 'tickSize': '0.01', 'minNotional': '5', 'marketMaxQty': '30000', 'marketMinQty': '1', 'marketStep': '1'}
    _testnet_filter_cache[symbol] = filt
    return filt

def _format_testnet_qty(symbol, qty, price=None, is_market=True, for_close=False):
    from decimal import Decimal, ROUND_DOWN, ROUND_UP
    if for_close:
        # closes must use the full live position — only clamp to marketMaxQty/step, no balance cap
        try:
            if is_market:
                filt = get_testnet_symbol_filters(symbol)
                mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
                if qty > mmax:
                    qty = mmax
        except:
            pass
    else:
        try:
            if price is None:
                try:
                    r = requests.get(f"{TESTNET_FAPI_BASE}/fapi/v1/ticker/price", params={'symbol': symbol}, timeout=3)
                    if r.status_code == 200:
                        price = float(r.json().get('price', 0))
                except:
                    price = None
            if price and price > 0:
                bal = get_testnet_usdt_balance()
                # NOTE: alpha3_dry_runner import removed to avoid mutex conflict
                _SP, _LEV = 0.12, 20.0
                max_notional = bal * _SP * _LEV
                max_notional = min(max_notional, max(8000, bal * 0.5 * _LEV))
                max_qty = max_notional / price
                if qty > max_qty:
                    qty = max_qty
                try:
                    filt = get_testnet_symbol_filters(symbol)
                    min_not = float(filt.get('minNotional', '5'))
                    min_qty = min_not / price * 1.01
                    if qty < min_qty:
                        qty = min_qty
                except:
                    pass
            if is_market:
                try:
                    filt = get_testnet_symbol_filters(symbol)
                    mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
                    if qty > mmax:
                        qty = mmax
                except:
                    pass
        except:
            pass
    filt = get_testnet_symbol_filters(symbol)
    step_s = filt['marketStep'] if is_market else filt['stepSize']
    max_s = filt['marketMaxQty'] if is_market else filt['maxQty']
    try:
        d_qty = Decimal(str(qty))
        d_step = Decimal(step_s)
        d_max = Decimal(max_s)
        if d_qty > d_max:
            d_qty = d_max
        if d_step != 0:
            d_qty = (d_qty // d_step) * d_step
        dec = len(step_s.split('.')[1].rstrip('0')) if '.' in step_s else 0
        if dec > 0:
            exp = Decimal('1e-%d' % dec)
            d_qty = d_qty.quantize(exp, rounding=ROUND_DOWN)
            s = format(d_qty, 'f')
        else:
            d_qty = d_qty.quantize(Decimal('1'), rounding=ROUND_DOWN)
            s = format(d_qty, 'f').split('.')[0]
        if Decimal(s) == 0:
            s = filt['marketMinQty'] if is_market else filt['minQty']
        if not for_close:
            try:
                if price and price > 0:
                    min_not = Decimal(filt.get('minNotional', '5'))
                    if Decimal(s) * Decimal(str(price)) < min_not:
                        needed = (min_not / Decimal(str(price)))
                        steps_needed = (needed / d_step).to_integral_value(rounding=ROUND_UP)
                        d_needed = steps_needed * d_step
                        if d_needed > d_max:
                            d_needed = d_max
                        if dec > 0:
                            exp = Decimal('1e-%d' % dec)
                            d_needed = d_needed.quantize(exp, rounding=ROUND_UP)
                            s = format(d_needed, 'f')
                        else:
                            s = format(d_needed.quantize(Decimal('1'), rounding=ROUND_UP), 'f').split('.')[0]
            except:
                pass
        return s
    except Exception:
        return ('%.8f' % float(qty)).rstrip('0').rstrip('.') or '0'

def place_testnet_market_order(symbol, side, quantity, reduce_only=False):
    if not _TN_KEY or not _TN_SEC:
        return None, "Testnet keys not configured"
    try:
        price_hint = None
        try:
            r0 = requests.get(f"{TESTNET_FAPI_BASE}/fapi/v1/ticker/price", params={'symbol': symbol}, timeout=3)
            if r0.status_code == 200:
                price_hint = float(r0.json().get('price', 0))
        except:
            pass
        qty_try = quantity
        for attempt in range(3):
            qty_str = _format_testnet_qty(symbol, qty_try, price_hint, is_market=True, for_close=reduce_only)
            try:
                if float(qty_str) <= 0:
                    qty_str = get_testnet_symbol_filters(symbol)['stepSize']
            except:
                pass
            from binance_config import server_timestamp_testnet
            ts = server_timestamp_testnet()
            params = {'symbol': symbol, 'side': side.upper(), 'type': 'MARKET', 'quantity': qty_str, 'timestamp': ts}
            if reduce_only:
                params['reduceOnly'] = 'true'
            signed = _sign_testnet(params)
            r = requests.post(f"{TESTNET_FAPI_BASE}/fapi/v1/order", params=signed, headers=_headers_testnet(), timeout=10)
            j = r.json()
            if r.status_code == 200:
                return j, None
            print(f"[testnet] ORDER FAIL {r.status_code}: {j} (symbol={symbol} side={side} qty={qty_str})")
            code = j.get('code')
            if code in (-2019, -2027) and attempt < 2 and not reduce_only:
                if code == -2027:
                    try:
                        # lower leverage to 10x for this symbol and retry
                        from binance_config import server_timestamp_testnet
                        ts2 = server_timestamp_testnet()
                        p2 = _sign_testnet({'symbol': symbol, 'leverage': 10, 'timestamp': ts2})
                        requests.post(f"{TESTNET_FAPI_BASE}/fapi/v1/leverage", params=p2, headers=_headers_testnet(), timeout=10)
                        print(f"[testnet] retry {symbol} with 10x leverage after -2027")
                    except: pass
                qty_try = qty_try * 0.5
                time.sleep(0.3)
                continue
            return None, f"{r.status_code}: {j.get('msg','')} {j}"
    except Exception as e:
        return None, str(e)

def set_testnet_leverage_all(symbols, leverage=20):
    if not _TN_KEY or not _TN_SEC:
        print("  Testnet leverage: keys not configured")
        return {}
    results = {}
    for sym in symbols:
        try:
            from binance_config import server_timestamp_testnet
            ts = server_timestamp_testnet()
            params = {'symbol': sym, 'leverage': int(leverage), 'timestamp': ts}
            signed = _sign_testnet(params)
            r = requests.post(f"{TESTNET_FAPI_BASE}/fapi/v1/leverage", params=signed, headers=_headers_testnet(), timeout=10)
            j = r.json()
            if r.status_code == 200:
                print(f"  Testnet leverage set {sym}: {j.get('leverage','OK')}")
                results[sym] = (j, None)
            else:
                print(f"  Testnet leverage set {sym}: ERROR {j}")
                results[sym] = (None, str(j))
        except Exception as e:
            print(f"  Testnet leverage set {sym}: ERROR {e}")
            results[sym] = (None, str(e))
    return results


# Install the transport-level ban interceptor now that every function above is
# defined. During a -1003 any signed request is served AND renews the ban, so
# this is the last line of defence that holds for every caller.
try:
    _install_ban_interceptor()
except Exception:
    pass
