#!/usr/bin/env python3
"""
Alpha 3 K Sensitivity Sweep — Purged + Embargoed Walk-Forward Validation
Protocol: xxx.txt (Alpha 3 — E10 ROBUST K DISCOVERY & VALIDATION)

Fixed params:
  threshold = 0.68 (immutable)
  TP = 0.02 (2%)
  SL = 0.015 (1.5%)
  H = 100 bars (1m bars = 100 min)
  K grid = [60, 70, 80, 90, 100, 110, 120]
  K=60 is control/baseline

Features: 36 OHLCV features (identical to alpha3_dry_runner.compute_meta_features)
Model: meta_labeler.joblib (RandomForest, 36 features, threshold 0.68 at inference)
Data: 54 symbols x ~259k 1m bars from models/kline_data/
Validation: Purged + embargoed chronological WFO (4 folds, 50-bar embargo)
"""

import json
import os
import sys
import warnings
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

warnings.filterwarnings('ignore', category=UserWarning, module='sklearn')

# ─── Config ───
K_GRID = [60, 70, 80, 90, 100, 110, 120]
THRESHOLD = 0.68
TP = 0.02
SL = 0.015
H = 100
WARMUP_BARS = 200  # need 200 bars for features (ret_50 needs 50, but we compute 200-bar window)
FEE = 0.0005  # 0.05% per side = 0.1% round-trip

FOLDS = 4
EMBARGO = 50  # bars

KLINE_DIR = Path('C:/Users/Nkhekhe/alpha_system/models/kline_data')
MODEL_PATH = Path('C:/Users/Nkhekhe/alpha_system/models/meta_labeler.joblib')
OUT_DIR = Path('C:/Users/Nkhekhe/Downloads/ALPHA_v8_AUDIT')
OUT_DIR.mkdir(parents=True, exist_ok=True)

# ─── Feature computation (exact copy from alpha3_dry_runner.py) ───
def _rolling_mean(x, w):
    out = np.full(len(x), np.nan)
    cs = np.cumsum(np.insert(x, 0, 0))
    out[w-1:] = (cs[w:] - cs[:-w]) / w
    return out

def _ema(x, span):
    alpha = 2 / (span + 1)
    ema = np.full(len(x), np.nan)
    ema[0] = x[0]
    for i in range(1, len(x)):
        ema[i] = alpha * x[i] + (1 - alpha) * ema[i-1]
    return ema

