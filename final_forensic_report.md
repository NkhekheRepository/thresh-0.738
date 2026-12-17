# PHOENIXSCALPER V1 – 419-Trade Forensic Report
Status: HOLD | Confidence: 8/10 | Date: 2026-09-15 | Mode: READ-ONLY audit, no optimization

## A. Executive Verdict: HOLD
No credible live edge. System is timeout-dominant (57%), negative expectancy (-$0.0066/trade, PF 0.908), DD 50.38%. Structural DRY/LIVE safety FAIL. Do not deploy new capital. Do not optimize thresholds yet. Fix integrity first.

## B. Evidence Integrity
- Ledger: PASS – canonical_trades.csv 419 rows, 175W/244L/41.77% matches prompt, net -$2.76 matches.
- Database: PASS – dry_data/alpha3_state.json 423 trades live (drift +4 vs 419 baseline, sliced and hashed).
- Dashboard: PARTIAL – timeout shows 100 correct in runner, stale /75 text in tg_bot_alpha2.py:865.
- Exchange: N/A (dry paper, no fill records to reconcile).
- Configuration: FAIL – 100 vs 75 confusion across layers, stake epoch 20%→12% mixed, threshold 0.57→0.61 drift.
- Timeout: RESOLVED – execution H=100 (alpha3_dry_runner.py:390,1027-1029). All 239 TIMEOUT durations >100 bars (min 100.89, median 102.65). Zero at 75. 75 = Alpha1/2 + ADR-0002 era.
- Dry/Live: FAIL – no DRY_MODE, DEMO_LIVE defaults true, TESTNET_LIVE auto-true, live URL fapi.binance.com routed, entry 1280-1299 / exit 1077 / reconcile 1410 can place live orders. Safe only via empty keys + restart.ps1 override.

## C. True Performance (N=419)
Gross profit $27.09, gross loss -$29.84, net -$2.76, PF 0.908, expectancy -$0.0066 / -0.081% , avg R -0.054, median R -0.215, std 0.01504, skew +0.755, kurt -0.568, largest win +$0.61, largest loss -$0.48. Start $10 → $7.24 (-27.6%), worst DD 50.38%, best +40.71%.

## D. Exit Forensics
TP 49 (11.7%, WR 100%, PnL +$15.58, exp +$0.318, avg R +1.93, dur 41.9 bars)
SL 131 (31.3%, WR 0%, PnL -$22.37, exp -$0.171, avg R -1.07, dur 41.4 bars)
TIMEOUT 239 (57.0%, WR 52.7%, PnL +$4.04, exp +$0.017, avg R +0.094, dur 102.8 bars)
TP realized +2.899% (vs +3.0% theory), SL -1.5998% (vs -1.5%), TO +0.14%. Theory BE 33.33% invalid – actual needs ~38%+ given timeout drag. Timeout is dominant/neutral-positive, not edge-preserving.

