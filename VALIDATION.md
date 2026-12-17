# Validation & research hygiene

Documentation conventions and evaluation standards in this repo follow
[`DaruFinance/quant-research-framework`](https://github.com/DaruFinance/quant-research-framework)
(the readable reference half of a dual-engine walk-forward backtester). That
project answers one question: *does an apparent edge survive out-of-sample
evaluation under realistic frictions, or is it just fitting the past?* This file
applies the same standard to **thresh 0.738** and records, honestly, where the
live stack currently stands.

## What this is / what it isn't

**It is** the live-state snapshot of the Alpha 5 paper brain (meta gate 0.738)
mirrored onto Bybit V5 mainnet by `alpha4_bybit_mirror.py`, with the Alpha
Command Center front end and a clone-and-run bundle. It is executable and
venue-connected.

**It isn't:**

- **A validated edge.** The gate sits above the recent probability tail and
  7-day net PnL is negative after fees (see §3). No formal overfitting
  diagnostics (DSR/PSR/MinTRL/PBO) have been computed for it.
- **A walk-forward research result.** The 0.738 gate was chosen by operator
  discipline on observed history, not by a rolling re-optimisation with a
  locked OOS window.
- **Barrier-consistent.** The meta model was trained on `H=100` bars,
  `TP 3% / SL 1.5%`; the paper book trades `H=2500`, `TP 5.3% / SL 2.8%`.
  The gate scores a trade it never learned (see `models/BARRIER_VERDICT.md`).
- **Backtester-complete.** This repo does not include the QRF engine (WFO,
  DSR/PBO, bootstrap permutation, cross-engine parity). It includes the live
  system, the docs, and the gaps listed below.

## 1. Standard adopted from the reference framework

| Principle (reference framework) | How it appears here | Status |
|---|---|---|
| Strict no-look-ahead, enforced by invariant tests | Purged K-fold + embargo `PURGE_BARS = EMBARGO_BARS = H` in `scripts/train_meta_labeler.py`; code-level audit in `leakage_audit.md` | **Partial** — training purge sound; no Hypothesis-style bar-pollution property test on live `meta_features` / tape path; live orderbook cache timing unaudited tick-level; universe survivorship unchecked (flagged in `leakage_audit.md`) |
| Walk-forward optimisation (rolling / expanding) | Operator-selected static gate 0.738 (`dry_data/alpha5_tune.json`, clamped 0.50–0.80) | **Absent** for the live gate; model artifact reports a single holdout split (`holdout_auc 0.6584`, no OOF/fold metrics on the live MC-E001 artifact) |
| Realism controls: fees, slippage, funding, SL/TP intrabar | Bybit fees visible in `closed-pnl` (`openFee + closeFee`); funding cache feeds paper PnL; paper barriers checked per tick in `scripts/barrier.py`; venue brackets TP 3% / SL 2% | **Operational, not backtested** — fee-inclusive accounting added after an earlier forecast excluded fees; no slippage model for paper fills; paper TP/SL differ from live by design |
| Robustness / stress tests (fee shock, slippage shock, entry drift, volatility injection) | Entry drift guard `MAX_ENTRY_DRIFT_PCT=0.005`; `ALPHA4_BYBIT_MAX_TOTAL_NOTIONAL=500`; circuit breaker 3 losses / 50 bars | **Partial** — runtime guards only; no systematic stress scenarios |
| Overfitting statistics (DSR, PSR, MinTRL, MinBTL, PBO/CSCV) | Not computed | **Absent** — priority P1 |
| Concept-drift detection with autonomous thresholds | Read-only diagnostic `deploy/live_bybit/drift_conformal_diag.py`: score-distribution KS + calibration gap over 250-trade blocks, bootstrap p99 thresholds; applied in `docs/CONCEPT_DRIFT_CONFORMAL.md` | **Diagnostic only** — not wired to live gate/alerts; no feature-level (orderbook) monitor |
| Coverage-constrained selective prediction via adaptive quantile thresholds | Same script: empirical score quantiles at 5/10/25/50% coverage on the last 2,000 closes | **Diagnostic only** — operator decision support |
| Selective conformal risk control | Same script: Clopper-Pearson one-sided UCB over a threshold grid (loss = `pnl_pct ≤ 0`) | **Diagnostic only** — fees not in loss; exchangeability broken by detected score drift |
| Regime segmentation | Runner records `regime` / `regime_confidence` per entry; `scripts/regime.py` | **Recorded, not gated** — no per-regime performance evaluation of the gate |
| Cross-engine parity (Python ↔ Rust, `|Δ| ≤ 1e-3`) | Single Python implementation; paper↔venue reconciliation (`sync.in_sync`) in mirror state | **n/a** for research parity; operational reconciliation is file-based only |
| Reproducibility: pinned deps, seeded artifacts, one-command repro | `deploy/live_bybit/requirements-live.txt`, model sha256 `4F32F7D2…15A3`, tuned `alpha5_tune.json`, `bootstrap.ps1` + `verify_live.ps1` | **Live-state reproducible** — but the seeded model is the uncommitted working-tree artifact; HEAD holds a different 2026-09-14 model (`OOF AUC 0.6621`, 5 folds 0.598–0.695) |
| Explicit scope & limitations | This file, `deploy/live_bybit/LIVE_BOT_REFERENCE.md` §5, root `README.md` | **Adopted** |
| Concurrency / run safety | `dry_data/alpha4_bybit_mirror.lock` (pid + 120 s heartbeat), Alpha 5 named mutex, launcher fail-closed on missing `bybit_alpha4.env` | **Adopted** |

## 2. Evidence currently on disk

| Artifact | What it says |
|---|---|
| `models/meta_labeler.joblib` (live seed) | MC-E001 retrain; RF 50 trees depth 6 leaf 200; 36 features; `config K=60 H=100 TP 3% SL 1.5%`; `threshold 0.5` unused; `holdout_auc 0.6584` |
| `models/oos_validation_results.json` | Monthly OOS AUC 0.534–0.549 across 3 months at threshold 0.5 (100,732 samples each) — thin edge |
| `models/meta_labeler_metrics.json` | OOF AUC 0.662, precision 0.356, recall 0.529; weak, not leaked (`leakage_audit.md`) |
| `models/threshold_sweep_results.json`, `models/kh_tp3_sl15_results.json`, `models/mc_tp_sl_sweep*.json` | Sweep artifacts from earlier research; not tied to the current live barriers |
| `leakage_audit.md` | Verdict: no critical leakage found at code level; lists the open unknowns above |
| `models/BARRIER_VERDICT.md` | Structural barrier mismatch (2026-12-03), still open |
| Venue `closed-pnl` (7-day sample, 2026-12-10 → 17) | 488 closes; gross +$22.45, fees $23.71, **net −$1.26**; WR 41.8%, PF 0.86, netret/trade −0.120% |
| Venue `closed-pnl` (today, 2026-12-17 UTC) | 6 closes; gross +$15.89, fees $0.60, net +$15.29 — one day is not evidence |
| Gate tail check (last 4,000 `META-FILTER` evals) | max prob 0.704, p99 0.682, median 0.514; 0 passes ≥ 0.738; last `META-PASS` 2026-12-16 22:12 UTC |
| Realized payoff | avg win +1.37–1.87% vs 3% TP; avg loss −1.28–1.35% vs 2% SL; payoff 1.07–1.39 vs configured 1.5 |

## 3. How to read the result

- **Break-even win rate** (live TP 3% / SL 2%, fee ≈0.12%/trade of notional):
  ≈41% gross, ≈42.2% including fee drag. Observed 7-day WR 41.8% with PF 0.86
  and net −$1.26 on 488 closes — statistically indistinguishable from
  break-even at best, and negative after fees.
- **Multiple testing**: the threshold has been moved repeatedly (0.57 → 0.59 →
  0.61 → 0.725 → 0.738). Under a deflated Sharpe / MinTRL lens a moving gate
  on the same history is a selection mechanism; the current 0.738 is an
  operator risk choice, not an optimised parameter.
- **Ticket size**: 25% of equity/leg at 20× means a $15 account trades ~$0.64
  fees on a $0.60 gross day. Fee drag dominates small accounts; the mirror's
  `MAX_TICKET_MARGIN` knob (currently 0 = uncapped) is the right lever before
  scaling equity (pending operator decision).

## 3b. Drift & conformal diagnostics applied (2026-12-17)

`deploy/live_bybit/drift_conformal_diag.py` (read-only) computes, over the
3,383 scored paper closes 2026-12-01 → 12-17:

- **Score drift flagged**: KS = 0.4955 vs autonomous bootstrap p99 threshold
  0.1065 (`p = 0.000`); mean score rose 0.702 → 0.729 across quartiles while
  win rate fell 0.387 → 0.358.
- **Calibration gap structural**: mean predicted probability is +0.30 to +0.37
  above realised win rate in every quartile (barrier mismatch).
- **Adaptive quantile thresholds** (last 2,000 closes): 5% coverage → 0.7452
  (WR 0.360), 10% → 0.7433 (0.411), 25% → 0.7394 (0.407), 50% → 0.7321
  (0.418). The live gate 0.738 sits at ~25–30% coverage; tightening the top
  decile does not improve win rate.
- **Selective conformal risk control** (`α=0.60`, `δ=0.10`): lowest passing
  threshold 0.7373, coverage 30.1%, loss rate 57.9%, Clopper-Pearson UCB 59.9%.
  No threshold certifies the ≈57.6% break-even loss ceiling (TP 3% / SL 2%,
  ≈0.12%/trade fees).

Details and operator workflow: [`docs/CONCEPT_DRIFT_CONFORMAL.md`](docs/CONCEPT_DRIFT_CONFORMAL.md).
The gate remains operator-only at 0.738; the diagnostic never changes it.

## 4. Adoption roadmap

**P0 — correctness and honesty (before any claim of edge)**
1. Resolve barrier mismatch: retrain/relabel the meta labeler on the live
   barriers (`H=2500`, TP 5.3%, SL 2.8% paper; TP 3% / SL 2% live) or align
   paper barriers to the model. Record in an ADR under `docs/adr/`.
2. Decide the canonical model artifact (working-tree MC-E001 vs HEAD 2026-09-14)
   and commit it with its metrics.
3. Add a bar-pollution causality test on the live feature path (mirroring
   QRF `listings/lah_demo.py`: replace bars after index N with noise and assert
   pre-N signals unchanged) plus a survivorship check on the 211-symbol
   universe.
4. Make fee-inclusive net metrics the default in every report
   (`net = closedPnl − openFee − closeFee`).

**P1 — validation machinery**
5. Freeze the gate for an OOS shadow window and track its live precision /
   recall against realized outcomes before changing it again.
6. Implement DSR / PSR / MinTRL / MinBTL and bootstrap CI on trade expectancy
   (n=488 closes is far below MinTRL for a small edge).
7. Rolling / expanding walk-forward threshold evaluation on the barrier-matched
   label set; record each fold.

**P2 — robustness**
8. Fee/slippage/entry-drift stress scenarios and per-regime attribution.
9. PBO / CSCV across candidate thresholds.
10. Paper-fill slippage model so paper PnL tracks venue PnL.

## 5. Reproduction checklist (new machine)

```powershell
git clone https://github.com/NkhekheRepository/thresh-0.738.git alpha_system
cd alpha_system
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\bootstrap.ps1
notepad bybit_alpha4.env
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\start_live.ps1
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\verify_live.ps1
```

`bootstrap.ps1` verifies the model sha256, seeds the 0.738 tune file, and fails
if the import surface is broken. `verify_live.ps1` checks processes, state
freshness, gate, model sha, paper↔live sync, venue brackets, and fee-inclusive
PnL for today.

## 6. Reference

- DaruFinance, *quant-research-framework* (Apache-2.0):
  https://github.com/DaruFinance/quant-research-framework — WFO, robustness
  overlays, Monte Carlo diagnostics, DSR/PSR/MinTRL/MinBTL, PBO/CSCV, strict
  no-look-ahead property tests, cross-engine parity.
- Bailey & López de Prado (2014), *The Deflated Sharpe Ratio*.
- Bailey, Borwein, López de Prado & Zhu (2017), *The Probability of Backtest
  Overfitting* (PBO/CSCV).
