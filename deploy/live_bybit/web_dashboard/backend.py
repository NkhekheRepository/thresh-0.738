import json
import csv
import threading
try:
    import orjson as _orjson   # 2-5x faster parse on the 16MB state files
except ImportError:            # pragma: no cover - optional accelerator
    _orjson = None
import pandas as pd
import os
from portable_paths import DRY_DATA, MODELS, ROOT  # portable path shim (deploy bundle)
import re
import sys
import time
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from typing import List, Dict, Any, Optional
from datetime import datetime

# Bot identity: selects which data files this instance serves.
BOT_ID = os.getenv("DASH_BOT", "alpha5").lower()
BOT_NAME = os.getenv("DASH_BOT_NAME", "Alpha 5")

app = FastAPI(title=f"{BOT_NAME} Command Center API")

# Paths to the data files
DATA_DIR = str(DRY_DATA)
# alpha4 live is now an isolated signal brain + Bybit mirror. The Command
# Center must use the signal ledger for owned symbols (TP/SL/age), not the
# frozen fleet paper ledger (alpha4_state.json), or the live grid filters every
# real Bybit leg out as "not owned".
ALPHA4_SIGNAL_STATE = os.path.join(DATA_DIR, "alpha4_live_signal_state.json")

# alpha9 is the first consumer of the generic venue layer (alpha_system/scripts/
# live_venue.py), which writes VENUE-SCOPED paths. On Bybit its files are
# alpha9_testnet_state.json / _trades.csv / _equity.csv, NOT the paper names.
# Hardcoding the paper names would make the panel read a stale file from a prior
# paper run and report it as if it were current Bybit state. Resolve the venue
# from the same env source start_stack.ps1 uses and follow it. Paper stays the
# default so an absent or malformed env file can never blank the panel.
ALPHA9_BYBIT_ENV_FILE = None
for _cf in (os.path.join(DATA_DIR, "..", "bybit_alpha9_test.env"),
            os.path.join(DATA_DIR, "..", "bybit_test.env")):
    if os.path.exists(_cf):
        ALPHA9_BYBIT_ENV_FILE = _cf
        break


def _alpha9_venue_suffix():
    """Return '' for paper/binance or the Bybit suffix 'bybit_testnet'/'bybit_mainnet'."""
    if not ALPHA9_BYBIT_ENV_FILE:
        return ""
    kv = {}
    try:
        # utf-8-sig, not utf-8: PowerShell 5.1 writes a BOM, and a BOM-prefixed
        # first line would fail the regex below.
        #
        # [A-Z0-9_]+ must include DIGITS. Alpha bot env keys are ALPHA9_*,
        # ALPHA5_*, ... and a [A-Z_] class silently failed to match them, so the
        # venue resolved to paper while the bot actually ran on Bybit -- the
        # panel then presented stale paper numbers as live Bybit state.
        with open(ALPHA9_BYBIT_ENV_FILE, encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                m = re.match(r"^\s*([A-Z0-9_]+)\s*=\s*(.*)$", line.lstrip("\ufeff"))
                if m:
                    kv[m.group(1)] = m.group(2).strip()
    except Exception:
        return ""
    if kv.get("ALPHA9_EXCHANGE") != "bybit":
        return ""
    # Must match scripts/live_venue.bybit_suffix(): "bybit_<env>", so the panel
    # reads the SAME venue-scoped filenames the runner writes
    # (alpha9_bybit_testnet_state.json, not alpha9_testnet_state.json).
    if kv.get("BYBIT_ENV") not in ("testnet", "mainnet"):
        # Unset/blank/invalid -> the venue layer defaults to testnet.
        return "bybit_testnet"
    return f"bybit_{kv['BYBIT_ENV']}"


_A9 = _alpha9_venue_suffix()

# Map bot IDs to their respective data files
FILE_MAP = {
    "alpha1": {
        "state": "alpha1_state.json",
        "trades": "alpha1_trades.csv",
        "equity": "alpha1_equity.csv",
        "cmd": "alpha1_cmd.json",
        "runner_log": "unified_runner_stdout.log",
        "bot_log": "bot_debug.log",
        "kill_log": "alpha1_kill_log.csv",
    },
    "alpha2": {
        "state": "alpha2_state.json",
        "trades": "alpha2_trades.csv",
        "equity": "alpha2_equity.csv",
        "cmd": "alpha2_cmd.json",
        "runner_log": "unified_runner_stdout.log",
        "bot_log": "bot_debug.log",
        "kill_log": "alpha2_kill_log.csv",
    },
    "alpha3": {
        "state": "alpha3_state.json",
        "trades": "alpha3_trades.csv",
        "equity": "alpha3_equity.csv",
        "cmd": "alpha3_cmd.json",
        "runner_log": "unified_runner_stdout.log",
        "bot_log": "bot_debug.log",
        "kill_log": "alpha3_kill_log.csv",
    },
    "alpha4": {
        "state": "alpha4_live_signal_state.json",
        "trades": "alpha4_live_signal_trades.csv",
        "equity": "alpha4_live_signal_equity.csv",
        "cmd": "alpha4_live_signal_cmd.json",
        "runner_log": "alpha4_live_signal_stdout.log",
        "bot_log": "bot_debug.log",
        "kill_log": "alpha4_live_signal_kill_log.csv",
    },
    "alpha5": {
        "state": "alpha5_state.json",
        "trades": "alpha5_trades.csv",
        "equity": "alpha5_equity.csv",
        "cmd": "alpha5_cmd.json",
        "runner_log": "alpha5_runner_stdout.log",
        "bot_log": "alpha5_bot_stdout.log",
        "kill_log": "alpha5_kill_log.csv",
    },
    "alpha6": {
        "state": "alpha6_state.json",
        "trades": "alpha6_trades.csv",
        "equity": "alpha6_equity.csv",
        "cmd": "alpha6_cmd.json",
        "runner_log": "unified_runner_stdout.log",
        "bot_log": "alpha6_bot_stdout.log",
        "kill_log": "alpha6_kill_log.csv",
    },
    "alpha7": {
        "state": "alpha7_state.json",
        "trades": "alpha7_trades.csv",
        "equity": "alpha7_equity.csv",
        "cmd": "alpha7_cmd.json",
        "runner_log": "alpha7_runner_stdout.log",
        "bot_log": "alpha7_bot_stdout.log",
        "kill_log": "alpha7_kill_log.csv",
    },
    "alpha8": {
        "state": "alpha8_state.json",
        "trades": "alpha8_trades.csv",
        "equity": "alpha8_equity.csv",
        "cmd": "alpha8_cmd.json",
        "runner_log": "alpha8_runner_stdout.log",
        "bot_log": "alpha8_bot_stdout.log",
        "kill_log": "alpha8_kill_log.csv",
    },
    "alpha9": {
        "state": f"alpha9{('_' + _A9) if _A9 else ''}_state.json",
        "trades": f"alpha9{('_' + _A9) if _A9 else ''}_trades.csv",
        "equity": f"alpha9{('_' + _A9) if _A9 else ''}_equity.csv",
        "cmd": "alpha9_cmd.json",
        "runner_log": (f"alpha9_bybit_stdout.log" if _A9 else "alpha9_runner_stdout.log"),
        "bot_log": "alpha9_bot_stdout.log",
        "kill_log": "alpha9_kill_log.csv",
    },
    "alphax": {
        "state": "alphax_state.json",
        "trades": "alphax_trades.csv",
        "equity": "alphax_equity.csv",
        "cmd": "alphax_cmd.json",
        "runner_log": "unified_runner_stdout.log",
        "bot_log": "alphax_bot_stdout.log",
        "kill_log": "alphax_kill_log.csv",
    },
    "alpha_edge": {
        "state": "alpha_edge_state.json",
        "trades": "alpha_edge_trades.csv",
        "equity": "alpha_edge_equity.csv",
        "cmd": "alpha_edge_cmd.json",
        "runner_log": "alpha_edge_live_stdout.log",
        "bot_log": "alpha_edge_bot_stdout.log",
        "kill_log": "alpha_edge_kill_log.csv",
    },
    # Forward-validation paper books (added 2026-11-14). No equity history
    # yet, so they don't enter the combined NAV (which needs an equity curve).
    "alpha_dir15": {
        "state": "alpha_dir15_state.json",
        "trades": "alpha_dir15_trades.csv",
        "equity": "alpha_dir15_equity.csv",
        "cmd": "alpha_dir15_cmd.json",
        "runner_log": "alpha_dir15_stdout.log",
        "bot_log": "alpha_dir15_runner.log",
        "kill_log": "alpha_dir15_kill_log.csv",
    },
    "alpha_long96": {
        "state": "alpha_long96_state.json",
        "trades": "alpha_long96_trades.csv",
        "equity": "alpha_long96_equity.csv",
        "cmd": "alpha_long96_cmd.json",
        "runner_log": "alpha_long96_stdout.log",
        "bot_log": "alpha_long96_runner.log",
        "kill_log": "alpha_long96_kill_log.csv",
    },
    "alpha_dip48": {
        "state": "alpha_dip48_state.json",
        "trades": "alpha_dip48_trades.csv",
        "equity": "alpha_dip48_equity.csv",
        "cmd": "alpha_dip48_cmd.json",
        "runner_log": "alpha_dip48_stdout.log",
        "bot_log": "alpha_dip48_runner.log",
        "kill_log": "alpha_dip48_kill_log.csv",
    },
}


# Fallback if DASH_BOT is unrecognized.
# Previously fell back to "alpha3", which is disabled since 2026-10-05 and
# would have raised KeyError on this line.
config = FILE_MAP.get(BOT_ID, FILE_MAP["alpha5"])

STATE_FILE = os.path.join(DATA_DIR, config["state"])
TRADES_FILE = os.path.join(DATA_DIR, config["trades"])
EQUITY_FILE = os.path.join(DATA_DIR, config["equity"])
COMMAND_FILE = os.path.join(DATA_DIR, config["cmd"])
RUNNER_LOG = os.path.join(DATA_DIR, config["runner_log"])
BOT_LOG = os.path.join(DATA_DIR, config["bot_log"])
KILL_LOG = os.path.join(DATA_DIR, config["kill_log"])
META_JOBLIB = str(MODELS / "meta_labeler.joblib")
META_METRICS = str(MODELS / "meta_labeler_metrics.json")

# --- Unified multi-bot resolution (unify Phase 2) ---
# Every endpoint accepts ?bot=<id> (allow-listed). Absent -> DASH_BOT env
# (preserves single-instance behavior during migration). Unknown -> 400.
VALID_BOTS = tuple(FILE_MAP)


def resolve(bot=None):
    """Return (config_paths_dict, halt_threshold) for a bot id. Raises 400."""
    b = (bot or BOT_ID).lower()
    if b not in FILE_MAP:
        raise HTTPException(status_code=400, detail=f"unknown bot: {bot!r}")
    return FILE_MAP[b], RISK_DD_CRITICAL_MAP.get(b, 10.0)


def P(cfg, key):
    return os.path.join(DATA_DIR, cfg[key])

# Local risk mirror (do NOT import any dry_runner here: module-level
# single-instance mutexes call sys.exit when a runner is live, which would
# kill the backend on import). Per-bot halt threshold; must match each
# runner's RISK_DD_CRITICAL.
RISK_DD_CRITICAL_MAP = {
    "alpha1": 1.00, "alpha2": 1.00, "alpha3": 1.00,
    "alpha4": 1.00, "alpha5": 1.00, "alpha6": 1.00,
    "alpha7": 10.0,
    "alpha8": 1.00,
    "alpha9": 1.00,
    "alphax": 1.00,
    "alpha_edge": 1.00,
    "alpha_dir15": 50.0,   # paper research book: floor-based halt only
    "alpha_long96": 50.0,
    "alpha_dip48": 50.0}
RISK_DD_CRITICAL = RISK_DD_CRITICAL_MAP.get(BOT_ID, 10.0)

# Bots trading the shared live Binance USDT-M futures wallet. Command Center
# telemetry for these must match the real account (one shared wallet).
# MUST stay in sync with $liveBots in start_stack.ps1.
# OPERATOR 2026-10-15 (SWAP): alpha8 took the Binance live slot (alpha4 param
# clone, ALPHA8-E002) and alpha7 live was disabled back to paper in unified.
# OPERATOR 2026-10-17 (FRESH $20 RESET): the Command Center must show alpha8's
# own fresh $20 strategy book (parity with alpha4) instead of the shared wallet
# equity (which carries legacy money + the foreign XRPUSDT leg). The Binance
# overlay is therefore disabled for display. alpha8 still trades the real
# wallet — re-add "alpha8" here to restore wallet telemetry. alpha4 keeps its
# real Bybit mirror overlay (BYBIT_LIVE_BOTS below).
LIVE_BOTS = ()

# OPERATOR 2026-10-17 (LIVE POSITIONS, NOT PAPER): alpha8 is the live Binance
# bot, so its positions grid / counts must come from its REAL mainnet legs
# (owned symbols only) while equity/balance stay its own fresh $20 ledger
# (LIVE_BOTS above is intentionally empty). alpha4's positions come from its
# Bybit mirror through BYBIT_LIVE_BOTS. Every other bot is paper: its ledger
# IS its trade book.
LIVE_POS_BOTS = ("alpha8",)

# alpha4's "live" account is a Bybit MAINNET mirror, reported via a state file
# the mirror sidecar writes (see bybit_account.py). It is a DIFFERENT venue from
# the shared Binance wallet alpha7/alphax used, so it must NOT be routed through
# the Binance live_account path. Kept as its own tuple for that reason: the
# Command Center overlays alpha4 with the real Bybit account (equity, positions)
# exactly as it did for the Binance live bots, but from its own data source.
BYBIT_LIVE_BOTS = ("alpha4",)

# OPERATOR 2026-12-02: the Bybit mirror now follows ALPHA5's paper brain
# (ALPHA4_SIGNAL_STATE=dry_data/alpha5_state.json), not the retired alpha4
# signal book. The live overlay must take its ownership set AND TP/SL/age
# from that SAME ledger. Merging against the stale alpha4 signal file filtered
# the book down to the 2 symbols the two happened to share (e.g. REZ/TRB),
# which is why the Command Center under-reported the live legs.
BYBIT_SIGNAL_STATE = os.path.join(DATA_DIR, "alpha5_state.json")

sys.path.insert(0, str(ROOT))
# Ensure web_dashboard dir on sys.path so `import live_account` works when
# uvicorn is launched from alpha_system.
try:
    _this_dir = os.path.dirname(os.path.abspath(__file__))
    if _this_dir not in sys.path:
        sys.path.insert(0, _this_dir)
except Exception:
    pass
try:
    import analytics as vis
except Exception:
    vis = None
try:
    import live_account as _live_account
except Exception as _e:
    _live_account = None
    print(f"[backend] live_account unavailable: {_e}")
try:
    import bybit_account as _bybit_account
except Exception as _e:
    _bybit_account = None
    print(f"[backend] bybit_account unavailable: {_e}")

# --- Models ---

class Position(BaseModel):
    symbol: str
    side: str
    entry_price: float
    current_price: float
    amount: float
    pnl: float
    pnl_pct: float
    tp: float
    sl: float
    age_bars: int = 0
    entry_time: str = ""

class PortfolioState(BaseModel):
    capital: float
    equity: float
    effective_equity: float
    peak_equity: float
    max_drawdown: float
    current_positions: List[Position]

class TradeHistory(BaseModel):
    trades: List[Dict[str, Any]]
    equity_curve: List[Dict[str, Any]]

class Command(BaseModel):
    action: str
    params: Optional[Dict[str, Any]] = None

# --- Live-account overlay (alpha7 / alphax only) ---

def _is_live_bot(bot=None) -> bool:
    try:
        return (bot or BOT_ID).lower() in LIVE_BOTS
    except Exception:
        return False


_LIVE_SNAP_MEMO: Dict[str, Any] = {"t": 0.0, "data": None}
_LIVE_SNAP_TTL = float(os.environ.get("LIVE_SNAP_TTL", "5"))

def _get_live_snapshot():
    """Fetch live account snapshot via live_account helper. Returns dict or None.

    Memoised briefly: one fleet rebuild asked for it twice, so every refresh paid
    two signed venue round-trips (~0.8s each).
    """
    if _live_account is None:
        return None
    now = time.time()
    if _LIVE_SNAP_MEMO["data"] is not None and (now - _LIVE_SNAP_MEMO["t"]) < _LIVE_SNAP_TTL:
        return _LIVE_SNAP_MEMO["data"]
    try:
        snap = _live_account.get_live_snapshot()
    except Exception:
        snap = None
    if snap is not None:
        _LIVE_SNAP_MEMO["data"] = snap
        _LIVE_SNAP_MEMO["t"] = now
    return snap


_BYBIT_SNAP_MEMO: Dict[str, Any] = {"t": 0.0, "data": None}

def _get_bybit_snapshot():
    """Real Bybit account for alpha4, from the mirror state file (no signed calls)."""
    if _bybit_account is None:
        return None
    now = time.time()
    if _BYBIT_SNAP_MEMO["data"] is not None and (now - _BYBIT_SNAP_MEMO["t"]) < _LIVE_SNAP_TTL:
        return _BYBIT_SNAP_MEMO["data"]
    try:
        snap = _bybit_account.get_bybit_snapshot()
    except Exception:
        return None
    if snap is not None:
        _BYBIT_SNAP_MEMO["data"] = snap
        _BYBIT_SNAP_MEMO["t"] = now
    return snap


def _has_live_overlay(bot=None) -> bool:
    """True when this bot's Command Center must read a REAL account (any venue)."""
    b = (bot or BOT_ID).lower()
    return b in LIVE_BOTS or b in BYBIT_LIVE_BOTS


def _snapshot_for(bot=None):
    """Real-account snapshot appropriate to the bot's venue (Bybit or Binance)."""
    b = (bot or BOT_ID).lower()
    if b in BYBIT_LIVE_BOTS:
        return _get_bybit_snapshot()
    return _get_live_snapshot()


def _positions_live_snapshot(bot=None):
    """Live snapshot used ONLY for a bot's positions/open counts (alpha8).

    Returns None for bots with no live venue (paper bots), whose ledger is
    their trade book. alpha8 -> real Binance mainnet legs (independence filter
    applies); alpha4 -> its Bybit mirror book.
    """
    b = (bot or BOT_ID).lower()
    if b in LIVE_POS_BOTS:
        return _get_live_snapshot()
    if b in BYBIT_LIVE_BOTS:
        return _get_bybit_snapshot()
    return None


def _build_live_positions(live, paper_state=None):
    """Map live snapshot positions -> Position list, merging TP/SL/age from paper state when symbol matches.

    LIVE ROWS ONLY (OPERATOR 2026-10-17): the grid shows the real exchange
    positions this bot owns — paper-only legs are deliberately NOT displayed.
    Independence (option A): only symbols the bot thinks is open (paper
    open_positions keys) are shown; other bots' shared-account legs stay hidden.
    """
    positions = []
    paper_map = {}
    try:
        if isinstance(paper_state, dict):
            paper_map = paper_state.get("open_positions") or {}
            if not isinstance(paper_map, dict):
                paper_map = {}
    except Exception:
        paper_map = {}
    # Independence filter: if bot has any open paper positions, show only those symbols live.
    # If paper_map empty (bot flat), show nothing even if shared account has other bot's positions.
    try:
        owned = set(paper_map.keys()) if isinstance(paper_map, dict) else set()
    except Exception:
        owned = set()
    for p in (live.get("positions") or []):
        try:
            sym = str(p.get("symbol", ""))
            amt = float(p.get("positionAmt", 0) or 0)
            if abs(amt) == 0 or not sym:
                continue
            # Filter to bot-owned symbols only (independence)
            if owned and sym not in owned:
                continue
            if not owned:
                # Bot flat — hide all live positions (other bot's) for clean independence
                continue
            entry = float(p.get("entryPrice", 0) or 0)
            mark = float(p.get("markPrice", entry) or entry)
            upnl = float(p.get("unRealizedProfit", 0) or 0)
            side = "LONG" if amt > 0 else "SHORT"
            qty = abs(amt)
            denom = entry * qty if entry and qty else 0
            pnl_pct = (upnl / denom * 100) if denom else 0.0
            paper_pos = paper_map.get(sym) if isinstance(paper_map, dict) else None
            # The live venue bracket (e.g. Bybit +6%/-2.5%) is authoritative when
            # present; the paper barrier is only a fallback (Binance live / older
            # snapshots that don't carry tp/sl).
            live_tp = float(p.get("tp", 0) or 0)
            live_sl = float(p.get("sl", 0) or 0)
            tp = live_tp or (float(paper_pos.get("tp_price", 0) or 0) if isinstance(paper_pos, dict) else 0.0)
            sl = live_sl or (float(paper_pos.get("sl_price", 0) or 0) if isinstance(paper_pos, dict) else 0.0)
            age = int(paper_pos.get("age", 0) or 0) if isinstance(paper_pos, dict) else 0
            entry_time = str(paper_pos.get("entry_time", "") or "") if isinstance(paper_pos, dict) else ""
            positions.append(Position(
                symbol=sym, side=side,
                entry_price=entry, current_price=mark,
                amount=qty, pnl=upnl, pnl_pct=pnl_pct,
                tp=tp, sl=sl, age_bars=age, entry_time=entry_time,
            ))
        except Exception:
            continue
    return positions


def _live_portfolio_state(bot=None):
    """Build PortfolioState from live snapshot for live bots. Returns PortfolioState or None."""
    if not _has_live_overlay(bot):
        return None
    live = _snapshot_for(bot)
    if not live:
        return None
    # Paper state still needed for TP/SL/age merge on live positions.
    # alpha4's live book follows alpha5's brain now, so the ownership set and
    # barriers must come from that ledger — not the retired alpha4 signal file.
    paper = None
    try:
        if (bot or "").lower() in BYBIT_LIVE_BOTS:
            paper = _load_bybit_signal_cached()
        else:
            paper = _load_owned_state(bot)
    except Exception:
        paper = None
    equity = float(live.get("equity", 0) or 0)
    # effective_equity already includes unrealized via totalMarginBalance
    effective = equity
    peak = equity
    max_dd = 0.0
    if (bot or "").lower() in BYBIT_LIVE_BOTS and _bybit_account is not None:
        # alpha4: paper ledger and live Bybit book are DIFFERENT books with
        # different bases (paper peak ~$64 vs live ~$17). Never mix them —
        # peak/dd come from the sampled LIVE equity curve (bybit_account).
        try:
            _sess = _bybit_account.get_bybit_session()
            if _sess:
                peak = float(_sess.get("peak_equity") or equity)
                max_dd = float(_sess.get("drawdown") or 0.0)
        except Exception:
            pass
    else:
        try:
            if isinstance(paper, dict):
                p_peak = float(paper.get("peak_equity", 0) or 0)
                if p_peak > peak:
                    peak = p_peak
                # Track live peak via paper state if live equity exceeds stored peak,
                # but do not persist here — backend is read-only. Use max(live, paper peak).
        except Exception:
            pass
        # max_drawdown: keep paper's, or compute from peak/equity
        try:
            if isinstance(paper, dict):
                max_dd = float(paper.get("max_drawdown", 0) or 0)
        except Exception:
            pass
        # also consider current dd
        try:
            cur_dd = max(0.0, (peak - equity) / peak) if peak else 0.0
            if cur_dd > max_dd:
                max_dd = cur_dd
        except Exception:
            pass
    capital = float(live.get("wallet", equity) or equity)
    positions = _build_live_positions(live, paper)
    return PortfolioState(
        capital=capital, equity=equity, effective_equity=effective,
        peak_equity=peak, max_drawdown=max_dd,
        current_positions=positions,
    )


# --- Helpers ---

def load_logs(lines=100, bot=None):
    cfg, _ = resolve(bot)
    try:
        lp = P(cfg, "runner_log")
        if os.path.exists(lp):
            with open(lp, "r") as f:
                # Read last N lines efficiently
                content = f.readlines()
                return content[-lines:]
        return ["Log file not found."]
    except Exception as e:
        return [f"Error reading logs: {e}"]

def load_state(bot=None):
    cfg, _ = resolve(bot)  # 400 before try: must not be swallowed below
    # Live bots: Command Center telemetry must match real live account (shared).
    # This is the primary overlay — /state, hero NAV, positions grid.
    if _has_live_overlay(bot):
        live_ps = _live_portfolio_state(bot)
        if live_ps is not None:
            return live_ps
    try:
        state = _load_owned_state(bot)
        if state is None:
            raise ValueError("state unreadable")

        positions = []
        open_positions = state.get("open_positions", {})
        price_history = state.get("price_history", {})
        if isinstance(open_positions, dict):
            for sym, pos in open_positions.items():
                if not isinstance(pos, dict):
                    continue
                if 'entry_price' not in pos:
                    continue
                direction = str(pos.get('direction', 'long')).lower()
                entry = float(pos.get('entry_price') or 0.0)
                qty = float(pos.get('quantity', 0) or 0.0)
                bars = price_history.get(sym, []) if isinstance(price_history, dict) else []
                try:
                    current = float(bars[-1]['close']) if bars and isinstance(bars[-1], dict) else entry
                except Exception:
                    current = entry
                pnl = (current - entry) * qty if direction == 'long' else (entry - current) * qty
                denom = entry * qty
                pnl_pct = (pnl / denom * 100) if denom else 0.0
                positions.append({
                    'symbol': sym,
                    'side': 'LONG' if direction == 'long' else 'SHORT',
                    'entry_price': entry,
                    'current_price': current,
                    'amount': qty,
                    'pnl': pnl,
                    'pnl_pct': pnl_pct,
                    'tp': float(pos.get('tp_price', 0) or 0.0),
                    'sl': float(pos.get('sl_price', 0) or 0.0),
                    'age_bars': int(pos.get('age', 0) or 0),
                    'entry_time': str(pos.get('entry_time', '') or ''),
                })

        # Live bot (alpha8): positions are its REAL mainnet legs (owned
        # symbols only); equity/capital stay this bot's own ledger. If the
        # venue is unreachable, fall through to the ledger rows below rather
        # than showing an empty book.
        _psnap = _positions_live_snapshot(bot)
        if _psnap is not None:
            try:
                return PortfolioState(
                    capital=state.get("capital", 0.0),
                    equity=state.get("equity", 0.0),
                    effective_equity=state.get("effective_equity", state.get("equity", 0.0)),
                    peak_equity=state.get("peak_equity", 0.0),
                    max_drawdown=state.get("max_drawdown", 0.0),
                    current_positions=_build_live_positions(_psnap, state),
                )
            except Exception:
                pass

        return PortfolioState(
            capital=state.get("capital", 0.0),
            equity=state.get("equity", 0.0),
            effective_equity=state.get("effective_equity", state.get("equity", 0.0)),
            peak_equity=state.get("peak_equity", 0.0),
            max_drawdown=state.get("max_drawdown", 0.0),
            current_positions=[Position(**p) for p in positions]
        )
    except Exception as e:
        print(f"Error loading state: {e}")
        return PortfolioState(capital=0, equity=0, effective_equity=0, peak_equity=0, max_drawdown=0, current_positions=[])

_hist_caches: Dict[str, Dict[str, Any]] = {}


def load_history(equity_limit=1000, trades_limit=500, bot=None):
    cfg, _ = resolve(bot)
    key = (bot or BOT_ID).lower()
    # alpha4 trades real money on Bybit but the mirror writes no fills ledger,
    # so the paper signal book used to fill this page ($0.03 equity, 3,000+
    # paper trades) while the hero NAV showed the live account. Serve the
    # venue's own closed legs + the sampled LIVE equity curve instead.
    if key in BYBIT_LIVE_BOTS and _bybit_account is not None:
        try:
            venue = _bybit_account.get_venue_closed_pnl()
        except Exception:
            venue = None
        if venue:
            try:
                sess = _bybit_account.get_bybit_session() or {}
                curve = [{"time": time.strftime("%Y-%m-%dT%H:%M:%S",
                                                time.gmtime(float(p.get("t") or 0))),
                          "equity": float(p.get("e") or 0.0)}
                         for p in (sess.get("curve") or [])]
            except Exception:
                curve = []
            return TradeHistory(trades=venue[-trades_limit:],
                                equity_curve=curve[-equity_limit:])
    tf = P(cfg, "trades")
    ef = P(cfg, "equity")
    try:
        mt = (os.path.getmtime(tf), os.path.getmtime(ef))
    except Exception:
        mt = (None, None)
    slot = _hist_caches.get(key)
    # mtime-gated equity/history cache (mirrors _state_caches): kills the
    # per-request pandas tax on /fleet, /system, /performance, /daily...
    if slot is not None and slot.get("mtime") == mt:
        full_trades, full_equity = slot["trades"], slot["equity"]
    else:
        full_trades, full_equity = _read_history_files(tf, ef)
        _hist_caches[key] = {"mtime": mt, "trades": full_trades,
                             "equity": full_equity}
    trades = full_trades[-trades_limit:]
    equity_curve = full_equity[-equity_limit:]
    # Bounded tails: newest last. Full history available via full=1.
    return TradeHistory(trades=trades, equity_curve=equity_curve)


def _read_history_files(tf, ef):
    trades = []
    equity_curve = []

    try:
        if os.path.exists(tf):
            with open(tf, 'r', newline='', encoding='utf-8') as f:
                rows = list(csv.reader(f))
            if rows:
                header = rows[0]
                trades = []
                for r in rows[1:]:
                    if not r or all(not (c or '').strip() for c in r):
                        continue
                    rec = dict(zip(header, r + [None] * max(0, len(header) - len(r))))
                    # The trades CSV carries a 13th field (entry probability)
                    # with no header column; zip() drops it, so capture it
                    # positionally to feed the alpha-decay view.
                    if len(r) > len(header):
                        rec['probability'] = r[len(header)]

                    def _num(v):
                        try:
                            return float(v)
                        except (ValueError, TypeError):
                            return None

                    for key in ('entry', 'exit', 'pnl_pct', 'pnl_dollar', 'equity', 'trades', 'wr'):
                        if rec.get(key) is not None:
                            rec[key] = _num(rec[key])
                    if rec.get('probability') is not None:
                        rec['probability'] = _num(rec['probability']) or 0.0
                    if rec.get('pnl_dollar') is not None:
                        rec['pnl'] = rec['pnl_dollar']
                    trades.append(rec)
    except Exception as e:
        print(f"Error loading trades: {e}")

    try:
        if os.path.exists(ef):
            df_equity = pd.read_csv(ef)
            eq_records = df_equity.to_dict('records')
            for rec in eq_records:
                try:
                    rec['equity'] = float(rec['equity'])
                except (ValueError, TypeError):
                    pass
            equity_curve = eq_records
    except Exception as e:
        print(f"Error loading equity curve: {e}")

    return trades, equity_curve

# --- Endpoints ---

@app.get("/logs")
def get_logs(lines: int = 60, bot: str = None):
    return {"logs": load_logs(min(max(lines, 10), 500), bot=bot)}

@app.get("/state", response_model=PortfolioState)
def get_state(bot: str = None):
    return load_state(bot=bot)

@app.get("/history", response_model=TradeHistory)
def get_history(equity_limit: int = 1000, trades_limit: int = 500, full: bool = False, bot: str = None):
    if full:
        return load_history(equity_limit=10**9, trades_limit=10**9, bot=bot)
    return load_history(equity_limit=min(max(equity_limit, 50), 5000),
                        trades_limit=min(max(trades_limit, 50), 2000), bot=bot)

@app.post("/command")
def send_command(cmd: Command, bot: str = None):
    cfg, _ = resolve(bot)
    try:
        # Write command to the ALLOW-LISTED bot's file (never a raw path)
        with open(P(cfg, "cmd"), 'w') as f:
            json.dump(cmd.model_dump(), f)
        # Operator audit trail (observability): every command persisted.
        try:
            with open(os.path.join(DATA_DIR, "command_audit.jsonl"), 'a',
                      encoding='utf-8') as fh:
                fh.write(json.dumps({
                    "ts": datetime.now().isoformat(),
                    "bot": (bot or BOT_ID).lower(),
                    "action": cmd.action,
                    "params": cmd.params}) + "\n")
        except Exception:
            pass
        return {"status": "success", "message": f"Command {cmd.action} sent."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/health")
def health_check(bot: str = None):
    cfg, _ = resolve(bot)
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "files_present": {
            "state": os.path.exists(P(cfg, "state")),
            "trades": os.path.exists(P(cfg, "trades")),
            "equity": os.path.exists(P(cfg, "equity"))
        }
    }

# --- Observability helpers ---

def _jsonable(obj):
    """Recursively coerce numpy/pandas leftovers into plain JSON types."""
    try:
        import numpy as _np
        if isinstance(obj, _np.generic):
            return obj.item()
        if isinstance(obj, _np.ndarray):
            return obj.tolist()
    except Exception:
        pass
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, float) and (obj != obj or obj in (float('inf'), float('-inf'))):
        return None
    return obj


