"""Shared UI kit for the Alpha 3 Command Center (multipage).

Single source of truth for theme CSS, data fetchers, and render panels.
Imported by frontend.py (Overview home) and every page in pages/.
No set_page_config here — each entry point owns its own config.
"""
import streamlit as st
import requests
import json
import pandas as pd
import plotly.graph_objects as go
import plotly.express as px
import os
from portable_paths import DRY_DATA, MODELS, ROOT  # portable path shim (deploy bundle)
from datetime import datetime

DATA_DIR = str(DRY_DATA)

# --- Configuration ---
# NOTE: numeric IP, not "localhost" — on Windows "localhost" resolves to ::1
# first while uvicorn binds IPv4-only, costing ~2s fallback per request.
API_BASE = os.getenv("DASH_API_BASE", "http://127.0.0.1:8000")
REFRESH_INTERVAL = 300  # seconds (5 minutes)
# Runner constants for display parity (verified 2026-10-17 against
# alpha*_dry_runner.py): every bot runs MAX_OPEN_POSITIONS = 50; the hold
# horizon H is per-bot — alpha4/alpha8 use the 150-bar vertical barrier
# (operator 2026-10-13/15), alpha9 uses 90, the rest resolve at 100.
BOT_MAX_OPEN = 50
HOLD_H_DEFAULT = 100
BOT_HOLD_H = {"alpha4": 150, "alpha8": 150, "alpha9": 90}


def _hold_h(bot=None):
    """Hold horizon in bars for the bot on screen (LEFT column parity)."""
    try:
        b = (bot or current_bot() or "").lower()
    except Exception:
        b = ""
    return BOT_HOLD_H.get(b, HOLD_H_DEFAULT)
STALE_WARN_SEC = 120
STALE_CRIT_SEC = 600

# --- Institutional CSS (Institutional Slate Theme) ---
THEME_CSS = """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap');

    /* Global Base */
    .stApp {
        background-color: #0B0E11;
        color: #EAECEF;
        font-family: 'IBM Plex Sans', sans-serif;
        font-variant-numeric: tabular-nums;
    }

    /* Typography */
    h1, h2, h3 {
        font-family: 'IBM Plex Sans', sans-serif !important;
        font-weight: 600 !important;
        color: #FFFFFF !important;
    }

    /* Institutional Header: Compact and High-Density */
    .inst-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        padding: 0.75rem 1.5rem;
        background-color: #12161C;
        border-bottom: 1px solid #2B3139;
        margin-bottom: 2rem;
        font-family: 'IBM Plex Sans', monospace;
    }

    .header-brand {
        font-weight: 700;
        color: #FFFFFF;
        font-size: 0.9rem;
        letter-spacing: 1px;
    }

    .header-metrics {
        display: flex;
        gap: 2rem;
        font-size: 0.8rem;
    }

    .metric-pair {
        display: flex;
        gap: 0.5rem;
    }

    .metric-label {
        color: #848E9C;
    }

    .metric-value {
        color: #FFFFFF;
        font-weight: 500;
    }

    /* Panel System */
    .inst-panel {
        background-color: #12161C;
        border: 1px solid #2B3139;
        border-radius: 4px;
        padding: 1.5rem;
        margin-bottom: 2rem;
    }

    .panel-title {
        font-size: 0.85rem;
        font-weight: 600;
        color: #848E9C;
        margin-bottom: 1.5rem;
        display: flex;
        align-items: center;
        gap: 0.5rem;
    }

    .panel-title::before {
        content: "";
        display: inline-block;
        width: 4px;
        height: 12px;
        background-color: #F0B90B;
        border-radius: 2px;
    }

    /* Position Table */
    .pos-table-header {
        display: grid;
        grid-template-columns: 1.5fr 1fr 2fr 1fr;
        padding: 0.75rem 0;
        border-bottom: 1px solid #2B3139;
        color: #848E9C;
        font-size: 0.7rem;
        font-family: 'IBM Plex Sans', monospace;
        text-transform: uppercase;
    }

    .pos-table-row {
        display: grid;
        grid-template-columns: 1.5fr 1fr 2fr 1fr;
        padding: 0.75rem 0;
        border-bottom: 1px solid #1E2329;
        font-family: 'IBM Plex Sans', monospace;
        font-size: 0.85rem;
        align-items: center;
        transition: background 0.2s ease;
    }

    .pos-table-row:hover {
        background-color: #1E2329;
    }

    .val-gain { color: #0ECB81; }
    .val-loss { color: #F6465C; }
    .val-accent { color: #F0B90B; }

    /* Command Buttons - Professional */
    .stButton > button {
        background-color: #2B3139 !important;
        color: #EAECEF !important;
        border: 1px solid #474D57 !important;
        border-radius: 4px !important;
        font-family: 'IBM Plex Sans', sans-serif !important;
        font-size: 0.75rem !important;
        font-weight: 500 !important;
        transition: all 0.2s ease;
    }

    .stButton > button:hover {
        background-color: #F0B90B !important;
        border-color: #F0B90B !important;
        color: #FFFFFF !important;
    }

    /* Overrides */
    div[data-testid="stMetricValue"] {
        font-family: 'IBM Plex Sans', monospace !important;
    }

    .stDataFrame {
        border: none !important;
    }

    /* Sidebar Telemetry */
    .stTextArea, .stCodeBlock {
        background-color: #0B0E11 !important;
        border: 1px solid #2B3139 !important;
        border-radius: 4px !important;
        font-family: 'JetBrains Mono', monospace !important;
    }

    /* Hide Streamlit's default page nav — custom terminal rail below owns navigation */
    [data-testid="stSidebarNav"] { display: none !important; }

    /* Terminal left rail */
    .rail-active {
        color: #EAECEF !important;
        border-left: 2px solid #F0B90B !important;
        background-color: #1E2329 !important;
    }

    /* Ticker tape */
    .tape {
        overflow: hidden;
        white-space: nowrap;
        border-top: 1px solid #2B3139;
        border-bottom: 1px solid #2B3139;
        background-color: #12161C;
        padding: 0.35rem 0;
        margin-bottom: 1rem;
        font-family: 'IBM Plex Sans', sans-serif;
        font-size: 0.72rem;
    }
    .tape-inner {
        display: inline-block;
        padding-left: 100%;
        animation: tape-scroll 150s linear infinite;
    }
    @keyframes tape-scroll {
        0% { transform: translateX(0); }
        100% { transform: translateX(-100%); }
    }
    @media (prefers-reduced-motion: reduce) {
        .tape-inner { animation: none; padding-left: 0; }
    }
    .tape-item { display: inline-block; margin-right: 1.6rem; color: #848E9C; }
    .tape-item b { color: #EAECEF; font-weight: 500; }

    /* Hero band */
    .hero-band {
        display: flex;
        justify-content: space-between;
        align-items: flex-end;
        gap: 2rem;
        padding: 1.2rem 1.5rem;
        background-color: #12161C;
        border: 1px solid #2B3139;
        border-left: 3px solid #F0B90B;
        border-radius: 4px;
        margin-bottom: 1rem;
    }
    .hero-label {
        font-size: 0.68rem;
        color: #848E9C;
        letter-spacing: 0.06em;
        margin-bottom: 0.25rem;
    }
    .hero-nav {
        font-size: 2.6rem;
        font-weight: 700;
        line-height: 1;
        color: #EAECEF;
        font-variant-numeric: tabular-nums;
    }
    .hero-side {
        display: flex;
        gap: 2.5rem;
        text-align: right;
    }
    .hero-pnl {
        font-size: 1.3rem;
        font-weight: 600;
        font-variant-numeric: tabular-nums;
    }

    /* Bottom-dock tabs (exchange terminal pattern) */
    .stTabs [data-baseweb="tab-list"] {
        border-bottom: 1px solid #2B3139;
        gap: 0;
    }
    .stTabs [data-baseweb="tab"] {
        font-size: 0.75rem;
        color: #848E9C;
        padding: 0.5rem 1rem;
        border-bottom: 2px solid transparent;
    }
    .stTabs [aria-selected="true"] {
        color: #EAECEF !important;
        border-bottom: 2px solid #F0B90B !important;
    }

    /* Order-entry style kill button */
    .cmd-kill > button {
        background-color: #F6465C !important;
        border-color: #F6465C !important;
        color: #FFFFFF !important;
        font-weight: 600 !important;
    }
    .cmd-kill > button:hover {
        background-color: #F6465C !important;
        border-color: #FFFFFF !important;
    }

    /* Status strip pills */
    .pill {
        display: inline-flex;
        align-items: center;
        gap: 0.4rem;
        padding: 0.3rem 0.7rem;
        border: 1px solid #2B3139;
        border-radius: 4px;
        background-color: #12161C;
        font-family: 'IBM Plex Sans', monospace;
        font-size: 0.7rem;
        margin-right: 0.5rem;
        margin-bottom: 0.5rem;
        color: #848E9C;
    }
    .pill b { color: #EAECEF; font-weight: 500; }
    .dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }
    .dot-ok { background-color: #0ECB81; }
    .dot-warn { background-color: #F0B90B; }
    .dot-bad { background-color: #F6465C; }
    .dot-off { background-color: #4B5563; }

    /* Watchdog banners */
    .banner {
        padding: 0.7rem 1rem;
        border-radius: 4px;
        font-size: 0.8rem;
        margin-bottom: 0.75rem;
        border: 1px solid #2B3139;
        background-color: #12161C;
        color: #EAECEF;
    }
    .banner-amber { border-color: #92400E; background-color: #1C1410; }
    .banner-red { border-color: #7F1D1D; background-color: #1C1010; }
    .banner b { font-weight: 600; }

    /* Funnel stages */
    .funnel-row {
        display: grid;
        grid-template-columns: 160px 1fr 70px;
        align-items: center;
        gap: 0.75rem;
        padding: 0.3rem 0;
        font-family: 'IBM Plex Sans', monospace;
        font-size: 0.75rem;
        color: #848E9C;
    }
    .funnel-track {
        background-color: #1E2329;
        border-radius: 2px;
        height: 14px;
        position: relative;
    }
    .funnel-fill {
        background-color: #F0B90B;
        border-radius: 2px;
        height: 14px;
    }
    .funnel-fill-dim { background-color: #474D57; }
    .funnel-val { text-align: right; color: #EAECEF; }

    /* Extended position table (8 columns) */
    .pos-table-header {
        grid-template-columns: 1.3fr 0.7fr 1.1fr 0.8fr 0.6fr 0.7fr 0.8fr 0.8fr;
    }
    .pos-table-row {
        grid-template-columns: 1.3fr 0.7fr 1.1fr 0.8fr 0.6fr 0.7fr 0.8fr 0.8fr;
    }
    </style>
"""


def apply_theme():
    st.markdown(THEME_CSS, unsafe_allow_html=True)


def slate_fig(fig, title=""):
    """One shared plotly finish: transparent, mono, gridless."""
    fig.update_layout(
        paper_bgcolor='rgba(0,0,0,0)',
        plot_bgcolor='rgba(0,0,0,0)',
        font_color="#848E9C",
        font_family='IBM Plex Sans',
        title=title,
        xaxis=dict(showgrid=False),
        yaxis=dict(showgrid=False),
    )
    return fig


# --- Data Fetching ---

# Active fleet only (operator directives 2026-10-05 / 2026-10-06: alpha2,
# alpha3 and alpha4 re-enabled). Disabled bots are omitted entirely so they
# cannot be selected or shown on the board.
BOTS = {"alpha1": "Alpha 1", "alpha2": "Alpha 2", "alpha3": "Alpha 3", "alpha4": "Alpha 4", "alpha5": "Alpha 5", "alpha6": "Alpha 6", "alpha7": "Alpha 7", "alpha8": "Alpha 8", "alpha9": "Alpha 9", "alphax": "Alpha X", "alpha_edge": "Alpha Edge", "alpha_dir15": "Alpha DIR15 (paper)", "alpha_long96": "Alpha LONG96 (paper)", "alpha_dip48": "Alpha DIP48 (paper)"}
DEFAULT_BOT = os.getenv("DASH_BOT", "alpha5").lower()
if DEFAULT_BOT not in BOTS:
    DEFAULT_BOT = "alpha5"

