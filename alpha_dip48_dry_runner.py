#!/usr/bin/env python3
"""ALPHA DIP48 - standalone PAPER book: market-drawdown timing rule (48h hold).

What the research found (RESEARCH_REPORT_v1.md, EDGE_FALSIFICATION_LEDGER.md F12):
  * Ten new strategy families (cross-sectional momentum/reversal, time-series
    momentum, vol-confirmed trend, illiquidity reversal, breakout, funding carry,
    session drift, funding-window reversal, dispersion switch) are DEAD - each
    killed by a White Reality Check over the whole family.
  * The ONLY surviving effect is the probability book, and a same-bar
    cross-sectional control shows the meta-labeler itself adds NOTHING measurable
    (excess +0.13%/trade, CI [-0.64%, +0.81%], p=0.82). The money is in MARKET
    TIMING: altcoins mean-revert after a market-wide 7-day drawdown.

This book therefore implements the TIMING RULE, not a model edge:

  Rule (frozen 2026-11-15, forward-validated before any live capital):
    - universe: the frozen artifact's 30 symbols
    - market proxy: equal-weight MEDIAN close across the universe
    - regime gate: trade only while the proxy's 7d return (672 x 15m bars) < 0
    - entry: symbols whose model probability p >= 0.6979, ranked by p desc,
      free slots filled highest-p first
    - hold: 192 bars (48h)
    - execution: signal at close of bar T, ENTER at the OPEN at T (next-bar open,
      as in the validated backtest), EXIT at the close 192 bars later
    - costs: 0.10% round-trip fee PLUS funding actually charged to the long

  Measured on 2024-2025 (IN-SAMPLE - thresholds and filter were chosen there):
    net +2.58%/trade, day-clustered CI [+0.79%, +3.13%], p=0.001,
    21/24 months positive, drop-best-5-months +1.61%,
    worst trade -29.8%, 5th pct -12.0%, max DD 8.2% on a $20 book.

Honest caveats (why this is paper, not live):
  - There is NO clean out-of-sample window for this rule: the artifact was
    trained on 2026, so 2026 cannot validate it, and 2024-2025 chose the
    thresholds. Forward collection is the only remaining test.
  - The regime gate is a crash-timing filter: it buys from the point of maximum
    pain. A -50% gap is possible; the historical 8.2% max DD is a sample
    artefact, not a risk bound.
  - The edge is absent in up-markets (the trend_up subset was negative in both
    blind years). The book can sit idle or bleed through a sustained bull.
  - Survivorship: the universe was selected on 2026 survivors.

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

TAG = 'dip48'
ART_PATH = os.environ.get('DIP48_LABELER_PATH', os.path.join(ROOT, 'models', 'meta_labeler_15m.joblib'))
DRY = os.path.join(ROOT, 'dry_data')
STATE_P = os.path.join(DRY, 'alpha_%s_state.json' % TAG)
TRADES_P = os.path.join(DRY, 'alpha_%s_trades.csv' % TAG)
LOG_P = os.path.join(DRY, 'alpha_%s_runner.log' % TAG)
HEART_P = os.path.join(DRY, 'alpha_%s_heartbeat.json' % TAG)
EQUITY_P = os.path.join(DRY, 'alpha_%s_equity.csv' % TAG)

BASE = 'https://fapi.binance.com/fapi/v1/klines'
FUNDING = 'https://fapi.binance.com/fapi/v1/fundingRate'
TF = 15
HOLD = int(os.environ.get('DIP48_HOLD_BARS', 192))          # 192 bars = 48h
COST = 0.0010
NOTIONAL = float(os.environ.get('DIP48_NOTIONAL', 10.0))     # per position
MAX_OPEN = int(os.environ.get('DIP48_MAX_OPEN', 4))          # concurrency cap
ENTRY_P = float(os.environ.get('DIP48_ENTRY_P', 0.6979))     # validated threshold
BOOK = float(os.environ.get('DIP48_BOOK', 20.0))             # starting equity
REGIME_LOOKBACK = int(os.environ.get('DIP48_REGIME_BARS', 672))   # 7d on 15m
HIST_BARS = 800                                             # bars fetched per symbol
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
            'last_bar_ms': 0, 'open_positions': {}, 'pending_entries': {},
            'closed_trades': 0, 'wins': 0, 'losses': 0, 'gross_pnl': 0.0,
            'hold_bars': HOLD, 'entry_p': ENTRY_P, 'notional': NOTIONAL,
            'max_open': MAX_OPEN, 'market_7d': None, 'market_regime': 'UNKNOWN'}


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
    """Append one equity row to the NAV-curve ledger (dry_data/alpha_dip48_equity.csv).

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