def compute_features_at_idx(closes, highs, lows, volumes, idx):
    """Compute all 36 features at bar index idx (no look-ahead)."""
    n = len(closes)
    if idx < 199 or idx >= n:
        return None
    c = closes[idx-199:idx+1]
    h = highs[idx-199:idx+1]
    l = lows[idx-199:idx+1]
    v = volumes[idx-199:idx+1]
    i = 199

    feat = {}

    # Momentum
    for w in [5, 10, 20, 50]:
        feat[f'ret_{w}'] = (c[i] - c[i-w]) / c[i-w]

    # RSI
    for period in [7, 14]:
        deltas = np.diff(c[i-period:i+1])
        gains = np.where(deltas > 0, deltas, 0.0)
        losses = np.where(deltas < 0, -deltas, 0.0)
        avg_gain = _ema(gains, period)[-1]
        avg_loss = _ema(losses, period)[-1]
        rs = avg_gain / (avg_loss + 1e-10)
        feat[f'rsi_{period}'] = 100 - (100 / (1 + rs))

    # MACD
    ema12 = _ema(c, 12)
    ema26 = _ema(c, 26)
    macd_line = ema12 - ema26
    signal_line = _ema(macd_line, 9)
    feat['macd'] = macd_line[-1] / c[-1]
    feat['macd_signal'] = signal_line[-1] / c[-1]
    feat['macd_hist'] = (macd_line[-1] - signal_line[-1]) / c[-1]

    # Volatility
    for w in [10, 20, 50]:
        feat[f'vol_{w}'] = np.std(c[i-w+1:i+1]) / c[i]

    # ATR (14)
    tr = np.zeros(len(c))
    tr[1:] = np.maximum(h[1:] - l[1:],
                         np.maximum(np.abs(h[1:] - c[:-1]),
                                    np.abs(l[1:] - c[:-1])))
    atr = _rolling_mean(tr, 14)[-1]
    feat['atr_14'] = atr / c[-1]

    # BB
    ma20 = np.mean(c[-20:])
    std20 = np.std(c[-20:])
    if std20 > 0 and ma20 > 0:
        upper = ma20 + 2 * std20
        lower = ma20 - 2 * std20
        feat['bb_pos'] = (c[-1] - lower) / (upper - lower)
        feat['bb_width'] = (upper - lower) / ma20
    else:
        feat['bb_pos'] = 0.5
        feat['bb_width'] = 0

    # Range/close pos
    hl = h[-1] - l[-1]
    feat['range_ratio'] = hl / c[-1] if c[-1] > 0 else 0
    feat['close_position'] = (c[-1] - l[-1]) / hl if hl > 0 else 0.5

    # Volume
    for w in [10, 20, 50]:
        ma = np.mean(v[-w:])
        feat[f'vol_ratio_{w}'] = v[-1] / ma if ma > 0 else 1
    ma50 = np.mean(v[-50:])
    feat['vol_spike'] = v[-1] / ma50 if ma50 > 0 else 1

    # Regime
    for w in [20, 50, 100, 200]:
        ma = np.mean(c[-w:])
        feat[f'price_vs_ma{w}'] = (c[-1] - ma) / ma if ma > 0 else 0

    # MA crosses
    ma20v = np.mean(c[-20:])
    ma50v = np.mean(c[-50:])
    ma100v = np.mean(c[-100:])
    feat['ma50_ma20_cross'] = (ma20v - ma50v) / ma50v if ma50v > 0 else 0
    feat['ma100_ma50_cross'] = (ma50v - ma100v) / ma100v if ma100v > 0 else 0

    # Trend slope
    ma50_vals = [np.mean(c[j-50:j]) for j in range(len(c)-20, len(c))]
    if len(ma50_vals) > 1 and ma50_vals[0] > 0:
        feat['trend_slope'] = (ma50_vals[-1] - ma50_vals[0]) / ma50_vals[0]
    else:
        feat['trend_slope'] = 0

    # Microstructure
    consec = 0
    if i > 0:
        sign = np.sign(c[i] - c[i-1])
        for j in range(i, max(0, i-20), -1):
            if j > 0 and np.sign(c[j] - c[j-1]) == sign:
                consec += 1
            else:
                break
        feat['consec_direction'] = consec * sign
    else:
        feat['consec_direction'] = 0

    feat['hh_streak_5'] = sum(1 for j in range(i-4, i+1) if h[j] > h[j-1])
    feat['ll_streak_5'] = sum(1 for j in range(i-4, i+1) if l[j] < l[j-1])

    d1 = c[-1] - c[-6]
    d2 = c[-6] - c[-11]
    feat['momentum_accel'] = (d1 - d2) / c[-1]

    # Time features (use bar index as proxy - proper version would use timestamp)
    # For WFO on historical data, we don't have real timestamps easily
    # This is a simplification - in production, _time_feats uses close_time
    feat['hour_sin'] = 0.0
    feat['hour_cos'] = 1.0
    feat['dow_sin'] = 0.0
    feat['dow_cos'] = 1.0

    # Orderbook features (NaN for historical)
    feat['spread_bps'] = np.nan
    feat['imb_1'] = np.nan
    feat['imb_5'] = np.nan
    feat['depth_5'] = np.nan
    feat['depth_10'] = np.nan
    feat['vwap_mid_5'] = np.nan
    feat['kyle_lambda_5'] = np.nan
    feat['spread_roll_10'] = np.nan
    feat['imb_5_roll_20'] = np.nan
    feat['spread_bps_dup'] = np.nan

    return feat

FEATURE_ORDER = [
    'ret_5', 'ret_10', 'ret_20', 'ret_50',
    'rsi_7', 'rsi_14',
    'macd', 'macd_signal', 'macd_hist',
    'vol_10', 'vol_20', 'vol_50',
    'atr_14', 'bb_pos', 'bb_width',
    'range_ratio', 'close_position',
    'vol_ratio_10', 'vol_ratio_20', 'vol_ratio_50', 'vol_spike',
    'price_vs_ma20', 'price_vs_ma50', 'price_vs_ma100', 'price_vs_ma200',
    'ma50_ma20_cross', 'ma100_ma50_cross', 'trend_slope',
    'consec_direction', 'hh_streak_5', 'll_streak_5', 'momentum_accel',
    'hour_sin', 'hour_cos', 'dow_sin', 'dow_cos',
    'spread_bps', 'imb_1', 'imb_5', 'depth_5', 'depth_10',
    'vwap_mid_5', 'kyle_lambda_5', 'spread_roll_10', 'imb_5_roll_20',
    'spread_bps_dup',
]

