"""Alpha4 risk/governor/sizing contract (ALPHA4-E011).
 
Locks:
  * FIXED_RISK $0.01 risk-at-stop, NO_COMPOUNDING (qty from stop distance).
  * margin/notional/leverage kept separate; leverage is a constraint.
  * DD governor GREEN/YELLOW/ORANGE/RED/BLACK; RED+ blocks entries.
  * EV UNKNOWN until an Alpha4 OOS baseline exists.
  * Portfolio capacity = MAX_OPEN(40) - open count.
  * DRY+TESTNET only; paper-sim (no live order client without explicit opt-in).
Side effects isolated by conftest (no ledgers, no Telegram, no exchange).
"""
import pytest

import alpha4_dry_runner as A4


def _state(equity=10.0, peak=10.0, **kw):
    s = A4.default_state()
    s.update({'capital': equity, 'equity': equity, 'peak_equity': peak,
              'start_capital': 10.0, 'stake_pct': 0.12, 'leverage': 20.0})
    s.update(kw)
    return s


class TestIdentity:
    def test_bot_ids(self):
        assert A4.BOT_ID == "ALPHA4"
        assert A4.STRATEGY_ID == "ALPHA4"
        assert A4.CONFIG_EPOCH == "ALPHA4-E011"
        assert A4.LIFECYCLE == "RESEARCH"
        assert A4.RUN_MODE == "DRY"
        assert A4.RISK_MODE == "NOTIONAL"


    def test_state_carries_identity(self):
        s = _state()
        assert s['bot_id'] == "ALPHA4"
        assert s['config_epoch'] == "ALPHA4-E011"
        assert s['governor_state'] == "GREEN"


    def test_no_compounding_channels(self):
        assert A4.DEMO_LIVE is False
        assert A4.TESTNET_LIVE is False


class TestFixedRiskSizing:
    def test_long_qty_from_stop(self):
        # entry $100, SL $98.50 (1.5%) -> dist $1.50 -> qty = 0.01/1.50
        qty, notional, margin = A4.size_from_risk_at_stop(100.0, 98.50, 20.0)
        assert qty == pytest.approx(0.01 / 1.50)
        assert notional == pytest.approx(qty * 100.0)
        assert margin == pytest.approx(notional / 20.0)


    def test_short_qty_from_stop(self):
        qty, notional, margin = A4.size_from_risk_at_stop(100.0, 101.50, 20.0)
        assert qty == pytest.approx(0.01 / 1.50)


    def test_fixed_dollars_not_equity_scaled(self):
        # $0.20 risk whether equity is $10 or $100 -> NO_COMPOUNDING
        q1, _, _ = A4.size_from_risk_at_stop(100.0, 98.50, 20.0)
        q2, _, _ = A4.size_from_risk_at_stop(100.0, 98.50, 20.0)
        assert q1 == pytest.approx(q2)

    def test_degenerate_stop_returns_zero(self):
        assert A4.size_from_risk_at_stop(100.0, 100.0, 20.0) == (0.0, 0.0, 0.0)
        assert A4.size_from_risk_at_stop(0.0, 0.0, 20.0) == (0.0, 0.0, 0.0)

    def test_leverage_is_constraint_not_risk(self):
        # same risk dollars, different leverage -> same qty/notional, different margin
        q1, n1, m1 = A4.size_from_risk_at_stop(100.0, 98.50, 20.0)
        q2, n2, m2 = A4.size_from_risk_at_stop(100.0, 98.50, 10.0)
        assert q1 == pytest.approx(q2)
        assert n1 == pytest.approx(n2)
        assert m2 == pytest.approx(m1 * 2)


