"""Alpha4 extended systems: regime, reality-gap, lifecycle, registry, betas.
ALPHA4-E001. Side effects isolated by conftest.
"""
import json
import pytest

import alpha4_dry_runner as A4


def _state(**kw):
    s = A4.default_state()
    s.update({'capital': 10.0, 'equity': 10.0, 'peak_equity': 10.0,
              'start_capital': 10.0, 'stake_pct': 0.12, 'leverage': 20.0})
    s.update(kw)
    return s


def _trade(pnl, reason='TIMEOUT'):
    return {'symbol': 'TSTUSDT', 'direction': 'long', 'entry_price': 100.0,
            'exit_price': 100.0, 'pnl_pct': pnl / 100.0, 'pnl_dollars': pnl,
            'reason': reason}


class TestRegime:
    def test_unknown_on_empty(self):
        r, c = A4.record_regime(_state())
        assert r == 'UNKNOWN' and c == 0.0

    def test_bull_on_rising(self):
        closes = [100.0 + i * 0.5 for i in range(60)]
        r, c = A4.record_regime(_state(), closes)
        assert r == 'BULL' and c > 0.5

    def test_bear_on_falling(self):
        closes = [130.0 - i * 0.5 for i in range(60)]
        r, c = A4.record_regime(_state(), closes)
        assert r == 'BEAR' and c > 0.5

    def test_sideways_on_flat(self):
        closes = [100.0 + (0.01 if i % 2 else -0.01) for i in range(60)]
        r, _ = A4.record_regime(_state(), closes)
        assert r in ('SIDEWAYS', 'VOLATILE', 'UNKNOWN')

    def test_persisted_on_state(self):
        s = _state()
        A4.record_regime(s, [100.0 + i * 0.5 for i in range(60)])
        assert s['regime'] == 'BULL'


class TestRealityGap:
    def test_insufficient_sample(self):
        g = A4.reality_gap(_state(trades=[_trade(0.1)] * 5))
        assert g['status'] == 'INSUFFICIENT'

    def test_normal_on_healthy(self):
        trades = [_trade(0.3)] * 20 + [_trade(-0.17)] * 10  # WR 67%, PF>1
        g = A4.reality_gap(_state(trades=trades, equity=10.5, peak_equity=10.5))
        assert g['status'] == 'NORMAL'

    def test_halt_on_red_dd(self):
        trades = [_trade(-0.17)] * 40
        g = A4.reality_gap(_state(trades=trades, equity=2.0, peak_equity=10.0))
        assert g['status'] == 'HALT'
        assert 'DD_RED' in g['flags']

    def test_no_halt_at_30pct_E010(self):
        trades = [_trade(-0.17)] * 40
        g = A4.reality_gap(_state(trades=trades, equity=7.0, peak_equity=10.0))
        assert 'DD_RED' not in g['flags']

    def test_caution_single_flag(self):
        trades = [_trade(-0.17)] * 35 + [_trade(0.3)] * 5  # WR 12.5% diverged
        g = A4.reality_gap(_state(trades=trades, equity=9.5, peak_equity=10.0))
        assert g['status'] in ('CAUTION', 'DEGRADING', 'HALT')


class TestLifecycle:
    def test_promote_demote(self):
        s = _state()
        assert A4._lifecycle_step(s, +1, via="test") is True
        assert s['lifecycle'] == 'PAPER'
        assert A4._lifecycle_step(s, -1, via="test") is True
        assert s['lifecycle'] == 'RESEARCH'

    def test_never_self_promotes_to_production(self):
        s = _state(lifecycle='LIMITED_CAPITAL')
        # stepping forward from LIMITED_CAPITAL goes to REDUCED, never PRODUCTION
        A4._lifecycle_step(s, +1, via="test")
        assert s['lifecycle'] != 'PRODUCTION'

    def test_production_frozen(self):
        s = _state(lifecycle='PRODUCTION')
        assert A4._lifecycle_step(s, +1, via="test") is False
        assert s['lifecycle'] == 'PRODUCTION'


