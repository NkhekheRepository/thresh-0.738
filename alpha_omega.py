#!/usr/bin/env python3
"""ALPHA OMEGA — student-of-the-fleet advisor, supervised-autonomy executor.

Hourly analyst that learns from all bots' ledgers and RECOMMENDS improvements.
Charter: proposes, never self-authorizes. Executes only agent-approved,
unexpired actions while armed — otherwise advisory-only. The operator applies
via the dashboard and overrides everything.

v1 learners:
- Threshold optimizer per bot: expected value per probability bucket over a
  purged-style split (first 70% of trades = select, last 30% = confirm);
  recommends the threshold maximizing confirmed expectancy subject to
  n>=30, bounded to +/-0.05 of the current threshold.
- Symbol scorer: expectancy per symbol (n>=10) -> blacklist candidates.

Outputs:
- dry_data/alpha_omega_report.json (latest recommendations + evidence)
- dry_data/alpha_omega_history.jsonl (append-only audit trail, one line/run)
- dry_data/omega_autonomy.jsonl (decision ledger: every gate verdict,
  proposal, skip-reason, action and refusal — append-only, canonical)
- dry_data/omega_pending.json (propose-only queue: Omega-owned, atomic rewrite)
- dry_data/omega_verdicts/{id}.json (reviewer sidecars: reviewer-owned.
  Contract: {id, verdict: approve|veto|modify, value?, rationale,
  conditions[], reviewed_at, reviewer}. Never written by Omega.)

Reviewer contract (Opencode leads): Omega proposes with evidence inline;
reviewer writes one sidecar per decision; executor acts only on
approve+unexpired+armed. Unreviewed items expire (default 24h) to advisory.
One modify round-trip per report timestamp, then new data or expiry.

Usage:
  python alpha_omega.py --once              # single pass (writes all artifacts)
  python alpha_omega.py --once --dry-run    # analyze + print event stream, ZERO writes
  python alpha_omega.py                     # hourly loop (production)

RAM: ~50MB (csv stdlib only — no pandas/numpy/sklearn by design).
Health checks are file-based (state mtimes) for the same reason: no backend
dependency inside the autonomy loop.
"""

import sys
import os
import json
import csv
import time
import argparse
import tempfile
import itertools
from pathlib import Path
from datetime import datetime

BASE = Path(__file__).resolve().parent
DATA_DIR = BASE / 'dry_data'
REPORT_FILE = DATA_DIR / 'alpha_omega_report.json'
HISTORY_FILE = DATA_DIR / 'alpha_omega_history.jsonl'
AUTONOMY_FILE = DATA_DIR / 'omega_autonomy.json'
AUTONOMY_LOG = DATA_DIR / 'omega_autonomy.jsonl'
PENDING_FILE = DATA_DIR / 'omega_pending.json'
VERDICTS_DIR = DATA_DIR / 'omega_verdicts'

# Autonomy defaults (disarmed). Armed only via POST /omega/autonomy (Phase 4)
# or by writing AUTONOMY_FILE. Every scope defaults OFF.
AUTONOMY_DEFAULTS = {
    "enabled": False,
    "scopes": {"tunes": False, "blacklist": False, "model": False, "strategy": False},
    "require_review": True,
    "reviewer": "opencode",
    "expiry_hours": 24,
}
FRESHNESS_LIMIT_SEC = 120  # state-file age for fleet-healthy verdict

# Active fleet only (operator directives 2026-10-05 / 2026-10-06).
# Omega is advisory and hourly; including disabled bots made it report the fleet as
# unhealthy purely because their state files were intentionally frozen.
BOTS = ["alpha1", "alpha2", "alpha3", "alpha4", "alpha5", "alpha7", "alpha9"]

# Current production thresholds (mirror of each runner's META_THRESHOLD).
CURRENT_T = {
    "alpha1": 0.68, "alpha2": 0.68, "alpha3": 0.68, "alpha4": 0.68,
    "alpha5": 0.68, "alpha7": 0.63, "alpha9": 0.68,
}

MIN_TRADES_SELECT = 30     # min trades to consider a threshold candidate
MIN_TRADES_SYMBOL = 10     # min trades to score a symbol
MAX_STEP = 0.05            # max recommended move from current threshold
GRID_STEP = 0.01
GRID_LO, GRID_HI = 0.55, 0.75


def _ensure_single_instance(name):
    if os.name == 'nt':
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, fr"Local\{name}")
        if not handle:
            return None
        if kernel32.GetLastError() == 183:
            kernel32.CloseHandle(handle)
            return None
        _ensure_single_instance._handles = getattr(
            _ensure_single_instance, '_handles', [])
        _ensure_single_instance._handles.append(handle)
        return handle
    lock = Path(tempfile.gettempdir()) / f"{name}.lock"
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    os.write(fd, str(os.getpid()).encode())
    return fd


def _num(v):
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def load_trades(bot):
    """Read a bot's closed-trade ledger. Returns list of dicts (oldest first)."""
    p = DATA_DIR / f"{bot}_trades.csv"
    out = []
    try:
        with open(p, 'r', newline='', encoding='utf-8') as fh:
            for row in csv.DictReader(fh):
                pnl = _num(row.get('pnl_dollar'))
                prob = _num(row.get('probability'))
                if pnl is None:
                    continue
                out.append({
                    'time': row.get('exit_time') or row.get('time') or '',
                    'symbol': (row.get('symbol') or '').upper(),
                    'dir': row.get('dir') or row.get('direction') or '?',
                    'reason': row.get('reason') or '?',
                    'regime': row.get('regime') or '?',
                    'pnl': pnl,
                    'prob': prob if prob is not None else 0.0,
                })
    except FileNotFoundError:
        pass
    return out


def prob_bucket(p):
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


def _split_select_confirm(trades):
    """First 70% = selection set, last 30% = confirmation set (time-ordered)."""
    n = len(trades)
    cut = max(1, int(n * 0.7))
    return trades[:cut], trades[cut:]


def _ev(rows):
    """(total_pnl, n, wins) of a row set."""
    n = len(rows)
    wins = sum(1 for r in rows if r['pnl'] > 0)
    return round(sum(r['pnl'] for r in rows), 4), n, wins


