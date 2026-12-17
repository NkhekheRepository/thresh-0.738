# Complete architecture — Alpha5 → Bybit mirror + Alpha Command Center

```
                        ┌───────────────────────────────┐
                        │  Binance USD-M futures        │   public data only
                        │  fapi.binance.com/fapi/v1     │   (no keys)
                        └───────────────┬───────────────┘
                                        │ klines + bookTicker every 20 s
                                        ▼
                        ┌───────────────────────────────┐
                        │  pricefeed.py                 │
                        │  --base …/fapi/v1 --interval 20│
                        └───────────────┬───────────────┘
                                        │ writes
                                        ▼
                        dry_data/price_tape/futures/          (shared tape, max age 30 s)
                                        │
                                        ▼
┌───────────────────────────────────────────────────────────────────────┐
│  alpha5_dry_runner.py   — the SIGNAL BRAIN (paper, no exchange orders)│
│                                                                       │
│  universe: ALPHA5_ASSETS = 211 symbols (group "mirror211")            │
│  K=60 momentum direction · H=2500-bar hold · TP 5.3% / SL 2.8% (paper)│
│  meta gate: RandomForest meta_labeler.joblib, 36 features             │
│             META_THRESHOLD = 0.738 (tune file override)               │
│  risk: MAX_OPEN_POSITIONS=10 · stake 12% × 20x · CB 3 losses / 50 bars│
│  wiring: dry_data/alpha5_tune.json · alpha5_cmd.json · alpha5_state.json
└───────────────────────────────┬───────────────────────────────────────┘
                                │ writes open_positions (symbol, direction, entry,
                                │ entry_time, candidate_id, threshold_at_entry, regime)
                                ▼
                   dry_data/alpha5_state.json   ◄── single source of truth for WHAT to hold
                                │
                                ▼
┌───────────────────────────────────────────────────────────────────────┐
│  alpha4_bybit_mirror.py — the ONLY process that writes Bybit          │
│                                                                       │
│  reads ALPHA4_SIGNAL_STATE = dry_data/alpha5_state.json               │
│  reads/writes dry_data/alpha4_bybit_mirror_state.json                 │
│  guards: age ≤ 3600 s · entry drift ≤ 0.5% · paper stale 180 s        │
│          external-closed TTL 900 s · shorts paused · orphan close     │
│          single-instance lock · margin + $0.30 buffer                 │
│  sizing: PER_LEG_PCT = 0.25 of live equity @ 20x (cap: MAX_TICKET=0)  │
│          MAX_TOTAL_NOTIONAL = 500 · DD halt disabled (2.0)            │
│  brackets: TP 2%→3% (ALPHA4_BYBIT_TP_PCT=0.03) / SL 2% (0.02)         │
│             re-asserted every cycle, tolerates 8 bps drift            │
└───────────────────────────────┬───────────────────────────────────────┘
                                │ signed REST (HMAC) V5
                                ▼
                   ┌───────────────────────────────┐
                   │  Bybit V5 MAINNET linear      │
                   │  api.bybit.com                │  real money
                   │  positions · orders · brackets│
                   └───────────────┬───────────────┘
                                   │ read-only snapshot (no signed calls)
                                   ▼
┌───────────────────────────────────────────────────────────────────────┐
│  Alpha Command Center (web_dashboard/)                                │
│  FastAPI  backend.py  :8000   /state /history /risk /model /bybit_account
│                               /fleet /performance /command /health …   │
│  Streamlit frontend.py :8501  + pages/ (Overview, Performance, Risk,   │
│                               Flow/Signals, Model, Operations, Trades, │
│                               Settings, Omega, Observability, …)      │
│  Data sources: dry_data/*.json (alpha5, mirror, fleet, omega) —        │
│                file-based, never trades, never touches API keys        │
└───────────────────────────────────────────────────────────────────────┘
```

## Components

| Component | File | Role | Ports / outputs |
|---|---|---|---|
| Price feed | `pricefeed.py` | polls Binance fapi klines + bookTicker for the universe every 20 s, writes `dry_data/price_tape/futures` | writes tape |
| Signal brain | `alpha5_dry_runner.py` | computes 36 meta features + orderbook features, scores candidates, applies gate 0.738, opens/closes paper legs on TP 5.3%/SL 2.8%/timeout H, logs candidate events and trades CSV | `dry_data/alpha5_state.json`, `alpha5_trades.csv`, `candidate_events.jsonl`, stdout log |
| Mirror executor | `alpha4_bybit_mirror.py` | mirrors `alpha5_state.open_positions` onto Bybit mainnet, sizes on live equity, attaches TP/SL brackets, closes orphans, enforces age/drift/cooldown locks | Bybit V5 API, `dry_data/alpha4_bybit_mirror_state.json`, `alpha4_bybit_mirror.log` |
| Exchange adapter | `scripts/exchanges/bybit_adapter.py` + `scripts/bybit_trading.py` | HMAC-signed V5 REST (`_request`), positions, orders, closed-pnl, funding | — |
| Model | `models/meta_labeler.joblib` | dict artifact: `model` (RandomForest 50 trees, depth 6, leaf 200), `features` (36), `config` (K60/H100/TP3/SL1.5), `threshold` 0.5 (overridden by 0.738), `trained_on` MC-E001, `holdout_auc` 0.6584 | read-only |
| Control plane | `dry_data/alpha5_cmd.json` | `{"action":"stop"|"flatten"|"start"|"kill"|"disarm"|"tune"|"go_live"|"halt_live"}` polled each cycle | consumed by alpha5 |
| Command Center API | `web_dashboard/backend.py` | FastAPI, reads state/ledgers, exposes ~40 endpoints incl. `POST /command` proxy to `alpha5_cmd.json`, `POST /model/promote`, `POST /omega/*` | `:8000` |
| Command Center UI | `web_dashboard/frontend.py` + `panels.py` + `pages/` | Streamlit multipage dashboard, fleet-first home, 16 pages | `:8501` |
| Bundle tooling | `deploy/live_bybit/*.ps1`, `verify_status.py`, `params.json` | bootstrap / start / stop / verify | — |

