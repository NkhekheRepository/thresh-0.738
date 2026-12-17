"""Purged walk-forward evaluation of the meta-labeler against the LIVE barrier.

Reads models/rebar_study.parquet (built by rebar_build.py) and answers one
question: does a fresh model, fit on the exact bet the book places, rank
outcomes better than chance - and better than the model deployed today?

Protocol
  * expanding-window walk-forward, 5 folds over the time axis
  * PURGE: 2500 bars of 1m (41.7h) removed between train end and test start,
    because a label at train time looks up to 2500 bars into the future and
    would otherwise overlap the test window
  * metrics: AUC (ranking), plus EXPECTANCY BY DECILE on held-out rows, which
    is what actually decides deployment - AUC alone is not money
  * the deployed model is scored on the same test rows for a like-for-like
    comparison

Deployment gate (all must hold, else the script says DO NOT DEPLOY):
  * mean OOS AUC >= 0.55
  * top decile mean realized return > 0
  * top decile expectancy > bottom decile (real ordering, not noise)

Never writes the live artifact; the candidate is saved separately.
"""
import argparse
import json
import os

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import roc_auc_score

ROOT = r"C:\Users\Nkhekhe\alpha_system"
FEATS = ['ret_5', 'ret_10', 'ret_20', 'ret_50', 'rsi_7', 'rsi_14', 'macd',
         'macd_signal', 'macd_hist', 'vol_10', 'vol_20', 'vol_50', 'atr_14',
         'bb_pos', 'bb_width', 'range_ratio', 'close_position', 'vol_ratio_10',
         'vol_ratio_20', 'vol_ratio_50', 'vol_spike', 'price_vs_ma20',
         'price_vs_ma50', 'price_vs_ma100', 'price_vs_ma200', 'ma50_ma20_cross',
         'ma100_ma50_cross', 'trend_slope', 'consec_direction', 'hh_streak_5',
         'll_streak_5', 'momentum_accel', 'hour_sin', 'hour_cos', 'dow_sin',
         'dow_cos']
PURGE_MS = 2500 * 60_000


