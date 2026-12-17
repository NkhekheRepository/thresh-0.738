#!/usr/bin/env python3
"""Shared price service (unify/framework Phase 1).

One daemon polls each unique symbol once per cycle from read-only public
market endpoints and publishes an atomic per-symbol tape that all runners
consume. Replaces 6 runners x N symbols of duplicate HTTP polling.

Tape: dry_data/price_tape/<SYMBOL>.json (atomic replace):
  {"ohlcv": {"open","high","low","close","volume","close_time"} | None,
   "book": {"bid","ask","bid_qty","ask_qty"} | None,
   "ts": epoch seconds of this snapshot}
Status: dry_data/pricefeed_status.json (cycle stats, per-symbol ages).

Safety: read-only public klines/bookTicker. No keys, no orders, no
exchange clients. Any fetch failure leaves the last good snapshot in
place (runners apply their own staleness policy + HTTP fallback).
Single instance via named mutex (same pattern as runners).
"""
import sys
import os
import json
import time
import tempfile
import argparse
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from binance_config import ALPHA3_ASSETS

try:
    from binance_config import ALPHA4_ASSETS
except Exception:
    ALPHA4_ASSETS = []
try:
    from binance_config import ALPHA5_ASSETS
except Exception:
    ALPHA5_ASSETS = []
try:
    import requests
except Exception:  # pragma: no cover
    requests = None

DATA_DIR = BASE / 'dry_data'
TAPE_DIR = DATA_DIR / 'price_tape'
STATUS_FILE = DATA_DIR / 'pricefeed_status.json'
PRICE_BASE = os.environ.get('PRICEFEED_BASE', 'https://api.binance.com/api/v3')
INTERVAL = 10
BOOK_TTL = 60
SYMBOLS = sorted(set(ALPHA3_ASSETS) | set(ALPHA4_ASSETS) | set(ALPHA5_ASSETS))

# WS-FEED/Phase3: installs a single token-bucket + stale-tape breaker on
# `requests` for this process and every runner that imports it as `_tape`.
# Must come after TAPE_DIR is finalised by main(); the guard reads it lazily
# via ALPHA_TAPE_DIR, so main() re-exports it below.
sys.path.insert(0, str(BASE / 'scripts'))
try:
    import http_guard
except Exception:  # pragma: no cover
    http_guard = None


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


def atomic_write(path, payload):
    """Write payload, replacing `path` atomically.

    os.replace() on Windows fails with WinError 5 when the destination is
    open by a reader, and the runners poll these tape files continuously. One
    locked file used to abort the whole fetch cycle (fatal, err=n), starving
    the tape. Retry briefly so a transient reader handle only delays that one
    symbol instead of dropping the cycle.
    """
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix='.tape.',
                               suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(payload, fh)
        last = None
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as e:
                last = e
                time.sleep(0.05 * (attempt + 1))
            except OSError as e:
                if getattr(e, 'winerror', None) == 5:
                    last = e
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
        raise last
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def fetch_symbol(symbol, session=None, need_book=True):
    """One symbol: latest 1m kline (+ bookTicker when due). Never raises."""
    out = {'ohlcv': None, 'book': None, 'ts': time.time(), 'error': None}
    get = (session.get if session else requests.get) if requests else None
    if get is None:
        out['error'] = 'requests unavailable'
        return symbol, out
    try:
        r = get(f"{PRICE_BASE}/klines",
                params={'symbol': symbol, 'interval': '1m', 'limit': 1},
                timeout=5)
        if r.status_code == 200:
            data = r.json()
            if data and isinstance(data, list) and isinstance(data[0], (list, tuple)) and len(data[0]) >= 7:
                k = data[0]
                out['ohlcv'] = {
                    'open': float(k[1]), 'high': float(k[2]),
                    'low': float(k[3]), 'close': float(k[4]),
                    'volume': float(k[5]), 'close_time': k[6],
                }
            else:
                out['error'] = f"bad klines payload: {str(data)[:80]}"
        else:
            out['error'] = f"HTTP {r.status_code}"
    except Exception as e:
        out['error'] = str(e)[:120]
    if need_book and out['ohlcv'] is not None:
        try:
            r = get(f"{PRICE_BASE}/ticker/bookTicker",
                    params={'symbol': symbol}, timeout=5)
            if r.status_code == 200:
                b = r.json()
                out['book'] = {
                    'bid': float(b['bidPrice']), 'ask': float(b['askPrice']),
                    'bid_qty': float(b['bidQty']), 'ask_qty': float(b['askQty']),
                }
        except Exception:
            pass
    return symbol, out


def load_tape(symbol):
    """Read a tape snapshot. Returns dict or None (missing/corrupt)."""
    p = TAPE_DIR / f"{symbol}.json"
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def tape_age(symbol, now=None):
    snap = load_tape(symbol)
    if not snap:
        return None
    return (now or time.time()) - snap.get('ts', 0)


