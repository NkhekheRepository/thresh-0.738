#!/usr/bin/env python3
"""
Binance API configuration — supports mainnet and testnet.

Set in .env:
  BINANCE_USE_TESTNET=true  # to use testnet
  BINANCE_API_KEY=...       # mainnet key (optional for price feed)
  BINANCE_API_SECRET=...
  BINANCE_TESTNET_API_KEY=...    # testnet key from https://testnet.binance.vision/
  BINANCE_TESTNET_API_SECRET=...

Price feed (ticker/price, klines) works without keys on both networks.
Authenticated endpoints (order placement) require keys.

Toggle testnet: set BINANCE_USE_TESTNET=true and restart services.
"""

import os
import hmac
import hashlib
import json
import threading
import time
import requests
from urllib.parse import urlencode
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / '.env')
except Exception:
    pass

USE_TESTNET = os.environ.get('BINANCE_USE_TESTNET', '').lower() in ('1', 'true', 'yes', 'on')
USE_LIVE = os.environ.get('BINANCE_USE_LIVE', '').lower() in ('1', 'true', 'yes', 'on')

# Demo Futures keys from https://demo.binance.com — use demo-fapi as testnet when present
USE_DEMO = USE_TESTNET and bool(os.environ.get('BINANCE_DEMO_API_KEY', ''))

# Priority: LIVE (real money) > DEMO (testnet futures) > TESTNET (spot) > mainnet spot (price feed only)
if USE_LIVE:
    BINANCE_API_BASE = 'https://fapi.binance.com/fapi/v1'
elif USE_DEMO:
    BINANCE_API_BASE = 'https://demo-fapi.binance.com/fapi/v1'
elif USE_TESTNET:
    BINANCE_API_BASE = 'https://testnet.binance.vision/api/v3'
else:
    BINANCE_API_BASE = 'https://api.binance.com/api/v3'

BINANCE_API_KEY = os.environ.get('BINANCE_API_KEY', '')
BINANCE_API_SECRET = os.environ.get('BINANCE_API_SECRET', '')
BINANCE_TESTNET_API_KEY = os.environ.get('BINANCE_TESTNET_API_KEY', '')
BINANCE_TESTNET_API_SECRET = os.environ.get('BINANCE_TESTNET_API_SECRET', '')
BINANCE_DEMO_API_KEY = os.environ.get('BINANCE_DEMO_API_KEY', '')
BINANCE_DEMO_API_SECRET = os.environ.get('BINANCE_DEMO_API_SECRET', '')

