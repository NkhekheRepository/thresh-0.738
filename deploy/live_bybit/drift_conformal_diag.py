"""Read-only diagnostic for four research concepts applied to thresh 0.738.

1. Autonomous concept-drift threshold determination
2. Concept-drift detection on candidate scores and realised outcomes
3. Coverage-constrained selective prediction via adaptive quantile thresholds
4. Selective conformal risk control (Clopper-Pearson upper bound)

IMPORTANT: this script NEVER changes META_THRESHOLD, the tune file, state, or
any order. It reads dry_data/alpha5_trades.csv (columns: time, probability,
pnl_pct, symbol, reason) and writes a report JSON for the operator.

Usage:
    python deploy/live_bybit/drift_conformal_diag.py
    python deploy/live_bybit/drift_conformal_diag.py --alpha 0.60 --delta 0.10
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DEFAULT_TRADES = ROOT / "dry_data" / "alpha5_trades.csv"
DEFAULT_OUT = ROOT / "dry_data" / "drift_conformal_report.json"


def load_trades(path: Path):
    rows = []
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        for r in csv.DictReader(fh):
            try:
                p = float(r.get("probability") or 0.0)
                pnl = float(r.get("pnl_pct") or 0.0)
            except Exception:
                continue
            if p <= 0:
                continue
            rows.append({
                "time": r.get("time") or "",
                "probability": p,
                "pnl_pct": pnl,
                "win": 1 if pnl > 0 else 0,
                "symbol": r.get("symbol") or "",
                "reason": r.get("reason") or "",
            })
    rows.sort(key=lambda x: x["time"])
    return rows


def cp_upper(k: int, n: int, delta: float) -> float:
    """Clopper-Pearson one-sided (1-delta) upper confidence bound on a rate."""
    if n <= 0:
        return 1.0
    if k >= n:
        return 1.0
    try:
        from scipy.stats import beta
        return float(beta.ppf(1.0 - delta, k + 1, n - k))
    except Exception:
        # normal fallback
        p = k / n
        z = 1.2815515655446004 if delta <= 0.10 else 1.6448536269514722
        return min(1.0, p + z * math.sqrt(max(p * (1 - p), 1e-9) / n))


def ks_stat(a, b) -> float:
    """Two-sample Kolmogorov-Smirnov D statistic (no scipy requirement)."""
    a = sorted(a)
    b = sorted(b)
    if not a or not b:
        return 0.0
    i = j = 0
    n1, n2 = len(a), len(b)
    d = 0.0
    while i < n1 and j < n2:
        if a[i] <= b[j]:
            i += 1
        else:
            j += 1
        d = max(d, abs(i / n1 - j / n2))
    return d


def quantile(sorted_vals, q: float) -> float:
    if not sorted_vals:
        return float("nan")
    if q <= 0:
        return sorted_vals[0]
    if q >= 1:
        return sorted_vals[-1]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trades", default=str(DEFAULT_TRADES))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--alpha", type=float, default=0.60,
                    help="selective-risk ceiling for conformal control (loss rate)")
    ap.add_argument("--delta", type=float, default=0.10,
                    help="confidence parameter: UCB is one-sided 1-delta")
    ap.add_argument("--blocks", type=int, default=250, help="rolling block size (trades)")
    ap.add_argument("--recent", type=int, default=2000, help="recent window for quantile thresholds")
    ap.add_argument("--bootstrap", type=int, default=500)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    rows = load_trades(Path(args.trades))
    if len(rows) < 50:
        print("not enough labelled trades:", len(rows))
        return 2

    n = len(rows)
    probs = [r["probability"] for r in rows]
    wins = [r["win"] for r in rows]
    rng = random.Random(args.seed)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": str(Path(args.trades)),
        "n_trades": n,
        "range": [rows[0]["time"], rows[-1]["time"]],
        "note": "read-only diagnostic; META_THRESHOLD is operator-only and unchanged",
    }

    # ---------------------------------------------------------------- 3. coverage-constrained adaptive quantile thresholds
    recent = rows[-args.recent:]
    recent_sorted = sorted(r["probability"] for r in recent)
    coverage_targets = [0.05, 0.10, 0.25, 0.50]
    cov = []
    for target in coverage_targets:
        th = quantile(recent_sorted, 1.0 - target)
        sel = [r for r in recent if r["probability"] >= th]
        cov.append({
            "coverage_target": target,
            "quantile_threshold": round(th, 5),
            "admitted": len(sel),
            "realised_coverage": round(len(sel) / len(recent), 4),
            "win_rate": round(sum(r["win"] for r in sel) / max(1, len(sel)), 4),
        })
    report["coverage_constrained_quantiles"] = {
        "window_trades": len(recent),
        "rows": cov,
    }

    # ---------------------------------------------------------------- 4. selective conformal risk control
    # Loss = 1 when the trade closes non-positive. For a threshold lambda, the
    # selected calibration set is {i: p_i >= lambda}; we keep the *lowest*
    # threshold whose one-sided (1-delta) Clopper-Pearson upper bound on the
    # selective loss rate is <= alpha (largest coverage that passes the bound).
    grid = sorted(set(round(quantile(sorted(probs), q), 4) for q in
                      (0.0, 0.5, 0.70, 0.80, 0.85, 0.90, 0.92, 0.94, 0.95, 0.96, 0.97, 0.98, 0.99)))
    grid = [g for g in grid if g > 0]
    conf_rows = []
    chosen = None
    for th in grid:
        sel = [r for r in rows if r["probability"] >= th]
        if not sel:
            continue
        k = sum(1 for r in sel if r["win"] == 0)
        nn = len(sel)
        u = cp_upper(k, nn, args.delta)
        ok = u <= args.alpha
        rec = {
            "threshold": th,
            "selected": nn,
            "coverage": round(nn / n, 4),
            "loss_rate": round(k / nn, 4),
            "ucb": round(u, 4),
            "passes": ok,
        }
        conf_rows.append(rec)
        if ok and chosen is None:
            chosen = rec
    conf_rows.sort(key=lambda x: x["threshold"])
    report["selective_conformal_risk_control"] = {
        "alpha": args.alpha,
        "delta": args.delta,
        "loss_definition": "1 if pnl_pct <= 0 else 0",
        "feasible": chosen is not None,
        "chosen_threshold": chosen["threshold"] if chosen else None,
        "chosen_coverage": chosen["coverage"] if chosen else 0.0,
        "grid": conf_rows,
        "interpretation": (
            "No threshold can certify selective loss rate <= alpha at this delta"
            if chosen is None else
            "Lowest threshold whose Clopper-Pearson UCB <= alpha; thresholds above it keep coverage smaller"
        ),
    }

    # ---------------------------------------------------------------- 1+2. drift detection + autonomous thresholds
    # (a) score-distribution drift: KS between the most recent block and the
    #     earlier reference pool; threshold calibrated autonomously by
    #     bootstrap resampling under the no-drift null (delete-one block).
    B = args.blocks
    last = rows[-B:]
    ref = rows[:-B]
    ref_scores = [r["probability"] for r in ref]
    last_scores = [r["probability"] for r in last]
    ks_obs = ks_stat(last_scores, ref_scores)
    null_ks = []
    for _ in range(args.bootstrap):
        sample = [ref_scores[rng.randrange(len(ref_scores))] for _ in range(B)]
        null_ks.append(ks_stat(sample, ref_scores))
    null_ks.sort()
    ks_thr = quantile(null_ks, 1.0 - 0.01)  # autonomous 99th percentile threshold
    p_val = sum(1 for x in null_ks if x >= ks_obs) / max(1, len(null_ks))

    # (b) calibration/outcome drift: |mean(prob) - win_rate| in the recent
    #     block vs the reference gap; autonomous threshold from binomial +
    #     score bootstrap of the reference pool.
    ref_meanp = sum(r["probability"] for r in ref) / len(ref)
    ref_wr = sum(r["win"] for r in ref) / len(ref)
    ref_gap = abs(ref_meanp - ref_wr)
    last_meanp = sum(r["probability"] for r in last) / len(last)
    last_wr = sum(r["win"] for r in last) / len(last)
    last_gap = abs(last_meanp - last_wr)
    null_gap = []
    for _ in range(args.bootstrap):
        sample_p = [ref_scores[rng.randrange(len(ref_scores))] for _ in range(B)]
        # draw binary outcomes with reference win rate (no calibration drift)
        sample_w = [1 if rng.random() < ref_wr else 0 for _ in range(B)]
        null_gap.append(abs(sum(sample_p) / B - sum(sample_w) / B))
    null_gap.sort()
    gap_thr = quantile(null_gap, 1.0 - 0.01)

    # (c) rolling block history for context
    blocks = [rows[i:i + B] for i in range(0, n - B + 1, B)]
    block_hist = []
    for i, blk in enumerate(blocks):
        mp = sum(r["probability"] for r in blk) / len(blk)
        wr = sum(r["win"] for r in blk) / len(blk)
        block_hist.append({
            "block": i + 1,
            "from": blk[0]["time"],
            "to": blk[-1]["time"],
            "n": len(blk),
            "mean_prob": round(mp, 4),
            "win_rate": round(wr, 4),
            "calibration_gap": round(abs(mp - wr), 4),
        })

    # quartile summary (score and outcome drift across the whole file)
    q = n // 4
    quart = []
    for i in range(4):
        seg = rows[i * q:(i + 1) * q] if i < 3 else rows[3 * q:]
        mp = sum(r["probability"] for r in seg) / len(seg)
        wr = sum(r["win"] for r in seg) / len(seg)
        quart.append({
            "quartile": i + 1,
            "n": len(seg),
            "mean_prob": round(mp, 4),
            "win_rate": round(wr, 4),
            "calibration_gap": round(abs(mp - wr), 4),
        })

    report["concept_drift"] = {
        "block_size": B,
        "score_drift_ks": {
            "observed_ks": round(ks_obs, 4),
            "autonomous_threshold_p99": round(ks_thr, 4),
            "bootstrap_p_value": round(p_val, 4),
            "drift_flag": ks_obs > ks_thr,
        },
        "calibration_gap_drift": {
            "reference_mean_prob": round(ref_meanp, 4),
            "reference_win_rate": round(ref_wr, 4),
            "reference_gap": round(ref_gap, 4),
            "recent_mean_prob": round(last_meanp, 4),
            "recent_win_rate": round(last_wr, 4),
            "recent_gap": round(last_gap, 4),
            "autonomous_threshold_p99": round(gap_thr, 4),
            "drift_flag": last_gap > gap_thr,
        },
        "quartiles": quart,
        "rolling_blocks": block_hist,
    }

    out = Path(args.out)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    except Exception as e:
        print("could not write report:", e, file=sys.stderr)

    # ---- human summary
    print("trades: %d  (%s .. %s)" % (n, rows[0]["time"][:10], rows[-1]["time"][:10]))
    print("\n[3] coverage-constrained adaptive quantile thresholds (last %d trades)" % len(recent))
    for c in cov:
        print("  coverage %4.0f%% -> p >= %.4f  realised %.1f%%  WR %.3f" % (
            c["coverage_target"] * 100, c["quantile_threshold"],
            c["realised_coverage"] * 100, c["win_rate"]))
    print("\n[4] selective conformal risk control (alpha=%.2f delta=%.2f)" % (args.alpha, args.delta))
    if chosen:
        print("  feasible: threshold=%.4f coverage=%.3f loss=%.3f ucb=%.3f" % (
            chosen["threshold"], chosen["coverage"], chosen["loss_rate"], chosen["ucb"]))
    else:
        print("  INFEASIBLE: no threshold certifies loss rate <= %.2f at delta=%.2f" % (args.alpha, args.delta))
        best = min(conf_rows, key=lambda x: x["ucb"]) if conf_rows else None
        if best:
            print("  best bound: th=%.4f coverage=%.3f loss=%.3f ucb=%.3f" % (
                best["threshold"], best["coverage"], best["loss_rate"], best["ucb"]))
    print("\n[1+2] concept drift (block=%d, autonomous p99 thresholds)" % B)
    ks = report["concept_drift"]["score_drift_ks"]
    print("  score KS: obs=%.4f thr=%.4f p=%.4f drift=%s" % (
        ks["observed_ks"], ks["autonomous_threshold_p99"], ks["bootstrap_p_value"], ks["drift_flag"]))
    gp = report["concept_drift"]["calibration_gap_drift"]
    print("  calibration gap: ref=%+.4f recent=%+.4f thr=%.4f drift=%s" % (
        gp["reference_mean_prob"] - gp["reference_win_rate"],
        gp["recent_mean_prob"] - gp["recent_win_rate"],
        gp["autonomous_threshold_p99"], gp["drift_flag"]))
    print("  quartile gaps:", ", ".join("Q%d=%+.3f" % (x["quartile"], x["mean_prob"] - x["win_rate"]) for x in quart))
    print("\nreport:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