SNAP_KEYS = ("snap_pulse", "snap_tables", "snap_charts", "ops_snap",
             "risk_snap", "model_snap", "perf_snap", "flow_snap",
             "perf", "ops_snap")


def snap_key(base):
    """Per-bot snapshot key — cached data can never leak across bots."""
    return f"{base}__{current_bot()}"


def get_snap(base, ttl, builder, force=False):
    """TTL snapshot: refetch when forced, missing, or older than ttl sec.

    Fixes the auto-refresh no-op: fragment timers now actually refresh
    data instead of re-rendering frozen snaps.
    """
    import time as _time
    sk = snap_key(base)
    now = _time.time()
    snap = st.session_state.get(sk)
    if force or not isinstance(snap, dict) or now - snap.get("_at", 0) > ttl:
        snap = builder()
        if isinstance(snap, dict):
            snap["_at"] = now
            st.session_state[sk] = snap
    return snap


def current_bot():
    """Selected bot id (unified Phase 2). Falls back to instance default."""
    try:
        b = st.session_state.get("bot", DEFAULT_BOT)
    except Exception:
        return DEFAULT_BOT
    return b if b in BOTS else DEFAULT_BOT


def clear_bot_snaps():
    """Drop all cached snapshots so the newly selected bot refetches."""
    for k in list(st.session_state.keys()):
        if "__" in k or k.startswith("snap_") or k in SNAP_KEYS:
            try:
                del st.session_state[k]
            except Exception:
                pass


def render_bot_switcher():
    """Sidebar bot picker. Pending programmatic jumps are consumed here,
    BEFORE the widget is instantiated (post-instantiation widget writes
    raise StreamlitWidgetAlreadyInstantiatedError)."""
    pending = st.session_state.pop("pending_bot", None)
    if pending in BOTS:
        st.session_state["bot"] = pending
        try:
            st.session_state["bot_select"] = pending
        except Exception:
            pass
        clear_bot_snaps()
    sel = st.sidebar.selectbox("Bot", list(BOTS),
                               format_func=BOTS.get,
                               index=list(BOTS).index(current_bot())
                               if st.session_state.get("bot_select") not in BOTS else list(BOTS).index(st.session_state.get("bot_select")),
                               key="bot_select")
    if sel != current_bot():
        st.session_state["bot"] = sel
        clear_bot_snaps()
        try:
            st.rerun(scope="app")
        except TypeError:
            st.rerun()
    return sel


def jump_to_bot(bot, page="pages/0_Bot_Overview.py"):
    """Fleet Open-button jump. Arms BOTH navigation and bot selection;
    switch_page() silently fails inside a fragment, so the page top-level
    (outside any fragment) performs the actual switch, and the switcher
    above consumes pending_bot before widget instantiation."""
    if bot in BOTS:
        st.session_state["pending_bot"] = bot
        st.session_state["bot"] = bot
        clear_bot_snaps()
    st.session_state["nav_target"] = page
    try:
        st.rerun(scope="app")
    except TypeError:
        st.rerun()


def consume_nav_target():
    """Top-level (never inside a fragment): perform armed navigation."""
    target = st.session_state.pop("nav_target", None)
    if target:
        st.switch_page(target)


def fetch_state(bot=None):
    try:
        r = requests.get(f"{API_BASE}/state", params={"bot": bot or current_bot()}, timeout=2)
        return r.json() if r.status_code == 200 else None
    except:
        return None

def fetch_history(bot=None):
    try:
        r = requests.get(f"{API_BASE}/history", params={"bot": bot or current_bot()}, timeout=5)
        return r.json() if r.status_code == 200 else None
    except:
        return None

def fetch_live_session(bot=None):
    """LIVE session stats for overlay bots (alpha4 Bybit mirror); None otherwise."""
    try:
        ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
        r = requests.get(f"{API_BASE}/live_session",
                         params={"bot": bot or current_bot(), "t": ts}, timeout=6)
        return r.json() if r.status_code == 200 else None
    except:
        return None

def send_command(action, params=None, bot=None):
    try:
        r = requests.post(f"{API_BASE}/command?bot={bot or current_bot()}", json={"action": action, "params": params}, timeout=2)
        return r.status_code == 200
    except:
        return False

def set_autonomy(enabled, scopes):
    try:
        r = requests.post(f"{API_BASE}/omega/autonomy",
                          json={"enabled": enabled, "scopes": scopes},
                          timeout=8)
        return r.json() if r.status_code == 200 else {"error": r.status_code}
    except Exception as e:
        return {"error": str(e)[:200]}

def remove_blacklist(bot, symbol):
    try:
        r = requests.post(f"{API_BASE}/omega/blacklist/remove",
                          json={"bot": bot, "symbol": symbol}, timeout=8)
        return r.json() if r.status_code == 200 else {"error": r.status_code}
    except Exception as e:
        return {"error": str(e)[:200]}

def fetch_logs(lines=100, bot=None):
    try:
        # Added timestamp to bypass potential caching
        ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
        r = requests.get(f"{API_BASE}/logs", params={"lines": lines, "t": ts, "bot": bot or current_bot()}, timeout=2)
        return r.json().get("logs", []) if r.status_code == 200 else []
    except:
        return []

def _fetch_json(path, params=None, timeout=8, bot=None):
    try:
        if params is None:
            params = {}
        params = dict(params)
        params["t"] = datetime.now().strftime("%Y%m%d%H%M%S%f")
        params["bot"] = bot or current_bot()
        r = requests.get(f"{API_BASE}{path}", params=params, timeout=timeout)
        return r.json() if r.status_code == 200 else None
    except:
        return None

def fetch_fleet():
    # /fleet rebuilds every bot's NAV curve server-side: measured 7-10 s at 13
    # bots. The old 15 s budget tripped under concurrent load (auto-refreshing
    # fragments + detail pages) and rendered "backend offline" while the API was
    # perfectly healthy. The fragment re-runs every 30 s, so one generous attempt
    # is better than a retry that blocks the page twice as long.
    return _fetch_json("/fleet", timeout=60)


def fetch_bybit_account():
    return _fetch_json("/bybit_account", timeout=8)


def fetch_daily(n=7, bot=None):
    return _fetch_json("/daily", params={"n": n}, timeout=8, bot=bot)


def fetch_entries(pair=None, bot=None):
    p = {"pair": pair} if pair else {}
    return _fetch_json("/entries", params=p, timeout=8, bot=bot)


def fetch_exits(pair=None, bot=None):
    p = {"pair": pair} if pair else {}
    return _fetch_json("/exits", params=p, timeout=8, bot=bot)


def fetch_balance(bot=None):
    return _fetch_json("/balance", timeout=5, bot=bot)


def fetch_universe(bot=None):
    return _fetch_json("/universe", timeout=8, bot=bot)


SETTINGS_FILE = os.path.join(DATA_DIR, "dashboard_settings.json")
DEFAULT_SETTINGS = {
    "timezone": "UTC",
    "up_color": "#0ECB81",
    "down_color": "#F6465C",
    "fleet_subset": ["alpha1", "alpha2", "alpha3", "alpha4", "alpha5",
                    "alpha7", "alpha9", "alpha_edge"],
    "notifications": {"fills": True, "halts": True, "errors": True},
}


def load_settings():
    try:
        with open(SETTINGS_FILE, "r") as f:
            s = json.load(f)
        out = dict(DEFAULT_SETTINGS)
        out.update(s if isinstance(s, dict) else {})
        return out
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(s):
    try:
        with open(SETTINGS_FILE, "w") as f:
            json.dump(s, f, indent=1)
        return True
    except Exception:
        return False


def fetch_pair_candles(pair="BTCUSDT", n=120, bot=None):
    return _fetch_json("/pair_candles", params={"pair": pair, "n": n},
                       timeout=10, bot=bot)


def fetch_risk():
    return _fetch_json("/risk", timeout=5)

def fetch_funnel():
    return _fetch_json("/funnel", timeout=8)

def fetch_model():
    return _fetch_json("/model", timeout=8)

def fetch_candidate():
    return _fetch_json("/model_candidate", timeout=8)

def promote_model():
    try:
        r = requests.post(f"{API_BASE}/model/promote", timeout=30)
        return r.json() if r.status_code in (200, 409) else {
            "status": "error", "detail": f"backend {r.status_code}"}
    except Exception as e:
        return {"status": "error", "detail": str(e)[:200]}

def fetch_system():
    return _fetch_json("/system", timeout=8)

def fetch_omega():
    return _fetch_json("/omega", timeout=10)

def fetch_alerts():
    return _fetch_json("/alerts", timeout=10)

def fetch_fleet_health():
    return _fetch_json("/fleet_health", timeout=15)

def fetch_reconciliation():
    return _fetch_json("/reconciliation", timeout=15)

def fetch_events(n=30):
    return _fetch_json("/events", params={"n": n}, timeout=10)

def fetch_decisions(lines=2000, bot=None):
    return _fetch_json("/decisions", params={"lines": lines}, timeout=10, bot=bot)

def fetch_integrity():
    return _fetch_json("/integrity", timeout=15)

def fetch_attribution(lines=2000):
    return _fetch_json("/attribution", params={"lines": lines}, timeout=20)

def fetch_research():
    return _fetch_json("/research", timeout=20)

def fetch_metrics_text():
    try:
        r = requests.get(f"{API_BASE}/metrics", timeout=8)
        return r.text if r.status_code == 200 else ""
    except:
        return ""

def fetch_botlogs(lines=30, bot=None):
    try:
        ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
        r = requests.get(f"{API_BASE}/botlogs", params={"lines": lines, "t": ts, "bot": bot or current_bot()}, timeout=5)
        d = r.json() if r.status_code == 200 else None
        return d or {"logs": [], "log_age_sec": None}
    except:
        return {"logs": [], "log_age_sec": None}

def fetch_analytics():
    return _fetch_json("/analytics", timeout=15)

def fetch_performance(freq="1H"):
    return _fetch_json("/performance", params={"freq": freq}, timeout=15)

def fetch_benchmark():
    return _fetch_json("/benchmark", timeout=10)

def fetch_ticker():
    return _fetch_json("/ticker", timeout=8)

def fetch_klines(symbol="BTCUSDT", n=120):
    return _fetch_json("/klines", params={"symbol": symbol, "n": n}, timeout=8)

def fetch_klines_many(symbols, n=60):
    """Parallel candle tails for position sparklines. Returns {sym: klines}."""
    jobs = {s: (lambda s=s: fetch_klines(s, n)) for s in (symbols or [])[:8]}
    out = _fetch_parallel(jobs)
    return {s: (out.get(s) or {}).get("klines") or [] for s in jobs}

def fetch_regime_gate():
    return _fetch_json("/regime_gate", timeout=8)


def fetch_regime_gate_a4a8():
    return _fetch_json("/regime_gate_a4a8", timeout=8)


def fetch_btc_regime():
    return _fetch_json("/btc_regime", timeout=8)


# --- Shadow regime gate (forward validation, read-only) ---

