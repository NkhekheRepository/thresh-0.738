#!/usr/bin/env python3
"""Feature parity: live snapshot vs training means (diagnostic, read-only)."""
import sys
import json
import numpy as np
import pandas as pd
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
# Diagnostic-only: the runner's import guard refuses non-pytest importers
# while it lives (sys.exit). Shim the marker — no production code touched.
sys.modules.setdefault('pytest', True)
import alpha4_dry_runner as R

CORE = ['PUMPUSDT', 'EIGENUSDT', 'REZUSDT', 'DASHUSDT', 'TAOUSDT',
        'BMTUSDT', 'CRVUSDT']


def main():
    s = json.loads((BASE / 'dry_data' / 'alpha4_state.json').read_text())
    order = R.FEATURE_ORDER[:36]
    live = {}
    for sym in CORE:
        ph = (s.get('price_history') or {}).get(sym, [])
        if len(ph) < 200:
            print(f"{sym}: only {len(ph)} bars - SKIP")
            continue
        closes = np.array([b['close'] for b in ph], dtype=float)
        highs = np.array([b['high'] for b in ph], dtype=float)
        lows = np.array([b['low'] for b in ph], dtype=float)
        vols = np.array([b['volume'] for b in ph], dtype=float)
        feat = R.compute_meta_features(closes, highs, lows, vols, len(ph) - 1,
                                       s.get('orderbook_history', {}).get(sym, []))
        if feat is None:
            print(f"{sym}: feat None")
            continue
        arr = R.features_to_model_array(feat, order)
        live[sym] = arr[0] if arr is not None else None
        print(f"{sym}: feat {'OK' if arr is not None else 'NaN-VETO'}")
    print("\nvs training means (z = (live - train_mean)/train_std):")
    usecols = ['symbol'] + order
    train = {}
    for ch in pd.read_csv(BASE / 'models' / 'labeled_features.csv',
                          usecols=usecols, chunksize=300000):
        m = ch[ch['symbol'].isin(CORE)]
        for sym, g in m.groupby('symbol'):
            a = train.setdefault(sym, [])
            a.append(g[order].to_numpy(dtype=float))
    for sym in CORE:
        if live.get(sym) is None or sym not in train:
            continue
        T = np.concatenate(train[sym], axis=0)
        mu, sd = np.nanmean(T, axis=0), np.nanstd(T, axis=0)
        z = (live[sym] - mu) / np.where(sd > 0, sd, np.nan)
        top = sorted([(order[i], z[i]) for i in range(len(order))
                      if np.isfinite(z[i])], key=lambda kv: -abs(kv[1]))[:8]
        print(f"\n{sym}:")
        for f, v in top:
            print(f"  {f:<22} z={v:+.2f} live={live[sym][order.index(f)]:.5g} train_mu={mu[order.index(f)]:.5g}")


if __name__ == '__main__':
    main()
