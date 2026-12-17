#!/usr/bin/env python3
"""Isolated Alpha4 signal instance for the Bybit live mirror.

This process is PAPER by construction. It hard-sets the DRY/testnet posture,
strips every Binance credential from the child environment, and writes only:

    dry_data/alpha4_live_signal_state.json
    dry_data/alpha4_live_signal_trades.csv
    dry_data/alpha4_live_signal_equity.csv

The frozen fleet paper ledger (alpha4_state.json / alpha4_trades.csv) is never
read or written by this process. The Bybit mirror reads the signal state via
ALPHA4_SIGNAL_STATE and places real orders on the separate Bybit account.

Run:  python -u alpha4_live_signal_runner.py --stake 0.25 --leverage 10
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
os.environ["ALPHA4_TESTNET_LIVE"] = "false"
os.environ["ALPHA4_PRICE_BASE"] = "https://api.binance.com/api/v3"
os.environ["ALPHA4_MAINNET_PRICE"] = "true"

# Strip every order-capable credential before alpha4_dry_runner imports
# binance_config. The read-only mainnet price path requires all keys empty.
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

# Isolated identity and ledger paths.
os.environ["ALPHA4_BOT_ID"] = "ALPHA4S"
os.environ["ALPHA4_LOCK_NAME"] = "alpha4_live_signal"
os.environ["ALPHA4_MAX_OPEN_POSITIONS"] = "50"
os.environ["ALPHA4_CAP"] = "10"
os.environ["ALPHA4_STATE_FILE"] = str(DATA / "alpha4_live_signal_state.json")
os.environ["ALPHA4_TRADE_LOG"] = str(DATA / "alpha4_live_signal_trades.csv")
os.environ["ALPHA4_EQUITY_LOG"] = str(DATA / "alpha4_live_signal_equity.csv")
os.environ["ALPHA4_CMD_FILE"] = str(DATA / "alpha4_live_signal_cmd.json")
os.environ["ALPHA4_KILL_FILE"] = str(DATA / "alpha4_live_signal_kill.flag")
os.environ["ALPHA4_KILL_LOG"] = str(DATA / "alpha4_live_signal_kill_log.csv")
os.environ["ALPHA4_TUNE_FILE"] = str(DATA / "alpha4_live_signal_tune.json")
os.environ["ALPHA4_CLAIMS_FILE"] = str(DATA / "alpha4_live_signal_claims.json")

# Single-instance guard for the isolated signal brain. The global runner guard
# is disabled, so enforce it here to prevent duplicate writers racing on the
# same state file (which previously made pause commands appear to be ignored).
if os.name == "nt":
    import ctypes
    _MUTEX_HANDLE = ctypes.windll.kernel32.CreateMutexW(
        None, False, "Local\\alpha4_live_signal_runner")
    if ctypes.windll.kernel32.GetLastError() == 183:
        print("ERROR: another alpha4_live_signal_runner is already running - exiting", flush=True)
        raise SystemExit(0)

# Import after the environment is locked down.
import alpha4_dry_runner as _runner  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(_runner.main())