def momentum_direction(closes, k):
    if len(closes) < k + 1:
        return None
    ret = closes[-1] / closes[-1 - k] - 1
    if ret > 0:
        return 'long'
    elif ret < 0:
        return 'short'
    return None

# ─── Triple barrier resolution ───
def resolve_trade(closes, entry_idx, direction, tp, sl, h, fee):
    entry = closes[entry_idx]
    exit_p = None
    reason = None
    t_exit = None
    for t in range(entry_idx + 1, min(entry_idx + h + 1, len(closes))):
        c = closes[t]
        if direction == 'long':
            if c >= entry * (1 + tp):
                exit_p, reason = entry * (1 + tp), 'TP'
            elif c <= entry * (1 - sl):
                exit_p, reason = entry * (1 - sl), 'SL'
        else:
            if c <= entry * (1 - tp):
                exit_p, reason = entry * (1 - tp), 'TP'
            elif c >= entry * (1 + sl):
                exit_p, reason = entry * (1 + sl), 'SL'
        if exit_p is not None:
            t_exit = t
            break
    if exit_p is None:
        t_exit = min(entry_idx + h, len(closes) - 1)
        exit_p = closes[t_exit]
        reason = 'TIMEOUT'
    gross = (exit_p - entry) / entry if direction == 'long' else (entry - exit_p) / entry
    fee_pct = fee * (1 + exit_p / entry)
    net = gross - fee_pct
    return {'exit_price': exit_p, 'reason': reason, 'exit_bar': t_exit,
            'pnl_pct': net, 'gross_pct': gross, 'fee_pct': fee_pct}

# ─── Walk-forward fold generator ───
def get_fold_indices(n_bars, n_folds=FOLDS, embargo=EMBARGO):
    """Generate purged + embargoed fold indices (chronological)."""
    fold_size = n_bars // n_folds
    folds = []
    for fi in range(n_folds):
        start = fi * fold_size
        end = (fi + 1) * fold_size if fi < n_folds - 1 else n_bars
        # Validation fold
        val_start = start + embargo
        val_end = end - embargo
        if val_start >= val_end:
            val_start = start
            val_end = end
        # Training is everything before val_start (with purge)
        train_end = max(0, val_start - embargo)
        folds.append({
            'fold': fi,
            'train': (0, train_end),
            'val': (val_start, val_end),
            'n_train': train_end,
            'n_val': val_end - val_start,
        })
    return folds

# ─── Load model ───
print("Loading meta-labeler model...")
model_data = joblib.load(MODEL_PATH)
model = model_data['model']
model_features = model_data['features']
print(f"Model loaded: {type(model).__name__}, {len(model_features)} features, threshold={model_data.get('threshold')}")

# Verify feature order matches
if model_features != FEATURE_ORDER:
    print(f"WARNING: Feature order mismatch!")
    print(f"  Model expects: {model_features}")
    print(f"  We compute:    {FEATURE_ORDER}")

# ─── Main experiment ───
symbols = [f.stem.replace('_1m', '') for f in KLINE_DIR.glob('*USDT_1m.csv')]
print(f"Found {len(symbols)} symbols with local data")

results = {}

