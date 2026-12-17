import os, requests, glob
from dotenv import load_dotenv
load_dotenv('.env')
t = os.environ['ALPHA2_TELEGRAM_BOT_TOKEN']
c = os.environ['ALPHA2_TELEGRAM_CHAT_ID']
# 1. short summary that fits in one message
summary = ("PHOENIXSCALPER V1 audit - HOLD 8/10\n"
"419 trades 175W/244L 41.8% net -$2.76 DD 50.38%\n"
"Timeout H=100 (57% of exits). TP 11.7% SL 31.3%\n"
"PF 0.908 exp -$0.0066. Dry/Live FAIL.\n"
"Full doc split in 7 parts below - send each part to ChatGPT in order.")
r = requests.post(f'https://api.telegram.org/bot{t}/sendMessage',
    json={'chat_id': c, 'text': summary}, timeout=15)
print("summary", r.status_code)
files = sorted(glob.glob('PHOENIXSCALPER_AUDIT_PART*.txt'))
for fp in files:
    with open(fp,'rb') as f:
        r = requests.post(f'https://api.telegram.org/bot{t}/sendDocument',
            data={'chat_id': c, 'caption': fp + ' - paste to ChatGPT'},
            files={'document': (fp, f, 'text/plain')}, timeout=120)
    print(fp, r.status_code)
print("DONE")
