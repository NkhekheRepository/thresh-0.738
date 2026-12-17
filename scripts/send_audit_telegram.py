import os, requests
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / '.env')
# script lives in scripts/, so parent is project root
BASE = Path(__file__).resolve().parent.parent
TOKEN = os.environ.get('ALPHA2_TELEGRAM_BOT_TOKEN','')
CHAT = os.environ.get('ALPHA2_TELEGRAM_CHAT_ID','')
assert TOKEN and CHAT, "missing telegram creds"

def send_msg(text):
    # chunk to 4000 chars
    for i in range(0, len(text), 4000):
        chunk = text[i:i+4000]
        r = requests.post(f'https://api.telegram.org/bot{TOKEN}/sendMessage',
            json={'chat_id': CHAT, 'text': chunk, 'parse_mode': 'HTML'}, timeout=15)
        print("msg", r.status_code, r.text[:200])
        if r.status_code != 200:
            break

def send_doc(path, caption=""):
    p = BASE / path
    if not p.exists():
        print(f"SKIP missing {path}")
        return
    with open(p,'rb') as f:
        r = requests.post(f'https://api.telegram.org/bot{TOKEN}/sendDocument',
            data={'chat_id': CHAT, 'caption': caption[:1024]},
            files={'document': (p.name, f)}, timeout=60)
    print(f"doc {path}: {r.status_code} {r.text[:300]}")

summary = """<b>PHOENIXSCALPER V1 – 419-Trade Forensic Audit COMPLETE</b>
Status: <b>HOLD</b> | Confidence 8/10
Baseline: 419 trades 175W/244L 41.77% net -$2.76 equity $7.24 DD 50.38% – VERIFIED PASS
Timeout: H=100 executes (239 timeouts, median 102.6 bars, zero at 75). 75 = legacy/display debt.
Dry/Live: <b>FAIL</b> – no DRY_MODE, live orders reachable via fapi.binance.com. Safe only via empty keys.
Exits: TP 11.7% (+$15.58) / SL 31.3% (-$22.37) / TIMEOUT 57.0% (+$4.04). PF 0.908 exp -$0.0066 avg R -0.054.
Chrono: only blocks 1-50 and 251-300 green, 7/9 negative. Bootstrap P(positive)=0.208.
Symbols: no single rescue. VTHO -$0.92 worst, POWER +$1.19 best.
MAE/MFE BLOCKED: klines May vs trades Sept – NOT_RECONSTRUCTABLE.
Leakage: purge/embargo sound, OOF AUC 0.662 – weak not leaked.
Q1 edge? NO. Q2 exits? NO. Q3 portfolio? YES-amplifies. Q4 faithful? NO. Q5 safe? HOLD paper-only.
AUDIT_MODE=True enforced. Full docs attached."""

send_msg(summary)
for doc, cap in [
    ("final_forensic_report.md", "Full forensic report A-T + Q1-Q5 + scorecard"),
    ("root_cause_matrix.md", "Root cause matrix"),
    ("leakage_audit.md", "Leakage audit"),
    ("configuration_timeline.csv", "Config epochs"),
    ("exit_analysis.csv", "Exit forensics"),
    ("symbol_attribution.csv", "Symbol attribution"),
    ("bootstrap_results.json", "Bootstrap stats"),
    ("portfolio_state.json", "Portfolio snapshot"),
    ("canonical_trades.csv", "Canonical 419 ledger"),
]:
    send_doc(doc, cap)
print("DONE")
