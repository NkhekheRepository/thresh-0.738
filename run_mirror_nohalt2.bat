@echo off
cd /d C:\Users\Nkhekhe\alpha_system
set ALPHA4_BYBIT_AUTOTRADE=true
set ALPHA4_SIGNAL_STATE=dry_data\alpha5_state.json
set ALPHA4_BYBIT_LEVERAGE=20
set ALPHA4_BYBIT_MARGIN_PER_LEG=0
set ALPHA4_BYBIT_MARGIN_BUFFER=0.30
REM OPERATOR 2026-12-15: per-leg ticket raised 12% -> 25% of equity.
set ALPHA4_BYBIT_PER_LEG_PCT=0.25
set ALPHA4_BYBIT_MAX_TOTAL_NOTIONAL=500
REM OPERATOR 2026-12-16: live TP 10% -> 6% -> 4% -> 3.5% -> 2.5% -> 2% -> 3% (SL stays 2%).
set ALPHA4_BYBIT_TP_PCT=0.03
set ALPHA4_BYBIT_SL_PCT=0.02
set ALPHA4_BYBIT_DD_HALT_PCT=1000000
set ALPHA4_EXTERNAL_CLOSED_TTL=900
REM OPERATOR 2026-12-14: freshness guard relaxed 120s -> 3600s at the operator's
REM request so paper legs that outlive their live counterpart can still be
REM mirrored. The economic protection is the 0.50% drift guard below, which is
REM unchanged: a late signal is only taken if price is still within 0.5% of the
REM signal entry. Revert to 120 to restore the strict behaviour.
set ALPHA4_MAX_SIGNAL_AGE_S=3600
set ALPHA4_MAX_ENTRY_DRIFT_PCT=0.005
.venv\Scripts\python.exe -u alpha4_bybit_mirror.py
