#!/usr/bin/env python3
"""Alpha4 validation + stress (§34-35): chronological OOS, walk-forward,
block bootstrap, regime note, risk-of-ruin / stress.

Usage:
  python scripts/alpha4_validate.py [ledger.csv] [--blocks 5] [--sims 2000]

Ledger: canonical_trades.csv (pnl_dollars column) or dry_data/alpha4_trades.csv
(BOT_ID-specific columns; falls back to pnl_dollar). Prints distributions:
median, p5/p25/p75/p95, P(positive), P(DD>10/20/30%), and stress scenarios.
NO optimization, NO parameter search — measurement only.
"""
import sys
import pandas as pd
import numpy as np


def load_pnl(path):
    df = pd.read_csv(path)
    for col in ('pnl_dollars', 'pnl_dollar'):
        if col in df.columns:
            return df[col].dropna().to_numpy(dtype=float), df
    raise KeyError(f"no pnl column in {path}: {list(df.columns)}")


def walk_forward(pnl, n_splits=5, embargo=5):
    """Chronological splits: train on earlier folds, score the next fold's mean.
    Returns per-fold OOS means (embargo gap avoids boundary leakage)."""
    n = len(pnl)
    fold = n // (n_splits + 1)
    out = []
    for i in range(n_splits):
        a = (i + 1) * fold + embargo
        b = min(a + fold, n)
        if b > a:
            out.append(float(np.mean(pnl[a:b])))
    return out


def block_bootstrap(pnl, sims=2000, block=25, seed=42):
    rng = np.random.default_rng(seed)
    n = len(pnl)
    nb = max(1, n // block)
    idx = np.arange(n)
    means, mins = np.empty(sims), np.empty(sims)
    for i in range(sims):
        pick = np.concatenate([idx[(rng.integers(0, nb) * block):][:block] for _ in range(nb + 1)])[:n]
        sample = pnl[pick % n]
        means[i] = sample.mean()
        curve = np.cumsum(sample)
        peak = np.maximum.accumulate(np.concatenate([[0.0], curve]))
        dd = (peak - np.concatenate([[0.0], curve]))[1:]
        mins[i] = dd.max() if len(dd) else 0.0
    return means, mins


def main():
    path = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith('--') else 'canonical_trades.csv'
    sims = int(sys.argv[sys.argv.index('--sims') + 1]) if '--sims' in sys.argv else 2000
    try:
        pnl, df = load_pnl(path)
    except FileNotFoundError:
        print(f"ledger: {path} MISSING — no Alpha4 baseline yet. INSUFFICIENT SAMPLE: no credible forecast.")
        return 2
    n = len(pnl)
    print(f"ledger: {path}  n={n}  net={pnl.sum():+.2f}  mean={pnl.mean():+.4f}")
    if n < 30:
        print("INSUFFICIENT SAMPLE (<30): no credible forecast. Collect baseline first.")
        return 2
    wf = walk_forward(pnl)
    print(f"walk-forward OOS fold means ({len(wf)} folds): " + ", ".join(f"{x:+.4f}" for x in wf))
    print(f"  positive folds: {sum(x > 0 for x in wf)}/{len(wf)}")
    means, maxdds = block_bootstrap(pnl, sims=sims)
    cap = 10.0
    for q in (5, 25, 50, 75, 95):
        print(f"  expectancy p{q}: {np.percentile(means, q):+.4f} $/trade")
    print(f"  P(positive expectancy): {(means > 0).mean():.3f}")
    for thr in (0.10, 0.20, 0.30, 0.40):
        print(f"  P(DD>${cap*thr:.0f} [{thr:.0%}]): {(maxdds > cap*thr).mean():.3f}")
    # Stress: all-open hit SL simultaneously at current sizing
    sl = float(np.mean([p for p in pnl if p < 0])) if (pnl < 0).any() else -0.17
    for k in (2, 3, 8):
        print(f"  stress {k}x simultaneous SL ({sl:+.2f}$ each): {k*sl:+.2f}$")
    # Expectancy deterioration: what if edge halves
    print(f"  stress expectancy halved: mean {pnl.mean()/2:+.4f} $/trade")
    return 0


if __name__ == '__main__':
    sys.exit(main())
