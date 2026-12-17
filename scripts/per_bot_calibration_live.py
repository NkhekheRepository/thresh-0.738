#!/usr/bin/env python3
"""Per-bot calibration, fitted on each bot's OWN closed trades (CALIB-E002).

The fleet shares one RF artifact, so identical inputs gave identical gates.
This restores genuine per-bot independence: every bot maps the shared score
through a Platt curve fitted on *its own* realised outcomes, so each gate ends
up reading that bot's own win probability.

Scale safety: the runners log the probability they acted on. If a map is
already active, the logged values are calibrated — refitting on them would
compound the transform. Each map records prob_scale and the fitter refuses to
refit on calibrated data until the model changes.

Runs as a sidecar loop or one-shot:
    python3 scripts/per_bot_calibration_live.py            # fit what is ready
    python3 scripts/per_bot_calibration_live.py --loop     # every 15 min
    python3 scripts/per_bot_calibration_live.py --status
"""
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'dry_data'
MODELS = ROOT / 'models'

# SRE 2026-10-15: single-instance guard for --loop. The 2026-10-15 11:21
# incident had two loops racing writes to calibration_*.json (stacked heal
# passes raced the launcher's Running() check). Mirrors the alpha4 Bybit
# mirror lock pattern (pid + mtime staleness).
LOCK_FILE = DATA / 'per_bot_calibration_live.lock'
LOCK_STALE_SEC = 1800


def _lock_holder():
    """Return the pid of a live holder, else None."""
    try:
        if not LOCK_FILE.exists():
            return None
        parts = LOCK_FILE.read_text(encoding='utf-8').split()
        pid = int(parts[0]) if parts else 0
        if not pid or pid == os.getpid():
            return None
        if time.time() - LOCK_FILE.stat().st_mtime > LOCK_STALE_SEC:
            return None
        os.kill(pid, 0)
        return pid
    except Exception:
        return None
# Active fleet only (operator directives 2026-10-05 / 2026-10-06).
# Calibrating a disabled bot wastes a fit and writes a map nothing will ever read.
BOTS = ['alpha1', 'alpha2', 'alpha3', 'alpha4', 'alpha5', 'alpha7', 'alpha9']
MIN_N = 200          # below this a 2-parameter fit is noise
HOLDOUT_FRAC = 0.30
FIT_WINDOW = 300     # fit on the most recent fills only, so pre-fix fills
                     # roll out instead of polluting every future refit
MIN_AUC = 0.55       # CALIB-E003: refuse fits when raw probs don't rank.
                     # A Platt fit on non-discriminating scores just learns the
                     # base rate (the 2026-09-27 squash: every prob -> ~0.40),
                     # freezing the gates shut. Identity is safer.
# CALIB-E004 (2026-10-02): range guard. AUC and Brier cannot detect an
# output-range collapse, so add a gate-aware ceiling test (see fit()).
GATE_HEADROOM = 0.05
MIN_MAP_CEILING = 0.75   # floor when a bot's gate cannot be read


def _bot_gate(bot, default=MIN_MAP_CEILING):
    """This bot's live entry threshold, read from its tune file.

    A blanket ceiling is wrong in both directions: a degenerate squash ceilings
    ~0.43 (must reject) but a legitimately conservative calibration can ceiling
    at 0.85 without being broken (must accept). The real failure is a map that
    cannot REACH ITS OWN GATE, so compare against the gate.
    """
    try:
        cfg = json.loads((DATA / f'{bot}_tune.json').read_text())
        g = float(cfg.get('threshold'))
        if 0.0 < g < 1.0:
            return g
    except Exception:
        pass
    return default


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

    pnl_dollar is logged at 2dp on older rows, so small TP wins rounded to
    0.00 and were labelled losses. Prefer exact net pnl_pct, then reason.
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


def load_trades(bot):
    import csv
    p = DATA / f'{bot}_trades.csv'
    if not p.exists():
        return [], []
    probs, wins = [], []
    with open(p, newline='', encoding='utf-8-sig') as fh:
        for r in csv.DictReader(fh):
            try:
                pr = float(r.get('probability') or '')
            except (TypeError, ValueError):
                continue
            if 0.0 < pr < 1.0:
                probs.append(pr)
                wins.append(_label_win(r))
    return probs, wins


def current_map(bot):
    f = MODELS / f'calibration_{bot}.json'
    if f.exists():
        try:
            return json.loads(f.read_text())
        except Exception:
            return {}
    return {}


