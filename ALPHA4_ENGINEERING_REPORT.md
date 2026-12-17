# ALPHA 4 ENGINEERING REPORT (ALPHA4-E001, rev 2 — full implementation)
Branch: alpha4 | Lifecycle: RESEARCH | Verdict: READY FOR DRY RUN (pending Telegram token)

## 1. Executive verdict: READY FOR DRY RUN
Core + extended systems built, isolated, tested (171/171 green), paper-sim
validated with live fixed-risk fills. NOT production-ready by design.
Only open item: a NEW Telegram bot token (ALPHA4_* env empty by default —
bot exits non-zero until the user creates one via @BotFather). No capital,
no optimization, no mainnet path. Next: token → paper baseline ≥100 trades.

## 1b. Rev-2 additions (full implementation pass)
- Regime recorder (§11): rule-based BULL/BEAR/SIDEWAYS/VOLATILE/TRANSITION/
  UNKNOWN + confidence, point-in-time safe, persisted on state (17 tests).
- Reality-gap engine (§31): INSUFFICIENT/NORMAL/CAUTION/DEGRADING/HALT with
  documented priors; HALT on DD_RED or PF collapse at n≥100.
- Loss-cluster wired into governor: cluster≥0.8 elevates GREEN→YELLOW.
- Experiment registry (§33): append-only alpha4_experiments.jsonl (ALPHA4-X001…).
- Lifecycle transitions (§32): promote/demote via CMD channel within
  RESEARCH→…→RETIRED; PRODUCTION unreachable by stepping (manual release only).
- Correlation/factor (§13): explicit UNKNOWN betas + deterministic direction
  concentration (never fabricated).
- Validation/stress (§34–35): scripts/alpha4_validate.py — walk-forward OOS,
  block bootstrap, ruin probs, SL-cluster stress. Phoenix 419 result: 0/5
  positive folds, P(DD>30%)=0.926 (epoch evidence, not transferred to Alpha4).
- systemd unit fixed (DRY/TESTNET env, no demo path, no stale stake flag).
- Dashboard interface (§39): scripts/alpha4_status.py atomic JSON snapshot for
  the external web_dashboard (no cross-repo edits).
- Live proof: --once opened XRPUSDT + XLMUSDT shorts sized qty=0.20/stop-dist
  (notional $13.33 each varies by price — correct risk-at-stop semantics).

## 2. Repository findings
main @ ccd4bb5 (Phoenix 419 audit committed). Dirty-tree checkpoint pattern used:
audit artifacts committed first, then alpha4 branched. Live: 9 python processes
(Alpha3 runner+bot and siblings) left running per directive. No .db files —
state is JSON+CSV under dry_data/. `.env` has USE_LIVE=true (price feed) with
empty trade keys; safety is env+code, verified by tests.

## 3. Architecture (reuse > adapt > extend)
REUSED: K60/H100/TP3%/SL1.5% engine, 36-feature meta pipeline (purged KFold),
atomic ledger, kill/CB, chunk-close/orphan-sweep, signing/time-sync, dashboard
formatters, test isolation patterns.
ADAPTED (copy-adapt): alpha3_dry_runner.py → alpha4_dry_runner.py (identity,
paths, sizing, governor, paper-sim); tg_bot_alpha2.py → tg_bot_alpha4.py
(own token env, alpha4 state/cmd, governor display, no runner imports).
CREATED: risk-at-stop sizer, DD governor GREEN→BLACK, EV UNKNOWN stub,
portfolio capacity gate, loss-cluster score, ALPHA4-E001 epoch, 25 new tests.
UNSAFE (not copied): dual-venue order fan-out, compounding sizer, synthetic
walk, mainnet routing.

## 4. Files changed (branch alpha4 vs main)
- NEW: alpha4_dry_runner.py, tg_bot_alpha4.py,
  tests/test_alpha4_risk.py (19), tests/test_alpha4_telegram.py (6),
  ALPHA4_ENGINEERING_REPORT.md (this file)
- MODIFIED: tests/conftest.py (test-safe env pins), tests/test_risk_sizing.py
  (halt-disabled 10.0 locked + mechanism test), .env.template (ALPHA4_* vars),
  .gitignore (track alpha4 runner/tests sources; runtime dry_data/alpha4_* stays ignored)
- SHARED-MINIMAL: alpha3_dry_runner.py (pytest mutex bypass, AUDIT_MODE default
  False, current_drawdown zero-equity fix), tg_bot_alpha2.py (pytest mutex bypass)