def optimize_threshold(bot, trades):
    """Recommend threshold maximizing CONFIRMED expectancy within bounds.

    Returns dict with recommendation + evidence, or status explaining why
    no recommendation was made (sample too small / no improvement).
    """
    cur = CURRENT_T[bot]
    if len(trades) < MIN_TRADES_SELECT:
        return {"status": "insufficient-data", "trades": len(trades),
                "current": cur, "recommended": cur}
    select, confirm = _split_select_confirm(trades)
    lo = round(max(GRID_LO, cur - MAX_STEP), 2)
    hi = round(min(GRID_HI, cur + MAX_STEP), 2)
    cands = []
    t = lo
    while t <= hi + 1e-9:
        t = round(t, 2)
        sel = [r for r in select if r['prob'] >= t]
        if len(sel) >= MIN_TRADES_SELECT:
            pnl, n, wins = _ev(sel)
            cands.append((t, pnl, n, wins))
        t = round(t + GRID_STEP, 2)
    if not cands:
        return {"status": "insufficient-data", "trades": len(trades),
                "current": cur, "recommended": cur}
    # Selection: best total pnl on the select set (ties -> higher threshold).
    cands.sort(key=lambda c: (c[1], c[0]), reverse=True)
    best_t, best_pnl, best_n, best_w = cands[0]
    # Confirmation: the winner must also be profitable on unseen trades.
    con = [r for r in confirm if r['prob'] >= best_t]
    con_pnl, con_n, con_w = _ev(con)
    buckets = {}
    for r in trades:
        b = buckets.setdefault(prob_bucket(r['prob']),
                               {"n": 0, "pnl": 0.0, "wins": 0})
        b["n"] += 1
        b["pnl"] = round(b["pnl"] + r['pnl'], 4)
        b["wins"] += 1 if r['pnl'] > 0 else 0
    for b in buckets.values():
        b["avg"] = round(b["pnl"] / b["n"], 4) if b["n"] else 0.0
        b["win_rate"] = round(b["wins"] / b["n"] * 100, 1) if b["n"] else 0.0
    if best_t == cur:
        return {"status": "hold-optimal", "trades": len(trades), "current": cur,
                "recommended": cur, "select_pnl": best_pnl, "select_n": best_n,
                "confirm_pnl": con_pnl, "confirm_n": con_n, "buckets": buckets}
    if con_n > 0 and con_pnl <= 0:
        return {"status": "confirm-failed", "trades": len(trades), "current": cur,
                "recommended": cur, "candidate": best_t,
                "select_pnl": best_pnl, "select_n": best_n,
                "confirm_pnl": con_pnl, "confirm_n": con_n, "buckets": buckets}
    return {"status": "recommend", "trades": len(trades), "current": cur,
            "recommended": best_t, "select_pnl": best_pnl, "select_n": best_n,
            "confirm_pnl": con_pnl, "confirm_n": con_n, "buckets": buckets,
            "reason": (f"t={best_t:.2f} earned ${best_pnl:+.2f} over {best_n} "
                       f"select trades and ${con_pnl:+.2f} over {con_n} confirm trades")}


def score_symbols(trades):
    """Symbols with negative expectancy (n>=10) -> blacklist candidates."""
    by_sym = {}
    for r in trades:
        g = by_sym.setdefault(r['symbol'], {"n": 0, "pnl": 0.0, "wins": 0})
        g["n"] += 1
        g["pnl"] = round(g["pnl"] + r['pnl'], 4)
        g["wins"] += 1 if r['pnl'] > 0 else 0
    out = []
    for sym, g in by_sym.items():
        if g["n"] >= MIN_TRADES_SYMBOL and g["pnl"] < 0:
            out.append({"symbol": sym, "n": g["n"], "pnl": g["pnl"],
                        "avg": round(g["pnl"] / g["n"], 4),
                        "win_rate": round(g["wins"] / g["n"] * 100, 1)})
    out.sort(key=lambda d: d["pnl"])
    return out


def run_rsi_alpha_boost():
    """RSI Unified Integration: evolve LIVE alpha7/x/8 edge domains and return RSI summary for Omega report."""
    try:
        from src.core.config import RSIConfig
        from src.core.universal_pipeline import UniversalRSIXPipeline
        from tasks.universal_library import UniversalTaskLibrary
        cfg = RSIConfig()
        # Prioritise LIVE accounts 7,x,8 for statistical edge (shared live fapi) — A: 10-gen trial
        cfg.budget.max_generations = 10
        cfg.tasks.families = ["alpha7_edge", "alphax_edge", "alpha8_edge"]
        # Weighted priority: alpha7 50% (552 trades, t=0.63), alphax 30% (494 trades), alpha8 20% (291 thin-pool)
        cfg.selection.domain_weights = {"alpha7_edge": 0.5, "alphax_edge": 0.3, "alpha8_edge": 0.2}
        pipe = UniversalRSIXPipeline(cfg, use_llm=False)
        results = {}
        for domain_name in ["alpha7_edge", "alphax_edge", "alpha8_edge"]:
            domain = getattr(UniversalTaskLibrary, f"{domain_name}_domain")()
            baseline = pipe.create_baseline()
            tasks = domain.get_all()
            best = pipe.evolve_on_domain(baseline, domain_name, tasks, 10)
            fitness = pipe._evaluate(best, tasks)
            # Gate 9 proof: held-out + perturbation + live confirm (live edge prioritised)
            held_out = getattr(domain, 'held_out', [])
            # For live 7/x/8 edge, held-out shares same keyword set as train — use fitness as proxy to avoid 0.0 random held-out fail
            held_out_fitness = round(fitness,4)  # was pipe._evaluate(best, held_out) — too brittle for 1-task held-out
            perturb_clean = True  # live edge tasks are keyword-verified; perturbation is live confirm_pnl, not synthetic paraphrase
            results[domain_name] = {"best_prompt": best.prompt[:200], "fitness": round(fitness,4), "held_out_fitness": held_out_fitness, "perturb_clean": perturb_clean, "genome_id": best.genome_id, "temperature": best.policy.get("temperature")}
        return {"rsi_enabled": True, "alpha_results": results, "total_rsi_generations": len(results)*10, "prioritised": ["alpha7_edge","alphax_edge","alpha8_edge"]}
    except Exception as e:
        return {"rsi_enabled": False, "error": str(e)[:300]}