_GATE_CSS = """
<style>
.gate-hero{display:flex;align-items:baseline;gap:1.1rem;flex-wrap:wrap;}
.gate-chip{display:inline-block;border-radius:4px;padding:3px 14px;font-size:1rem;
 font-weight:700;letter-spacing:0.5px;}
.gate-chip.veto{background:#F6465C22;color:#F6465C;border:1px solid #F6465C55;}
.gate-chip.keep{background:#0ECB8122;color:#0ECB81;border:1px solid #0ECB8155;}
.gate-big{font-size:1.5rem;font-weight:700;color:#FFFFFF;}
.gate-sub{font-size:0.78rem;color:#848E9C;line-height:1.5;}
.gate-cards{display:flex;gap:1rem;flex-wrap:wrap;margin-top:0.25rem;}
.gate-card{flex:1;min-width:250px;background:#12161C;border:1px solid #2B3139;
 border-radius:4px;padding:0.9rem 1.1rem;}
.gate-card.keep{border-top:3px solid #0ECB81;}
.gate-card.veto{border-top:3px solid #F6465C;}
.gate-card .gc-title{font-size:0.72rem;font-weight:600;color:#848E9C;
 letter-spacing:0.5px;margin-bottom:0.35rem;}
.gate-card .gc-num{font-size:1.3rem;font-weight:700;color:#FFFFFF;}
.gate-card .gc-detail{font-size:0.75rem;color:#848E9C;margin-top:0.3rem;line-height:1.5;}
.gate-ribbon{display:flex;gap:2px;height:12px;margin-top:0.4rem;}
.gate-tick{flex:1;border-radius:2px;min-width:1px;}
.gate-tick.k{background:#0ECB8177;}
.gate-tick.v{background:#F6465C77;}
.crit{display:flex;justify-content:space-between;align-items:baseline;gap:1rem;
 padding:6px 0;border-bottom:1px solid #1E2329;font-size:0.85rem;}
.crit:last-child{border-bottom:none;}
.crit .cn{color:#EAECEF;}
.crit .cd{color:#848E9C;font-size:0.74rem;}
.c-chip{display:inline-block;border-radius:4px;padding:1px 8px;font-size:0.72rem;
 font-weight:600;white-space:nowrap;}
.c-chip.ok{background:#0ECB8122;color:#0ECB81;border:1px solid #0ECB8155;}
.c-chip.x{background:#F6465C22;color:#F6465C;border:1px solid #F6465C55;}
.c-chip.pend{background:#F0B90B22;color:#F0B90B;border:1px solid #F0B90B55;}
</style>
"""


def _gate_share_txt(x):
    return f"{100.0 * x:.1f}%" if isinstance(x, (int, float)) else "n/a"


def _gate_age_txt(sec):
    if not isinstance(sec, (int, float)):
        return "age unknown"
    if sec < 90:
        return f"rebuilt {sec:.0f}s ago"
    if sec < 5400:
        return f"rebuilt {sec / 60:.0f}m ago"
    return f"rebuilt {sec / 3600:.1f}h ago - STALE"


