#!/usr/bin/env python3
"""Alpha4 risk optimisation: net expectancy with ruin cap (E002 analysis).

Method (all assumptions printed in output):
- Prior: Phoenix 419 trades (canonical_trades.csv) as R-multiples,
  R = pnl_dollars / L where L = mean Phoenix loss magnitude (numeraire).
- Likelihood: Alpha4 closed trades (alpha4_state.json), same numeraire.
- Posterior: mixture bootstrap, P(draw Phoenix)=419/(419+n4).
- Economics per trade at risk r: notional = r/0.015 (1.5% stop),
  round-trip fee = 0.001 x notional = 0.0667r; net = r*(R - 0.0667).
- Flow: empirical P(meta_prob) from runner log META-FILTER/META-PASS
  lines -> pass_rate(threshold); steady-state concurrent =
  min(cap, pass_rate_per_cycle * dwell_cycles); dwell = mean Phoenix
  duration_bars / 6 (10s polls vs 1m bars -> bars*6 polls).
- Horizon: 1 week (60480 cycles). Ruin cap: P(DD > 30%) <= 5%.
- Score: posterior median net $/week among triples passing the cap.

Usage: python scripts/alpha4_risk_opt.py [--sims N] [--seed S]
"""
import sys
import csv
import json
import re
import random
import numpy as np
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
STATE = BASE / 'dry_data' / 'alpha4_state.json'
PHOENIX = BASE / 'canonical_trades.csv'
LOG = BASE / 'dry_data' / 'alpha4_runner_stdout.log'

SEED = int(sys.argv[sys.argv.index('--seed') + 1]) if '--seed' in sys.argv else 7
SIMS = int(sys.argv[sys.argv.index('--sims') + 1]) if '--sims' in sys.argv else 2000
EQUITY0 = 10.0
RUIN_DD = 0.30
RUIN_CAP = 0.05
WEEK_CYCLES = 7 * 24 * 3600 / 10  # 10s polls


def load_phoenix():
    pnls, durs = [], []
    with open(PHOENIX, newline='') as fh:
        for row in csv.DictReader(fh):
            try:
                pnls.append(float(row['pnl_dollars']))
                durs.append(float(row.get('duration_bars') or 100.0))
            except (ValueError, TypeError):
                pass
    return pnls, durs


def load_alpha4():
    s = json.loads(STATE.read_text())
    ts = [t.get('pnl_dollars', 0.0) for t in s.get('trades', [])
          if isinstance(t, dict)]
    return ts


def load_probs():
    probs, passes = [], 0
    pat_f = re.compile(r'META-FILTER \S+: prob=([0-9.]+)')
    pat_p = re.compile(r'META-PASS \S+:')
    try:
        lines = LOG.read_text(errors='replace').splitlines()
    except FileNotFoundError:
        return [], 0
    for ln in lines:
        m = pat_f.search(ln)
        if m:
            probs.append(float(m.group(1)))
        elif pat_p.search(ln):
            passes += 1
    # PASS lines carry no prob; treat each as a draw above max observed
    probs = probs + [0.99] * passes
    return probs, passes


def pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return float('nan')
    i = min(len(xs) - 1, max(0, int(q * len(xs))))
    return xs[i]