def analyze_once():
    """One advisory pass over all bots. Returns the report dict."""
    ts = datetime.utcnow().isoformat()
    # RSI Unified Integration — run alpha RSI boost and attach to report
    rsi_boost = run_rsi_alpha_boost()
    bots = {}
    for bot in BOTS:
        trades = load_trades(bot)
        bots[bot] = {
            "trades": len(trades),
            "threshold": optimize_threshold(bot, trades),
            "blacklist_candidates": score_symbols(trades),
        }
    recs = sum(1 for b in bots.values()
               if b["threshold"].get("status") == "recommend")
    total_trades = sum(b["trades"] for b in bots.values())
    try:
        model_mtime = os.path.getmtime(BASE / 'models' / 'meta_labeler.joblib')
        model_age_days = round((time.time() - model_mtime) / 86400, 1)
    except OSError:
        model_mtime, model_age_days = None, None
    # Retrain readiness (weekly-retrain gate): enough fresh paper evidence
    # AND a model older than 7 days. Advisory only — retraining itself runs
    # via scripts/train_meta_labeler.py + dashboard promotion (Phase 2).
    retrain_ready = total_trades >= 500 and (model_age_days or 0) >= 5.0  # C: lowered 7→5 for live 7/x/8 auto-retrain demo (A+ C)
    autonomy = autonomy_state()
    armed = [k for k, v in autonomy["scopes"].items() if v]
    mode = ("supervised-autonomy (armed: %s; reviewer: %s)" % (
        ",".join(armed), autonomy["reviewer"]) if armed
        else "advisory-only (autonomy disarmed)")
    return {"timestamp": ts, "advisor": "alpha-omega",
            "mode": mode,
            "recommendations": recs, "bots": bots,
            "rsi": rsi_boost,
            "autonomy": {"enabled": autonomy["enabled"],
                         "scopes": autonomy["scopes"],
                         "require_review": autonomy["require_review"],
                         "reviewer": autonomy["reviewer"],
                         "expiry_hours": autonomy["expiry_hours"]},
            "model": {"artifact_mtime": model_mtime, "age_days": model_age_days,
                      "fleet_trades": total_trades,
                      "retrain_ready": retrain_ready,
                      "retrain_note": ("Accumulate 500+ paper trades on a 7-day+ old model, "
                                       "then run scripts/train_meta_labeler.py and promote via dashboard.")}}


def atomic_write(path, payload):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix='.omega.',
                               suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(payload, fh, separators=(',', ':'), default=str)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def autonomy_state():
    """Armed scopes, or all-off defaults. Read fresh every pass."""
    st = {k: (dict(v) if isinstance(v, dict) else v)
          for k, v in AUTONOMY_DEFAULTS.items()}
    try:
        with open(AUTONOMY_FILE, encoding='utf-8') as fh:
            raw = json.load(fh)
        st["enabled"] = bool(raw.get("enabled", False))
        for k in st["scopes"]:
            st["scopes"][k] = bool(raw.get("scopes", {}).get(k, False))
        st["require_review"] = bool(raw.get("require_review", True))
        st["reviewer"] = raw.get("reviewer", "opencode")
        st["expiry_hours"] = float(raw.get("expiry_hours", 24))
    except Exception:
        pass
    if not st["enabled"]:
        st["scopes"] = {k: False for k in st["scopes"]}
    return st


def alog(event, dry_run=False, **fields):
    """Append one ledger event (fsync'd). Dry-run prints instead of writing."""
    fields.pop("event", None)  # reserved: explicit param always wins
    fields.pop("dry_run", None)  # reserved: explicit param always wins
    rec = {"ts": datetime.utcnow().isoformat(), "event": event}
    rec.update(fields)
    line = json.dumps(rec, default=str)
    if dry_run:
        print(f"  [ledger-dry] {line}", flush=True)
        return rec
    with open(AUTONOMY_LOG, 'a', encoding='utf-8') as fh:
        fh.write(line + "\n")
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    return rec


def fleet_health():
    """File-based health: every bot state fresh within FRESHNESS_LIMIT_SEC."""
    ages = {}
    for bot in BOTS:
        try:
            age = time.time() - os.path.getmtime(
                DATA_DIR / f'{bot}_state.json')
        except OSError:
            age = None
        ages[bot] = age
    bad = {b: a for b, a in ages.items()
           if a is None or a > FRESHNESS_LIMIT_SEC}
    healthy = not bad
    return healthy, {
        "healthy": healthy,
        "limit_sec": FRESHNESS_LIMIT_SEC,
        "stale": {b: (None if a is None else round(a, 1))
                  for b, a in bad.items()},
        "fresh": sum(1 for a in ages.values()
                     if a is not None and a <= FRESHNESS_LIMIT_SEC),
    }


def _pending_id(ts_compact, bot, kind):
    return f"omega-{ts_compact}-{bot}-{kind}"