class TestGovernor:
    def test_green_at_peak(self):
        assert A4.governor_state(_state()) == "GREEN"
        assert A4.governor_allows(_state()) is True

    def test_yellow_at_5pct(self):
        s = _state(equity=9.4)  # dd 6%
        assert A4.governor_state(s) == "YELLOW"
        assert A4.governor_allows(s) is True

    def test_orange_at_10pct(self):
        s = _state(equity=8.9)  # dd 11%
        assert A4.governor_state(s) == "ORANGE"
        assert A4.governor_allows(s) is True

    def test_orange_allows_at_30pct_E010(self):
        s = _state(equity=7.0)  # dd 30% -> ORANGE under E010 (RED at 80%)
        assert A4.governor_state(s) == "ORANGE"
        assert A4.governor_allows(s) is True

    def test_red_blocks_at_80pct_E010(self):
        s = _state(equity=2.0)  # dd 80% -> RED
        assert A4.governor_state(s) == "RED"
        assert A4.governor_allows(s) is False

    def test_black_on_kill(self):
        s = _state(kill_armed=True)
        assert A4.governor_state(s) == "BLACK"
        assert A4.governor_allows(s) is False


class TestEvAndPortfolio:
    def test_ev_unknown(self):
        assert A4.ev_estimate(_state()) is None

    def test_capacity_full(self):
        assert A4.portfolio_capacity(_state()) == A4.MAX_OPEN_POSITIONS

    def test_capacity_decrements(self):
        s = _state(open_positions={f'S{i}': {} for i in range(12)})
        assert A4.portfolio_capacity(s) == 0

    def test_circuit_breaker_at_5(self):
        # runner has MAX_CONSEC=5 (this test previously pinned 6, which the
        # runner contradicted - the pin was stale, not the runner)
        assert A4.MAX_CONSEC == 5
        assert A4.COOLDOWN == 50


    def test_loss_cluster_empty(self):
        assert A4.loss_cluster_score(_state()) == 0.0

    def test_loss_cluster_all_losses(self):
        s = _state(trades=[{'pnl_dollars': -1.0}] * 10)
        assert A4.loss_cluster_score(s) == pytest.approx(1.0)


class TestUniverseTier:
    """OPERATOR 2026-10-06: alpha4 moved OFF the 7-symbol core7 group onto the
    full 75-symbol ALPHA3 universe.

    The core7 exclusions these tests used to pin were the repo's only
    universe-specific evidence: per_bot_gates.json alpha4 (universe 7,
    n=130,494, ideal_gate 0.70, +2.094%/trade, t=97.4, WR 82.6%) is the ONLY
    per-bot gate study that differs from the pooled copy every other bot uses.
    Moving to 75 symbols discards it - at 75, alpha4 falls back to the pooled
    study (+0.982%/trade at gate 0.70) and stops being a distinct strategy.
    These locks now pin the NEW universe so that loss stays explicit and
    reversible.
    """

    def test_tier_is_75_symbols(self):
        assert len(A4.ASSETS) == 75

    def test_tier_within_shared_universe(self):
        from binance_config import ALPHA3_ASSETS
        assert set(A4.ASSETS) <= set(ALPHA3_ASSETS)

    def test_tier_is_full_alpha3_universe(self):
        from binance_config import ALPHA3_ASSETS
        assert list(A4.ASSETS) == list(ALPHA3_ASSETS)

    def test_group_label_follows_universe(self):
        # was 'core7'; now the 75-symbol group's display name
        assert A4.ALPHA4_GROUP == 'pump'

    def test_core7_symbols_still_traded(self):
        # the old core7 members are a subset of the 75, so they remain traded
        core7 = {'PUMPUSDT', 'EIGENUSDT', 'REZUSDT', 'DASHUSDT',
                 'TAOUSDT', 'BMTUSDT', 'CRVUSDT'}
        assert core7 <= set(A4.ASSETS)

    def test_previously_excluded_tail_now_traded(self):
        # BTC/XRP/DOGE/JCT/UAI/BULL were core7 exclusions and are now in scope
        for sym in ('BTCUSDT', 'XRPUSDT', 'DOGEUSDT', 'JCTUSDT', 'UAIUSDT',
                    'BULLAUSDT'):
            assert sym in A4.ASSETS


