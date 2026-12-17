#!/usr/bin/env python3
"""Isolated Alpha1 signal instance for the Binance live mirror.

Exact clone of alpha4_live_signal_runner's pattern, with Binance as the
execution venue instead of Bybit. This process is PAPER by construction. It
hard-sets the DRY/testnet posture, strips every Binance/Bybit credential from
the environment, and writes only:

    dry_data/alpha1_live_signal_state.json
    dry_data/alpha1_live_signal_trades.csv
    dry_data/alpha1_live_signal_equity.csv

The fleet paper ledger (alpha1_state.json / alpha1_trades.csv, owned by the
unified runner) is never read or written by this process. The Binance mirror
(alpha1_binance_mirror.py) reads the signal state via
ALPHA1_BINANCE_SIGNAL_STATE and places real orders on the Binance USDT-M
futures account with the same bracket params as the Alpha4 Bybit mirror
(TP +6% / SL -2.5%, leverage 20, $3.125 margin/leg).

Alpha4's module exposes ALPHA4_* env hooks for its paths; alpha1_dry_runner
hardcodes its paths as module globals, so this wrapper patches those globals
after import (before main) to achieve the identical isolation. The module's
single-instance guard refusal is disabled upstream, so the fleet instance in
unified_runner and this isolated instance can coexist (separate mutex below).

Run:  python -u alpha1_live_signal_runner.py --stake 0.25 --leverage 10
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "dry_data"

# Fail closed: paper signal brain only. Override anything inherited, including
# a shell that happened to source live.env.
os.environ["TRADING_MODE"] = "testnet"
os.environ["BINANCE_USE_LIVE"] = "false"
os.environ["BINANCE_USE_TESTNET"] = "true"
os.environ["BINANCE_DEMO_LIVE"] = "false"

# Strip every order-capable credential before alpha1_dry_runner imports
# binance_config/demo_trader.
for _key in (
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "BINANCE_TESTNET_API_KEY",
    "BINANCE_TESTNET_API_SECRET",
    "BINANCE_DEMO_API_KEY",
    "BINANCE_DEMO_API_SECRET",
    "BYBIT_API_KEY",
    "BYBIT_API_SECRET",
):
    os.environ.pop(_key, None)

# Single-instance guard for the isolated signal brain (the alpha1 module-level
# guard is disabled upstream; the fleet instance lives in unified_runner).
if os.name == "nt":
    import ctypes
    _MUTEX_HANDLE = ctypes.windll.kernel32.CreateMutexW(
        None, False, "Local\\alpha1_live_signal_runner")
    if ctypes.windll.kernel32.GetLastError() == 183:
        print("ERROR: another alpha1_live_signal_runner is already running - exiting", flush=True)
        raise SystemExit(0)

# Import after the environment is locked down.
import alpha1_dry_runner as _runner  # noqa: E402

# Isolated identity and ledger paths (patched globals; see docstring).
_runner.BOT_ID = "ALPHA1S"
_runner.META_LABELER_PATH = ROOT / "models" / "meta_labeler.joblib"  # same brain artifact as alpha4 (byte-identical to meta_labeler_alpha1.joblib, MD5 94D5206A...)
_runner.CAP = 10.0  # signal-brain bankroll, mirrors the ~$10 live account (alpha4: ALPHA4_CAP=10)
_runner.MAX_OPEN_POSITIONS = 50
_runner.STATE_FILE = DATA / "alpha1_live_signal_state.json"
_runner.TRADE_LOG = DATA / "alpha1_live_signal_trades.csv"
_runner.EQUITY_LOG = DATA / "alpha1_live_signal_equity.csv"
_runner.CMD_FILE = DATA / "alpha1_live_signal_cmd.json"
_runner.KILL_FILE = DATA / "alpha1_live_signal_kill.flag"
_runner.KILL_LOG = DATA / "alpha1_live_signal_kill_log.csv"
_runner.TUNE_FILE = DATA / "alpha1_live_signal_tune.json"
_runner.RISK_FILE = DATA / "alpha1_live_signal_risk.json"

if __name__ == "__main__":
    raise SystemExit(_runner.main())
