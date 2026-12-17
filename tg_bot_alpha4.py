#!/usr/bin/env python3
"""
Telegram Bot for Alpha 4 Observability (ALPHA4-E001).
Dedicated bot: @LetapataBot (Nkhekhe Alpha Quant).
Reads alpha_3 simulation state. Commands: /status /pnl /live /stop /help
"""

import os, sys, json, logging, csv, requests, asyncio
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv

def _ensure_single_instance(name):
    """Refuse to start a duplicate. Returns a lock handle when the caller owns
    the instance, or None if another process already holds it.

    Windows: a named mutex (auto-released by the kernel on process death).
    POSIX:  an atomic O_EXCL lock file in the temp dir.
    """
    if os.name == 'nt':
        import ctypes
        ERROR_ALREADY_EXISTS = 183
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, fr"Local\{name}")
        if not handle:
            return None
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        _ensure_single_instance._handles = getattr(_ensure_single_instance, '_handles', [])
        _ensure_single_instance._handles.append(handle)  # keep alive for process lifetime
        return handle
    _lock = Path(os.environ.get('TEMP', '/tmp')) / f"{name}.lock"
    try:
        fd = os.open(str(_lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    os.write(fd, str(os.getpid()).encode())
    return fd

_LOCK = _ensure_single_instance('alpha4_telegram_bot')
# Deploy guard only: the test suite imports this module with live processes
# running (mutex held). 'pytest' is never imported by production runners.
if _LOCK is None and 'pytest' not in sys.modules:
    print("ERROR: another tg_bot_alpha4 instance is already running — refusing to start a duplicate.")
    sys.exit(0)

# UTF-8 stdout/stderr: status texts contain emoji/box-drawing.
# When stdout is redirected to a log file on Windows the locale codec
# (cp1252) raises UnicodeEncodeError on print — force UTF-8 instead.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
del _s

from telegram import Update, BotCommand, MenuButtonDefault, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, ContextTypes, CallbackQueryHandler

sys.path.insert(0, str(Path(__file__).resolve().parent))
from notify import generate_equity_chart, generate_trade_chart
import analytics as vis
from scripts.meta_labeler_config import H, TP_PCT, SL_PCT, K, WIN_PCT, LOSS_PCT, LEVERAGE, STAKE_PCT, PROB_THRESHOLD_DEFAULT
from binance_config import ALPHA4_ASSETS, ALPHA4_GROUP

# Local risk mirror (do NOT import alpha4_dry_runner here: its module-level
# single-instance mutex calls sys.exit when the runner is live, which would
# kill the bot on import). Bands mirror the runner governor:
# GREEN [0,5%) YELLOW [5%,10%) ORANGE [10%,80%) RED [80%,+] BLACK kill-armed (E010).
GOV_YELLOW_MIN = 0.05
GOV_ORANGE_MIN = 0.10
GOV_RED_MIN = 0.80

def _local_current_drawdown(state):
    peak = state.get('peak_equity', state.get('equity', 10.0)) or 10.0
    eq = state.get('equity', 10.0) or 10.0
    return max(0.0, (peak - eq) / peak) if peak else 0.0

DATA_DIR = Path(str(Path(__file__).resolve().parent))
STATE_FILE = DATA_DIR / 'dry_data' / 'alpha4_state.json'
CMD_FILE = DATA_DIR / 'dry_data' / 'alpha4_cmd.json'

load_dotenv(Path(__file__).resolve().parent / '.env')

# Alpha4 uses its OWN Telegram bot (never the Alpha3 bot).
TOKEN = os.environ.get('ALPHA4_TELEGRAM_BOT_TOKEN', '')
CHAT_ID = os.environ.get('ALPHA4_TELEGRAM_CHAT_ID', '')
from binance_config import BINANCE_API_BASE
# Trading mode switch: testnet (default) or live
TRADING_MODE = os.getenv("TRADING_MODE", "testnet").lower()
if TRADING_MODE == "live":
    BINANCE_FAPI_BASE = "https://fapi.binance.com"
    print("LIVE TRADING ENABLED – REAL CAPITAL AT RISK")
else:
    BINANCE_FAPI_BASE = "https://testnet.binancefuture.com"
API = BINANCE_API_BASE


# --- Logging Setup ---
log_file = DATA_DIR / 'dry_data' / 'bot_debug.log'
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(log_file, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logging.getLogger('httpx').setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

def fmt_price(p):
    try:
        p = float(p)
    except Exception:
        return str(p)
    if p >= 10:
        return f"${p:,.2f}"
    elif p >= 1:
        return f"${p:,.4f}"
    elif p >= 0.01:
        return f"${p:,.5f}"
    else:
        return f"${p:,.6f}"

def load_state():
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, 'r') as f:
                state = json.load(f)
                # Ensure critical keys exist
                if not isinstance(state, dict): return _default_state()
                state.setdefault('open_positions', {})
                # Purge phantom positions (entry_prob only) for honest reporting
                state['open_positions'] = {k: v for k, v in state['open_positions'].items() 
                                           if isinstance(v, dict) and 'entry_price' in v}
                state.setdefault('trades', [])
                state.setdefault('equity', 10.0)
                state.setdefault('capital', 10.0)
                state.setdefault('peak_equity', 10.0)
                state.setdefault('total_trades', 0)
                state.setdefault('total_wins', 0)
                state.setdefault('total_losses', 0)
                return state
        except Exception:
            pass
    return _default_state()

def _default_state():
    return {'equity': 10.0, 'capital': 10.0, 'peak_equity': 10.0,
            'start_capital': 10.0, 'stake_pct': 0.12, 'leverage': 20,
            'trades': [], 'open_positions': {}, 'total_trades': 0,
            'total_wins': 0, 'total_losses': 0, 'cooldown_remaining': 0,
            'last_update': None, 'start_time': None, 'simulation': 'alpha4'}

def check_chat(update: Update) -> bool:
    if not update or not update.effective_chat:
        return False
    return str(update.effective_chat.id) == CHAT_ID

try:
    from binance_config import ALPHA4_ASSETS, ALPHA4_GROUP
except Exception:
    ALPHA4_ASSETS = ['PUMPUSDT', 'EIGENUSDT', 'REZUSDT', 'DASHUSDT', 'TAOUSDT', 'BMTUSDT', 'CRVUSDT']
    ALPHA4_GROUP = 'core7'

def state_prices(state):
    # Fast path (2026-09-12, latency): last close per symbol from the
    # in-state price_history (<=1 runner cycle stale, display-only).
    # Avoids a ~1.3s testnet round-trip on the /status critical path.
    out = {}
    for sym, bars in (state.get('price_history') or {}).items():
        try:
            if bars:
                out[sym] = float(bars[-1]['close'])
        except Exception:
            pass
    return out

def get_prices():
    # bulk fetch -> 1 request vs 7 sequential (2s vs 14s) for <10s sync
    try:
        r = requests.get(f"{API}/ticker/price", timeout=3)
        data = r.json()
        # data is list of {symbol, price} when no symbol param
        if isinstance(data, list):
            wanted = set(ALPHA4_ASSETS)
            return {d['symbol']: float(d['price']) for d in data if d['symbol'] in wanted}
    except Exception:
        pass
    # fallback per-symbol
    prices = {}
    for sym in ALPHA4_ASSETS:
        try:
            r = requests.get(f"{API}/ticker/price", params={'symbol': sym}, timeout=3)
            prices[sym] = float(r.json()['price'])
        except Exception:
            pass
    return prices

def _kill_ledger_line():
    try:
        kl = DATA_DIR / 'dry_data' / 'alpha4_kill_log.csv'
        if not kl.exists():
            return "Kill log: none\n"
        rows = list(csv.reader(open(kl)))
        if len(rows) <= 1:
            return "Kill log: 0 engagements\n"
        n = len(rows) - 1
        tot = sum(float(r[3]) for r in rows[1:] if r and len(r) > 3)
        return f"Kill log: {n} engagement(s), total PnL ${tot:+,.2f}\n"
    except Exception:
        return ""


def calc_unrealized(state, prices):
    positions = state.get('open_positions', {})
    unrealized_total = 0.0
    details = []
    for sym, pos in positions.items():
        if sym not in prices:
            continue
        
        # Safety check: skip positions that are partially initialized (e.g. only have entry_prob)
        if 'entry_price' not in pos:
            continue
            
        current = prices[sym]
        entry = pos.get('entry_price', 0.0)
        qty = pos.get('quantity', 0.0)
        direction = pos.get('direction', 'long')
        if direction == 'short':
            pnl_d = (entry - current) * qty
            pnl_pct = (entry - current) / entry * 100
        else:
            pnl_d = (current - entry) * qty
            pnl_pct = (current - entry) / entry * 100
        unrealized_total += pnl_d
        base = sym.replace('USDT', '')
        emoji = '🟢' if pnl_d >= 0 else '🔴'
        details.append(f"{emoji} <b>{base}</b> {direction.upper()}: {fmt_price(current)} vs {fmt_price(entry)} → {pnl_pct:+.2f}% (${pnl_d:+,.2f})")
    return unrealized_total, details

def fetch_testnet_orders():
    """Fetch real open orders from Binance Testnet (if keys valid)."""
    try:
        from binance_config import BINANCE_API_BASE, ACTIVE_API_KEY, ACTIVE_API_SECRET, USE_TESTNET, sign_query
        if not USE_TESTNET or not ACTIVE_API_KEY or not ACTIVE_API_SECRET:
            return None, "Testnet keys not configured"
        # Use demo-fapi host directly for futures positions (BINANCE_API_BASE includes version)
        from binance_config import BINANCE_FAPI_BASE, USE_DEMO, BINANCE_DEMO_API_KEY, BINANCE_DEMO_API_SECRET
        if USE_DEMO and BINANCE_DEMO_API_KEY:
            base = BINANCE_FAPI_BASE
            path = '/fapi/v2/positionRisk'
            key, sec = BINANCE_DEMO_API_KEY, BINANCE_DEMO_API_SECRET
            is_futures = True
        else:
            base = BINANCE_API_BASE
            is_futures = 'fapi' in base
            path = '/fapi/v2/positionRisk' if is_futures else '/api/v3/openOrders'
            key, sec = ACTIVE_API_KEY, ACTIVE_API_SECRET
            if not key:
                return None, "Testnet keys not configured"
        signed = sign_query({'timestamp': 0}, secret=sec)
        h = {'X-MBX-APIKEY': key}
        r = requests.get(f'{base}{path}', params=signed, headers=h, timeout=5)
        if r.status_code == 200:
            data = r.json()
            if is_futures:
                orders = [p for p in data if float(p.get('positionAmt', 0)) != 0]
            else:
                orders = data
            return orders, None
        else:
            print(f"[tg_bot] TESTNET GET FAIL {r.status_code}: {r.text[:200]}")
            return None, f"Testnet API {r.status_code}: {r.json().get('msg','')}"
    except Exception as e:
        return None, str(e)

async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import traceback
    err_msg = traceback.format_exc()
    logger.error(f"Handler error: {context.error}\n{err_msg}", exc_info=context.error)
    try:
        if update and update.effective_chat:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"⚠️ <b>Error processing command</b>\n<pre>{err_msg[-500:]}</pre>",
                parse_mode='HTML'
            )
    except Exception:
        pass

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    await update.message.reply_text(
        "🎲 <b>Alpha 4 Dry Mode Runner (ALPHA4-E011)</b>\n\n"
        "Triple-barrier paper trading (TP/SL/TIMEOUT)\n"
        "Engine: momentum-K60, H100 hold, CB 6/50\n"
        "Exits: TP 4% / SL 1.5% market | TIMEOUT bar 100 at market price\n"
        "Sizing: notional 12% × 20x, book ≤3x, MAX_OPEN=12\n\n"
        "Tap a button below for live data, or use slash commands.\n"
        "/settings — full engine + risk configuration",
        parse_mode='HTML',
        reply_markup=main_menu_keyboard()
    )

async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    CMD_FILE.write_text(json.dumps({'action': 'stop', 'ts': datetime.utcnow().isoformat()}))
    await update.message.reply_text(
        "\U0001F534 <b>Trading PAUSED</b>\nNo new entries will open. Open positions still resolve normally.",
        parse_mode='HTML')

async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    CMD_FILE.write_text(json.dumps({'action': 'start', 'ts': datetime.utcnow().isoformat()}))
    await update.message.reply_text(
        "\U0001F7E2 <b>Trading ACTIVE</b>\nNew entries resume on next cycle.",
        parse_mode='HTML')


async def cmd_kill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    CMD_FILE.write_text(json.dumps({'action': 'kill', 'ts': datetime.utcnow().isoformat()}))
    await update.message.reply_text(
        "\U0001F6D1 <b>KILL SWITCH ARMED</b>\nClosing ALL open positions now (once), then COOL. "
        "No new entries until /disarm.",
        parse_mode='HTML')


async def cmd_panic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_kill(update, context)


async def cmd_disarm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    CMD_FILE.write_text(json.dumps({'action': 'disarm', 'ts': datetime.utcnow().isoformat()}))
    await update.message.reply_text(
        "\U0001F7E2 <b>KILL SWITCH DISARMED</b>\nTrading re-enabled.",
        parse_mode='HTML')


# ---------------------------------------------------------------------------
# Modern UX: inline keyboards + a callback router for button-driven commands.
# Callback payloads use `cb:<action>` so alerts sent by notify.py (raw API,
# same bot) also resolve through this single handler.
# ---------------------------------------------------------------------------

def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Dashboard", callback_data="cb:status"),
         InlineKeyboardButton("📈 P&L", callback_data="cb:pnl"),
         InlineKeyboardButton("⚡ Positions", callback_data="cb:positions")],
        [InlineKeyboardButton("📉 Risk", callback_data="cb:risk"),
         InlineKeyboardButton("📋 Trades", callback_data="cb:trades"),
         InlineKeyboardButton("⚙️ Settings", callback_data="cb:settings")],
        [InlineKeyboardButton("👁 Live", callback_data="cb:live"),
         InlineKeyboardButton("⏸ Pause", callback_data="cb:pause"),
         InlineKeyboardButton("▶️ Resume", callback_data="cb:resume")],
        [InlineKeyboardButton("🛑 Kill Switch", callback_data="cb:kill")],
    ])


