# Recommendations

**Scope.** Forward-looking, prioritized recommendations. Each item states the
action, the rationale, and the confidence (High/Medium/Low per OEOS evidence
policy).

---

## P0 — Must do before any capital claim

1. **Reach the pre-registered sample (G1: n≥100).** Live n=18, all TIMEOUT.
   Continue the demo run until a TP/SL + TIMEOUT mix exists. *Confidence: High.*
2. **Keep Alpha 3 simulation-only.** No real-capital path until H1 gates pass on
   live data. *Confidence: High.*
3. **Add a live-vs-synthetic divergence alert.** Flag when realized WR diverges
   beyond ±10 pp from the synthetic ledger. *Confidence: High.*

## P1 — Strengthen evidence

4. **Retrain the meta-labeler on real (not synthetic) resolved trades** once n≥100,
   then re-measure lift on live data. *Confidence: Medium* (depends on G1).
5. **Instrument TP/SL hit-rate live.** Currently ~0% (all TIMEOUT); confirm
   barriers are reachable at the live granularity before trusting the filter.
   *Confidence: High.*
6. **Add walk-forward persistence on live closed trades** (rolling 100-trade
   windows) to detect regime decay. *Confidence: Medium.*

## P2 — Engineering hardening

7. **Property-based tests for the triple-barrier engine** (random price paths →
   assert exactly one exit, correct PnL sign). *Confidence: High.*
8. **Chaos test: kill the runner mid-trade**, assert state reload resumes and
   `price_path` backfill resolves open positions. *Confidence: High.*
9. **Centralize the idx-boundary contract** in one shared constant to remove the
   199/200 divergence fragility. *Confidence: Medium.*
10. **CI gate:** run `make test` on every commit; block merge on red. *Confidence: High.*

## P3 — Research directions (only if P0/P1 clear)

11. **Cross-sectional / funding-rate ranking** as a genuinely novel intake family
    (W7 closed the single-threshold variant). *Confidence: Low.*
12. **Fractionally-differentiated features** with purged CV on the live stream.
    *Confidence: Low.*
13. **Cost-sensitive meta-labeler** optimizing for risk-adjusted return, not raw
    WR. *Confidence: Medium.*

## BTC Regime Program (2026-10-18)

14. **Do not automate BTC-regime gating before the observer verdict.** Pre-registered:
    epoch `2026-10-18T15:06:45Z`, 200 entries/cohort, criteria C1–C4
    (`docs/BTC_REGIME_OBSERVER_20261018.md` §3). alpha4's gate is disabled so both streams
    accumulate unbiased. *Confidence: High.*
15. **Fleet TP-share gate: closed at 2/2 checkpoints.** Checkpoint-1 (n=101) and
    checkpoint-2 (n=207, watcher-frozen, audit PASS, no drift) both FAILED — at freeze the
    VETO cohort was *positive* (+$0.34, share 46.4% above breakeven), falsifying the gate's
    claim forward; veto stays OFF (`docs/REGIME_GATE_REPORT_20261018.md` §7). Reopen only
    with a new pre-registered hypothesis. *Confidence: High.*
16. **alpha4/alpha8-scoped regime gate: observe only, verdict at 100 scoped closes.** New
    pre-registered variant — same mechanics, fresh epoch `2026-10-18T16:09:15Z`, own
    artifacts + task (`docs/REGIME_GATE_REPORT_20261018.md` §10). No automation before its
    verdict; no retro edits to the stamped criteria. *Confidence: High.*
17. **alpha1/alpha2: brakes first, fresh $20 books now — signal changes only as
    pre-registrations.** Deployed 2026-10-18 (ALPHA12-R001): equity-floor auto-pause
    (≤50% of peak, ≥$5) + per-symbol 45-min block after 2 consecutive losses, per-bot
    operator-switchable risk files; sizing stays 0.25 × 10× per operator instruction.
    The dead books' per-trade edge was ≈ −0.06%/−0.09% net — sizing cannot rescue a
    negative edge, so the data-derived signal candidates (short-tilt — α2 shorts +$17.52
    vs longs −$37.55 —, 0.72–0.75 gate, symbol-expectancy filter, 10h/01h/04h session
    skip) enter only as single forward pre-registrations if attempted. Also: a1 ≈ a2
    trade-for-trade — treat as ONE bet or split them by direction to get a real A/B.
    (`docs/ALPHA12_R001_20261018.md`) *Confidence: High.*
18. **Stage-2 regime instruments: freeze taken, entry-time pilot live, alpha8 parity fix
    pending.** Scoped-gate checkpoint #1 frozen at n=136
    (`dry_data/gate_checkpoint_a48_n136_20261019_053429/`; next review marker n=200 — judge
    from stamped criteria only). The close-time classification is not tradeable, so the
    pre-registered entry-time pilot is live (`scripts/shadow_gate_a48_entry.py`, task
    `AlphaShadowGateA48Entry`, 2-min cadence): labels every new a4/a8 entry with the gate
    state at entry time, own verdict at 100 resolved entries; window engine validated
    136/136 against the close-time gate. Observation-only. Operator decision 2026-10-19: alpha8 hold-parity fix APPROVED +
    DEPLOYED as ALPHA8-E005 (`BAR_SECONDS` — its 150-bar hold was 25 min vs alpha4's
    150 min; a8-only restart, eq $21.20 preserved; `docs/ALPHA8_TIMEOUT_DIAGNOSIS_20261019.md`
    deployment log). (`docs/REGIME_GATE_REPORT_20261018.md` §11)
    *Confidence: High.*

19. **α4 E016: a8-parity compounding deployed — leg breadth and mirror margin are the
    watch items.** Operator directive 2026-10-20 ("a4 compounding should be the same as
    a8"): α4's NOTIONAL path no longer forces `base=NOTIONAL_STAKE_PCT`; stake is
    DD-scaled (25% at peak → 5% floor at ≥4% DD) and sizes on realized capital, matching
    α8. Deployed 2026-10-20 15:15Z via unified restart; first tickets $2.097 = 0.5 ×
    $4.19 capital. Consequences now visible: (a) with the 5× smaller ticket the 30× book
    cap stops binding, so a boot-time signal cluster filled 21 legs (effective ceiling
    ~42 vs ~12); (b) the Bybit mirror's $5.25 min-leg clamp makes total live margin scale
    with leg count — 18 legs ≈ 52% of the $18.26 wallet vs the 25% design budget. Fleet
    halts are OFF by owner directive (`halt_control.json enabled:false`), so the 80%
    governor is inert; only the book cap and MAX_OPEN brake α4. Open decision: mirror
    total-margin guard vs α4 leg cap. (`docs/ALPHA4_E016_20261020.md`)
    *Confidence: High.*

## Current State (2026-09-12)

- **Universe:** 48 assets (expanded from 10)
- **Model:** sha `1091b967`, OOF AUC 0.572, 854k samples (48 assets)
- **Threshold:** 0.61 (user decision; precision over frequency)
- **Tests:** 200/200 passing
- **Live:** $10 testnet paper, K60 H100 TP3%/SL1.5%, MAX_OPEN=3, ob cap 25
- **Grid:** 0/12 NO-GO on 33 assets (momentum family closed with time-windowed evidence)

---

*See `GOVERNANCE.md` for the deployment-block rules and `PHD_HYPOTHESIS.md` for the
gates these recommendations feed.*