# Alpha 3 tradable universe — single source of truth
# OPERATOR 2026-10-07: 34 dead symbols (delisted / never on futures) swapped
# for 34 liquid USDT-M alts (24h quote-volume ranked 2026-10-07, crypto-native,
# TradFi tokens excluded). List stays exactly 75; all 75 feed-valid.
ALPHA3_ASSETS = ['RLCUSDT', 'NEARUSDT', 'ORCAUSDT', 'ADAUSDT', 'BNBUSDT', 'NMRUSDT', 'AVAXUSDT', 'WLDUSDT', 'ENAUSDT', 'ZECUSDT', 'AAVEUSDT', 'XRPUSDT', 'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'API3USDT', 'VTHOUSDT', 'IOSTUSDT', 'ONDOUSDT', 'SANDUSDT', 'SNXUSDT', 'SUIUSDT', 'XLMUSDT', 'PUMPUSDT', 'TRUMPUSDT', 'BMTUSDT', 'EIGENUSDT', 'HEIUSDT', 'LINKUSDT', 'RENDERUSDT', 'ROSEUSDT', 'XVGUSDT', 'PENGUUSDT', 'ZROUSDT', 'CRVUSDT', 'DASHUSDT', 'ARBUSDT', 'INJUSDT', 'DOGEUSDT', 'UNIUSDT', 'JUPUSDT', 'LTCUSDT', 'TAOUSDT', 'REZUSDT', 'ASTERUSDT', 'DOTUSDT', 'MINAUSDT', 'MARSCOINUSDT', 'PAXGUSDT', 'FILUSDT', 'MTLUSDT', 'ARKUSDT', 'FETUSDT', 'GTCUSDT', 'BCHUSDT', 'MOVRUSDT', 'APTUSDT', 'ARUSDT', 'TRBUSDT', 'ONEUSDT', 'ZAMAUSDT', 'SYNUSDT', 'STRKUSDT', 'ETHFIUSDT', 'AVAUSDT', 'TIAUSDT', 'PROMUSDT', '1000SHIBUSDT', 'HBARUSDT', 'ICPUSDT', 'QNTUSDT', 'OPUSDT', 'TRXUSDT', 'RUNEUSDT', 'WUSDT']
ALPHA3_GROUP = 'pump'  # user-named universe group, surfaced in /status + dashboards

# Feed validity (FEED-E001). Symbols the *live price feed* cannot serve
# (delisted / never listed, e.g. XMR) can never return klines: the API answers
# {'code','msg'}, which the bootstrap loop then chokes on with float('o').
# The skip set is discovered dynamically from exchangeInfo and cached; the
# static list below is only the seed used before the first probe succeeds and
# whenever the venue is unreachable (fail-safe: keep the last known set).
FEED_DEAD_SYMBOLS = frozenset([
    'TRIAUSDT', 'QUSDT', 'MAGMAUSDT', 'TRADOORUSDT', 'APRUSDT', 'UAIUSDT',
    'DOODUSDT', 'BULLAUSDT', 'JCTUSDT', 'RAYSOLUSDT', 'KOMAUSDT', 'BEATUSDT',
    'OPENAIUSDT', '1000PEPEUSDT', 'ANTHROPICUSDT', 'HYPEUSDT', 'XMRUSDT',
    'FLOCKUSDT', 'ZESTUSDT', 'PONSUSDT', 'AINUSDT', 'POWERUSDT', 'AKEUSDT',
    'B2USDT', 'MYXUSDT', 'BRUSDT', 'PIEVERSEUSDT', 'BTWUSDT', 'ASTSUSDT',
    'QCOMUSDT', 'BEUSDT', 'RKLBUSDT',
])
FEED_TTL_SEC = 6 * 3600          # re-probe exchangeInfo at most every 6h
FEED_STATE_FILE = REPO_ROOT / 'dry_data' / 'feed_validity.json'
_FEED_LOCK = threading.Lock()
_feed_cache = {'ts': 0.0, 'dead': FEED_DEAD_SYMBOLS, 'venue': None, 'n_valid': None}


def _feed_exchange_info_url():
    """exchangeInfo for the venue the runners actually poll."""
    # OPERATOR 2026-10-07: ALWAYS validate against mainnet futures (fapi).
    # Every runner — paper, testnet-paper, live — reads the shared futures
    # tape served by the fapi pricefeed, so spot/testnet listings are the
    # wrong authority: futures-only contracts (1000SHIB, 1000PEPE-style
    # 1000-denominated meme perps) are TRADING on fapi but absent on spot,
    # and were wrongly filtered as dead. Live keeps fapi (unchanged).
    base = (os.getenv('BINANCE_API_BASE') or '').lower()
    if 'testnet' in base or os.getenv('BINANCE_USE_TESTNET', '').lower() in ('1', 'true', 'yes'):
        return 'https://fapi.binance.com/fapi/v1/exchangeInfo'
    if os.getenv('BINANCE_USE_LIVE', '').lower() in ('1', 'true', 'yes'):
        return 'https://fapi.binance.com/fapi/v1/exchangeInfo'
    return 'https://fapi.binance.com/fapi/v1/exchangeInfo'


def _universe_symbols():
    out = set()
    for name, val in list(globals().items()):
        if name.endswith('_ASSETS') and isinstance(val, (list, tuple, set)):
            out.update(str(s) for s in val)
    return out


def refresh_feed_validity(force=False):
    """Probe exchangeInfo once per TTL; cache the set of untradable names.

    Never raises. On any failure the previous (or seeded) set is retained, so
    a venue outage can neither spam the API nor blank out the universe.
    """
    now = time.time()
    with _FEED_LOCK:
        fresh = (now - _feed_cache['ts']) < FEED_TTL_SEC
        if fresh and not force:
            return _feed_cache['dead']
        try:
            url = _feed_exchange_info_url()
            r = requests.get(url, timeout=12)
            r.raise_for_status()
            syms = r.json().get('symbols') or []
            live = set()
            for s in syms:
                try:
                    if str(s.get('status', '')).upper() in ('TRADING', 'TRADING_ALLOWED'):
                        live.add(str(s.get('symbol', '')).upper())
                except Exception:
                    continue
            if not live:
                return _feed_cache['dead']
            universe = _universe_symbols()
            if not universe:
                return _feed_cache['dead']
            dead = frozenset(s for s in universe if s not in live)
            if len(dead) >= len(universe):
                # implausible (a venue that lists none of our names) — keep
                # the last known set rather than blanking the whole universe
                return _feed_cache['dead']
            _feed_cache.update({'ts': now, 'dead': dead, 'venue': url,
                                'n_valid': len(universe) - len(dead)})
            try:
                FEED_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
                FEED_STATE_FILE.write_text(json.dumps({
                    'ts': now, 'iso': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now)),
                    'venue': url, 'universe': len(universe),
                    'valid': len(universe) - len(dead), 'dead': sorted(dead)}))
            except Exception:
                pass
            try:
                log_event('feed_validity', 'refreshed', {'valid': len(universe) - len(dead),
                                                          'dead': len(dead), 'venue': url})
            except Exception:
                pass
            return dead
        except Exception:
            # keep last-known; mark stale so the next call retries sooner
            _feed_cache['ts'] = now - FEED_TTL_SEC + 300
            return _feed_cache['dead']