def live_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh", callback_data="cb:live_refresh"),
         InlineKeyboardButton("⏸ Pause", callback_data="cb:live_pause"),
         InlineKeyboardButton("▶️ Resume", callback_data="cb:live_resume")],
        [InlineKeyboardButton("⏹ Stop Live", callback_data="cb:live_stop"),
         InlineKeyboardButton("🗂 Menu", callback_data="cb:menu")],
    ])


def kill_confirm_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes — KILL ALL", callback_data="cb:kill_yes"),
         InlineKeyboardButton("❌ Cancel", callback_data="cb:menu")],
    ])


async def _edit_or_send(message, text, reply_markup=None):
    """Edit the live message in place; fall back to a new reply if Telegram
    rejects the edit (deleted message, unchanged text, wrong content type)."""
    try:
        await message.edit_text(text, parse_mode='HTML', reply_markup=reply_markup)
    except Exception:
        try:
            await message.reply_text(text, parse_mode='HTML', reply_markup=reply_markup)
        except Exception:
            pass


def _effective_stake(state):
    """Alpha4 fixed-risk display: $0.20 risk-at-stop (ALPHA4-E001, NO_COMPOUNDING).
    Never imports the runner (its module-level mutex would kill the bot when the
    runner is live) — pure local mirror."""
    dd = _local_current_drawdown(state)
    return 0.20, dd