## 5. Alpha 3 impact: NONE operational
Alpha3 behavior preserved: same engine/thresholds/paths; AUDIT_MODE defaults
False; halt-disabled 10.0 committed per explicit user directive (tests locked).
Proof: full Alpha3 suite green (129 tests incl. model consistency), live PIDs
unchanged, alpha3_state.json written only by the live runner (Alpha4 --once
wrote alpha4_state.json only; leftover .tmp cleaned).

## 6. Safety (GATE 1: PASS with one open item)
- Import-time fail-closed: RUN_MODE=DRY, TRADING_MODE=testnet, USE_LIVE false,
  FAPI==testnet futures — else sys.exit(2). Covered by test_dry_testnet_pinned.
- DEMO_LIVE forced False; TESTNET_LIVE requires ALPHA4_TESTNET_LIVE=true AND keys.
- Paper-sim verified: --once created alpha4_state.json (bot_id ALPHA4, gov GREEN).
- OPEN: single-instance mutexes bypass under pytest by design ('pytest' in
  sys.modules); production guard intact. New Telegram token not yet created.

## 7. Execution
Idempotent client IDs inherited; restart recovery (atomic save/load, reconcile
on startup, periodic orphan sweep, FLATTEN_ON_SHUTDOWN) reused verbatim and
retargeted. Exchange/local mismatch → NO NEW ORDERS (inherited + tested upstream).

## 8. Risk
RISK_FIXED_DOLLARS=$0.20 → stop distance → qty → notional → margin (tested:
leverage changes margin only). NO_COMPOUNDING (same qty at $10 or $100 equity).
MAX_OPEN=2 (was 8). Governor RED≥30% halts entries; BLACK=kill. Loss-cluster
score feeds governor display. Alpha3 halt-disabled (10.0) does NOT apply to
Alpha4 (independent RISK_DD_CRITICAL path + governor).

## 9. Ledger (ALPHA4-E001 schema)
alpha4_state.json (+trades/equity CSVs, kill log/flag, cmd channel) carries
bot_id/strategy_id/config_epoch/lifecycle/governor_state/loss_cluster_score.
log_trade rows add bot_id, strategy_id, config_epoch, risk_budget, governor_state.
MAE/MFE: NULL (Sept klines missing — same blocker as Phoenix audit).

## 10. Tests (actual runs, .venv python 3.12.8)
- `pytest -q` full: 171 passed, 0 failed, 0 skipped.
  - tests/test_alpha4_risk.py: 19 passed (identity, fixed-risk math,
    governor bands, EV UNKNOWN, capacity, env pins)
  - tests/test_alpha4_systems.py: 17 passed (regime, reality-gap, lifecycle,
    registry, betas, cluster→governor)
  - tests/test_alpha4_telegram.py: 6 passed (alpha4 paths, own token env,
    no runner imports, own mutex, missing-token exit)
  - Alpha3 regression: 129 passed (incl. test_alpha3_model_consistency 19)
- Command: `.venv\Scripts\pytest -p no:warnings --tb=short -q` (PYTHONPATH=.)

## 11. Known limitations
1. No Telegram token yet — bot exits until ALPHA4_* set (by design).
2. EV=UNKNOWN (no Alpha4 OOS baseline; Phoenix 419 not transferable across epochs).
3. Regime engine missing (only timeout-rate heuristic); governor is DD-only.
4. MAE/MFE NULL (kline gap).
5. MAX_OPEN=2 and $0.20 risk are starting values, not optimized.
6. out-of-band edit incident 2026-09-15 (RISK_DD_CRITICAL 1.00→10.0) — resolved
   by explicit user confirmation; file-watch discipline recommended.

## 12. Baseline (how Alpha4 earns evaluation)
Run DRY/TESTNET paper, FIXED_RISK, E001 config frozen. Collect ≥100 closed
trades with TP/SL+TIMEOUT mix (G1). Score: expectancy, PF, DD, governor states,
reality-gap (expected vs observed WR/PF/EV/DD). No threshold/TP/SL/H changes
until baseline + leakage re-audit on Alpha4 data.

## 13. Next step (smallest evidence-based experiment)
Create the new bot token (@BotFather → ALPHA4_TELEGRAM_BOT_TOKEN/CHAT_ID in
.env, never commit) → `python alpha4_dry_runner.py --once` → `/status` on the
new bot → 1-week paper observation. Then decide: keep E001 or propose E002
with hypothesis/mechanism/acceptance/rollback per change control.
