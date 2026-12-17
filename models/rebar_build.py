"""Rebuild the meta-labeler training set against the LIVE barrier.

Why: the deployed meta_labeler.joblib was fit to TP3%/SL1.5%/H=100 on September
data, while the live book runs TP5.3%/SL2.8%/H=2500 with rotation disabled. Its
probability therefore does not mean the probability of the bet being placed.

This script produces a fresh, honest dataset:
  * 1m bars from the same feed the runner uses (spot api.binance.com)
  * features from alpha5_dry_runner.compute_meta_features, extracted by AST so
    the live module is never imported (it holds a single-instance mutex)
  * FEAT-E001 applied: _LAST_CLOSE_TIME is set to each bar's real close time, so
    hour/dow features are true wall-clock, not rolling-buffer position
  * long-only labels (the live book is 99.2% long): did +5.3% print before
    -2.8% inside 2500 bars, with entry at the NEXT bar's open (no look-ahead)
  * realized return recorded for expectancy analysis (fees 5bps/side)

Writes models/rebar_study.parquet. Touches nothing live.
"""
import ast
import json
import os
import sys
import time

import numpy as np
import pandas as pd
import requests

ROOT = r"C:\Users\Nkhekhe\alpha_system"
SRC = os.path.join(ROOT, "alpha5_dry_runner.py")
OUT = os.path.join(ROOT, "models", "rebar_study.parquet")

BASE = "https://api.binance.com/api/v3"
TP = 0.053
SL = 0.028
H = 2500
FEE = 0.0005
STRIX = 30            # sample every Nth bar
DAYS = 45
MAX_SYMBOLS = 90
LOOKBACK = 200

WORKERS = 6          # concurrent symbol pulls (Binance spot allows far more)
_HTTP = requests.Session()
_TLS = __import__("threading").local()