def _file_age(path):
    try:
        return round(time.time() - os.path.getmtime(path), 1)
    except Exception:
        return None


_state_caches: Dict[str, Dict[str, Any]] = {}


def _fast_json_load(path):
    """json.load, but via orjson when available (the big state files are 4-17MB)."""
    if _orjson is not None:
        with open(path, "rb") as f:
            return _orjson.loads(f.read())
    with open(path, "r") as f:
        return json.load(f)


def _load_state_cached(bot=None):
    """Parse each bot's state JSON once per mtime (per-bot cache slots)."""
    cfg, _ = resolve(bot)
    sp = P(cfg, "state")
    slot = _state_caches.setdefault((bot or BOT_ID).lower(), {"mtime": None, "state": None})
    try:
        mtime = os.path.getmtime(sp)
    except Exception:
        return None
    if slot["mtime"] != mtime:
        try:
            slot["state"] = _fast_json_load(sp)
            slot["mtime"] = mtime
        except Exception:
            return None
    return slot["state"]


def _load_alpha4_signal_cached():
    """Parse the isolated alpha4 live-signal ledger once per mtime."""
    slot = _state_caches.setdefault("alpha4_live_signal", {"mtime": None, "state": None})
    try:
        mtime = os.path.getmtime(ALPHA4_SIGNAL_STATE)
    except Exception:
        return None
    if slot["mtime"] != mtime:
        try:
            slot["state"] = _fast_json_load(ALPHA4_SIGNAL_STATE)
            slot["mtime"] = mtime
        except Exception:
            return None
    return slot["state"]


def _load_bybit_signal_cached():
    """Parse the mirror's live signal brain (alpha5_state.json) once per mtime.

    This is the ledger that defines which symbols the real Bybit book owns and
    the TP/SL/age to display for each live leg. Falls back to the legacy alpha4
    signal ledger if the alpha5 file is missing, so the overlay never goes blank.
    """
    slot = _state_caches.setdefault("bybit_signal", {"mtime": None, "state": None})
    path = BYBIT_SIGNAL_STATE if os.path.exists(BYBIT_SIGNAL_STATE) else ALPHA4_SIGNAL_STATE
    try:
        mtime = os.path.getmtime(path)
    except Exception:
        return None
    if slot["mtime"] != mtime:
        try:
            slot["state"] = _fast_json_load(path)
            slot["mtime"] = mtime
        except Exception:
            return None
    return slot["state"]


def _load_owned_state(bot=None):
    """Ledger that defines which live symbols this bot owns.

    alpha4's live book is driven by the Bybit mirror's signal brain
    (alpha5_state.json). The legacy alpha4_live_signal_state.json may be
    absent after live-path cleanup; fall back to the mirror signal state.
    """
    b = (bot or BOT_ID).lower()
    if b == "alpha4":
        sig = _load_alpha4_signal_cached()
        if sig is not None:
            return sig
        sig = _load_bybit_signal_cached()
        if sig is not None:
            return sig
    return _load_state_cached(bot)


def _tail_lines(path, n=5000):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.readlines()[-n:]
    except Exception:
        return []


