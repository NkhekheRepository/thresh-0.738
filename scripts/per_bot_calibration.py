#!/usr/bin/env python3
"""Per-bot probability calibration (CALIB-E001).

Problem: 8 bots share one RF artifact (identical weights/features/universe),
so raw P(win) is identical fleet-wide; only tune thresholds differ.
Fix: fit a per-bot Platt map (logistic on raw prob -> empirical win rate)
on each bot's OWN closed paper trades. Shared signal, independent gates.

Labels: dry_data/*_trades.csv (+ archived db_reset_* ledgers),
win = exact net-of-fee pnl_pct > 0 (never the rounded 2-dp pnl_dollar; see
_label_win). Time-split holdout (last 25% by exit time);
model picked by Brier score. Thin bots (n<300) still fit (2 params) but
are flagged; bots with no trades (alpha1) get the pooled map.

Outputs: models/calibration_<bot>.json
Runner hook: apply_calibration(bot_id, prob) — missing map -> identity.

Usage:
    python3 scripts/per_bot_calibration.py            # fit all from trades
    python3 scripts/per_bot_calibration.py --check   # report only
"""
import sys
import csv
import json
import glob
from pathlib import Path
from datetime import datetime, timezone

SYS_ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = SYS_ROOT / 'models'
DATA_DIR = SYS_ROOT / 'dry_data'

BOTS = ['alpha1', 'alpha2', 'alpha3', 'alpha4', 'alpha5', 'alpha6',
        'alpha7', 'alpha8', 'alphax']
MIN_N = 300  # below this the fit is flagged thin (still written)
FIT_WINDOW = 300     # CALIB-E003: fit on recent fills only (pre-fix fills roll out)
MIN_AUC = 0.55       # CALIB-E003: refuse squash-fits (see per_bot_calibration_live)
# CALIB-E004 (2026-10-02): refuse SQUASH maps whose output range cannot reach a gate.
# The AUC and Brier guards are both structurally blind to this failure: a monotone
# squash preserves ranking exactly (so AUC is unchanged and passes), and pulling
# every prob toward the base rate genuinely IMPROVES Brier when the model is weak.
# Both real incidents slipped through them:
#   alpha5 2026-09-30 a=0.2437 b=-0.5274 -> ceiling 0.4295 vs gate 0.61
#   alpha5 2026-10-02 a=0.3607 b=-0.6242 -> ceiling 0.4345 vs gate 0.68
# In both cases the bot could not open a single trade. A calibration map must still
# be able to express a high-confidence outcome, so require the map's value at
# raw=1.0 to clear this ceiling (identity maps reach 1.0 by definition).
MIN_MAP_CEILING = 0.75       # floor when the bot's gate cannot be read
GATE_HEADROOM = 0.05         # map ceiling must clear the bot's gate by this much


def _bot_gate(bot, default=MIN_MAP_CEILING):
    """This bot's live entry threshold, so the range guard can be gate-aware.

    A blanket ceiling is wrong in both directions: a degenerate squash ceilings
    ~0.43 (must reject), but a legitimately conservative calibration can ceiling
    at 0.85 without being broken (must accept). The real failure is a map that
    cannot REACH ITS OWN GATE, so compare against the gate.
    """
    try:
        cfg = json.loads((DATA_DIR / f'{bot}_tune.json').read_text())
        g = float(cfg.get('threshold'))
        if 0.0 < g < 1.0:
            return g
    except Exception:
        pass
    return default

_cache = {}


def _auc(scores, labels):
    """Mann-Whitney AUC, no dependencies. None when degenerate."""
    pos = sorted(s for s, l in zip(scores, labels) if l == 1)
    neg = sorted(s for s, l in zip(scores, labels) if l == 0)
    n1, n0 = len(pos), len(neg)
    if not n1 or not n0:
        return None
    allv = sorted([(s, 1) for s in pos] + [(s, 0) for s in neg])
    rs, i, n = 0.0, 0, len(allv)
    while i < n:
        j = i
        while j < n and allv[j][0] == allv[i][0]:
            j += 1
        rs += ((i + 1 + j) / 2.0) * sum(1 for k in range(i, j) if allv[k][1] == 1)
        i = j
    return (rs - n1 * (n1 + 1) / 2.0) / (n1 * n0)


def _label_win(row):
    """Exact net-of-fee win label (2026-12-16 audit fix).

    pnl_dollar used to be logged at 2dp, so 195 TP wins in alpha5's gate band
    rounded to 0.00 and were labelled losses, biasing any Platt fit low.
    pnl_pct is the exact post-fee relative result: prefer it, then the exit
    reason, and only fall back to the dollars column when neither is present.
    """
    pct = row.get('pnl_pct')
    if pct not in (None, ''):
        try:
            return 1 if float(pct) > 0 else 0
        except (TypeError, ValueError):
            pass
    if (row.get('reason') or '').strip().upper() == 'TP':
        return 1
    try:
        return 1 if float(row.get('pnl_dollar') or 0) > 0 else 0
    except (TypeError, ValueError):
        return 0


def _load_bot_trades(bot):
    """(probs, wins, times) from archived + live trade ledgers."""
    probs, wins, times = [], [], []
    for pat in (f'db_reset_*/{bot}_trades.csv', f'{bot}_trades.csv'):
        for fp in sorted(glob.glob(str(DATA_DIR / pat))):
            try:
                with open(fp, newline='', encoding='utf-8-sig') as fh:
                    for r in csv.DictReader(fh):
                        try:
                            p = float(r.get('probability') or '')
                            w = _label_win(r)
                        except (TypeError, ValueError):
                            continue
                        if 0.0 < p < 1.0:
                            probs.append(p)
                            wins.append(w)
                            times.append(r.get('time') or r.get('exit_time') or '')
            except OSError:
                continue
    order = sorted(range(len(times)), key=lambda i: times[i])
    return [probs[i] for i in order], [wins[i] for i in order]