def klines(sess, sym, end_ms, limit=HIST_BARS):
    for _ in range(4):
        try:
            r = sess.get(BASE, params={'symbol': sym, 'interval': '%dm' % TF,
                                       'endTime': end_ms, 'limit': limit}, timeout=25)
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


def market_proxy(rows_by_sym):
    """Equal-weight MEDIAN close across symbols, per bar; 7d return of that series.

    Mirrors the backtest (pandas pivot + median(axis=1), NaNs skipped) but aligns
    on the kline open_time instead of on list position, so a symbol with a bar
    gap cannot shift the whole series.
    Returns (r7, n_common_bars) or (None, n) when there is not enough history.
    """
    if not rows_by_sym:
        return None, 0
    maps = {}
    for s, rows in rows_by_sym.items():
        maps[s] = {int(r[0]): float(r[4]) for r in rows}
    sets = [set(m.keys()) for m in maps.values()]
    common = set.intersection(*sets) if sets else set()
    common = sorted(common)
    if len(common) < REGIME_LOOKBACK + 2:
        return None, len(common)
    mat = np.array([[maps[s][t] for t in common] for s in maps], dtype=np.float64)
    med = np.nanmedian(mat, axis=0)
    if not np.isfinite(med[-1]) or not np.isfinite(med[-1 - REGIME_LOOKBACK]):
        return None, len(common)
    return float(med[-1] / med[-1 - REGIME_LOOKBACK] - 1.0), len(common)


def funding_cost(sess, sym, entry_ts, exit_ts):
    """Funding actually charged to a LONG between entry and exit.

    Positive funding rate = longs pay shorts. Sum the rates whose settlement
    timestamp falls in (entry_ts, exit_ts]. Retried: a transient failure must not
    silently understate the cost, so a failure is logged loudly.
    """
    for attempt in range(3):
        try:
            r = sess.get(FUNDING, params={'symbol': sym, 'startTime': int(entry_ts) + 1,
                                          'endTime': int(exit_ts), 'limit': 50}, timeout=20)
            if r.status_code == 200:
                d = r.json()
                if isinstance(d, list):
                    tot = 0.0
                    n = 0
                    for row in d:
                        ts = int(row.get('fundingTime', 0))
                        if ts > int(entry_ts) and ts <= int(exit_ts):
                            tot += float(row.get('fundingRate', 0.0))
                            n += 1
                    return tot, len(d)
        except Exception:
            pass
        time.sleep(1.0)
    log('[%s] WARNING funding lookup FAILED for %s - charging 0 (cost understated)' % (TAG, sym))
    return 0.0, 0


