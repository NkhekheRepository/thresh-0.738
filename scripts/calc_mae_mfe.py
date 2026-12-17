import pandas as pd
import os
from datetime import datetime

def calc_mae_mfe():
    trades = pd.read_csv('canonical_trades.csv')
    kline_dir = 'models/kline_data'
    results = []

    for i, row in trades.iterrows():
        symbol = row['symbol']
        direction = row['direction']
        entry_time_str = row['entry_timestamp']
        exit_time_str = row['exit_timestamp']
        entry_price = row['entry_price']
        
        try:
            # canonical_trades.csv uses ISO strings
            entry_dt = datetime.fromisoformat(entry_time_str)
            exit_dt = datetime.fromisoformat(exit_time_str)
            # Convert to unix ms
            entry_ms = int(entry_dt.timestamp() * 1000)
            exit_ms = int(exit_dt.timestamp() * 1000)
        except Exception as e:
            results.append({'trade_id': row['trade_id'], 'mae': float('nan'), 'mfe': float('nan')})
            continue
        
        kline_path = os.path.join(kline_dir, f"{symbol}_1m.csv")
        if not os.path.exists(kline_path):
            results.append({'trade_id': row['trade_id'], 'mae': float('nan'), 'mfe': float('nan')})
            continue
        
        # Read only necessary columns to save memory/time
        df = pd.read_csv(kline_path, usecols=['open_time', 'close'])
        
        # Filter for the trade window
        mask = (df['open_time'] >= entry_ms) & (df['open_time'] <= exit_ms)
        window = df.loc[mask]
        
        if window.empty:
            results.append({'trade_id': row['trade_id'], 'mae': float('nan'), 'mfe': float('nan')})
            continue
            
        if direction == 'long':
            pnl_series = (window['close'] - entry_price) / entry_price
        else:
            pnl_series = (entry_price - window['close']) / entry_price
            
        results.append({
            'trade_id': row['trade_id'],
            'mae': pnl_series.min(),
            'mfe': pnl_series.max()
        })

    mae_mfe_df = pd.DataFrame(results)
    mae_mfe_df.to_csv('mae_mfe.csv', index=False)
    print(f"Processed {len(results)} trades. Saved to mae_mfe.csv")

if __name__ == "__main__":
    calc_mae_mfe()
