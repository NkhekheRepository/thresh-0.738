#!/usr/bin/env python3
"""Dead-man heartbeat: alerts if runners go silent, 3h digest."""

import json, time, sys
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent))
from notify import send_message
from audit import log_event
try:
    import analytics as vis
    HAS_ANALYTICS = True
except Exception:
    HAS_ANALYTICS = False

BASE = Path(__file__).resolve().parent
DATA_DIR = BASE / 'dry_data'

# Monitor the entire unified fleet
BOTS_TO_MONITOR = {
    "Alpha2": DATA_DIR / 'alpha2_state.json',
    "Alpha3": DATA_DIR / 'alpha3_state.json',
    "Alpha4": DATA_DIR / 'alpha4_state.json',
    "Alpha5": DATA_DIR / 'alpha5_state.json',
    "Alpha6": DATA_DIR / 'alpha6_state.json',
    "Alpha7": DATA_DIR / 'alpha7_state.json',
    "Alpha8": DATA_DIR / 'alpha8_state.json',
    "AlphaX": DATA_DIR / 'alphax_state.json',
}

STALE_SEC = 3 * 60
DIGEST_SEC = 3 * 3600

last_alert = {}
last_health_alert = {}
last_digest = 0

def check(name, path):
    if not path.exists():
        return f"{name}: no state file"
    try:
        s = json.loads(path.read_text())
        lu = s.get('last_update')
        if not lu:
            # Fallback to file mtime when last_update missing (unified_runner writes file mtime)
            mtime = path.stat().st_mtime
            dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
            lu = dt.isoformat()
        else:
            dt = datetime.fromisoformat(lu)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
        if age > STALE_SEC:
            if time.time() - last_alert.get(name, 0) > 900:
                last_alert[name] = time.time()
                msg = f"🚨 <b>RUNNER STALE</b> — {name} silent {int(age)}s (>{STALE_SEC}s)\nLast: {lu}"
                bot = 'alpha1' if name == 'Alpha1' else 'alpha2'
                send_message(msg, bot=bot)
                log_event("heartbeat", "stale_alert", {"runner": name, "age": int(age)})
                return msg
        return None
    except Exception as e:
        return f"{name}: check error {e}"

def check_health(name, path):
    if not HAS_ANALYTICS or not path.exists():
        return None
    try:
        h = vis.health_checks(path)
        if h['level'] == 'CRITICAL':
            # de-dupe 1h for health critical
            if time.time() - last_health_alert.get(name, 0) > 3600:
                last_health_alert[name] = time.time()
                bot = 'alpha1' if name == 'Alpha1' else 'alpha2'
                msg = f"🚨 <b>HEALTH CRITICAL — {name}</b>\n" + "\n".join(h['alerts'][:4])
                send_message(msg, bot=bot)
                log_event("heartbeat", "health_critical", {"runner": name, "alerts": h['alerts']})
                return msg
        elif h['level'] == 'WARN':
            # WARN only in 3h digest, not immediate
            pass
        return None
    except Exception as e:
        return f"{name}: health error {e}"

def digest():
    try:
        # Generate digest for the whole fleet
        fleet_summaries = []
        for name, path in BOTS_TO_MONITOR.items():
            if not path.exists():
                continue
            
            s = json.loads(path.read_text())
            trades = s.get('total_trades', 0)
            wins = s.get('total_wins', 0)
            losses = s.get('total_losses', 0)
            equity = s.get('equity', 0)
            open_pos = len(s.get('open_positions', {}))
            
            wr = 100 * wins / max(1, trades)
            
            risk_line = ""
            if HAS_ANALYTICS:
                try:
                    r = vis.get_risk_report(path)
                    h = r['health']
                    health_icon = "🟢" if h['level']=="OK" else "🟡" if h['level']=="WARN" else "🔴"
                    risk_line = f"\nSharpe {r['sharpe']:.2f} PF {r['pf']:.2f} DD {r['dd_stats']['current_dd']*100:.2f}% {health_icon} {h['level']}"
                except:
                    pass

            summary = (
                f"💓 <b>Heartbeat — {name} (3h)</b>\n"
                f"Trades: {trades} ({wins}W/{losses}L) WR {wr:.1f}%\n"
                f"Equity: ${equity:,.2f} | Open: {open_pos}"
                f"{risk_line}"
            )
            fleet_summaries.append(summary)

        if fleet_summaries:
            full_msg = "\n\n".join(fleet_summaries)
            send_message(full_msg, bot='alpha2')
            log_event("heartbeat", "digest", {"fleet_size": len(fleet_summaries)})
    except Exception as e:
        print(f"digest error: {e}")

if __name__ == '__main__':
    print("Heartbeat started: 60s poll, 3m stale, 3h digest (+ health)")
    while True:
        for name, path in BOTS_TO_MONITOR.items():
            msg = check(name, path)
            if msg:
                print(msg)
            hmsg = check_health(name, path)
            if hmsg:
                print(hmsg)
        if time.time() - last_digest > DIGEST_SEC:
            digest()
            last_digest = time.time()
        time.sleep(60)