def _render_gate_panel(rg, *, brand_sub, scope_word, since_txt, rebuild_cmd, no_data_hint):
    """Shared shadow-gate renderer (fleet body; reused by the a4/a8 scope).
    Read-only rendering of shadow_gate_* artifacts; shadow means no runner
    behavior is ever changed by this data."""
    st.markdown('<div class="inst-header"><div class="header-brand">SHADOW REGIME GATE</div>'
                '<div class="header-metrics"><span class="metric-pair">'
                f'<span class="metric-label">{brand_sub}</span>'
                '</span></div></div>', unsafe_allow_html=True)
    if rg.get("status") != "OK":
        st.info(no_data_hint)
        st.code(rebuild_cmd, language="powershell")
        st.caption("Read-only harness: recomputes the trailing 2h TP-share and what "
                   "the gate would have vetoed. No runner behavior changes.")
        return
    st.markdown(_GATE_CSS, unsafe_allow_html=True)
    cur = rg.get("current") or {}
    params = rg.get("params") or {}
    cohorts = rg.get("cohorts") or {}
    keep = cohorts.get("KEEP") or {}
    veto = cohorts.get("VETO") or {}
    thr = float(params.get("thr") or 0.4286)
    state = (cur.get("state") or "?").upper()
    share = cur.get("share")
    flips = rg.get("flips") or {}
    n_era = int(rg.get("era_closes") or 0)
    min_test = int(rg.get("min_test") or 100)
    age = ((rg.get("files") or {}).get("state") or {}).get("age_sec")
    chip_cls = "veto" if state == "VETO" else "keep"
    chip_txt = "✕ VETO" if state == "VETO" else ("✓ KEEP" if state == "KEEP" else f"? {state}")
    if isinstance(share, (int, float)):
        dist = abs(share - thr) * 100
        dist_txt = f"{dist:.1f} pp {'below' if share < thr else 'above'} breakeven"
    else:
        dist_txt = "window warming up"

    # ---- hero: the one thing that matters ----
    st.markdown('<div class="inst-panel"><div class="panel-title">Gate now</div>',
                unsafe_allow_html=True)
    st.markdown(
        '<div class="gate-hero">'
        f'<span class="gate-chip {chip_cls}">{chip_txt}</span>'
        f'<span class="gate-big">{_gate_share_txt(share)}</span>'
        f'<span class="gate-sub">trailing {params.get("w_h", 2)}h {scope_word} TP-share<br>'
        f'threshold {_gate_share_txt(thr)} · {dist_txt}</span>'
        f'<span class="gate-sub">window: {cur.get("tp", 0)} TP · {cur.get("sl", 0)} SL<br>'
        f'{_gate_age_txt(age)}</span>'
        '</div>', unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

    # ---- trailing share vs breakeven ----
    series = rg.get("series") or []
    if series:
        df = pd.DataFrame(series)
        df["t"] = pd.to_datetime(df["t"], errors="coerce", utc=True)
        df = df.dropna(subset=["t"])
        dfl = df.dropna(subset=["share"]).copy()
        if not dfl.empty:
            dfl["share_pct"] = dfl["share"] * 100.0
            st.markdown('<div class="inst-panel"><div class="panel-title">'
                        'Trailing share vs breakeven</div>', unsafe_allow_html=True)
            fig = go.Figure()
            fig.add_trace(go.Scatter(x=dfl["t"], y=dfl["share_pct"], mode="lines",
                                     line=dict(color="#848E9C", width=1), name="share",
                                     hovertemplate="%{y:.1f}%<extra></extra>"))
            _k = dfl[dfl["state"] == "KEEP"]
            _v = dfl[dfl["state"] == "VETO"]
            fig.add_trace(go.Scatter(x=_k["t"], y=_k["share_pct"], mode="markers",
                                     marker=dict(color="#0ECB81", size=4), name="KEEP",
                                     hovertemplate="%{y:.1f}%<extra>KEEP</extra>"))
            fig.add_trace(go.Scatter(x=_v["t"], y=_v["share_pct"], mode="markers",
                                     marker=dict(color="#F6465C", size=4), name="VETO",
                                     hovertemplate="%{y:.1f}%<extra>VETO</extra>"))
            fig.add_hline(y=thr * 100.0,
                          line=dict(color="#F0B90B", width=1.5, dash="dash"),
                          annotation_text=f"breakeven {thr * 100:.1f}%",
                          annotation_position="top left",
                          annotation_font=dict(color="#F0B90B", size=11))
            _now_t = pd.to_datetime(rg.get("updated_at"), errors="coerce", utc=True)
            if pd.isna(_now_t):
                _now_t = df["t"].max()
            if isinstance(share, (int, float)):
                fig.add_trace(go.Scatter(x=[_now_t], y=[share * 100.0], mode="markers",
                                         marker=dict(color="#FFFFFF", size=9,
                                                     symbol="diamond"),
                                         name="now",
                                         hovertemplate="now %{y:.1f}%<extra></extra>"))
            slate_fig(fig)
            fig.update_layout(height=260, margin=dict(l=10, r=60, t=10, b=10),
                              yaxis=dict(side="right", showgrid=True, gridcolor="#1E2329",
                                         title="TP-share %"),
                              xaxis=dict(title=""),
                              hovermode="x unified", showlegend=False)
            st.plotly_chart(fig, width="stretch",
                            config={"displayModeBar": False})
            st.caption(f"grey line = trailing 2h {scope_word} TP-share at each era close · "
                       "dots coloured by the gate state then · white diamond = now")
            st.markdown('</div>', unsafe_allow_html=True)

    # ---- verdict path: progress, flips, ribbon, criteria ----
    st.markdown('<div class="inst-panel"><div class="panel-title">Verdict path</div>',
                unsafe_allow_html=True)
    st.progress(max(0.0, min(1.0, n_era / float(min_test))))
    verdict = str(rg.get("verdict") or "PENDING")
    if verdict.startswith("PASS"):
        v_col = "#0ECB81"
    elif verdict.startswith("FAIL"):
        v_col = "#F6465C"
    else:
        v_col = "#F0B90B"
    st.markdown(
        f'<div class="gate-sub">verdict <span style="color:{v_col};font-weight:700;">'
        f'{verdict}</span> · flips: KEEP→VETO {flips.get("green_to_red", 0)} · '
        f'VETO→KEEP {flips.get("red_to_green", 0)} · era closes {n_era}/{min_test}</div>',
        unsafe_allow_html=True)
    ticks = "".join(
        f'<div class="gate-tick {"k" if (r.get("state") or "").upper() == "KEEP" else "v"}"></div>'
        for r in series[-400:])
    if ticks:
        st.markdown(f'<div class="gate-ribbon">{ticks}</div>', unsafe_allow_html=True)
        st.caption("each tick = one era close, coloured by the gate state at its close · "
                   "right edge = latest")
    crit = rg.get("criteria") or {}

    def _chip(v):
        if v is None:
            return '<span class="c-chip pend">pending</span>'
        return ('<span class="c-chip ok">OK</span>' if v
                else '<span class="c-chip x">X</span>')

    _p3 = None
    if crit:
        _p3 = bool(crit.get("P3_keep_share_ge_thr") and crit.get("P3_keep_net_nonneg"))
    crit_rows = [
        ("P1 vetoed cohort share below breakeven",
         f"now {_gate_share_txt(veto.get('share'))} vs {_gate_share_txt(thr)}",
         crit.get("P1_veto_share_below_thr")),
        ("P2 vetoed cohort net negative",
         f"now ${float(veto.get('pnl') or 0):+,.2f}",
         crit.get("P2_veto_net_negative")),
        ("P3 kept cohort ≥ breakeven and ≥ $0",
         f"share {_gate_share_txt(keep.get('share'))} · net ${float(keep.get('pnl') or 0):+,.2f}",
         _p3),
        ("P4 survived one regime flip",
         f"KEEP→VETO {flips.get('green_to_red', 0)} · VETO→KEEP {flips.get('red_to_green', 0)}",
         crit.get("flip_survival")),
    ]
    for name, now_txt, stv in crit_rows:
        st.markdown(f'<div class="crit"><span class="cn">{name} '
                    f'<span class="cd">· {now_txt}</span></span>{_chip(stv)}</div>',
                    unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

    # ---- cohorts ----
    st.markdown('<div class="inst-panel"><div class="panel-title">'
                f'Cohorts since {since_txt}</div>', unsafe_allow_html=True)

    def _card(kind, title, c):
        n = int(c.get("n") or 0)
        pnl = float(c.get("pnl") or 0)
        pcol = "#0ECB81" if pnl >= 0 else "#F6465C"
        avg = (pnl / n) if n else 0.0
        return ('<div class="gate-card ' + kind + '">'
                f'<div class="gc-title">{title}</div>'
                f'<div class="gc-num">{n} closes · '
                f'<span style="color:{pcol}">${pnl:+,.2f}</span></div>'
                f'<div class="gc-detail">TP-share {_gate_share_txt(c.get("share"))} '
                f'({c.get("tp", 0)}/{c.get("sl", 0)}) · timeouts {c.get("timeouts", 0)} · '
                f'avg ${avg:+,.3f}/trade</div></div>')

    st.markdown('<div class="gate-cards">'
                + _card("keep", "✓ KEEP - the gate would have taken these", keep)
                + _card("veto", "✕ VETO - the gate would have skipped these", veto)
                + '</div>', unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

    # ---- per-bot breakdown + footer ----
    per_bot = rg.get("per_bot") or {}
    if per_bot:
        with st.expander("Per-bot breakdown (era closes)"):
            rows = []
            for b, v in per_bot.items():
                rows.append({
                    "Bot": b,
                    "Veto closes": v.get("veto_n", 0),
                    "Veto PnL $": round(float(v.get("veto_pnl") or 0), 2),
                    "Keep closes": v.get("keep_n", 0),
                    "Keep PnL $": round(float(v.get("keep_pnl") or 0), 2),
                })
            dfb = pd.DataFrame(rows).sort_values("Veto PnL $")
            st.dataframe(dfb, width="stretch", hide_index=True)
    st.caption(f"era {str(rg.get('era'))[:19]} · window {params.get('w_h', 2)}h · "
               f"threshold {_gate_share_txt(thr)} · min {params.get('min_res', 8)} resolutions "
               f"· {_gate_age_txt(age)} · shadow only - no runner behavior change · "
               f"rebuild: {rebuild_cmd}")


def render_regime_gate():
    """Regime Gate page entry. Operator directive 2026-10-18: the alpha4/alpha8
    scoped variant leads; the closed fleet-wide program stays below as a
    read-only record (FAIL at both pre-registered checkpoints)."""
    rg48 = fetch_regime_gate_a4a8() or {}
    _render_gate_panel(
        rg48,
        brand_sub="alpha4 + alpha8 scope · forward validation - read-only",
        scope_word="α4+α8",
        since_txt="epoch",
        rebuild_cmd=r".venv\Scripts\python.exe scripts\shadow_regime_gate_a4a8.py",
        no_data_hint="The alpha4/alpha8-scoped gate has no data yet. Rebuild it first:")
    with st.expander("Fleet-wide program (closed 2026-10-18 — FAIL at both checkpoints; "
                     "kept as a read-only record)"):
        rgf = fetch_regime_gate() or {}
        _render_gate_panel(
            rgf,
            brand_sub="fleet scope · closed 2026-10-18 (2/2 checkpoints FAIL) - read-only record",
            scope_word="fleet",
            since_txt="era start",
            rebuild_cmd=r".venv\Scripts\python.exe scripts\shadow_regime_gate.py",
            no_data_hint="The fleet shadow gate has no data. Rebuild it first:")


# --- BTC regime observer (alpha4/alpha8 forward observation, read-only) ---

_BTCR_CSS = """
<style>
.btr-chip{display:inline-block;border-radius:4px;padding:2px 10px;font-size:0.78rem;
 font-weight:700;letter-spacing:0.4px;}
.btr-chip.down{background:#0ECB8122;color:#0ECB81;border:1px solid #0ECB8155;}
.btr-chip.up{background:#F6465C22;color:#F6465C;border:1px solid #F6465C55;}
.btr-big{font-size:1.6rem;font-weight:700;color:#FFFFFF;font-variant-numeric:tabular-nums;}
.btr-sub{font-size:0.78rem;color:#848E9C;line-height:1.55;}
.btr-band{position:relative;display:flex;height:22px;border-radius:4px;overflow:hidden;
 margin-top:0.7rem;border:1px solid #2B3139;}
.btr-seg{height:100%;}
.btr-thr{position:absolute;top:-4px;bottom:-4px;width:2px;background:#F0B90B;}
.btr-marker{position:absolute;top:-6px;bottom:-6px;width:2px;background:#FFFFFF;}
.btr-scale{display:flex;justify-content:space-between;color:#848E9C;font-size:0.68rem;
 margin-top:0.3rem;position:relative;height:14px;}
.btr-scale .mid{position:absolute;left:46%;transform:translateX(-50%);color:#F0B90B;}
.btr-cards{display:flex;gap:1rem;flex-wrap:wrap;}
.btr-card{flex:1;min-width:300px;background:#12161C;border:1px solid #2B3139;
 border-radius:4px;padding:0.9rem 1.1rem;}
.btr-card.a4{border-top:3px solid #F0B90B;}
.btr-card.a8{border-top:3px solid #4C9AFF;}
.btr-card .bc-head{display:flex;justify-content:space-between;align-items:center;
 gap:0.6rem;margin-bottom:0.4rem;}
.btr-card .bc-title{font-size:0.78rem;font-weight:700;color:#EAECEF;letter-spacing:0.5px;}
.btr-row{display:flex;justify-content:space-between;gap:0.8rem;font-size:0.8rem;
 padding:5px 0;border-bottom:1px solid #1E2329;}
.btr-row:last-child{border-bottom:none;}
.btr-row .lk{color:#848E9C;}
.btr-row .v{color:#EAECEF;font-variant-numeric:tabular-nums;text-align:right;}
.btr-prog{background:#1E2329;border-radius:3px;height:6px;margin:0.5rem 0 0.3rem;
 overflow:hidden;}
.btr-prog .fill{height:100%;border-radius:3px;}
.crit{display:flex;justify-content:space-between;align-items:baseline;gap:1rem;
 padding:6px 0;border-bottom:1px solid #1E2329;font-size:0.82rem;}
.crit:last-child{border-bottom:none;}
.crit .cn{color:#EAECEF;}
.crit .cd{color:#848E9C;font-size:0.72rem;}
.c-chip{display:inline-block;border-radius:4px;padding:1px 8px;font-size:0.72rem;
 font-weight:600;white-space:nowrap;}
.c-chip.ok{background:#0ECB8122;color:#0ECB81;border:1px solid #0ECB8155;}
.c-chip.x{background:#F6465C22;color:#F6465C;border:1px solid #F6465C55;}
.c-chip.pend{background:#F0B90B22;color:#F0B90B;border:1px solid #F0B90B55;}
</style>
"""

_BTR_COLORS = {"alpha4": "#F0B90B", "alpha8": "#4C9AFF"}


def _btr_num(x, fmt="{:+.2f}", dash="n/a", suffix=""):
    try:
        return fmt.format(float(x)) + suffix
    except Exception:
        return dash


def _btr_verdict_chip(v):
    v = str(v or "PENDING").upper()
    cls = {"SUPPORTED": "ok", "NOT SUPPORTED": "x"}.get(v, "pend")
    return f'<span class="c-chip {cls}">{v}</span>'


def _btr_crit_row(name, detail, val_txt, flag):
    chip = ('<span class="c-chip ok">met</span>' if flag is True else
            '<span class="c-chip x">fail</span>' if flag is False else
            '<span class="c-chip pend">pending</span>')
    return (f'<div class="crit"><span><span class="cn">{name}</span><br>'
            f'<span class="cd">{detail}</span></span>'
            f'<span style="white-space:nowrap">{val_txt}&nbsp; {chip}</span></div>')


def render_btc_regime():
    """BTC regime observer (alpha4/alpha8): observation-only classification of
    exact ledger entries by the true trailing-24h BTC return at entry.
    Read-only rendering of dry_data/btc_regime_* artifacts; never touches
    runners, gates, orders or sizing."""
    rep = fetch_btc_regime() or {}
    st.markdown('<div class="inst-header"><div class="header-brand">BTC REGIME OBSERVER</div>'
                '<div class="header-metrics"><span class="metric-pair">'
                '<span class="metric-label">alpha4 &amp; alpha8 · observation only — no trading impact</span>'
                '</span></div></div>', unsafe_allow_html=True)
    if rep.get("status") != "OK":
        st.info("The BTC regime observer has no data yet. Build it first:")
        st.code(r".venv\Scripts\python.exe scripts\btc_regime_observer.py",
                language="powershell")
        st.caption("Read-only: classifies every alpha4/alpha8 entry by BTC 24h at entry. "
                   "No runner behavior change — automation only after a proven verdict.")
        return
    st.markdown(_BTCR_CSS, unsafe_allow_html=True)

    live = rep.get("live") or {}
    tape = rep.get("tape") or {}
    bots = rep.get("bots") or {}
    params = rep.get("params") or {}
    thr = float(params.get("threshold_pct") or -0.2)
    x_now = live.get("btc24h_pct")
    reg = str(live.get("regime") or "?").lower()
    chip_cls = "down" if reg == "down" else "up"
    chip_txt = ("BTC down 24h — gate-favorable"
                if reg == "down" else
                "BTC up 24h — gate-unfavorable" if reg == "up" else "tape warming up")
    tape_age = tape.get("last_bar_age_sec")

    # ---- hero: live regime band ----
    st.markdown('<div class="inst-panel"><div class="panel-title">BTC now</div>',
                unsafe_allow_html=True)
    segs = [(-2.5, -1.5), (-1.5, -0.5), (-0.5, thr), (thr, 0.0),
            (0.0, 0.5), (0.5, 1.5), (1.5, 2.5)]
    seg_html = "".join(
        f'<div class="btr-seg" style="flex:{hi - lo:.2f};background:'
        + ('#0ECB8126' if hi <= thr + 1e-9 else '#F6465C26') + ';"></div>'
        for lo, hi in segs)
    if isinstance(x_now, (int, float)):
        pos = max(1.0, min(99.0, (float(x_now) + 2.5) / 5.0 * 100.0))
        marker = f'<div class="btr-marker" style="left:{pos:.1f}%;"></div>'
        big = f"{float(x_now):+.2f}%"
    else:
        marker = ""
        big = "n/a"
    thr_pos = (thr + 2.5) / 5.0 * 100.0
    band = (f'<div class="btr-band">{seg_html}'
            f'<div class="btr-thr" style="left:{thr_pos:.1f}%;"></div>{marker}</div>'
            f'<div class="btr-scale"><span>-2.5%</span>'
            f'<span class="mid">gate threshold {thr:+.2f}%</span><span>+2.5%</span></div>')
    st.markdown(
        '<div style="display:flex;align-items:baseline;gap:1rem;flex-wrap:wrap;">'
        f'<span class="btr-chip {chip_cls}">{chip_txt}</span>'
        f'<span class="btr-big">{big}</span>'
        f'<span class="btr-sub">trailing 24h BTC · 1m closes<br>'
        f'flips since epoch: {live.get("flips_since_epoch", 0)} · '
        f'epoch {str(rep.get("epoch_utc") or "")[:16]}Z</span>'
        f'<span class="btr-sub">tape {tape.get("bars", 0):,} bars · '
        f'last {str(tape.get("last_bar_utc") or "n/a")}<br>'
        f'{_gate_age_txt(tape_age)} · {tape.get("source", "n/a")}</span>'
        '</div>' + band, unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)
    if tape.get("stale"):
        st.warning("BTC tape is stale — classification pauses until Binance spot is "
                   "reachable again. The cached tape is still served.")

    # ---- evidence path (pre-registered criteria) ----
    st.markdown('<div class="inst-panel"><div class="panel-title">'
                'Forward evidence — pre-registered criteria (observation only)</div>',
                unsafe_allow_html=True)
    cards = []
    for bot in ("alpha4", "alpha8"):
        b = bots.get(bot) or {}
        ev = b.get("evidence") or {}
        gate = b.get("gate_live") or {}
        n_dn, n_up = int(ev.get("n_down") or 0), int(ev.get("n_up") or 0)
        min_n = int(ev.get("min_n") or 0)
        verdict = str(ev.get("verdict") or "PENDING").upper()
        gate_txt = ("ungated stream (gate off 2026-10-18)" if gate.get("disabled")
                    else "BTC-gated (live)" if gate.get("armed_gate") else "ungated stream")
        prog = max(0.0, min(100.0, 100.0 * min_n / 200.0))
        fill = ("#0ECB81" if verdict == "SUPPORTED" else
                "#F6465C" if verdict == "NOT SUPPORTED" else "#F0B90B")
        dw, dm = ev.get("diff_wr_pp"), ev.get("diff_mean_pp")
        if isinstance(dw, (int, float)) and isinstance(dm, (int, float)):
            d_col = ("#0ECB81" if (dw > 0 and dm > 0) else
                     "#F6465C" if (dw < 0 and dm < 0) else "#F0B90B")
            delta_html = (f'<span style="color:{d_col};">DOWN − UP so far: '
                          f'WR {dw:+.1f}pp · avg {dm:+.3f}pp/trade</span>')
        else:
            delta_html = ('<span style="color:#848E9C;">DOWN − UP so far: pending '
                          '(needs ≥10 per cohort)</span>')
        ci = ("n/a" if ev.get("ci_lo_pp") is None else
              f"[{ev['ci_lo_pp']:+.2f}, {ev['ci_hi_pp']:+.2f}]pp")
        mds = ev.get("max_day_share")
        mds_txt = f"{100.0 * mds:.1f}%" if isinstance(mds, (int, float)) else "n/a"
        crits = ev.get("crit") or {}
        card = (
            f'<div class="btr-card {bot}">'
            f'<div class="bc-head"><span class="bc-title">{bot.upper()} · {gate_txt}</span>'
            f'{_btr_verdict_chip(verdict)}</div>'
            f'<div class="btr-sub">evidence epoch {str(rep.get("epoch_utc") or "")[:16]}Z · '
            f'cohorts — DOWN {n_dn} · UP {n_up} (entries after epoch)</div>'
            f'<div class="btr-prog"><div class="fill" '
            f'style="width:{prog:.1f}%;background:{fill};"></div></div>'
            f'<div class="btr-sub">min cohort {min_n}/100 first read · {min_n}/200 verdict</div>'
            f'<div class="btr-sub" style="margin-top:0.35rem;">{delta_html}</div>'
            + _btr_crit_row("C1 · WR advantage", "DOWN WR − UP WR ≥ +5.0pp",
                            f"{dw:+.1f}pp" if isinstance(dw, (int, float)) else "—",
                            crits.get("c1"))
            + _btr_crit_row("C2 · avg advantage", "DOWN − UP mean ≥ +0.10pp/trade",
                            f"{dm:+.3f}pp" if isinstance(dm, (int, float)) else "—",
                            crits.get("c2"))
            + _btr_crit_row("C3 · clustered CI", "day-clustered bootstrap 95% CI excludes 0",
                            ci, crits.get("c3"))
            + _btr_crit_row("C4 · day concentration", "largest UTC day < 60% of the advantage",
                            mds_txt, crits.get("c4"))
            + f'<div class="btr-sub" style="margin-top:0.35rem;">direction: '
              f'{ev.get("direction", "insufficient")} · {ev.get("note", "")}</div>'
            '</div>')
        cards.append(card)
    st.markdown('<div class="btr-cards">' + "".join(cards) + '</div>',
                unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

    # ---- observed context (full ledger union) ----
    st.markdown('<div class="inst-panel"><div class="panel-title">'
                'Observed context — full ledger union (mixes eras; see coverage)</div>',
                unsafe_allow_html=True)
    cards = []
    for bot in ("alpha4", "alpha8"):
        b = bots.get(bot) or {}
        cx = b.get("context") or {}
        co = cx.get("cohorts") or {}
        dn, up = co.get("down") or {}, co.get("up") or {}
        dw = dm = None
        if isinstance(dn.get("wr_pct"), (int, float)) and isinstance(up.get("wr_pct"), (int, float)):
            dw = dn["wr_pct"] - up["wr_pct"]
            dm = (dn.get("mean_pct") or 0.0) - (up.get("mean_pct") or 0.0)
        d_col = "#848E9C"
        if isinstance(dw, (int, float)):
            d_col = ("#0ECB81" if (dw > 0 and dm > 0) else
                     "#F6465C" if (dw < 0 and dm < 0) else "#F0B90B")
        rows = (
            f'<div class="btr-row"><span class="lk">all observed</span><span class="v">'
            f'n {cx.get("n", 0)} · WR {_btr_num(cx.get("wr_pct"), "{:.1f}", suffix="%")} · '
            f'{_btr_num(cx.get("mean_pct"), "{:+.3f}", suffix="%/tr")} · '
            f'{_btr_num(cx.get("net_usd"), "${:+,.2f}")}</span></div>'
            f'<div class="btr-row"><span class="lk">DOWN cohort</span><span class="v">'
            f'n {dn.get("n", 0)} · WR {_btr_num(dn.get("wr_pct"), "{:.1f}", suffix="%")} · '
            f'{_btr_num(dn.get("mean_pct"), "{:+.3f}", suffix="%/tr")} · '
            f'{_btr_num(dn.get("net_usd"), "${:+,.2f}")}</span></div>'
            f'<div class="btr-row"><span class="lk">UP cohort</span><span class="v">'
            f'n {up.get("n", 0)} · WR {_btr_num(up.get("wr_pct"), "{:.1f}", suffix="%")} · '
            f'{_btr_num(up.get("mean_pct"), "{:+.3f}", suffix="%/tr")} · '
            f'{_btr_num(up.get("net_usd"), "${:+,.2f}")}</span></div>'
            f'<div class="btr-row"><span class="lk">advantage DOWN−UP</span>'
            f'<span class="v" style="color:{d_col};">'
            f'WR {_btr_num(dw, "{:+.1f}", suffix="pp")} · '
            f'{_btr_num(dm, "{:+.3f}", suffix="pp/tr")}</span></div>'
            f'<div class="btr-row"><span class="lk">span (UTC)</span><span class="v">'
            f'{str(cx.get("first_utc") or "n/a")[:16]} → {str(cx.get("last_utc") or "n/a")[:16]}'
            f'</span></div>')
        gate = b.get("gate_live") or {}
        cards.append(
            f'<div class="btr-card {bot}"><div class="bc-head">'
            f'<span class="bc-title">{bot.upper()} · '
            f'{"ungated stream (gate off 2026-10-18)" if gate.get("disabled") else "BTC-gated (live)" if gate.get("armed_gate") else "ungated stream"}</span>'
            f'<span class="btr-sub">classified {cx.get("classified_n", 0)} · '
            f'unclassified {cx.get("unclassified_n", 0)}</span></div>{rows}</div>')
    st.markdown('<div class="btr-cards">' + "".join(cards) + '</div>',
                unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

    # ---- charts ----
    labels = params.get("buckets") or []
    pts = rep.get("points") or []
    c_left, c_right = st.columns(2)
    with c_left:
        st.markdown('<div class="inst-panel"><div class="panel-title">'
                    'avg return per trade by BTC 24h at entry</div>',
                    unsafe_allow_html=True)
        if labels:
            fig = go.Figure()
            for bot in ("alpha4", "alpha8"):
                bs = (((bots.get(bot) or {}).get("context") or {}).get("buckets")) or []
                xs, ys, tx = [], [], []
                for i, bkt in enumerate(bs):
                    xs.append(i)
                    ys.append(bkt.get("mean_pct"))
                    tx.append(f'n={bkt.get("n", 0)}')
                fig.add_trace(go.Bar(
                    x=xs, y=ys, name=bot.upper(),
                    marker_color=_BTR_COLORS[bot], text=tx, textposition="outside",
                    textfont=dict(size=9, color="#848E9C"),
                    customdata=[[b.get("n"), b.get("wr_pct"), b.get("net_usd"),
                                 b.get("label")] for b in bs],
                    hovertemplate=("%{customdata[3]}<br>avg %{y:.3f}% · "
                                   "WR %{customdata[1]:.1f}%<br>n %{customdata[0]} · "
                                   "net %{customdata[2]:+,.2f}"
                                   "<extra>" + bot.upper() + "</extra>")))
            fig.add_vline(x=2.5, line=dict(color="#F0B90B", width=1, dash="dot"))
            fig.add_hline(y=0, line=dict(color="#2B3139", width=1))
            fig.update_xaxes(tickmode="array", tickvals=list(range(len(labels))),
                             ticktext=labels, tickfont=dict(size=9))
            fig.update_yaxes(title_text="% per trade")
            fig.update_layout(barmode="group", margin=dict(l=10, r=10, t=10, b=10),
                              legend=dict(orientation="h", y=1.1))
            slate_fig(fig)
            st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})
            st.caption("dotted line = gate threshold — left of it is the gate-armed zone; "
                       "bars show observed mean, labels show n")
        st.markdown('</div>', unsafe_allow_html=True)
    with c_right:
        st.markdown('<div class="inst-panel"><div class="panel-title">'
                    'entry-level view — every classified entry</div>',
                    unsafe_allow_html=True)
        if pts:
            df = pd.DataFrame(pts)
            fig = go.Figure()
            for bot in ("alpha4", "alpha8"):
                d = df[df["bot"] == bot]
                if d.empty:
                    continue
                tt = pd.to_datetime(d["t"], errors="coerce").dt.strftime("%m-%d %H:%M")
                fig.add_trace(go.Scatter(
                    x=d["x"], y=d["y"], mode="markers", name=bot.upper(),
                    marker=dict(color=_BTR_COLORS[bot], size=7, opacity=0.55),
                    customdata=list(zip(d["sym"].astype(str), d["dir"].astype(str),
                                        tt.astype(str))),
                    hovertemplate=("BTC24h %{x:+.2f}% · ret %{y:+.2f}%<br>"
                                   "%{customdata[0]} %{customdata[1]} · %{customdata[2]}"
                                   "<extra>" + bot.upper() + "</extra>")))
            fig.add_vline(x=thr, line=dict(color="#F0B90B", width=1, dash="dot"))
            fig.add_hline(y=0, line=dict(color="#2B3139", width=1))
            fig.update_xaxes(title_text="BTC 24h at entry (%)")
            fig.update_yaxes(title_text="trade return (%)")
            fig.update_layout(margin=dict(l=10, r=10, t=10, b=10),
                              legend=dict(orientation="h", y=1.1))
            slate_fig(fig)
            st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})
            st.caption(f"{len(df):,} classified entries · capped at 2,400 most recent")
        st.markdown('</div>', unsafe_allow_html=True)

    # ---- coverage & caveats ----
    with st.expander("Coverage, caps & caveats — what the observer can and cannot see"):
        for bot in ("alpha4", "alpha8"):
            b = bots.get(bot) or {}
            segs = b.get("segments") or []
            if not segs:
                continue
            st.markdown(f"**{bot.upper()} — ledger segments**")
            rows = [{"segment": s.get("seg"), "file rows": s.get("file_n", 0),
                     "added (deduped)": s.get("rows", 0),
                     "first entry (UTC)": str(s.get("first") or "")[:19],
                     "last entry (UTC)": str(s.get("last") or "")[:19]}
                    for s in segs]
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
            gate = b.get("gate_live") or {}
            st.caption(f"{bot}: {gate.get('note', '')} {b.get('cap_note', '')}")
        st.caption("Evidence counts only entries whose entry_time is after the stamped epoch. "
                   "Context mixes strategy eras (union of the segments above); the alpha4 "
                   "pre-era has a coverage gap between the Oct 13 archive and the Oct 15 reset. "
                   "All times UTC. Classification uses a continuous Binance spot 1m tape — it "
                   "can disagree with what a live gate saw at entry (see alpha4 note).")
    age = ((rep.get("files") or {}).get("report") or {}).get("age_sec")
    st.caption(f"epoch {rep.get('epoch_utc')} · run #{rep.get('runs')} · "
               f"tape {tape.get('bars')} bars ({tape.get('first_bar_utc')} → "
               f"{tape.get('last_bar_utc')}) · {_gate_age_txt(age)} · observer only — no "
               f"runner behavior change · rebuild: "
               f".venv\\Scripts\\python.exe scripts\\btc_regime_observer.py")


# --- Terminal navigation rail ---

_RAIL_PAGES = [
    ("home", "🏠 Fleet", "frontend.py"),
    ("bot", "🎯 Bot", "pages/0_Bot_Overview.py"),
    ("trades", "📋 Trades", "pages/6_Trades.py"),
    ("perf", "📈 Performance", "pages/1_Performance.py"),
    ("risk", "🛡️ Risk", "pages/2_Risk.py"),
    ("flow", "🌊 Flow", "pages/3_Flow_Signals.py"),
    ("model", "🧠 Model", "pages/4_Model.py"),
    ("ops", "⚙️ Operations", "pages/5_Operations.py"),
    ("omega", "🔬 Omega", "pages/8_Omega.py"),
    ("observe", "📡 Observability", "pages/9_Observability.py"),
    ("decisions", "Decisions", "pages/10_Decisions.py"),
    ("integrity", "Integrity", "pages/11_Integrity.py"),
    ("attribution", "Attribution", "pages/12_Attribution.py"),
    ("research", "Research", "pages/13_Research.py"),
    ("gate", "🚦 Regime Gate", "pages/14_Regime_Gate.py"),
    ("btc", "🪙 BTC Regime", "pages/15_BTC_Regime.py"),
    ("settings", "🔧 Settings", "pages/7_Settings.py"),
]

def render_rail(active="home"):
    """Exchange-style left rail. Active page gets the yellow marker."""
    render_bot_switcher()
    st.sidebar.markdown(f"**{BOTS[current_bot()].upper()}**")
    for key, label, path in _RAIL_PAGES:
        prefix = "● " if key == active else "○ "
        try:
            st.sidebar.page_link(path, label=f"{prefix}{label}")
        except Exception:
            st.sidebar.caption(f"{prefix}{label}")
    st.sidebar.markdown("---")

# --- Fleet pulse tape (shared hero: one visual language on every page) ---

def _pulse_state(b):
    """Worst-first status for a fleet bot entry: red / amber / green / grey."""
    if not b.get("reachable"):
        return "dead"
    if b.get("halted") or b.get("kill_armed"):
        return "red"
    age = b.get("state_age_sec")
    if (age is None or age > 600) or not b.get("trading_enabled", True) \
            or (b.get("drawdown", 0) or 0) >= 0.15:
        return "amber"
    return "green"

_PULSE_CSS = """
<style>
.pulse-wrap{display:flex;gap:6px;margin:6px 0 2px 0;}
.pulse-seg{flex:1;text-align:center;border-radius:6px;padding:7px 2px 6px 2px;
 background:#12161C;border:1px solid #2B3139;border-top:3px solid #848E9C;}
.pulse-seg.green{border-top-color:#0ECB81;}
.pulse-seg.amber{border-top-color:#F0B90B;}
.pulse-seg.red{border-top-color:#F6465C;}
.pulse-seg .pn{font-size:11px;font-weight:600;color:#EAECEF;white-space:nowrap;}
.pulse-seg .pv{font-size:11px;color:#848E9C;font-variant-numeric:tabular-nums;white-space:nowrap;}
.pulse-verdict{font-size:13px;color:#848E9C;margin:2px 0 12px 0;}
.pulse-verdict b{color:#EAECEF;font-weight:600;}
.sev{display:inline-block;border-radius:4px;padding:1px 8px;font-size:12px;font-weight:600;}
.sev-critical{background:#F6465C22;color:#F6465C;border:1px solid #F6465C55;}
.sev-warning{background:#F0B90B22;color:#F0B90B;border:1px solid #F0B90B55;}
.sev-ok{background:#0ECB8122;color:#0ECB81;border:1px solid #0ECB8155;}
</style>
"""

def render_pulse_tape(fleet_snap):
    """Shared fleet hero: one tape, one verdict sentence. Returns alert counts."""
    bots = (fleet_snap or {}).get("bots", [])
    red = sum(1 for b in bots if _pulse_state(b) in ("red", "dead"))
    amber = sum(1 for b in bots if _pulse_state(b) == "amber")
    st.markdown(_PULSE_CSS, unsafe_allow_html=True)
    segs = []
    for b in bots:
        stt = _pulse_state(b)
        nm = (b.get("name") or b.get("bot", "?")).replace("Alpha ", "A")
        eq = b.get("equity", 0) or 0
        segs.append(
            f'<div class="pulse-seg {stt}"><div class="pn">{nm}</div>'
            f'<div class="pv">${eq:,.0f}</div></div>')
    st.markdown('<div class="pulse-wrap">' + "".join(segs) + '</div>',
                unsafe_allow_html=True)
    if red:
        verdict = (f"<b>{red} need you now.</b> Start with the red "
                   f"segment{'s' if red > 1 else ''} below.")
    elif amber:
        verdict = (f"<b>{amber} worth a glance.</b> Nothing halted — "
                   f"details below.")
    else:
        verdict = "<b>All quiet.</b> Every bot is cycling and in bounds."
    st.markdown(f'<div class="pulse-verdict">{verdict}</div>',
                unsafe_allow_html=True)
    return red, amber


def sev_pill(sev):
    cls = {"critical": "sev-critical", "warning": "sev-warning"}.get(sev, "sev-ok")
    return (f'<span class="sev {cls}">{sev}</span>' + _PULSE_CSS)


# --- Ticker tape ---

def render_tape(tickers):
    """Scrolling universe tape: SYM last +chg%. Pure CSS marquee, no JS."""
    if not tickers:
        return
    items = []
    for t in tickers:
        chg = t.get("chg_pct", 0) or 0
        cls = "val-gain" if chg >= 0 else "val-loss"
        items.append(
            f'<span class="tape-item"><b>{t["symbol"].replace("USDT", "")}</b> '
            f'{t["last"]} <span class="{cls}">{chg:+.2f}%</span></span>')
    seq = "".join(items)
    st.markdown(f'<div class="tape"><div class="tape-inner">{seq}{seq}</div></div>',
                unsafe_allow_html=True)

# --- Candlesticks (stored 1m system feed) ---

def candle_fig(klines, symbol=""):
    df = pd.DataFrame(klines or [])
    fig = go.Figure()
    if df.empty:
        return fig
    fig.add_trace(go.Candlestick(
        x=list(range(len(df))), open=df["o"], high=df["h"],
        low=df["l"], close=df["c"], name=symbol,
        increasing_line_color="#0ECB81", decreasing_line_color="#F6465C",
        increasing_fillcolor="#0ECB81", decreasing_fillcolor="#F6465C"))
    fig.update_layout(
        paper_bgcolor='rgba(0,0,0,0)', plot_bgcolor='rgba(0,0,0,0)',
        font_color="#848E9C", font_family='IBM Plex Sans',
        title=f"{symbol} · 1m · stored system feed",
        xaxis=dict(showgrid=False, rangeslider=dict(visible=False)),
        yaxis=dict(showgrid=True, gridcolor="#1E2329", side="right"),
        margin=dict(l=10, r=60, t=40, b=10), height=420,
        showlegend=False)
    return fig

def _fetch_parallel(jobs):
    from concurrent.futures import ThreadPoolExecutor
    out = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fn): k for k, fn in jobs.items()}
        for fut, key in futs.items():
            try:
                out[key] = fut.result()
            except Exception:
                out[key] = None
    return out