@app.get("/risk")
def get_risk(bot: str = None):
    """Live risk-gate state: drawdown vs halt threshold, cooldown, sizing inputs."""
    cfg, crit = resolve(bot)
    s = _load_state_cached(bot)
    if s is None:
        raise HTTPException(status_code=500, detail="state unreadable")
    _is_a4_live = (bot or BOT_ID).lower() == "alpha4"
    _s_disp = _load_owned_state(bot) if _is_a4_live else s
    # Live overlay for equity/open_count/peak/dd; keep strategy halt fields from paper state.
    equity = float(s.get('equity', s.get('capital', 10.0)) or 0.0)
    peak = float(s.get('peak_equity', equity) or equity or 10.0)
    _live_max_dd = None
    if _has_live_overlay(bot):
        live = _snapshot_for(bot)
        if live:
            equity = float(live.get("equity", equity) or equity)
            # peak is max(paper peak, live equity) — backend read-only
            try:
                if equity > peak:
                    peak = equity
            except Exception:
                pass
        if (bot or BOT_ID).lower() in BYBIT_LIVE_BOTS and _bybit_account is not None:
            # alpha4: the paper peak belongs to a DIFFERENT book ($11.50 vs the
            # real account). Peak/DD must come from the sampled LIVE Bybit
            # equity curve — the same source /state and /fleet use — or /risk
            # contradicts the hero NAV.
            try:
                _sess = _bybit_account.get_bybit_session()
                if _sess:
                    peak = float(_sess.get("peak_equity") or equity or peak)
                    _live_max_dd = float(_sess.get("drawdown") or 0.0)
            except Exception:
                pass
    dd = max(0.0, (peak - equity) / peak) if peak else 0.0
    # max_drawdown should reflect larger of paper max and current live dd
    max_dd = float(s.get('max_drawdown', 0.0) or 0.0)
    if _live_max_dd is not None:
        max_dd = _live_max_dd
    try:
        if dd > max_dd:
            max_dd = dd
    except Exception:
        pass
    cooldown = int(_s_disp.get('cooldown_remaining', 0) or 0)
    risk_halted = dd >= crit
    total = int(_s_disp.get('total_trades', 0) or 0)
    wins = int(_s_disp.get('total_wins', 0) or 0)
    if (bot or BOT_ID).lower() in BYBIT_LIVE_BOTS and _bybit_account is not None:
        # Count/win-rate must describe the real Bybit book, not the paper brain.
        try:
            _vp = _bybit_account.get_venue_closed_pnl()
            if _vp:
                total = len(_vp)
                wins = sum(1 for _r in _vp if float(_r.get("pnl_dollar") or 0) > 0)
        except Exception:
            pass
    # Open count = the bot's LIVE positions (venue legs owned by this
    # bot), so /risk agrees with the /state positions grid and /fleet.
    # Paper-only legs are deliberately not counted. mirrored_open carries
    # the same figure (kept for callers that split book vs venue).
    open_count = len(_s_disp.get('open_positions', {}) or {})
    mirrored_open = open_count
    _lsnap = _positions_live_snapshot(bot)
    if _lsnap is not None:
        try:
            # Ownership set for the independence filter. alpha4's live Bybit
            # book follows ALPHA5's brain, so it must come from THAT ledger —
            # the alpha4 signal book is empty, which silently forced
            # open_count to 0 while 8 real legs were live.
            if (bot or BOT_ID).lower() in BYBIT_LIVE_BOTS:
                _own = _load_bybit_signal_cached()
            else:
                _own = _load_owned_state(bot)
            mirrored_open = len(_build_live_positions(_lsnap, _own))
            open_count = mirrored_open
        except Exception:
            open_count = len(_s_disp.get('open_positions', {}) or {})
            mirrored_open = open_count
    return {
        "equity": equity,
        "peak_equity": peak,
        "current_dd": dd,
        "max_drawdown": max_dd,
        "worst_drawdown_pct": float(s.get('worst_drawdown_pct', 0.0) or 0.0),
        "best_return_pct": float(s.get('best_return_pct', 0.0) or 0.0),
        "halt_threshold": crit,
        "risk_halted": risk_halted,
        "in_cooldown": cooldown > 0,
        "cooldown_remaining": cooldown,
        "consecutive_losses": int(_s_disp.get('consecutive_losses', 0) or 0),
        "kill_armed": bool(_s_disp.get('kill_armed', False)),
        "trading_enabled": bool(_s_disp.get('trading_enabled', True)),
        "stake_pct": _s_disp.get('stake_pct'),
        "leverage": _s_disp.get('leverage'),
        "total_trades": total,
        "total_wins": wins,
        "total_losses": int(_s_disp.get('total_losses', 0) or 0),
        "win_rate": (wins / total * 100) if total else 0.0,
        "open_count": open_count,
        "mirrored_open": mirrored_open,
        "last_update": _s_disp.get('last_update'),
        "state_age_sec": (_file_age(ALPHA4_SIGNAL_STATE) if _is_a4_live else _file_age(P(cfg, "state"))),
    }


@app.get("/funnel")
def get_funnel(lines: int = 5000, bot: str = None):
    """Entry-funnel telemetry parsed from the runner log tail (windowed totals)."""
    cfg, _ = resolve(bot)
    rows = _tail_lines(P(cfg, "runner_log"), n=min(max(lines, 100), 5000))
    pats = {
        "meta_pass": re.compile(r"META-PASS (\S+):"),
        "meta_filter": re.compile(r"META-FILTER (\S+):"),
        "maxpos_skip": re.compile(r"MAXPOS-SKIP (\S+):"),
        "margin_skip": re.compile(r"MARGIN-SKIP (\S+):"),
        "closed": re.compile(r"CLOSED (\S+) \S+: (\w+)"),
        "risk_halt": re.compile(r"RISK-HALT:"),
        "circuit_breaker": re.compile(r"CIRCUIT BREAKER:"),
    }
    # The runner logs no explicit OPEN line: entries = passes that survived
    # every skip gate. Derived, labelled as such in the response.
    counts = {"meta_pass": 0, "meta_filter": 0, "maxpos_skip": 0,
              "margin_skip": 0, "closed": 0, "entered_est": 0,
              "risk_halt": 0, "circuit_breaker": 0}
    per_symbol = {"pass": {}, "filter": {}}
    skip_reasons = {"maxpos": 0, "margin": 0, "meta_filter": 0}
    closes_by_reason: Dict[str, int] = {}
    last_halt = None
    last_cb = None
    for line in rows:
        if pats["meta_pass"].search(line):
            counts["meta_pass"] += 1
            sym = pats["meta_pass"].search(line).group(1)
            per_symbol["pass"][sym] = per_symbol["pass"].get(sym, 0) + 1
        if pats["meta_filter"].search(line):
            counts["meta_filter"] += 1
            skip_reasons["meta_filter"] += 1
            sym = pats["meta_filter"].search(line).group(1)
            per_symbol["filter"][sym] = per_symbol["filter"].get(sym, 0) + 1
        if pats["maxpos_skip"].search(line):
            counts["maxpos_skip"] += 1
            skip_reasons["maxpos"] += 1
        if pats["margin_skip"].search(line):
            counts["margin_skip"] += 1
            skip_reasons["margin"] += 1
        m = pats["closed"].search(line)
        if m:
            counts["closed"] += 1
            closes_by_reason[m.group(2)] = closes_by_reason.get(m.group(2), 0) + 1
        if pats["risk_halt"].search(line):
            counts["risk_halt"] += 1
            last_halt = line.strip()[-120:]
        if pats["circuit_breaker"].search(line):
            counts["circuit_breaker"] += 1
            last_cb = line.strip()[-120:]
    counts["entered_est"] = max(
        0, counts["meta_pass"] - counts["maxpos_skip"] - counts["margin_skip"])
    return {
        "window_lines": len(rows),
        "counts": counts,
        "skip_reasons": skip_reasons,
        "closes_by_reason": closes_by_reason,
        "top_passed": sorted(per_symbol["pass"].items(), key=lambda kv: kv[1], reverse=True)[:10],
        "top_filtered": sorted(per_symbol["filter"].items(), key=lambda kv: kv[1], reverse=True)[:10],
        "last_risk_halt": last_halt,
        "last_circuit_breaker": last_cb,
        "log_age_sec": _file_age(P(cfg, "runner_log")),
    }


_model_cache: Dict[str, Any] = {"mtime": None, "payload": None}

# Runner code-default meta thresholds (mirror of META_THRESHOLD in each
# *_dry_runner.py; tune files override these at runtime).
META_THRESHOLD_DEFAULT = {
    # Active fleet only (operator directives 2026-10-05 / 2026-10-06).
    "alpha1": 0.68,
    "alpha2": 0.68,
    "alpha3": 0.68,  # OPERATOR 2026-10-06 (was 0.59)
    "alpha4": 0.68,  # OPERATOR 2026-10-06 (was 0.59)
    "alpha5": 0.68,  # ALPHA5-E002, raised from 0.61 on 2026-10-02
    "alpha7": 0.63,
    "alpha8": 0.71,
    "alpha9": 0.68,
    "alphax": 0.71,
    "alpha_edge": 0.71,  # EDGE freeze override (scripts/edge_freeze.py)
}


@app.get("/model")
def get_model(bot: str = None):
    """Meta-labeler artifact card: threshold, features, training metrics.

    CALIB-E001: shared RF artifact + per-bot Platt calibration map (applied
    in every runner as apply_calibration(bot, raw_prob)). Response includes
    `calibration` when a map exists for the requested bot.
    """
    global _model_cache
    try:
        mtime = os.path.getmtime(META_JOBLIB)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"artifact missing: {e}")
    if _model_cache["mtime"] != mtime:
        try:
            import joblib
            art = joblib.load(META_JOBLIB)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"artifact unreadable: {e}")
        feats = list(art.get('features', []) or [])
        model = art.get('model')
        payload = {
            "threshold": art.get('threshold'),
            "n_features": len(feats),
            "features": feats,
            "model_type": type(model).__name__ if model is not None else None,
            "n_estimators": getattr(model, 'n_estimators', None),
            "max_depth": getattr(model, 'max_depth', None),
            "config": art.get('config'),
            "artifact_mtime": datetime.fromtimestamp(mtime).isoformat(),
        }
        try:
            with open(META_METRICS, 'r') as f:
                m = json.load(f)
            payload["best_threshold"] = m.get('best_threshold')
            payload["oof_metrics"] = m.get('oof_metrics')
            payload["fold_metrics"] = m.get('fold_metrics')
            fi = m.get('feature_importance') or []
            if isinstance(fi, dict):
                pairs = list(fi.items())
            else:
                pairs = [(d.get('feature'), d.get('importance', 0))
                         for d in fi if isinstance(d, dict) and 'feature' in d]
            payload["top_features"] = sorted(pairs, key=lambda kv: kv[1] or 0,
                                             reverse=True)[:10]
            payload["metrics_mtime"] = datetime.fromtimestamp(os.path.getmtime(META_METRICS)).isoformat()
        except Exception:
            payload["metrics_error"] = "metrics file unreadable"
        _model_cache = {"mtime": mtime, "payload": payload}
    base = _jsonable(_model_cache["payload"])
    # Per-bot calibration overlay (CALIB-E001): enrich with this bot's map
    try:
        b = (bot or BOT_ID).lower()
        if b in FILE_MAP:
            cal_path = os.path.join(_MODEL_DIR, f"calibration_{b}.json")
            if os.path.exists(cal_path):
                with open(cal_path, 'r') as fh:
                    cal = json.load(fh)
                base = dict(base)
                base["calibration"] = cal
                base["calibration_bot"] = b
            else:
                base = dict(base)
                base["calibration"] = None
            # Effective live gate for this bot: tune file overrides the
            # runner's code default, which overrides the artifact default.
            # Mirrors META_THRESHOLD in each *_dry_runner.py (read-only copy;
            # importing runners here would trip their single-instance mutex).
            base["effective_threshold"] = META_THRESHOLD_DEFAULT.get(
                b, base.get("threshold"))
            base["threshold_source"] = "runner code default"
            tp = os.path.join(DATA_DIR, f"{b}_tune.json")
            try:
                if os.path.exists(tp):
                    with open(tp, 'r') as fh:
                        _t = json.load(fh).get("threshold")
                    if _t is not None:
                        base["effective_threshold"] = _t
                        base["threshold_source"] = "tune file override"
            except Exception:
                pass
            # Alpha 1 loads its own artifact (promoted from repo 22).
            if b == "alpha1":
                a1 = os.path.join(_MODEL_DIR, "meta_labeler_alpha1.joblib")
                if os.path.exists(a1):
                    base["own_artifact"] = os.path.basename(a1)
                    base["own_artifact_mtime"] = datetime.fromtimestamp(
                        os.path.getmtime(a1)).isoformat()
    except Exception:
        pass
    return base

    return _jsonable(_model_cache["payload"])


_MODEL_DIR = os.path.dirname(META_JOBLIB)
_CAND_DIR = os.path.join(_MODEL_DIR, "candidate")
_CAND_JOBLIB = os.path.join(_CAND_DIR, "meta_labeler.joblib")
_CAND_METRICS = os.path.join(_CAND_DIR, "meta_labeler_metrics.json")
_CAND_REPORT = os.path.join(_CAND_DIR, "report.json")


@app.get("/model_candidate")
def get_model_candidate():
    """Weekly-retrain candidate card + comparison vs production."""
    if not (os.path.exists(_CAND_JOBLIB) and os.path.exists(_CAND_REPORT)):
        return {"status": "missing",
                "note": "No candidate yet. The weekly retrain (Sundays 02:00) "
                        "publishes one when Omega's gate passes."}
    try:
        with open(_CAND_REPORT, encoding='utf-8') as fh:
            report = json.load(fh)
    except Exception as e:
        return {"status": "unreadable", "detail": str(e)}
    card = dict((report.get("candidate") or {}))
    try:
        import joblib as _jl
        art = _jl.load(_CAND_JOBLIB)
        card["n_features"] = len(art.get('features', []) or [])
        card["model_type"] = type(art.get('model')).__name__ \
            if art.get('model') is not None else None
        card["artifact_mtime"] = datetime.fromtimestamp(
            os.path.getmtime(_CAND_JOBLIB)).isoformat()
    except Exception as e:
        card["artifact_error"] = str(e)[:200]
    return {"status": "ok", "candidate": card,
            "production": report.get("production"),
            "promote_worthy": report.get("promote_worthy"),
            "report_ts": report.get("ts"), "note": report.get("note"),
            "restart_required_after_promote": True}


@app.post("/model/promote")
def promote_model():
    """Operator-approved promotion via the shared governor helper.

    Hot-reload (Phase 3): runners pick the new artifact up within one cycle,
    backend cache self-clears on mtime — no restart. Every attempt is
    audit-logged; production is NEVER overwritten without a backup.
    """
    try:
        import omega_governor as _GOVM
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail=f"governor import failed: {e}")
    try:
        result = _GOVM.promote_candidate()
        result.update(status="success")
        global _model_cache
        _model_cache = {"mtime": None, "payload": None}
    except FileNotFoundError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    try:
        with open(os.path.join(DATA_DIR, "command_audit.jsonl"), 'a',
                  encoding='utf-8') as fh:
            fh.write(json.dumps({
                "ts": datetime.now().isoformat(), "bot": "model",
                "action": "promote", "params": result}) + "\n")
    except Exception:
        pass
    return result


@app.get("/botlogs")
def get_botlogs(lines: int = 100, bot: str = None):
    cfg, _ = resolve(bot)
    rows = _tail_lines(P(cfg, "bot_log"), n=min(max(lines, 10), 2000))
    return {"logs": rows, "log_age_sec": _file_age(P(cfg, "bot_log"))}


@app.get("/system")
def get_system(bot: str = None):
    """Freshness + integrity of every data source; backend-measured fetch latency."""
    cfg, _ = resolve(bot)
    t0 = time.time()
    state_ok = _load_state_cached(bot) is not None
    t_state = round((time.time() - t0) * 1000, 1)
    t1 = time.time()
    load_history(bot=bot)
    t_hist = round((time.time() - t1) * 1000, 1)
    bot_tail = _tail_lines(P(cfg, "bot_log"), n=200)
    bot_errors = [l.strip()[-160:] for l in bot_tail
                  if re.search(r"ERROR|Conflict|Traceback|CRITICAL", l)]
    kill_rows = []
    try:
        kp = P(cfg, "kill_log")
        if os.path.exists(kp):
            with open(kp, 'r', newline='', encoding='utf-8') as f:
                kill_rows = [r for r in csv.reader(f) if r][-5:]
    except Exception:
        pass
    pending_cmd = None
    try:
        cp = P(cfg, "cmd")
        if os.path.exists(cp):
            with open(cp, 'r') as f:
                pending_cmd = json.load(f)
    except Exception:
        pending_cmd = {"unreadable": True}
    files = {}
    for name, p in (("state", P(cfg, "state")), ("trades", P(cfg, "trades")),
                    ("equity", P(cfg, "equity")), ("runner_log", P(cfg, "runner_log")),
                    ("bot_log", P(cfg, "bot_log"))):
        try:
            files[name] = {"present": True, "age_sec": _file_age(p),
                           "bytes": os.path.getsize(p)}
        except Exception:
            files[name] = {"present": False, "age_sec": None, "bytes": 0}
    return {
        "state_readable": state_ok,
        "files": files,
        "bot_recent_errors": bot_errors[-5:],
        "bot_error_count_window": len(bot_errors),
        "kill_ledger_tail": kill_rows,
        "pending_command": pending_cmd,
        "latency_ms": {"state_read": t_state, "history_read": t_hist},
        "timestamp": datetime.now().isoformat(),
    }


_TTL_MEMO: Dict[str, Any] = {}

def _memo(key, ttl, compute):
    """Tiny TTL memo for read-only aggregates that are pure functions of disk."""
    now = time.time()
    slot = _TTL_MEMO.get(key)
    if slot and (now - slot[0]) < ttl:
        return slot[1]
    val = compute()
    _TTL_MEMO[key] = (now, val)
    return val


@app.get("/analytics")
def get_analytics(bot: str = None):
    return _memo(f"analytics:{bot}", 10.0, lambda: _get_analytics_body(bot))