def _governor_text(state):
    """Persisted governor_state (source of truth) with local mirror fallback.

    The runner writes governor_state each cycle, including the loss-cluster
    elevation the local mirror omits. Fall back only when state is fresh or
    missing the key (e.g. pre-E005 states).
    """
    persisted = state.get('governor_state')
    if persisted and persisted != 'UNKNOWN':
        return persisted
    dd = _local_current_drawdown(state)
    if state.get('kill_armed', False):
        return "BLACK"
    if dd >= 0.30:
        return "RED"
    if dd >= 0.10:
        return "ORANGE"
    if dd >= 0.05:
        return "YELLOW"
    return "GREEN"


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    state = await asyncio.to_thread(load_state)
    await update.message.reply_text(_settings_text(state), parse_mode='HTML',
                                    reply_markup=main_menu_keyboard())

def _max_open():
    # Alpha4 E005 cap (local mirror; never import the runner here).
    return 12

def _cb_bars():
    # Shared CB semantics (local mirror; never import the runner here).
    return 50


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not check_chat(update):
        return
    data = query.data or ""
    msg = query.message
    chat_id = update.effective_chat.id

    if data == "cb:menu":
        await _edit_or_send(
            msg,
            "🎲 <b>ALPHA 4 — COMMAND CENTER</b>\n"
            "Triple-barrier paper trading, fixed $0.20 risk-at-stop (ALPHA4-E001)\n\n"
            "Tap a button to pull live data. Alerts from the runner also carry "
            "these buttons.\n\n"
            f"<i>Last refresh: {datetime.utcnow().strftime('%H:%M:%S')} UTC</i>",
            reply_markup=main_menu_keyboard())
        return

    if data == "cb:status":
        state = await asyncio.to_thread(load_state)
        text = await asyncio.to_thread(build_status_text, state)
        await _edit_or_send(msg, text, reply_markup=main_menu_keyboard())
        return

    if data == "cb:pnl":
        state = await asyncio.to_thread(load_state)
        await _edit_or_send(msg, _pnl_text(state), reply_markup=main_menu_keyboard())
        return

    if data == "cb:trades":
        state = await asyncio.to_thread(load_state)
        await _edit_or_send(msg, _trades_text(state), reply_markup=main_menu_keyboard())
        return

    if data == "cb:positions":
        state, prices, t_orders, t_err, net_tag = await asyncio.to_thread(_positions_payload)
        await _edit_or_send(msg, _positions_text(state, prices, t_orders, t_err, net_tag),
                            reply_markup=main_menu_keyboard())
        return

    if data == "cb:risk":
        try:
            txt = await asyncio.to_thread(_risk_text)
            await _edit_or_send(msg, txt, reply_markup=main_menu_keyboard())
        except Exception as e:
            await _edit_or_send(msg, f"⚠️ Risk error: {e}", reply_markup=main_menu_keyboard())
        return

    if data == "cb:settings":
        state = await asyncio.to_thread(load_state)
        await _edit_or_send(msg, _settings_text(state), reply_markup=main_menu_keyboard())
        return

    if data == "cb:pause":
        CMD_FILE.write_text(json.dumps({'action': 'stop', 'ts': datetime.utcnow().isoformat()}))
        await _edit_or_send(msg,
                            "🔴 <b>Trading PAUSED</b>\nNo new entries will open. "
                            "Open positions still resolve normally.",
                            reply_markup=main_menu_keyboard())
        return

    if data == "cb:resume":
        CMD_FILE.write_text(json.dumps({'action': 'start', 'ts': datetime.utcnow().isoformat()}))
        await _edit_or_send(msg,
                            "🟢 <b>Trading ACTIVE</b>\nNew entries resume on next cycle.",
                            reply_markup=main_menu_keyboard())
        return

    if data == "cb:kill":
        await _edit_or_send(msg,
                            "🛑 <b>KILL SWITCH — CONFIRM?</b>\n"
                            "Closing ALL open positions once, then COOL.\n"
                            "No new entries until /disarm.",
                            reply_markup=kill_confirm_keyboard())
        return

    if data == "cb:kill_yes":
        CMD_FILE.write_text(json.dumps({'action': 'kill', 'ts': datetime.utcnow().isoformat()}))
        await _edit_or_send(msg,
                            "🛑 <b>KILL SWITCH ARMED</b>\nClosing ALL open positions "
                            "now (once), then COOL.\nNo new entries until /disarm.",
                            reply_markup=main_menu_keyboard())
        return

    if data == "cb:live":
        state = await asyncio.to_thread(load_state)
        text = await asyncio.to_thread(build_status_text, state, True)
        await msg.edit_text(text, parse_mode='HTML', reply_markup=live_keyboard())

        async def auto_edit(context: ContextTypes.DEFAULT_TYPE):
            try:
                s = await asyncio.to_thread(load_state)
                t = await asyncio.to_thread(build_status_text, s, True)
                await context.bot.edit_message_text(
                    chat_id=chat_id, message_id=msg.message_id,
                    text=t, parse_mode='HTML', reply_markup=live_keyboard())
            except Exception:
                pass

        job = context.job_queue.run_repeating(auto_edit, interval=10, first=10)
        live_messages[chat_id] = {"msg_id": msg.message_id, "job": job}
        return

    if data == "cb:live_refresh":
        state = await asyncio.to_thread(load_state)
        text = await asyncio.to_thread(build_status_text, state, True)
        try:
            await msg.edit_text(text, parse_mode='HTML', reply_markup=live_keyboard())
        except Exception:
            pass
        return

    if data == "cb:live_pause":
        CMD_FILE.write_text(json.dumps({'action': 'stop', 'ts': datetime.utcnow().isoformat()}))
        state = await asyncio.to_thread(load_state)
        text = await asyncio.to_thread(build_status_text, state, True)
        try:
            await msg.edit_text(text, parse_mode='HTML', reply_markup=live_keyboard())
        except Exception:
            pass
        return

    if data == "cb:live_resume":
        CMD_FILE.write_text(json.dumps({'action': 'start', 'ts': datetime.utcnow().isoformat()}))
        state = await asyncio.to_thread(load_state)
        text = await asyncio.to_thread(build_status_text, state, True)
        try:
            await msg.edit_text(text, parse_mode='HTML', reply_markup=live_keyboard())
        except Exception:
            pass
        return

    if data == "cb:live_stop":
        if chat_id in live_messages:
            try:
                live_messages[chat_id]["job"].schedule_removal()
            except Exception:
                pass
            del live_messages[chat_id]
        await _edit_or_send(msg, "✅ Live dashboard stopped.",
                            reply_markup=main_menu_keyboard())
        return