def feed_validity_info():
    """Diagnostics for dashboards/logs."""
    return {'ts': _feed_cache['ts'], 'venue': _feed_cache['venue'],
            'n_valid': _feed_cache['n_valid'], 'dead_count': len(_feed_cache['dead']),
            'dead': sorted(_feed_cache['dead'])}


def is_feed_symbol(symbol):
    """True when the price feed can serve klines for this symbol."""
    s = (symbol or '').upper()
    if s in _feed_cache['dead']:
        return False
    refresh_feed_validity()
    return s not in _feed_cache['dead']

def leverage_targets(symbols):
    """Symbols worth a leverage call: [] when there are no credentials.

    Without API keys every set_leverage() returns "Keys not configured", so a
    startup loop over 70 symbols emits 70 identical failures and buries the
    real log. Also drops symbols the feed cannot serve (KEYS-E001).
    """
    try:
        from demo_trader import has_live_credentials
        if not has_live_credentials():
            print("  Leverage setup skipped: no API keys (paper-only)")
            return []
    except Exception:
        print("  Leverage setup skipped: no API keys (paper-only)")
        return []
    keep = [s for s in symbols if is_feed_symbol(s)]
    print(f"  Leverage setup: {len(keep)} feed-valid symbols")
    return keep


# Alpha 4 best-edge universe (ALPHA4-E010): core-7 by cost-adjusted
# expectancy (scripts/alpha4_universe.py, Emin>0 all folds @0.59),
# testnet/mainnet-venue verified, sub-20-tick stops removed (VTHO/IOST).
# Dropped vs E006: SOL/ETH (~zero edge), VTHO/IOST (microstructure).
# Additive only — Alpha 3 still uses ALPHA3_ASSETS.
ALPHA4_ASSETS = ['PUMPUSDT', 'EIGENUSDT', 'REZUSDT', 'DASHUSDT', 'TAOUSDT', 'BMTUSDT', 'CRVUSDT']
ALPHA4_GROUP = 'core7'  # evidence-selected universe, surfaced in /status + dashboards