def fit(bot):
    probs, wins = load_trades(bot)
    # CALIB-E003: fit on recent fills only (pre-fix fills roll out).
    probs, wins = probs[-FIT_WINDOW:], wins[-FIT_WINDOW:]
    n = len(probs)
    m = current_map(bot)
    if m.get('method') in ('platt', 'pooled'):
        return ('active', f"{bot}: map already active (prob_scale="
                         f"{m.get('prob_scale', 'unknown')}) — not refitting")
    if n < MIN_N:
        return ('waiting', f'{bot}: {n}/{MIN_N} trades')
    # CALIB-E003: refuse squash-fits. If raw scores don't rank winners above
    # losers, Platt just learns the base rate and freezes the gates shut.
    _auc_all = _auc(probs, wins)
    if _auc_all is None or _auc_all < MIN_AUC:
        return ('waiting', f'{bot}: raw AUC {_auc_all} < {MIN_AUC} — keeping identity')
    try:
        from sklearn.linear_model import LogisticRegression
        import numpy as np
        cut = int(n * (1 - HOLDOUT_FRAC))
        Xtr = np.array(probs[:cut]).reshape(-1, 1)
        ytr = wins[:cut]
        if len(set(ytr)) < 2:
            return ('waiting', f'{bot}: no class diversity yet')
        clf = LogisticRegression(C=1.0).fit(Xtr, ytr)
        a, b = float(clf.coef_[0][0]), float(clf.intercept_[0])

        def cal(p):
            return min(0.99, max(0.01, 1.0 / (1.0 + math.exp(-(a * p + b)))))

        ho_p = [cal(p) for p in probs[cut:]]
        ho_y = wins[cut:]
        if not ho_y:
            return ('waiting', f'{bot}: no holdout')
        brier = sum((p - y) ** 2 for p, y in zip(ho_p, ho_y)) / len(ho_y)
        raw_b = sum((p - y) ** 2 for p, y in zip(probs[cut:], ho_y)) / len(ho_y)
        # CALIB-E003: only install a map that strictly improves holdout Brier.
        # A map that doesn't beat raw is pure risk (it can only squash).
        if not brier < raw_b:
            return ('waiting', f'{bot}: brier {brier:.4f} !< raw {raw_b:.4f} — keeping identity')
        # CALIB-E004 (2026-10-02): range guard. AUC and Brier are BOTH structurally
        # blind to output-range collapse: a monotone squash preserves ranking exactly
        # (AUC unchanged) and genuinely IMPROVES Brier when the model is weak, so
        # both guards above happily install a map that cannot reach the bot's gate.
        # Three real incidents froze alpha5 shut this way:
        #   2026-09-30 a=0.2437 b=-0.5274 -> ceiling 0.4295 vs gate 0.61
        #   2026-10-02 a=0.3607 b=-0.6242 -> ceiling 0.4345 vs gate 0.68
        #   2026-10-02 a=0.2924 b=-0.5593 -> ceiling 0.4337 vs gate 0.68
        # In each case zero trades for hours. Refuse any map whose ceiling cannot
        # clear this bot's own gate by GATE_HEADROOM.
        _ceil = cal(1.0)
        _gate = _bot_gate(bot)
        if _ceil < _gate + GATE_HEADROOM:
            return ('waiting', f'{bot}: ceiling {_ceil:.4f} at raw=1.0 < gate '
                               f'{_gate:.2f}+{GATE_HEADROOM:.2f} — squash map refused '
                               f'(CALIB-E004), keeping identity')
        payload = {
            'bot': bot, 'method': 'platt', 'a': a, 'b': b, 'n': n,
            'prob_scale': 'raw',          # logged probs are RAW model scores
            'holdout_n': len(ho_y),
            'brier_raw': round(raw_b, 5), 'brier_cal': round(brier, 5),
            'map_ceiling': round(_ceil, 4),
            'bot_gate': round(_gate, 3),
            'fitted_ts': datetime.now(timezone.utc).isoformat(),
            'note': 'CALIB-E002 per-bot Platt on this bot\'s own closed trades',
        }
        (MODELS / f'calibration_{bot}.json').write_text(json.dumps(payload, indent=2))
        return ('fitted', f"{bot}: n={n} brier {raw_b:.4f} -> {brier:.4f}")
    except Exception as e:
        return ('error', f'{bot}: {e}')


def main():
    if '--status' in sys.argv:
        for b in BOTS:
            m = current_map(b)
            n = len(load_trades(b)[0])
            print(f"{b:8} trades={n:5} method={m.get('method', 'identity'):8} "
                  f"scale={m.get('prob_scale', '-')}")
        return
    if '--loop' not in sys.argv:
        for b in BOTS:
            state, msg = fit(b)
            print(f'[{state:7}] {msg}', flush=True)
        return
    holder = _lock_holder()
    if holder:
        print(f'{datetime.now().isoformat()} another calibration loop is alive '
              f'(pid={holder}); exiting', flush=True)
        return
    try:
        LOCK_FILE.write_text(f'{os.getpid()} {int(time.time())}', encoding='utf-8')
    except Exception:
        pass
    try:
        while True:
            for b in BOTS:
                state, msg = fit(b)
                print(f'{datetime.now().isoformat()} [{state:7}] {msg}', flush=True)
            try:
                LOCK_FILE.write_text(f'{os.getpid()} {int(time.time())}', encoding='utf-8')
            except Exception:
                pass
            time.sleep(900)
    finally:
        try:
            parts = LOCK_FILE.read_text(encoding='utf-8').split()
            if parts and int(parts[0]) == os.getpid():
                LOCK_FILE.unlink()
        except Exception:
            pass


if __name__ == '__main__':
    main()
