#!/usr/bin/env python3
"""Cache Bybit linear funding-rate history for the Alpha 5 paper universe.

Why: alpha5_trades.csv labels were net of trading fees only. Funding is a
real cost of the Bybit mirror leg and was missing from the paper ledger
(2026-12-16 meta-filter audit). The paper runner is deliberately ban-safe
(no direct per-symbol HTTP from the runner process), so this sidecar fetches
the public funding history on a slow cadence and writes one local cache file
that the runner reads offline.

Cache: dry_data/funding_rates_cache.json
    {"updated_at": iso, "source": "...", "symbols": {SYMBOL: [[ts_ms, rate], ...]}}

Funding rates are settled and immutable once their timestamp has passed, so
keeping the last --keep-hours (default 168h = 7 days) is enough for the
longest hold (~42h vertical barrier) plus cache downtime.

Usage:
    python scripts/fetch_funding_rates.py                 # one pass
    python scripts/fetch_funding_rates.py --loop 3600     # repeat hourly
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DATA = ROOT / 'dry_data'
CACHE = DATA / 'funding_rates_cache.json'
API = 'https://api.bybit.com/v5/market/funding/history'


def _symbols():
    try:
        from binance_config import ALPHA5_ASSETS
        syms = list(ALPHA5_ASSETS)
    except Exception:
        syms = []
    # also include anything currently held by alpha5
    try:
        st = json.loads((DATA / 'alpha5_state.json').read_text(encoding='utf-8'))
        syms.extend((st.get('open_positions') or {}).keys())
    except Exception:
        pass
    seen, out = set(), []
    for s in syms:
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _load_old():
    try:
        raw = json.loads(CACHE.read_text(encoding='utf-8'))
        return raw.get('symbols') or {}
    except Exception:
        return {}


def _atomic_write(payload):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(payload, separators=(',', ':')), encoding='utf-8')
    os.replace(tmp, CACHE)


def fetch_once(keep_hours=168, session=None):
    sess = session or requests.Session()
    sess.headers.update({'User-Agent': 'alpha-funding-cache/1.0'})
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - int(keep_hours * 3600 * 1000)
    old = _load_old()
    out, ok, failed = {}, 0, []
    for sym in _symbols():
        try:
            r = sess.get(API, params={
                'category': 'linear', 'symbol': sym, 'limit': 200,
            }, timeout=10)
            j = r.json()
            if r.status_code != 200 or int(j.get('retCode', -1)) != 0:
                raise RuntimeError(f"http={r.status_code} ret={j.get('retCode')} {j.get('retMsg')}")
            rows = []
            for item in (j.get('result') or {}).get('list') or []:
                try:
                    ts = int(item.get('fundingRateTimestamp') or 0)
                    rate = float(item.get('fundingRate') or 0)
                except (TypeError, ValueError):
                    continue
                if ts >= cutoff:
                    rows.append([ts, rate])
            rows.sort()
            out[sym] = rows
            ok += 1
        except Exception as e:
            failed.append(sym)
            if sym in old:
                out[sym] = old[sym]
        time.sleep(0.12)  # public endpoint: stay well under the rate limit
    payload = {
        'updated_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        'source': 'bybit ' + API + ' category=linear limit=200',
        'keep_hours': keep_hours,
        'symbols': out,
    }
    _atomic_write(payload)
    return ok, len(failed), failed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--loop', type=int, default=0,
                    help='repeat every N seconds (0 = one pass)')
    ap.add_argument('--keep-hours', type=int, default=168)
    args = ap.parse_args()
    sess = requests.Session()
    while True:
        try:
            ok, bad, failed = fetch_once(args.keep_hours, sess)
            print(f"[{datetime.now(timezone.utc).replace(tzinfo=None).isoformat()}] "
                  f"funding cache: ok={ok} failed={bad} "
                  f"sample_failed={failed[:5]}", flush=True)
        except Exception as e:
            print(f"[{datetime.now(timezone.utc).replace(tzinfo=None).isoformat()}] "
                  f"funding cache error: {e!r}", flush=True)
        if not args.loop:
            break
        time.sleep(args.loop)


if __name__ == '__main__':
    main()
