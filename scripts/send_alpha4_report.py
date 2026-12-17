import os, requests
from dotenv import load_dotenv
load_dotenv('.env')
t = os.environ['ALPHA2_TELEGRAM_BOT_TOKEN']
c = os.environ['ALPHA2_TELEGRAM_CHAT_ID']
summary = ("ALPHA4 E001 FULL BUILD COMPLETE - READY FOR DRY RUN\n"
"Branch alpha4 @9228180. Suite 171 passed 0 failed.\n"
"New: regime recorder, reality-gap, loss-cluster governor feed,\n"
"experiment registry, lifecycle gates, validation/stress runner,\n"
"systemd unit, dashboard snapshot, NEW tg_bot_alpha4 (own token).\n"
"Live proof: XRP+XLM paper shorts sized $0.20 risk-at-stop.\n"
"Open item (you): new BotFather token -> ALPHA4_* in .env.\n"
"Full report attached.")
r = requests.post(f'https://api.telegram.org/bot{t}/sendMessage',
    json={'chat_id': c, 'text': summary}, timeout=15)
print("summary", r.status_code)
with open('ALPHA4_ENGINEERING_REPORT.md','rb') as f:
    r = requests.post(f'https://api.telegram.org/bot{t}/sendDocument',
        data={'chat_id': c, 'caption': 'ALPHA4 engineering report (full implementation)'},
        files={'document': ('ALPHA4_ENGINEERING_REPORT.md', f)}, timeout=120)
print("doc", r.status_code, r.text[:200])
