# Drift, adaptive quantile thresholds and conformal selective risk control

This document records how four research concepts were applied to the
**thresh 0.738** stack on 2026-12-17:

1. *Autonomous Concept Drift Threshold Determination* — a drift detection
   algorithm for machine learning in trading
2. *Coverage-Constrained Selective Prediction for Short-Horizon
   Cryptocurrency Event Contracts via Adaptive Quantile Thresholds*
3. *Selective Conformal Risk Control*

## Honest status first

The earlier documentation commit (`653ed9b`) adopted only general validation
hygiene from the quant-research-framework. None of these four methods existed
in the codebase: there was no `conformal` implementation, no calibrated drift
detector, and the 0.738 gate was (and remains) a static operator-set number.
This change adds them as a **read-only diagnostic** plus this documentation —
it does **not** modify the live gate, the tune file, the config, or any order.

- Script: `deploy/live_bybit/drift_conformal_diag.py`
- Input: `dry_data/alpha5_trades.csv` (3,383 scored closes, 2026-12-01 → 12-17)
- Output: `dry_data/drift_conformal_report.json` (local, not committed)
- Policy: `META_THRESHOLD` stays **0.738**. No auto-lowering, no auto-raising.
  Drift and risk-control results are decision support for the operator.

## How each concept maps to this system

| Concept | Problem it addresses here | Where it is applied | What it does **not** do |
|---|---|---|---|
| Autonomous concept-drift threshold determination | Is the candidate score distribution or calibration shifting beyond normal sampling noise? | `concept_drift.score_drift_ks` and `.calibration_gap_drift` in `drift_conformal_diag.py`; thresholds calibrated by bootstrap (99th percentile of the no-drift null), not a hardcoded constant | Does not retrain the model; does not change the gate |
| Drift detection for ML in trading | Two channels: score-distribution drift (KS) and calibration/outcome drift (`|mean(prob) − win_rate|`) | Rolling blocks of 250 trades, reference pool = all earlier trades, 500-resample bootstrap null | Not a tick-level feature drift monitor (orderbook/features not covered) |
| Coverage-constrained selective prediction via adaptive quantile thresholds | "If we want to admit the top X% of candidates, what probability cutoff does the recent score distribution imply?" | `coverage_constrained_quantiles`: empirical quantile of the last 2,000 scores at coverage 5/10/25/50% | Not a guarantee of profit; win rate is reported alongside |
| Selective conformal risk control | Distribution-free finite-sample upper bound on the selective loss rate at a threshold | `selective_conformal_risk_control`: loss `1[pnl_pct ≤ 0]`; for each threshold on a probability grid, Clopper-Pearson one-sided `(1−δ)` UCB; choose the lowest threshold whose UCB ≤ α | Does not guarantee out-of-sample validity after drift (exchangeability is broken — see below); fees not yet inside the loss definition |

## Measured results (run of 2026-12-17)

### 3. Coverage-constrained adaptive quantile thresholds (last 2,000 closes)

| Target coverage | Implied score threshold | Realised coverage | Win rate among admitted |
|---:|---:|---:|---:|
| 5% | 0.7452 | 5.0% | 0.360 |
| 10% | 0.7433 | 10.1% | 0.411 |
| 25% | 0.7394 | 25.4% | 0.407 |
| 50% | 0.7321 | 50.2% | 0.418 |

Reading: the fixed live gate **0.738** sits near the **25–30% coverage**
region of the recent score distribution. Raising the bar to the top 10% or 5%
does **not** improve realised win rate (0.360 at 5% vs 0.418 at 50%) — the top
of the score distribution has little ranking power for wins under the current
paper barriers. Adaptive quantiles give the operator a coverage dial, but the
data does not support tightening as an edge fix.

### 4. Selective conformal risk control (`α = 0.60`, `δ = 0.10`)

- Loss = `1` if `pnl_pct ≤ 0`, over the 3,383 scored closes.
- Grid of empirical quantile thresholds; UCB = Clopper-Pearson `1−δ` one-sided.
- **Feasible:** the lowest passing threshold is **0.7373**, coverage **30.1%**,
  selective loss rate **57.9%**, UCB **59.9%** (`≤ 0.60`).
- Below that threshold no set on the grid passes the bound; the best bound in
  the grid is UCB ≈ 0.60 at coverage ~30%.
- The live gate 0.738 is therefore *at* the conformal feasibility boundary for
  `α = 0.60`, and **no threshold certifies** a selective loss rate at or below
  the ≈ **57.6% break-even ceiling** implied by live TP +3% / SL −2% with
  ≈0.12%/trade fees (required win rate ≈ 42.4%). The best point estimate
  (57.9% loss at coverage 30.1%) is already marginally above it, and its UCB
  (59.9%) does not clear it. The data cannot certify profitability.
