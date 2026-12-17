# Learnings

**Scope.** Consolidated engineering and quantitative lessons from the Alpha
program. These are the durable takeaways that should shape any future work. The
full OEOS lesson log lives in `~/.config/opencode/AGENTS.md`; this is the condensed
operational set.

---

## Engineering Lessons

1. **A running bot with 0 trades is a red flag.** Inspect the exit path, not the
   market. Both live runners showed flat equity for two days — dead exit code, not
   low event frequency.
2. **Machinery precedes edge.** A +2% TP crossing with zero recorded trades is a
   bug, never a market condition. Fix and verify the engine before judging signal.
3. **Single source of truth for config.** Every component imports `ALPHA3_ASSETS`
   and API base from `binance_config.py`; no hard-coded symbol lists.
4. **Tests are a gate, not a formality.** 27 automated tests encode the parity
   contracts (config, meta-labeler, features, labels, equity, demo-trader, runner
   helpers) and must stay green on every change.
5. **Version every change.** `git` tracks all source, docs, model, and metrics;
   runtime state and backups are untracked by design.

## Quant Lessons

6. **Significance ≠ tradeable event.** A t-stat of −31.8 produced 3 trades in 7
   months. Gate on event *frequency in the implementation*.
7. **Synthetic-backtest trap.** `pnl_dollars = 100000 * pnl_pct` inflates results
   identically for every strategy. Always verify position scaling.
8. **Fixed % barriers are decorative** at 5m/1m (≈0.5% hit rate; ~96% TIMEOUT).
   Diagnose exits and signal separately.
9. **Leverage amplifies existing PnL.** No edge × leverage = faster ruin; 100% MaxDD
   inevitable. Never apply leverage to a strategy with the 100%-notional bug.
10. **Walk-forward persistence closes the question.** 0/108 configs passed G1+G2;
    without the persistence gate, the best in-sample rank would have been a
    selection artifact.
11. **Kelly on real data says bet 0; on the bugged number says 35x.** The bugged
    distribution makes *any* sizing look like a money printer.
12. **Baselines and annualization must be causal and data-derived.** Leaky/constant
    baselines inflate the bar and produce absurd Sharpe.
13. **Self-certification is not evidence.** Deployment gates on execution evidence
    and OOS data, never in-repo "CERTIFIED" docs. Block on confirmed P0.

## 48-Asset Expansion Lessons (2026-09-12)

14. **Latency optimization is state-level, not code-level.** The 5s `/status`
    latency was caused by 200 full depth snapshots per symbol (multi-MB state
    bloat) × Telegram JSON serialization. Capping `ob_history` at 25 (model
    uses only 36 OHLCV features at `FEATURE_ORDER[:36]`) cut state size 8× and
    `/status` to <0.4s. Always profile state reads, not just compute.
15. **State-derived prices beat API calls for display.** `state_prices(state)`
    reads the last close from in-state `price_history` (≤1 runner cycle stale,
    display-only) — avoids a ~1.3s testnet round-trip on the `/status` critical
    path. Fallback to `get_prices()` only when history is empty (fresh boot).
16. **conftest TESTNET_LIVE=False is load-bearing.** Tests mock `DEMO_LIVE=False`
    but `TESTNET_LIVE=True` (from `.env` dev keys) still fires real testnet
    orders for fake symbols. Global mock in `conftest.py` prevents all exchange
    calls in test — no test may ever touch any exchange.
17. **Threshold 0.61 is precision over frequency.** 33-asset sweep showed
    +0.156%/trade in-sample at 0.61; live flow is ~p99.9+ (trade every few
    hours). 0.57 was breakeven; 0.61 trades less often but with tighter
    precision. User chose precision; this is a conscious tradeoff, not a bug.
18. **48-asset retrain on 3GB box needs memory discipline.** `MALLOC_ARENA_MAX=2`,
    `n_jobs=1`, stop runner before training (3GB RSS at peak). The 854k-sample
    48-asset dataset takes ~40min for 5-fold purged CV + final fit. First
    OOM-kill was from running features + runner simultaneously.

## A2 Half-Kelly Sizing Deploy (2026-09-14)

23. **The deployed 4.0x was near-full-Kelly — optimal only on paper.** Kelly on
    the 36-trade R-distribution (p=0.444, payoff 1.50R) gives f*=4.64x notional;
    the running 0.20x20=4.0x was essentially full-Kelly sizing on an n=36
    distribution whose WR CI (27-58%) spans breakeven. Full Kelly + uncertain
    edge = 47% realized DD. Half-Kelly (2.32x, deployed as 0.12x20=2.4x) keeps
    ~80% of the return (+11.1% vs +13.9% replay) for ~65% of the drawdown
    (28.5% vs 43.7%) and cuts 100-trade P(DD>50%) from 50% to ~10%.