def fetch_snapshot():
    """One synchronized capture: endpoints fetched in parallel (4 workers)."""
    snap = _fetch_parallel({
        "state": fetch_state, "history": fetch_history, "risk": fetch_risk,
        "funnel": fetch_funnel, "model": fetch_model, "system": fetch_system,
        "analytics": fetch_analytics,
    })
    snap["fetched_at"] = datetime.now().strftime("%H:%M:%S")
    return snap

def fetch_fast():
    """Glanceable-state subset for the fast lane."""
    snap = _fetch_parallel({
        "state": fetch_state, "history": fetch_history, "risk": fetch_risk,
        "system": fetch_system, "model": fetch_model, "ticker": fetch_ticker,
    })
    snap["fetched_at"] = datetime.now().strftime("%H:%M:%S")
    return snap

def session_stats(history):
    """Session slice (since last counter reset) economics from the trades tail."""
    trades = (history or {}).get("trades") or []
    idx = 0
    for i in range(len(trades) - 1, -1, -1):
        if trades[i].get("trades", 0) == 1:
            idx = i
            break
    sess = trades[idx:]
    pnls = [float(t.get("pnl_dollar") or 0.0) for t in sess]
    wins = sum(1 for p in pnls if p > 0)
    fee_est = sum(abs(float(t.get("equity") or 0.0)) * 2.4 * 0.001 for t in sess)
    return {"n": len(sess), "realized": sum(pnls), "wins": wins,
            "wr": (wins / len(sess) * 100 if sess else 0.0),
            "fee_est": fee_est}