- Caveat: exchangeability. Calibration on all 3,383 closes and deployment on
  the next hours assumes the same distribution. The drift test below rejects
  that assumption, so the bound is a calibration-window bound, not a live
  guarantee. Re-run after any drift flag before trusting it.

### 1 + 2. Concept drift detection and autonomous thresholds (block = 250)

| Statistic | Observed | Autonomous threshold (bootstrap p99) | Flag |
|---|---:|---:|---|
| Score-distribution KS (last 250 vs earlier pool) | **0.4955** | 0.1065 | **DRIFT** (`p = 0.000`) |
| Calibration gap `|mean prob − win rate|` (last 250 vs earlier) | 0.3789 | 0.3955 | not flagged at p99 (but above the reference gap 0.3216) |

Quartile summary across 3,383 closes:

| Quartile | Mean predicted prob | Realised win rate | Calibration gap |
|---|---:|---:|---:|
| Q1 (Dec 01–06) | 0.7024 | 0.387 | +0.315 |
| Q2 (Dec 06–07) | 0.7163 | 0.401 | +0.315 |
| Q3 (Dec 07) | 0.7169 | 0.414 | +0.303 |
| Q4 (Dec 07–17) | 0.7285 | 0.358 | +0.370 |

Reading:

- **Score drift is real and large** — the recent score distribution differs
  from the earlier pool far beyond sampling noise. The mean score drifted up
  (0.702 → 0.729) while realised win rate drifted down (0.387 → 0.358).
- **Structural calibration gap** — raw model probabilities are 0.30–0.37
  above realised win rate under the paper barriers. This is the same
  barrier-mismatch issue recorded in `models/BARRIER_VERDICT.md`: the model
  was trained on `H=100 / TP 3% / SL 1.5%`, and its score is not a calibrated
  win probability for `H=2500 / TP 5.3% / SL 2.8%`. Recalibrating (isotonic /
  Platt / conformal) or retraining on the live barriers is the prerequisite
  for any threshold to mean what its value says.
- Horizon mismatch also matters for the adaptive quantile: the score
  distribution must be recomputed on the current window; the p99 drift
  threshold is sample-size aware because it comes from bootstrap resampling
  at the same block size.

## Operator workflow (no automatic changes)

```powershell
# read-only diagnostic; writes dry_data/drift_conformal_report.json locally
python deploy\live_bybit\drift_conformal_diag.py --alpha 0.60 --delta 0.10

# stricter confidence / lower risk ceiling:
python deploy\live_bybit\drift_conformal_diag.py --alpha 0.55 --delta 0.05
```

Suggested use:

1. Run the diagnostic daily or after any suspicious change in entry flow.
2. If `concept_drift.score_drift_ks.drift_flag` is true, treat the calibrated
   tree's probability scale as stale; do **not** read the threshold as a
   probability of winning.
3. If the operator wants to change the gate, change it via
   `dry_data/alpha5_tune.json` (clamped 0.50–0.80) after reviewing coverage
   and the conformal bound — never because a diagnostic "suggested" it.
4. Any model retrain/calibration adoption must be committed as an artifact with
   its barrier config and metrics, and the bundle seed updated accordingly.

## Relation to the validation roadmap

This addresses VALIDATION.md P1 items 5–6 partially (freezing the gate for OOS
shadow evaluation and adding overfitting statistics are still open):
implemented now are drift monitoring, adaptive quantile coverage mapping, and
a distribution-free selective-risk bound. Still absent: dense feature-level
drift (orderbook/features not in the CSV), fee-inclusive conformal loss
(`pnl_pct` is before exchange fees in the live comparison; use venue
`closed-pnl` fees for that), WFO evaluation of the gate, and DSR/PBO.

## References / concepts

- *Autonomous Concept Drift Threshold Determination* — adaptive quantile
  calibration of the drift statistic null distribution (applied above via
  bootstrap p99 at the monitored block size).
- *Coverage-Constrained Selective Prediction for Short-Horizon Cryptocurrency
  Event Contracts via Adaptive Quantile Thresholds* — coverage target → score
  quantile mapping (applied above).
- *Selective Conformal Risk Control* — one-sided distribution-free risk bound
  on a selected subset, via Clopper-Pearson / conformal UCB over a threshold
  family (applied above).
- Bailey & López de Prado (2014), *The Deflated Sharpe Ratio*;
  Bailey et al. (2017), *The Probability of Backtest Overfitting*.
- `models/BARRIER_VERDICT.md`, `leakage_audit.md`, `VALIDATION.md`.