def http():
    """One requests.Session per thread: Session is not thread-safe."""
    s = getattr(_TLS, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": "alpha-rebar/1.0"})
        _TLS.s = s
    return s


def load_feature_fns():
    """Extract the feature functions from the live runner without importing it."""
    src = open(SRC, encoding="utf-8-sig", errors="replace").read()
    tree = ast.parse(src)
    want = {"_rolling_mean", "_utcnow", "_time_feats", "_ema", "compute_meta_features"}
    segs = [ast.get_source_segment(src, n) for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name in want]
    missing = want - {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    if missing:
        raise SystemExit(f"missing functions in source: {missing}")
    ns = {"np": np, "datetime": __import__("datetime").datetime,
          "timezone": __import__("datetime").timezone,
          "_LAST_CLOSE_TIME": [0]}
    exec("\n\n".join(segs), ns)
    return ns


def universe():
    r = http().get(f"{BASE}/ticker/24hr", timeout=30)
    r.raise_for_status()
    rows = [t for t in r.json() if t["symbol"].endswith("USDT")]
    rows.sort(key=lambda t: float(t.get("quoteVolume") or 0), reverse=True)
    sys.path.insert(0, ROOT)
    from binance_config import ALPHA5_ASSETS
    allowed = set(ALPHA5_ASSETS)
    picked = [t["symbol"] for t in rows if t["symbol"] in allowed][:MAX_SYMBOLS]
    return picked


def fetch_1m(symbol, start_ms):
    out = []
    cur = start_ms
    while True:
        try:
            r = http().get(f"{BASE}/klines",
                          params={"symbol": symbol, "interval": "1m",
                                  "startTime": cur, "limit": 1000}, timeout=20)
            if r.status_code != 200:
                break
            batch = r.json()
        except Exception:
            break
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 1000:
            break
        cur = batch[-1][0] + 60_000
        if cur > int(time.time() * 1000):
            break
    return out


def peg_prescreen(symbol):
    """Cheap 2-day probe so pegged pairs cost 3 requests, not 65.

    The 24h volume table is topped by stablecoin/pegged pairs; fetching 45 days
    of 1m bars just to discover they never move wastes most of the build time.
    """
    kl = fetch_1m(symbol, int((time.time() - 2 * 86400) * 1000))
    if len(kl) < 500:
        return None
    c = np.array([float(k[4]) for k in kl])
    p95 = float(np.percentile(np.abs(np.diff(c) / c[:-1]) * 100.0, 95))
    return p95


def process_symbol(sym, start_ms):
    """Fetch 45 days of 1m bars for one symbol and emit labelled samples."""
    ns = load_feature_fns()
    feat_fn, last_ct = ns["compute_meta_features"], ns["_LAST_CLOSE_TIME"]
    kl = fetch_1m(sym, start_ms)
    if len(kl) < LOOKBACK + H // 4:
        return [], f"skip ({len(kl)} bars)"
    arr = np.array([[float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]), int(k[6])]
                    for k in kl], dtype=np.float64)
    o, h, l, c, v, ct = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4], arr[:, 5].astype(np.int64)
    n = len(c)
    p95 = float(np.percentile(np.abs(np.diff(c) / c[:-1]) * 100.0, 95))
    if p95 < 0.08:
        return [], f"skip (p95 1m move {p95:.3f}% - pegged)"
    rows = []
    for i in range(LOOKBACK, n - 2, STRIX):
        # entry at NEXT bar open: no look-ahead on the signal bar
        if i + 1 >= n:
            break
        entry = o[i + 1]
        if not entry or entry <= 0:
            continue
        tp_px, sl_px = entry * (1 + TP), entry * (1 - SL)
        end = min(n, i + 1 + H)
        fh = h[i + 1:end]
        fl = l[i + 1:end]
        if fh.size == 0:
            continue
        tp_hit = fh >= tp_px
        sl_hit = fl <= sl_px
        j_tp = int(tp_hit.argmax()) if tp_hit.any() else 10 ** 9
        j_sl = int(sl_hit.argmax()) if sl_hit.any() else 10 ** 9
        if j_tp == 10 ** 9 and j_sl == 10 ** 9:
            label, ret, res = 0.0, (c[end - 1] / entry - 1.0), "TIMEOUT"
        elif j_tp < j_sl:
            label, ret, res = 1.0, TP, "TP"
        else:
            label, ret, res = 0.0, -SL, "SL"   # same-bar tie -> SL (conservative)
        ret -= 2 * FEE
        last_ct[0] = int(ct[i])
        f = feat_fn(c, h, l, v, i)
        if f is None:
            continue
        f["time"] = int(ct[i])
        f["symbol"] = sym
        f["label"] = label
        f["ret"] = ret
        f["res"] = res
        f["entry"] = entry
        rows.append(f)
    return rows, f"{len(kl)} bars, {len(rows)} samples"


def main():
    from concurrent.futures import ThreadPoolExecutor, as_completed
    t0 = time.time()
    syms = universe()
    print(f"universe: {len(syms)} symbols -> {syms[:8]} ...", flush=True)

    # Cheap peg screen first (3 requests each) so the expensive pulls only run
    # on symbols that actually move.
    keep = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(peg_prescreen, s): s for s in syms}
        for fu in as_completed(futs):
            s = futs[fu]
            try:
                p95 = fu.result()
            except Exception:
                p95 = None
            if p95 is None:
                continue
            if p95 < 0.08:
                print(f"  peg-skip {s}: p95 1m move {p95:.3f}%", flush=True)
            else:
                keep.append(s)
    print(f"tradable after peg screen: {len(keep)}/{len(syms)} ({time.time()-t0:.0f}s)", flush=True)

    start_ms = int((time.time() - DAYS * 86400) * 1000)
    rows = []
    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(process_symbol, s, start_ms): s for s in keep}
        for fu in as_completed(futs):
            s = futs[fu]
            done += 1
            try:
                r, msg = fu.result()
            except Exception as e:
                print(f"[{done}/{len(keep)}] {s}: ERROR {e!r}", flush=True)
                continue
            rows.extend(r)
            print(f"[{done}/{len(keep)}] {s}: {msg} ({time.time()-t0:.0f}s)", flush=True)

    df = pd.DataFrame(rows)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    df.to_parquet(OUT, index=False)
    print(f"\nsaved {len(df):,} rows -> {OUT}")
    print(f"base rate TP: {df['label'].mean():.4f}")
    print(df["res"].value_counts(normalize=True).to_string())
    print(df.groupby("res")["ret"].agg(["count", "mean"]).to_string())
    print(f"elapsed {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