def _brier(ps, ys):
    n = len(ps)
    return sum((p - y) ** 2 for p, y in zip(ps, ys)) / n if n else 1.0


def _fit_platt(ps, ys):
    """Logistic fit via sklearn; fallback to identity on failure."""
    try:
        from sklearn.linear_model import LogisticRegression
        import numpy as np
        X = np.array(ps).reshape(-1, 1)
        clf = LogisticRegression(C=1.0).fit(X, ys)
        return float(clf.coef_[0][0]), float(clf.intercept_[0])
    except Exception:
        return None


def _platt(p, a, b):
    import math
    try:
        v = 1.0 / (1.0 + math.exp(-(a * p + b)))
    except OverflowError:
        v = 0.0 if a * p + b < 0 else 1.0
    return min(0.99, max(0.01, v))


def fit_bot(bot, probs, wins, thin_ok=True):
    """Fit + time-split validate. Returns calibration payload dict."""
    # CALIB-E003: recent fills only; refuse squash-fits and non-improving maps.
    probs, wins = probs[-FIT_WINDOW:], wins[-FIT_WINDOW:]
    n = len(probs)
    payload = {'bot': bot, 'n': n, 'method': 'identity', 'fitted_ts': None,
               'brier_raw': None, 'brier_cal': None, 'thin': n < MIN_N}
    if n < 20:
        return payload  # too thin even for Platt: identity + pooled at apply time
    _a = _auc(probs, wins)
    if _a is None or _a < MIN_AUC:
        payload['thin'] = True
        payload['note'] = f'raw AUC {_a} < {MIN_AUC}: identity kept (squash refused)'
        return payload
    cut = int(n * 0.75)
    res = _fit_platt(probs[:cut], wins[:cut])
    if res is None:
        return payload
    a, b = res
    hold_p, hold_y = probs[cut:], wins[cut:]
    cal = [_platt(p, a, b) for p in hold_p]
    _br = round(_brier(hold_p, hold_y), 5)
    _bc = round(_brier(cal, hold_y), 5)
    if not _bc < _br:
        payload['note'] = f'brier {_bc} !< raw {_br}: identity kept'
        return payload
    # CALIB-E004: range guard. AUC + Brier cannot detect an output-range collapse
    # (see MIN_MAP_CEILING note). Reject a map that cannot express a high-confidence
    # outcome, which would silently freeze this bot's gate out of reach.
    _ceil = _platt(1.0, a, b)
    _gate = _bot_gate(bot)
    if _ceil < _gate + GATE_HEADROOM:
        payload['thin'] = True
        payload['note'] = (f'ceiling {_ceil:.4f} at raw=1.0 < gate {_gate:.2f}+{GATE_HEADROOM:.2f}: '
                           f'identity kept (squash map refused, CALIB-E004)')
        return payload
    payload.update({'method': 'platt', 'a': a, 'b': b,
                    'brier_raw': _br, 'brier_cal': _bc,
                    'fitted_ts': datetime.now(timezone.utc).isoformat(),
                    'map_ceiling': round(_ceil, 4),
                    'min_prob': round(min(probs), 4), 'max_prob': round(max(probs), 4)})
    return payload


def fit_all(write=True):
    """Fit every bot; alpha1 (no trades) inherits the pooled map."""
    per_bot = {}
    pool_p, pool_y = [], []
    for bot in BOTS:
        if bot == 'alpha1':
            continue
        probs, wins = _load_bot_trades(bot)
        per_bot[bot] = fit_bot(bot, probs, wins)
        if per_bot[bot]['method'] == 'platt':
            # pooled from fitted bots' raw data for alpha1 fallback
            pool_p.extend(probs)
            pool_y.extend(wins)
    pooled = fit_bot('pooled', pool_p, pool_y)
    per_bot['alpha1'] = dict(pooled, bot='alpha1', method='pooled',
                             fallback_of='pooled')
    if write:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        for bot, payload in per_bot.items():
            fp = MODELS_DIR / f'calibration_{bot}.json'
            with open(fp, 'w') as fh:
                json.dump(payload, fh, indent=2)
    return per_bot


def load_map(bot):
    """Cached map payload; {} when absent (caller falls back to identity)."""
    if bot in _cache:
        return _cache[bot]
    payload = {}
    try:
        with open(MODELS_DIR / f'calibration_{bot}.json') as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        payload = {}
    _cache[bot] = payload
    if payload.get('method') in ('platt', 'pooled'):
        print(f"  calibration ({bot}): {payload['method']} "
              f"n={payload.get('n')} brier={payload.get('brier_cal')}")
    return payload


def apply_calibration(bot, prob):
    """Map raw RF prob -> bot-calibrated P(win). Identity when no usable map."""
    try:
        m = load_map(bot)
        if m.get('method') in ('platt', 'pooled'):
            return _platt(float(prob), float(m['a']), float(m['b']))
    except (TypeError, ValueError, KeyError):
        pass
    return float(prob)


def report():
    lines = []
    for bot in BOTS:
        probs, wins = _load_bot_trades(bot)
        n = len(probs)
        wr = sum(wins) / n if n else 0.0
        lines.append(f"{bot:8} n={n:5} wr={wr:.3f}")
    return "\n".join(lines)


if __name__ == '__main__':
    if '--check' in sys.argv:
        print(report())
    else:
        for bot, p in fit_all(write=True).items():
            print(f"{bot:8} {p['method']:8} n={p['n']:5} "
                  f"brier {p['brier_raw']} -> {p['brier_cal']}"
                  f"{' THIN' if p.get('thin') else ''}")