24. **The installed systemd unit is a copy, not a symlink.** Editing
    `systemd/alpha3-dry-runner.service` and restarting changes nothing — the
    running unit is `~/.config/systemd/user/alpha3-dry-runner.service`
    (installed Sep 10 by `deploy.sh cp`). The first restart silently ran the
    OLD `--stake 0.20` (verified via `systemctl show -p ExecStart`). Deploy
    rule: cp + daemon-reload + restart, then verify `ExecStart` + migrate log
    + persisted `stake_pct` before declaring done.
25. **Stake migration is safe but lazy.** `load_state` migrates stake/lev
    in-memory (`stake 0.2->0.12, preserving DB 36t/$11.28`) while the old
    process's shutdown save briefly re-persists old values; the file converges
    on the new process's first full cycle save. Verify     the *file*, not just
    the log line — and expect a multi-minute lag (48-asset bootstrap).

## Testnet recvWindow Timestamp Fix (2026-09-13)

19. **Testnet and demo-fapi are different servers with different clocks.**
    `sync_binance_time()` synced against `demo-fapi.binance.com`, but testnet
    orders go to `testnet.binancefuture.com`. The cached offset from one server
    does NOT apply to the other — causing intermittent `recvWindow` timestamp
    errors on testnet leverage set and live close. Fix: separate
    `sync_testnet_time()` + `server_timestamp_testnet()` with its own offset.
20. **Server time sync must be periodic, not one-shot.** The original
    `sync_binance_time()` synced once at startup and cached forever. Over hours
    of runtime, even small clock drift accumulates past the recvWindow. Fix:
    re-sync every 30 minutes inside `server_timestamp()`.
21. **`_signed_get` in the runner was a hidden timestamp bug.** The reconcile
    and orphan sweep use `_signed_get('/fapi/v2/positionRisk')` which had its
    own raw `time.time()` + `recvWindow=10000` — completely independent of the
    centralized `sign_query` path. If this fails, the sweep can't even detect
    orphans. Fix: `_signed_get` now uses `server_timestamp_testnet()` + 50s
    recvWindow, same as the order path.
22. **Orphan positions survive a failed close.** Paper position was closed
    locally (SL booked), but both demo and testnet exchange legs were stranded.
    The periodic orphan sweep (`cycle % 60`) retries every ~10 minutes — but
    only if `_signed_get` works. The VTHOUSDT orphan (SHORT 67689) was closed
    on the next restart after the timestamp fix was deployed.

## BTC Regime Program + alpha4 Day-Gate OFF (2026-10-18)

26. **Check for a built-in operator override before patching a live runner.** alpha4's BTC
    day-gate already shipped with `dry_data/alpha4_edge_gate.json` (`{"enabled": false}` =
    always-armed, read fresh every cycle, deliberately separate from alpha_edge's
    `dry_data/edge_gate.json`). "Gate off" was a one-file flip: no code edit, no runner
    restart, alpha_edge's frozen forward sample untouched. Look for the fail-safe layering
    first.
27. **A live gate contaminates the sample it is meant to protect.** Measuring "do entries do
    better when BTC is down" while a live gate removes entries when BTC is up yields biased
    observations. The operator disabled alpha4's gate 2026-10-18 → both a4/a8 are ungated
    streams; the observer's pre-registered criteria (epoch 2026-10-18T15:06:45Z, 200/cohort,
    `docs/BTC_REGIME_OBSERVER_20261018.md`) now accumulate unbiased evidence. No automation
    before the verdict; findings feed the improvement loop via LEARNINGS +
    `docs/RECOMMENDATIONS.md`.
28. **Quiet ≠ broken — read the entry pipeline before touching thresholds.** alpha8's
    no-entry window (2026-10-18 ~13:39–15:00Z burst, then silence) was by design: meta gate
    0.71 rejected most candidates, the rare passes were fresh-claimed by sibling alpha5
    (shared book), and MAX_CONSEC=3 + 50-cycle cooldowns fired. Verified from logs; nothing
    changed. Threshold "fixes" without pipeline evidence would have been noise-chasing.
29. **Label windows by true span, not bar count.** The a4 gate window was 2160 bars and
    could span far more than 24h of wall clock when data is gappy — the observer recomputes
    the true trailing-24h from a continuous tape and can disagree with what the runner saw
    (disclosed on the page; fix deferred under the observation-only directive).