def run_cycle(symbols, book_due):
    """Fetch all symbols (threaded), merge books on due-cycle, write tape."""
    import requests as rq
    ok, err, books, fetch_err = 0, 0, 0, 0
    # Universe scaled to 200+ symbols (2026-12-06): keep a full cycle inside
    # the poll interval so the tape never goes stale. 213 symbols / 24 workers
    # ~= 4-6s of kline calls per cycle.
    try:
        _workers = int(os.environ.get('PRICEFEED_WORKERS') or 0)
    except Exception:
        _workers = 0
    if _workers <= 0:
        # 213 symbols -> 12 workers ~= 10s of kline calls. Higher burst rates
        # trip the fapi per-IP limiter and cost a whole cycle of tape.
        _workers = max(8, min(16, (len(symbols) + 17) // 18))
    with rq.Session() as sess:
        with ThreadPoolExecutor(max_workers=_workers) as ex:
            futs = {ex.submit(fetch_symbol, s, sess, s in book_due): s
                    for s in symbols}
            for fut in as_completed(futs):
                sym, snap = fut.result()
                if snap.get('error'):
                    fetch_err += 1
                prev = load_tape(sym)
                if snap['ohlcv'] is None and prev and prev.get('ohlcv'):
                    snap['ohlcv'] = prev['ohlcv']  # keep last good
                if snap['book'] is None and prev and prev.get('book'):
                    snap['book'] = prev['book']
                if snap['ohlcv'] is not None:
                    ok += 1
                else:
                    err += 1
                if snap['book'] is not None and sym in book_due:
                    books += 1
                atomic_write(TAPE_DIR / f"{sym}.json", snap)
    return {'ok': ok, 'err': err, 'fetch_err': fetch_err,
            'books': books, 'n': len(symbols)}


def venue_of(base):
    # Futures (fapi) tape must never share a dir with the spot tape —
    # klines differ by funding basis and the writers would interleave.
    if 'testnet' in base:
        return 'testnet'
    if 'fapi' in base:
        return 'futures'
    return 'mainnet'


def main():
    ap = argparse.ArgumentParser(description="Shared price tape daemon")
    ap.add_argument('--interval', type=int, default=INTERVAL)
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--symbols', type=str, default='')
    ap.add_argument('--base', type=str, default='',
                    help='override price base (default PRICEFEED_BASE env)')
    args = ap.parse_args()
    global TAPE_DIR, STATUS_FILE, PRICE_BASE
    base = args.base.strip() or PRICE_BASE
    venue = venue_of(base)
    TAPE_DIR = DATA_DIR / 'price_tape' / venue
    STATUS_FILE = DATA_DIR / f'pricefeed_status_{venue}.json'
    PRICE_BASE = base  # module global read by fetch_symbol at call time
    if http_guard is not None:
        # Point the guard at this venue's tape and make a Binance ban loud.
        http_guard.TAPE_DIR = str(TAPE_DIR)

        def _ban_alert(until):
            print(f"  !! BINANCE IP BAN (-1003) until {datetime.utcfromtimestamp(until).isoformat()} "
                  f"— public data calls throttled; signed orders still allowed", flush=True)

        http_guard.on_ban(_ban_alert)
    lock = _ensure_single_instance(f'pricefeed_{venue}')
    if lock is None and 'pytest' not in sys.modules:
        print(f"ERROR: pricefeed-{venue} already running — refusing duplicate.")
        sys.exit(0)
    TAPE_DIR.mkdir(parents=True, exist_ok=True)
    symbols = [s.strip() for s in args.symbols.split(',') if s.strip()] or SYMBOLS
    print(f"pricefeed: {len(symbols)} symbols <- {PRICE_BASE} (every {args.interval}s)")
    last_book = 0.0
    while True:
        t0 = time.time()
        # BAN-AWARE (2026-09-27): this loop issues ~75 public kline calls per
        # cycle. During an IP ban every one of them counts as a further
        # violation and extends the ban — which is what keeps exits from
        # firing. The shared poller publishes ban_until_ms; honour it here
        # with zero API calls of our own. (http_guard is absent in this
        # install, so this file-local check is the only protection.)
        try:
            _snap = json.loads((DATA_DIR / 'shared_feed.json').read_text(
                encoding='utf-8'))
            _bu = int(_snap.get('ban_until_ms') or 0) / 1000.0
            if _bu > time.time():
                print(f"  [{datetime.utcnow().strftime('%H:%M:%S')}] banned until "
                      f"{datetime.utcfromtimestamp(_bu).isoformat()} — sleeping, no calls",
                      flush=True)
                time.sleep(60)
                continue
        except Exception:
            pass
        now = time.time()
        book_due = set(symbols) if now - last_book >= BOOK_TTL else set()
        if book_due:
            last_book = now
        try:
            stats = run_cycle(symbols, book_due)
        except Exception as e:
            stats = {'ok': 0, 'err': len(symbols), 'books': 0,
                     'n': len(symbols), 'fatal': str(e)[:200]}
        stats.update({'ts': datetime.utcnow().isoformat(),
                      'interval': args.interval, 'base': PRICE_BASE})
        try:
            atomic_write(STATUS_FILE, stats)
        except Exception:
            pass
        print(f"  [{datetime.utcnow().strftime('%H:%M:%S')}] tape {stats['ok']}/{stats['n']} books={stats['books']} err={stats['err']}",
              flush=True)
        if args.once:
            break
        time.sleep(max(1, args.interval - (time.time() - t0)))


if __name__ == '__main__':
    main()