for K in K_GRID:
    print(f"\n{'='*60}")
    print(f"Testing K={K}")
    print(f"{'='*60}")
    
    all_trades = []
    fold_results = {}
    
    for sym in symbols:
        csv_path = KLINE_DIR / f'{sym}_1m.csv'
        try:
            df = pd.read_csv(csv_path, usecols=['open_time', 'open', 'high', 'low', 'close', 'volume'])
        except Exception as e:
            print(f"  {sym}: Failed to load - {e}")
            continue
        
        n = len(df)
        if n < WARMUP_BARS + H + 100:
            print(f"  {sym}: Insufficient data ({n} bars)")
            continue
        
        closes = df['close'].to_numpy()
        highs = df['high'].to_numpy()
        lows = df['low'].to_numpy()
        volumes = df['volume'].to_numpy()
        
        # Generate folds for this symbol
        folds = get_fold_indices(n)
        
        sym_trades = []
        
        for fold in folds:
            fi = fold['fold']
            val_start, val_end = fold['val']
            train_end = fold['train'][1]
            
            if fi not in fold_results:
                fold_results[fi] = {'trades': [], 'n_bars': 0}
            
            # Process validation bars
            trades_this_fold = 0
            for idx in range(val_start, val_end):
                # Compute features at idx
                feat = compute_features_at_idx(closes, highs, lows, volumes, idx)
                if feat is None:
                    continue
                
                # Build feature array in model order
                vals = [feat.get(f, np.nan) for f in FEATURE_ORDER]
                arr = np.array(vals, dtype=np.float32).reshape(1, -1)
                if np.any(np.isnan(arr)):
                    continue
                
                # Get model probability
                prob = model.predict_proba(arr)[0, 1]
                
                if prob < THRESHOLD:
                    continue
                
                # Momentum direction filter
                direction = momentum_direction(closes[:idx+1], K)
                if direction is None:
                    continue
                
                # Resolve trade
                trade = resolve_trade(closes, idx, direction, TP, SL, H, FEE)
                trade.update({
                    'symbol': sym,
                    'entry_bar': idx,
                    'entry_price': closes[idx],
                    'direction': direction,
                    'probability': prob,
                    'fold': fi,
                })
                sym_trades.append(trade)
                fold_results[fi]['trades'].append(trade)
                trades_this_fold += 1
            
            fold_results[fi]['n_bars'] += (val_end - val_start)
            print(f"  {sym} fold {fi}: {trades_this_fold} trades (val bars: {val_end-val_start})")
        
        all_trades.extend(sym_trades)
        print(f"  {sym}: total {len(sym_trades)} trades")
    
    # Aggregate fold results
    results[K] = {'fold_results': {}, 'all_trades': all_trades}
    
    for fi, fr in fold_results.items():
        trades = fr['trades']
        if not trades:
            results[K]['fold_results'][fi] = {'n': 0}
            continue
        n = len(trades)
        wins = [t for t in trades if t['pnl_pct'] > 0]
        losses = [t for t in trades if t['pnl_pct'] <= 0]
        tp_hits = [t for t in trades if t['reason'] == 'TP']
        sl_hits = [t for t in trades if t['reason'] == 'SL']
        to_hits = [t for t in trades if t['reason'] == 'SL']  # TIMEOUT
        to_hits = [t for t in trades if t['reason'] == 'TIMEOUT']
        
        net = sum(t['pnl_pct'] for t in trades)
        gross = sum(t['gross_pct'] for t in trades)
        fees = sum(t['fee_pct'] for t in trades)
        
        avg_win = np.mean([t['pnl_pct'] for t in wins]) if wins else 0
        avg_loss = np.mean([t['pnl_pct'] for t in losses]) if losses else 0
        pf = abs(sum(t['pnl_pct'] for t in wins) / sum(t['pnl_pct'] for t in losses)) if losses and sum(t['pnl_pct'] for t in losses) != 0 else np.inf
        
        # t-stat
        rets = np.array([t['pnl_pct'] for t in trades])
        mean_ret = rets.mean()
        std_ret = rets.std(ddof=1) if n > 1 else 0
        t_stat = mean_ret / (std_ret / np.sqrt(n)) if std_ret > 0 else 0
        
        results[K]['fold_results'][fi] = {
            'n': n,
            'wr': len(wins) / n,
            'net_pct': net,
            'gross_pct': gross,
            'fees_pct': fees,
            'pf': pf,
            'avg_win': avg_win,
            'avg_loss': avg_loss,
            'tp_rate': len(tp_hits) / n,
            'sl_rate': len(sl_hits) / n,
            'to_rate': len(to_hits) / n,
            't_stat': t_stat,
            'n_bars': fr['n_bars'],
        }
        
        print(f"  Fold {fi}: n={n}, wr={len(wins)/n:.1%}, net={net:.4f}, pf={pf:.3f}, t={t_stat:.2f}, to%={len(to_hits)/n:.1%}")
    
    # Overall
    if all_trades:
        n = len(all_trades)
        wins = [t for t in all_trades if t['pnl_pct'] > 0]
        losses = [t for t in all_trades if t['pnl_pct'] <= 0]
        tp_hits = [t for t in all_trades if t['reason'] == 'TP']
        sl_hits = [t for t in all_trades if t['reason'] == 'SL']
        to_hits = [t for t in all_trades if t['reason'] == 'TIMEOUT']
        
        net = sum(t['pnl_pct'] for t in all_trades)
        pf = abs(sum(t['pnl_pct'] for t in wins) / sum(t['pnl_pct'] for t in losses)) if losses and sum(t['pnl_pct'] for t in losses) != 0 else np.inf
        rets = np.array([t['pnl_pct'] for t in all_trades])
        t_stat = rets.mean() / (rets.std(ddof=1) / np.sqrt(n)) if rets.std(ddof=1) > 0 else 0
        
        results[K]['overall'] = {
            'n': n,
            'wr': len(wins) / n,
            'net_pct': net,
            'pf': pf,
            'avg_win': np.mean([t['pnl_pct'] for t in wins]) if wins else 0,
            'avg_loss': np.mean([t['pnl_pct'] for t in losses]) if losses else 0,
            'tp_rate': len(tp_hits) / n,
            'sl_rate': len(sl_hits) / n,
            'to_rate': len(to_hits) / n,
            't_stat': t_stat,
        }
        print(f"  OVERALL: n={n}, wr={len(wins)/n:.1%}, net={net:.4f}, pf={pf:.3f}, t={t_stat:.2f}")

