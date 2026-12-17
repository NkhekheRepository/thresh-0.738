#!/usr/bin/env python3
"""Read-only meta-filter precision / calibration report for alpha5 trades.

Companion to the 2026-12-16 meta-filter audit. Never writes to the ledger.

What it reports:
  * corpus composition and epoch split (default boundary 2026-12-08T01:00Z,
    the operator TP/SL + gate change)
  * probability-band table with two target definitions:
      - net  : exact net-of-fee pnl_pct > 0 (falls back to pnl_dollar > 0)
      - TP   : exit reason == 'TP' (the model's training label: TP before SL)
    Wilson 95% CIs, sum/mean net dollar PnL.
  * reliability table, ECE and Brier against both labels on the raw score
    (probabilities in the ledger are the raw model score: the calibration
    map is identity).
  * KILL rows are excluded from all precision stats (they are forced flatten
    closes with probability 0.0000).

Usage:
    python scripts/meta_filter_report.py
    python scripts/meta_filter_report.py --csv dry_data/alpha5_trades.csv
"""
import argparse
import csv
import math
from collections import Counter
from datetime import datetime, timezone

DEFAULT_CSV = r'dry_data/alpha5_trades.csv'
DEFAULT_EPOCH = '2026-12-08T01:00:00'
BANDS = [(0.00, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 0.70),
         (0.70, 0.725), (0.725, 0.75), (0.75, 1.01)]


def wilson(k, n, z=1.96):
    if n <= 0:
        return (0.0, 0.0)
    ph = k / n
    d = 1.0 + z * z / n
    c = (ph + z * z / (2.0 * n)) / d
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4.0 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def label_net(r):
    pct = _f(r.get('pnl_pct'))
    if pct is not None:
        return 1 if pct > 0 else 0
    d = _f(r.get('pnl_dollar'))
    return 1 if (d or 0.0) > 0 else 0


def label_tp(r):
    return 1 if (r.get('reason') or '').strip().upper() == 'TP' else 0


def pnl(r):
    v = _f(r.get('pnl_dollar'))
    if v is None:
        v = _f(r.get('pnl_pct'))
        v = v or 0.0
    return v


def describe(rows, name):
    n = len(rows)
    if not n:
        print(f"  {name:18s} n=0")
        return
    preds = [r['_p'] for r in rows]
    net = [r['_net'] for r in rows]
    tp = [r['_tp'] for r in rows]
    pnls = [r['_pnl'] for r in rows]
    wn, wt = sum(net), sum(tp)
    lo_n, hi_n = wilson(wn, n)
    lo_t, hi_t = wilson(wt, n)
    print(f"  {name:18s} n={n:4d} pred={sum(preds)/n:.3f} "
          f"net={wn/n:.1%} [{lo_n:.1%},{hi_n:.1%}] "
          f"TP={wt/n:.1%} [{lo_t:.1%},{hi_t:.1%}] "
          f"sum=${sum(pnls):+8.2f} mean=${sum(pnls)/n:+.4f}")