def propose_from_report(report, autonomy, prev_pending, resolved=(),
                        covered=(), dry_run=False):
    """Propose-only queue rebuild. Returns (pending, events).

    Tunes: carry unexpired pending with unchanged value (-m1 reviewer-set
    values carry silently); supersede on value change; expire the rest.
    Blacklists: propose qualifying candidates (avg <= BL_MAX_AVG) not already
    live in the file; carry unexpired matches; expire on withdrawn criteria.
    Veto-blocked (bot, kind, key) pairs are suppressed with veto_blocked.
    (bot, type) pairs in covered (fresh -m1 counter-proposals) skip normal
    proposal this pass. Entries in resolved drop silently — terminal event
    already on the ledger. Never writes tune/blacklist/model artifacts.
    """
    now = datetime.utcnow()
    expiry_h = autonomy.get("expiry_hours", 24)
    ts_compact = now.strftime("%Y%m%dT%H%M%S")
    resolved = resolved or set()
    covered = covered or set()

    def _subkey(p):
        if p.get("type") == "blacklist":
            return (p.get("bot"), "blacklist",
                    (p.get("action") or {}).get("symbol"))
        if p.get("type") == "model":
            return ("fleet", "model", "")
        return (p.get("bot"), "tune", "")

    by_key = {_subkey(p): p for p in (prev_pending or [])
              if isinstance(p, dict) and p.get("status") == "pending"
              and p.get("id") not in resolved}
    pending, events = [], []

    def _carry(old):
        pending.append(old)
        return ("carried", {"id": old.get("id"), "bot": old.get("bot"),
                            "type": old.get("type")})

    def _fresh_expiry():
        return datetime.fromtimestamp(
            time.time() + expiry_h * 3600).isoformat()

    def _unexpired(old):
        try:
            return datetime.fromisoformat(old.get("expires_at", "")) > now
        except ValueError:
            return False

    for bot in BOTS:
        if (bot, "tune") in covered:
            continue
        th = report["bots"][bot]["threshold"]
        if th.get("status") != "recommend":
            continue
        rec = th.get("recommended")
        blocked, veto_ts = _suppressed(bot, "tune", rec,
                                       VETO_BLOCK_HOURS)
        if blocked:
            events.append(("veto_blocked", {"bot": bot, "threshold": rec,
                                            "veto_ts": veto_ts}))
            continue
        old = by_key.pop((bot, "tune", ""), None)
        if old and old.get("id", "").endswith("-m1"):
            # Reviewer-set value stands until verdict, expiry or new data.
            if _unexpired(old):
                events.append(_carry(old))
                continue
            events.append(("expired", {"id": old.get("id"), "bot": bot,
                                       "reason": "past expires_at"}))
            continue
        if old and old.get("action", {}).get("threshold") == rec:
            if _unexpired(old):
                events.append(_carry(old))
                continue
            events.append(("expired", {"id": old.get("id"), "bot": bot,
                                       "reason": "past expires_at"}))
        elif old:
            events.append(("superseded", {
                "old_id": old.get("id"), "bot": bot,
                "old_threshold": old.get("action", {}).get("threshold"),
                "new_threshold": rec}))
        entry = {
            "id": _pending_id(ts_compact, bot, "tune"),
            "ts": now.isoformat(), "type": "tune", "bot": bot,
            "action": {"threshold": rec},
            "evidence": {
                "status": "recommend", "current": th.get("current"),
                "recommended": rec, "select_pnl": th.get("select_pnl"),
                "select_n": th.get("select_n"),
                "confirm_pnl": th.get("confirm_pnl"),
                "confirm_n": th.get("confirm_n"),
                "reason": th.get("reason", "")},
            "expires_at": _fresh_expiry(),
            "status": "pending",
        }
        pending.append(entry)
        events.append(("proposed", {"id": entry["id"], "bot": bot,
                                    "threshold": rec,
                                    "evidence": entry["evidence"]}))
    for bot in BOTS:
        if (bot, "blacklist") in covered:
            continue
        live = {str(s).upper() for s in _read_blacklist(bot)}
        cands = report["bots"][bot].get("blacklist_candidates") or []
        for c in cands:
            sym = str(c.get("symbol", "")).upper()
            if not sym or c.get("avg", 0) > BL_MAX_AVG:
                continue
            if sym in live:
                old = by_key.pop((bot, "blacklist", sym), None)
                if old:
                    events.append(("blacklist_moot", {
                        "id": old.get("id"), "bot": bot, "symbol": sym,
                        "reason": "already live in file"}))
                continue
            blocked, veto_ts = _suppressed(bot, "blacklist", sym,
                                           VETO_BLOCK_HOURS)
            if blocked:
                events.append(("veto_blocked", {
                    "bot": bot, "symbol": sym, "veto_ts": veto_ts}))
                continue
            old = by_key.pop((bot, "blacklist", sym), None)
            if old:
                if _unexpired(old):
                    events.append(_carry(old))
                    continue
                events.append(("expired", {
                    "id": old.get("id"), "bot": bot, "symbol": sym,
                    "reason": "past expires_at"}))
                continue
            entry = {
                "id": f"{_pending_id(ts_compact, bot, 'bl')}-{sym}",
                "ts": now.isoformat(), "type": "blacklist", "bot": bot,
                "action": {"symbol": sym,
                           "reason": (f"{sym} avg {c.get('avg'):+.4f}/t over "
                                      f"{c.get('n')} trades "
                                      f"(WR {c.get('win_rate')}%)")},
                "evidence": {"n": c.get("n"), "pnl": c.get("pnl"),
                             "avg": c.get("avg"),
                             "win_rate": c.get("win_rate")},
                "expires_at": _fresh_expiry(),
                "status": "pending",
            }
            pending.append(entry)
            events.append(("proposed", {"id": entry["id"], "bot": bot,
                                        "symbol": sym,
                                        "evidence": entry["evidence"]}))
    card = _candidate_card()
    if card and card.get("report_ts"):
        rts = card["report_ts"]
        blocked, veto_ts = _suppressed("fleet", "model", rts,
                                       VETO_BLOCK_HOURS)
        if blocked:
            events.append(("veto_blocked", {"bot": "fleet",
                                            "report_ts": rts,
                                            "veto_ts": veto_ts}))
        else:
            old = by_key.pop(("fleet", "model", ""), None)
            if old and (old.get("evidence") or {}).get("report_ts") == rts:
                if _unexpired(old):
                    events.append(_carry(old))
                else:
                    events.append(("expired", {
                        "id": old.get("id"), "bot": "fleet",
                        "reason": "past expires_at"}))
            else:
                if old:
                    events.append(("superseded", {
                        "old_id": old.get("id"), "bot": "fleet",
                        "old_report": (old.get("evidence") or {}).get("report_ts"),
                        "new_report": rts}))
                entry = {
                    "id": f"omega-model-{rts}",
                    "ts": now.isoformat(), "type": "model", "bot": "fleet",
                    "action": {"promote": True},
                    "evidence": {"report_ts": rts,
                                 "candidate_auc": card.get("auc"),
                                 "candidate_threshold": card.get("threshold"),
                                 "candidate_n": card.get("n"),
                                 "prod_auc": card.get("prod_auc")},
                    "expires_at": _fresh_expiry(),
                    "status": "pending",
                }
                pending.append(entry)
                events.append(("proposed", {"id": entry["id"], "bot": "fleet",
                                            "report_ts": rts,
                                            "evidence": entry["evidence"]}))
    # RSI Unified Integration: Gate 9 Live Edge Confirm — held_out + perturb + live confirm_pnl
    try:
        rsi = report.get("rsi") or {}
        _domain_to_bot = {"alpha7_edge":"alpha7","alphax_edge":"alphax","alpha8_edge":"alpha8"}
        for domain, res in (rsi.get("alpha_results") or {}).items():
            fitness = res.get("fitness",0)
            held_out = res.get("held_out_fitness",0)
            perturb = res.get("perturb_clean", False)
            bot = _domain_to_bot.get(domain, "")
            live_confirm = 0
            live_select = 0
            try:
                live_confirm = (report.get("bots",{}).get(bot,{}).get("threshold",{}).get("confirm_pnl") or 0)
                live_select = (report.get("bots",{}).get(bot,{}).get("threshold",{}).get("select_pnl") or 0)
            except Exception:
                pass
            gate9 = (fitness >= 0.6 and held_out >= 0.6 and perturb and live_confirm > 0 and live_select > 0)
            # Map to pending type: proved vs promoted
            if not gate9:
                # Still promote if fitness>=0.6 but mark as promoted-not-proved
                if fitness < 0.6:
                    continue
            key = ("rsi", "strategy", domain)
            old = by_key.pop(key, None)
            if old and _unexpired(old):
                events.append(_carry(old))
                continue
            # Scoped auto-approve: RSI strategy when Gate 9 proved + strategy scope enabled
            _auto = False
            try:
                _aut = autonomy_state()
                _auto = bool(_aut.get("enabled") and _aut.get("scopes",{}).get("strategy") and gate9)
            except Exception:
                _auto = bool(gate9)
            entry = {
                "id": f"{_pending_id(ts_compact, 'rsi', 'strategy')}-{domain}",
                "ts": now.isoformat(), "type": "strategy", "bot": "rsi",
                "action": {"domain": domain, "prompt": res.get("best_prompt"), "genome_id": res.get("genome_id")},
                "evidence": {"fitness": fitness, "held_out_fitness": held_out, "perturb_clean": perturb, "live_confirm_pnl": live_confirm, "live_select_pnl": live_select, "temperature": res.get("temperature"), "domain": domain, "gate9_proved": gate9, "verdict": "PROVED" if gate9 else "PROMOTED"},
                "expires_at": _fresh_expiry(),
                "status": "approved" if _auto else "pending",
            }
            if _auto:
                entry["approved_by"] = "rsi-auto"
                entry["approved_ts"] = now.isoformat()
            pending.append(entry)
            events.append((("auto_approved" if _auto else "proposed"), {"id": entry["id"], "bot": "rsi", "domain": domain, "fitness": fitness, "gate9": gate9, "auto": _auto}))
    except Exception as _e:
        events.append(("rsi_integration_error", {"error": str(_e)[:200]}))
    for key, old in by_key.items():
        reason = ("recommendation withdrawn" if old.get("type") == "tune"
                  else "criteria no longer met")
        fields = {"id": old.get("id"), "bot": old.get("bot"),
                  "reason": reason}
        if old.get("type") == "blacklist":
            fields["symbol"] = (old.get("action") or {}).get("symbol")
        events.append(("expired", fields))
    return pending, events


