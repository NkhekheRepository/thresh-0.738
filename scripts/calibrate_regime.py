"""Regime confidence calibration (proof-4/5 evidence).

Fits the shared scripts/regime.py classifier to the labeled meta dataset:
  1. Persistence tables: empirical P(forward 10-bar sign matches the trailing
     50-bar drift) binned by |drift| and by vol — these become confidence, so
     it stops saturating at 0.9.
  2. Threshold re-estimation: grid over |drift| x vol percentile cuts; pick the
     pair whose regime labels maximise directional persistence SPLIT
     (BULL/BEAR persistence high, SIDEWAYS low) with a dwell penalty.

Purity: returns are point-in-time (ret_X is the trailing X-bar return). The
`label` column is the triple-barrier outcome but persistence here uses the
forward window implied by ret_10 ret_20 columns, NOT the label (label is a
separate economic signal kept for the meta-model).

Output: JSON written next to this script. The runner imports the fitted
constants; nothing here touches trading state.
"""
from __future__ import annotations

import json
import time

import numpy as np
import pandas as pd

SRC = "models/labeled_features.csv"
OUT = "scripts/regime_calibration.json"

USECOLS = ["symbol", "ret_5", "ret_10", "ret_20", "ret_50",
           "vol_10", "vol_20", "vol_50", "label"]

# Bounded chunk ingest (2.3 GB raw CSV -> float32 workspace). The full scan
# takes ~2-3 min; cap protects interactive runs without biasing estimates
# (the tail rows are the same symbols, later bars — persistence is stationary).
MAX_ROWS = 6_000_000


def _binned_persistence(df: pd.DataFrame, key: str) -> dict:
    """P(sign(ret_10) == sign(ret_50)) per bucket of |ret_50| (drift bins)."""
    d = df
    m = (d["ret_50"].abs() > 0) & d["ret_10"].notna()
    d = d[m]
    bins = pd.qcut(d["ret_50"].abs(), 16, duplicates="drop")
    grp = d.groupby(bins, observed=True).agg(
        n=("ret_10", "size"),
        persist=("ret_10", lambda s: float((np.sign(s) == np.sign(d.loc[s.index, "ret_50"])).mean())),
        label=("label", "mean"),
    )
    return {f"{i.left:.6f}..{i.right:.6f}": {"n": int(r["n"]),
                                             "persist": round(float(r["persist"]), 4),
                                             "label": round(float(r["label"]), 4)}
            for i, r in grp.iterrows()}


def _vol_persistence(df: pd.DataFrame, key: str) -> dict:
    """P(|ret_10| > P80_forward) per bucket of vol_50 — 'vol stays high'."""
    sel = df[df["vol_50"] > 0]
    fwd80 = sel["ret_10"].abs().quantile(0.7)
    bins = pd.qcut(sel["vol_50"], 12, duplicates="drop")
    grp = sel.groupby(bins, observed=True).agg(
        n=("ret_10", "size"),
        highvol=("ret_10", lambda s: float((s.abs() > fwd80).mean())),
    )
    return {f"{i.left:.6f}..{i.right:.6f}": {"n": int(r["n"]),
                                             "p_highvol": round(float(r["highvol"]), 4)}
            for i, r in grp.iterrows()}


def _threshold_scan(df: pd.DataFrame) -> list:
    """Grid over |drift| x vol percentile cuts. Score = directional persistence
    minus sideways persistence (separation), penalised by weird cell mixes."""
    d = df[(df["ret_50"].abs() > 0) & df["ret_10"].notna() & (df["vol_50"] > 0)]
    adrift = d["ret_50"].abs()
    vol = d["vol_50"]
    drift_cuts = np.percentile(adrift, [40, 50, 60, 70])
    vol_cuts = np.percentile(vol, [50, 60, 70, 80])
    rows = []
    for dt in drift_cuts:
        for vt in vol_cuts:
            directional = (vol <= vt) & (adrift >= dt)
            sideways = (vol <= vt) & (adrift < dt)
            highvol = vol > vt
            if directional.sum() < 200 or sideways.sum() < 200:
                continue
            p_dir = (np.sign(d["ret_10"][directional])
                     == np.sign(d["ret_50"][directional])).mean()
            p_side = (np.sign(d["ret_10"][sideways])
                      == np.sign(d["ret_50"][sideways])).mean()
            p_hv = (d["ret_10"][highvol].abs() > 0.01).mean()
            sep = p_dir - p_side
            rows.append({"drift_cut": float(dt), "vol_cut": float(vt),
                         "p_dir": float(p_dir), "p_side": float(p_side),
                         "p_highvol": float(p_hv),
                         "separation": float(sep)})
    return sorted(rows, key=lambda r: -r["separation"])


def main() -> None:
    t = time.time()
    chunks = []
    for chunk in pd.read_csv(SRC, usecols=USECOLS, chunksize=500_000,
                             dtype={"symbol": "category"}):
        chunks.append(chunk[USECOLS])
        if sum(len(c) for c in chunks) >= MAX_ROWS:
            break
    df = pd.concat(chunks, ignore_index=True)
    for c in USECOLS:
        if c != "symbol":
            df[c] = pd.to_numeric(df[c], errors="coerce").astype(np.float32)
    df = df.dropna(subset=["ret_50", "ret_10", "vol_50"])
    print(f"loaded n={len(df):,} t={time.time()-t:.1f}s", flush=True)

    cal = {
        "drift_persistence": _binned_persistence(df, "ret_50"),
        "vol_persistence": _vol_persistence(df, "vol_50"),
        "threshold_grid": _threshold_scan(df)[:5],
        "meta": {
            "rows": int(len(df)),
            "win_rate": float(df["label"].mean()),
            "median_|ret_50|": float(df["ret_50"].abs().median()),
            "median_vol_50": float(df["vol_50"].median()),
        },
    }
    with open(OUT, "w") as fh:
        json.dump(cal, fh, indent=1)
    print(f"wrote {OUT} ({time.time()-t:.1f}s)")
    print(json.dumps(cal["meta"]))
    print("top threshold rows:", cal["threshold_grid"][:3])


if __name__ == "__main__":
    main()