def main():
    rng = random.Random(SEED)
    ph, durs = load_phoenix()
    a4 = load_alpha4()
    probs, n_pass = load_probs()
    losses = [-p for p in ph if p < 0]
    L = sum(losses) / len(losses)  # R numeraire
    R_ph = [p / L for p in ph]
    R_a4 = [p / L for p in a4]
    w_ph = len(R_ph) / (len(R_ph) + len(R_a4))
    dwell = (sum(durs) / len(durs)) * 6.0  # polls
    print(f"prior: Phoenix n={len(R_ph)} WR={sum(1 for p in ph if p>0)/len(ph):.3f} "
          f"L(numeraire)=${L:.4f} mean_dwell={dwell:.0f} polls")
    print(f"likelihood: Alpha4 n={len(R_a4)} "
          f"PnL={[round(p,4) for p in a4]}")
    print(f"flow: {len(probs)} prob obs ({n_pass} passes), "
          f"prior_weight={w_ph:.3f} (prior dominates: stated, not hidden)")
    print(f"fee: round-trip 0.10% x notional(r/0.015) = 0.0667r per trade")

    risks = [0.005, 0.01, 0.02, 0.05, 0.10, 0.20]
    caps = [5, 10, 20, 40]
    ths = [0.50, 0.52, 0.55, 0.59]
    rows = []
    for th in ths:
        pr = sum(1 for p in probs if p > th) / len(probs) if probs else 0.0
        conc = pr * dwell
        trades_week = pr * WEEK_CYCLES
        for cap in caps:
            conc_c = min(cap, conc)
            # closed trades/week limited by dwell turnover
            closed_week = min(trades_week, conc_c * WEEK_CYCLES / dwell) if dwell else 0.0
            for r in risks:
                fee = 0.0667 * r
                # posterior net/week distribution (vectorized over sims;
                # per-triple derived seeds keep triples independent).
                n_w = max(1, int(round(closed_week)))
                g = np.random.default_rng(SEED * 100003 + int(r * 1e6) + cap * 131 + int(th * 1000))
                Rp = np.array(R_ph)
                Ra = np.array(R_a4) if R_a4 else Rp
                take_ph = g.random((SIMS, n_w)) < w_ph
                Rm = np.where(take_ph,
                              Rp[g.integers(0, len(Rp), size=(SIMS, n_w))],
                              Ra[g.integers(0, len(Ra), size=(SIMS, n_w))])
                Net = r * Rm - fee
                Eq = EQUITY0 + np.cumsum(Net, axis=1)
                Peak = np.maximum.accumulate(np.concatenate(
                    [np.full((SIMS, 1), EQUITY0), Eq], axis=1), axis=1)[:, 1:]
                DD = np.where(Peak > 0, (Peak - Eq) / Peak, 0.0)
                maxdd = DD.max(axis=1)
                tots = Net.sum(axis=1)
                nets = tots.tolist()
                p_ruin = float((maxdd > RUIN_DD).mean())
                rows.append({
                    'risk': r, 'cap': cap, 'threshold': th,
                    'pass_rate': round(pr, 4),
                    'concurrent_ss': round(conc_c, 1),
                    'trades_week': round(closed_week, 1),
                    'net_p50': round(pct(nets, 0.50), 4),
                    'net_p05': round(pct(nets, 0.05), 4),
                    'net_p95': round(pct(nets, 0.95), 4),
                    'p_positive': round(sum(1 for v in nets if v > 0) / SIMS, 3),
                    'p_ruin': round(p_ruin, 4),
                    'passes_cap': bool(p_ruin <= RUIN_CAP),
                })
    ok = [x for x in rows if x['passes_cap']]
    ok.sort(key=lambda x: x['net_p50'], reverse=True)
    print(f"\nTRIPLES passing P(DD>30%)<={RUIN_CAP}: {len(ok)}/{len(rows)} "
          f"(sims={SIMS} seed={SEED})")
    print("risk | cap | th | pass% | conc | tr/wk | net_p50 | net_p05 | net_p95 | P(+) | P(ruin)")
    for x in ok[:12]:
        print(f"${x['risk']:<5} {x['cap']:<4} {x['threshold']:<5} {x['pass_rate']:<6} "
              f"{x['concurrent_ss']:<5} {x['trades_week']:<6} {x['net_p50']:+.4f} {x['net_p05']:+.4f} "
              f"{x['net_p95']:+.4f} {x['p_positive']:<5} {x['p_ruin']}")
    out = BASE / 'dry_data' / 'alpha4_risk_opt.json'
    out.write_text(json.dumps({'seed': SEED, 'sims': SIMS, 'numeraire_L': L,
                               'n_phoenix': len(R_ph), 'n_alpha4': len(R_a4),
                               'rows': rows}, indent=1))
    print(f"\nfull grid -> {out}")
    if ok:
        b = ok[0]
        print(f"\nBEST: risk=${b['risk']} cap={b['cap']} th={b['threshold']} "
              f"net_p50=${b['net_p50']}/wk P(ruin)={b['p_ruin']}")
    else:
        print("\nNO triple passes the ruin cap: justified HOLD.")


if __name__ == '__main__':
    main()