# Alpha 5 universe (ALPHA5-E001): 211-symbol mirror (includes majors).
# Additive only — Alpha 3 still uses ALPHA3_ASSETS, Alpha 4 uses ALPHA4_ASSETS.
ALPHA5_ASSETS = ["1000SHIBUSDT", "1INCHUSDT", "2ZUSDT", "AAVEUSDT", "ACEUSDT", "ACTUSDT", "ADAUSDT", "AEROUSDT", "ALGOUSDT", "ALICEUSDT", "ALLOUSDT", "ALTUSDT", "APEUSDT", "API3USDT", "APTUSDT", "ARBUSDT", "ARKMUSDT", "ARKUSDT", "ARUSDT", "ASTERUSDT", "ATOMUSDT", "AVAUSDT", "AVAXUSDT", "AVNTUSDT", "AXSUSDT", "BANANAS31USDT", "BANKUSDT", "BARDUSDT", "BCHUSDT", "BERAUSDT", "BIGTIMEUSDT", "BIOUSDT", "BMTUSDT", "BNBUSDT", "BOMEUSDT", "BTCUSDT", "CAKEUSDT", "CFGUSDT", "CFXUSDT", "CHIPUSDT", "CHZUSDT", "CKBUSDT", "COMPUSDT", "COTIUSDT", "CRVUSDT", "CVXUSDT", "DASHUSDT", "DEXEUSDT", "DOGEUSDT", "DOTUSDT", "DYDXUSDT", "EDUUSDT", "EIGENUSDT", "ENAUSDT", "ENSOUSDT", "ENSUSDT", "ERAUSDT", "ESPUSDT", "ETCUSDT", "ETHFIUSDT", "ETHUSDT", "EULUSDT", "FETUSDT", "FFUSDT", "FILUSDT", "FOGOUSDT", "FORMUSDT", "GALAUSDT", "GASUSDT", "GIGGLEUSDT", "GRAMUSDT", "GRTUSDT", "GTCUSDT", "HBARUSDT", "HEIUSDT", "HOMEUSDT", "HUMAUSDT", "ICPUSDT", "INITUSDT", "INJUSDT", "IOSTUSDT", "IOTAUSDT", "IOUSDT", "JSTUSDT", "JTOUSDT", "JUPUSDT", "KAIAUSDT", "KAITOUSDT", "KAVAUSDT", "KERNELUSDT", "KITEUSDT", "KMNOUSDT", "LAUSDT", "LDOUSDT", "LINEAUSDT", "LINKUSDT", "LITUSDT", "LSKUSDT", "LTCUSDT", "LUMIAUSDT", "MAGICUSDT", "MANAUSDT", "MARSCOINUSDT", "MEGAUSDT", "MEMEUSDT", "METUSDT", "MINAUSDT", "MIRAUSDT", "MMTUSDT", "MONUSDT", "MORPHOUSDT", "MOVRUSDT", "MTLUSDT", "MUBARAKUSDT", "NEOUSDT", "NIGHTUSDT", "NILUSDT", "NMRUSDT", "NOMUSDT", "NXPCUSDT", "ONDOUSDT", "ONEUSDT", "OPENUSDT", "OPGUSDT", "OPNUSDT", "OPUSDT", "ORCAUSDT", "ORDIUSDT", "PARTIUSDT", "PAXGUSDT", "PENDLEUSDT", "PENGUUSDT", "PEOPLEUSDT", "PHAUSDT", "PIXELUSDT", "PLUMEUSDT", "PNUTUSDT", "POLUSDT", "PORTALUSDT", "PROMUSDT", "PUMPUSDT", "PYTHUSDT", "QNTUSDT", "RAREUSDT", "RENDERUSDT", "RESOLVUSDT", "REUSDT", "REZUSDT", "RLCUSDT", "RLUSDUSDT", "ROSEUSDT", "RSRUSDT", "RUNEUSDT", "RVNUSDT", "SAGAUSDT", "SAHARAUSDT", "SANDUSDT", "SEIUSDT", "SENTUSDT", "SKYUSDT", "SNXUSDT", "SOLUSDT", "SOMIUSDT", "SOPHUSDT", "SPKUSDT", "STOUSDT", "STRKUSDT", "STXUSDT", "SUIUSDT", "SUNUSDT", "SUPERUSDT", "SUSDT", "SUSHIUSDT", "SXTUSDT", "SYNUSDT", "SYRUPUSDT", "TAOUSDT", "THETAUSDT", "TIAUSDT", "TONUSDT", "TRBUSDT", "TREEUSDT", "TRUMPUSDT", "TRXUSDT", "TUTUSDT", "TWTUSDT", "UNIUSDT", "USD1USDT", "USDCUSDT", "USDEUSDT", "USUALUSDT", "VANAUSDT", "VETUSDT", "VIRTUALUSDT", "VTHOUSDT", "WIFUSDT", "WLDUSDT", "WLFIUSDT", "WUSDT", "XAUTUSDT", "XLMUSDT", "XPLUSDT", "XRPUSDT", "XTZUSDT", "XVGUSDT", "YBUSDT", "ZAMAUSDT", "ZENUSDT", "ZKPUSDT", "ZKUSDT", "ZROUSDT"]
ALPHA5_GROUP = 'mirror211'  # full-universe mirror, surfaced in /status + dashboards