def _settings_text(state):
    """Rendered body of /settings — reused by the cb:settings menu button."""
    lev = state.get('leverage', LEVERAGE)
    _, dd = _effective_stake(state)
    gov = _governor_text(state)
    return (
        f"⚙️ <b>ALPHA 4 — CONFIGURATION (ALPHA4-E011)</b>\n"
        f"━━━━━━━━━━━━━━━━━\n"
        f"Wallet: {len(ALPHA4_ASSETS)}-asset tier-1 universe ({ALPHA4_GROUP}) | $10 base (NOTIONAL sizing)\n"
        f"Lifecycle: {state.get('lifecycle', 'RESEARCH')} | Mode: DRY/TESTNET\n"
        f"Regime: {state.get('regime', 'UNKNOWN')} ({state.get('regime_confidence', 0.0)*100:.0f}%)\n\n"
        f"🧠 <b>Engine (K{K} H{H} TP{TP_PCT*100:g}%/SL{SL_PCT*100:g}%)</b>\n"
        f"  Momentum K      : {K}\n"
        f"  Hold horizon H  : {H} bars\n"
        f"  Take profit     : +{WIN_PCT*100:g}% at market\n"
        f"  Stop loss       : {LOSS_PCT*100:g}% at market\n"
        f"  Timeout         : bar {H} at market\n"
        f"  Meta threshold  : <b>{PROB_THRESHOLD_DEFAULT}</b>\n\n"
        f"💵 <b>Sizing — notional (6% margin × 20x, book ≤3x equity)</b>\n"
        f"  Risk/trade      : derived at stop (~$0.18 @1.5% SL on $12 ticket)\n"
        f"  Leverage        : {lev:g}x (constraint only)\n"
        f"  Governor        : {gov} (now {dd*100:.2f}% DD)\n\n"
        f"🛡 <b>Risk gates</b>\n"
        f"  Max concurrent  : {_max_open()} positions\n"
        f"  Circuit breaker : 6L → {_cb_bars()} bar cooldown (entries only)\n"
        f"  DD governor     : GREEN/YELLOW/ORANGE/RED/BLACK (RED≥30% halts entries)\n"
        f"━━━━━━━━━━━━━━━━━"
    )


def _pnl_text(state):
    base = state.get('start_capital', 10.0)
    equity = state.get('equity', 10.0)
    pnl = equity - base
    total = state.get('total_trades', 0)
    wins = state.get('total_wins', 0)
    losses = state.get('total_losses', 0)
    wr = wins / total * 100 if total > 0 else 0
    recent = state.get('trades', [])[-10:]
    lines = ""
    for t in reversed(recent):
        s = t['symbol'].replace('USDT', '')
        emoji = '🟢' if t.get('pnl_dollars', 0) > 0 else '🔴'
        lines += (f"  {emoji} {s} {t.get('direction', 'long').upper()} "
                  f"{t.get('reason', '')} | {t.get('pnl_pct', 0):+.2%} "
                  f"(${t.get('pnl_dollars', 0):+,.2f})\n")
    if not lines:
        lines = "  No trades yet\n"
    return (
        f"💰 <b>P&L — ALPHA 4 DRY MODE</b>\n"
        f"━━━━━━━━━━━━━━━━━\n"
        f"Equity: ${equity:,.2f} (base ${base:,.0f})\n"
        f"<b>Total P&L: ${pnl:+,.2f} ({pnl/base*100:+.2f}%)</b>\n\n"
        f"📈 <b>Stats</b>\n"
        f"Total: {total} | Wins: {wins} | Losses: {losses}\n"
        f"Win Rate: {wr:.1f}%\n\n"
        f"📜 <b>Recent Trades</b>\n{lines}"
    )


def _trades_text(state):
    trades = state.get('trades', [])[-10:]
    if not trades:
        return "📋 No trades yet"
    msg = "📋 <b>LAST 10 TRADES — ALPHA 4 DRY</b>\n━━━━━━━━━━━━━━━━━\n"
    for t in reversed(trades):
        base = t['symbol'].replace('USDT', '')
        emoji = '🟢' if t.get('pnl_dollars', 0) > 0 else '🔴'
        msg += (f"{emoji} <b>{base}</b> — {t.get('direction', 'LONG').upper()} "
                f"{t.get('reason', '')}\n"
                f"Entry: {fmt_price(t.get('entry_price', 0))} → "
                f"Exit: {fmt_price(t.get('exit_price', 0))}\n"
                f"PnL: {t.get('pnl_pct', 0):+.2%} (${t.get('pnl_dollars', 0):+,.0f})\n\n")
    msg += "━━━━━━━━━━━━━━━━━"
    return msg


