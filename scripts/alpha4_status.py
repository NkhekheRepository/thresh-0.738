#!/usr/bin/env python3
"""Alpha4 status exporter (§39): single JSON snapshot of canonical state for
the external web dashboard (web_dashboard/ lives outside this repo — this file
is the interface; no cross-repo edits). Consumers poll this file, never the
live state (avoids truncated-read races; writer uses atomic replace).

Usage: python scripts/alpha4_status.py [--out dry_data/alpha4_status.json]
"""
import sys
import json
import tempfile
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.environ.setdefault('TRADING_MODE', 'testnet')
os.environ.setdefault('BINANCE_USE_LIVE', 'false')

STATE = BASE / 'dry_data' / 'alpha4_state.json'


def snapshot():
    try:
        import alpha4_dry_runner as A4
    except SystemExit:
        return {'bot_id': 'ALPHA4', 'status': 'RUNNER_ACTIVE_ELSEWHERE'}
    if not STATE.exists():
        return {'bot_id': 'ALPHA4', 'status': 'NO_BASELINE_YET'}
    s = json.loads(STATE.read_text())
    trades = s.get('trades', [])
    wins = sum(1 for t in trades if t.get('pnl_dollars', 0) > 0)
    n = len(trades)
    return {
        'bot_id': 'ALPHA4', 'strategy_id': 'ALPHA4',
        'config_epoch': s.get('config_epoch', 'ALPHA4-E001'),
        'lifecycle': s.get('lifecycle', 'RESEARCH'),
        'run_mode': 'DRY', 'environment': 'TESTNET',
        'equity': round(s.get('equity', 10.0), 2),
        'net_pnl': round(s.get('equity', 10.0) - s.get('start_capital', 10.0), 2),
        'trades': n, 'wins': wins,
        'wr': round(100 * wins / n, 1) if n else 0.0,
        'current_dd': round(A4.current_drawdown(s), 4),
        'worst_dd': round(s.get('worst_drawdown_pct', 0.0), 4),
        'open_positions': list((s.get('open_positions', {}) or {}).keys()),
        'gross_exposure': 'UNKNOWN',
        'risk_budget': A4.RISK_FIXED_DOLLARS,
        'portfolio_capacity': A4.portfolio_capacity(s),
        'governor_state': A4.governor_state(s),
        'loss_cluster': A4.loss_cluster_score(s),
        'reality_gap': A4.reality_gap(s)['status'],
        'regime': s.get('regime', 'UNKNOWN'),
        'model_version': 'meta_labeler.joblib',
        'config_epoch_active': s.get('config_epoch', 'ALPHA4-E001'),
    }


def main():
    out = Path(sys.argv[sys.argv.index('--out') + 1]) if '--out' in sys.argv else (BASE / 'dry_data' / 'alpha4_status.json')
    snap = snapshot()
    fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix='.alpha4_status.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(snap, fh, indent=2)
        os.replace(tmp, out)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    print(json.dumps(snap, indent=2))


if __name__ == '__main__':
    main()