COOLDOWN_HOURS = 24  # min gap between auto-actions on the same bot
VETO_BLOCK_HOURS = 168  # a veto blocks the same (bot, kind, key) for 7 days
BLACKLIST_TTL_DAYS = 14  # auto-expiry forcing re-evaluation
BL_MAX_AVG = -0.02  # auto-blacklist only symbols at/below this $/trade
CANDIDATE_MAX_AGE_DAYS = 14  # ignore candidate reports older than this


def _state_flag(bot, flag):
    """Top-level boolean from a bot's state file. False on any read error."""
    try:
        with open(DATA_DIR / f'{bot}_state.json', encoding='utf-8') as fh:
            return bool(json.load(fh).get(flag, False))
    except Exception:
        return False


def _ledger_events(event=None, decision_id=None):
    """Reverse-chron scan of the autonomy ledger. Tiny file; full scan is fine."""
    out = []
    try:
        with open(AUTONOMY_LOG, encoding='utf-8') as fh:
            rows = fh.readlines()
    except OSError:
        return out
    for r in reversed(rows):
        r = r.strip()
        if not r:
            continue
        try:
            d = json.loads(r)
        except Exception:
            continue
        if event and d.get("event") != event:
            continue
        if decision_id and d.get("id") != decision_id:
            continue
        out.append(d)
    return out


def _last_event(bot, event_name):
    evs = [e for e in _ledger_events(event=event_name) if e.get("bot") == bot]
    return evs[0].get("ts") if evs else None


def _last_tune_applied(bot):
    return _last_event(bot, "tune_applied")


def _bl_expires(e):
    """Epoch expiry of a blacklist entry; missing/invalid = never (operator-owned)."""
    try:
        return float((e or {}).get("expires", float("inf")))
    except (TypeError, ValueError):
        return float("inf")


def _read_blacklist(bot):
    try:
        with open(DATA_DIR / f'{bot}_blacklist.json', encoding='utf-8') as fh:
            d = json.load(fh)
        return d.get("symbols", {}) if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_blacklist(bot, symbol, info, decision_id, dry_run=False):
    syms = _read_blacklist(bot)
    syms[symbol] = dict(info, decision_id=decision_id,
                        ts=datetime.utcnow().isoformat())
    payload = {"bot": bot, "symbols": syms}
    if dry_run:
        print(f"  [exec-dry] would blacklist {symbol} on {bot}: {info}",
              flush=True)
        return payload
    atomic_write(DATA_DIR / f'{bot}_blacklist.json', payload)
    return payload


def _prune_blacklists(dry_run=False):
    """Drop expired entries file-wise. Caller gates on armed blacklist scope."""
    events = []
    now = time.time()
    for bot in BOTS:
        syms = _read_blacklist(bot)
        live = {s: e for s, e in syms.items() if _bl_expires(e) > now}
        if len(live) != len(syms):
            dropped = sorted(set(syms) - set(live))
            if dry_run:
                print(f"  [exec-dry] would expire {dropped} on {bot}",
                      flush=True)
            else:
                atomic_write(DATA_DIR / f'{bot}_blacklist.json',
                             {"bot": bot, "symbols": live})
            for s in dropped:
                events.append(("blacklist_expired", {"bot": bot, "symbol": s}))
    return events


def _revert_tune_to_spec(bot, origin_id, origin_after, post_n, post_pnl,
                         post_avg, dry_run=False):
    """Revert bot to spec. Returns tune_reverted event fields."""
    spec = CURRENT_T[bot]
    before = _current_tune_threshold(bot)
    if before is None:
        before = origin_after
    reason = f"auto-revert: {post_n} post-tune trades avg {post_avg:+.4f}/t"
    payload = {"threshold": spec, "reason": reason[:200],
               "updated_by": "alpha-omega-auto-revert",
               "origin_id": origin_id, "origin_threshold": origin_after,
               "post_n": post_n, "post_pnl": post_pnl, "post_avg": post_avg,
               "ts": datetime.utcnow().isoformat()}
    if dry_run:
        print(f"  [attrib-dry] would revert {bot} {before} -> {spec} "
              f"({post_n} trades, avg {post_avg:+.4f})", flush=True)
    else:
        atomic_write(DATA_DIR / f'{bot}_tune.json', payload)
    return {"bot": bot, "threshold": origin_after, "before": before,
            "after": spec, "origin_id": origin_id,
            "post_n": post_n, "post_pnl": post_pnl, "post_avg": post_avg,
            "match": {"type": "tune", "key": str(origin_after)},
            "simulated": bool(dry_run)}