## One cycle, end to end

1. `pricefeed.py` stores the freshest klines/bookTicker into the tape (`dry_data/price_tape/futures`).
2. `alpha5_dry_runner.py` (10 s loop) reads the tape (falls back to HTTP after 30 s staleness with a circuit breaker), computes features at the newest closed bar, and for every symbol in `ALPHA5_ASSETS` produces a candidate probability.
3. Gate: candidate enters only when `prob >= META_THRESHOLD` (0.738). Passes log a `META-PASS` line and open a paper leg with `candidate_id`, `threshold_at_entry=0.738`, `regime`.
4. Paper leg exits on TP 5.3%, SL 2.8% (checked per tick via `scripts/barrier.py`) or timeout at H=2500 one-minute bars; circuit breaker after 3 consecutive losses = 50-bar cooldown; rotation is disabled.
5. Every ~10 s `alpha4_bybit_mirror.py` reads `alpha5_state.json`, builds the *desired* book (shorts dropped), reconciles:
   - legs on Bybit not in the paper book → **closed as orphans**;
   - missing legs → opened after guards (stale paper, age, drift, margin, total notional);
   - existing legs → bracket check, re-arm TP/SL if drifted beyond 8 bps.
6. Every open gets its own exchange-side bracket (TP 3% / SL 2%), inside the ~3% liquidation distance at 20x, so the venue exits before liquidation.
7. Mirror writes a snapshot (`alpha4_bybit_mirror_state.json`) with account, positions, sync status, actions, breaker state.
8. Command Center reads those files (never writes them except `POST /command` → `alpha5_cmd.json`) and renders fleet, per-bot detail, risk, performance, model, operations.

## Data / state files

| File | Written by | Consumed by | Notes |
|---|---|---|---|
| `dry_data/price_tape/futures/*` | pricefeed | alpha5 | stale >30 s → HTTP fallback circuit breaker |
| `dry_data/alpha5_state.json` | alpha5 | mirror, dashboard | `open_positions`, equity, trades, `trading_enabled`, `kill_armed`, `consecutive_losses`, `cooldown_remaining` |
| `dry_data/alpha5_tune.json` | operator/dashboard | alpha5 | `threshold` 0.738 (clamped 0.50–0.80) |
| `dry_data/alpha5_cmd.json` | operator/dashboard | alpha5 | command channel, consumed then cleared |
| `dry_data/alpha5_trades.csv` | alpha5 | dashboard | 19-column ledger |
| `dry_data/candidate_events.jsonl` | alpha5 | dashboard | every candidate evaluation with features + prob |
| `dry_data/alpha4_bybit_mirror_state.json` | mirror | dashboard, verify script | live/paper positions, account, sync, actions |
| `dry_data/alpha4_bybit_mirror.log` | mirror | ops | cycle-by-cycle reasons (`late entry blocked`, `skip-*`, `close-orphan`) |
| `dry_data/alpha4_bybit_mirror.lock` | mirror | mirror | pid + heartbeat, stale >120 s ⇒ presumed dead |
| `dry_data/alpha4_live_curve.json` | mirror | dashboard | live equity curve |
| `dry_data/funding_rates_cache.json` | funding cache | alpha5 | funding included in paper PnL |
| `dry_data/universe_freq.json` | ops script | alpha5 | frequency ranking tilt |
| `models/calibration_alpha5.json` | calibration scripts | alpha5 | probability calibration map (identity today) |

## Deployment layout (this bundle)

```
deploy/live_bybit/
├─ bootstrap.ps1        # venv + pinned deps + seed model/tune/freq + env template
├─ start_live.ps1       # pricefeed → alpha5 → mirror → dashboard (:8000, :8501), idempotent
├─ stop_live.ps1        # hard-stop local child processes only
├─ verify_live.ps1      # processes, state freshness, gate, venue brackets, endpoints
├─ verify_status.py     # read-only status printer (state + venue via bybit_adapter)
├─ params.json          # canonical values (single source of truth)
├─ requirements-live.txt
├─ bybit_alpha4.env.template
├─ seed/                # alpha5_tune.json, universe_freq.json, meta_labeler.joblib (live sha)
└─ web_dashboard/       # portable copy of Alpha Command Center (paths shimmed via portable_paths.py)
```

`web_dashboard/portable_paths.py` resolves the repo root from the file location
(`ALPHA_SYSTEM_ROOT` override) so the dashboard no longer contains hardcoded
`C:\Users\Nkhekhe\…` paths. All other dashboard source is byte-identical to the
reference machine except those four path constants.

## Design constraints (why it is shaped this way)

- **Two-process separation**: the brain is paper-only (`TRADING_MODE=paper`, no
  exchange keys exported) and the mirror is the single writer on Bybit. A bug in
  signal logic cannot place an order directly; it still has to pass the mirror's
  reconciliation, guards and bracket.
- **Paper and live barriers differ on purpose**: paper TP 5.3%/SL 2.8% (edge
  research), live TP 3%/SL 2% (venue-safe, inside liquidation at 20x).
- **Freshness over completeness**: a signal older than 3600 s or drifted more
  than 0.5% from the signal entry is refused rather than chased.
- **File-based dashboard**: the Command Center makes no signed exchange calls,
  so it can never consume rate limits or require API keys.
