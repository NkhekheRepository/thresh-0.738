"""Shared constants for the Alpha 3 meta-labeler pipeline.

All parameters match alpha3_dry_runner.py exactly — the meta-labeler
must label what the runner actually trades.

K note (2026-09-07): alpha3 moved K=40 -> K=60, H=75 -> H=100, TP 2.5% -> 3%,
 SL 2% -> 1.5% (user deploy; barrier stats H100 WR26.7% K60 best).
 K here now reflects the live runner. The canonical model artifact
 (models/meta_labeler.joblib) stores config.K=60, same retrain date.
 Verified feature set is K-independent; the retrain is required because the
 label/signal set (momentum direction) changes with K.
"""

K = 100           # momentum lookback (bars, spec default 100, operator 2026-10-07)
H = 100            # hold horizon (bars)
WARMUP = H + 10   # bars before first entry allowed (=110)
TP_PCT = 0.02      # OPERATOR 2026-10-07: TP 2.0% fleet standard (matches live WIN_PCT=0.02 in every active runner). Was 0.03 here while runners traded 2.0% - labels did not match the traded barrier.
SL_PCT = -0.015    # -1.5% stop-loss (matches runner LOSS_PCT / sl_price = entry*0.985)
FEE_RATE = 0.0005  # 0.05% taker fee per side (feeTier 0 LIVE USDⓈ-M)
INTERVAL_SEC = 60  # 1-minute bars
HOLDINGS = ['TRIAUSDT', 'QUSDT', 'MAGMAUSDT', 'TRADOORUSDT', 'APRUSDT', 'UAIUSDT', 'DOODUSDT', 'BULLAUSDT', 'JCTUSDT', 'ZECUSDT', 'RAYSOLUSDT', 'XRPUSDT', 'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'KOMAUSDT', 'VTHOUSDT', 'IOSTUSDT', 'BEATUSDT', 'OPENAIUSDT', 'SNXUSDT', 'SUIUSDT', 'XLMUSDT', 'PUMPUSDT', '1000PEPEUSDT', 'BMTUSDT', 'EIGENUSDT', 'HEIUSDT', 'LINKUSDT', 'RENDERUSDT', 'ROSEUSDT', 'XVGUSDT', 'ANTHROPICUSDT', 'HYPEUSDT', 'CRVUSDT', 'DASHUSDT', 'ARBUSDT', 'INJUSDT', 'DOGEUSDT', 'UNIUSDT', 'JUPUSDT', 'XMRUSDT', 'TAOUSDT', 'REZUSDT', 'FLOCKUSDT', 'ZESTUSDT', 'PONSUSDT', 'MARSCOINUSDT', 'PAXGUSDT', 'FILUSDT', 'MTLUSDT', 'ARKUSDT', 'AINUSDT', 'POWERUSDT']  # = ALPHA3_ASSETS (54) verbatim (2026-09-14): 48 prior + PAXG/FIL/MTL/ARK/AIN/POWER (traded but never labeled until now)

# Training parameters
PURGE_BARS = H        # purge gap between train/test (≥ label horizon)
EMBARGO_BARS = H      # embargo after test set to prevent leakage
N_SPLITS = 5          # purged K-fold splits
MIN_TRADES_PER_FOLD = 20  # minimum trades for a valid fold
RF_PARAMS = {
    'n_estimators': 50,
    'max_depth': 6,
    'min_samples_leaf': 50,
    'max_features': 'sqrt',
    'class_weight': 'balanced_subsample',
    'random_state': 42,
    'n_jobs': 1,  # 3GB box OOM-kills at n_jobs=2 on 2.3M-row 33-asset surface (2026-09-11); fitted model bit-identical given random_state=42 (parallelism only)
}
PROB_THRESHOLD_DEFAULT = 0.59  # meta-label: enter if P(win) > threshold (33-asset sweep 2026-09-12: +0.156%/trade @0.59; user decision)

# Additional constants for Telegram bot compatibility
LEVERAGE = 20
STAKE_PCT = 0.12
WIN_PCT = 0.04    # +4% take-profit (E-TP4 hot-swap; training labels still TP3%)
LOSS_PCT = -0.015 # -1.5% stop-loss

# Alpha 5 (ALPHA5-E001, 2026-09-16): Alpha3-engine clone, TP 5%, meta t=0.61.
# Additive only — every Alpha 3 constant above is untouched.
A5_K = 60
A5_H = 100
A5_TP_PCT = 0.02      # +2% take-profit; syncs the tg_bot_alpha5 display string with
                     # alpha5_dry_runner.WIN_PCT (operator 2026-10-05). Display-only —
                     # the live barrier is WIN_PCT in alpha5_dry_runner.py, not this.
A5_SL_PCT = -0.015    # -1.5% stop-loss (same as Alpha 3)
A5_WIN_PCT = 0.04     # +4% take-profit (E-TP4 hot-swap)
A5_LOSS_PCT = -0.015  # -1.5% stop-loss
A5_LEVERAGE = 20
A5_STAKE_PCT = 0.12
A5_PROB_THRESHOLD = 0.61  # meta-label: enter if P(win) > 0.61 (user decision)

# Alpha 6 (ALPHA6-E001, 2026-09-16): Alpha5 twin, meta t=0.63.
# Additive only — every Alpha 3 / Alpha 5 constant above is untouched.
A6_K = 60
A6_H = 100
A6_TP_PCT = 0.03      # +4% take-profit (E-TP4 hot-swap)
A6_SL_PCT = -0.015    # -1.5% stop-loss
A6_WIN_PCT = 0.04     # +4% take-profit (E-TP4 hot-swap)
A6_LOSS_PCT = -0.015  # -1.5% stop-loss
A6_LEVERAGE = 20
A6_STAKE_PCT = 0.12
A6_PROB_THRESHOLD = 0.63  # meta-label: enter if P(win) > 0.63 (user decision)

# Alpha 7 (ALPHA7-E001, 2026-09-16): search-winner synthesis — TP 3.5%, t=0.63,
# stake 9% x 20x paper / 4% live. Additive only — every Alpha 3/5/6 constant above is untouched.
A7_K = 60
A7_H = 100
A7_TP_PCT = 0.02      # +2% take-profit; syncs the tg_bot_alpha7 display string with
                     # alpha7_dry_runner.WIN_PCT (operator 2026-10-05). Display-only.
A7_SL_PCT = -0.015    # -1.5% stop-loss
A7_WIN_PCT = 0.035    # +3.5% take-profit
A7_LOSS_PCT = -0.015  # -1.5% stop-loss
A7_LEVERAGE = 20
A7_STAKE_PCT = 0.09
A7_PROB_THRESHOLD = 0.63  # meta-label: enter if P(win) > 0.63 (user decision)

# Alpha 8 (ALPHA8-E001, 2026-09-16): t=0.70 pooled-study winner — TP 5%,
# stake 6% x 20x. Provisional on n=29; re-run pooled study as ledgers grow.
# Additive only — every Alpha 3/5/6/7 constant above is untouched.
A8_K = 60
A8_H = 100
A8_TP_PCT = 0.03      # +4% take-profit (E-TP4 hot-swap)
A8_SL_PCT = -0.015    # -1.5% stop-loss
A8_WIN_PCT = 0.04     # +4% take-profit (E-TP4 hot-swap)
A8_LOSS_PCT = -0.015  # -1.5% stop-loss
A8_LEVERAGE = 20
A8_STAKE_PCT = 0.06
A8_PROB_THRESHOLD = 0.70  # meta-label: enter if P(win) > 0.70 (user decision)
