import json
import csv
import os
from datetime import datetime

def audit_export():
    state_path = 'dry_data/alpha3_state.json'
    trades_csv_path = 'dry_data/alpha3_trades.csv'
    equity_csv_path = 'dry_data/alpha3_equity.csv'
    
    if not os.path.exists(state_path):
        print(f"Error: {state_path} not found")
        return

    with open(state_path, 'r') as f:
        state = json.load(f)
    
    # Baseline slice to exactly 419 trades
    trades = state['trades'][:419]
    print(f"Exporting {len(trades)} trades to canonical_trades.csv")
    
    canonical_trades = []
    for i, t in enumerate(trades):
        # Derived fields
        try:
            entry_dt = datetime.fromisoformat(t['entry_time'])
            exit_dt = datetime.fromisoformat(t['exit_time'])
            duration_sec = (exit_dt - entry_dt).total_seconds()
            duration_bars = duration_sec / 10 # Runner uses 10s polls
        except:
            duration_sec = "UNKNOWN"
            duration_bars = "UNKNOWN"

        row = {
            'trade_id': i + 1,
            'symbol': t.get('symbol'),
            'direction': t.get('direction'),
            'entry_timestamp': t.get('entry_time'),
            'exit_timestamp': t.get('exit_time'),
            'entry_price': t.get('entry_price'),
            'exit_price': t.get('exit_price'),
            'pnl_pct': t.get('pnl_pct'),
            'pnl_dollars': t.get('pnl_dollars'),
            'exit_reason': t.get('reason'),
            'duration_sec': duration_sec,
            'duration_bars': duration_bars,
            'score': t.get('probability'),
            'resolve': t.get('resolve')
        }
        canonical_trades.append(row)
    
    # Write canonical_trades.csv
    if canonical_trades:
        keys = canonical_trades[0].keys()
        with open('canonical_trades.csv', 'w', newline='') as f:
            dict_writer = csv.DictWriter(f, fieldnames=keys)
            dict_writer.writeheader()
            dict_writer.writerows(canonical_trades)
    
    # Export Portfolio State (current snapshot)
    portfolio = {
        'equity': state.get('equity'),
        'effective_equity': state.get('effective_equity'),
        'peak_equity': state.get('peak_equity'),
        'max_drawdown': state.get('max_drawdown'),
        'worst_drawdown_pct': state.get('worst_drawdown_pct'),
        'total_trades': len(trades),
        'total_wins': sum(1 for t in trades if t['pnl_pct'] > 0),
        'total_losses': sum(1 for t in trades if t['pnl_pct'] < 0),
        'win_rate': (sum(1 for t in trades if t['pnl_pct'] > 0) / len(trades)) * 100 if trades else 0
    }
    with open('portfolio_state.json', 'w') as f:
        json.dump(portfolio, f, indent=2)

    print("Export complete: canonical_trades.csv, portfolio_state.json")

if __name__ == "__main__":
    audit_export()