def _get_analytics_body(bot: str = None):
    """Risk + attribution + health reports (thin wrapper over analytics.py)."""
    cfg, _ = resolve(bot)
    if vis is None:
        raise HTTPException(status_code=500, detail="analytics module unavailable")
    sp = Path(P(cfg, "state"))
    out: Dict[str, Any] = {}
    try:
        out["risk"] = vis.get_risk_report(sp)
    except Exception as e:
        out["risk_error"] = str(e)[:200]
    try:
        out["attribution"] = vis.get_attribution_report(sp)
    except Exception as e:
        out["attribution_error"] = str(e)[:200]
    try:
        out["health"] = vis.health_checks(sp)
    except Exception as e:
        out["health_error"] = str(e)[:200]
    return _jsonable(out)


# --- Honest returns engine (principal-grade methodology) ---
# Crypto calendar: markets never close -> 365-day annualization basis.
PPY = {"15m": 365 * 24 * 4, "1H": 365 * 24, "1D": 365}
# Pandas 3.x offset aliases for the public freq names above.
PD_FREQ = {"15m": "15min", "1H": "1h", "1D": "D"}

def _load_nav(bot=None):
    """NAV series from the equity log: (times, nav). None-safe."""
    cfg, _ = resolve(bot)
    try:
        df = pd.read_csv(P(cfg, "equity"), parse_dates=["time"])
    except Exception:
        return None, None
    if df.empty or "effective_equity" not in df.columns:
        return None, None
    df = df.dropna(subset=["time", "effective_equity"]).sort_values("time")
    df = df.drop_duplicates(subset=["time"], keep="last")
    try:
        nav = pd.to_numeric(df["effective_equity"], errors="coerce").dropna()
    except Exception:
        return None, None
    times = df.loc[nav.index, "time"]
    return times.reset_index(drop=True), nav.reset_index(drop=True)


def _dd_episodes(nav, times):
    """Underwater episodes: depth, duration, recovery. Pure python, no look-ahead."""
    peak = float("-inf")
    episodes = []
    cur = None
    vals = list(nav)
    for i, v in enumerate(vals):
        v = float(v)
        if v >= peak:
            peak = v
            if cur is not None:
                cur["recovered"] = True
                cur["end"] = times.iloc[i].isoformat() if hasattr(times.iloc[i], "isoformat") else str(times.iloc[i])
                episodes.append(cur)
                cur = None
        else:
            dd = (peak - v) / peak if peak else 0.0
            if cur is None:
                t0 = times.iloc[i - 1] if i > 0 else times.iloc[i]
                cur = {"peak": peak, "trough": v, "depth": dd, "bars": 1,
                       "start": t0.isoformat() if hasattr(t0, "isoformat") else str(t0),
                       "recovered": False, "end": None}
            else:
                cur["bars"] += 1
                if dd > cur["depth"]:
                    cur["depth"] = dd
                    cur["trough"] = v
    if cur is not None:
        episodes.append(cur)
    episodes.sort(key=lambda e: e["depth"], reverse=True)
    return episodes