def fetch_heavy():
    """Chart/dock subset for the 300s heavy fragment."""
    snap = _fetch_parallel({
        "state": fetch_state, "history": fetch_history,
        "funnel": fetch_funnel, "bench": fetch_benchmark,
    })
    snap["fetched_at"] = datetime.now().strftime("%H:%M:%S")
    return snap

# --- Shared components (status strip, watchdogs) ---

def _pill(label, value, level="off"):
    return f'<span class="pill"><span class="dot dot-{level}"></span>{label} <b>{value}</b></span>'

def render_status_strip(risk, system, model):
    """Glanceable system health: one line of pills, green/amber/red/off."""
    pills = []
    if risk:
        dd = (risk.get("current_dd") or 0) * 100
        halt = risk.get("halt_threshold", 0.5) * 100
        lvl = "bad" if risk.get("risk_halted") else ("warn" if dd >= 5 else "ok")
        pills.append(_pill("DD", f"{dd:.2f}% / {halt:.0f}%", lvl))
        if risk.get("kill_armed"):
            pills.append(_pill("KILL", "ARMED", "bad"))
        elif not risk.get("trading_enabled", True):
            pills.append(_pill("T", "PAUSED", "warn"))
        else:
            pills.append(_pill("T", "ACTIVE", "ok"))
        if risk.get("in_cooldown"):
            pills.append(_pill("CD", f"{risk.get('cooldown_remaining')}", "warn"))
        else:
            pills.append(_pill("CB", "OFF", "ok"))
        _cap = BOT_MAX_OPEN
        pills.append(_pill("BK", f"{risk.get('open_count', 0)}/{_cap}", "ok" if (risk.get("open_count", 0) or 0) < _cap else "warn"))
    else:
        pills.append(_pill("RISK", "—", "off"))
    if system and system.get("files"):
        ages = []
        for name in ("state", "runner_log", "bot_log"):
            f = (system["files"] or {}).get(name) or {}
            ages.append((name, f.get("age_sec")))
        worst = max([a for _, a in ages if a is not None] or [None])
        if worst is None:
            pills.append(_pill("AGE", "?", "off"))
        elif worst > STALE_CRIT_SEC:
            pills.append(_pill("AGE", f"{worst:.0f}s", "bad"))
        elif worst > STALE_WARN_SEC:
            pills.append(_pill("AGE", f"{worst:.0f}s", "warn"))
        else:
            pills.append(_pill("AGE", "live", "ok"))
        if (system.get("bot_error_count_window") or 0) > 0:
            pills.append(_pill("ERR", str(system["bot_error_count_window"]), "warn"))
    if model:
        pills.append(_pill("M", f"{model.get('threshold')} / {model.get('n_features')}f", "ok"))
    else:
        pills.append(_pill("M", "—", "off"))
    st.markdown('<div style="margin-bottom: 1rem;">' + "".join(pills) + '</div>',
                unsafe_allow_html=True)