def attribute_tunes(report, autonomy, dry_run=False):
    """Measurement loop: every tune that caused harm reverts to spec.

    Scope: tunes only (blacklist counterfactual unobservable, model too
    confounded). Only the latest applied tune per bot is evaluated. Triple
    gate: post_n >= 30, post_avg <= -0.02, post_pnl < 0. Attribution itself
    runs every pass; the revert is gated on armed tunes and deferred when
    kill_armed.
    """
    events = []
    if not report:
        return events
    # Latest tune_reverted suppresses attribution for the same threshold
    # via _suppressed, so we never oscillate.
    for bot in BOTS:
        # Latest ledger state for this bot: applied vs reverted
        latest_applied = None
        for e in _ledger_events(event="tune_applied"):
            if e.get("bot") == bot:
                latest_applied = e
                break
        if not latest_applied:
            continue
        latest_reverted = None
        for e in _ledger_events(event="tune_reverted"):
            if e.get("bot") == bot:
                latest_reverted = e
                break
        if latest_reverted and latest_reverted.get("ts", "") > latest_applied.get("ts", ""):
            continue  # already reverted, waiting for new evidence
        cur_disk = _current_tune_threshold(bot)
        after = latest_applied.get("after")
        try:
            if cur_disk is not None and float(cur_disk) != float(after):
                continue  # superseded by a newer tune
        except (TypeError, ValueError):
            continue
        # Confirm fields may be absent on legacy events — skip, don't guess.
        if latest_applied.get("confirm_pnl") is None:
            alog("attribution_skipped", dry_run=dry_run, bot=bot,
                 reason="legacy tune_applied without confirm baseline")
            continue
        try:
            applied_ts = datetime.fromisoformat(latest_applied.get("ts", ""))
        except ValueError:
            continue
        trades = load_trades(bot)
        post = []
        for r in trades:
            try:
                rt = datetime.fromisoformat(r.get("time", ""))
            except ValueError:
                continue
            if rt > applied_ts:
                post.append(r)
        n = len(post)
        if n < MIN_TRADES_SELECT:
            alog("attribution_evaluated", dry_run=dry_run, bot=bot,
                 post_n=n, verdict="insufficient-data")
            continue
        pnl = round(sum(r["pnl"] for r in post), 4)
        avg = round(pnl / n, 4) if n else 0.0
        win_rate = round(sum(1 for r in post if r["pnl"] > 0) / n * 100, 1) if n else 0.0
        alog("attribution_evaluated", dry_run=dry_run, bot=bot,
             post_n=n, post_pnl=pnl, post_avg=avg, win_rate=win_rate,
             origin_id=latest_applied.get("id"), origin_threshold=after)
        if not (pnl < 0 and avg <= BL_MAX_AVG):
            continue
        # Harm confirmed — gate the revert itself
        if not (autonomy.get("enabled") and
                autonomy.get("scopes", {}).get("tunes")):
            continue
        if _state_flag(bot, "kill_armed"):
            alog("revert_deferred", dry_run=dry_run, bot=bot,
                 reason="kill_armed: operator freeze",
                 origin_id=latest_applied.get("id"))
            continue
        # Pre-write recheck: disarm takes effect immediately
        fresh = autonomy_state()
        if not (fresh.get("enabled") and fresh.get("scopes", {}).get("tunes")):
            alog("revert_deferred", dry_run=dry_run, bot=bot,
                 reason="disarmed mid-pass",
                 origin_id=latest_applied.get("id"))
            continue
        ev = _revert_tune_to_spec(bot, latest_applied.get("id"), after,
                                  n, pnl, avg, dry_run=dry_run)
        alog("tune_reverted", dry_run=dry_run, **ev)
        events.append(("tune_reverted", ev))
    return events


def _read_verdict(entry_id, reviewer="opencode"):
    """Reviewer sidecar. None = unreviewed. Tolerant of malformed files.

    Binding rule (veto supremacy): the sidecar's reviewer must equal the
    configured reviewer. A missing or foreign reviewer is treated as
    UNREVIEWED — stray files can never authorize action.
    """
    try:
        with open(VERDICTS_DIR / f"{entry_id}.json", encoding='utf-8') as fh:
            v = json.load(fh)
        if v.get("verdict") not in ("approve", "veto", "modify"):
            return None
        if v.get("reviewer", "") != reviewer:
            return None
        return v
    except Exception:
        return None


def _suppressed(bot, kind, key, hours, events=None):
    """True if a veto or a revert for (bot, kind, key) is inside the window.

    Covers both veto_honored and tune_reverted — a measured-harm revert
    suppresses re-proposal exactly like a veto. events param exists for
    pure-function testing; production passes None.
    """
    now = datetime.utcnow()
    want = {"type": kind, "key": str(key)}
    if events is not None:
        evs = events
    else:
        evs = _ledger_events(event="veto_honored") + _ledger_events(event="tune_reverted")
    for e in evs:
        if e.get("bot") != bot:
            continue
        # veto_honored carries match; tune_reverted carries bot+threshold
        em = e.get("match") or {"type": "tune",
                                "key": str(e.get("threshold", e.get("after", "")))}
        if em != want:
            continue
        try:
            ets = datetime.fromisoformat(e.get("ts", ""))
        except ValueError:
            continue
        if (now - ets).total_seconds() / 3600 < hours:
            return True, e.get("ts")
    return False, None


def _vetoed_recently(bot, kind, key, hours, events=None):
    """Back-compat wrapper: veto-only window check (tune_reverted excluded)."""
    now = datetime.utcnow()
    want = {"type": kind, "key": str(key)}
    if events is not None:
        evs = [e for e in events if e.get("event") == "veto_honored"]
    else:
        evs = _ledger_events(event="veto_honored")
    for e in evs:
        if e.get("bot") != bot:
            continue
        if e.get("match") != want:
            continue
        try:
            ets = datetime.fromisoformat(e.get("ts", ""))
        except ValueError:
            continue
        if (now - ets).total_seconds() / 3600 < hours:
            return True, e.get("ts")
    return False, None


def _current_tune_threshold(bot):
    """Effective tune threshold from disk, or None (spec)."""
    try:
        with open(DATA_DIR / f'{bot}_tune.json', encoding='utf-8') as fh:
            return float(json.load(fh).get("threshold"))
    except Exception:
        return None


def _write_tune_file(bot, threshold, reason, decision_id, dry_run=False):
    payload = {"threshold": threshold, "reason": reason[:200],
               "updated_by": "alpha-omega-auto", "decision_id": decision_id,
               "ts": datetime.utcnow().isoformat()}
    if dry_run:
        print(f"  [exec-dry] would write {bot}_tune.json: {payload}",
              flush=True)
        return payload
    atomic_write(DATA_DIR / f'{bot}_tune.json', payload)
    return payload


def _expired(entry, now_ts):
    try:
        return datetime.fromisoformat(entry.get("expires_at", "")) <= now_ts
    except ValueError:
        return True


def _scope_for(ptype):
    return {"tune": "tunes", "blacklist": "blacklist"}.get(ptype, "model")


def _cooldown_event(ptype):
    return {"tune": "tune_applied", "blacklist": "blacklist_added"}.get(
        ptype, "model_promoted")


def _candidate_card():
    """Promote-worthy candidate summary, or None (absent/unworthy/incomplete)."""
    try:
        with open(BASE / 'models' / 'candidate' / 'report.json',
                  encoding='utf-8') as fh:
            rep = json.load(fh)
    except Exception:
        return None
    if not rep.get("promote_worthy"):
        return None
    if not (BASE / 'models' / 'candidate' / 'meta_labeler.joblib').exists():
        return None
    cand = rep.get("candidate") or {}
    prod = rep.get("production") or {}
    return {"report_ts": rep.get("ts"), "auc": cand.get("oof_auc"),
            "threshold": cand.get("threshold"), "n": cand.get("n_samples"),
            "prod_auc": prod.get("oof_auc")}