# Alpha 6 universe (ALPHA6-E001): full 54-symbol mirror of ALPHA3_ASSETS.
# Additive only — Alpha 3/4/5 universes above are untouched.
ALPHA6_ASSETS = list(ALPHA3_ASSETS)
ALPHA6_GROUP = 'mirror54'  # full-universe mirror, surfaced in /status + dashboards

# Alpha 7 universe (ALPHA7-E001): full 54-symbol mirror of ALPHA3_ASSETS.
# Additive only — Alpha 3/4/5/6 universes above are untouched.
ALPHA7_ASSETS = list(ALPHA3_ASSETS)
ALPHA7_GROUP = 'mirror54'  # full-universe mirror, surfaced in /status + dashboards

# Alpha 8 universe (ALPHA8-E003, OPERATOR 2026-10-16): full 75-symbol mirror
# of ALPHA3_ASSETS for the Binance live slot (E002 was the core-7 alpha4
# clone). Additive only — Alpha 3/4/5/6/7/9 lists above are untouched.
ALPHA8_ASSETS = list(ALPHA3_ASSETS)
ALPHA8_GROUP = 'pump'  # full-75 group display name, surfaced in /status + dashboards

# Alpha 9 universe (ALPHA9-E001): full 54-symbol mirror of ALPHA3_ASSETS.
# Additive only — Alpha 3/4/5/6/7/8/X/2 universes above are untouched.
# Losers are removed via dry_data/alpha9_blacklist.json (ONE/SNX/ROSE/EIGEN),
# not by shrinking the universe, so sample size stays comparable to the fleet.
ALPHA9_ASSETS = list(ALPHA3_ASSETS)
ALPHA9_GROUP = 'mirror54'  # full-universe mirror, surfaced in /status + dashboards

# Alpha X universe (ALPHAX-E001): full 54-symbol mirror of ALPHA3_ASSETS.
# Additive only — all universes above are untouched.
ALPHAX_ASSETS = list(ALPHA3_ASSETS)
ALPHAX_GROUP = 'mirror54'  # full-universe mirror, surfaced in /status + dashboards

# Alpha 2 universe (ALPHA2-E001, 11_11 production spec): full 54-symbol mirror.
# Additive only — all universes above are untouched.
ALPHA2_ASSETS = list(ALPHA3_ASSETS)
ALPHA2_GROUP = 'mirror54'  # full-universe mirror, surfaced in /status + dashboards

# Live USDT-M Futures (real money)
BINANCE_LIVE_FAPI_BASE = 'https://fapi.binance.com'
# Demo Futures (https://demo.binance.com) — XRPUSDT futures
BINANCE_DEMO_FAPI_BASE = 'https://demo-fapi.binance.com'
BINANCE_DEMO_DAPI_BASE = 'https://demo-dapi.binance.com'

if USE_LIVE:
    ACTIVE_API_KEY = BINANCE_API_KEY
    ACTIVE_API_SECRET = BINANCE_API_SECRET
elif USE_DEMO:
    ACTIVE_API_KEY = BINANCE_DEMO_API_KEY
    ACTIVE_API_SECRET = BINANCE_DEMO_API_SECRET