def _risk_text():
    try:
        r = vis.get_risk_report(STATE_FILE)
        return vis.format_risk_telegram(r, "Alpha 4")
    except Exception as e:
        raise


def _positions_payload():
    state = load_state()
    prices = get_prices()
    t_orders, t_err = fetch_testnet_orders()
    from binance_config import BINANCE_API_BASE, USE_TESTNET
    net_tag = f"TESTNET ({BINANCE_API_BASE})" if USE_TESTNET else f"MAINNET ({BINANCE_API_BASE})"
    return state, prices, t_orders, t_err, net_tag


def _positions_text(state, prices, t_orders, t_err, net_tag):
    """Render the /positions / cb:positions view (paper + live sync)."""
    positions = state.get('open_positions', {})
    testnet_section = ""
    if t_orders is not None:
        if len(t_orders) == 0:
            testnet_section = f"\n🔗 <b>Testnet Exchange</b> ({net_tag}): No open positions\n"
        else:
            is_pos = any('positionAmt' in o for o in t_orders)
            if is_pos:
                testnet_section = f"\n🔗 <b>Testnet Exchange — Real Positions</b> ({net_tag}): {len(t_orders)} open\n"
                for o in t_orders[:5]:
                    testnet_section += f"  {o.get('symbol')} {o.get('positionAmt')} @ {o.get('entryPrice')} PnL {o.get('unRealizedProfit')}\n"
            else:
                testnet_section = f"\n🔗 <b>Testnet Exchange</b> ({net_tag}): {len(t_orders)} open order(s)\n"
                for o in t_orders[:5]:
                    testnet_section += f"  {o.get('symbol')} {o.get('side')} {o.get('type')} @ {o.get('price')} qty {o.get('origQty')}\n"
    else:
        if "not configured" in (t_err or ""):
            testnet_section = f"\n🔗 Price feed: {net_tag} | Paper positions above\n"
        else:
            testnet_section = f"\n🔗 {net_tag} | Testnet sync: {t_err} — showing paper positions\n"

    live_by_sym = {}
    if t_orders is not None:
        for o in t_orders:
            if 'positionAmt' in o and abs(float(o.get('positionAmt', 0))) > 0:
                live_by_sym[o['symbol']] = o

    if not positions and not live_by_sym:
        return f"🎯 No open positions — paper and testnet both flat{testnet_section}"
    if not positions and live_by_sym:
        return (f"🎯 No paper open positions but live has {len(live_by_sym)} "
                f"— will reconcile{testnet_section}")

    identical = (set(positions.keys()) == set(live_by_sym.keys())
                 and len(positions) == len(live_by_sym)
                 and all(positions[s].get('direction') == ('long' if float(live_by_sym[s].get('positionAmt', 0)) > 0 else 'short') for s in positions)) if positions and live_by_sym else False
    stake_pct = state.get('stake_pct', 0.12)
    lev = state.get('leverage', 20)

    if identical:
        msg = f"✅ <b>OPEN POSITIONS — IDENTICAL</b> Paper = Testnet ({len(live_by_sym)} positions, {net_tag})\n━━━━━━━━━━━━━━━━━\n"
        for sym, live in live_by_sym.items():
            pos = positions[sym]
            base = sym.replace('USDT', '')
            direction = pos.get('direction', 'long')
            entry = float(live.get('entryPrice', pos.get('entry_price', 0.0)))
            qty = abs(float(live.get('positionAmt', pos.get('quantity', 0.0))))
            notional = qty * entry
            current = prices.get(sym, entry)
            age = pos.get('age', 0)
            remaining = max(0, H - age)
            if direction == 'short':
                pnl_d = (entry - current) * qty
                pnl_pct = (entry - current) / entry * 100 if entry else 0.0
                emoji = '🔴' if pnl_d < 0 else '🟢'
                tp_d = entry * (1 - WIN_PCT)
                sl_d = entry * (1 + LOSS_PCT)
            else:
                pnl_d = (current - entry) * qty
                pnl_pct = (current - entry) / entry * 100 if entry else 0.0
                emoji = '🟢' if pnl_d >= 0 else '🔴'
                tp_d = entry * (1 + WIN_PCT)
                sl_d = entry * (1 - LOSS_PCT)
            sym_resolve = (f"{emoji} <b>{base}/USDT</b> — {direction.upper()} {qty:.4f} @ {fmt_price(entry)} → {fmt_price(current)} | {pnl_pct:+.2f}% (${pnl_d:+.2f})\n"
                           f"  Notional ${notional:,.2f} | TP {fmt_price(tp_d)} / SL {fmt_price(sl_d)} | bar {age}/{H} (~{remaining*10//60} min)\n\n")
            msg += sym_resolve
        msg += testnet_section
        return msg


    msg = f"🎯 <b>OPEN POSITIONS — ALPHA 4 DRY</b> (synced to {net_tag}) ⚠️ Paper {len(positions)} vs Live {len(live_by_sym)} — not identical\n━━━━━━━━━━━━━━━━━\n"
    for sym, pos in positions.items():
        base = sym.replace('USDT', '')
        direction = pos.get('direction', 'long')
        entry = pos.get('entry_price', 0.0)
        current = prices.get(sym, entry)
        age = pos.get('age', 0)
        remaining = max(0, H - age)
        notional = pos.get('notional', pos.get('quantity', 0) * entry)
        qty = pos.get('quantity', 0)
        live_qty = abs(float(live_by_sym[sym].get('positionAmt', qty))) if sym in live_by_sym else qty
        if live_qty != qty:
            notional = live_qty * entry
            qty = live_qty
        if direction == 'short':
            pnl_d = (entry - current) * qty
            pnl_pct = (entry - current) / entry * 100 if entry else 0.0
        else:
            pnl_d = (current - entry) * qty
            pnl_pct = (current - entry) / entry * 100 if entry else 0.0
        emoji = '🟢' if pnl_d >= 0 else '🔴'
        tp_price = pos.get('tp_price', entry * (1 + WIN_PCT if direction == 'long' else 1 - WIN_PCT))
        sl_price = pos.get('sl_price', entry * (1 - LOSS_PCT if direction == 'long' else 1 + LOSS_PCT))
        msg += (f"{emoji} <b>{base}/USDT</b> — {direction.upper()}\n"
                f"Entry: ${entry:,.4f} → Current: ${current:,.4f}\n"
                f"uPnL: {pnl_pct:+.2f}% (${pnl_d:+.2f})\n"
                f"Notional: ${notional:,.2f} ({qty:.6f} {base}) = {stake_pct*100:g}% margin × {lev}x\n"
                f"TP {fmt_price(tp_price)} ({abs(tp_price-entry)/entry*100 if entry else 0.0:.2f}%) / SL {fmt_price(sl_price)} ({abs(sl_price-entry)/entry*100 if entry else 0.0:.2f}%) | TIMEOUT bar {H}\n"
                f"Hold: bar {age}/{H} (~{remaining} min left)\n"
                f"Opened: {pos.get('entry_time', 'N/A')}\n\n")
    msg += testnet_section
    return msg

