import os, requests
from dotenv import load_dotenv
load_dotenv('.env')
t = os.environ['ALPHA2_TELEGRAM_BOT_TOKEN']
c = os.environ['ALPHA2_TELEGRAM_CHAT_ID']
with open('PHOENIXSCALPER_V1_FORENSIC_AUDIT_COMPLETE.txt','rb') as f:
    r = requests.post(
        f'https://api.telegram.org/bot{t}/sendDocument',
        data={'chat_id': c, 'caption': 'PHOENIXSCALPER V1 audit - ChatGPT readable plain text (HOLD 8/10). Upload this .txt to ChatGPT.'},
        files={'document': ('PHOENIXSCALPER_V1_FORENSIC_AUDIT_COMPLETE.txt', f, 'text/plain')},
        timeout=120)
print(r.status_code)
print(r.text[:500])