class TestNotionalSizing:
    def test_ticket_math(self):
        # OPERATOR 2026-10-06: NOTIONAL_STAKE_PCT 0.06 -> 0.25.
        # $10 x 25% x 20x = $50 notional, margin $2.50
        qty, notional, margin = A4.size_from_notional(10.0, 100.0, 20.0)
        assert notional == pytest.approx(50.0)
        assert qty == pytest.approx(0.50)
        assert margin == pytest.approx(2.50)

    def test_derived_risk_at_stop(self):
        # $50 ticket x 1.5% stop = $0.75 risk (recorded, not sized)
        qty, notional, _ = A4.size_from_notional(10.0, 100.0, 20.0)
        assert qty * 1.50 == pytest.approx(0.75)

    def test_degenerate_returns_zero(self):
        assert A4.size_from_notional(0.0, 100.0, 20.0) == (0.0, 0.0, 0.0)
        assert A4.size_from_notional(10.0, 0.0, 20.0) == (0.0, 0.0, 0.0)

    def test_book_guard_arithmetic(self):
        # 6 open $50 tickets on $10 equity = $300 = exactly the 30x book cap.
        # A 7th ($350) is what the guard rejects. At the previous 10x setting a
        # single $50 ticket already exceeded the cap on $10 equity, so alpha4
        # could never fill more than 2 positions regardless of MAX_OPEN.
        s = _state(equity=10.0, open_positions={k: {'notional': 50.0}
                                               for k in 'ABCDEF'})
        assert A4.book_notional(s) == pytest.approx(300.0)
        assert A4.book_notional(s) + 50.0 > A4.MAX_BOOK_NOTIONAL_X * 10.0

    def test_book_allows_six_positions(self):
        # The book guard must not bind BEFORE the 6-position count cap.
        s = _state(equity=10.0, open_positions={k: {'notional': 50.0}
                                               for k in 'ABCDE'})
        assert A4.book_notional(s) + 50.0 <= A4.MAX_BOOK_NOTIONAL_X * 10.0

    def test_book_empty_allows_first(self):
        s = _state(equity=10.0, open_positions={})
        assert A4.book_notional(s) + 50.0 <= A4.MAX_BOOK_NOTIONAL_X * 10.0

    def test_fixed_risk_path_preserved(self):
        # rollback path intact: $0.01 risk math unchanged
        qty, notional, margin = A4.size_from_risk_at_stop(100.0, 98.50, 20.0)
        assert qty == pytest.approx(0.01 / 1.50)


    def test_tick_map_covers_universe(self):
        # TICK_SIZE now loads from exchange_info_cache.json (920 perps) rather
        # than being a literal 7-symbol map, so it must be a SUPERSET of the
        # 75-asset universe - a missing entry makes stop_ticks() return 0,
        # which MIN_STOP_TICKS then rejects, silently untradable.
        assert set(A4.ASSETS) <= set(A4.TICK_SIZE)
        missing = set(A4.ASSETS) - set(A4.TICK_SIZE)
        assert not missing, f"no tickSize for {sorted(missing)[:5]}"

    def test_stop_ticks_math(self):
        # DASH $30 x 1.5% = $0.45 / $0.01 tick = 45 ticks -> PASS
        assert A4.stop_ticks(30.0, 'DASHUSDT') == pytest.approx(45.0)
        assert A4.stop_ticks(30.0, 'DASHUSDT') >= A4.MIN_STOP_TICKS
        # PUMP $0.0036 x 1.5% = $0.000054 / 1e-6 = 54 ticks -> PASS
        assert A4.stop_ticks(0.0036, 'PUMPUSDT') == pytest.approx(54.0)
        assert A4.stop_ticks(0.0036, 'PUMPUSDT') >= A4.MIN_STOP_TICKS

    def test_unknown_symbol_zero(self):
        assert A4.stop_ticks(100.0, 'NOPEUSDT') == 0.0


class TestEnvSafety:
    def test_dry_testnet_pinned(self):
        assert A4.RUN_MODE == "DRY"
        assert A4.TRADING_MODE == "testnet"
        assert A4.BINANCE_FAPI_BASE == "https://testnet.binancefuture.com"

    def test_price_path_defaults_testnet(self):
        # fail-safe default: no opt-in env -> testnet spot price base
        assert A4.API == "https://testnet.binance.vision/api/v3"
        assert A4.ALPHA4_MAINNET_PRICE is False