elif USE_TESTNET:
    ACTIVE_API_KEY = BINANCE_TESTNET_API_KEY
    ACTIVE_API_SECRET = BINANCE_TESTNET_API_SECRET
else:
    ACTIVE_API_KEY = BINANCE_API_KEY
    ACTIVE_API_SECRET = BINANCE_API_SECRET

def get_api_base():
    return BINANCE_API_BASE

def is_testnet():
    return USE_TESTNET

def get_active_keys():
    return ACTIVE_API_KEY, ACTIVE_API_SECRET

def get_demo_keys():
    return BINANCE_DEMO_API_KEY, BINANCE_DEMO_API_SECRET

def get_demo_fapi_base():
    return BINANCE_DEMO_FAPI_BASE


# ---------------------------------------------------------------------------
# Signature hardening (fixes intermittent -1022 "Signature not valid" on
# demo-fapi). Root cause: signing with the local machine clock + a tight
# recvWindow means any clock drift or API latency pushes the request outside
# Binance's allowed time window. Fix: sync timestamp to Binance *server* time
# and centralize signing so the signed string always equals the sent query.
# ---------------------------------------------------------------------------
_SERVER_TIME_OFFSET_MS = None
_SERVER_TIME_SYNC_TS = 0  # epoch ms of last sync
_SERVER_TIME_RESYNC_MS = 1800000  # re-sync every 30 minutes
_TN_TIME_OFFSET_MS = None  # testnet server offset (separate server, separate clock)
_TN_TIME_SYNC_TS = 0
_TN_FAPI_BASE = 'https://testnet.binancefuture.com'


def sync_binance_time():
    """Fetch Binance demo-fapi server time and cache the offset vs local clock."""
    global _SERVER_TIME_OFFSET_MS, _SERVER_TIME_SYNC_TS
    try:
        r = requests.get(f"{BINANCE_DEMO_FAPI_BASE}/fapi/v1/time", timeout=5)
        if r.status_code == 200:
            _SERVER_TIME_OFFSET_MS = int(r.json()["serverTime"]) - int(time.time() * 1000)
            _SERVER_TIME_SYNC_TS = int(time.time() * 1000)
            return True
    except Exception:
        pass
    _SERVER_TIME_OFFSET_MS = None
    return False


_LIVE_TIME_OFFSET_MS = None  # fapi.binance.com offset (separate clock from demo)
_LIVE_TIME_SYNC_TS = 0
_LIVE_TIME_LAST_GOOD = None  # last offset that actually verified; survives sync blips


def sync_live_time(retries=3):
    """Fetch the PRODUCTION fapi server time and cache the offset vs local clock.

    fapi.binance.com is a different server from demo-fapi with its own clock, so
    the demo offset does NOT apply. Orders signed with the raw local clock were
    rejected -1021 "Timestamp ... ahead of the server's time".

    The endpoint intermittently answers HTTP 200 with a body that has no
    "serverTime" (WAF / rate-limit), so a single KeyError used to clear the
    offset and silently revert every signed call to the raw local clock —
    a burst of -1021 rejections. Hence the retries, the body validation, and
    _LIVE_TIME_LAST_GOOD as a fallback.
    """
    global _LIVE_TIME_OFFSET_MS, _LIVE_TIME_SYNC_TS, _LIVE_TIME_LAST_GOOD
    for attempt in range(retries):
        try:
            r = requests.get(f"{BINANCE_LIVE_FAPI_BASE}/fapi/v1/time", timeout=8)
            if r.status_code == 200:
                body = r.json()
                srv = int(body["serverTime"])
                offset = srv - int(time.time() * 1000)
                # Reject absurd offsets rather than signing with them.
                if abs(offset) < 600000:
                    _LIVE_TIME_OFFSET_MS = offset
                    _LIVE_TIME_SYNC_TS = int(time.time() * 1000)
                    _LIVE_TIME_LAST_GOOD = offset
                    return True
        except Exception:
            pass
        if attempt + 1 < retries:
            time.sleep(0.3)
    # Keep the last verified offset: the local clock has not jumped just because
    # one probe failed. Clearing it here is what caused the -1021 storms.
    if _LIVE_TIME_LAST_GOOD is not None:
        _LIVE_TIME_OFFSET_MS = _LIVE_TIME_LAST_GOOD
    return False


