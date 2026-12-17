# thresh 0.738 — Alpha 5 → Bybit live stack

**Live state snapshot: 2026-12-17.** Alpha 5 paper brain with the meta gate fixed at
**0.738**, mirrored onto Bybit V5 mainnet by `alpha4_bybit_mirror.py`, with the
**Alpha Command Center** front end, plus a clone-and-run bundle for a fresh PC.

- **Architecture (with Command Center):** [`deploy/live_bybit/ARCHITECTURE.md`](deploy/live_bybit/ARCHITECTURE.md)
- **Every parameter, guard, formula, runbook:** [`deploy/live_bybit/LIVE_BOT_REFERENCE.md`](deploy/live_bybit/LIVE_BOT_REFERENCE.md)
- **Canonical parameter values (JSON):** [`deploy/live_bybit/params.json`](deploy/live_bybit/params.json)
- **Clone-and-run instructions:** [`deploy/live_bybit/README.md`](deploy/live_bybit/README.md)
- **Validation & research hygiene (what is proven vs assumed):** [`VALIDATION.md`](VALIDATION.md)
- **Drift detection, adaptive quantile thresholds & conformal selective risk:** [`docs/CONCEPT_DRIFT_CONFORMAL.md`](docs/CONCEPT_DRIFT_CONFORMAL.md)
- **Security / secrets policy:** [`SECURITY.md`](SECURITY.md) · **Change history:** [`CHANGELOG.md`](CHANGELOG.md)
- Legacy research docs: [`SYSTEM_DOCUMENTATION.md`](SYSTEM_DOCUMENTATION.md), [`VERSIONS.md`](VERSIONS.md), [`DEPLOY.md`](DEPLOY.md)

## What this is / what it isn't

**Is:** the executable live-state snapshot of the Alpha 5 → Bybit mirror stack
and its Command Center, reproducible from a fresh clone with pinned deps and a
seeded model.

**Isn't:** a validated edge, a walk-forward research result, or
barrier-consistent. The gate (0.738) was an operator risk choice; the model was
trained on different barriers (`H=100`, TP 3% / SL 1.5%); 7-day fee-inclusive
PnL is −$1.26 over 488 closes. Validation conventions in this repo follow the
[`DaruFinance/quant-research-framework`](https://github.com/DaruFinance/quant-research-framework)
standard (strict no-look-ahead, walk-forward, realism controls, overfitting
diagnostics); status per principle and the adoption roadmap are in
[`VALIDATION.md`](VALIDATION.md).

## Stack at a glance

```
Binance fapi (public prices) → pricefeed.py (20 s tape)
        ▼
alpha5_dry_runner.py (paper brain)
  211 symbols · K=60 · H=2500 bars · TP +5.3% / SL −2.8%
  meta gate 0.738 (RandomForest meta_labeler.joblib, 36 features)
  MAX_OPEN 10 · stake 12% × 20x · circuit breaker 3 losses / 50 bars
        ▼  dry_data/alpha5_state.json (open_positions = source of truth)
alpha4_bybit_mirror.py (ONLY Bybit writer, real money)
  age ≤ 3600 s · drift ≤ 0.5% · orphan close · shorts paused
  25% equity/leg @ 20x · total notional cap $500
  TP +3% / SL −2% brackets armed and re-asserted every cycle
        ▼  Bybit V5 mainnet linear
        ▼  dry_data/*.json (read-only)
Alpha Command Center — FastAPI :8000 + Streamlit :8501
  fleet-first home + 16 pages · ~40 read endpoints · POST /command
```

## Quick start (new PC)

```powershell
git clone https://github.com/NkhekheRepository/thresh-0.738.git alpha_system
cd alpha_system
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\bootstrap.ps1
notepad bybit_alpha4.env          # paste BYBIT_API_KEY / BYBIT_API_SECRET
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\start_live.ps1
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\verify_live.ps1
```

Command Center: **http://127.0.0.1:8501** · API health: **http://127.0.0.1:8000/health**

## What is seeded for reproducibility

| Item | Value |
|---|---|
| Gate | `META_THRESHOLD = 0.738` (`dry_data/alpha5_tune.json`, clamped 0.50–0.80) |
| Model | `models/meta_labeler.joblib` — MC-E001 retrain, 36 features, sha256 `4F32F7D2…15A3` |
| Paper barriers | `WIN_PCT=0.053`, `LOSS_PCT=-0.028`, `H=2500`, `K=60` |
| Live barriers | `ALPHA4_BYBIT_TP_PCT=0.03`, `ALPHA4_BYBIT_SL_PCT=0.02` |
| Mirror sizing | `PER_LEG_PCT=0.25`, leverage 20, `MAX_TOTAL_NOTIONAL=500`, buffer 0.30 |
| Freshness / drift | `MAX_SIGNAL_AGE_S=3600`, `MAX_ENTRY_DRIFT_PCT=0.005`, `EXTERNAL_CLOSED_TTL=900` |
| Paper risk | `MAX_OPEN=10`, `STAKE_PCT=0.12`, `MAX_CONSEC=3`, `COOLDOWN=50`, rotate off |
| Not cloned | Bybit API keys, account equity/positions, paper trade history |

## Safety rules baked in

- **One writer only** — `alpha4_bybit_mirror.py` is the sole process that talks to
  Bybit; single-instance lock + named mutex prevent duplicates.
- **Fail closed** — no `bybit_alpha4.env` ⇒ mirror does not start.
- **Operator-only gate** — never lower `META_THRESHOLD` to force trades; report
  the blockage instead.
- **Always resume after clearing legs** — `stop` → `flatten` → `start`
  (`dry_data/alpha5_cmd.json`); never leave `trading_enabled=false`.
- **No secrets in git** — `bybit_alpha4.env` is gitignored; only the template is
  committed. The Command Center makes no signed exchange calls.
- **Venue-verified** — positions confirmed via `/v5/position/list`, PnL via
  `/v5/position/closed-pnl` (`closedPnl` excludes fees; net = gross − openFee −
  closeFee).

## Known open issues (2026-12-17)

1. Model barrier mismatch: artifact trained on H=100 / TP 3% / SL 1.5% vs paper
   H=2500 / TP 5.3% / SL 2.8%.
2. Gate sits at the model's tail: max probability over the last 4,000 live
   evaluations was 0.704 (< 0.738) — entries arrive only in rare clusters.
3. Fee drag: 488-close sample (Dec 10–17) gross +$22.45, fees $23.71, net −$1.26.
4. `ALPHA4_BYBIT_MAX_TICKET_MARGIN` is `0` (uncapped) pending operator choice.

See [`deploy/live_bybit/LIVE_BOT_REFERENCE.md`](deploy/live_bybit/LIVE_BOT_REFERENCE.md) §5 for details.
