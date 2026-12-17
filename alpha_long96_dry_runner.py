#!/usr/bin/env python3
"""ALPHA LONG96 - standalone PAPER book for the 15m / 24h-hold / probability-threshold rule.

Why this book exists (see EDGE_FALSIFICATION_LEDGER.md, F10):
  The 3h horizon is dead: gross ~6.65 bps against a 10 bps fee, no edge. Holding the SAME
  frozen artifact for 96 bars (24h) lifts the volatility-matched excess to ~+0.49% per trade,
  which is ~5x the fee. Replicated on two independently trained artifacts.

Protocol (frozen, no retraining):
  timeframe 15m, hold 96 bars (24h), long-only, cost 0.10% round-trip.
  Entry: at bar close, for symbols whose p >= ENTRY_P. Candidates ranked by p descending;
  free slots filled highest-p first. This is CAUSAL: every candidate is scored on the same
  closed bar, so no within-day hindsight is used.
  Exit: at the close of the bar 96 bars after entry.

Honest caveats, which is why this is paper not live:
  - The blind edge is CONCENTRATED: 5 of 24 months carry most of it; dropping the best 5
    months takes it to zero. It is an event-driven edge, not a steady one.
  - 2 years of data cannot prove it (CIs span zero at 24h). This runner forward-collects
    the evidence that the backtest cannot supply.

Self-contained: no fleet coupling, no live orders, own state/trades/heartbeat files.
Restart-safe: open positions are keyed by entry bar timestamp.
"""
import os, sys, json, csv, time, traceback
import datetime as dt
import numpy as np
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

TAG = 'long96'
ART_PATH = os.environ.get('LONG96_LABELER_PATH', os.path.join(ROOT, 'models', 'meta_labeler_15m.joblib'))
DRY = os.path.join(ROOT, 'dry_data')
STATE_P = os.path.join(DRY, 'alpha_%s_state.json' % TAG)
TRADES_P = os.path.join(DRY, 'alpha_%s_trades.csv' % TAG)
LOG_P = os.path.join(DRY, 'alpha_%s_runner.log' % TAG)
HEART_P = os.path.join(DRY, 'alpha_%s_heartbeat.json' % TAG)
EQUITY_P = os.path.join(DRY, 'alpha_%s_equity.csv' % TAG)

