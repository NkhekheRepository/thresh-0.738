"""Counterfactual: would the live legs have hit TP 6% / SL 2% if the mirror had
NOT closed them at market the moment the paper leg disappeared?

The mirror's only close path is `orphan: no paper leg` (96/96 logged closes), so
the live bracket never owns the exit. This measures what the bracket would give.

No entry timestamps needed: the bracket levels are anchored to the original
avgEntryPrice, which the venue reports. We replay the 1m path AFTER the early
close and ask which level is touched first.

Conservative rules: a bar touching both -> SL; untouched after MAX_BARS -> TIMEOUT.
Read-only (private GETs + public klines).
"""
import json
import os
import sys
import time

ROOT = r"C:\Users\Nkhekhe\alpha_system"
sys.path.insert(0, ROOT)
os.chdir(ROOT)

TP, SL = 0.06, 0.02
MAX_BARS = 1500
FEE = 0.00055
WINDOW_DAYS = 3

from alpha4_bybit_mirror import build_adapter   # noqa: E402

cfg, ad = build_adapter()


def legs():
    out, cur = [], ""
    for _ in range(12):
        p = {"category": "linear", "limit": "100"}
        if cur:
            p["cursor"] = cur
        r = ad._request("GET", "/v5/position/closed-pnl", params=p, signed=True)
        lst = r.get("list") or []
        out.extend(lst)
        cur = r.get("nextPageCursor") or ""
        if not cur or not lst:
            break
        time.sleep(0.15)
    return out


def klines_from(sym, start_ms):
    """All 1m bars for sym from start_ms to now (newest-last)."""
    rows, cur = [], start_ms
    for _ in range(20):
        try:
            r = ad._request("GET", "/v5/market/kline",
                            params={"category": "linear", "symbol": sym,
                                    "interval": "1", "start": cur, "limit": "1000"})
            batch = (r or {}).get("list") or []
        except Exception as e:
            print(f"  kline error {sym}: {e!r}", flush=True)
            break
        if not batch:
            break
        batch = list(reversed(batch))
        rows.extend(batch)
        if len(batch) < 1000:
            break
        cur = int(batch[-1][0]) + 60_000
        if cur > int(time.time() * 1000):
            break
    return rows


def simulate(entry, tp, sl, bars):
    for b in bars:
        hi, lo = float(b[2]), float(b[3])
        if hi >= tp and lo <= sl:
            return "SL", -SL * 100
        if lo <= sl:
            return "SL", -SL * 100
        if hi >= tp:
            return "TP", TP * 100
    if bars:
        return "TIMEOUT", (float(bars[-1][4]) / entry - 1.0) * 100
    return "NO_DATA", 0.0


def main():
    print("fetching legs...", flush=True)
    L = legs()
    cutoff = int((time.time() - WINDOW_DAYS * 86400) * 1000)
    L = [r for r in L if int(r.get("updatedTime") or 0) >= cutoff]
    print(f"legs in last {WINDOW_DAYS}d: {len(L)}", flush=True)

    syms = {}
    for r in L:
        try:
            syms.setdefault(r["symbol"], []).append(int(r["updatedTime"]))
        except Exception:
            pass
    print(f"symbols: {len(syms)}", flush=True)

    cache = {}
    for i, (sym, _) in enumerate(syms.items(), 1):
        cache[sym] = klines_from(sym, cutoff)
        if i % 10 == 0 or i == len(syms):
            print(f"  klines {i}/{len(syms)} ({sym}, {len(cache[sym])} bars)", flush=True)

    rows = []
    for r in L:
        try:
            entry = float(r["avgEntryPrice"])
            exitp = float(r["avgExitPrice"])
            long_ = str(r["side"]).lower() == "sell"
            closed_ms = int(r["updatedTime"])
            sym = r["symbol"]
        except Exception:
            continue
        if entry <= 0:
            continue
        tp = entry * (1 + TP) if long_ else entry * (1 - TP)
        sl = entry * (1 - SL) if long_ else entry * (1 + SL)
        bars = [b for b in cache.get(sym, []) if int(b[0]) >= closed_ms][:MAX_BARS]
        out, mv = simulate(entry, tp, sl, bars)
        rows.append({"symbol": sym, "dir": "long" if long_ else "short",
                     "entry": entry, "exit": exitp,
                     "realized_pct": (exitp / entry - 1.0) * 100 * (1 if long_ else -1),
                     "cf_outcome": out, "cf_move_pct": mv,
                     "cash": float(r.get("closedPnl") or 0)})

    json.dump(rows, open(os.path.join(ROOT, "models", "cf_orphan_study.json"), "w"), indent=1)

    def stats(v, label):
        if not v:
            return
        n = len(v)
        wins = [x for x in v if x > 0]
        loss = [x for x in v if x <= 0]
        aw = sum(wins) / len(wins) if wins else 0.0
        al = sum(loss) / len(loss) if loss else 0.0
        be = 100 * abs(al) / (aw + abs(al)) if aw and al else 0.0
        print(f"{label:22s} n={n:<4d} win%={100*len(wins)/n:5.1f}  avgW={aw:+6.3f}%  "
              f"avgL={al:+6.3f}%  payoff={(abs(aw/al) if al else 0):4.2f}  "
              f"EV={sum(v)/n:+6.3f}%  BE_WR={be:4.1f}%", flush=True)

    print("\n=== realized (what the mirror booked) ===", flush=True)
    stats([r["realized_pct"] - 2 * FEE * 100 for r in rows], "actual")
    print("\n=== counterfactual (bracket owns exit) ===", flush=True)
    stats([r["cf_move_pct"] - 2 * FEE * 100 for r in rows], "bracket-owned")

    by = {}
    for r in rows:
        by.setdefault(r["cf_outcome"], []).append(r["cf_move_pct"] - 2 * FEE * 100)
    print(flush=True)
    for k, v in sorted(by.items(), key=lambda kv: -len(kv[1])):
        print(f"  {k:8s} n={len(v):<4d} ({100*len(v)/len(rows):5.1f}%)  mean {sum(v)/len(v):+6.3f}%",
              flush=True)


if __name__ == "__main__":
    main()