def server_timestamp_live():
    """Timestamp synced to the production fapi server clock (fixes -1021)."""
    now_ms = int(time.time() * 1000)
    if _LIVE_TIME_OFFSET_MS is None or (now_ms - _LIVE_TIME_SYNC_TS) > _SERVER_TIME_RESYNC_MS:
        sync_live_time()
    off = _LIVE_TIME_OFFSET_MS
    if off is None:
        off = _LIVE_TIME_LAST_GOOD
    return now_ms + (off or 0)


def sign_live_query(params, secret):
    """Sign params for the PRODUCTION fapi with a synced timestamp + recvWindow.

    Any caller-supplied 'timestamp' is discarded so the synced one always wins,
    and the URL-encoded query string that is signed is exactly what requests
    puts on the wire.
    """
    p = dict(params)
    p.pop("timestamp", None)
    p.pop("recvWindow", None)
    p["timestamp"] = server_timestamp_live()
    p["recvWindow"] = 50000
    qs = urlencode(p)
    sec = (secret or "").strip()
    sig = hmac.new(sec.encode(), qs.encode(), hashlib.sha256).hexdigest()
    return {**p, "signature": sig}


def sync_testnet_time():
    """Fetch Binance testnet server time and cache the offset vs local clock.

    Testnet (testnet.binancefuture.com) is a separate server from demo-fapi
    (demo-fapi.binance.com) with its own clock — the demo offset does NOT apply.
    """
    global _TN_TIME_OFFSET_MS, _TN_TIME_SYNC_TS
    try:
        r = requests.get(f"{_TN_FAPI_BASE}/fapi/v1/time", timeout=5)
        if r.status_code == 200:
            _TN_TIME_OFFSET_MS = int(r.json()["serverTime"]) - int(time.time() * 1000)
            _TN_TIME_SYNC_TS = int(time.time() * 1000)
            return True
    except Exception:
        pass
    _TN_TIME_OFFSET_MS = None
    return False


def server_timestamp():
    """Timestamp synced to demo-fapi server clock (eliminates clock-skew -1022).

    Re-syncs every 30 minutes to prevent drift accumulation past recvWindow.
    """
    now_ms = int(time.time() * 1000)
    if _SERVER_TIME_OFFSET_MS is None or (now_ms - _SERVER_TIME_SYNC_TS) > _SERVER_TIME_RESYNC_MS:
        sync_binance_time()
    return now_ms + (_SERVER_TIME_OFFSET_MS or 0)


def server_timestamp_testnet():
    """Timestamp synced to testnet server clock.

    Re-syncs every 30 minutes. Testnet has its own clock separate from demo-fapi.
    """
    now_ms = int(time.time() * 1000)
    if _TN_TIME_OFFSET_MS is None or (now_ms - _TN_TIME_SYNC_TS) > _SERVER_TIME_RESYNC_MS:
        sync_testnet_time()
    return now_ms + (_TN_TIME_OFFSET_MS or 0)


def sign_query(params, secret=None):
    """Build an HMAC-SHA256 signature over params (incl. synced timestamp).

    Returns a dict ready for requests ``params=``. The signature is excluded
    from the signed payload (Binance ignores it on verification). The secret is
    stripped defensively against trailing whitespace/newlines from .env.
    """
    p = dict(params)
    if not p.get("timestamp"):
        p["timestamp"] = server_timestamp()
    if "recvWindow" not in p:
        p["recvWindow"] = 50000
    # Sign the URL-ENCODED query string — exactly what requests sends on the
    # wire. Manual '&'.join mismatches whenever a value contains characters that
    # requests encodes (e.g. '+' in scientific-notation floats like 5.6e+20),
    # which produced -1022 "Signature not valid".
    qs = urlencode(p)
    sec = (secret if secret is not None else BINANCE_DEMO_API_SECRET or "").strip()
    sig = hmac.new(sec.encode(), qs.encode(), hashlib.sha256).hexdigest()
    return {**p, "signature": sig}
