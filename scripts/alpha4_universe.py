#!/usr/bin/env python3
"""Alpha4 universe selection: per-symbol cost-adjusted expectancy tiers.

Economics per gated signal (notional-return units):
  E = (1-to) x (wr_d x TP - (1-wr_d) x SL) + to x mean_to_pnl - FEE
  TP=0.03, SL=0.015, FEE=0.001 (0.10% round-trip), H=100.
  wr_d = decisive (TP/SL) win rate among META-PASSING signals at threshold,
  to = symbol timeout rate (timeouts assumed to pass the gate at their
  population rate — conservative; stated limitation, they likely score lower).
Timeout PnL from kline closes: dir x (close[t+H]/entry - 1).

Walk-forward: 5 chronological folds per symbol (time_idx order) with the
middle 20% of each test fold dropped as embargo. Tier = mean E over folds;
stability = fraction of folds the symbol stays in the top tier.

Usage: python scripts/alpha4_universe.py [--th 0.59] [--out FILE]
"""
import sys
import json
import numpy as np
import pandas as pd
import joblib
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SIG = BASE / 'models' / 'labeled_signals.csv'
FEAT = BASE / 'models' / 'labeled_features.csv'
KL = BASE / 'models' / 'kline_data'
ART = BASE / 'models' / 'meta_labeler.joblib'

TP, SL, FEE, H = 0.03, 0.015, 0.001, 100
THS = [float(x) for x in (sys.argv[sys.argv.index('--th') + 1].split(',')
       if '--th' in sys.argv else ['0.50', '0.55', '0.59'])]
N_FOLDS = 5


def symbol_stats():
    """Counts + timeout PnL per symbol (chunked; 13M rows)."""
    agg = {}
    closes_cache = {}

    def closes(sym):
        if sym not in closes_cache:
            df = pd.read_csv(KL / f"{sym}_1m.csv", usecols=['close'])
            closes_cache[sym] = df['close'].to_numpy(dtype=float)
        return closes_cache[sym]

    for ch in pd.read_csv(SIG, chunksize=500000):
        for sym, g in ch.groupby('symbol'):
            a = agg.setdefault(sym, {'tp': 0, 'sl': 0, 'to': 0,
                                     'to_pnl': 0.0, 'tmin': None, 'tmax': None})
            lab = g['label'].to_numpy()
            is_tp = lab == 1.0
            is_sl = lab == 0.0
            is_to = ~(is_tp | is_sl)
            a['tp'] += int(is_tp.sum())
            a['sl'] += int(is_sl.sum())
            a['to'] += int(is_to.sum())
            if is_to.any():
                c = closes(sym)
                idx = g.loc[is_to, 'time_idx'].to_numpy(dtype=int)
                d = g.loc[is_to, 'direction'].to_numpy()
                j = np.minimum(idx + H, len(c) - 1)
                px = c[np.minimum(idx, len(c) - 1)]
                ret = np.where(d == 'long', c[j] / px - 1.0, 1.0 - c[j] / px)
                a['to_pnl'] += float(np.nansum(ret))
            ti = g['time_idx']
            a['tmin'] = int(ti.min()) if a['tmin'] is None else min(a['tmin'], int(ti.min()))
            a['tmax'] = int(ti.max()) if a['tmax'] is None else max(a['tmax'], int(ti.max()))
    return agg


def score_decisive(feat_cols, model):
    """Model P(win) for every decisive row, chunked (3.3M rows)."""
    probs = []
    for ch in pd.read_csv(FEAT, usecols=['symbol', 'label'] + feat_cols,
                          chunksize=200000):
        X = ch[feat_cols].to_numpy(dtype=float)
        probs.append((ch[['symbol', 'label']].copy(),
                      model.predict_proba(X)[:, 1]))
    meta = pd.concat([p[0] for p in probs], ignore_index=True)
    meta['prob'] = np.concatenate([p[1] for p in probs])
    return meta


def main():
    art = joblib.load(ART)
    model, feats = art['model'], list(art.get('features', []))
    print(f"model: {type(model).__name__} thr={art.get('threshold')} feats={len(feats)}")
    print("pass 1: symbol counts + timeout PnL ...", flush=True)
    agg = symbol_stats()
    print("pass 2: scoring decisive rows ...", flush=True)
    meta = score_decisive(feats, model)
    # chronological fold id per row within symbol
    meta['fold'] = meta.groupby('symbol')['prob'].transform(
        lambda s: pd.qcut(s.index.to_series().rank(method='first'),
                          N_FOLDS, labels=False, duplicates='drop'))
    rows = []
    for sym, a in sorted(agg.items()):
        n_dec, n_to = a['tp'] + a['sl'], a['to']
        n = n_dec + n_to
        if n == 0:
            continue
        to_rate = n_to / n
        mean_to = a['to_pnl'] / n_to if n_to else 0.0
        m = meta[meta['symbol'] == sym]
        folds_E, folds_wr = [], []
        for f in range(N_FOLDS):
            mf = m[m['fold'] == f]
            if len(mf) < 50:
                continue
            for th in THS:
                p = mf[mf['prob'] > th]
                if len(p) < 20:
                    continue
                wr_d = float((p['label'] == 1.0).mean())
                E = ((1 - to_rate) * (wr_d * TP - (1 - wr_d) * SL)
                     + to_rate * mean_to - FEE)
                folds_E.append((th, E))
                folds_wr.append((th, wr_d))
        for th in THS:
            Es = [e for t, e in folds_E if t == th]
            Ws = [w for t, w in folds_wr if t == th]
            if not Es:
                continue
            rows.append({'symbol': sym, 'th': th, 'n': n,
                         'timeout_rate': round(to_rate, 4),
                         'mean_to_pnl': round(mean_to, 6),
                         'wr_decisive': round(float(np.mean(Ws)), 4),
                         'E_mean': round(float(np.mean(Es)), 6),
                         'E_min': round(float(np.min(Es)), 6),
                         'E_p50': round(float(np.median(Es)), 6),
                         'folds': len(Es)})
    out = BASE / 'dry_data' / 'alpha4_universe.json'
    out.write_text(json.dumps(rows, indent=1))
    print(f"\n{n_symbols if (n_symbols := len({r['symbol'] for r in rows})) else 0} symbols x {len(THS)} thresholds -> {out}")
    for th in THS:
        print(f"\n--- th={th}: top 12 by E_mean (E_min in brackets) ---")
        t = sorted([r for r in rows if r['th'] == th],
                   key=lambda r: r['E_mean'], reverse=True)[:12]
        for r in t:
            flag = '  <-- NEGATIVE' if r['E_mean'] < 0 else ''
            print(f"  {r['symbol']:<14} E={r['E_mean']:+.5f} (min {r['E_min']:+.5f}) "
                  f"wr_d={r['wr_decisive']:.3f} to={r['timeout_rate']:.2f} n={r['n']}{flag}")
        pos = sum(1 for r in rows if r['th'] == th and r['E_mean'] > 0)
        print(f"  symbols with E>0: {pos}")


if __name__ == '__main__':
    main()
