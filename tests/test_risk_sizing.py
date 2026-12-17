"""Risk sizing: DD-scaled stake, per-trade risk cap, and halt gate.

Locks the 12% x 20x risk contract (user decision 2026-09-14):
  * effective_stake_pct: full base at dd=0, linear ramp to RISK_STAKE_FLOOR
    (5%) at RISK_DD_WARN (5% DD).
  * capped_stake_pct: worst-case SL loss stays within RISK_MAX_TRADE_RISK
    (4% of equity). 12% x 20x @ SL 1.5% = 3.6% -> passes uncapped.
   * entries_halted: DISABLED by user directive 2026-09-15
     (RISK_DD_CRITICAL = 10.0 = 1000% DD, never reached in practice);
     exits always resolve. The gate mechanism is still covered via
     monkeypatched threshold (see test_halt_mechanism_intact).

Side effects are isolated by conftest (no Telegram, no ledgers, no exchange).
"""

import pytest

import alpha3_dry_runner as R
import alpha4_dry_runner as A4


def _risk_state(capital=100.0, peak=100.0, equity=100.0,
                stake=0.12, lev=20.0):
    s = R.default_state()
    s.update({
        'capital': capital, 'equity': equity,
        'peak_equity': peak, 'start_capital': capital,
        'stake_pct': stake, 'leverage': lev,
    })
    return s


class TestCurrentDrawdown:
    def test_zero_at_peak(self):
        assert R.current_drawdown(_risk_state()) == pytest.approx(0.0)

    def test_five_percent(self):
        assert R.current_drawdown(_risk_state(equity=95.0)) == pytest.approx(0.05)

    def test_never_negative_above_peak(self):
        assert R.current_drawdown(_risk_state(equity=110.0)) == pytest.approx(0.0)


class TestEffectiveStake:
    def test_full_stake_at_zero_dd(self):
        assert R.effective_stake_pct(_risk_state()) == pytest.approx(0.12)

    def test_linear_ramp(self):
        # dd=2.5% -> scale 0.5 -> 0.06
        assert R.effective_stake_pct(_risk_state(equity=97.5)) == pytest.approx(0.06)

    def test_floor_at_warn_level(self):
        # dd=5% -> raw scale 0 -> floor 5%
        assert R.effective_stake_pct(_risk_state(equity=95.0)) == pytest.approx(0.05)

    def test_floor_holds_beyond_warn(self):
        assert R.effective_stake_pct(_risk_state(equity=80.0)) == pytest.approx(0.05)

    def test_respects_state_base(self):
        assert R.effective_stake_pct(_risk_state(stake=0.10)) == pytest.approx(0.10)

    def test_floor_never_lifts_small_base(self):
        # base 0.03 is already below the 5% floor -> stays 0.03 at dd=0
        assert R.effective_stake_pct(_risk_state(stake=0.03)) == pytest.approx(0.03)


class TestStakeCap:
    def test_live_sizing_passes_uncapped(self):
        # 12% x 20x @ SL 1.5% risks 3.6% < 4% cap -> untouched
        assert R.capped_stake_pct(_risk_state(), 20.0) == pytest.approx(0.12)

    def test_high_stake_gets_capped(self):
        # 20% x 20x @ SL 1.5% risks 6% > 4% cap -> 0.04/0.3
        assert R.capped_stake_pct(_risk_state(stake=0.20), 20.0) == pytest.approx(0.04 / 0.3)

    def test_cap_applies_after_dd_scaling(self):
        # dd=5% scales 0.12 -> floor 0.05, cap 0.1333 does not bind
        assert R.capped_stake_pct(_risk_state(equity=95.0), 20.0) == pytest.approx(0.05)

    def test_cap_respects_leverage(self):
        # lower leverage -> looser cap: 0.04/(0.015*10) = 0.2667
        assert R.capped_stake_pct(_risk_state(), 10.0) == pytest.approx(0.12)


