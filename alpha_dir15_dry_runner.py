#!/usr/bin/env python3
"""ALPHA DIR15 - standalone PAPER book for the 15m / 3h-hold / top-1% gate.

Frozen protocol (see models/meta_labeler_15m.joblib):
  timeframe 15m, hold 12 bars (3h), long-only, entry at bar close when
  p >= threshold (99th pct of train), exit at close 12 bars later.
  Cost charged 0.10% round-trip per trade.

Self-contained: no fleet coupling, no live orders, own state/trades files.
Restart-safe: open positions are keyed by entry bar timestamp, so a restart
mid-hold resumes rather than double-entering.
"""
import os, sys, json, csv, time, traceback
import datetime as dt
import numpy as np
import pandas as pd
import joblib
import requests

ROOT = 'C:/Users/Nkhekhe/alpha_system'
sys.path.insert(0, os.path.join(ROOT, 'scripts'))
import meta_features as MF
try:
    # Same shared rule-based classifier the rest of the fleet reports with.
    # Display only: scripts/regime.py gates reporting, never entries.
    from regime import classify as _classify_regime
except Exception:
    _classify_regime = None

ART_PATH = os.environ.get('DIR15_LABELER_PATH', os.path.join(ROOT, 'models', 'meta_labeler_15m.joblib'))
DRY = os.path.join(ROOT, 'dry_data')
STATE_P = os.path.join(DRY, 'alpha_dir15_state.json')
TRADES_P = os.path.join(DRY, 'alpha_dir15_trades.csv')
LOG_P = os.path.join(DRY, 'alpha_dir15_runner.log')
HEART_P = os.path.join(DRY, 'alpha_dir15_heartbeat.json')
EQUITY_P = os.path.join(DRY, 'alpha_dir15_equity.csv')

BASE = 'https://fapi.binance.com/fapi/v1/klines'
TF = 15                        # minutes per bar
HOLD = 12                      # bars (3h)
COST = 0.0010                  # round-trip
STAKE = 20.0                   # notional per trade (base $20 book)
MAX_OPEN = 6                   # concurrency cap
BAR_MS = TF * 60 * 1000