BASE = 'https://fapi.binance.com/fapi/v1/klines'
TF = 15
HOLD = int(os.environ.get('LONG96_HOLD_BARS', 96))          # 96 bars = 24h
COST = 0.0010
NOTIONAL = float(os.environ.get('LONG96_NOTIONAL', 10.0))    # per position
MAX_OPEN = int(os.environ.get('LONG96_MAX_OPEN', 4))         # concurrency cap
ENTRY_P = float(os.environ.get('LONG96_ENTRY_P', 0.700))     # causal probability threshold
BOOK = float(os.environ.get('LONG96_BOOK', 20.0))            # starting equity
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
    return {'equity': BOOK, 'start_equity': BOOK, 'peak_equity': BOOK,
            'last_bar_ms': 0, 'open_positions': {}, 'closed_trades': 0,
            'wins': 0, 'losses': 0, 'gross_pnl': 0.0, 'hold_bars': HOLD,
            'entry_p': ENTRY_P, 'notional': NOTIONAL, 'max_open': MAX_OPEN}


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
    """Append one equity row to the NAV-curve ledger (dry_data/alpha_long96_equity.csv).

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

    The other bots leave this UNKNOWN/absent if their runner never calls
    scripts.regime; the dashboard then shows 'regime UNKNOWN'. Computed once per
    closed bar (one request / 15 min). Never affects entries or exits.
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
    model, feats = art['model'], art['features']
    thr_artifact = float(art['threshold'])
    universe = art['universe']
    log('[%s] artifact loaded thr=%.4f symbols=%d trained=%s' %
        (TAG, thr_artifact, len(universe), art.get('trained_on')))
    log('[%s] protocol hold=%dbars(%.0fh) entry_p=%.3f max_open=%d notional=$%.2f cost=%.4f'
        % (TAG, HOLD, HOLD * 0.25, ENTRY_P, MAX_OPEN, NOTIONAL, COST))
    if ENTRY_P < thr_artifact:
        log('[%s] WARNING entry_p %.3f is BELOW artifact thr %.3f - the frozen artifact was '
            'calibrated at its own threshold; raising to %.3f' % (TAG, ENTRY_P, thr_artifact, thr_artifact))
    thr = max(ENTRY_P, thr_artifact)
    log('[%s] effective gate p >= %.4f' % (TAG, thr))

    st = load_state()
    sess = requests.Session()
    log('[%s] start equity=%.2f open=%d closed=%d' %
        (TAG, st['equity'], len(st['open_positions']), st['closed_trades']))

    # Populate the regime immediately instead of waiting for the first bar close.
    st['regime'], st['regime_confidence'] = _regime_label(
        sess, (int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000) // BAR_MS) * BAR_MS)
    save_state(st)
    log('[%s] regime=%s conf=%.2f' % (TAG, st['regime'], st['regime_confidence']))

    last_beat = 0.0
    while True:
        try:
            now = dt.datetime.now(dt.timezone.utc)
            now_ms = int(now.timestamp() * 1000)
            bar_close = (now_ms // BAR_MS) * BAR_MS
            if bar_close > int(st.get('last_bar_ms') or 0):
                st = cycle(sess, model, feats, thr, universe, st, bar_close)
                st['last_bar_ms'] = bar_close
                st['regime'], st['regime_confidence'] = _regime_label(sess, bar_close)
                save_state(st)
                log_equity(st)
                json.dump({'ts': now.isoformat(), 'last_bar_ms': bar_close,
                           'equity': st['equity'], 'open': len(st['open_positions']),
                           'closed': st['closed_trades']}, open(HEART_P, 'w'))
                last_beat = time.time()
            elif time.time() - last_beat >= 30:
                # Liveness between bars. The dashboard flags a state file older than
                # 600 s as "stale feed" (frontend.py needy rail), but bars close only
                # every 900 s - a bar-only write cadence reads stale for 5 of every
                # 15 minutes and looks like a dead book. Rewrite state + heartbeat on
                # the poll loop instead; positions/equity are untouched.
                save_state(st)
                json.dump({'ts': now.isoformat(),
                           'last_bar_ms': int(st.get('last_bar_ms') or 0),
                           'equity': st['equity'], 'open': len(st['open_positions']),
                           'closed': st['closed_trades']}, open(HEART_P, 'w'))
                last_beat = time.time()
        except Exception:
            log('[%s] CYCLE ERROR\n%s' % (TAG, traceback.format_exc()))
        time.sleep(20)


def cycle(sess, model, feats, thr, universe, st, bar_close):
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
        try:
            p = float(model.predict_proba(X)[0, 1])
        except Exception:
            continue
        if p >= thr:
            probs[sym] = p

    # ---- exits: held >= HOLD bars ----
    for sym in list(pos.keys()):
        p = pos[sym]
        held = (bar_close - int(p['entry_ts'])) // BAR_MS
        if held < HOLD or sym not in px:
            continue
        entry, exit_px = float(p['entry_px']), px[sym]
        gross = exit_px / entry - 1.0
        net = gross - COST
        pnl = NOTIONAL * net
        st['equity'] = round(float(st['equity']) + pnl, 8)
        st['peak_equity'] = max(float(st['peak_equity']), st['equity'])
        st['closed_trades'] += 1
        st['wins' if net > 0 else 'losses'] += 1
        st['gross_pnl'] = round(float(st.get('gross_pnl', 0.0)) + pnl, 8)
        append_trade({'entry_ts': p['entry_ts'], 'exit_ts': bar_close, 'symbol': sym,
                      'direction': 'long', 'entry_px': entry, 'exit_px': exit_px,
                      'bars_held': int(held), 'gross_pct': round(gross * 100, 4),
                      'net_pct': round(net * 100, 4), 'pnl_usd': round(pnl, 6),
                      'entry_prob': round(float(p.get('entry_prob', 0.0)), 5),
                      'equity_after': st['equity']})
        del pos[sym]
        log('[%s] EXIT %s held=%d net=%+.4f%% pnl=%+.4f equity=%.4f' %
            (TAG, sym, held, net * 100, pnl, st['equity']))

    # ---- entries: rank THIS bar's candidates by p, fill free slots ----
    free = MAX_OPEN - len(pos)
    if free > 0 and probs:
        for sym, p in sorted(probs.items(), key=lambda kv: -kv[1])[:free]:
            pos[sym] = {'entry_ts': bar_close, 'entry_px': px[sym],
                        'entry_prob': float(p), 'notional': NOTIONAL}
            log('[%s] ENTRY %s p=%.4f @ %.8f equity=%.4f' % (TAG, sym, p, px[sym], st['equity']))

    if probs and not free:
        top = max(probs.values())
        log('[%s] %d candidate(s) skipped (full), best p=%.4f' % (TAG, len(probs), top))
    return st


if __name__ == '__main__':
    main()