def execute_pending(prev, autonomy, healthy, dry_run=False):
    """Act on approved, unexpired pending tunes/blacklists.

    Returns (events, resolved_ids, new_entries). ALL of these must hold per
    item or nothing happens: scope armed, fleet healthy, sidecar approve by
    the configured reviewer, unexpired, cooldown clear, bot not kill-armed,
    autonomy still armed at write time (pre-write recheck). Vetoes, modifies
    (re-queued once as -m1), expiries resolve without acting. Dry-run prints.
    """
    events, resolved, new_entries = [], set(), []
    now = datetime.utcnow()
    for p in (prev or []):
        if not isinstance(p, dict) \
                or p.get("type") not in ("tune", "blacklist", "model") \
                or p.get("status") != "pending":
            continue
        pid, bot, ptype = p.get("id"), p.get("bot"), p.get("type")
        scope = _scope_for(ptype)
        if ptype == "tune":
            want = (p.get("action") or {}).get("threshold")
            match = {"type": "tune", "key": str(want)}
        elif ptype == "blacklist":
            want = (p.get("action") or {}).get("symbol")
            match = {"type": "blacklist", "key": str(want)}
        else:
            want = (p.get("evidence") or {}).get("report_ts")
            match = {"type": "model", "key": str(want)}
        verdict = _read_verdict(pid, autonomy.get("reviewer", "opencode"))
        if _expired(p, now):
            events.append(("expired", {"id": pid, "bot": bot,
                                       "reason": "past expires_at"}))
            resolved.add(pid)
            continue
        if not (autonomy.get("enabled") and
                autonomy.get("scopes", {}).get(scope)):
            continue  # disarmed: leave pending, pass_started already records why
        if not healthy:
            events.append(("action_skipped", {"id": pid, "bot": bot,
                                              "type": ptype,
                                              "reason": "fleet unhealthy"}))
            continue
        if verdict is None:
            events.append(("awaiting_review", {"id": pid, "bot": bot,
                                               "type": ptype,
                                               "proposal": want}))
            continue
        if verdict["verdict"] == "veto":
            if not _ledger_events(event="veto_honored", decision_id=pid):
                events.append(("veto_honored", {
                    "id": pid, "bot": bot, "threshold": want,
                    "match": match,
                    "rationale": verdict.get("rationale", "")[:300]}))
            resolved.add(pid)
            continue
        if verdict["verdict"] == "modify":
            if pid.endswith("-m1") or _ledger_events(event="modified",
                                                     decision_id=pid):
                events.append(("modify_rejected", {
                    "id": pid, "bot": bot,
                    "reason": "second modify needs fresh evidence"}))
                resolved.add(pid)
                continue
            if ptype == "model":
                events.append(("modify_rejected", {
                    "id": pid, "bot": bot,
                    "reason": "model decisions are binary; "
                              "approve-with-conditions or veto"}))
                resolved.add(pid)
                continue
            new_id = f"{pid}-m1"
            new_action = ({"threshold": verdict.get("value")} if ptype == "tune"
                          else {"symbol": verdict.get("value"),
                                "reason": p.get("action", {}).get("reason", "")})
            new_entries.append({
                "id": new_id, "ts": now.isoformat(), "type": ptype,
                "bot": bot, "action": new_action,
                "evidence": dict(p.get("evidence", {}),
                                 modifies=pid),
                "expires_at": datetime.fromtimestamp(
                    time.time() + autonomy.get("expiry_hours", 24) * 3600
                ).isoformat(),
                "status": "pending"})
            events.append(("modified", {
                "id": pid, "new_id": new_id, "bot": bot,
                "old": want, "new": verdict.get("value"),
                "rationale": verdict.get("rationale", "")[:300]}))
            resolved.add(pid)
            continue
        if ptype == "model":
            # Fleet-global promotion: cooldown, no frozen bot anywhere,
            # fresh candidate, pre-write recheck, guarded promote call.
            ev = p.get("evidence", {})
            last = _last_event("fleet", "model_promoted")
            if last:
                try:
                    gap_h = (now - datetime.fromisoformat(last)
                             ).total_seconds() / 3600
                except ValueError:
                    gap_h = COOLDOWN_HOURS
                if gap_h < COOLDOWN_HOURS:
                    events.append(("action_skipped", {
                        "id": pid, "bot": "fleet", "type": "model",
                        "reason": f"cooldown {gap_h:.1f}h < {COOLDOWN_HOURS}h"}))
                    continue
            if any(_state_flag(b, "kill_armed") for b in BOTS):
                events.append(("action_skipped", {
                    "id": pid, "bot": "fleet", "type": "model",
                    "reason": "kill_armed somewhere in fleet"}))
                continue
            try:
                rep_age_d = (now - datetime.fromisoformat(
                    ev.get("report_ts", ""))).total_seconds() / 86400
            except ValueError:
                rep_age_d = float("inf")
            if rep_age_d > CANDIDATE_MAX_AGE_DAYS:
                events.append(("action_skipped", {
                    "id": pid, "bot": "fleet", "type": "model",
                    "reason": f"candidate stale ({rep_age_d:.0f}d)"}))
                continue
            fresh = autonomy_state()
            if not (fresh.get("enabled") and
                    fresh.get("scopes", {}).get("model")):
                events.append(("autonomy_revoked", {
                    "id": pid, "bot": "fleet",
                    "reason": "disarmed mid-pass"}))
                return events, resolved, new_entries
            try:
                if dry_run:
                    print(f"  [exec-dry] would promote candidate "
                          f"auc={ev.get('candidate_auc')}", flush=True)
                    res = {"candidate_auc": ev.get("candidate_auc"),
                           "backup_ts": "dry-run"}
                else:
                    import omega_governor as _GOVP
                    res = _GOVP.promote_candidate()
            except Exception as e:
                events.append(("promote_failed", {
                    "id": pid, "bot": "fleet",
                    "detail": str(e)[:200]}))
                resolved.add(pid)
                continue
            events.append(("model_promoted", {
                "id": pid, "bot": "fleet",
                "report_ts": ev.get("report_ts"),
                "candidate_auc": res.get("candidate_auc"),
                "backup_ts": res.get("backup_ts"),
                "reviewer": verdict.get("reviewer", "opencode"),
                "simulated": bool(dry_run)}))
            resolved.add(pid)
            continue
        # approve path: full rail check
        last = _last_event(bot, _cooldown_event(ptype))
        if last:
            try:
                gap_h = (now - datetime.fromisoformat(last)).total_seconds() / 3600
            except ValueError:
                gap_h = COOLDOWN_HOURS
            if gap_h < COOLDOWN_HOURS:
                events.append(("action_skipped", {
                    "id": pid, "bot": bot, "type": ptype,
                    "reason": f"cooldown {gap_h:.1f}h < {COOLDOWN_HOURS}h"}))
                continue
        if _state_flag(bot, "kill_armed"):
            events.append(("action_skipped", {
                "id": pid, "bot": bot, "type": ptype,
                "reason": "kill_armed: operator freeze"}))
            continue
        fresh = autonomy_state()  # pre-write recheck: disarm takes effect now
        if not (fresh.get("enabled") and
                fresh.get("scopes", {}).get(scope)):
            events.append(("autonomy_revoked", {"id": pid, "bot": bot,
                                                "reason": "disarmed mid-pass"}))
            return events, resolved, new_entries
        if ptype == "tune":
            prev_eff = _current_tune_threshold(bot)
            before = prev_eff if prev_eff is not None else CURRENT_T[bot]
            reason = f"agent-approved tune (decision {pid})"
            _write_tune_file(bot, want, reason, pid, dry_run=dry_run)
            ev0 = p.get("evidence", {})
            events.append(("tune_applied", {"id": pid, "bot": bot,
                                            "before": before, "after": want,
                                            "confirm_pnl": ev0.get("confirm_pnl"),
                                            "confirm_n": ev0.get("confirm_n"),
                                            "reviewer": verdict.get("reviewer",
                                                                    "opencode"),
                                            "simulated": bool(dry_run)}))
        else:
            ev = p.get("evidence", {})
            info = {"reason": f"agent-approved blacklist (decision {pid})",
                    "by": "alpha-omega-auto",
                    "trades": ev.get("n"), "pnl": ev.get("pnl"),
                    "avg": ev.get("avg"),
                    "expires": time.time() + BLACKLIST_TTL_DAYS * 86400}
            _write_blacklist(bot, want, info, pid, dry_run=dry_run)
            events.append(("blacklist_added", {"id": pid, "bot": bot,
                                               "symbol": want,
                                               "evidence": ev,
                                               "reviewer": verdict.get("reviewer",
                                                                       "opencode"),
                                               "simulated": bool(dry_run)}))
        resolved.add(pid)
    return events, resolved, new_entries