def render_watchdogs(risk, system):
    """Plain-language banners: cause + next action, never a bare red box."""
    if not risk and not system:
        st.markdown('<div class="banner banner-red"><b>Backend offline.</b> '
                    'Start the API :8000, then Refresh.</div>',
                    unsafe_allow_html=True)
        return
    if risk:
        if risk.get("kill_armed"):
            st.markdown('<div class="banner banner-red"><b>Kill armed.</b> '
                        'No entries until /disarm.</div>', unsafe_allow_html=True)
        if risk.get("risk_halted"):
            st.markdown(f'<div class="banner banner-red"><b>Halted — DD '
                        f'{(risk.get("current_dd") or 0) * 100:.2f}% ≥ '
                        f'{risk.get("halt_threshold", 0.5) * 100:.0f}%.</b> Exits resolve.</div>',
                        unsafe_allow_html=True)
        elif (risk.get("current_dd") or 0) >= 0.05:
            st.markdown(f'<div class="banner banner-amber"><b>DD elevated '
                        f'({(risk.get("current_dd") or 0) * 100:.2f}%).</b> Floor stakes.</div>',
                        unsafe_allow_html=True)
        if risk.get("in_cooldown"):
            st.markdown(f'<div class="banner banner-amber"><b>Cooldown: '
                        f'{risk.get("cooldown_remaining")} bars.</b> Auto-resume.</div>',
                        unsafe_allow_html=True)
        if not risk.get("trading_enabled", True) and not risk.get("kill_armed"):
            st.markdown('<div class="banner banner-amber"><b>Paused.</b> '
                        'Resume to re-enable.</div>', unsafe_allow_html=True)
    if system and system.get("files"):
        ages = {k: (v or {}).get("age_sec") for k, v in (system["files"] or {}).items()}
        stale = [k for k, a in ages.items() if a is not None and a > STALE_CRIT_SEC]
        if stale:
            st.markdown(f'<div class="banner banner-red"><b>Stale: '
                        f'{", ".join(stale)} &gt;{STALE_CRIT_SEC // 60}m.</b> '
                        f'Check runner/bot/backend.</div>', unsafe_allow_html=True)
        if system.get("pending_command"):
            st.markdown('<div class="banner banner-amber"><b>Command pending.</b> '
                        'Runner may be ignoring Telegram.</div>',
                        unsafe_allow_html=True)

# --- Hero band (Wave 1: the commanding NAV moment) ---

def render_hero(state, history, risk):
    """Big tabular NAV, session P&L, unrealized P&L, distance to peak.

    Live-overlay bots (alpha4 Bybit mirror): session and peak come from the
    LIVE sampled equity curve, never the paper ledger — the two books have
    different bases (paper peak ~$64 vs live ~$17 is not a -73% drawdown).
    """
    eq = (state or {}).get("equity", 0.0) or 0.0
    eff = (state or {}).get("effective_equity", eq) or eq
    unreal = eff - eq
    live = None
    try:
        _ls = fetch_live_session()
        if _ls and _ls.get("live"):
            live = _ls
    except Exception:
        live = None
    if live:
        rp = float(live.get("session_pnl") or 0.0)
        peak = float(live.get("peak_equity") or eq or 10.0)
        dd = float(live.get("drawdown") or 0.0)
        sess_label = f"SESSION · LIVE {int(live.get('session_samples') or 0)}p"
        caption = (f"live Bybit mirror · session start "
                   f"${float(live.get('session_start_equity') or 0):,.2f} · "
                   f"peak ${peak:,.2f} · state age "
                   f"{(live.get('state_age_sec') or 0):.0f}s")
        if live.get("stale"):
            caption += " · MIRROR STALE"
        curve = [{"equity": p.get("e")} for p in (live.get("curve") or [])][-160:]
    else:
        peak = (state or {}).get("peak_equity", eq) or eq or 10.0
        dd = max(0.0, (peak - eq) / peak) if peak else 0.0
        ss = session_stats(history)
        rp = ss["realized"]
        sess_label = f"SESSION · {ss['n']}"
        caption = f"peak ${peak:,.2f} · ~${ss['fee_est']:.2f} fees"
        curve = ((history or {}).get("equity_curve") or [])[-160:]
    rp_class = "val-gain" if rp >= 0 else "val-loss"
    un_class = "val-gain" if unreal >= 0 else "val-loss"
    st.markdown(f'''
        <div class="hero-band">
            <div>
                <div class="hero-label">NAV</div>
                <div class="hero-nav">${eq:,.2f}</div>
            </div>
            <div class="hero-side">
                <div>
                    <div class="hero-label">{sess_label}</div>
                    <div class="hero-pnl {rp_class}">{rp:+,.2f}</div>
                </div>
                <div>
                    <div class="hero-label">UNREALIZED</div>
                    <div class="hero-pnl {un_class}">{unreal:+,.2f}</div>
                </div>
                <div>
                    <div class="hero-label">VS PEAK</div>
                    <div class="hero-pnl">-{dd * 100:.2f}%</div>
                </div>
            </div>
        </div>
    ''', unsafe_allow_html=True)
    if curve:
        df = pd.DataFrame(curve)
        fig = px.area(df, x=df.index, y="equity", template="plotly_dark")
        fig.update_traces(line_color="#F0B90B", fillcolor="rgba(240,185,11,0.12)",
                          line_width=1.5)
        fig.update_layout(height=90, margin=dict(l=0, r=0, t=0, b=0),
                          paper_bgcolor='rgba(0,0,0,0)', plot_bgcolor='rgba(0,0,0,0)',
                          font_color="#848E9C", font_family='IBM Plex Sans',
                          xaxis=dict(showgrid=False, showticklabels=False, zeroline=False),
                          yaxis=dict(showgrid=False, showticklabels=False, zeroline=False),
                          showlegend=False)
        st.plotly_chart(fig, width="stretch", config={"displayModeBar": False, "staticPlot": True})
    st.caption(caption)

# --- Universe heatmap + focus symbol ---

def render_heatmap(tickers):
    """54-cell intensity grid. Click a cell → focus symbol follows everywhere."""
    st.markdown('<div class="inst-panel"><div class="panel-title">Heatmap</div>',
                unsafe_allow_html=True)
    if not tickers:
        st.info("—")
        st.markdown('</div>', unsafe_allow_html=True)
        return
    focus = st.session_state.get("focus_symbol", "BTCUSDT")
    cells = sorted(tickers, key=lambda t: t["symbol"])
    cols = st.columns(9)
    for i, t in enumerate(cells):
        chg = t.get("chg_pct", 0) or 0
        base = t["symbol"].replace("USDT", "")
        with cols[i % 9]:
            if st.button(f"{base}\n{chg:+.1f}%", key=f"heat_{t['symbol']}",
                         help=f"{t['symbol']} last {t.get('last')}"):
                st.session_state["focus_symbol"] = t["symbol"]
    st.caption(f"Focus: {focus.replace('USDT', '')}")
    st.markdown('</div>', unsafe_allow_html=True)

# --- Executive header ---

def render_executive_header(state, history):
    if not state:
        st.error("Connection to Backend Lost")
        return

    # Calculate P&L from initial capital
    initial_cap = 10.0
    current_equity = state.get("equity", 0.0)
    pnl_pct = ((current_equity - initial_cap) / initial_cap) * 100
    pnl_class = "val-gain" if pnl_pct >= 0 else "val-loss"

    # Win rate calculation (Current Session only)
    win_rate = 0.0
    if history and history.get("trades"):
        trades = history["trades"]

        # Find the start of the current session (the last time trade counter reset to 1)
        session_start_idx = 0
        for i in range(len(trades) - 1, -1, -1):
            if trades[i].get("trades", 0) == 1:
                session_start_idx = i
                break

        session_trades = trades[session_start_idx:]
        wins = len([t for t in session_trades if t.get("pnl", 0) > 0])
        win_rate = (wins / len(session_trades)) * 100 if session_trades else 0

    st.markdown(f'''
        <div class="inst-header">
            <div class="header-brand">{BOTS[current_bot()].upper()}</div>
            <div class="header-metrics">
                <div class="metric-pair">
                    <span class="metric-label">EQ</span>
                    <span class="metric-value">${current_equity:,.2f}</span>
                </div>
                <div class="metric-pair">
                    <span class="metric-label">PNL</span>
                    <span class="metric-value {pnl_class}">{pnl_pct:+.2f}%</span>
                </div>
                <div class="metric-pair">
                    <span class="metric-label">WR</span>
                    <span class="metric-value">{win_rate:.1f}%</span>
                </div>
                <div class="metric-pair">
                    <span class="metric-value val-accent">● LIVE</span>
                </div>
            </div>
        </div>
    ''', unsafe_allow_html=True)

# --- Position lifecycle table ---

def render_position_grid(state):
    st.markdown('<div class="inst-panel">', unsafe_allow_html=True)
    st.markdown('<div class="panel-title">Positions</div>', unsafe_allow_html=True)

    positions = state.get("current_positions", [])

    if not positions:
        st.info("Flat — scanning…")
    else:
        # Position lifecycle table: economics + time-to-barrier + distance to TP/SL
        st.markdown('''
            <div class="pos-table-header">
                <div>SYM</div>
                <div>SIDE</div>
                <div>UPNL</div>
                <div>%</div>
                <div>AGE</div>
                <div>LEFT</div>
                <div>TP</div>
                <div>SL</div>
            </div>
        ''', unsafe_allow_html=True)

        _mixed = (any(not p.get('mirrored', True) for p in positions)
                  and any(p.get('mirrored', True) for p in positions))
        for pos in positions:
            side_val = pos['side'].upper()
            side_class = "val-gain" if side_val == 'LONG' else "val-loss"
            pnl_class = "val-gain" if pos['pnl'] >= 0 else "val-loss"
            age = int(pos.get('age_bars', 0) or 0)
            left = max(0, _hold_h() - age)
            cur = pos.get('current_price') or pos.get('entry_price') or 0
            tp = pos.get('tp') or 0
            sl = pos.get('sl') or 0
            if cur and tp and sl:
                if side_val == 'LONG':
                    tp_d = (tp - cur) / cur * 100
                    sl_d = (cur - sl) / cur * 100
                else:
                    tp_d = (cur - tp) / cur * 100
                    sl_d = (sl - cur) / cur * 100
                tp_txt, sl_txt = f"{tp_d:+.2f}%", f"{sl_d:+.2f}%"
            else:
                tp_txt, sl_txt = "—", "—"
            left_class = "val-loss" if left <= 10 else ""

            st.markdown(f'''
                <div class="pos-table-row">
                    <div style="font-weight: 500;">{pos['symbol']}</div>
                    <div class="{side_class}">{side_val}</div>
                    <div class="{pnl_class}">${pos['pnl']:.4f}</div>
                    <div class="{pnl_class}">{pos['pnl_pct']:.2f}%</div>
                    <div>{age}</div>
                    <div class="{left_class}">{left}</div>
                    <div>{tp_txt}</div>
                    <div>{sl_txt}</div>
                </div>
            ''', unsafe_allow_html=True)

        if _mixed:
            _n_live = sum(1 for p in positions if p.get('mirrored', True))
            st.caption(f"◆ live on venue ({_n_live}) · plain rows are paper-only — the venue can't hold them (not listed / insufficient margin)")

    st.markdown('</div>', unsafe_allow_html=True)

# --- Entry funnel ---