class TestRegistry:
    def test_log_experiment_ids(self):
        eid1 = A4.log_experiment({'note': 't1'})
        eid2 = A4.log_experiment({'note': 't2'})
        assert eid1 == 'ALPHA4-X001'
        assert eid2 == 'ALPHA4-X002'

    def test_registry_is_jsonl(self):
        A4.log_experiment({'note': 't3'})
        with open(A4.DATA_DIR / 'alpha4_experiments.jsonl') as fh:
            lines = fh.readlines()
            rec = json.loads(lines[-1])
        assert rec['experiment_id'].startswith('ALPHA4-X')
        assert rec['config_epoch'] == 'ALPHA4-E011'


class TestBetas:
    def test_unknown_not_fabricated(self):
        b = A4.portfolio_betas(_state())
        assert b['btc_beta'] == 'UNKNOWN'
        assert b['market_beta'] == 'UNKNOWN'

    def test_direction_counts(self):
        s = _state(open_positions={'A': {'direction': 'long'},
                                   'B': {'direction': 'long'},
                                   'C': {'direction': 'short'}})
        b = A4.portfolio_betas(s)
        assert (b['longs'], b['shorts'], b['n_open']) == (2, 1, 3)
        assert b['direction_concentration'] == pytest.approx(0.667)


class TestClusterGovernor:
    def test_cluster_elevates_green_to_yellow(self):
        s = _state(trades=[_trade(-0.17)] * 18 + [_trade(0.3)] * 2)  # cluster 0.9, dd ~0
        s['equity'] = 10.0
        s['peak_equity'] = 10.0
        assert A4.governor_state(s) == 'YELLOW'


class TestParseKlines:
    def _row(self, o='100.0', c='101.0'):
        return [1700000000000, o, '102.0', '99.0', c, '12.5',
                1700000059999, 'x', 1, 'y', 'z', 'w']

    def test_error_dict_rejected_without_float_o(self):
        # testnet {"code":-1121,"msg":"Invalid symbol."} iterated as dict
        # yields keys; k[1] of 'code' is 'o' -> float('o') ValueError.
        bars, err = A4._parse_klines({"code": -1121, "msg": "Invalid symbol."})
        assert bars == []
        assert err is not None and '-1121' in err

    def test_non_list_rejected(self):
        bars, err = A4._parse_klines("oops")
        assert bars == [] and err is not None

    def test_valid_rows_parsed(self):
        bars, err = A4._parse_klines([self._row(), self._row()])
        assert err is None and len(bars) == 2
        assert bars[0]['close'] == 101.0 and bars[0]['close_time'] == 1700000059999

    def test_malformed_rows_skipped(self):
        bars, err = A4._parse_klines([self._row(), ['short'], self._row(o='bad')])
        assert err is None and len(bars) == 1


class TestEpochMigration:
    def test_stale_epoch_stamped_on_load(self, tmp_path, monkeypatch):
        import json
        saved = A4.default_state()
        saved.update({'config_epoch': 'ALPHA4-E001', 'equity': 10.05,
                      'capital': 10.05, 'total_trades': 7,
                      'stake_pct': 0.12, 'leverage': 20.0})
        f = tmp_path / 'alpha4_state.json'
        f.write_text(json.dumps(saved))
        monkeypatch.setattr(A4, 'STATE_FILE', f)
        monkeypatch.setattr(A4, 'DATA_DIR', tmp_path)
        s = A4.load_state(0.12, 20.0)
        assert s['config_epoch'] == A4.CONFIG_EPOCH
        assert 'ALPHA4-E001' in (s.get('epoch_history') or [])
        assert s['equity'] == 10.05 and s['total_trades'] == 7

    def test_current_epoch_noop(self, tmp_path, monkeypatch):
        import json
        saved = A4.default_state()
        saved.update({'stake_pct': 0.12, 'leverage': 20.0})
        f = tmp_path / 'alpha4_state.json'
        f.write_text(json.dumps(saved))
        monkeypatch.setattr(A4, 'STATE_FILE', f)
        monkeypatch.setattr(A4, 'DATA_DIR', tmp_path)
        s = A4.load_state(0.12, 20.0)
        assert s['config_epoch'] == A4.CONFIG_EPOCH
        assert (s.get('epoch_history') or []) == []