def build_status_text(state, live=False):
    base = state.get('start_capital', 10.0) or 10.0
    equity = state.get('equity', state.get('capital', 10.0)) or 0.0
    pnl = equity - base
    pnl_pct = pnl / base * 100 if base else 0.0
    total = state.get('total_trades', 0) or 0
    wins = state.get('total_wins', 0) or 0
    losses = state.get('total_losses', 0) or 0
    wr = wins / total * 100 if total > 0 else 0
    prices = state_prices(state)
    if not prices:
        prices = get_prices()  # fallback: no history yet (fresh boot)
    unrealized_total, unrealized_details = calc_unrealized(state, prices)
    effective = equity + unrealized_total
    dd = (state['peak_equity'] - effective) / state['peak_equity'] * 100 if state['peak_equity'] > 0 else 0
    cooldown = state.get('cooldown_remaining', 0)
    stake_pct = state.get('stake_pct', 0.12)
    lev = state.get('leverage', 20)
    last = state.get('last_update', 'N/A')
    total_pnl = pnl + unrealized_total
    total_pnl_pct = total_pnl / base * 100 if base else 0.0

    # Governor: prefer persisted source of truth; local mirror fallback
    _gov = state.get('governor_state')
    if not _gov or _gov == 'UNKNOWN':
        _gov_dd = _local_current_drawdown(state)
        if state.get('kill_armed', False):
            _gov = 'BLACK'
        elif _gov_dd >= GOV_RED_MIN:
            _gov = 'RED'
        elif _gov_dd >= GOV_ORANGE_MIN:
            _gov = 'ORANGE'
        elif _gov_dd >= GOV_YELLOW_MIN:
            _gov = 'YELLOW'
        else:
            _gov = 'GREEN'
    gov_halted = _gov in ('RED', 'BLACK')
    if state.get('kill_armed', False):
        trading_status = '\U0001F6D1 KILLED (cool)'
    elif gov_halted:
        trading_status = f'\U0001F6A8 GOVERNOR-HALT ({_gov})'
    elif state.get('trading_enabled', True):
        trading_status = '\U0001F7E2 ACTIVE'
    else:
        trading_status = '\U0001F534 PAUSED'
    if gov_halted:
        cb_status = f'ON (GOVERNOR-HALT {_gov})'
    elif cooldown > 0:
        cb_status = 'ON (paused)'
    else:
        cb_status = 'OFF'

    positions = state.get('open_positions', {})
    if not isinstance(positions, dict):
        positions = {}
    # Drop malformed entries (e.g. partial writes) so one bad record can never crash /status.
    positions = {k: v for k, v in positions.items() if isinstance(v, dict) and 'entry_price' in v}
    # NOTE (2026-09-12, latency): /status no longer calls testnet here
    # (was +1-3s sequential signed request). Exchange sync lives in /positions.
    live_orders, live_err, live_by_sym = None, None, {}
    # check if paper and live are identical (same symbols + directions)
    identical = False  # testnet check moved to /positions (latency)
    pos_lines = ""
    if identical:
        pos_lines = "  ✅ Telegram and Testnet identical — paper is source, live follows paper\n"
        # show paper positions (which now have live-capped qty/notional, so they are identical to live)
        for sym, pos in positions.items():
            base_s = sym.replace('USDT', '')
            entry = pos.get('entry_price', 0.0)
            qty = pos.get('quantity', 0.0)
            notional = pos.get('notional', 0.0)
            direction = pos.get('direction', 'long')
            age = pos.get('age', 0)
            tp_disp = entry * (1 - WIN_PCT) if direction == 'short' else entry * (1 + WIN_PCT)
            sl_disp = entry * (1 - LOSS_PCT) if direction == 'short' else entry * (1 + LOSS_PCT)
            # prefer live upnl if available
            live = live_by_sym.get(sym, {})
            upnl = float(live.get('unRealizedProfit', 0)) if live else 0
            # fallback to paper calc if live upnl not available
            if live and upnl == 0:
                # compute paper upnl
                cur = prices.get(sym, entry)
                upnl = (cur - entry) * qty if direction == 'long' else (entry - cur) * qty
            emoji_up = '🟢' if upnl >= 0 else '🔴'
            pos_lines += (f"  {emoji_up} {base_s} {direction.upper()} {qty:.2f} @ {fmt_price(entry)} → {fmt_price(prices.get(sym, entry))} | uPnL ${upnl:+.2f}\n"
                          f"     bar {age}/{H} | stake ${notional:,.0f} | TP {fmt_price(tp_disp)} / SL {fmt_price(sl_disp)}\n")
    elif unrealized_details:
        for d in unrealized_details:
            pos_lines += f"  {d}\n"
        for sym, pos in positions.items():
            base_s = sym.replace('USDT', '')
            entry = pos.get('entry_price', 0.0)
            direction = pos.get('direction', 'long')
            age = pos.get('age', 0)
            stake = pos.get('notional', 0)
            _tp = pos.get('tp_price', entry * (1.025 if pos.get('direction') == 'long' else 0.975))
            _sl = pos.get('sl_price', entry * (0.98 if pos.get('direction') == 'long' else 1.02))
            _tp_pct = abs(_tp - entry) / entry * 100 if entry else 0
            _sl_pct = abs(_sl - entry) / entry * 100 if entry else 0
            pos_lines += (f"     {base_s}: bar {age}/75 | stake ${stake:,.0f} | resolves → "
                          f"TP {_tp_pct:.2f}% ({fmt_price(_tp)}) / SL {_sl_pct:.2f}% ({fmt_price(_sl)})\n")
    elif positions:
        for sym, pos in positions.items():
            base_s = sym.replace('USDT', '')
            direction = pos.get('direction', 'long').upper()
            pos_lines += f"  {base_s}: {direction} @ {fmt_price(pos.get('entry_price', 0.0))}\n"
    else:
        pos_lines = "  No open positions\n"
        if live_by_sym:
            pos_lines += "  ⚠️ Live has positions but paper is flat — will reconcile at next runner cycle\n"
            for sym, live in live_by_sym.items():
                pos_lines += f"    {sym} {live.get('positionAmt')} @ {live.get('entryPrice')}\n"

    # Testnet sync status (static pointer; live exchange check lives in /positions
    # since 2026-09-12 latency pass — was +1-3s sequential on the /status path)
    try:
        from binance_config import BINANCE_API_BASE, USE_TESTNET
        net_label = f"TESTNET ({BINANCE_API_BASE})" if USE_TESTNET else f"MAINNET ({BINANCE_API_BASE})"
    except Exception:
        net_label = "paper trading (dry mode)"
    testnet_line = f"🔗 {net_label} | exchange sync: /positions"
    header = "🟢 LIVE — auto-updating every 10s" if live else "DRY MODE"
    return (
        f"🎲 <b>ALPHA 4 — DRY MODE (TRIPLE-BARRIER, ALPHA4-E011)</b>\n"
        f"━━━━━━━━━━━━━━━━━\n"
        f"{header}\n"
        f"Exits: TP 4% / SL 1.5% market barriers | TIMEOUT bar 100\n"
        f"{testnet_line}\n"
        f"Group: {ALPHA4_GROUP} (7-symbol best-edge core)\n"
        f"Sizing: notional 6% × 20x (~$12/ticket), book ≤3x (E010 core-7, RED 0.80)\n\n"
        f"💰 <b>Portfolio (Paper)</b>\n"
        f"Equity: ${equity:,.2f} (base ${base:,.0f})\n"
        f"Realized: ${pnl:+,.2f} ({pnl_pct:+.2f}%)\n"
        f"Unrealized: ${unrealized_total:+,.2f}\n"
        f"<b>Total P&L: ${total_pnl:+,.2f} ({total_pnl_pct:+.2f}%)</b>\n"
        f"Drawdown: {dd:.2f}%\n\n"
        f"📈 <b>Performance</b>\n"
        f"Trades: {total} ({wins}W / {losses}L)\n"
        f"Win Rate: {wr:.1f}%\n\n"
        f"🎯 <b>Open Positions (Paper, synced to testnet price)</b>\n{pos_lines}"
        f"⚡ <b>Risk State</b>\n"
        f"Trading: {trading_status}\n"
        f"Regime: {state.get('regime', 'UNKNOWN')} ({state.get('regime_confidence', 0.0)*100:.0f}%) "
        f"| Lifecycle: {state.get('lifecycle', 'RESEARCH')}\n"
        f"Best Return: {state.get('best_return_pct', 0.0)*100:+.2f}% | Worst Drawdown: {state.get('worst_drawdown_pct', 0.0)*100:.2f}%\n"
        # Kill-switch tracking ledger (local file, no network)
        f"{_kill_ledger_line()}"
        f"Cooldown: {cooldown} bars\n"
        f"Circuit Breaker: {cb_status}\n"
        f"Last Update: {last}"
    )

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    try:
        state = await asyncio.to_thread(load_state)
        text = await asyncio.to_thread(build_status_text, state)
        await update.message.reply_text(text, parse_mode='HTML',
                                         reply_markup=main_menu_keyboard())
    except Exception as e:
        logger.error(f"cmd_status crash: {e}", exc_info=True)
        await update.message.reply_text(f"⚠️ Dashboard error: {e}")