def decile_table(prob, ret, label, q=10):
    order = np.argsort(prob)
    chunks = np.array_split(order, q)
    rows = []
    for k, idx in enumerate(chunks):
        if len(idx) == 0:
            continue
        rows.append({
            "decile": k + 1,
            "n": int(len(idx)),
            "prob_mean": float(np.mean(prob[idx])),
            "tp_rate": float(np.mean(label[idx])),
            "exp_ret": float(np.mean(ret[idx])),
            "ret_sum_pct": float(np.sum(ret[idx]) * 100),
        })
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.join(ROOT, "models", "rebar_study.parquet"))
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--out", default=os.path.join(ROOT, "models", "meta_labeler_rebar.joblib"))
    args = ap.parse_args()

    df = pd.read_parquet(args.data)
    df = df.dropna(subset=["label", "ret"] + FEATS)
    df = df.sort_values("time").reset_index(drop=True)
    print(f"rows {len(df):,} | symbols {df['symbol'].nunique()} | "
          f"span {pd.to_datetime(df['time'].min(), unit='ms')} -> "
          f"{pd.to_datetime(df['time'].max(), unit='ms')}")
    print(f"base TP rate {df['label'].mean():.4f}")

    X = df[FEATS].to_numpy(np.float32)
    y = df["label"].to_numpy(np.int8)
    ret = df["ret"].to_numpy(np.float64)
    t = df["time"].to_numpy(np.int64)

    t0, t1 = t.min(), t.max()
    edges = [t0 + (t1 - t0) * (k / (args.folds + 1)) for k in range(1, args.folds + 1)]

    old = None
    try:
        art = joblib.load(os.path.join(ROOT, "models", "meta_labeler.joblib"))
        old = (art["model"], art.get("features") or FEATS)
        print("deployed model loaded for comparison")
    except Exception as e:
        print(f"deployed model unavailable: {e}")

    folds = []
    for k, e in enumerate(edges):
        test = (t >= e)
        train = (t < e - PURGE_MS)
        if k < args.folds - 1:
            test &= (t < edges[k + 1])
        if train.sum() < 5000 or test.sum() < 500:
            print(f"fold {k+1}: skipped (train {train.sum()}, test {test.sum()})")
            continue
        clf = RandomForestClassifier(
            n_estimators=400, min_samples_leaf=200, max_features="sqrt",
            n_jobs=-1, random_state=0)
        clf.fit(X[train], y[train])
        p = clf.predict_proba(X[test])[:, 1]
        auc = roc_auc_score(y[test], p)
        row = {
            "fold": k + 1,
            "train_n": int(train.sum()),
            "test_n": int(test.sum()),
            "test_base_rate": float(y[test].mean()),
            "auc": float(auc),
            "top_decile_exp": float(np.mean(ret[test][np.argsort(p)[-max(1, len(p)//10):]])),
            "bottom_decile_exp": float(np.mean(ret[test][np.argsort(p)[:max(1, len(p)//10)]])),
        }
        if old is not None:
            om, of = old
            oi = [FEATS.index(f) for f in of if f in FEATS]
            if len(oi) == len(of):
                try:
                    op = om.predict_proba(X[test][:, oi])[:, 1]
                    row["deployed_auc"] = float(roc_auc_score(y[test], op))
                except Exception as exc:
                    row["deployed_auc"] = f"err: {exc}"
        folds.append(row)
        print(f"fold {row['fold']}: train {row['train_n']:,} test {row['test_n']:,} "
              f"base {row['test_base_rate']:.3f} AUC {row['auc']:.4f} "
              f"topD {row['top_decile_exp']*100:+.3f}% botD {row['bottom_decile_exp']*100:+.3f}% "
              f"deployed_AUC {row.get('deployed_auc')}")

    if not folds:
        raise SystemExit("no usable folds")

    aucs = [f["auc"] for f in folds]
    dep = [f["deployed_auc"] for f in folds if isinstance(f.get("deployed_auc"), float)]
    print(f"\nmean OOS AUC: new {np.mean(aucs):.4f}"
          + (f" | deployed {np.mean(dep):.4f}" if dep else ""))

    # final decile table on the last fold (fully held out, newest regime)
    last = folds[-1]
    e = edges[last["fold"] - 1]
    test = (t >= e) if last["fold"] == args.folds else ((t >= e) & (t < edges[last["fold"]]))
    train = t < e - PURGE_MS
    clf = RandomForestClassifier(n_estimators=400, min_samples_leaf=200,
                                 max_features="sqrt", n_jobs=-1, random_state=0)
    clf.fit(X[train], y[train])
    p = clf.predict_proba(X[test])[:, 1]
    table = decile_table(p, ret[test], y[test])
    print("\nheld-out decile table (newest fold):")
    print(f"{'dec':>4} {'n':>7} {'prob':>7} {'TP%':>7} {'exp%':>8} {'sum%':>9}")
    for r in table:
        print(f"{r['decile']:>4} {r['n']:>7} {r['prob_mean']:.3f} "
              f"{r['tp_rate']*100:>6.1f}% {r['exp_ret']*100:>7.3f}% {r['ret_sum_pct']:>8.2f}%")

    # --- calibration: make the score mean P(TP before SL) ---
    # Isotonic fitted on PURGED out-of-sample predictions only, so the gate value
    # is an outcome probability, not an arbitrary number on a shapeless scale.
    oos_p, oos_y, oos_ret = [], [], []
    for e in edges:
        tr = t < e - PURGE_MS
        te = t >= e
        if tr.sum() < 5000 or te.sum() < 200:
            continue
        c = RandomForestClassifier(n_estimators=200, min_samples_leaf=200,
                                   max_features="sqrt", n_jobs=-1, random_state=0)
        c.fit(X[tr], y[tr])
        if len(np.unique(y[tr])) < 2:
            continue
        oos_p.append(c.predict_proba(X[te])[:, 1])
        oos_y.append(y[te])
        oos_ret.append(ret[te])
    calibrator = None
    calib_report = None
    if oos_p:
        from sklearn.isotonic import IsotonicRegression
        op = np.concatenate(oos_p)
        oy = np.concatenate(oos_y)
        calibrator = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0)
        calibrator.fit(op, oy)
        cp = calibrator.predict(op)
        calib_report = {
            "n": int(len(op)),
            "raw_mean": float(op.mean()),
            "cal_mean": float(cp.mean()),
            "actual_tp": float(oy.mean()),
            "brier_raw": float(np.mean((op - oy) ** 2)),
            "brier_cal": float(np.mean((cp - oy) ** 2)),
        }
        print(f"\ncalibration on {len(op):,} purged OOS rows: "
              f"brier {calib_report['brier_raw']:.4f} -> {calib_report['brier_cal']:.4f}")
        # what calibrated score does a candidate need for a 25% break-even bet?
        grid = np.linspace(0.30, 0.90, 61)
        cal_grid = calibrator.predict(grid)
        pick = None
        for g, pv in zip(grid, cal_grid):
            if pv >= 0.25:
                pick = float(g)
                break
        print(f"score mapping to P(TP)=25% break-even: {pick}")
        calib_report["breakeven_raw"] = pick

    gate_auc = float(np.mean(aucs)) >= 0.55
    gate_top = table[-1]["exp_ret"] > 0
    gate_order = table[-1]["exp_ret"] > table[0]["exp_ret"]
    verdict = "DEPLOY-CANDIDATE" if (gate_auc and gate_top and gate_order) else "DO NOT DEPLOY"
    print(f"\ngate: AUC>=0.55 {gate_auc} | top-decile>0 {gate_top} | "
          f"top>bottom {gate_order} -> {verdict}")

    report = {"rows": int(len(df)), "folds": folds, "mean_auc": float(np.mean(aucs)),
              "mean_deployed_auc": float(np.mean(dep)) if dep else None,
              "deciles": table, "verdict": verdict, "calibration": calib_report,
              "barrier": {"TP": 0.053, "SL": 0.028, "H": 2500, "fee": 0.0005}}
    with open(os.path.join(ROOT, "models", "rebar_report.json"), "w") as fh:
        json.dump(report, fh, indent=2)

    if verdict == "DEPLOY-CANDIDATE":
        joblib.dump({"model": clf, "features": FEATS,
                     "calibrator": calibrator,
                     "config": {"K": 60, "H": 2500, "TP_PCT": 0.053,
                                "SL_PCT": 0.028, "FEE_RATE": 0.0005},
                     "threshold": 0.5,
                     "trained_on": "rebar-study live-barrier relabel",
                     "holdout_auc": float(np.mean(aucs)),
                     "verdict": verdict}, args.out)
        print(f"saved candidate -> {args.out}")


if __name__ == "__main__":
    main()
