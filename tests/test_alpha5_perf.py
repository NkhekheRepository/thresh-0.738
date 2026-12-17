"""Alpha5 O-0 perf work: compact saves, trades cap, tape-first klines.
No network, no production files (tmp dirs + monkeypatch).
"""
import json

import alpha5_dry_runner as R5


def _state(**kw):
    s = R5.default_state()
    s.update({'capital': 10.0, 'equity': 10.0, 'peak_equity': 10.0,
              'start_capital': 10.0, 'stake_pct': 0.12, 'leverage': 20.0})
    s.update(kw)
    return s


class TestCompactSave:
    def test_roundtrip_compact(self, tmp_path, monkeypatch):
        f = tmp_path / 'alpha5_state.json'
        monkeypatch.setattr(R5, 'STATE_FILE', f)
        monkeypatch.setattr(R5, 'DATA_DIR', tmp_path)
        R5.save_state(_state(), full=True)
        raw = f.read_text()
        assert '\n' not in raw.strip()  # compact: no indent
        assert json.loads(raw)['equity'] == 10.0

    def test_trades_cap_and_marker(self, tmp_path, monkeypatch):
        f = tmp_path / 'alpha5_state.json'
        monkeypatch.setattr(R5, 'STATE_FILE', f)
        monkeypatch.setattr(R5, 'DATA_DIR', tmp_path)
        s = _state(trades=[{'pnl_dollars': 0.1}] * 250,
                   total_trades=250, total_wins=250, total_losses=0)
        R5.save_state(s, full=True)
        assert len(s['trades']) == 200
        assert s['_trades_capped'] is True

    def test_backfill_skipped_when_capped(self, tmp_path, monkeypatch):
        f = tmp_path / 'alpha5_state.json'
        saved = _state(trades=[{'pnl_dollars': 0.1}] * 200,
                       total_trades=500, total_wins=400, total_losses=100)
        saved['_trades_capped'] = True
        saved['stake_pct'] = 0.12
        saved['leverage'] = 20.0
        f.write_text(json.dumps(saved))
        monkeypatch.setattr(R5, 'STATE_FILE', f)
        monkeypatch.setattr(R5, 'DATA_DIR', tmp_path)
        s = R5.load_state(0.12, 20.0)
        assert (s['total_trades'], s['total_wins'], s['total_losses']) == (500, 400, 100)


class TestTapeFirst:
    def test_uses_fresh_tape(self, monkeypatch):
        import time
        snap = {'ohlcv': {'open': 1.0, 'high': 1.0, 'low': 1.0,
                          'close': 2.0, 'volume': 5.0, 'close_time': 99},
                'ts': time.time()}
        monkeypatch.setattr(R5._tape, 'load_tape', lambda sym: snap)
        assert R5.get_ohlcv('TSTUSDT')['close'] == 2.0

    def test_stale_tape_falls_back(self, monkeypatch):
        import time
        snap = {'ohlcv': {'close': 2.0}, 'ts': time.time() - 3600}
        monkeypatch.setattr(R5._tape, 'load_tape', lambda sym: snap)

        class _R:
            status_code = 200

            def json(self):
                return [[0, '1.0', '1.0', '1.0', '3.0', '1.0', 100]]

        monkeypatch.setattr(R5._HTTP, 'get', lambda *a, **k: _R())
        assert R5.get_ohlcv('TSTUSDT')['close'] == 3.0

    def test_no_depth_fetch(self):
        import inspect
        src = inspect.getsource(R5.get_orderbook)
        assert '/depth' not in src
        assert 'bookTicker' in src