def reliability(rows, pred_key='_p', label_key='_net', bins=10):
    """Equal-width reliability bins over [0,1]; returns table + ECE + Brier."""
    edges = [i / bins for i in range(bins + 1)]
    out = []
    n = len(rows)
    if not n:
        return out, 0.0, 1.0
    ece = 0.0
    brier = 0.0
    for i in range(bins):
        lo, hi = edges[i], edges[i + 1]
        sub = [r for r in rows if lo <= r[pred_key] < hi or
               (i == bins - 1 and r[pred_key] == 1.0)]
        if not sub:
            continue
        mean_p = sum(r[pred_key] for r in sub) / len(sub)
        obs = sum(r[label_key] for r in sub) / len(sub)
        ece += len(sub) / n * abs(mean_p - obs)
        for r in sub:
            brier += (r[pred_key] - r[label_key]) ** 2
        out.append((lo, hi, len(sub), mean_p, obs))
    return out, ece, brier / n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--csv', default=DEFAULT_CSV)
    ap.add_argument('--epoch', default=DEFAULT_EPOCH,
                    help='iso UTC boundary (default %(default)s)')
    ap.add_argument('--min-tp-pct', type=float, default=0.738)
    args = ap.parse_args()

    with open(args.csv, newline='', encoding='utf-8-sig') as fh:
        raw = list(csv.DictReader(fh))
    kills = [r for r in raw if (r.get('reason') or '').strip().upper() == 'KILL']
    rows = []
    for r in raw:
        if (r.get('reason') or '').strip().upper() == 'KILL':
            continue
        p = _f(r.get('probability'))
        if p is None:
            continue
        rows.append({
            't': r.get('time') or r.get('exit_time') or '',
            'symbol': r.get('symbol') or '',
            'dir': r.get('dir') or '',
            'reason': r.get('reason') or '',
            'regime': r.get('regime') or 'UNKNOWN',
            'prob': p,
            '_p': p,
            '_net': label_net(r),
            '_tp': label_tp(r),
            '_pnl': pnl(r),
            '_has_funding': 'funding_dollar' in r and r.get('funding_dollar') not in (None, ''),
        })
    if not rows:
        print('no non-KILL rows')
        return

    rows.sort(key=lambda r: r['t'])
    print(f"Corpus: {args.csv}")
    print(f"  raw rows={len(raw)}  KILL excluded={len(kills)}  usable={len(rows)}")
    print(f"  span {rows[0]['t']} .. {rows[-1]['t']}")
    print(f"  directions={dict(Counter(r['dir'] for r in rows))} "
          f"regimes={dict(Counter(r['regime'] for r in rows).most_common(5))}")
    print(f"  funding_dollar populated on {sum(r['_has_funding'] for r in rows)} rows")

    epoch = args.epoch
    pre = [r for r in rows if r['t'] < epoch]
    post = [r for r in rows if r['t'] >= epoch]

    print(f"\nBands (all non-KILL; net uses exact pnl_pct when present):")
    for lo, hi in BANDS:
        sub = [r for r in rows if lo <= r['prob'] < hi]
        describe(sub, f"{lo:.3f}-{hi:.3f}")
    describe([r for r in rows if r['prob'] >= args.min_tp_pct],
             f">= {args.min_tp_pct:.3f}")

    print(f"\nGate >= {args.min_tp_pct:.3f} by epoch (split at {epoch}Z):")
    describe([r for r in pre if r['prob'] >= args.min_tp_pct], 'pre gate')
    describe([r for r in post if r['prob'] >= args.min_tp_pct], 'post gate')
    describe([r for r in post if r['prob'] < args.min_tp_pct], 'post < gate')

    print("\nReliability (10 equal-width bins over raw probability):")
    for label_key, label_name in (('_net', 'net>0'), ('_tp', 'TP-hit')):
        table, ece, brier = reliability(rows, '_p', label_key, 10)
        print(f"  label={label_name}  ECE={ece:.4f}  Brier={brier:.4f}")
        for lo, hi, n, mp, obs in table:
            if n >= 20:
                print(f"    [{lo:.1f},{hi:.1f}) n={n:4d} pred={mp:.3f} "
                      f"obs={obs:.3f} gap={mp-obs:+.3f}")

    # Row-level ECE/Brier for the gate band only (where decisions happen)
    gate = [r for r in rows if r['prob'] >= args.min_tp_pct]
    if gate:
        gtab, gece, gbrier = reliability(gate, '_p', '_net', 10)
        print(f"\nGate-band calibration only: n={len(gate)} "
              f"ECE(net)={gece:.4f} Brier(net)={gbrier:.4f}")
        for lo, hi, n, mp, obs in gtab:
            print(f"    [{lo:.1f},{hi:.1f}) n={n:4d} pred={mp:.3f} "
                  f"obs={obs:.3f} gap={mp-obs:+.3f}")


if __name__ == '__main__':
    main()