@app.get("/performance")
def get_performance(freq: str = "raw", bot: str = None):
    """Fund-style tearsheet inputs with stated methodology (no inflated ratios)."""
    times, nav = _load_nav(bot)
    if nav is None or len(nav) < 2:
        raise HTTPException(status_code=500, detail="insufficient equity history")
    method = {"calendar": "crypto 365d", "risk_free": 0.0, "nav": "effective_equity"}
    if freq in PPY:
        frame = pd.DataFrame({"t": pd.to_datetime(times), "nav": nav.values})
        rs = frame.set_index("t")["nav"].resample(PD_FREQ[freq]).last().dropna()
        times = rs.index.to_series().reset_index(drop=True)
        nav = rs.reset_index(drop=True)
        method["resample"] = freq
        ppy = PPY[freq]
    else:
        freq = "raw"
        method["resample"] = "none (native ~10s cadence)"
        ppy = None
    n = len(nav)
    nav0, nav1 = float(nav.iloc[0]), float(nav.iloc[-1])
    total_ret = (nav1 - nav0) / nav0 if nav0 else 0.0
    span_sec = max((pd.to_datetime(times.iloc[-1]) - pd.to_datetime(times.iloc[0])).total_seconds(), 1.0)
    years = span_sec / 31536000.0
    # Annualized ratios need a real window: with days of history, CAGR/Sharpe
    # explode into fantasy numbers (e.g. Sharpe 25, CAGR 1e40). Withhold them
    # and say why — a principal trusts withheld numbers over absurd ones.
    credible = years >= 30.0 / 365.0 and n >= 30
    method["annualized_credible"] = credible
    if not credible:
        method["withheld"] = ("window too short for annualized ratios "
                              f"({span_sec / 86400.0:.1f}d, {n} points); "
                              "total return and drawdowns below are exact")
    cagr = (((nav1 / nav0) ** (1.0 / years) - 1.0)
            if (credible and nav0 and nav1 > 0) else None)
    rets = nav.pct_change().dropna()
    out: Dict[str, Any] = {
        "freq": freq, "method": method, "n_points": n,
        "nav_start": nav0, "nav_end": nav1, "total_return": total_ret,
        "window_years": years,
        "window_start": str(times.iloc[0]), "window_end": str(times.iloc[-1]),
        "cagr": cagr,
    }
    if credible and len(rets) >= 2 and float(rets.std() or 0) > 0 and ppy:
        mu, sd = float(rets.mean()), float(rets.std())
        out["sharpe"] = mu / sd * (ppy ** 0.5)
        dn = rets[rets < 0]
        out["sortino"] = mu / float(dn.std()) * (ppy ** 0.5) if len(dn) >= 2 and float(dn.std() or 0) > 0 else None
    else:
        out["sharpe"] = None
        out["sortino"] = None
    peak = float(nav.cummax().iloc[-1])
    max_dd = float(((nav.cummax() - nav) / nav.cummax()).max() or 0.0)
    out["max_dd"] = max_dd
    out["calmar"] = (cagr / max_dd) if (cagr is not None and max_dd > 0) else None
    out["dd_episodes"] = _dd_episodes(nav, times)[:5]
    # NAV curve (thin to <=1500 points) + underwater, rebased to 100
    step = max(1, n // 1500)
    idx = list(range(0, n, step))
    if idx[-1] != n - 1:
        idx.append(n - 1)
    base = nav0 or 1.0
    uw = ((nav.cummax() - nav) / nav.cummax()).fillna(0.0)
    out["nav_curve"] = [{"t": str(times.iloc[i]), "nav": float(nav.iloc[i]),
                         "rebased": float(nav.iloc[i]) / base * 100.0,
                         "underwater": float(uw.iloc[i])} for i in idx]
    # Monthly returns matrix
    try:
        mf = pd.DataFrame({"t": pd.to_datetime(times), "nav": nav.values}).set_index("t")["nav"]
        me = mf.resample("ME").last()
        mr = me.pct_change().dropna()
        mat: Dict[str, Dict[str, float]] = {}
        for ts, v in mr.items():
            mat.setdefault(str(ts.year), {})[f"{ts.month:02d}"] = float(v)
        out["monthly"] = mat
    except Exception:
        out["monthly"] = {}
    # Rolling 21-period Sharpe + vol (on resampled returns)
    try:
        roll_mu = rets.rolling(21).mean()
        roll_sd = rets.rolling(21).std()
        rr = (roll_mu / roll_sd * ((ppy or 1) ** 0.5)).dropna() if ppy else None
        out["rolling_sharpe_21"] = [None if pd.isna(x) else float(x) for x in (rr or [])][-120:]
        out["rolling_vol_21"] = [None if pd.isna(x) else float(x) for x in roll_sd.dropna()][-120:]
    except Exception:
        out["rolling_sharpe_21"] = []
        out["rolling_vol_21"] = []
    # Trade-level economics from the closed-trade log
    try:
        hist = load_history(bot=bot).trades
        pnls = [float(t["pnl_dollar"]) for t in hist
                if t.get("pnl_dollar") not in (None, "")]
        gp = sum(p for p in pnls if p > 0)
        gl = -sum(p for p in pnls if p <= 0)
        streak = best = cur = 0
        lstreak = lbl = cl = 0
        for p in pnls:
            if p > 0:
                cur += 1
                best = max(best, cur)
                cl = 0
            else:
                cl += 1
                lbl = max(lbl, cl)
                cur = 0
        by_dir: Dict[str, Dict[str, float]] = {}
        by_reason: Dict[str, Dict[str, float]] = {}
        for t in hist:
            p = float(t.get("pnl_dollar") or 0.0)
            d = by_dir.setdefault(str(t.get("dir", "?")), {"n": 0, "pnl": 0.0, "wins": 0})
            d["n"] += 1
            d["pnl"] += p
            d["wins"] += 1 if p > 0 else 0
            r_ = by_reason.setdefault(str(t.get("reason", "?")), {"n": 0, "pnl": 0.0, "wins": 0})
            r_["n"] += 1
            r_["pnl"] += p
            r_["wins"] += 1 if p > 0 else 0
        # Fee-drag estimate: 0.10% round-trip x notional, notional ~= 2.4x equity
        # at close (12% stake x 20x). Clearly an estimate, not ledger truth.
        fee_est = sum(abs(float(t.get("equity") or 0.0)) * 2.4 * 0.001 for t in hist)
        # Hour-of-day economics (UTC; trade `time` is written in UTC).
        # Same {n,pnl,wins} shape as by_direction/by_reason, plus win_rate/avg
        # for direct rendering. by_hour_barrier covers TP/SL exits only so the
        # panel can toggle between all-exits and barrier-only views.
        by_hour: Dict[str, Dict[str, float]] = {}
        by_hour_barrier: Dict[str, Dict[str, float]] = {}
        for t in hist:
            p = float(t.get("pnl_dollar") or 0.0)
            try:
                hh = datetime.fromisoformat(str(t.get("time", ""))).hour
            except Exception:
                continue
            h = by_hour.setdefault(str(hh), {"n": 0, "pnl": 0.0, "wins": 0})
            h["n"] += 1
            h["pnl"] += p
            h["wins"] += 1 if p > 0 else 0
            if str(t.get("reason", "")) in ("TP", "SL"):
                b = by_hour_barrier.setdefault(str(hh), {"n": 0, "pnl": 0.0, "wins": 0})
                b["n"] += 1
                b["pnl"] += p
                b["wins"] += 1 if p > 0 else 0
        for _bucket in (by_hour, by_hour_barrier):
            for _k, _v in _bucket.items():
                _v["win_rate"] = (_v["wins"] / _v["n"]) if _v["n"] else 0.0
                _v["avg"] = (_v["pnl"] / _v["n"]) if _v["n"] else 0.0
        out["trade_econ"] = {
            "n": len(pnls),
            "win_streak_max": best, "loss_streak_max": lbl,
            "avg_win": (gp / sum(1 for p in pnls if p > 0)) if any(p > 0 for p in pnls) else 0.0,
            "avg_loss": (-gl / sum(1 for p in pnls if p <= 0)) if any(p <= 0 for p in pnls) else 0.0,
            "payoff": (gp / sum(1 for p in pnls if p > 0)) / (gl / sum(1 for p in pnls if p <= 0)) if gl > 0 and any(p > 0 for p in pnls) else None,
            "expectancy": sum(pnls) / len(pnls) if pnls else 0.0,
            "profit_factor": (gp / gl) if gl > 0 else None,
            "fee_drag_est": fee_est,
            "fee_method": "est: 0.10% round-trip x 2.4x equity-at-close per trade",
            "by_direction": by_dir, "by_reason": by_reason,
            "by_hour": by_hour, "by_hour_barrier": by_hour_barrier,
            "by_hour_tz": "UTC",
        }
    except Exception as e:
        out["trade_econ_error"] = str(e)[:200]
    return _jsonable(out)


@app.get("/benchmark")
def get_benchmark(bot: str = None):
    """BTC buy-and-hold over the overlapping window, from stored price history."""
    times, nav = _load_nav(bot)
    if nav is None or len(nav) < 2:
        raise HTTPException(status_code=500, detail="insufficient equity history")
    s = _load_state_cached(bot)
    if s is None:
        raise HTTPException(status_code=500, detail="price history unreadable")
    bars = ((s.get("price_history") or {}).get("BTCUSDT") or [])
    if len(bars) < 2:
        raise HTTPException(status_code=500, detail="BTC history too short")
    btc = pd.DataFrame([{"t": pd.to_datetime(b.get("close_time"), unit="ms", utc=True),
                         "c": float(b["close"])} for b in bars
                        if b.get("close") and b.get("close_time")])
    if btc.empty:
        raise HTTPException(status_code=500, detail="BTC closes unusable")
    t0 = pd.to_datetime(times.iloc[0], utc=True)
    t1 = pd.to_datetime(times.iloc[-1], utc=True)
    btc = btc[(btc["t"] >= t0) & (btc["t"] <= t1)]
    if len(btc) < 2:
        raise HTTPException(status_code=500, detail="no BTC overlap with strategy window")
    b0 = float(btc["c"].iloc[0])
    curve = [{"t": str(r["t"]), "rebased": float(r["c"]) / b0 * 100.0} for _, r in btc.iterrows()]
    btc_ret = (float(btc["c"].iloc[-1]) - b0) / b0 if b0 else 0.0
    nav0, nav1 = float(nav.iloc[0]), float(nav.iloc[-1])
    strat_ret = (nav1 - nav0) / nav0 if nav0 else 0.0
    return _jsonable({
        "symbol": "BTCUSDT", "method": "buy-and-hold, rebased to 100 at overlap start",
        "window_start": str(btc["t"].iloc[0]), "window_end": str(btc["t"].iloc[-1]),
        "n_points": len(curve), "curve": curve,
        "btc_return": btc_ret, "strategy_return": strat_ret,
        "excess_return": strat_ret - btc_ret,
    })


def _stored_history(bot=None):
    """Stored 1m bars per symbol (runner-maintained, no network)."""
    s = _load_state_cached(bot)
    return (s.get("price_history") or {}) if s else {}


@app.get("/ticker")
def get_ticker(bot: str = None):
    """Universe tape: last price + change over the stored window, per symbol."""
    ph = _stored_history(bot)
    out = []
    for sym, bars in ph.items():
        try:
            if not bars or len(bars) < 2:
                continue
            first = float(bars[0]["close"])
            last = float(bars[-1]["close"])
            chg = (last - first) / first * 100 if first else 0.0
            out.append({"symbol": sym, "last": last, "chg_pct": round(chg, 2),
                        "bars": len(bars)})
        except Exception:
            continue
    out.sort(key=lambda r: r["symbol"])
    return {"tickers": out, "count": len(out)}


@app.get("/klines")
def get_klines(symbol: str = "BTCUSDT", n: int = 120, bot: str = None):
    """Stored 1m OHLC for candle charts (system feed, not live exchange)."""
    ph = _stored_history(bot)
    bars = ph.get(symbol.upper()) or []
    n = min(max(int(n), 10), 500)
    tail = bars[-n:]
    out = []
    for b in tail:
        try:
            out.append({"t": b.get("close_time"), "o": float(b["open"]),
                        "h": float(b["high"]), "l": float(b["low"]),
                        "c": float(b["close"]), "v": float(b.get("volume", 0) or 0)})
        except Exception:
            continue
    return {"symbol": symbol.upper(), "interval": "1m", "source": "stored system feed",
            "n": len(out), "klines": out}


BOT_NAMES = {"alpha1": "Alpha 1", "alpha2": "Alpha 2", "alpha3": "Alpha 3", "alpha4": "Alpha 4", "alpha5": "Alpha 5", "alpha6": "Alpha 6", "alpha7": "Alpha 7", "alpha8": "Alpha 8", "alpha9": "Alpha 9", "alphax": "Alpha X", "alpha_edge": "Alpha Edge", "alpha_dir15": "Alpha DIR15 (paper)", "alpha_long96": "Alpha LONG96 (paper)", "alpha_dip48": "Alpha DIP48 (paper)"}


def _period_stats(bot, period, n):
    """Freqtrade-style calendar stats: profit/loss + counts per period.

    period: 'D' (daily), 'W' (weekly), 'ME' (monthly). Buckets by trade
    exit time; missing/unparseable times fall into the newest bucket.
    """
    cfg, _ = resolve(bot)
    try:
        hist = load_history(trades_limit=10 ** 9, bot=bot).trades
    except Exception:
        hist = []
    if not hist:
        return {"period": period, "n": n, "buckets": []}
    rows = []
    for t in hist:
        try:
            p = float(t.get("pnl_dollar") or 0.0)
        except (ValueError, TypeError):
            p = 0.0
        ts = t.get("exit_time") or t.get("time") or t.get("exit") or ""
        try:
            dt = pd.to_datetime(ts, utc=True)
            if pd.isna(dt):
                raise ValueError
        except Exception:
            dt = None
        rows.append((dt, p))
    now = pd.Timestamp.now(tz="UTC")
    buckets = []
    for i in range(max(1, min(int(n), 90))):
        if period == "D":
            end = (now - pd.Timedelta(days=i)).normalize() + pd.Timedelta(days=1)
            start = end - pd.Timedelta(days=1)
            label = start.strftime("%Y-%m-%d")
        elif period == "W":
            end = (now - pd.Timedelta(weeks=i)).normalize()
            start = end - pd.Timedelta(weeks=1)
            label = start.strftime("%Y-W%V")
        else:
            end = (now - pd.DateOffset(months=i)).replace(day=1)
            start = (end - pd.DateOffset(months=1)).replace(day=1)
            label = start.strftime("%Y-%m")
        ps = [p for dt, p in rows if dt is not None and start <= dt < end]
        if i == 0:
            ps += [p for dt, p in rows if dt is None]
        buckets.append({"label": label, "pnl": round(sum(ps), 4),
                        "trades": len(ps),
                        "wins": sum(1 for p in ps if p > 0)})
    return {"period": period, "n": n, "buckets": buckets}


@app.get("/daily")
def get_daily(n: int = 7, bot: str = None):
    return _jsonable(_period_stats(bot, "D", n))


@app.get("/weekly")
def get_weekly(n: int = 4, bot: str = None):
    return _jsonable(_period_stats(bot, "W", n))


@app.get("/monthly")
def get_monthly(n: int = 3, bot: str = None):
    return _jsonable(_period_stats(bot, "ME", n))


def _prob_bucket(p):
    try:
        p = float(p)
    except (ValueError, TypeError):
        return "unknown"
    if p < 0.60:
        return "0.59-0.60"
    if p < 0.65:
        return "0.60-0.65"
    if p < 0.70:
        return "0.65-0.70"
    return "0.70+"


def _tag_stats_impl(bot, by, pair=None):
    cfg, _ = resolve(bot)
    try:
        hist = load_history(trades_limit=10 ** 9, bot=bot).trades
    except Exception:
        hist = []
    groups = {}
    for t in hist:
        if pair and str(t.get("symbol", "")).upper() != pair.upper():
            continue
        try:
            p = float(t.get("pnl_dollar") or 0.0)
        except (ValueError, TypeError):
            p = 0.0
        entry = _prob_bucket(t.get("probability"))
        exit_r = str(t.get("reason", "?"))
        key = entry if by == "entry" else exit_r if by == "exit" else f"{entry} x {exit_r}"
        g = groups.setdefault(key, {"n": 0, "pnl": 0.0, "wins": 0})
        g["n"] += 1
        g["pnl"] += p
        g["wins"] += 1 if p > 0 else 0
    out = [{"key": k, "n": v["n"], "pnl": round(v["pnl"], 4),
            "wins": v["wins"],
            "win_rate": round(v["wins"] / v["n"] * 100, 1) if v["n"] else 0.0,
            "avg": round(v["pnl"] / v["n"], 4) if v["n"] else 0.0}
           for k, v in sorted(groups.items(), key=lambda kv: kv[1]["pnl"])]
    return {"by": by, "pair": pair, "groups": out}


@app.get("/entries")
def get_entries(pair: str = None, bot: str = None):
    return _jsonable(_tag_stats_impl(bot, "entry", pair))


@app.get("/exits")
def get_exits(pair: str = None, bot: str = None):
    return _jsonable(_tag_stats_impl(bot, "exit", pair))


@app.get("/mix_tags")
def get_mix_tags(pair: str = None, bot: str = None):
    return _jsonable(_tag_stats_impl(bot, "mix", pair))


@app.get("/stats")
def get_stats(bot: str = None):
    """Exit-reason mix + holding-time stats (extends trade_econ)."""
    cfg, _ = resolve(bot)
    try:
        hist = load_history(trades_limit=10 ** 9, bot=bot).trades
    except Exception:
        hist = []
    by_reason = {}
    durs = []
    for t in hist:
        r = str(t.get("reason", "?"))
        try:
            p = float(t.get("pnl_dollar") or 0.0)
        except (ValueError, TypeError):
            p = 0.0
        g = by_reason.setdefault(r, {"n": 0, "pnl": 0.0, "wins": 0})
        g["n"] += 1
        g["pnl"] += p
        g["wins"] += 1 if p > 0 else 0
        for dk in ("duration_bars", "duration", "bars"):
            try:
                d = float(t.get(dk)) if t.get(dk) not in (None, "") else None
            except (ValueError, TypeError):
                d = None
            if d is not None:
                durs.append(d)
                break
    import statistics as _st
    return _jsonable({
        "n": len(hist),
        "by_reason": {k: {"n": v["n"], "pnl": round(v["pnl"], 4),
                          "wins": v["wins"]} for k, v in by_reason.items()},
        "avg_hold_bars": round(_st.mean(durs), 1) if durs else None,
        "median_hold_bars": round(_st.median(durs), 1) if durs else None,
    })


@app.get("/balance")
def get_balance(bot: str = None):
    """Capital committed vs free — live bots use real account, others paper ledger."""
    cfg, _ = resolve(bot)
    if _has_live_overlay(bot):
        live = _snapshot_for(bot)
        if live:
            # Independence: committed/open/unreal only for symbols this bot owns (paper open_positions keys).
            s_live = _load_owned_state(bot)
            owned = set()
            try:
                if isinstance(s_live, dict):
                    owned = set((s_live.get("open_positions") or {}).keys())
            except Exception:
                owned = set()
            equity = float(live.get("equity", 0) or 0)
            # Filter live positions to owned symbols
            owned_live = [p for p in (live.get("positions") or []) if str(p.get("symbol","")) in owned] if owned else []
            committed = 0.0
            for p in owned_live:
                try:
                    committed += abs(float(p.get("notional", 0) or 0))
                except Exception:
                    continue
            if committed == 0 and owned_live:
                for p in owned_live:
                    try:
                        amt = float(p.get("positionAmt", 0) or 0)
                        mark = float(p.get("markPrice", p.get("entryPrice", 0)) or 0)
                        committed += abs(amt) * mark
                    except Exception:
                        continue
            # Unreal for owned only
            unreal_owned = 0.0
            try:
                unreal_owned = sum(float(p.get("unRealizedProfit", 0) or 0) for p in owned_live)
                if unreal_owned == 0 and owned_live:
                    unreal_owned = 0.0
            except Exception:
                unreal_owned = 0.0
            avail = float(live.get("available", equity) or equity)
            return _jsonable({
                "equity": equity,
                "committed_notional": round(committed, 4),
                "free": round(avail, 4),
                # Live open positions (venue legs owned by this bot) — paper-only
                # legs are deliberately not counted.
                "open_count": len(owned_live),
                "mirrored_open": len(owned_live),
                "currency": "USDT (LIVE)",
                "unrealized": round(unreal_owned, 4),
                "unrealized_total": round(float(live.get("unrealized", 0) or 0), 4),
                "wallet": round(float(live.get("wallet", equity) or equity), 4),
            })
    s = _load_state_cached(bot)
    if s is None:
        raise HTTPException(status_code=500, detail="state unreadable")
    equity = float(s.get('equity', s.get('capital', 0.0)) or 0.0)
    committed = 0.0
    qtys = {}
    for sym, pos in ((s.get('open_positions') or {}).items()):
        if not isinstance(pos, dict) or 'entry_price' not in pos:
            continue
        try:
            entry = float(pos.get('entry_price') or 0.0)
            qty = float(pos.get('quantity', 0) or 0.0)
            committed += entry * qty
            qtys[sym] = qtys.get(sym, 0.0) + qty
        except Exception:
            continue
    # Live bot (alpha8): count its real mainnet legs, not the ledger book.
    _n_open = len(s.get('open_positions', {}) or {})
    _psnap = _positions_live_snapshot(bot)
    if _psnap is not None:
        try:
            _n_open = len(_build_live_positions(_psnap, _load_owned_state(bot)))
        except Exception:
            pass
    return _jsonable({
        "equity": equity, "committed_notional": round(committed, 4),
        "free": round(equity - committed, 4),
        "open_count": _n_open,
        "currency": "USDT (paper)",
    })


@app.get("/universe")
def get_universe(bot: str = None):
    """Whitelist / blacklist / locks view (freqtrade-style pair management).

    whitelist: symbols with adequate live history in state.
    blacklist: dead-feed symbols (flat/zero-volume windows) with reasons.
    locks: machine-readable trading locks (cooldown, governor halt, kill,
    disabled flag). All derived from canonical state — no runner import.
    """
    cfg, crit = resolve(bot)
    s = _load_state_cached(bot)
    if s is None:
        raise HTTPException(status_code=500, detail="state unreadable")
    ph = s.get("price_history") or {}
    white, black = [], []
    for sym, bars in ph.items():
        if not isinstance(bars, list) or len(bars) < 50:
            continue
        vols = [b.get("volume", 0) or 0 for b in bars
                if isinstance(b, dict)]
        closes = [b.get("close") for b in bars if isinstance(b, dict)]
        if not vols:
            continue
        zfrac = sum(1 for v in vols if v == 0) / len(vols)
        if zfrac > 0.50 or len(set(closes)) < 20:
            black.append({"symbol": sym, "reason": "dead feed",
                          "zero_vol_frac": round(zfrac, 3),
                          "distinct_closes": len(set(closes)),
                          "bars": len(bars)})
        else:
            white.append(sym)
    white.sort()
    equity = float(s.get('equity', s.get('capital', 0.0)) or 0.0)
    peak = float(s.get('peak_equity', equity) or equity or 1.0)
    dd = max(0.0, (peak - equity) / peak) if peak else 0.0
    return _jsonable({
        "whitelist": white,
        "blacklist": black,
        "locks": {
            "cooldown_remaining": int(s.get('cooldown_remaining', 0) or 0),
            "governor_halt": dd >= crit,
            "halt_threshold": crit,
            "kill_armed": bool(s.get('kill_armed', False)),
            "trading_enabled": bool(s.get('trading_enabled', True)),
        },
    })


@app.get("/pair_candles")
def get_pair_candles(pair: str = "BTCUSDT", n: int = 120,
                     with_indicators: bool = True, bot: str = None):
    """Live stored candles + lightweight indicator overlay (RSI-14,
    MA-20/50) for the trade board. Read-only; computed server-side."""
    cfg, _ = resolve(bot)
    ph = _stored_history(bot)
    bars = ph.get(pair.upper()) or []
    n = min(max(int(n), 10), 500)
    tail = bars[-n:]
    closes, out = [], []
    for b in tail:
        try:
            c = float(b["close"])
            closes.append(c)
            out.append({"t": b.get("close_time"), "o": float(b["open"]),
                        "h": float(b["high"]), "l": float(b["low"]),
                        "c": c, "v": float(b.get("volume", 0) or 0)})
        except Exception:
            continue
    ind = {}
    if with_indicators and len(closes) >= 50:
        try:
            cs = pd.Series(closes, dtype=float)
            delta = cs.diff()
            gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
            loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
            rs = gain / loss.replace(0, float("nan"))
            rsi = (100 - 100 / (1 + rs)).fillna(50.0)
            ind = {"rsi_14": [round(float(x), 2) for x in rsi.tolist()],
                   "ma_20": [round(float(x), 6) if pd.notna(x) else None
                             for x in cs.rolling(20).mean().tolist()],
                   "ma_50": [round(float(x), 6) if pd.notna(x) else None
                             for x in cs.rolling(50).mean().tolist()]}
        except Exception as e:
            ind = {"error": str(e)[:120]}
    return _jsonable({"symbol": pair.upper(), "n": len(out), "candles": out,
                      "indicators": ind})


# --- Alpha 4 real Bybit account (mirror-reported) ---
# alpha4 runs as a paper brain in unified_runner; alpha4_bybit_mirror.py
# replicates its book on Bybit MAINNET and writes this state file. The
# dashboard reads the file only (no signed exchange calls, no rate-limit risk)
# and surfaces staleness so a dead mirror cannot masquerade as fresh.
BYBIT_MIRROR_STATE = os.path.join(DATA_DIR, "alpha4_bybit_mirror_state.json")
BYBIT_MIRROR_STALE_SEC = 120


@app.get("/bybit_account")
def get_bybit_account():
    if not os.path.exists(BYBIT_MIRROR_STATE):
        return {"reachable": False, "reason": "mirror state file not found"}
    try:
        age = time.time() - os.path.getmtime(BYBIT_MIRROR_STATE)
        with open(BYBIT_MIRROR_STATE, encoding="utf-8") as fh:
            snap = json.load(fh)
    except Exception as e:
        return {"reachable": False, "reason": f"unreadable: {e}"}
    snap["reachable"] = True
    snap["state_age_sec"] = round(age, 1)
    snap["stale"] = age > BYBIT_MIRROR_STALE_SEC
    return snap


@app.get("/live_session")
def get_live_session(bot: str = None):
    """LIVE session stats for the sampled Bybit mirror book (alpha4 only).

    Session P&L = live equity now − first sampled equity of the current UTC
    day; peak/drawdown from the live sample curve. Never the paper ledger's
    numbers — the two books have different bases. Returns {"live": false}
    for every other bot so callers fall back to paper session stats.
    """
    b = (bot or BOT_ID or "").lower()
    if b not in BYBIT_LIVE_BOTS or _bybit_account is None:
        return {"live": False}
    try:
        sess = _bybit_account.get_bybit_session()
    except Exception as e:
        return {"live": False, "error": str(e)[:200]}
    return sess if sess else {"live": False}


_FLEET_CACHE: Dict[str, Any] = {"t": 0.0, "data": None}
_FLEET_TTL = float(os.environ.get("FLEET_CACHE_TTL", "10"))
_FLEET_STALE_MAX = float(os.environ.get("FLEET_STALE_MAX", "180"))
_FLEET_REFRESHING = threading.Event()

def _fleet_refresh_async():
    try:
        data = _get_fleet_uncached()
        _FLEET_CACHE["data"] = data
        _FLEET_CACHE["t"] = time.time()
    except Exception:
        pass
    finally:
        _FLEET_REFRESHING.clear()

def get_fleet(force: bool = False):
    """Fleet snapshot: stale-while-revalidate.

    /alerts, /metrics, /fleet_health, /reconciliation, /attribution and /fleet all
    rebuilt the SAME snapshot independently, and one rebuild costs 2-7s (pandas
    curve union, equity CSVs, 16MB state JSONs, live venue HTTP). That is why a
    single dashboard refresh took ~45s. Now the snapshot is shared, and once it
    exists the rebuild happens on a background thread, so no request ever waits
    for it. FLEET_CACHE_TTL=0 falls back to synchronous rebuilds.
    """
    if force:
        data = _get_fleet_uncached()
        _FLEET_CACHE["data"] = data
        _FLEET_CACHE["t"] = time.time()
        return data
    data = _FLEET_CACHE["data"]
    if data is None:
        data = _get_fleet_uncached()
        _FLEET_CACHE["data"] = data
        _FLEET_CACHE["t"] = time.time()
        return data
    age = time.time() - _FLEET_CACHE["t"]
    if age >= _FLEET_TTL:
        if age > _FLEET_STALE_MAX:
            # Last successful rebuild is too old to trust (e.g. it kept failing);
            # pay the latency once rather than serve hours-old numbers.
            data = _get_fleet_uncached()
            _FLEET_CACHE["data"] = data
            _FLEET_CACHE["t"] = time.time()
            return data
        if not _FLEET_REFRESHING.is_set():
            _FLEET_REFRESHING.set()
            threading.Thread(target=_fleet_refresh_async, daemon=True).start()
    return data


@app.get("/fleet")
def get_fleet_route(force: bool = False):
    return get_fleet(force=force)


_curve_caches: Dict[str, Any] = {}

def _load_curve_cached(key, path):
    """Parse one bot's equity CSV once per (mtime,size) — not once per request.

    Uses the stdlib csv reader + a fixed ISO8601 format instead of
    pd.read_csv(parse_dates=...): the fleet refresh reads ~19MB of these and the
    pandas path (date inference + Index.union) was the single biggest cost.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    sig = (st.st_mtime_ns, st.st_size)
    slot = _curve_caches.get(key)
    if slot and slot[0] == sig:
        return slot[1]
    try:
        times, vals = [], []
        with open(path, "r", newline="") as f:
            rd = csv.reader(f)
            hdr = next(rd, None) or []
            try:
                i_t = hdr.index("time")
                i_v = hdr.index("effective_equity")
            except ValueError:
                return None
            for row in rd:
                try:
                    times.append(row[i_t])
                    vals.append(float(row[i_v]))
                except (IndexError, ValueError):
                    continue
        if not times:
            return None
        try:
            ts = pd.to_datetime(times, utc=True, errors="coerce", format="ISO8601")
        except (ValueError, TypeError):
            ts = pd.to_datetime(times, utc=True, errors="coerce")
        v = pd.Series(vals, dtype="float64")
        ok = ts.notna()
        ts = ts[ok]
        v = v[ok].reset_index(drop=True)
        ser = pd.Series(v.values, index=pd.DatetimeIndex(ts))
        ser = ser[~ser.index.duplicated(keep="last")].sort_index()
        curve = (pd.Series(ser.index), pd.Series(ser.values))
    except Exception:
        return None
    _curve_caches[key] = (sig, curve)
    return curve


def _get_fleet_uncached():
    """Fleet overview in ONE round trip: per-bot summary + combined NAV.

    Per bot: equity, net P&L vs start capital, drawdown, governor state,
    open count + unrealized, regime, trades/WR, state age, kill/paused
    flags. Combined NAV = timestamp-aligned sum of per-bot effective
    equity curves (thinned to <=1500 points). Bots with no equity
    history contribute their current equity as a flat point.
    """
    bots = []
    curves = {}
    # Live snapshot is shared account — fetch once and reuse for both live bots.
    _fleet_live = None
    _fleet_live_queried = False
    for b in FILE_MAP:
        cfg, crit = resolve(b)
        s = _load_state_cached(b)
        is_bybit_live = b in BYBIT_LIVE_BOTS
        # alpha4 live is a Bybit mirror driven by alpha5_state.json; the legacy
        # alpha4_live_signal_state.json may be absent after the live-path cleanup.
        if s is None and is_bybit_live:
            s = _load_bybit_signal_cached()
        if s is None:
            bots.append({"bot": b, "name": BOT_NAMES.get(b, b),
                         "reachable": False})
            continue
        equity = float(s.get('equity', s.get('capital', 0.0)) or 0.0)
        base = float(s.get('start_capital', equity) or equity or 1.0)
        peak = float(s.get('peak_equity', equity) or equity or 1.0)
        dd = max(0.0, (peak - equity) / peak) if peak else 0.0
        total = int(s.get('total_trades', 0) or 0)
        wins = int(s.get('total_wins', 0) or 0)
        # Live overlay for real-account bots: alpha4 (Bybit mirror) and any
        # Binance live bot. Each reads its OWN venue snapshot.
        is_bybit_live = b in BYBIT_LIVE_BOTS
        is_live = (b in LIVE_BOTS) or is_bybit_live
        if is_live:
            if is_bybit_live:
                _bot_live = _get_bybit_snapshot()
            else:
                if not _fleet_live_queried:
                    _fleet_live = _get_live_snapshot()
                    _fleet_live_queried = True
                _bot_live = _fleet_live
            if _bot_live:
                try:
                    equity = float(_bot_live.get("equity", equity) or equity)
                    # peak is max(paper peak, live equity)
                    if equity > peak:
                        peak = equity
                    dd = max(0.0, (peak - equity) / peak) if peak else 0.0
                    # Independence: only owned symbols (paper open_positions) count for this bot's fleet.
                    # Shared account otherwise would double-count.
                    try:
                        # alpha4's live book is the Bybit mirror of ALPHA5's brain,
                        # so ownership must come from that ledger or the fleet
                        # under-counts the real legs.
                        _s_owned = _load_bybit_signal_cached() if is_bybit_live else _load_owned_state(b)
                        owned = set((_s_owned.get("open_positions") or {}).keys()) if isinstance(_s_owned, dict) else set()
                    except Exception:
                        owned = set()
                    unreal_live = 0.0
                    n_open_live = 0
                    try:
                        if owned:
                            owned_pos = [p for p in (_bot_live.get("positions") or []) if str(p.get("symbol","")) in owned]
                            unreal_live = sum(float(p.get("unRealizedProfit", 0) or 0) for p in owned_pos)
                            n_open_live = len(owned_pos)
                        else:
                            unreal_live = 0.0
                            n_open_live = 0
                    except Exception:
                        try:
                            unreal_live = float(_bot_live.get("unrealized", 0) or 0) if not owned else 0.0
                        except Exception:
                            unreal_live = 0.0
                    # Live bot: unreal + open count from the venue legs owned by this bot
                    # (paper-only legs are not counted) — matches the /state
                    # positions grid and /risk.
                    unreal = unreal_live
                    n_open = n_open_live
                except Exception:
                    pass
                # fleet entry built below skips paper position scan when live
                _s_disp = _load_owned_state(b) if is_bybit_live else s
                if is_bybit_live:
                    # alpha4: use the LIVE Bybit session curve, not the frozen
                    # fleet-paper peak/DD (different books and bases).
                    total = int(_s_disp.get('total_trades', 0) or 0)
                    wins = int(_s_disp.get('total_wins', 0) or 0)
                    # Trade count / win rate must describe the REAL book too.
                    # The signal ledger's 3,000+ paper trades above a live
                    # net_pnl is a mixed-book number.
                    try:
                        _vp = _bybit_account.get_venue_closed_pnl() if _bybit_account is not None else None
                        if _vp:
                            total = len(_vp)
                            wins = sum(1 for _r in _vp if float(_r.get("pnl_dollar") or 0) > 0)
                    except Exception:
                        pass
                    try:
                        _sess = _bybit_account.get_bybit_session() if _bybit_account is not None else None
                        if _sess:
                            peak = float(_sess.get("peak_equity") or equity)
                            base = float(_sess.get("session_start_equity") or base)
                            dd = float(_sess.get("drawdown") or 0.0)
                    except Exception:
                        pass
                gov = _s_disp.get('governor_state') or ('RED' if dd >= crit else 'GREEN')
                bots.append({
                    "bot": b, "name": BOT_NAMES.get(b, b), "reachable": True,
                    "equity": equity, "net_pnl": equity - base,
                    "net_pct": (equity - base) / base * 100 if base else 0.0,
                    "unrealized": unreal, "drawdown": dd,
                    "governor": gov, "halted": dd >= crit,
                    "regime": _s_disp.get('regime', 'UNKNOWN'),
                    "open": n_open, "trades": total,
                    "win_rate": (wins / total * 100) if total else 0.0,
                    "state_age_sec": (_file_age(BYBIT_MIRROR_STATE) if is_bybit_live else _file_age(P(cfg, "state"))),
                    "kill_armed": bool(_s_disp.get('kill_armed', False)),
                    "trading_enabled": bool(_s_disp.get('trading_enabled', True)),
                    "last_update": _s_disp.get('last_update'),
                })
                # curves handled below; skip paper unreal scan for this bot
                # Need to still allow curve processing — jump to curve section
                _cv = _load_curve_cached(b, P(cfg, "equity"))
                if _cv is not None:
                    curves[b] = _cv
                continue
        # Paper path: unrealized from open positions vs stored closes
        ph = s.get('price_history') or {}
        unreal = 0.0
        n_open = 0
        for pos in ((s.get('open_positions') or {}).values()):
            if not isinstance(pos, dict) or 'entry_price' not in pos:
                continue
            try:
                entry = float(pos.get('entry_price') or 0.0)
                qty = float(pos.get('quantity', 0) or 0.0)
                bars = ph.get(pos.get('symbol', ''), []) if isinstance(ph, dict) else []
                cur = float(bars[-1]['close']) if bars and isinstance(bars[-1], dict) else entry
                d = str(pos.get('direction', 'long')).lower()
                unreal += (cur - entry) * qty if d == 'long' else (entry - cur) * qty
                n_open += 1
            except Exception:
                continue
        # Live bot (alpha8): open count + unreal from its real mainnet legs,
        # not the paper ledger — keeps /fleet in step with the /state grid.
        _psnap = _positions_live_snapshot(b)
        if _psnap is not None:
            try:
                _lrows = _build_live_positions(_psnap, _load_owned_state(b))
                n_open = len(_lrows)
                unreal = sum(float(p.pnl or 0.0) for p in _lrows)
            except Exception:
                pass
        gov = s.get('governor_state') or ('RED' if dd >= crit else 'GREEN')
        bots.append({
            "bot": b, "name": BOT_NAMES.get(b, b), "reachable": True,
            "equity": equity, "net_pnl": equity - base,
            "net_pct": (equity - base) / base * 100 if base else 0.0,
            "unrealized": unreal, "drawdown": dd,
            "governor": gov, "halted": dd >= crit,
            "regime": s.get('regime', 'UNKNOWN'),
            "open": n_open, "trades": total,
            "win_rate": (wins / total * 100) if total else 0.0,
            "state_age_sec": _file_age(P(cfg, "state")),
            "kill_armed": bool(s.get('kill_armed', False)),
            "trading_enabled": bool(s.get('trading_enabled', True)),
            "last_update": s.get('last_update'),
        })
        _cv = _load_curve_cached(b, P(cfg, "equity"))
        if _cv is not None:
            curves[b] = _cv
    # combined NAV: outer-join on union of timestamps, ffill, sum
    combined = []
    if curves:
        import numpy as np
        prepped = []
        nanos = []
        for t, v in curves.values():
            idx = pd.DatetimeIndex(t.values)          # already tz-aware UTC
            if idx.tz is None:
                idx = idx.tz_localize("UTC")
            try:
                idx = idx.as_unit("ns")               # pandas 3 parses to 'us'
            except Exception:
                idx = pd.DatetimeIndex(idx.astype("datetime64[ns]"), tz="UTC")
            prepped.append(pd.Series(v.values, index=idx))
            nanos.append(idx.asi8)
        # np.unique on int64 nanos: the Python set()+sorted() union over ~400k
        # timestamps cost ~0.4s per rebuild on its own.
        union = pd.DatetimeIndex(
            np.unique(np.concatenate(nanos)).astype("datetime64[ns]")
        ).tz_localize("UTC")
        total = None
        for ser in prepped:
            aligned = ser.reindex(union, method='ffill')
            total = aligned if total is None else total.add(aligned, fill_value=0.0)
        step = max(1, len(union) // 1500)
        idx = list(range(0, len(union), step))
        if idx[-1] != len(union) - 1:
            idx.append(len(union) - 1)
        base0 = float(total.iloc[0]) if len(total) else 1.0
        combined = [{"t": str(union[i]),
                     "nav": float(total.iloc[i]),
                     "rebased": float(total.iloc[i]) / base0 * 100.0 if base0 else 100.0}
                    for i in idx]
    # Live tail: paper-sum history is meaningless for the shared live account,
    # so snap the curve's latest point to live reality (paper -> live
    # discontinuity is expected and flagged in the UI caption).
    live_equity = live_wallet = live_available = live_unrealized = None
    live_fetched_at = None
    live_reachable = False
    try:
        if not _fleet_live_queried:
            _fleet_live = _get_live_snapshot()
            _fleet_live_queried = True
        if _fleet_live:
            live_equity = float(_fleet_live.get("equity", 0) or 0)
            live_wallet = float(_fleet_live.get("wallet", live_equity) or live_equity)
            live_available = float(_fleet_live.get("available", live_equity) or live_equity)
            live_unrealized = float(_fleet_live.get("unrealized", 0) or 0)
            live_fetched_at = _fleet_live.get("fetched_at")
            live_reachable = live_equity > 0
            if live_reachable and combined:
                try:
                    _now = datetime.now().isoformat()
                    _b0 = base0 if combined else (live_equity or 1.0)
                    combined.append({"t": _now, "nav": live_equity,
                                     "rebased": live_equity / _b0 * 100.0 if _b0 else 100.0})
                except Exception:
                    pass
    except Exception:
        pass
    return _jsonable({
        "timestamp": datetime.now().isoformat(),
        "total_equity": sum(b.get("equity", 0.0) for b in bots if b.get("reachable")),
        "total_unrealized": sum(b.get("unrealized", 0.0) for b in bots if b.get("reachable")),
        "total_open": sum(b.get("open", 0) for b in bots if b.get("reachable")),
        "worst_drawdown": max([b.get("drawdown", 0.0) for b in bots if b.get("reachable")] or [0.0]),
        "n_reachable": sum(1 for b in bots if b.get("reachable")),
        "bots": bots,
        "fleet_nav": combined,
        "live_equity": live_equity,
        "live_wallet": live_wallet,
        "live_available": live_available,
        "live_unrealized_total": live_unrealized,
        "live_fetched_at": live_fetched_at,
        "live_reachable": live_reachable,
    })


@app.get("/omega")
def get_omega():
    """Alpha Omega bundle: report + tunes + blacklists + queue + autonomy + tails."""
    try:
        with open(os.path.join(DATA_DIR, "alpha_omega_report.json"),
                  encoding='utf-8') as fh:
            report = json.load(fh)
    except Exception:
        report = {"status": "no-report"}
    tunes = {}
    blacklists = {}
    for b in FILE_MAP:
        try:
            with open(os.path.join(DATA_DIR, f"{b}_tune.json"),
                      encoding='utf-8') as fh:
                tunes[b] = json.load(fh)
        except Exception:
            tunes[b] = None
        try:
            with open(os.path.join(DATA_DIR, f"{b}_blacklist.json"),
                      encoding='utf-8') as fh:
                blacklists[b] = json.load(fh).get("symbols", {})
        except Exception:
            blacklists[b] = {}
    hist = []
    try:
        with open(os.path.join(DATA_DIR, "alpha_omega_history.jsonl"),
                  encoding='utf-8') as fh:
            rows = fh.readlines()[-20:]
        hist = [json.loads(r) for r in rows if r.strip()]
    except Exception:
        pass
    pending = []
    try:
        with open(os.path.join(DATA_DIR, "omega_pending.json"),
                  encoding='utf-8') as fh:
            pending = json.load(fh).get("pending", [])
    except Exception:
        pass
    autonomy = {"enabled": False,
                "scopes": {"tunes": False, "blacklist": False,
                           "model": False}}
    try:
        with open(os.path.join(DATA_DIR, "omega_autonomy.json"),
                  encoding='utf-8') as fh:
            raw = json.load(fh)
        autonomy["enabled"] = bool(raw.get("enabled", False))
        for k in autonomy["scopes"]:
            autonomy["scopes"][k] = bool(raw.get("scopes", {}).get(k, False))
    except Exception:
        pass
    autonomy_tail = []
    try:
        with open(os.path.join(DATA_DIR, "omega_autonomy.jsonl"),
                  encoding='utf-8') as fh:
            rows = fh.readlines()[-20:]
        autonomy_tail = [json.loads(r) for r in rows if r.strip()]
    except Exception:
        pass
    return {"report": report, "tunes": tunes, "blacklists": blacklists,
            "pending": pending, "autonomy": autonomy,
            "autonomy_tail": autonomy_tail, "history": hist}


class AutonomyState(BaseModel):
    enabled: bool = False
    scopes: Dict[str, bool] = {}


@app.post("/omega/autonomy")
def set_autonomy(state: AutonomyState):
    """Arm/disarm supervised autonomy per scope. Unknown scopes rejected."""
    allowed = {"tunes", "blacklist", "model"}
    for k in (state.scopes or {}):
        if k not in allowed:
            raise HTTPException(status_code=400,
                                detail=f"unknown scope: {k}")
    payload = {"enabled": bool(state.enabled),
               "scopes": {k: bool((state.scopes or {}).get(k, False))
                          for k in ("tunes", "blacklist", "model")},
               "require_review": True, "reviewer": "opencode",
               "expiry_hours": 24,
               "updated_by": "dashboard-operator",
               "updated_at": datetime.now().isoformat()}
    if not payload["enabled"]:
        payload["scopes"] = {k: False for k in payload["scopes"]}
    tmp = os.path.join(DATA_DIR, "omega_autonomy.json.tmp")
    dst = os.path.join(DATA_DIR, "omega_autonomy.json")
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(payload, fh)
        os.replace(tmp, dst)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    try:
        with open(os.path.join(DATA_DIR, "command_audit.jsonl"), 'a',
                  encoding='utf-8') as fh:
            fh.write(json.dumps({
                "ts": datetime.now().isoformat(), "bot": "omega",
                "action": "autonomy", "params": payload}) + "\n")
    except Exception:
        pass
    return payload


class BlacklistRemove(BaseModel):
    bot: str
    symbol: str


@app.post("/omega/blacklist/remove")
def remove_blacklist(req: BlacklistRemove):
    """Operator removal of a blacklisted symbol (override/supremacy)."""
    bot = (req.bot or "").lower()
    if bot not in FILE_MAP:
        raise HTTPException(status_code=400, detail="unknown bot")
    sym = (req.symbol or "").upper()
    p = os.path.join(DATA_DIR, f"{bot}_blacklist.json")
    try:
        with open(p, encoding='utf-8') as fh:
            d = json.load(fh)
        syms = d.get("symbols", {}) if isinstance(d, dict) else {}
    except Exception:
        syms = {}
    removed = sym in syms
    syms.pop(sym, None)
    tmp = p + ".tmp"
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump({"bot": bot, "symbols": syms}, fh)
        os.replace(tmp, p)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    try:
        with open(os.path.join(DATA_DIR, "command_audit.jsonl"), 'a',
                  encoding='utf-8') as fh:
            fh.write(json.dumps({
                "ts": datetime.now().isoformat(), "bot": bot,
                "action": "blacklist_remove",
                "params": {"symbol": sym, "removed": removed}}) + "\n")
    except Exception:
        pass
    return {"status": "success", "bot": bot, "symbol": sym,
            "removed": removed, "remaining": sorted(syms)}


@app.get("/metrics")
def get_metrics():
    """Prometheus exposition: per-bot gauges + fleet totals (text/plain)."""
    snap = get_fleet()
    out = []
    def g(name, help_text, labels, value):
        lab = ",".join(f'{k}="{v}"' for k, v in labels.items())
        out.append(f"# HELP {name} {help_text}")
        out.append("# TYPE alpha_%s gauge" % name.split("alpha_")[1]
                   if name.startswith("alpha_") else f"# TYPE {name} gauge")
        out.append(f"{name}{{{lab}}} {value}")
    for b in snap.get("bots", []):
        bid, nm = b.get("bot", "?"), b.get("name", "?")
        ok = 1 if b.get("reachable") else 0
        g("alpha_up", "Bot reachable", {"bot": bid}, ok)
        g("alpha_equity", "Effective equity USDT", {"bot": bid},
          round(b.get("equity", 0.0) or 0.0, 4))
        g("alpha_net_pnl", "Net P&L vs start capital", {"bot": bid},
          round(b.get("net_pnl", 0.0) or 0.0, 4))
        g("alpha_unrealized", "Unrealized P&L", {"bot": bid},
          round(b.get("unrealized", 0.0) or 0.0, 4))
        g("alpha_drawdown", "Current drawdown fraction", {"bot": bid},
          round(b.get("drawdown", 0.0) or 0.0, 6))
        g("alpha_open_positions", "Open positions", {"bot": bid},
          int(b.get("open", 0) or 0))
        g("alpha_trades_total", "Closed trades", {"bot": bid},
          int(b.get("trades", 0) or 0))
        g("alpha_state_age_seconds", "State file age", {"bot": bid},
          round(b.get("state_age_sec") if b.get("state_age_sec") is not None
                else -1, 1))
        g("alpha_halted", "Governor halted", {"bot": bid, "governor": b.get("governor", "?")},
          1 if b.get("halted") else 0)
        g("alpha_kill_armed", "Kill switch armed", {"bot": bid},
          1 if b.get("kill_armed") else 0)
    g("alpha_fleet_equity", "Fleet total equity", {}, round(snap.get("total_equity", 0.0) or 0.0, 4))
    g("alpha_fleet_open", "Fleet open positions", {}, int(snap.get("total_open", 0) or 0))
    g("alpha_fleet_reachable", "Reachable bots", {}, int(snap.get("n_reachable", 0) or 0))
    return PlainTextResponse("\n".join(out) + "\n", media_type="text/plain")


@app.get("/alerts")
def get_alerts():
    """Hedge-desk alert rules over fleet + feeds, plus operator audit tail."""
    snap = get_fleet()
    alerts = []

    def add(sev, bot, rule, detail, action):
        alerts.append({"severity": sev, "bot": bot, "rule": rule,
                       "detail": detail, "action": action,
                       "ts": datetime.now().isoformat()})

    for b in snap.get("bots", []):
        bid, nm = b.get("bot", "?"), b.get("name", b.get("bot", "?"))
        if not b.get("reachable"):
            add("critical", bid, "unreachable",
                f"{nm}: backend cannot read its state file.",
                "Check the runner thread in the unified log, then restart unified.")
            continue
        age = b.get("state_age_sec")
        if age is None or age > 600:
            add("critical", bid, "stale-feed",
                f"{nm}: state {('missing' if age is None else f'{age:.0f}s old')} (limit 600s).",
                "Check the runner thread; restart unified if stuck.")
        elif age > 120:
            add("warning", bid, "stale-feed",
                f"{nm}: state {age:.0f}s old (warn 120s).", "Watch next cycle.")
        if b.get("kill_armed"):
            add("critical", bid, "kill-armed",
                f"{nm}: kill switch ARMED, trading disabled.",
                "Review ledger, then disarm from Risk page when safe.")
        elif not b.get("trading_enabled", True):
            add("warning", bid, "paused",
                f"{nm}: trading paused (entries off, exits resolve).",
                "Resume from Risk page when ready.")
        if b.get("halted"):
            add("critical", bid, "governor-halt",
                f"{nm}: governor {b.get('governor')} — drawdown halt engaged.",
                "Entries paused automatically; exits still resolve.")
        elif (b.get("drawdown", 0) or 0) >= 0.15:
            add("warning", bid, "high-drawdown",
                f"{nm}: drawdown {(b.get('drawdown') or 0) * 100:.1f}%.",
                "Review Performance page; consider pausing new entries.")
    for venue in ("testnet", "mainnet"):
        p = os.path.join(DATA_DIR, f"pricefeed_status_{venue}.json")
        age = _file_age(p)
        if age is None or age > 300:
            add("warning", venue, "pricefeed-stale",
                f"{venue} tape status {('missing' if age is None else f'{age:.0f}s old')}.",
                "Runners fall back to HTTP; check the pricefeed process.")
    audit = []
    try:
        with open(os.path.join(DATA_DIR, "command_audit.jsonl"),
                  encoding='utf-8') as fh:
            rows = fh.readlines()[-20:]
        audit = [json.loads(r) for r in rows if r.strip()]
    except Exception:
        pass
    sev_rank = {"critical": 0, "warning": 1, "info": 2}
    alerts.sort(key=lambda a: sev_rank.get(a["severity"], 9))
    counts = {"critical": sum(1 for a in alerts if a["severity"] == "critical"),
              "warning": sum(1 for a in alerts if a["severity"] == "warning")}
    return {"timestamp": datetime.now().isoformat(), "counts": counts,
            "alerts": alerts, "audit_tail": audit}


# ---------------------------------------------------------------------------
# Phase 1 read-only observability (additive; no new mutations, no rescoring).
# /fleet_health, /reconciliation, /events derive from existing authoritative
# state via get_fleet() + file tails. See METRIC_REGISTRY.md.
# ---------------------------------------------------------------------------

@app.get("/fleet_health")
def get_fleet_health():
    """Per-bot HEALTHY/DEGRADED/FAILED/UNKNOWN with text reasons + freshness.

    Worst-first verdict per bot; colour never the sole indicator (reasons[]
    always present). Missing telemetry -> DEGRADED/FAILED with reason, never
    fake-healthy. Reuses get_fleet() numbers (no duplicate accounting).
    """
    snap = get_fleet()
    venues = {}
    for venue in ("testnet", "mainnet"):
        p = os.path.join(DATA_DIR, f"pricefeed_status_{venue}.json")
        age = _file_age(p)
        if age is None:
            venues[venue] = {"age_sec": None, "status": "UNKNOWN",
                             "reason": "tape status file missing"}
        elif age > 300:
            venues[venue] = {"age_sec": age, "status": "DEGRADED",
                             "reason": f"tape status {age:.0f}s old (limit 300s)"}
        else:
            venues[venue] = {"age_sec": age, "status": "HEALTHY", "reason": "tape fresh"}
    bots = []
    for b in snap.get("bots", []):
        bid = b.get("bot", "?")
        if not b.get("reachable"):
            bots.append({"bot": bid, "name": b.get("name", bid),
                         "status": "FAILED",
                         "reasons": ["backend cannot read its state file"],
                         "state_age_sec": b.get("state_age_sec"),
                         "last_update": b.get("last_update")})
            continue
        reasons = []
        age = b.get("state_age_sec")
        if age is None:
            reasons.append("state age unknown (mtime unreadable)")
        elif age > 600:
            reasons.append(f"stale feed: state {age:.0f}s old (limit 600s)")
        elif age > 120:
            reasons.append(f"state {age:.0f}s old (warn 120s)")
        if b.get("kill_armed"):
            reasons.append("kill switch ARMED, trading disabled")
        elif not b.get("trading_enabled", True):
            reasons.append("trading paused (entries off, exits resolve)")
        if b.get("halted"):
            reasons.append(f"governor {b.get('governor')} halt engaged")
        status = "HEALTHY" if not reasons else "DEGRADED"
        bots.append({"bot": bid, "name": b.get("name", bid), "status": status,
                     "reasons": reasons, "state_age_sec": age,
                     "governor": b.get("governor"), "halted": b.get("halted"),
                     "kill_armed": b.get("kill_armed"),
                     "trading_enabled": b.get("trading_enabled"),
                     "last_update": b.get("last_update")})
    return _jsonable({"timestamp": datetime.now().isoformat(),
                      "timezone_note": "display Africa/Johannesburg; curve times UTC-normalised",
                      "bots": bots, "venues": venues,
                      "n_healthy": sum(1 for x in bots if x["status"] == "HEALTHY"),
                      "n_degraded": sum(1 for x in bots if x["status"] == "DEGRADED"),
                      "n_failed": sum(1 for x in bots if x["status"] == "FAILED")})


@app.get("/reconciliation")
def get_reconciliation():
    """Fleet-vs-bot reconciliation invariants (§10). Display-only, never auto-correct.

    expected = Σ reachable bot values (same get_fleet() call);
    observed = reported fleet totals. Empty reachable set -> UNKNOWN, never PASS.
    """
    snap = get_fleet()
    ts = datetime.now().isoformat()
    live = [b for b in snap.get("bots", []) if b.get("reachable")]
    checks = []

    def _check(cid, expected, observed, tol, unit):
        if not live:
            return {"metric": cid, "status": "RECONCILIATION_UNKNOWN",
                    "expected": expected, "observed": observed,
                    "difference": None, "tolerance": tol, "unit": unit,
                    "timestamp": ts, "source": "GET /fleet (no reachable bots)",
                    "note": "empty set: unknown, never pass-on-empty"}
        diff = (observed - expected) if isinstance(expected, (int, float)) and isinstance(observed, (int, float)) else None
        ok = diff is not None and abs(diff) <= tol
        return {"metric": cid,
                "status": "RECONCILED" if ok else "RECONCILIATION_FAILURE",
                "expected": expected, "observed": observed,
                "difference": diff, "tolerance": tol, "unit": unit,
                "timestamp": ts, "source": "GET /fleet (single call)"}
    checks.append(_check("reconcile.equity",
                         round(sum(b.get("equity", 0.0) or 0.0 for b in live), 4),
                         round(snap.get("total_equity", 0.0) or 0.0, 4), 0.01, "USDT"))
    checks.append(_check("reconcile.unrealized",
                         round(sum(b.get("unrealized", 0.0) or 0.0 for b in live), 4),
                         round(snap.get("total_unrealized", 0.0) or 0.0, 4), 0.01, "USDT"))
    checks.append(_check("reconcile.open",
                         int(sum(b.get("open", 0) or 0 for b in live)),
                         int(snap.get("total_open", 0) or 0), 0, "count"))
    _trades = _check("reconcile.trades",
                     int(sum(b.get("trades", 0) or 0 for b in live)),
                     int(sum(b.get("trades", 0) or 0 for b in live)), 0, "count")
    _trades["note"] = ("structural same-call check: /fleet carries no independent fleet "
                       "trade counter; independent cross-check vs /history is Phase 2")
    checks.append(_trades)
    failed = [c for c in checks if c["status"] == "RECONCILIATION_FAILURE"]
    unknown = [c for c in checks if c["status"] == "RECONCILIATION_UNKNOWN"]
    overall = ("RECONCILIATION_UNKNOWN" if unknown else
               "RECONCILIATION_FAILURE" if failed else "RECONCILED")
    return _jsonable({"timestamp": ts, "status": overall, "checks": checks,
                      "n_reachable": len(live),
                      "note": "live-tail curve snap is a documented display break at the curve tail only; totals reconcile above"})


_EVENT_CACHE = {"sig": None, "payload": None, "at": 0.0}
_EVENT_TTL = 3.0  # seconds; matches the existing mtime-cache pattern (_hist_caches)


def _event_source_paths():
    ps = [os.path.join(DATA_DIR, f) for f in
          ("command_audit.jsonl", "omega_autonomy.jsonl",
           "alpha_omega_history.jsonl", "candidate_events.jsonl")]
    ps += [os.path.join(DATA_DIR, FILE_MAP[b]["kill_log"]) for b in FILE_MAP]
    return ps


def _event_signature():
    """(path, mtime, size) tuple for every event source -> cache validity key."""
    sig = []
    for p in _event_source_paths():
        try:
            stt = os.stat(p)
            sig.append((os.path.basename(p), stt.st_mtime_ns, stt.st_size))
        except Exception:
            sig.append((os.path.basename(p), None, None))
    return tuple(sig)


def _tail_bytes(path, cap_lines, max_bytes=262144):
    """Bounded tail read: last `cap_lines` lines using at most `max_bytes`
    read from EOF. Never loads the whole file (candidate_events.jsonl is
    ~0.6 GB and actively appended). A partial first line is discarded.
    Returns None when the file cannot be read."""
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, 2)
            start = max(0, size - max_bytes)
            fh.seek(start)
            data = fh.read()
    except Exception:
        return None
    if start > 0:
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else b""
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        return None
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return lines[-cap_lines:] if cap_lines else lines


@app.get("/events")
def get_events(n: int = 30):
    """Unified read-only event tail (no new event system; preserves originals).

    Sources: command_audit.jsonl, per-bot kill ledgers, omega_autonomy.jsonl,
    alpha_omega_history.jsonl, candidate_events.jsonl. Missing files are listed
    as unavailable, never synthesised. Windowed tails with cutoff timestamp.

    Bounded mtime+TTL cache: the tail is rebuilt only when a source file changes
    (or after EVENT_TTL). The response always states whether it was served from
    cache and the cutoff it represents, so freshness is never overstated.
    """
    n = min(max(int(n or 30), 1), 100)
    ts = datetime.now().isoformat()
    sig = _event_signature()
    cached = (_EVENT_CACHE["sig"] == sig
              and (time.time() - _EVENT_CACHE["at"]) < _EVENT_TTL
              and _EVENT_CACHE["payload"] is not None)
    if cached and _EVENT_CACHE["payload"]["_n"] == n:
        out = dict(_EVENT_CACHE["payload"])
        out["served_from_cache"] = True
        out["timestamp"] = ts
        out["data_cutoff"] = out.get("data_cutoff") or out.get("timestamp")
        return _jsonable(out)
    entries = []
    sources = []

    def _tail_jsonl(path, source, kind, cap):
        rows = _tail_bytes(path, cap)
        if rows is None:
            sources.append({"source": source, "available": False})
            return
        sources.append({"source": source, "available": True, "rows": len(rows)})
        for r in rows:
            r = r.strip()
            if not r:
                continue
            try:
                d = json.loads(r)
            except Exception:
                continue
            entries.append({"ts": d.get("ts") or d.get("timestamp") or d.get("sealed_at"),
                            "source": source, "bot": d.get("bot"),
                            "kind": d.get("action") or d.get("event") or d.get("type") or kind,
                            "summary": d.get("summary") or d.get("symbol") or d.get("threshold") or "",
                            "raw": d})
    _tail_jsonl(os.path.join(DATA_DIR, "command_audit.jsonl"), "command_audit", "command", n)
    _tail_jsonl(os.path.join(DATA_DIR, "omega_autonomy.jsonl"), "omega_autonomy", "autonomy", 20)
    _tail_jsonl(os.path.join(DATA_DIR, "alpha_omega_history.jsonl"), "omega_history", "omega", 20)
    _tail_jsonl(os.path.join(DATA_DIR, "candidate_events.jsonl"), "candidate_events", "candidate", 20)
    for b in FILE_MAP:
        kp = os.path.join(DATA_DIR, FILE_MAP[b]["kill_log"])
        rows = _tail_bytes(kp, 5)
        if rows is None:
            # Missing/unreadable ledger: stay silent exactly as before (a missing
            # ledger must NOT be reported as "available, 0 rows" — MISSING != 0).
            continue
        sources.append({"source": f"kill_log:{b}", "available": True, "rows": len(rows)})
        for r in rows:
            entries.append({"ts": None, "source": f"kill_log:{b}", "bot": b,
                            "kind": "kill_close", "summary": " | ".join(r[:4]),
                            "raw": r})
    entries.sort(key=lambda e: str(e.get("ts") or ""), reverse=True)
    payload = {"timestamp": ts, "data_cutoff": ts,
               "cutoff": f"tail window (audit {n}, others capped 20, kill 5/bot)",
               "count": len(entries), "sources": sources,
               "events": entries[:n], "served_from_cache": False,
               "cache_rule": f"rebuilt on source mtime/size change or after {_EVENT_TTL}s"}
    _EVENT_CACHE.update({"sig": sig, "payload": dict(payload, _n=n), "at": time.time()})
    return _jsonable(payload)


# ---------------------------------------------------------------------------
# Phase 2 decision observability (additive read-only; §20-§21).
# Reuses get_funnel() + persisted state. Per-trade records are NOT persisted
# by the runners (state `trades` list empty, *_trades.csv absent) — the
# coverage map below marks each chain link honestly instead of synthesising.
# ---------------------------------------------------------------------------

# §21 conceptual chain mapped to authoritative evidence (or its absence).
DECISION_COVERAGE = [
    ("market_event", "DERIVED", "runner log tail via GET /funnel (windowed, labelled)"),
    ("feature_generation", "NOT_TELEMETRIED", "36-feature vector computed in-runner; not persisted per decision"),
    ("base_model", "AVAILABLE", "momentum direction K=60; artifact + config via GET /model"),
    ("probability", "NOT_TELEMETRIED", "per-decision P(win) not persisted (13th CSV field has no header and no file)"),
    ("threshold", "AVAILABLE", "runtime threshold from per-bot tune file via GET /omega; expected from meta_labeler_config"),
    ("meta_filter", "DERIVED", "META-PASS / META-FILTER counts + per-symbol tops via GET /funnel (log window)"),
    ("risk", "AVAILABLE", "governor/halt/cooldown/kill via GET /risk + MAXPOS/MARGIN-SKIP via GET /funnel"),
    ("sizing", "AVAILABLE", "stake_pct + leverage from state via GET /risk (12% x 20x)"),
    ("order", "NOT_TELEMETRIED", "no per-decision order-ID ledger; placement via demo_trader/live fapi, unlogged per decision"),
    ("execution", "NOT_TELEMETRIED", "no fill/slippage/latency ledger per decision"),
    ("position", "AVAILABLE", "open_positions with entry/TP/SL/age via state (currently flat fleet-wide)"),
    ("exit", "DERIVED", "CLOSED lines by reason via GET /funnel (log window); no per-trade exit rows persisted"),
    ("outcome", "AVAILABLE", "total_trades/wins/losses counters + equity curve via GET /history (counters currently zero post-reset)"),
]


# ---------------------------------------------------------------------------
# Phase 3 model/runner integrity (additive read-only; §23).
# Compares EXPECTED (scripts/meta_labeler_config.py + binance_config.py +
# README/ADR-0004) vs RUNTIME (per-bot tune files + state fields + artifact).
# Runner modules are NEVER imported (single-instance mutex would sys.exit and
# kill the backend) — runner-code rows report UNKNOWN with the test pointer.
# Tune overrides are an authorised mechanism: TUNE_OVERRIDE, never MISMATCH.
# Nothing here writes; mismatches are displayed, never auto-corrected.
# ---------------------------------------------------------------------------

def _expected_config():
    """Import shared pipeline constants (guarded; UNKNOWN on failure)."""
    try:
        from scripts import meta_labeler_config as mc
        return {"ok": True, "K": mc.K, "H": mc.H, "TP_PCT": mc.TP_PCT,
                "SL_PCT": mc.SL_PCT, "FEE_RATE": mc.FEE_RATE,
                "RF": dict(getattr(mc, "RF_PARAMS", {})),
                "PROB_DEFAULT": getattr(mc, "PROB_THRESHOLD_DEFAULT", None),
                "STAKE_PCT": getattr(mc, "STAKE_PCT", None),
                "LEVERAGE": getattr(mc, "LEVERAGE", None),
                "source": "scripts/meta_labeler_config.py (imported read-only)"}, None
    except Exception as e:
        return {"ok": False}, f"config import failed: {str(e)[:200]}"


@app.get("/integrity")
def get_integrity():
    """Expected-vs-runtime parameter comparison + artifact visibility."""
    ts = datetime.now().isoformat()
    exp, exp_err = _expected_config()
    try:
        art = get_model()
    except HTTPException as e:
        art = {"error": e.detail}
    rows = []

    def _row(param, expected, runtime, status, evidence):
        rows.append({"parameter": param, "expected": expected,
                     "runtime": runtime, "status": status,
                     "evidence": evidence, "timestamp": ts})

    if not exp.get("ok"):
        _row("config_import", "readable constants", None, "UNKNOWN", exp_err)
        return _jsonable({"timestamp": ts, "status": "UNKNOWN", "rows": rows})
    for p, key in (("K", "K"), ("H", "H"), ("TP", "TP_PCT"), ("SL", "SL_PCT")):
        _row(p, exp[key], None, "UNKNOWN",
             "runner code not imported by design (single-instance mutex); "
             "verify via tests/test_alpha3_model_consistency.py + test_config_consistency.py")
    _row("FEE_RATE", exp["FEE_RATE"], None, "UNKNOWN", "as above (training assumption, not a runtime gate)")
    _row("RF", {k: exp["RF"].get(k) for k in ("n_estimators", "max_depth")},
         (art.get("n_estimators"), art.get("max_depth"))
         if isinstance(art, dict) and "error" not in art else None,
         "PASS" if isinstance(art, dict) and "error" not in art
         and art.get("n_estimators") == exp["RF"].get("n_estimators")
         and art.get("max_depth") == exp["RF"].get("max_depth") else "UNKNOWN",
         "artifact model hyperparams vs training config (evidence: GET /model)")
    # Per-bot runtime thresholds: tune file wins (authorised), else config default.
    for b in FILE_MAP:
        try:
            with open(os.path.join(DATA_DIR, f"{b}_tune.json"), encoding="utf-8") as fh:
                tune = json.load(fh)
            rt, by, reason = tune.get("threshold"), tune.get("updated_by"), tune.get("reason")
            st = "TUNE_OVERRIDE" if rt != exp["PROB_DEFAULT"] else "PASS"
            ev = f"tune file by {by}: {str(reason)[:160]}"
        except Exception:
            rt, st, ev = exp["PROB_DEFAULT"], "PASS", "no tune file: config default in force"
        _row(f"threshold.{b}", exp["PROB_DEFAULT"], rt, st, ev)
    art_cfg = (art.get("config") or {}) if isinstance(art, dict) else {}
    _row("artifact.threshold", exp["PROB_DEFAULT"], art.get("threshold") if isinstance(art, dict) else None,
         "MISMATCH" if isinstance(art, dict) and "error" not in art
         and art.get("threshold") not in (None, exp["PROB_DEFAULT"]) else
         ("PASS" if isinstance(art, dict) and "error" not in art else "UNKNOWN"),
         "joblib stored threshold is STALE-by-design (runners use tune/config); "
         "informational, see GET /model")
    _row("artifact.config.K", exp["K"], art_cfg.get("K") if art_cfg else None,
         "PASS" if art_cfg.get("K") == exp["K"] else "UNKNOWN",
         "artifact embedded config vs live config")
    stakes = {str(((_load_state_cached(b) or {}).get("stake_pct"))) for b in FILE_MAP}
    levs = {str(((_load_state_cached(b) or {}).get("leverage"))) for b in FILE_MAP}
    _row("STAKE_PCT", exp["STAKE_PCT"], sorted(stakes),
         "PASS" if stakes == {str(exp["STAKE_PCT"])} else "MISMATCH",
         "uniform across 9 state files" if len(stakes) == 1 else "MIXED fleet values")
    _row("LEVERAGE", exp["LEVERAGE"], sorted(levs),
         "PASS" if levs == {str(float(exp["LEVERAGE"]))} or levs == {str(exp["LEVERAGE"])} else "MISMATCH",
         "uniform across 9 state files" if len(levs) == 1 else "MIXED fleet values")
    try:
        from binance_config import ALPHA3_ASSETS
        _row("UNIVERSE.alpha3", len(ALPHA3_ASSETS), None, "UNKNOWN",
             f"{len(ALPHA3_ASSETS)} symbols in binance_config dispute; runtime universe per-bot not in state (NOT TELEMETRIED)")
    except Exception as e:
        _row("UNIVERSE.alpha3", None, None, "UNKNOWN", f"universe import failed: {str(e)[:120]}")
    bad = [r for r in rows if r["status"] == "MISMATCH"]
    status = "MISMATCH" if bad else "OK"
    return _jsonable({"timestamp": ts, "status": status, "rows": rows,
                      "note": "TUNE_OVERRIDE is authorised (omega/dashboard tune file), not a fault. "
                              "UNKNOWN runner-code rows are by design — see evidence pointers."})


# ---------------------------------------------------------------------------
# Phase 4 fleet attribution (additive read-only; §24-§27).
# Deterministic aggregation over existing get_fleet() + get_funnel() only.
# No per-trade rows exist fleet-wide (see /decisions stores), so exit/regime
# attribution is funnel-window + counter based, labelled as such. Correlation
# and drift have no validated telemetry: explicit NOT_TELEMETRIED, never
# synthesised (§27-§28). No "effective independent strategies" scalar.
# ---------------------------------------------------------------------------

@app.get("/attribution")
def get_attribution(lines: int = 2000):
    return _memo(f"attribution:{lines}", 10.0, lambda: _get_attribution_body(lines))


def _get_attribution_body(lines: int = 2000):
    """Fleet attribution: P&L by bot, closes by reason, regime snapshot."""
    ts = datetime.now().isoformat()
    snap = get_fleet()
    by_bot = [{"bot": b.get("bot"), "name": b.get("name"),
               "net_pnl": b.get("net_pnl"), "trades": b.get("trades"),
               "win_rate": b.get("win_rate"), "regime": b.get("regime"),
               "reachable": b.get("reachable")}
              for b in snap.get("bots", [])]
    closes, skips = {}, {"maxpos": 0, "margin": 0, "meta_filter": 0}
    funnel_windows = {}
    for b in FILE_MAP:
        try:
            f = get_funnel(lines=lines, bot=b)
        except Exception:
            continue
        funnel_windows[b] = f.get("window_lines")
        for k, v in ((f.get("closes_by_reason") or {}).items()):
            closes[k] = closes.get(k, 0) + v
        for k in skips:
            skips[k] += int((f.get("skip_reasons") or {}).get(k, 0) or 0)
    regimes = {}
    for b in snap.get("bots", []):
        if b.get("reachable"):
            regimes.setdefault(str(b.get("regime", "UNKNOWN")), []).append(b.get("bot"))
    return _jsonable({
        "timestamp": ts,
        "cutoff_note": f"funnel windows per bot (lines): {funnel_windows}; counters live at {ts}",
        "pnl_by_bot": by_bot,
        "closes_by_reason_fleet": closes,
        "skip_reasons_fleet": skips,
        "regime_snapshot": regimes,
        "not_telemetered": ["pairwise bot return correlation", "symbol overlap",
                            "directional overlap", "exposure correlation",
                            "feature/probability/calibration/performance/data drift",
                            "probability-bucket attribution (no per-decision probabilities)",
                            "model-version attribution (single production artifact fleet-wide)"],
    })


# ---------------------------------------------------------------------------
# Phase 5 research control plane (additive read-only; §33-§34).
# Directory scans + capped tails only. Large artefacts (2.3GB feature CSVs,
# joblib binaries) are listed by name/size/mtime — NEVER read into memory.
# Research outcomes are never auto-deployed (promotion stays human via the
# existing POST /model/promote + audit trail).
# ---------------------------------------------------------------------------

REPO_ROOT = os.path.dirname(DATA_DIR)

def _scan_dir(path, cap=30):
    try:
        out = []
        for name in sorted(os.listdir(path))[:cap]:
            fp = os.path.join(path, name)
            try:
                st = os.stat(fp)
                out.append({"name": name, "bytes": st.st_size,
                            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(),
                            "dir": os.path.isdir(fp)})
            except Exception:
                out.append({"name": name, "bytes": None, "mtime": None, "dir": None})
        return {"available": True, "entries": out}
    except Exception as e:
        return {"available": False, "error": str(e)[:200]}


@app.get("/research")
def get_research():
    """Research views: experiments, candidate, validation, lineage docs."""
    ts = datetime.now().isoformat()
    try:
        cand = get_model_candidate()
    except Exception as e:
        cand = {"status": "error", "detail": str(e)[:200]}
    exp = []
    try:
        with open(os.path.join(DATA_DIR, "alpha4_experiments.jsonl"), encoding="utf-8") as fh:
            for r in fh.readlines()[-15:]:
                r = r.strip()
                if r:
                    try:
                        exp.append(json.loads(r))
                    except Exception:
                        pass
    except Exception:
        pass
    val = {}
    for key, rel in (("oos", "models/oos_validation_results.json"),
                     ("metrics", "models/meta_labeler_metrics.json"),
                     ("mc_drawdown_a3", "models/alpha3_mc_drawdown.json")):
        try:
            with open(os.path.join(REPO_ROOT, rel), encoding="utf-8") as fh:
                d = json.load(fh)
            val[key] = {"available": True,
                        "summary": {k: d.get(k) for k in
                                    ("best_threshold", "oof_metrics", "oos_auc",
                                     "n_rows", "date", "sharpe") if k in d} or {"keys": sorted(d.keys())[:10]}}
        except Exception:
            val[key] = {"available": False}
    adr = _scan_dir(os.path.join(REPO_ROOT, "docs", "adr"), cap=30)
    docs = _scan_dir(os.path.join(REPO_ROOT, "docs"), cap=40)
    repro = _scan_dir(os.path.join(REPO_ROOT, "reproducibility"), cap=20)
    return _jsonable({"timestamp": ts, "experiments_tail": exp,
                      "candidate": cand, "validation": val,
                      "adr": adr, "docs": docs, "reproducibility": repro,
                      "note": "read-only lineage. Promotion is human-only via POST /model/promote."})


@app.get("/decisions")
def get_decisions(lines: int = 2000, bot: str = None):
    """Decision observability bundle for one bot: counters, open decisions,
    funnel (windowed, labelled), store-availability flags, coverage map."""
    cfg, _ = resolve(bot)
    b = (bot or BOT_ID).lower()
    s = _load_state_cached(b)
    if s is None:
        raise HTTPException(status_code=500, detail="state unreadable")
    funnel = get_funnel(lines=lines, bot=b)
    tf = P(cfg, "trades")
    opens = []
    for sym, pos in ((s.get("open_positions") or {}).items()):
        if not isinstance(pos, dict) or "entry_price" not in pos:
            continue
        opens.append({"symbol": sym, "direction": str(pos.get("direction", "long")),
                      "entry_price": pos.get("entry_price"), "quantity": pos.get("quantity"),
                      "tp_price": pos.get("tp_price"), "sl_price": pos.get("sl_price"),
                      "age_bars": pos.get("age"), "entry_time": pos.get("entry_time"),
                      "entry_regime": pos.get("entry_regime"),
                      "source": "state.open_positions (authoritative persisted)"})
    return _jsonable({
        "timestamp": datetime.now().isoformat(), "bot": b,
        "counters": {"total_trades": int(s.get("total_trades", 0) or 0),
                     "total_wins": int(s.get("total_wins", 0) or 0),
                     "total_losses": int(s.get("total_losses", 0) or 0),
                     "source": "state counters (authoritative persisted)"},
        "open_decisions": opens,
        "funnel": funnel,
        "stores": {"trades_csv_available": os.path.exists(tf),
                   "trades_csv_note": ("absent: GET /history trades unavailable; "
                                       "closed-trade evidence is log-window only" if not os.path.exists(tf)
                                       else "present")},
        "coverage": [{"link": link, "status": st, "evidence": ev}
                     for link, st, ev in DECISION_COVERAGE],
    })


@app.get("/release")
def get_release():
    """Command Center release identity (read-only). Reports the stored manifest
    plus a LIVE recomputed source fingerprint; missing manifest => UNKNOWN,
    never a fabricated identity. See release_manifest.py."""
    try:
        import release_manifest as RM
        return _jsonable(RM.live_identity())
    except Exception as e:
        return _jsonable({"status": "UNKNOWN",
                          "reason": f"release identity unavailable: {str(e)[:200]}"})


@app.get("/regime_gate")
def get_regime_gate():
    """Shadow regime gate — read-only forward validation of the fleet
    TP-share filter (scripts/shadow_regime_gate.py). Serves the
    dry_data/shadow_gate_* artifacts. Display only: this endpoint never
    triggers a rebuild and never touches runners."""
    state_p = os.path.join(DATA_DIR, "shadow_gate_state.json")
    cohorts_p = os.path.join(DATA_DIR, "shadow_gate_cohorts.csv")
    files = {
        "state": {"path": state_p, "age_sec": _file_age(state_p)},
        "cohorts": {"path": cohorts_p, "age_sec": _file_age(cohorts_p)},
    }
    try:
        with open(state_p, encoding="utf-8") as fh:
            state = json.load(fh)
    except Exception:
        return _jsonable({
            "status": "NO_DATA",
            "note": "shadow gate has not produced artifacts yet - run scripts/shadow_regime_gate.py",
            "files": files,
        })

    series = []
    per_bot = {}
    try:
        with open(cohorts_p, newline="", encoding="utf-8", errors="replace") as fh:
            for r in csv.DictReader(fh):
                share = None
                if r.get("w_share"):
                    try:
                        share = round(float(r["w_share"]), 4)
                    except Exception:
                        share = None
                try:
                    tp = int(float(r.get("w_tp") or 0))
                    sl = int(float(r.get("w_sl") or 0))
                except Exception:
                    tp = sl = 0
                series.append({"t": r.get("close_time_utc"), "share": share,
                               "state": r.get("gate_state") or "?",
                               "tp": tp, "sl": sl})
                bot = r.get("bot") or "?"
                b = per_bot.setdefault(bot, {"keep_n": 0, "keep_pnl": 0.0,
                                             "veto_n": 0, "veto_pnl": 0.0})
                try:
                    pnl = float(r.get("pnl_dollar") or 0)
                except Exception:
                    pnl = 0.0
                if (r.get("gate_state") or "").upper() == "KEEP":
                    b["keep_n"] += 1
                    b["keep_pnl"] = round(b["keep_pnl"] + pnl, 2)
                else:
                    b["veto_n"] += 1
                    b["veto_pnl"] = round(b["veto_pnl"] + pnl, 2)
    except Exception:
        pass

    # keep the wire payload bounded; the chart needs shape, not every tick
    if len(series) > 600:
        step = max(1, len(series) // 600)
        tail = series[-1]
        series = series[::step]
        if series and series[-1].get("t") != tail.get("t"):
            series.append(tail)
        files["series_downsampled_every"] = step

    return _jsonable({
        "status": "OK",
        "updated_at": state.get("updated_at"),
        "era": state.get("era"),
        "params": state.get("params") or {},
        "current": state.get("current") or {},
        "cohorts": state.get("cohorts") or {},
        "era_closes": state.get("era_closes") or 0,
        "flips": {"green_to_red": state.get("flips_green_to_red") or 0,
                  "red_to_green": state.get("flips_red_to_green") or 0},
        "criteria": state.get("criteria") or {},
        "verdict": state.get("verdict") or "PENDING",
        "min_test": 100,
        "series": series,
        "per_bot": per_bot,
        "files": files,
    })


@app.get("/regime_gate_a4a8")
def get_regime_gate_a4a8():
    """Shadow regime gate — alpha4/alpha8 scoped variant (read-only).
    Operator directive 2026-10-18: same mechanics as the fleet gate, re-scoped
    to alpha4+alpha8 with a fresh epoch stamped at first build
    (scripts/shadow_regime_gate_a4a8.py). Serves the
    dry_data/shadow_gate_a4a8_* artifacts. Display only: this endpoint never
    triggers a rebuild and never touches runners."""
    state_p = os.path.join(DATA_DIR, "shadow_gate_a4a8_state.json")
    cohorts_p = os.path.join(DATA_DIR, "shadow_gate_a4a8_cohorts.csv")
    files = {
        "state": {"path": state_p, "age_sec": _file_age(state_p)},
        "cohorts": {"path": cohorts_p, "age_sec": _file_age(cohorts_p)},
    }
    try:
        with open(state_p, encoding="utf-8") as fh:
            state = json.load(fh)
    except Exception:
        return _jsonable({
            "status": "NO_DATA",
            "note": "a4/a8 gate has not produced artifacts yet - run scripts/shadow_regime_gate_a4a8.py",
            "files": files,
        })

    series = []
    per_bot = {}
    try:
        with open(cohorts_p, newline="", encoding="utf-8", errors="replace") as fh:
            for r in csv.DictReader(fh):
                share = None
                if r.get("w_share"):
                    try:
                        share = round(float(r["w_share"]), 4)
                    except Exception:
                        share = None
                try:
                    tp = int(float(r.get("w_tp") or 0))
                    sl = int(float(r.get("w_sl") or 0))
                except Exception:
                    tp = sl = 0
                series.append({"t": r.get("close_time_utc"), "share": share,
                               "state": r.get("gate_state") or "?",
                               "tp": tp, "sl": sl})
                bot = r.get("bot") or "?"
                b = per_bot.setdefault(bot, {"keep_n": 0, "keep_pnl": 0.0,
                                             "veto_n": 0, "veto_pnl": 0.0})
                try:
                    pnl = float(r.get("pnl_dollar") or 0)
                except Exception:
                    pnl = 0.0
                if (r.get("gate_state") or "").upper() == "KEEP":
                    b["keep_n"] += 1
                    b["keep_pnl"] = round(b["keep_pnl"] + pnl, 2)
                else:
                    b["veto_n"] += 1
                    b["veto_pnl"] = round(b["veto_pnl"] + pnl, 2)
    except Exception:
        pass

    if len(series) > 600:
        step = max(1, len(series) // 600)
        tail = series[-1]
        series = series[::step]
        if series and series[-1].get("t") != tail.get("t"):
            series.append(tail)
        files["series_downsampled_every"] = step

    return _jsonable({
        "status": "OK",
        "scope": state.get("scope") or [],
        "scope_note": state.get("scope_note"),
        "updated_at": state.get("updated_at"),
        "era": state.get("epoch") or state.get("era"),
        "epoch": state.get("epoch"),
        "params": state.get("params") or {},
        "current": state.get("current") or {},
        "cohorts": state.get("cohorts") or {},
        "era_closes": state.get("era_closes") or 0,
        "flips": {"green_to_red": state.get("flips_green_to_red") or 0,
                  "red_to_green": state.get("flips_red_to_green") or 0},
        "criteria": state.get("criteria") or {},
        "verdict": state.get("verdict") or "PENDING",
        "min_test": 100,
        "series": series,
        "per_bot": per_bot,
        "files": files,
    })


@app.get("/btc_regime")
def get_btc_regime():
    """BTC regime observer - read-only classification of alpha4/alpha8 entries
    by the true trailing-24h BTC return at entry (scripts/btc_regime_observer.py).
    Serves dry_data/btc_regime_report.json. Display only: never rebuilds and
    never touches runners, gates, orders or sizing."""
    rep_p = os.path.join(DATA_DIR, "btc_regime_report.json")
    obs_p = os.path.join(DATA_DIR, "btc_regime_obs.csv")
    files = {
        "report": {"path": rep_p, "age_sec": _file_age(rep_p)},
        "ledger": {"path": obs_p, "age_sec": _file_age(obs_p)},
    }
    try:
        with open(rep_p, encoding="utf-8") as fh:
            rep = json.load(fh)
    except Exception:
        return _jsonable({
            "status": "NO_DATA",
            "note": "btc regime observer has not produced artifacts yet - run scripts/btc_regime_observer.py",
            "files": files,
        })
    rep["files"] = files
    return _jsonable(rep)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