async def cmd_positions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    try:
        state, prices, t_orders, t_err, net_tag = await asyncio.to_thread(_positions_payload)
        msg = _positions_text(state, prices, t_orders, t_err, net_tag)
        await update.message.reply_text(msg, parse_mode='HTML',
                                       reply_markup=main_menu_keyboard())
    except Exception as e:
        logger.error(f"cmd_positions crash: {e}", exc_info=True)
        await update.message.reply_text(f"⚠️ Positions error: {e}",
                                       reply_markup=main_menu_keyboard())


async def cmd_trades(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    state = await asyncio.to_thread(load_state)
    await update.message.reply_text(_trades_text(state), parse_mode='HTML',
                                    reply_markup=main_menu_keyboard())

async def cmd_pnl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    state = await asyncio.to_thread(load_state)
    await update.message.reply_text(_pnl_text(state), parse_mode='HTML',
                                    reply_markup=main_menu_keyboard())

async def cmd_equity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    chart = generate_equity_chart(
        equity_file=DATA_DIR / 'dry_data' / 'alpha4_equity.csv',
        chart_path=DATA_DIR / 'dry_data' / 'alpha4_equity_chart.png',
    )
    if chart:
        with open(chart, 'rb') as f:
            await update.message.reply_photo(photo=f, caption="📊 Equity Curve — Alpha 4 Dry (SIM)")
    else:
        await update.message.reply_text("📊 Not enough data for chart (need 2+ data points)")

async def cmd_tradechart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    chart = generate_trade_chart(
        state_file=STATE_FILE,
        chart_path=DATA_DIR / 'dry_data' / 'alpha4_trade_chart.png',
    )
    if chart:
        with open(chart, 'rb') as f:
            await update.message.reply_photo(photo=f, caption="📈 Trade P&L Chart — Alpha 4 Dry (SIM)")
    else:
        await update.message.reply_text("📈 Not enough trades for chart (need 2+)")

async def cmd_risk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    try:
        txt = await asyncio.to_thread(_risk_text)
        await update.message.reply_text(txt, parse_mode='HTML',
                                        reply_markup=main_menu_keyboard())
    except Exception as e:
        logger.error(f"risk error: {e}", exc_info=True)
        await update.message.reply_text(f"⚠️ Risk error: {e}",
                                        reply_markup=main_menu_keyboard())

async def cmd_attribution(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    try:
        a = vis.get_attribution_report(STATE_FILE)
        txt = vis.format_attribution_telegram(a, "Alpha 4")
        await update.message.reply_text(txt, parse_mode='HTML')
    except Exception as e:
        logger.error(f"attribution error: {e}", exc_info=True)
        await update.message.reply_text(f"⚠️ Attribution error: {e}")

async def cmd_exposure(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    try:
        txt = vis.format_exposure_telegram(STATE_FILE, "Alpha 4")
        await update.message.reply_text(txt, parse_mode='HTML')
    except Exception as e:
        logger.error(f"exposure error: {e}", exc_info=True)
        await update.message.reply_text(f"⚠️ Exposure error: {e}")

async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    try:
        h = vis.health_checks(STATE_FILE)
        emoji = "🟢" if h['level']=="OK" else "🟡" if h['level']=="WARN" else "🔴"
        lines = [f"{emoji} <b>Alpha 4 HEALTH</b>", f"Level: <b>{h['level']}</b>", f"DD {h['dd']*100:.2f}% PF {h['pf']:.2f} Sharpe {h['sharpe']:.2f}"]
        if h['alerts']:
            lines.append("Alerts:")
            esc = lambda s: (s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))
            for a in h['alerts']:
                lines.append(f"  • {esc(a)}")
        else:
            lines.append("✅ All thresholds OK")
        lines.append(f"\n<i>Thresholds: DD 5%/50%, PF 1.0, Sharpe 0.5, Ulcer 3%, Corr 0.80, TO 85%</i>")
        await update.message.reply_text("\n".join(lines), parse_mode='HTML')
    except Exception as e:
        logger.error(f"health error: {e}", exc_info=True)
        await update.message.reply_text(f"⚠️ Health error: {e}")

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    await update.message.reply_text(
        "🎲 <b>Alpha 4 Dry Mode — Commands (ALPHA4-E001)</b>\n\n"
        "📊 <b>Dashboard</b>\n"
        "/status — Full dashboard\n"
        "/positions — Open positions with bar countdown\n"
        "/trades — Last 10 trades\n"
        "/pnl — P&L summary\n\n"
        "📈 <b>Analytics</b>\n"
        "/equity — Equity curve chart\n"
        "/tradechart — Trade P&L chart\n"
        "/risk — Risk dashboard (Sharpe/Sortino/Calmar, DD, VaR)\n"
        "/attribution — P&L by symbol/exit/duration/hour\n"
        "/exposure — Current notional & leverage\n"
        "/health — Threshold alerts\n\n"
        "✅ <b>Controls</b>\n"
        "/live — Start live dashboard (auto-updates)\n"
        "/stop — Stop live dashboard\n"
        "/pause — Pause new trade entries\n"
        "/resume — Resume trading\n"
        "/kill — 🛑 KILL SWITCH: close all open positions once\n"
        "/panic — Alias for /kill\n"
        "/disarm — Disarm kill switch, re-enable trading\n"
        "/settings — Engine + risk configuration\n"
        "/help — This message",
        parse_mode='HTML',
        reply_markup=main_menu_keyboard()
    )

live_messages = {}

async def cmd_live(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    chat_id = update.effective_chat.id
    state = await asyncio.to_thread(load_state)
    sent = await update.message.reply_text(
        await asyncio.to_thread(build_status_text, state, True),
        parse_mode='HTML', reply_markup=live_keyboard())
    msg_id = sent.message_id

    async def auto_edit(context: ContextTypes.DEFAULT_TYPE):
        try:
            s = await asyncio.to_thread(load_state)
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=msg_id,
                text=await asyncio.to_thread(build_status_text, s, True),
                parse_mode='HTML', reply_markup=live_keyboard())
        except Exception as e:
            logger.error(f"Auto-edit error: {e}")

    job = context.job_queue.run_repeating(
        auto_edit, interval=10, first=10, chat_id=chat_id
    )
    live_messages[chat_id] = {"msg_id": msg_id, "job": job}

async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_chat(update):
        return
    chat_id = update.effective_chat.id
    if chat_id in live_messages:
        job = live_messages[chat_id]["job"]
        job.schedule_removal()
        del live_messages[chat_id]
        await update.message.reply_text("✅ Live dashboard stopped.",
                                        parse_mode='HTML',
                                        reply_markup=main_menu_keyboard())
    else:
        await update.message.reply_text("ℹ️ No live dashboard running.",
                                        parse_mode='HTML',
                                        reply_markup=main_menu_keyboard())

async def post_init(app: Application):
    await app.bot.set_my_commands([
        BotCommand("start", "Welcome message"),
        BotCommand("status", "Full dashboard (synced to testnet)"),
        BotCommand("positions", "Open positions + testnet sync"),
        BotCommand("trades", "Last 10 trades"),
        BotCommand("pnl", "P&L summary"),
        BotCommand("equity", "Equity curve chart"),
        BotCommand("tradechart", "Trade P&L chart"),
        BotCommand("risk", "Risk dashboard — Sharpe/DD/VaR"),
        BotCommand("attribution", "P&L attribution by symbol/reason"),
        BotCommand("exposure", "Current notional & leverage"),
        BotCommand("health", "Health alerts vs thresholds"),
        BotCommand("live", "Start live dashboard (auto-updates every 30s)"),
        BotCommand("stop", "Stop live dashboard"),
        BotCommand("pause", "Pause new trade entries"),
        BotCommand("resume", "Resume trading"),
        BotCommand("kill", "KILL SWITCH: close all positions once, then COOL"),
        BotCommand("panic", "Alias for /kill"),
        BotCommand("disarm", "Disarm kill switch, re-enable trading"),
        BotCommand("settings", "Engine + risk configuration"),
        BotCommand("help", "Command list"),
    ])
    await app.bot.set_chat_menu_button(
        chat_id=CHAT_ID,
        menu_button=MenuButtonDefault(),
    )

def main():
    if not TOKEN:
        print("ERROR: ALPHA4_TELEGRAM_BOT_TOKEN not set in .env (create a NEW bot via @BotFather; never reuse the Alpha3 token)")
        sys.exit(1)

    app = Application.builder().token(TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("positions", cmd_positions))
    app.add_handler(CommandHandler("trades", cmd_trades))
    app.add_handler(CommandHandler("pnl", cmd_pnl))
    app.add_handler(CommandHandler("equity", cmd_equity))
    app.add_handler(CommandHandler("tradechart", cmd_tradechart))
    app.add_handler(CommandHandler("risk", cmd_risk))
    app.add_handler(CommandHandler("attribution", cmd_attribution))
    app.add_handler(CommandHandler("exposure", cmd_exposure))
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler("live", cmd_live))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("kill", cmd_kill))
    app.add_handler(CommandHandler("panic", cmd_panic))
    app.add_handler(CommandHandler("disarm", cmd_disarm))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_error_handler(error_handler)

    print("="*60)
    print("  TELEGRAM BOT — ALPHA 4 SIM OBSERVER (Nkhekhe Alpha Quant)")
    print("="*60)
    print(f"  Token: {TOKEN[:10]}...{TOKEN[-5:]}")
    print(f"  Chat ID: {CHAT_ID}")
    print(f"  Status: ONLINE")
    print("="*60)
    sys.stdout.flush()

    app.run_polling(
        drop_pending_updates=True,
        poll_interval=2.0,  # restored 2.0 (CPU optimization 2026-09-18): 0.5s caused constant wakeups; live view refreshes every 10s anyway
        timeout=10,
        bootstrap_retries=3,
    )

if __name__ == '__main__':
    main()