def _regime_label(sess, bar_close):
    """Fleet-wide regime label from BTC 15m closes (reporting only)."""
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
    log('[%s] protocol hold=%dbars(%.0fh) entry_p=%.4f max_open=%d notional=$%.2f '
        'cost=%.4f regime=market_proxy_7d<0' %
        (TAG, HOLD, HOLD * 0.25, ENTRY_P, MAX_OPEN, NOTIONAL, COST))
    if ENTRY_P < thr_artifact:
        log('[%s] NOTE entry_p %.4f is BELOW the artifact gate %.4f (the validated '
            'rule uses the tighter threshold on purpose)' % (TAG, ENTRY_P, thr_artifact))
    thr = ENTRY_P

    st = load_state()
    sess = requests.Session()
    log('[%s] start equity=%.2f open=%d closed=%d' %
        (TAG, st['equity'], len(st['open_positions']), st['closed_trades']))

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
                # Liveness between bars: the dashboard flags a state file older than
                # 600 s as "stale feed", but bars close only every 900 s.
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
    pending = st.setdefault('pending_entries', {})
    px, opens, probs, rows_by_sym = {}, {}, {}, {}

    for sym in universe:
        rows = klines(sess, sym, bar_close - 1)
        if rows is None:
            continue
        rows_by_sym[sym] = rows
        px[sym] = float(rows[-1][4])          # close of the bar that closed at bar_close
        opens[sym] = float(rows[-1][1])        # open of that same bar
        if sym in pos or sym in pending:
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

    # ---- market regime gate (point-in-time: proxy closes <= bar_close) ----
    r7, n_hist = market_proxy(rows_by_sym)
    st['market_7d'] = r7
    gate_open = (r7 is not None and r7 < 0)
    st['market_regime'] = ('DOWN' if gate_open else 'UP') if r7 is not None else 'UNKNOWN'
    if r7 is not None and st.get('market_7d_logged') != st['market_regime']:
        log('[%s] market proxy 7d = %+.4f%% -> regime %s' %
            (TAG, r7 * 100, st['market_regime']))
        st['market_7d_logged'] = st['market_regime']

    # ---- fill pending entries at the NEXT bar's open (validated execution) ----
    # A signal computed at the close of bar T is filled at the OPEN at T, which is
    # the open of the bar that closes at T+15m - i.e. the open of the last bar
    # fetched by the NEXT cycle. Pending entries that are not exactly one bar old
    # are stale (restart) and are dropped rather than filled at a wrong price.
    for sym, pdata in list(pending.items()):
        if int(pdata.get('signal_ts', 0)) != bar_close - BAR_MS:
            log('[%s] DROP stale pending %s (signal_ts=%s)' %
                (TAG, sym, pdata.get('signal_ts')))
            del pending[sym]
            continue
        if sym not in opens:
            continue
        entry_px = opens[sym]
        pos[sym] = {'entry_ts': int(pdata['signal_ts']), 'entry_px': entry_px,
                    'entry_prob': float(pdata['prob']), 'notional': NOTIONAL,
                    'market_7d': float(pdata.get('market_7d', 0.0) or 0.0)}
        del pending[sym]
        log('[%s] ENTRY %s p=%.4f @ %.8f (open) equity=%.4f' %
            (TAG, sym, pdata['prob'], entry_px, st['equity']))

    # ---- exits: held >= HOLD bars ----
    for sym in list(pos.keys()):
        p = pos[sym]
        held = (bar_close - int(p['entry_ts'])) // BAR_MS
        if held < HOLD or sym not in px:
            continue
        entry, exit_px = float(p['entry_px']), px[sym]
        gross = exit_px / entry - 1.0
        fund, n_fund = funding_cost(sess, sym, int(p['entry_ts']), bar_close)
        net = gross - COST - fund
        pnl = NOTIONAL * net
        st['equity'] = round(float(st['equity']) + pnl, 8)
        st['peak_equity'] = max(float(st['peak_equity']), st['equity'])
        st['closed_trades'] += 1
        st['wins' if net > 0 else 'losses'] += 1
        st['gross_pnl'] = round(float(st.get('gross_pnl', 0.0)) + pnl, 8)
        append_trade({'entry_ts': p['entry_ts'], 'exit_ts': bar_close, 'symbol': sym,
                      'direction': 'long', 'entry_px': entry, 'exit_px': exit_px,
                      'bars_held': int(held), 'gross_pct': round(gross * 100, 4),
                      'funding_pct': round(fund * 100, 4),
                      'net_pct': round(net * 100, 4), 'pnl_usd': round(pnl, 6),
                      'entry_prob': round(float(p.get('entry_prob', 0.0)), 5),
                      'market_7d_at_entry': round(float(p.get('market_7d', 0.0) or 0.0) * 100, 4),
                      'equity_after': st['equity']})
        del pos[sym]
        log('[%s] EXIT %s held=%d gross=%+.4f%% fund=%+.4f%% net=%+.4f%% pnl=%+.4f equity=%.4f'
            % (TAG, sym, held, gross * 100, fund * 100, net * 100, pnl, st['equity']))

    # ---- entries: only while the market gate is OPEN, ranked by p ----
    free = MAX_OPEN - len(pos) - len(pending)
    if gate_open and free > 0 and probs:
        for sym, p in sorted(probs.items(), key=lambda kv: -kv[1])[:free]:
            pending[sym] = {'signal_ts': bar_close, 'prob': float(p),
                            'market_7d': float(r7 if r7 is not None else 0.0)}
            log('[%s] SIGNAL %s p=%.4f (market 7d %+.3f%%) queued for next open' %
                (TAG, sym, p, (r7 or 0.0) * 100))
    elif probs and not gate_open:
        log('[%s] %d candidate(s) blocked by market gate (7d %+.3f%%)' %
            (TAG, len(probs), (r7 or 0.0) * 100))
    elif probs and free <= 0:
        log('[%s] %d candidate(s) skipped (full), best p=%.4f' %
            (TAG, len(probs), max(probs.values())))
    return st


if __name__ == '__main__':
    main()