30. **The fleet TP-share gate failed both pre-registered checkpoints — it stays off.**
    Checkpoint-1 (n=101, 14:40Z) and checkpoint-2 (n=207, 15:56Z, watcher-frozen, audit PASS,
    no drift) both FAILED: at 200 closes the VETO cohort was *positive* (+$0.34, share 46.4%
    above the 42.86% breakeven) and the kept book flat (+$0.33). The backtest's "loss filter"
    framing did not reproduce on venue-true forward books. Rule applied: close the program at
    the pre-registered markers instead of re-framing criteria; shadow page stays read-only.
    (`docs/REGIME_GATE_REPORT_20261018.md` §7)
31. **Re-scoping a closed program = new pre-registration, not an edit.** After the fleet gate
    closed at 2/2 FAIL, the operator re-scoped the regime gate to alpha4+alpha8. The build was a
    *new* engine variant (fresh epoch 2026-10-18T16:09:15Z, same mechanics and constants, own
    artifacts + task + endpoint + page lead) while the fleet engine and its frozen checkpoints
    stayed untouched — both records stay clean and auditable side by side. Only the closed
    program's *UI* was demoted (collapsed expander) so the page leads with the active scope.
    (`docs/REGIME_GATE_REPORT_20261018.md` §10)
32. **A brake that is zeroed every cycle is not a brake — and a BOM-blind JSON reader silently
    disarms operator files.** The Oct-06 rebuilt books (α1 $20→$45.14→−$0.92, α2 $20→$76.88→−$0.01
    — both round-tripped to ≤$0 by Oct-13/15) show why: MAX_CONSEC=5/COOLDOWN=50 exists in the
    runners, but the master halt switch (owner 2026-09-29) zeroes `cooldown_remaining` every
    cycle and the kill switch is operator-armed only, so a short-squeeze cascade fired with no
    brake alive (2026-10-13 01:01Z: α1 29 straight losing closes in 16 min, GTCUSDT re-entered
    12×). ALPHA12-R001 added *local*, halt_control-independent brakes to α1/α2 — equity-floor
    pause (≤50% of peak equity, ≥$5 floor) + per-symbol 45-min block after 2 consecutive losses,
    all operator-switchable via `dry_data/alpha1_risk.json` / `alpha2_risk.json` read EVERY cycle.
    The same session proved the second lesson live: a PowerShell-written risk file (UTF-8 BOM)
    made `json.loads` throw and fall back to defaults *silently* — control-file readers now use
    `utf-8-sig` (risk + command files). Books archived to
    `dry_data/archive_alpha12_fresh_reset_20261018_191518/` and reset to fresh $20 bases.
    Verified live: pause → one notice → /start resume → reason auto-clear; floor drill on both
    bots. (`docs/ALPHA12_R001_20261018.md`) *Confidence: High.*
33. **A clone that copies constants but not mechanics is not a clone — and a poll-speed change
    can silently rescale time.** alpha8 was set up as an "a4 parameter clone" (K=100, H=150,
    TP 2.0%/SL 1.5%) but kept its own hold-age conversion: `elapsed_seconds // INTERVAL` (10s
    polls) instead of alpha4's dedicated `// BAR_SECONDS` (60). The same H=150 therefore means
    **25 minutes** of max hold on alpha8 vs **150 minutes** on alpha4 — a 6× difference created
    silently when the poll interval was sped up 60s → 10s. Symptom: 80% of alpha8 closes are
    flat timeouts (median |move| 0.42%, p90 1.01%) while alpha4 resolves 87% of its trades.
    Lesson: never tie strategy time units to loop cadence (use BAR_SECONDS/HOLD_SECONDS), and
    when cloning a bot verify *behavioral* parity (hold-time distribution, timeout share), not
    just config values. Fix DEPLOYED 2026-10-19 as ALPHA8-E005 (a8-only restart;
    equity preserved).
    (`docs/ALPHA8_TIMEOUT_DIAGNOSIS_20261019.md`) *Confidence: High.*
34. **Shrinking the ticket does not shrink the book — it changes what the book cap binds.**
    After α4 E016 moved from a fixed 25% stake (≈2.5× equity) to a DD-scaled 5% floor
    (≈0.5× equity), the 30× book-notional cap went from binding at ~12 legs to allowing
    ~42. A single boot-time signal cluster filled 21 legs, and the Bybit mirror (min-leg
    clamp $5.25) grew total live margin from ~25% to ~52% of the wallet. Lesson: when a
    sizing change is 5× smaller, re-derive the *count* limits (legs, book cap, mirror
    budget), not just the per-trade size — and check the mirror's aggregate, since its
    per-leg floor turns leg count into exposure. (`docs/ALPHA4_E016_20261020.md`)
    *Confidence: High.*
