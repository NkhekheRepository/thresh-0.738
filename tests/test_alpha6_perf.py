"""Alpha6 O-0 perf work: compact saves, trades cap, no depth fetch.
No network, no production files (tmp dirs + monkeypatch).
"""
import json

import alpha6_dry_runner as R6


def _state(**kw):
    s = R6.default_state()
    s.update({'capital': 10.0, 'equity': 10.0, 'peak_equity': 10.0,
              'start_capital': 10.0, 'stake_pct': 0.12, 'leverage': 20.0})
    s.update(kw)
    return s


class TestCompactSave:
    def test_roundtrip_compact(self, tmp_path, monkeypatch):
        f = tmp_path / 'alpha6_state.json'
        monkeypatch.setattr(R6, 'STATE_FILE', f)
        monkeypatch.setattr(R6, 'DATA_DIR', tmp_path)
        R6.save_state(_state(), full=True)
        raw = f.read_text()
        assert '\n' not in raw.strip()
        assert json.loads(raw)['equity'] == 10.0

    def test_trades_cap_and_backfill_guard(self, tmp_path, monkeypatch):
        f = tmp_path / 'alpha6_state.json'
        monkeypatch.setattr(R6, 'STATE_FILE', f)
        monkeypatch.setattr(R6, 'DATA_DIR', tmp_path)
        s = _state(trades=[{'pnl_dollars': 0.1}] * 250,
                   total_trades=250, total_wins=250, total_losses=0)
        R6.save_state(s, full=True)
        assert len(s['trades']) == 200 and s['_trades_capped'] is True
        # reload keeps counters (backfill must not undercount capped lists)
        R6.save_state(s, full=True)
        s2 = R6.load_state(0.12, 20.0)
        assert (s2['total_trades'], s2['total_wins']) == (250, 250)

    def test_no_depth_fetch(self):
        import inspect
        src = inspect.getsource(R6.get_orderbook)
        assert '/depth' not in src
        assert 'bookTicker' in src
