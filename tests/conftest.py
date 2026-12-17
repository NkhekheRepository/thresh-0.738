"""Shared fixtures for Alpha 3 / 4 / 5 / 6 / 7 / 8 test suites."""
import os
import tempfile
import warnings

# HARD GATE: the test process may never see a live-trading environment.
# alpha4_dry_runner enforces DRY+TESTNET at import (fail-closed); without these
# pins, a dev .env (USE_LIVE=true) or run_tests.ps1 would kill collection.
os.environ['TRADING_MODE'] = 'testnet'
os.environ['BINANCE_USE_LIVE'] = 'false'
os.environ['BINANCE_USE_TESTNET'] = 'true'
os.environ['ALPHA4_TESTNET_LIVE'] = 'false'
os.environ['BINANCE_DEMO_LIVE'] = 'false'

# HARD GATE: RSI-X persistence stores must be redirected before any
# src.core.observability import happens. observability.py builds a
# module-level singleton at import time, so patching paths afterwards is
# too late: the constructor would already have read (and may write)
# production observability_data/, agent_memory/, performance_tracker/.
# Must be set at module scope, before any test module imports src.core.
_RSIX_TEST_ROOT = tempfile.mkdtemp(prefix='rsix_test_store_')
os.environ['RSIX_STORAGE_ROOT'] = _RSIX_TEST_ROOT

import numpy as np
import pytest


@pytest.fixture(scope='session', autouse=True)
def assert_no_production_rsix_writes():
    """Verify the suite never touched the real RSI-X stores.

    Snapshots mtimes of the production stores at session start and
    compares at teardown.

    The authoritative guarantee is the RSIX_STORAGE_ROOT redirect set
    above: every RSI-X store the test process constructs is pointed at a
    temp dir, so test code has no path to production. This fixture is a
    belt-and-braces check on top of that.

    Caveat: while the live stack is up, `unified_runner.py` and the LLM
    experiment legitimately write performance_tracker/tracker.json and
    observability_data/* on their own cadence, so a naive mtime diff
    false-positives. When such a process is detected the result is
    reported as a warning instead of failing the session; in CI (no live
    bots) the assertion stays strict.
    """
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    prod_dirs = {
        'agent_memory': os.path.join(repo_root, 'agent_memory'),
        'performance_tracker': os.path.join(repo_root, 'performance_tracker'),
        'observability_data': os.path.join(repo_root, 'observability_data'),
    }

    def snapshot():
        state = {}
        for label, path in prod_dirs.items():
            if not os.path.isdir(path):
                state[label] = None
                continue
            marks = []
            for root, _dirs, files in os.walk(path):
                for name in files:
                    full = os.path.join(root, name)
                    try:
                        marks.append((full, os.path.getmtime(full), os.path.getsize(full)))
                    except OSError:
                        pass
            state[label] = sorted(marks)
        return state

    def live_rsix_writer_running():
        """True when a live stack process that writes the prod stores is up.

        Must inspect command lines (tasklist only reports image names), so
        shell out to PowerShell CIM. Names checked are the processes that
        legitimately write performance_tracker/ and observability_data/.
        """
        try:
            import subprocess
            script = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
                      "| Select-Object -ExpandProperty CommandLine")
            out = subprocess.run(['powershell', '-NoProfile', '-Command', script],
                                 capture_output=True, text=True, timeout=60).stdout.lower()
        except Exception:
            return False
        markers = ('unified_runner', 'run_universal', 'web\\server.py',
                   'web/server.py', 'pricefeed')
        return any(m in out for m in markers)

    before = snapshot()
    yield
    after = snapshot()

    leaked = []
    for label in prod_dirs:
        b = before[label]
        a = after[label]
        if b is None and a is None:
            continue
        b_map = {m[0]: (m[1], m[2]) for m in (b or [])}
        a_map = {m[0]: (m[1], m[2]) for m in (a or [])}
        changed = [p for p, v in a_map.items() if b_map.get(p) != v]
        if changed:
            leaked.append(f"{label}: {len(changed)} file(s), e.g. "
                          f"{os.path.relpath(changed[0], repo_root)}")
    if not leaked:
        return
    detail = ("Production RSI-X stores changed during the session: "
              + "; ".join(leaked))
    if live_rsix_writer_running():
        warnings.warn(detail + " — attributed to live stack processes, "
                             "not to the test suite (RSIX_STORAGE_ROOT redirect "
                             "still in force for all test code).")
        return
    raise AssertionError(detail)