def log(msg):
    line = '%s %s' % (dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), msg)
    print(line, flush=True)
    try:
        with open(LOG_P, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def load_state():
    if os.path.exists(STATE_P):
        try:
            return json.load(open(STATE_P))
        except Exception:
            pass
    return {'equity': STAKE, 'start_equity': STAKE, 'peak_equity': STAKE,
            'last_bar_ms': 0, 'open_positions': {}, 'closed_trades': 0,
            'wins': 0, 'losses': 0, 'gross_pnl': 0.0}


def save_state(s):
    # Dashboard compat aliases (backend FILE_MAP readers expect these keys).
    s['start_capital'] = s.get('start_equity') or s.get('equity')
    s['total_trades'] = s.get('closed_trades') or 0
    s['total_wins'] = s.get('wins') or 0
    s['last_update'] = dt.datetime.now(dt.timezone.utc).isoformat()
    tmp = STATE_P + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(s, f, indent=1, default=str)
    os.replace(tmp, STATE_P)


def append_trade(rec):
    new = not os.path.exists(TRADES_P)
    with open(TRADES_P, 'a', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=list(rec.keys()))
        if new:
            w.writeheader()
        w.writerow(rec)


def log_equity(state):
    """Append one equity row to the NAV-curve ledger (dry_data/alpha_dir15_equity.csv).

    Backend reads this file via GET /history -> equity_curve (fed into
    /performance NAV and /fleet combined NAV). It was never written by this book,
    so the curve stayed empty and the dashboard reported 'NAV curve unavailable -
    equity history accumulating'. One row per closed bar, same schema as the live
    dry runners' equity log.
    """
    new = not os.path.exists(EQUITY_P)
    with open(EQUITY_P, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(['time', 'equity', 'effective_equity', 'trades', 'wr', 'cooldown'])
        eq = float(state.get('equity') or 0.0)
        eff = float(state.get('effective_equity') or eq)
        tr = int(state.get('total_trades') or state.get('closed_trades') or 0)
        wr = 100.0 * float(state.get('total_wins') or state.get('wins') or 0) / tr if tr else 0.0
        w.writerow([dt.datetime.utcnow().isoformat(), f'{eq:.2f}', f'{eff:.2f}', tr, f'{wr:.1f}', 0])


def klines(sess, sym, end_ms, limit=300):
    for _ in range(4):
        try:
            r = sess.get(BASE, params={'symbol': sym, 'interval': '%dm' % TF,
                                       'endTime': end_ms, 'limit': limit}, timeout=20)
            if r.status_code == 200:
                d = r.json()
                if isinstance(d, list) and len(d) > 60:
                    return d
            time.sleep(1.5)
        except Exception:
            time.sleep(1.5)
    return None


def features_last(rows):
    c = np.array([float(x[4]) for x in rows], dtype=np.float64)
    h = np.array([float(x[2]) for x in rows], dtype=np.float64)
    lo = np.array([float(x[3]) for x in rows], dtype=np.float64)
    v = np.array([float(x[5]) for x in rows], dtype=np.float64)
    return MF.compute_features_at_index(c, h, lo, v, len(c) - 1)


def _regime_label(sess, bar_close):
    """Fleet-wide regime label from BTC 15m closes (reporting only).

    Without this the state has no 'regime' key and the dashboard renders
    'regime UNKNOWN'. Computed once per closed bar (one request / 15 min).
    Never affects entries or exits.
    """
    try:
        if _classify_regime is None:
            return 'UNKNOWN', 0.0
        rows = klines(sess, 'BTCUSDT', bar_close - 1, limit=200)
        if not rows:
            return 'UNKNOWN', 0.0
        return _classify_regime([float(r[4]) for r in rows])
    except Exception:
        return 'UNKNOWN', 0.0


def main():
    art = joblib.load(ART_PATH)
    model = art['model']
    feats = art['features']
    thr = float(art['threshold'])
    universe = art['universe']
    log('[dir15] artifact loaded thr=%.4f tf=%s hold=%d symbols=%d trained=%s'
        % (thr, art.get('timeframe'), art.get('horizon_bars', HOLD), len(universe), art.get('trained_on')))

    st = load_state()
    sess = requests.Session()
    log('[dir15] start equity=%.2f open=%d' % (st['equity'], len(st['open_positions'])))

    # Populate the regime immediately instead of waiting for the first bar close.
    st['regime'], st['regime_confidence'] = _regime_label(
        sess, (int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000) // BAR_MS) * BAR_MS)
    save_state(st)
    log('[dir15] regime=%s conf=%.2f' % (st['regime'], st['regime_confidence']))

    last_beat = 0.0
    while True:
        try:
            now = dt.datetime.now(dt.timezone.utc)
            now_ms = int(now.timestamp() * 1000)
            bar_close = (now_ms // BAR_MS) * BAR_MS          # last closed bar boundary
            if bar_close > int(st.get('last_bar_ms') or 0):
                st = cycle(sess, model, feats, thr, universe, st, bar_close, now)
                st['regime'], st['regime_confidence'] = _regime_label(sess, bar_close)
                save_state(st)
                log_equity(st)
                json.dump({'ts': now.isoformat(), 'last_bar_ms': bar_close,
                           'equity': st['equity'], 'open': len(st['open_positions'])},
                          open(HEART_P, 'w'))
                last_beat = time.time()
            elif time.time() - last_beat >= 30:
                # Liveness between bars: the dashboard flags a state file older than
                # 600 s as "stale feed", but bars close every 900 s. Rewrite state +
                # heartbeat on the poll loop; positions/equity are untouched.
                save_state(st)
                json.dump({'ts': now.isoformat(),
                           'last_bar_ms': int(st.get('last_bar_ms') or 0),
                           'equity': st['equity'], 'open': len(st['open_positions'])},
                          open(HEART_P, 'w'))
                last_beat = time.time()
        except Exception:
            log('[dir15] CYCLE ERROR\n' + traceback.format_exc())
        time.sleep(20)


def cycle(sess, model, feats, thr, universe, st, bar_close, now):
    """Resolve exits for the bar that just closed, then look for new entries."""
    pos = st['open_positions']
    px, probs = {}, {}

    for sym in universe:
        rows = klines(sess, sym, bar_close - 1)
        if rows is None:
            continue
        px[sym] = float(rows[-1][4])
        if sym in pos:
            continue
        f = features_last(rows)
        if f is None:
            continue
        X = np.array([[f.get(k, np.nan) for k in feats]], dtype=np.float32)
        probs[sym] = float(model.predict_proba(X)[0, 1])

    # ---- exits (12 bars elapsed) ----
    for sym in list(pos.keys()):
        p = pos[sym]
        held = (bar_close - int(p['entry_ts'])) // BAR_MS
        if held < HOLD:
            continue
        if sym not in px:
            continue
        entry, exit_px = float(p['entry_px']), px[sym]
        gross = (exit_px / entry - 1.0)
        net = gross - COST
        pnl = STAKE * net
        st['equity'] = round(float(st['equity']) + pnl, 8)
        st['peak_equity'] = max(float(st['peak_equity']), st['equity'])
        st['closed_trades'] += 1
        st['wins' if net > 0 else 'losses'] += 1
        st['gross_pnl'] = round(float(st['gross_pnl']) + pnl, 8)
        append_trade({'ts_open': dt.datetime.fromtimestamp(p['entry_ts'] / 1000, dt.timezone.utc).isoformat(),
                      'ts_close': dt.datetime.fromtimestamp(bar_close / 1000, dt.timezone.utc).isoformat(),
                      'symbol': sym, 'entry_px': entry, 'exit_px': exit_px, 'bars': held,
                      'gross_pct': round(gross * 100, 5), 'net_pct': round(net * 100, 5),
                      'pnl_usd': round(pnl, 5), 'prob': p.get('prob'), 'equity_after': st['equity']})
        del pos[sym]
        log('[dir15] EXIT  %-14s %+.4f%% (%+.4f USD) bars=%d eq=%.4f'
            % (sym, net * 100, pnl, held, st['equity']))

    # ---- entries (gate) ----
    cands = sorted(((v, s) for s, v in probs.items() if v >= thr), reverse=True)
    for p_hat, sym in cands:
        if len(pos) >= MAX_OPEN:
            break
        if sym in pos or sym not in px:
            continue
        pos[sym] = {'entry_ts': bar_close, 'entry_px': px[sym], 'prob': round(p_hat, 5)}
        log('[dir15] ENTRY %-14s p=%.4f px=%.8f equity=%.4f open=%d'
            % (sym, p_hat, px[sym], st['equity'], len(pos)))

    st['last_bar_ms'] = bar_close
    st['last_prob_max'] = round(max(probs.values()), 5) if probs else None
    st['last_update'] = now.isoformat()
    return st


if __name__ == '__main__':
    main()
