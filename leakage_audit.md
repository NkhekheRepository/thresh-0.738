# Leakage Audit
Verdict: NO CRITICAL FOUND (code-level)
- PURGE_BARS=H EMBARGO_BARS=H in scripts/meta_labeler_config.py:24-25 – correct horizon purge.
- purged_kfold_indices in scripts/train_meta_labeler.py:32 – purged KFold used.
- OOF metrics in models/meta_labeler_metrics.json: AUC 0.662 prec 0.356 rec 0.529 – weak not leaked (leaked would show AUC>0.85+).
- Threshold live 0.59-0.61 vs best 0.5 – over-tightening reduces frequency, not leakage.
- Gaps: live feature timing (orderbook cache 60s) not audited tick-level; universe survivorship (48-asset expansion 2026-09-12) needs survivorship check; HMM none. Mark WEAK/UNKNOWN for live timing.
- MAE/MFE blocked by temporal divergence – cannot exclude look-ahead in live execution path, but training purge is sound.