class TestEntriesHalted:
    def test_open_at_zero_dd(self):
        assert R.entries_halted(_risk_state()) is False

    def test_open_at_warn_dd(self):
        assert R.entries_halted(_risk_state(equity=95.0)) is False

    def test_open_below_critical_dd(self):
        assert R.entries_halted(_risk_state(equity=90.0)) is False

    def test_disabled_at_total_ruin(self):
        # Halt DISABLED (user directive 2026-09-15): even dd=100% does not halt.
        assert R.RISK_DD_CRITICAL == pytest.approx(10.0)
        assert R.entries_halted(_risk_state(equity=0.0)) is False

    def test_disabled_beyond_total_ruin(self):
        assert R.entries_halted(_risk_state(equity=-1.0)) is False

    def test_halt_mechanism_intact(self, monkeypatch):
        # The gate itself still functions if a threshold is ever re-enabled.
        monkeypatch.setattr(R, "RISK_DD_CRITICAL", 1.00)
        assert R.entries_halted(_risk_state(equity=0.0)) is True
        assert R.entries_halted(_risk_state(equity=50.0)) is False

    def test_halt_blocks_entries_but_cycle_runs(self, monkeypatch):
        # Halt DISABLED: dd=100% no longer blocks entries. Use a re-enabled
        # threshold to prove the gate mechanism still blocks entries but exits run.
        monkeypatch.setattr(R, "RISK_DD_CRITICAL", 1.00)
        sym = "BTRUSDT"
        state = _risk_state(capital=100.0, peak=100.0, equity=0.0)
        bar = {"open": 100.0, "high": 100.0, "low": 100.0,
               "close": 100.0, "volume": 1000.0, "close_time": 0}
        hist = []
        for j in range(R.WARMUP + 10):
            c = 80.0 + j * 0.1
            hist.append({"open": c, "high": c, "low": c,
                         "close": c, "volume": 1000.0, "close_time": j})
        state["price_history"][sym] = hist
        monkeypatch.setattr(R, "ASSETS", [sym])
        monkeypatch.setattr(R, "DEMO_LIVE", False)
        monkeypatch.setattr(R, "get_ohlcv", lambda s: dict(bar))
        monkeypatch.setattr(R, "get_orderbook", lambda s: None)
        R.run_cycle(state, meta_model=None)
        assert state["open_positions"] == {}
        assert state["total_trades"] == 0

    def test_dd_scaled_sizing_flows_to_notional(self, monkeypatch):
        # dd=2.5% -> effective stake 0.06 -> notional 100*0.06*20 = 120
        sym = "BTRUSDT"
        state = _risk_state(capital=100.0, peak=100.0, equity=97.5)
        hist = []
        for j in range(R.WARMUP + 10):
            c = 80.0 + j * 0.1
            hist.append({"open": c, "high": c, "low": c,
                         "close": c, "volume": 1000.0, "close_time": j})
        state["price_history"][sym] = hist
        monkeypatch.setattr(R, "ASSETS", [sym])
        monkeypatch.setattr(R, "DEMO_LIVE", False)
        monkeypatch.setattr(R, "get_ohlcv", lambda s: {
            "open": 100, "high": 100, "low": 100, "close": 100,
            "volume": 1.0, "close_time": 900000})
        monkeypatch.setattr(R, "get_orderbook", lambda s: None)
        R.run_cycle(state, meta_model=None)
        pos = state["open_positions"][sym]
        assert pos["notional"] == pytest.approx(100.0 * 0.06 * 20.0)

    def test_alpha3_position_carries_entry_regime(self, monkeypatch):
        # Regime recorded at entry must flow into the open position (proof-5):
        # whatever classify() emits, the ledger stamps the trade with it.
        sym = "BTRUSDT"
        state = _risk_state(capital=100.0, equity=100.0)
        hist = []
        for j in range(R.WARMUP + 10):
            c = 80.0 + j * 0.1
            hist.append({"open": c, "high": c, "low": c,
                         "close": c, "volume": 1000.0, "close_time": j})
        state["price_history"][sym] = hist
        monkeypatch.setattr(R, "ASSETS", [sym])
        monkeypatch.setattr(R, "DEMO_LIVE", False)
        monkeypatch.setattr(R, "get_ohlcv", lambda s: {
            "open": 100, "high": 100, "low": 100, "close": 100,
            "volume": 1.0, "close_time": 900000})
        monkeypatch.setattr(R, "get_orderbook", lambda s: None)
        R.run_cycle(state, meta_model=None)
        pos = state["open_positions"][sym]
        assert state["regime"] in ("BULL", "BEAR", "SIDEWAYS", "VOLATILE",
                                   "TRANSITION")
        assert pos["entry_regime"] == state["regime"]

    def test_alpha3_log_trade_writes_regime_column(self, tmp_path):
        import csv
        monkeypatch_file = tmp_path / "trades.csv"
        state = _risk_state()
        state["total_trades"] = 1
        state["total_wins"] = 1
        state["equity"] = 100.0
        # R.TRADE_LOG must point at tmp for this test (conftest already isolates;
        # override only the log path so we can read the freshly written file).
        orig = R.TRADE_LOG
        try:
            R.TRADE_LOG = monkeypatch_file
            t = {
                "exit_time": "2026-09-17T00:00:00", "symbol": "BTRUSDT",
                "direction": "long", "entry_price": 100.0, "exit_price": 101.0,
                "resolve": "TP", "pnl_pct": 0.01, "pnl_dollars": 1.0,
                "reason": "TP", "entry_time": "2026-09-17T00:00:00",
                "probability": 0.6, "regime": "BULL",
            }
            R.log_trade(t, state)
        finally:
            R.TRADE_LOG = orig
        with open(monkeypatch_file, newline="") as fh:
            rows = list(csv.reader(fh))
        assert rows[0][-1] == "regime"
        assert rows[1][-1] == "BULL"


class TestAlpha4NotionalClamp:
    """E009 NOTIONAL sizing honours the 4%-at-stop contract after the audit
    finding that an explicit `base` was never passed into the cap (lev 20
    passes; higher leverage clamps the stake so risk-at-stop <= 4% of equity)."""

    def _a4_state(self):
        s = A4.default_state()
        s.update({'capital': 10.0, 'equity': 10.0, 'peak_equity': 10.0,
                  'start_capital': 10.0, 'stake_pct': 0.12, 'leverage': 20.0})
        return s

    def test_e009_lev20_uncapped(self):
        stk = A4.capped_stake_pct(self._a4_state(), 20.0,
                                  base=A4.NOTIONAL_STAKE_PCT)
        assert stk == pytest.approx(A4.NOTIONAL_STAKE_PCT)
        _, n, _ = A4.size_from_notional(10.0, 100.0, 20.0, stk)
        assert n == pytest.approx(12.0)  # ~$12 ticket (E009)
        assert n * 0.015 / 10.0 == pytest.approx(0.018)  # 1.8% at-stop

    def test_high_leverage_binds_to_4pct(self):
        stk = A4.capped_stake_pct(self._a4_state(), 50.0,
                                  base=A4.NOTIONAL_STAKE_PCT)
        assert stk == pytest.approx(0.04 / (0.015 * 50.0))
        _, n, _ = A4.size_from_notional(10.0, 100.0, 50.0, stk)
        assert n * 0.015 / 10.0 == pytest.approx(0.04)

    def test_default_base_still_effective_stake(self):
        # Backward-compat: base=None keeps the old effective_stake semantics.
        s = self._a4_state()
        assert A4.capped_stake_pct(s, 20.0) == pytest.approx(0.12)