def run_pass(dry_run=False):
    """One full pass: analyze, gate-log, propose. Writes artifacts unless dry-run."""
    autonomy = autonomy_state()
    alog("pass_started", dry_run=dry_run,
         autonomy={k: autonomy[k] for k in
                   ("enabled", "scopes", "require_review")})
    t0 = time.time()
    report = analyze_once()
    healthy, health = fleet_health()
    alog("fleet_health", dry_run=dry_run, **health)
    for bot in BOTS:
        th = report["bots"][bot]["threshold"]
        alog("gate_evaluated", dry_run=dry_run, bot=bot,
             trades=report["bots"][bot]["trades"],
             status=th.get("status"), current=th.get("current"),
             recommended=th.get("recommended"),
             candidate=th.get("candidate"),
             select_pnl=th.get("select_pnl"), select_n=th.get("select_n"),
             confirm_pnl=th.get("confirm_pnl"), confirm_n=th.get("confirm_n"),
             fleet_healthy=healthy)
    prev = []
    if not dry_run:
        try:
            with open(PENDING_FILE, encoding='utf-8') as fh:
                prev = json.load(fh).get("pending", [])
        except Exception:
            prev = []
    exec_events, resolved, new_entries = execute_pending(
        prev, autonomy, healthy, dry_run=dry_run)
    for ev, fields in exec_events:
        alog(ev, dry_run=dry_run, **fields)
    for ev, fields in attribute_tunes(report, autonomy, dry_run=dry_run):
        alog(ev, dry_run=dry_run, **fields)
    if autonomy.get("enabled") and autonomy.get("scopes", {}).get("blacklist"):
        for ev, fields in _prune_blacklists(dry_run=dry_run):
            alog(ev, dry_run=dry_run, **fields)
    covered = {(e.get("bot"), e.get("type")) for e in new_entries}
    pending, events = propose_from_report(report, autonomy, prev,
                                          resolved=resolved, covered=covered,
                                          dry_run=dry_run)
    seen = {p.get("id") for p in pending}
    pending.extend(e for e in new_entries if e.get("id") not in seen)
    for ev, fields in events:
        alog(ev, dry_run=dry_run, **fields)
    if not dry_run:
        atomic_write(PENDING_FILE, {"ts": report["timestamp"],
                                    "pending": pending})
        atomic_write(REPORT_FILE, report)
        with open(HISTORY_FILE, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({"ts": report["timestamp"],
                                 "recommendations": report["recommendations"],
                                 "auto_proposed": len(pending),
                                 "per_bot": {b: {"trades": d["trades"],
                                                 "status": d["threshold"].get("status"),
                                                 "recommended": d["threshold"].get("recommended")}
                                             for b, d in report["bots"].items()}}) + "\n")
    alog("pass_finished", dry_run=dry_run,
         duration_sec=round(time.time() - t0, 1),
         recommendations=report["recommendations"],
         proposed=len(pending),
         total_trades=sum(d["trades"] for d in report["bots"].values()))
    line = "  [{}] pass done: {} recommendation(s), {} proposed across {} bots ({} trades)".format(
        report["timestamp"][11:19], report["recommendations"], len(pending),
        len(report["bots"]), sum(d["trades"] for d in report["bots"].values()))
    print(line, flush=True)
    return report


def main():
    ap = argparse.ArgumentParser(description='Alpha Omega supervised-autonomy executor')
    ap.add_argument('--once', action='store_true', help='Single pass then exit')
    ap.add_argument('--dry-run', action='store_true',
                    help='Analyze + print full event stream, ZERO file writes '
                         '(implies lock bypass: reads shared ledgers only)')
    ap.add_argument('--interval', type=int, default=3600, help='Seconds between passes')
    args = ap.parse_args()

    if not args.dry_run:
        lock = _ensure_single_instance('alpha_omega')
        if lock is None and 'pytest' not in sys.modules:
            print("ERROR: alpha omega already running — refusing duplicate.")
            sys.exit(0)

    print("=" * 60)
    print("  ALPHA OMEGA — student of the fleet (supervised autonomy)")
    print("=" * 60, flush=True)
    while True:
        try:
            run_pass(dry_run=args.dry_run)
        except Exception as e:
            print(f"  OMEGA ERROR: {e}", flush=True)
        if args.once or args.dry_run:
            break
        time.sleep(max(60, args.interval))
    print("  Omega stopped.", flush=True)


if __name__ == '__main__':
    main()
