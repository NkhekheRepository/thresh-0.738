"""Read-only health snapshot for the live Alpha5 -> Bybit mirror stack.

Usage (from repo root, with the venv python):
    python deploy/live_bybit/verify_status.py
Prints facts only: no orders, no state writes.
"""
import hashlib, json, os, sys, time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
DRY = ROOT / 'dry_data'


def mtime_age(p):
    try:
        return round(time.time() - p.stat().st_mtime, 1)
    except Exception:
        return None


def jload(p, default=None):
    try:
        return json.loads(Path(p).read_text(encoding='utf-8'))
    except Exception:
        return default if default is not None else {}


print("== paths ==")
print("root      :", ROOT)
print("data dir  :", DRY, "exists" if DRY.exists() else "MISSING")

print("\n== config ==")
tune = jload(DRY / 'alpha5_tune.json')
print("alpha5_tune threshold :", tune.get('threshold'))
print("alpha5_tune updated_by:", tune.get('updated_by'))
print("kill flag present    :", (DRY / 'alpha5_kill.flag').exists())
mp = ROOT / 'models' / 'meta_labeler.joblib'
if mp.exists():
    h = hashlib.sha256(mp.read_bytes()).hexdigest().upper()
    art = {}
    try:
        import joblib
        art = joblib.load(mp)
    except Exception as e:
        art = {'error': str(e)}
    print("model sha256         :", h)
    print("model trained_on     :", art.get('trained_on') if isinstance(art, dict) else '?')
    print("model threshold      :", art.get('threshold') if isinstance(art, dict) else '?')
    print("model features       :", len(art.get('features') or []) if isinstance(art, dict) else '?')

print("\n== state files ==")
for name in ('alpha5_state.json', 'alpha4_bybit_mirror_state.json', 'alpha5_cmd.json', 'alpha5_tune.json'):
    p = DRY / name
    print("%-34s age=%ss" % (name, mtime_age(p) if p.exists() else 'MISSING'))

a5 = jload(DRY / 'alpha5_state.json')
print("\n== alpha5 (paper brain) ==")
print("trading_enabled:", a5.get('trading_enabled'), " kill_armed:", a5.get('kill_armed'))
print("equity         :", round(float(a5.get('equity', 0) or 0), 2))
print("open positions :", list((a5.get('open_positions') or {}).keys()))
print("total_trades   :", a5.get('total_trades'))

mir = jload(DRY / 'alpha4_bybit_mirror_state.json')
print("\n== mirror state ==")
print("paper_positions:", list((mir.get('paper_positions') or {}).keys()))
print("live_positions :", list((mir.get('live_positions') or {}).keys()))
print("actions        :", mir.get('actions'))
sync = mir.get('sync') or {}
print("in_sync        :", sync.get('in_sync'), " missing:", sync.get('missing_live'), " extra:", sync.get('extra_live'))
acct = mir.get('account') or {}
print("account        : equity=%s available=%s unrealized=%s" % (
    acct.get('equity'), acct.get('available'), acct.get('unrealized')))

print("\n== Bybit venue (read-only) ==")
try:
    import alpha4_bybit_mirror as m
    cfg, ad = m.build_adapter()
    eq = float(ad.get_equity()); av = float(ad.get_available_balance())
    ps = ad.get_positions() or []
    print("equity=%.2f available=%.2f open=%d" % (eq, av, len(ps)))
    for p in ps:
        raw = getattr(p, 'raw', {}) or {}
        e = float(p.entry_price or 0)
        tp = float(raw.get('takeProfit') or 0); sl = float(raw.get('stopLoss') or 0)
        print("  %-12s %-5s size=%s entry=%s upnl=%.4f tp%%=%.2f sl%%=%.2f" % (
            p.symbol, p.side, p.size, p.entry_price, float(p.unrealized_pnl or 0),
            100 * (tp / e - 1) if e and tp else 0.0,
            100 * (sl / e - 1) if e and sl else 0.0))
    now = datetime.now(timezone.utc)
    cut = datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp() * 1000
    r = ad._request('GET', '/v5/position/closed-pnl', params={'category': 'linear', 'limit': '100'}, signed=True) or {}
    sel = [x for x in (r.get('list') or []) if int(x.get('updatedTime') or 0) >= cut]
    gross = sum(float(x.get('closedPnl') or 0) for x in sel)
    fee = sum(float(x.get('openFee') or 0) + float(x.get('closeFee') or 0) for x in sel)
    print("closed today UTC: n=%d gross=%+.2f fees=%.2f net=%+.2f" % (len(sel), gross, fee, gross - fee))
except Exception as e:
    print("venue check failed:", str(e)[:200])
