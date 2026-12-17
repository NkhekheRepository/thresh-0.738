import os, requests
from dotenv import load_dotenv
load_dotenv('.env')
t = os.environ['ALPHA2_TELEGRAM_BOT_TOKEN']
c = os.environ['ALPHA2_TELEGRAM_CHAT_ID']
with open('PHOENIXSCALPER_V1_FORENSIC_AUDIT_COMPLETE.md','rb') as f:
    r = requests.post(
        f'https://api.telegram.org/bot{t}/sendDocument',
        data={'chat_id': c, 'caption': 'PHOENIXSCALPER V1 Complete Audit - single document HOLD 8/10'},
        files={'document': ('PHOENIXSCALPER_V1_FORENSIC_AUDIT_COMPLETE.md', f)},
        timeout=120)
print(r.status_code)
print(r.text[:500])