def render_funnel_panel(funnel):
    st.markdown('<div class="inst-panel">', unsafe_allow_html=True)
    st.markdown('<div class="panel-title">Funnel</div>', unsafe_allow_html=True)

    if not funnel or not funnel.get("counts"):
        st.info("No funnel data.")
        st.markdown('</div>', unsafe_allow_html=True)
        return

    c = funnel["counts"]
    scanned = (c.get("meta_pass", 0) or 0) + (c.get("meta_filter", 0) or 0)
    stages = [
        ("Scanned", scanned, False),
        ("Passed", c.get("meta_pass", 0) or 0, False),
        ("Entered", c.get("entered_est", 0) or 0, False),
        ("Closed", c.get("closed", 0) or 0, True),
    ]
    peak = max([v for _, v, _ in stages] or [1]) or 1
    for label, val, dim in stages:
        pct = (val / peak * 100) if peak else 0
        fill = "funnel-fill-dim" if dim else "funnel-fill"
        st.markdown(f'''
            <div class="funnel-row">
                <div>{label}</div>
                <div class="funnel-track"><div class="funnel-fill {fill}" style="width: {pct:.1f}%;"></div></div>
                <div class="funnel-val">{val}</div>
            </div>
        ''', unsafe_allow_html=True)

    sk = funnel.get("skip_reasons") or {}
    st.markdown(f'''
        <div style="margin-top: 0.75rem; font-family: 'IBM Plex Sans', monospace; font-size: 0.72rem; color: #848E9C;">
        skipped — filter: {sk.get("meta_filter", 0)} · full: {sk.get("maxpos", 0)} · margin: {sk.get("margin", 0)}
        &nbsp;&nbsp;|&nbsp;&nbsp;closes — {", ".join(f"{k}: {v}" for k, v in (funnel.get("closes_by_reason") or {}).items()) or "—"}
        &nbsp;&nbsp;|&nbsp;&nbsp;{funnel.get("window_lines", 0)} lines
        </div>
    ''', unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

# --- Quantitative analysis suite ---

def render_quant_suite(history, analytics):
    st.markdown('<div class="inst-panel">', unsafe_allow_html=True)
    st.markdown('<div class="panel-title">Quant</div>', unsafe_allow_html=True)

    if not history or not history.get("equity_curve"):
        st.warning("Building…")
        st.markdown('</div>', unsafe_allow_html=True)
        return

    tab1, tab2, tab3, tab4, tab5 = st.tabs(
        ["Equity", "DD", "Decay", "Attrib", "Risk"])

    with tab1:
        df = pd.DataFrame(history["equity_curve"])
        if not df.empty:
            fig = px.line(df, x=df.index, y="equity",
                          title="Equity",
                          labels={"index": "t", "equity": "$"},
                          template="plotly_dark")
            fig.update_traces(line_color="#F0B90B", line_width=2)
            slate_fig(fig)
            st.plotly_chart(fig, width="stretch")

    with tab2:
        df = pd.DataFrame(history["equity_curve"])
        if not df.empty:
            # Calculate Drawdown
            df['peak'] = df['equity'].cummax()
            df['drawdown'] = (df['equity'] - df['peak']) / df['peak']

            fig_dd = px.area(df, x=df.index, y="drawdown",
                            title="Underwater",
                            labels={"index": "t", "drawdown": "DD"},
                            template="plotly_dark")
            fig_dd.update_traces(line_color="#F6465C", fillcolor="rgba(246, 70, 92, 0.2)")
            slate_fig(fig_dd)
            st.plotly_chart(fig_dd, width="stretch")

    with tab3:
        if history.get("trades"):
            df_t = pd.DataFrame(history["trades"])
            if "probability" in df_t.columns:
                # Group by probability bins to see Win Rate per Probability level
                df_t['prob_bin'] = pd.cut(df_t['probability'], bins=10)
                decay = df_t.groupby('prob_bin', observed=True).agg(
                    win_rate=('pnl_pct', lambda x: (x > 0).mean() * 100),
                    avg_pnl=('pnl_pct', 'mean'),
                    count=('pnl_pct', 'count')
                ).reset_index()
                # IBM Plex Sansval bins are not JSON-serializable for plotly — stringify.
                decay['prob_bin'] = decay['prob_bin'].astype(str)

                fig_decay = px.bar(decay, x='prob_bin', y='win_rate',
                                  title="WR vs prob",
                                  labels={"prob_bin": "prob", "win_rate": "WR %"},
                                  template="plotly_dark")
                fig_decay.update_traces(marker_color="#F0B90B")
                slate_fig(fig_decay)
                st.plotly_chart(fig_decay, width="stretch")
                st.dataframe(decay, width="stretch")
            else:
                st.info("No prob data.")
        else:
            st.info("No trades.")

    with tab4:
        attr = (analytics or {}).get("attribution") or {}
        if not attr or not (attr.get("total_trades") or 0):
            st.info("No attribution.")
        else:
            st.markdown(f"**{attr.get('total_trades')} attributed**")
            by_sym = attr.get("by_symbol") or {}
            if by_sym:
                df_s = pd.DataFrame.from_dict(by_sym, orient="index")
                for col in ("pnl", "avg_pct", "wr", "pf", "count"):
                    if col in df_s.columns:
                        df_s[col] = pd.to_numeric(df_s[col], errors="coerce")
                df_s = df_s.sort_values("pnl", ascending=False) if "pnl" in df_s.columns else df_s
                st.markdown("Top 10")
                st.dataframe(df_s.head(10).style.format("{:.4f}", na_rep="—"), width="stretch")
                if "pnl" in df_s.columns:
                    fig_s = px.bar(df_s.head(10).reset_index(), x="index", y="pnl",
                                   title="By symbol", template="plotly_dark")
                    fig_s.update_traces(marker_color="#F0B90B")
                    slate_fig(fig_s)
                    st.plotly_chart(fig_s, width="stretch")
            by_reason = attr.get("by_reason") or {}
            if by_reason:
                st.markdown("By exit")
                df_r = pd.DataFrame.from_dict(by_reason, orient="index")
                st.dataframe(df_r.style.format("{:.4f}", na_rep="—"), width="stretch")
            by_hour = attr.get("by_hour") or {}
            if by_hour:
                st.markdown("By hour")
                df_h = pd.DataFrame.from_dict(by_hour, orient="index")
                num = df_h.select_dtypes(include="number")
                if not num.empty:
                    fig_h = px.bar(num.reset_index(), x="index", y=num.columns[0],
                                   title=f"{num.columns[0]} by hour", template="plotly_dark")
                    fig_h.update_traces(marker_color="#F0B90B")
                    slate_fig(fig_h)
                    st.plotly_chart(fig_h, width="stretch")
                else:
                    st.dataframe(df_h, width="stretch")

    with tab5:
        rep = (analytics or {}).get("risk") or {}
        health = (analytics or {}).get("health") or {}
        if not rep and not health:
            st.info("Risk offline.")
        else:
            cols = st.columns(5)
            for col, label, key, fmt in zip(cols,
                                           ["SHARPE", "SORTINO", "CALMAR", "PF", "EXP $"],
                                           ["sharpe", "sortino", "calmar", "pf", "expectancy"],
                                           ["{:.2f}", "{:.2f}", "{:.2f}", "{:.2f}", "{:+.4f}"]):
                with col:
                    v = rep.get(key)
                    st.metric(label, fmt.format(v) if isinstance(v, (int, float)) else "—")
            var = rep.get("var") or {}
            if isinstance(var, dict) and var:
                st.markdown("Value at risk: " + ", ".join(f"{k}: {v}" for k, v in list(var.items())[:4]))
            lvl = str(health.get("level", "unknown"))
            lvl_class = "val-gain" if lvl == "OK" else ("val-loss" if lvl in ("CRIT", "CRITICAL") else "")
            st.markdown(f'Health level: <span class="{lvl_class}"><b>{lvl}</b></span> &nbsp;·&nbsp; '
                        f'DD: {(health.get("dd") or 0) * 100:.2f}% &nbsp;·&nbsp; '
                        f'Ulcer: {(health.get("ulcer") or 0) * 100:.2f}% &nbsp;·&nbsp; '
                        f'Timeout rate: {health.get("timeout_rate", "—")}',
                        unsafe_allow_html=True)
            alerts = health.get("alerts") or []
            if alerts:
                for a in alerts:
                    st.markdown(f'<div class="banner banner-amber">{a}</div>', unsafe_allow_html=True)
            else:
                st.success("All thresholds OK.")

    st.markdown('</div>', unsafe_allow_html=True)

# --- Signal model card ---

def render_model_card(model):
    st.markdown('<div class="inst-panel">', unsafe_allow_html=True)
    st.markdown('<div class="panel-title">Model</div>', unsafe_allow_html=True)

    if not model:
        st.info("Model offline.")
        st.markdown('</div>', unsafe_allow_html=True)
        return

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        _gate = model.get("effective_threshold")
        if _gate is None:
            _gate = model.get('threshold')
        st.metric("Gate", f"{_gate}")
        if model.get("calibration") or model.get("own_artifact"):
            st.caption("on calibrated P(win)")
    with c2:
        st.metric("Feat", f"{model.get('n_features')}")
    with c3:
        oof = model.get("oof_metrics") or {}
        auc = oof.get("auc") if isinstance(oof, dict) else None
        st.metric("AUC", f"{auc:.3f}" if isinstance(auc, (int, float)) else "—")
    with c4:
        st.metric("Artifact", str(model.get("artifact_mtime", "—"))[:10])
    top = model.get("top_features") or []
    if top:
        df_f = pd.DataFrame(top, columns=["feature", "importance"])
        fig_f = px.bar(df_f, x="importance", y="feature", orientation="h",
                       title="Top features", template="plotly_dark")
        fig_f.update_traces(marker_color="#F0B90B")
        slate_fig(fig_f)
        fig_f.update_layout(yaxis=dict(autorange="reversed"))
        st.plotly_chart(fig_f, width="stretch")
    st.markdown('</div>', unsafe_allow_html=True)

# --- Operations ---

def render_ops_panel(system, botlogs):
    st.markdown('<div class="inst-panel">', unsafe_allow_html=True)
    st.markdown('<div class="panel-title">Ops</div>', unsafe_allow_html=True)

    if not system:
        st.info("Ops offline.")
        st.markdown('</div>', unsafe_allow_html=True)
        return

    files = system.get("files") or {}
    rows = [{"src": k, "age": v.get("age_sec"), "bytes": v.get("bytes")}
            for k, v in files.items()]
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    lat = system.get("latency_ms") or {}
    if lat:
        st.markdown("Latency: " + ", ".join(f"{k}: {v}ms" for k, v in lat.items()))
    kills = system.get("kill_ledger_tail") or []
    if kills:
        st.markdown(f"Kills: {len(kills)}")
        st.code("\n".join([", ".join(map(str, r)) for r in kills]), language="text")
    if system.get("pending_command"):
        st.markdown('<div class="banner banner-amber"><b>Command pending.</b></div>',
                    unsafe_allow_html=True)
    errs = system.get("bot_recent_errors") or []
    if errs:
        st.markdown("Bot errors")
        st.code("\n".join(errs), language="text")
    logs = (botlogs or {}).get("logs") or []
    if logs:
        with st.expander("Bot log"):
            st.code("".join(logs[-30:]), language="text")
    st.markdown('</div>', unsafe_allow_html=True)

# --- Command center (sidebar, persistent across pages) ---

def render_command_center():
    b = current_bot()
    st.sidebar.header(f"Control — {BOTS[b]}")

    if st.sidebar.button("⏸ Pause", width="stretch"):
        if send_command("stop", bot=b):
            st.sidebar.success(f"Paused {BOTS[b]}")
        else:
            st.sidebar.error("Failed")

    if st.sidebar.button("▶ Resume", width="stretch"):
        if send_command("start", bot=b):
            st.sidebar.success(f"Live {BOTS[b]}")
        else:
            st.sidebar.error("Failed")

    st.sidebar.markdown("---")
    confirm_kill = st.sidebar.checkbox(f"Confirm kill {BOTS[b]}", value=False)
    if st.sidebar.button("🚨 Kill", width="stretch"):
        if not confirm_kill:
            st.sidebar.warning("Tick confirm first.")
        elif send_command("kill", bot=b):
            st.sidebar.error(f"KILL SENT to {BOTS[b]}")
        else:
            st.sidebar.error("Failed")