def _bars(n, close_fn, vol):
    return [{'open': c, 'high': c, 'low': c, 'close': c, 'volume': vol,
             'close_time': i} for i, c in enumerate(close_fn(n))]


class TestFeedLiveness:
    def test_live_feed_passes(self):
        bars = _bars(200, lambda n: [100.0 + (i % 50) * 0.1 for i in range(n)], 10.0)
        live, why = A4.feed_is_live(bars)
        assert live is True

    def test_flat_zero_volume_rejected(self):
        # VTHO-class phantom: one price, no volume
        bars = _bars(200, lambda n: [0.000758] * n, 0.0)
        live, why = A4.feed_is_live(bars)
        assert live is False and 'zero-volume' in why

    def test_short_history_rejected(self):
        bars = _bars(10, lambda n: [100.0 + i * 0.1 for i in range(n)], 5.0)
        live, _ = A4.feed_is_live(bars)
        assert live is False

    def test_load_purges_dead_history(self, tmp_path, monkeypatch):
        import json
        saved = A4.default_state()
        saved.update({'stake_pct': 0.12, 'leverage': 20.0,
                      'price_history': {
                          'DEADUSDT': _bars(200, lambda n: [1.0] * n, 0.0),
                          'LIVEUSDT': _bars(200, lambda n: [1.0 + (i % 60) * 0.05 for i in range(n)], 7.0),
                      }})
        f = tmp_path / 'alpha4_state.json'
        f.write_text(json.dumps(saved))
        monkeypatch.setattr(A4, 'STATE_FILE', f)
        monkeypatch.setattr(A4, 'DATA_DIR', tmp_path)
        s = A4.load_state(0.12, 20.0)
        assert s['price_history']['DEADUSDT'] == []
        assert len(s['price_history']['LIVEUSDT']) == 200


class TestPerfSlimdown:
    def test_compact_save_roundtrip(self, tmp_path, monkeypatch):
        f = tmp_path / 'alpha4_state.json'
        monkeypatch.setattr(A4, 'STATE_FILE', f)
        monkeypatch.setattr(A4, 'DATA_DIR', tmp_path)
        s = A4.default_state()
        s.update({'capital': 10.0, 'equity': 10.0, 'peak_equity': 10.0,
                  'start_capital': 10.0})
        A4.save_state(s, full=True)
        raw = f.read_text()
        assert '\n' not in raw.strip()
        assert json.loads(raw)['equity'] == 10.0

    def test_no_depth_fetch(self):
        import inspect
        src = inspect.getsource(A4.get_orderbook)
        assert '/depth' not in src
        assert 'bookTicker' in src


class TestRegimeWired:
    def test_run_cycle_sets_regime(self, tmp_path, monkeypatch):
        bars = [{'open': 100.0 + i * 0.2, 'high': 101.0, 'low': 99.0,
                 'close': 100.0 + i * 0.2, 'volume': 10.0,
                 'close_time': i} for i in range(200)]
        s = A4.default_state()
        s.update({'capital': 10.0, 'equity': 10.0, 'peak_equity': 10.0,
                  'start_capital': 10.0, 'stake_pct': 0.06,
                  'leverage': 20.0,
                  'price_history': {'PUMPUSDT': [dict(b) for b in bars],
                                    'EIGENUSDT': [dict(b) for b in bars]}})
        monkeypatch.setattr(A4, 'STATE_FILE', tmp_path / 's.json')
        monkeypatch.setattr(A4, 'DATA_DIR', tmp_path)
        monkeypatch.setattr(A4, 'ASSETS', ['PUMPUSDT', 'EIGENUSDT'])
        monkeypatch.setattr(A4, 'get_ohlcv',
                            lambda sym: dict(bars[-1]))
        monkeypatch.setattr(A4, 'get_orderbook', lambda sym: None)
        A4.run_cycle(s, None)
        assert s['regime'] in ('BULL', 'BEAR', 'SIDEWAYS', 'VOLATILE',
                               'TRANSITION', 'UNKNOWN')
        assert s['regime'] == 'BULL'  # steady +0.2 drift must classify
        assert s['regime_confidence'] > 0