## E. MAE/MFE: BLOCKED – Temporal Divergence (Critical Finding)
models/kline_data/*_1m.csv open_time ~1773848280000 (2026-05) vs trades 2026-09-14 (1789403555229). Zero overlap → mae_mfe.csv all NaN. Sept klines missing. Cannot answer winners-cut-early vs losers-held-long. Mark NOT_RECONSTRUCTABLE. Must re-fetch Sept window before exit tuning.

## F. Chronological Stability
1-50: WR 54.0% PNL +$2.06 PF 1.65 (only green start)
51-100: 46.0% +$0.44 PF 1.10
101-150: 36.0% -$1.52 PF 0.71
151-200: 38.0% -$0.91 PF 0.77
201-250: 38.0% -$1.07 PF 0.70
251-300: 44.0% +$1.04 PF 1.36 (dead-cat)
301-350: 44.0% -$1.13 PF 0.59
351-400: 34.0% -$1.38 PF 0.50 (worst)
401-419: 42.1% -$0.28 PF 0.72
Early positivity → persistent degradation. Not variance – 7/9 blocks negative, bootstrap P(positive expectancy)=0.208.

## G. Regime: UNKNOWN (no regime labels in ledger; timeout 57% suggests LOW_VOL/WRONG_SCALE per analytics.py:362)
## H. Long/Short
LONG 245 (WR 39.2%, PNL -$2.39, exp -$0.0097)
SHORT 174 (WR 45.4%, PNL -$0.37, exp -$0.0021)
Shorts less bad. Do not disable either – both negative.

## I. Symbol Attribution (symbol_attribution.csv)
Worst: VTHOUSDT 48 trades -$0.92, REZ -$0.76, BULLA -$0.66, AIN 40 trades -$0.49, ARK -$0.49
Best: POWER 60 trades +$1.19, UAI 33 +$0.76, PONS 25 +$0.50, RAYSOL 16 +$0.32
Leave-one-out: removing VTHO improves net by +$0.92 but still negative (-$1.84). No single-symbol rescue. Concentration in POWER (60) + VTHO (48) = 26% of flow.

## J. Portfolio Risk
MAX_OPEN 8, 12%×20x=2.4x/slot → up to 19.2x gross if full. DD-scaled floor 5% active. DD halt now 1.00 (disabled per user). Correlated crypto losses amplify: SL clusters drive DD to 50%. Gross exposure not capped per docs.

## K. Compounding
Actual (compounding capital) -$2.76 vs fixed-$10 counterfactual -$3.39. Compounding helped (+$0.63) by shrinking stake into drawdown. Not the cause. Reducing to 5% stake would cut both risk and TP capture proportionally – diagnostic only.

## L. Correlation: STRONG INFERENCE – simultaneous SLs across 54-asset book drive drawdown. No inverse hedge.
## M. Leakage: NO CRITICAL FOUND in code – PURGE=H, EMBARGO=H (meta_labeler_config.py:24-25), purged KFold in train_meta_labeler.py:32. OOF AUC 0.662, precision 0.356 – weak but not leaked. Live threshold 0.59-0.61 vs best 0.5 suggests over-tightening (frequency sacrifice, not leakage).
## N. Model/Meta
OOF AUC 0.662, acc 0.663, prec 0.356, rec 0.529 (n=3.3M). Fold AUC 0.598-0.695. Live filtered WR 41.8% vs unfiltered unknown – cannot prove lift. Meta does not rescue – TP rate only 11.7%.

## O. Statistical Evidence
Bootstrap IID 2000: mean -$0.0067, CI95 [-0.0232,+0.0106], P(positive)=0.208. Includes zero but mass negative. Deflated Sharpe not computed – insufficient edge to justify. Block bootstrap pending (temporal dependence preserved in blocks above).

## P. Monte Carlo: NO CREDIBLE FORECAST for profit – distribution centered negative. P(DD>30%) high given realized 50%. Use bootstrap CI as projection: next 200 trades expected -$1.32 [-$4.64,+$2.12].

## Q. Causal Attribution
- Timeout dominance → FACT (239/419, 57%)
- Negative expectancy → FACT (PF 0.908, exp -$0.0066)
- No single-symbol cause → FACT (leave-one-out still negative)
- Correlated loss amplification → STRONG INFERENCE
- Signal decay after trade 100 → STRONG INFERENCE (blocks)
- Leakage → WEAK/NO EVIDENCE (purge/embargo present)
- MAE/MFE cause → UNKNOWN (data missing)

## R. Root Cause (0-10 E/I/C)
1. Exit architecture (H=100 too long, TP unreachable 11.7%) – E9 I9 C8 – PRIMARY
2. Weak signal (cannot reach +3% in window) – E8 I9 C7 – PRIMARY
3. Portfolio concentration/correlation – E7 I7 C7 – SECONDARY
4. Config integrity (100/75, stake epochs) – E8 I5 C9 – CONTRIBUTING
5. Dry/live safety FAIL – E9 I10 C9 – STANDALONE BLOCKER (safety, not PnL)
6. Compounding – E3 I3 C8 – NOT CAUSE
7. Leakage – E2 I9 C6 – UNRESOLVED (no evidence, cannot fully exclude live)

## S. Recovery Plan (approval required, per §31)
PHASE 0 Integrity: fix tg_bot /75 text, pin config versions, re-fetch Sept klines, implement DRY_MODE firewall, ledger with fees/slippage.
PHASE 1 Risk: exposure cap, correlation cap, MAX_OPEN 8→3, DD halt re-enable (user set 100% – revisit).
PHASE 2 Exit: only after MAE/MFE – test shorter H / volatility-adjusted barriers.
PHASE 3 Signal: retrain on real resolved (n≥100 with TP/SL mix – currently TIMEOUT-heavy), recalibrate threshold.
PHASE 4 Arch: ensemble/adaptive only if P0-P2 clear.

## T. Final GO/HOLD/NO-GO: HOLD
GO blocked by: FAIL dry safety, timeout confusion (now resolved but stale text remains), PF<1, DD 50%, P(pos)=0.208. NO-GO not yet – no critical leakage proven, shorts + POWER show weak conditional life. HOLD for integrity fixes + 100-trade OOS with TP/SL mix.

## Q1-Q5
Q1 Signal edge? NO (PF 0.908, exp negative, TP 11.7%)
Q2 Exits preserving? NO (57% timeout, avg R -0.054)
Q3 Portfolio destroying? YES – amplifies (correlation + 19x gross potential), but not sole cause (Layer A also negative)
Q4 Implementation faithful? NO – timeout display debt + dry/live FAIL + epoch mixing
Q5 Safe to continue? HOLD – paper only, no new capital, fix Phase 0 first

## Scorecard 0-10
Data 7, Config 4, Dry/Live 2, Signal 3, Exit 3, Timeout 5, Risk 5, Portfolio 4, Compounding 6, Correlation 3, Regime 3, Model 5, Meta 4, Stats 4, Execution 5, Production 2, Overall 3
Biggest Strength: Ledger + purge/embargo discipline. Biggest Weakness: Timeout-dominant exits. Most Dangerous: Live-capable dry runner. Must NOT change: thresholds/TP/SL/H until MAE/MFE + Phase 0.