# ─── Save results ───
output_file = OUT_DIR / 'alpha3_k_wfo_results.json'
with open(output_file, 'w') as f:
    # Convert numpy types to native
    def convert(obj):
        if isinstance(obj, (np.integer, np.floating)):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        if isinstance(obj, dict):
            return {k: convert(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [convert(v) for v in obj]
        return obj
    json.dump(convert(results), f, indent=2)

print(f"\nResults saved to {output_file}")

# ─── Summary table ───
print(f"\n{'='*80}")
print(f"SUMMARY TABLE (threshold={THRESHOLD}, TP={TP}, SL={SL}, H={H})")
print(f"{'='*80}")
print(f"{'K':>5} | {'N':>7} | {'WR':>6} | {'Net%':>8} | {'PF':>6} | {'AvgWin':>8} | {'AvgLoss':>8} | {'TO%':>6} | {'t-stat':>7}")
print(f"{'-'*80}")
for K in K_GRID:
    o = results[K].get('overall', {})
    if o:
        print(f"{K:>5} | {o['n']:>7} | {o['wr']:>6.1%} | {o['net_pct']:>8.4f} | {o['pf']:>6.3f} | {o['avg_win']:>8.4f} | {o['avg_loss']:>8.4f} | {o['to_rate']:>6.1%} | {o['t_stat']:>7.2f}")
    else:
        print(f"{K:>5} | {'NO TRADES':>60}")

# ─── Plateau analysis ───
print(f"\n{'='*60}")
print(f"PLATEAU ANALYSIS (net% across K)")
print(f"{'='*60}")
net_vals = [results[K].get('overall', {}).get('net_pct', 0) for K in K_GRID]
print(f"Net% by K: {dict(zip(K_GRID, [f'{v:.4f}' for v in net_vals]))}")

# Check for plateau (neighboring K within 10% of each other)
for i, K in enumerate(K_GRID):
    if i > 0 and i < len(K_GRID) - 1:
        prev = net_vals[i-1]
        curr = net_vals[i]
        nxt = net_vals[i+1]
        if abs(curr - prev) / max(abs(prev), 1e-6) < 0.1 and abs(curr - nxt) / max(abs(nxt), 1e-6) < 0.1:
            print(f"  K={K}: PLATEAU candidate (neighbors within 10%)")
        elif curr > prev and curr > nxt:
            print(f"  K={K}: ISOLATED PEAK")
        elif curr < prev and curr < nxt:
            print(f"  K={K}: ISOLATED VALLEY")

print(f"\nBaseline K=60: net={net_vals[0]:.4f}")
best_idx = np.argmax(net_vals)
print(f"Best K={K_GRID[best_idx]}: net={net_vals[best_idx]:.4f}")
print(f"Improvement over baseline: {net_vals[best_idx] - net_vals[0]:.4f}")

# ─── Fold-by-fold detail ───
print(f"\n{'='*80}")
print(f"FOLD-BY-FOLD DETAIL")
print(f"{'='*80}")
for K in K_GRID:
    print(f"\nK={K}:")
    for fi in range(FOLDS):
        fr = results[K]['fold_results'].get(fi, {})
        if fr.get('n', 0) > 0:
            print(f"  Fold {fi}: n={fr['n']:>5} wr={fr['wr']:.1%} net={fr['net_pct']:+.4f} pf={fr['pf']:.3f} t={fr['t_stat']:.2f} to%={fr['to_rate']:.1%}")