@pytest.fixture(autouse=True)
def isolate_alpha4_side_effects(tmp_path, monkeypatch):
    """HARD GATE: no Alpha 4 test may write production ledgers or send Telegram.

    Mirrors the Alpha 3 isolation incident 2026-08-25: redirect every Alpha 4
    side-effect sink (state/ledger/log/command/kill files and Telegram notify +
    audit) to tmp_path. Tests that need specific paths keep their own
    monkeypatches (applied after this autouse fixture, so theirs win).
    """
    try:
        import alpha4_dry_runner as R4
    except (ModuleNotFoundError, SystemExit):
        # SystemExit: alpha4 fail-closes at import when BINANCE_USE_LIVE is set
        # (forced by alpha7/8/X module imports in the same process). Treat as
        # unavailable: nothing to isolate for a module that refuses to load.
        # alpha4_dry_runner is not committed in this checkout — nothing to
        # isolate; the Alpha 3 fixture below still guards all shared sinks.
        R4 = None
    if R4 is None:
        yield
        return

    # DATA_DIR is where save_state creates its atomic .tmp file (then
    # os.replace to STATE_FILE). Pinning it is mandatory or a save would drop a
    # .alpha4_state.*.tmp into production dry_data/.
    monkeypatch.setattr(R4, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(R4, 'KILL_LOG', tmp_path / 'alpha4_kill_log.csv')
    monkeypatch.setattr(R4, 'TRADE_LOG', tmp_path / 'alpha4_trades.csv')
    monkeypatch.setattr(R4, 'EQUITY_LOG', tmp_path / 'alpha4_equity.csv')
    monkeypatch.setattr(R4, 'STATE_FILE', tmp_path / 'alpha4_state.json')
    monkeypatch.setattr(R4, 'CMD_FILE', tmp_path / 'alpha4_cmd.json')
    monkeypatch.setattr(R4, 'KILL_FILE', tmp_path / 'alpha4_kill.flag')
    monkeypatch.setattr(R4, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R4, 'log_event', lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def isolate_alpha5_side_effects(tmp_path, monkeypatch):
    """HARD GATE: no Alpha 5 test may write production ledgers or send Telegram.

    Same contract as the Alpha 3 / Alpha 4 fixtures: redirect every Alpha 5
    side-effect sink (state/ledger/log/command/kill files and Telegram notify +
    audit) to tmp_path.
    """
    try:
        import alpha5_dry_runner as R5
    except ModuleNotFoundError:
        R5 = None
    if R5 is None:
        yield
        return

    monkeypatch.setattr(R5, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(R5, 'KILL_LOG', tmp_path / 'alpha5_kill_log.csv')
    monkeypatch.setattr(R5, 'TRADE_LOG', tmp_path / 'alpha5_trades.csv')
    monkeypatch.setattr(R5, 'EQUITY_LOG', tmp_path / 'alpha5_equity.csv')
    monkeypatch.setattr(R5, 'STATE_FILE', tmp_path / 'alpha5_state.json')
    monkeypatch.setattr(R5, 'CMD_FILE', tmp_path / 'alpha5_cmd.json')
    monkeypatch.setattr(R5, 'KILL_FILE', tmp_path / 'alpha5_kill.flag')
    monkeypatch.setattr(R5, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R5, 'log_event', lambda *a, **k: None)
    for _fn in ('notify_trade_open', 'notify_trade_close',
                'notify_circuit_breaker', 'notify_daily_summary'):
        if hasattr(R5, _fn):
            monkeypatch.setattr(R5, _fn, lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def isolate_alpha6_side_effects(tmp_path, monkeypatch):
    """HARD GATE: no Alpha 6 test may write production ledgers or send Telegram.

    Same contract as the Alpha 3 / Alpha 4 / Alpha 5 fixtures: redirect every
    Alpha 6 side-effect sink (state/ledger/log/command/kill files and Telegram
    notify + audit) to tmp_path.
    """
    try:
        import alpha6_dry_runner as R6
    except ModuleNotFoundError:
        R6 = None
    if R6 is None:
        yield
        return

    monkeypatch.setattr(R6, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(R6, 'KILL_LOG', tmp_path / 'alpha6_kill_log.csv')
    monkeypatch.setattr(R6, 'TRADE_LOG', tmp_path / 'alpha6_trades.csv')
    monkeypatch.setattr(R6, 'EQUITY_LOG', tmp_path / 'alpha6_equity.csv')
    monkeypatch.setattr(R6, 'STATE_FILE', tmp_path / 'alpha6_state.json')
    monkeypatch.setattr(R6, 'CMD_FILE', tmp_path / 'alpha6_cmd.json')
    monkeypatch.setattr(R6, 'KILL_FILE', tmp_path / 'alpha6_kill.flag')
    monkeypatch.setattr(R6, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R6, 'log_event', lambda *a, **k: None)
    for _fn in ('notify_trade_open', 'notify_trade_close',
                'notify_circuit_breaker', 'notify_daily_summary'):
        if hasattr(R6, _fn):
            monkeypatch.setattr(R6, _fn, lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def isolate_alpha7_side_effects(tmp_path, monkeypatch):
    """HARD GATE: no Alpha 7 test may write production ledgers or send Telegram.

    Same contract as the other alpha fixtures: redirect every Alpha 7
    side-effect sink (state/ledger/log/command/kill files and Telegram notify +
    audit) to tmp_path.
    """
    try:
        import alpha7_dry_runner as R7
    except ModuleNotFoundError:
        R7 = None
    if R7 is None:
        yield
        return

    monkeypatch.setattr(R7, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(R7, 'KILL_LOG', tmp_path / 'alpha7_kill_log.csv')
    monkeypatch.setattr(R7, 'TRADE_LOG', tmp_path / 'alpha7_trades.csv')
    monkeypatch.setattr(R7, 'EQUITY_LOG', tmp_path / 'alpha7_equity.csv')
    monkeypatch.setattr(R7, 'STATE_FILE', tmp_path / 'alpha7_state.json')
    monkeypatch.setattr(R7, 'CMD_FILE', tmp_path / 'alpha7_cmd.json')
    monkeypatch.setattr(R7, 'KILL_FILE', tmp_path / 'alpha7_kill.flag')
    monkeypatch.setattr(R7, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R7, 'log_event', lambda *a, **k: None)
    for _fn in ('notify_trade_open', 'notify_trade_close',
                'notify_circuit_breaker', 'notify_daily_summary'):
        if hasattr(R7, _fn):
            monkeypatch.setattr(R7, _fn, lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def isolate_alpha8_side_effects(tmp_path, monkeypatch):
    """HARD GATE: no Alpha 8 test may write production ledgers or send Telegram.

    Same contract as the other alpha fixtures: redirect every Alpha 8
    side-effect sink (state/ledger/log/command/kill files and Telegram notify +
    audit) to tmp_path.
    """
    try:
        import alpha8_dry_runner as R8
    except ModuleNotFoundError:
        R8 = None
    if R8 is None:
        yield
        return

    monkeypatch.setattr(R8, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(R8, 'KILL_LOG', tmp_path / 'alpha8_kill_log.csv')
    monkeypatch.setattr(R8, 'TRADE_LOG', tmp_path / 'alpha8_trades.csv')
    monkeypatch.setattr(R8, 'EQUITY_LOG', tmp_path / 'alpha8_equity.csv')
    monkeypatch.setattr(R8, 'STATE_FILE', tmp_path / 'alpha8_state.json')
    monkeypatch.setattr(R8, 'CMD_FILE', tmp_path / 'alpha8_cmd.json')
    monkeypatch.setattr(R8, 'KILL_FILE', tmp_path / 'alpha8_kill.flag')
    monkeypatch.setattr(R8, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R8, 'log_event', lambda *a, **k: None)
    for _fn in ('notify_trade_open', 'notify_trade_close',
                'notify_circuit_breaker', 'notify_daily_summary'):
        if hasattr(R8, _fn):
            monkeypatch.setattr(R8, _fn, lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def isolate_alphax_side_effects(tmp_path, monkeypatch):
    """HARD GATE: no Alpha X test may write production ledgers or send Telegram.

    Same contract as the other alpha fixtures: redirect every Alpha X
    side-effect sink (state/ledger/log/command/kill files and Telegram notify +
    audit) to tmp_path.
    """
    try:
        import alphax_dry_runner as RX
    except ModuleNotFoundError:
        RX = None
    if RX is None:
        yield
        return

    monkeypatch.setattr(RX, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(RX, 'KILL_LOG', tmp_path / 'alphax_kill_log.csv')
    monkeypatch.setattr(RX, 'TRADE_LOG', tmp_path / 'alphax_trades.csv')
    monkeypatch.setattr(RX, 'EQUITY_LOG', tmp_path / 'alphax_equity.csv')
    monkeypatch.setattr(RX, 'STATE_FILE', tmp_path / 'alphax_state.json')
    monkeypatch.setattr(RX, 'CMD_FILE', tmp_path / 'alphax_cmd.json')
    monkeypatch.setattr(RX, 'KILL_FILE', tmp_path / 'alphax_kill.flag')
    monkeypatch.setattr(RX, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(RX, 'log_event', lambda *a, **k: None)
    for _fn in ('notify_trade_open', 'notify_trade_close',
                'notify_circuit_breaker', 'notify_daily_summary'):
        if hasattr(RX, _fn):
            monkeypatch.setattr(RX, _fn, lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def isolate_production_side_effects(tmp_path, monkeypatch):
    """HARD GATE: no test may ever write production ledgers or send Telegram.

    Incident 2026-08-25: kill-switch tests engaged engage_kill_switch against
    in-memory states but the module-level KILL_LOG / log_trade / _notify /
    log_event globals still pointed at dry_data/* and Telegram — the suite
    appended fake rows to alpha3_kill_log.csv (incl. a +$7,860 BTC row from an
    unmocked get_price hitting live prices) and pushed real KILL alerts to the
    user's chat. Every test now runs with all side-effect sinks redirected to
    tmp_path; tests that need specific paths keep their own monkeypatches
    (theirs win — applied after this fixture).
    """
    import alpha3_dry_runner as R

    # DATA_DIR is where save_state creates its atomic .tmp file (then
    # os.replace to STATE_FILE). Pinning it is mandatory or a save would drop a
    # .alpha3_state.*.tmp into production dry_data/.
    monkeypatch.setattr(R, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(R, 'KILL_LOG', tmp_path / 'kill_log.csv')
    monkeypatch.setattr(R, 'TRADE_LOG', tmp_path / 'trades.csv')
    monkeypatch.setattr(R, 'EQUITY_LOG', tmp_path / 'equity.csv')
    monkeypatch.setattr(R, 'STATE_FILE', tmp_path / 'state.json')
    monkeypatch.setattr(R, 'CMD_FILE', tmp_path / 'cmd.json')
    monkeypatch.setattr(R, 'KILL_FILE', tmp_path / 'kill.flag')
    monkeypatch.setattr(R, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R, 'log_event', lambda *a, **k: None)
    # 2026-09-14: the runner sends rich alerts via notify_* directly (not via
    # _notify) — mock those too or entry/close tests spam the real chat.
    for _fn in ('notify_trade_open', 'notify_trade_close',
                'notify_circuit_breaker', 'notify_daily_summary'):
        if hasattr(R, _fn):
            monkeypatch.setattr(R, _fn, lambda *a, **k: None)
    # 2026-09-12: TESTNET_LIVE is True in dev (testnet keys in .env) and the
    # entry/reconcile paths gate on `DEMO_LIVE or TESTNET_LIVE`. Tests mock
    # DEMO_LIVE=False but that alone still fires REAL testnet orders for fake
    # symbols (broke 3 e2e tests + placed a live zero-qty order). Pin it off:
    # no test may ever touch any exchange.
    monkeypatch.setattr(R, 'TESTNET_LIVE', False)
    yield


@pytest.fixture
def rng():
    return np.random.default_rng(42)


@pytest.fixture
def ohlcv(rng):
    """A random-walk OHLCV series of `n` 1m bars (default 210)."""
    def _make(n=210, seed=0):
        r = np.random.default_rng(seed)
        close = 100.0 + np.cumsum(r.normal(0, 0.5, n))
        high = close + np.abs(r.normal(0, 0.3, n))
        low = close - np.abs(r.normal(0, 0.3, n))
        vol = np.abs(r.normal(1000, 200, n)) + 100
        return close, high, low, vol
    return _make


@pytest.fixture
def sample_state():
    return {
        'capital': 100.0,
        'equity': 100.0,
        'effective_equity': 100.0,
        'open_positions': {},
        'total_trades': 0,
    }


@pytest.fixture
def prices():
    return {'BTCUSDT': 90.0, 'ETHUSDT': 2500.0}
