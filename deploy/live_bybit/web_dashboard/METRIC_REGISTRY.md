# ALPHA FLEET COMMAND CENTER — METRIC REGISTRY (Phase 1)

Read-only observability contract between backend, dashboard and operator.
Per directive §8. Every entry: metric_id, display_name, definition, source,
field, formula, unit, timezone, refresh_frequency, authority, fallback,
validation, status.

Conventions (no-fabrication §7, temporal integrity §9):
- Missing telemetry renders as UNKNOWN / NOT AVAILABLE / NOT TELEMETRIED — never 0, never fake-green.
- Colour is never the sole indicator; every critical state has a text verdict.
- Timezone: operator display `Africa/Johannesburg` (`dry_data/dashboard_settings.json`);
  code fallback `UTC` (`panels.py DEFAULT_SETTINGS`). Event-time = runner `last_update`;
  ingestion-time = state-file mtime (`state_age_sec`). Cutoff = per-endpoint fetch time
  (`timestamp` field). Snapshots from different cutoffs are labelled, never silently mixed.
- Authority hierarchy: live trading state > persisted state files > event/audit stream >
  backend-derived metrics > deterministic dashboard analytics > presentation-only math.
  On conflict the authoritative metric wins and the discrepancy is displayed (§6).

## Fleet (source: `GET /fleet` over `dry_data/*_state.json` + `*_equity.csv` + live `fapi/v2/account`)

| metric_id | display | definition | source.field | formula | unit | tz | refresh | authority | fallback | validation | status |
|---|---|---|---|---|---|---|---|---|---|---|---|
| fleet.total_equity | Total equity | Sum of reachable bot equities (live overlay for alpha7/alphax) | `GET /fleet` → `total_equity` = Σ `bots[].equity` | Σ reachable equity | USDT | Africa/Johannesburg | 15s fleet poll / 30s fragment | PERSISTED_STATE (+LIVE_ACCOUNT for live bots) | UNKNOWN (backend unreachable → error panel, never 0) | reconcile vs Σ bot equity (`GET /reconciliation`) | AVAILABLE |
| fleet.unrealized | Unrealized P&L | Sum of reachable bot unrealized | `/fleet` → `total_unrealized` | Σ reachable unrealized | USDT | Africa/Johannesburg | 15s | PERSISTED_STATE (+LIVE_ACCOUNT filtered to owned symbols) | UNKNOWN | paper path recomputed from `open_positions×price_history`; live path = owned-symbol filter (`backend.py` independence rule) | AVAILABLE |
| fleet.open_positions | Open positions | Sum of reachable bot open counts | `/fleet` → `total_open` | Σ reachable open | count | Africa/Johannesburg | 15s | PERSISTED_STATE (+LIVE_ACCOUNT) | UNKNOWN | = Σ bot open (§10 invariant) | AVAILABLE |
| fleet.worst_drawdown | Worst DD | Max drawdown across reachable bots | `/fleet` → `worst_drawdown` | max(bot drawdown) | fraction | Africa/Johannesburg | 15s | BACKEND_DERIVED | UNKNOWN | max() over reachable only; unreachable excluded and listed | AVAILABLE |
| fleet.reachable | Bots reachable | Reachable / total | `/fleet` → `n_reachable`, `bots[].reachable` | count reachable | count | Africa/Johannesburg | 15s | BACKEND_DERIVED | UNKNOWN | state file readable + JSON parseable | AVAILABLE |
| fleet.nav_curve | Fleet NAV curve | Timestamp-aligned sum of per-bot `effective_equity` curves, thinned ≤1500 pts, live-tail snap | `/fleet` → `fleet_nav[{t,nav,rebased}]` | outer-join ffill sum; rebase 100 at first point | USDT / index | UTC-normalised curve timestamps | 15s | BACKEND_DERIVED | empty list → "curve building" info panel | sparse post-reset curve clamps x-axis to data window (`frontend.py`) | AVAILABLE |

## Bot (source: `GET /fleet` → `bots[]`, detail `GET /state /risk /history`)

| metric_id | display | definition | source.field | formula | unit | tz | refresh | authority | fallback | validation | status |
|---|---|---|---|---|---|---|---|---|---|---|---|
| bot.equity | Equity | Authoritative bot equity (live overlay for alpha7/alphax) | `bots[].equity` ← `state.equity` (live: `fapi totalMarginBalance`) | as-stored | USDT | Africa/Johannesburg | 15s | ACCOUNTING_STATE / LIVE_ACCOUNT | UNKNOWN (row shows backend-cannot-read error) | reconcile Σ vs fleet total | AVAILABLE |
| bot.net_pnl | Net P&L | Equity minus start capital | `bots[].net_pnl` | equity − start_capital | USDT | Africa/Johannesburg | 15s | BACKEND_DERIVED (deterministic) | UNKNOWN | sign-coloured + signed value, never bare colour | AVAILABLE |
| bot.drawdown | Current DD | Peak-to-current, live peak = max(paper peak, live equity) | `bots[].drawdown` | max(0,(peak−equity)/peak) | fraction | Africa/Johannesburg | 15s | BACKEND_DERIVED | UNKNOWN | vs `state.max_drawdown` / `worst_drawdown_pct` | AVAILABLE |
| bot.unrealized | Unrealized | Paper: Σ(open×(cur−entry)); live: owned-symbol live uPNL | `bots[].unrealized` | see definition | USDT | Africa/Johannesburg | 15s | PERSISTED_STATE / LIVE_ACCOUNT | UNKNOWN | paper scan skips non-dict positions without entry_price | AVAILABLE |
| bot.open_positions | Open | Open position count | `bots[].open` | count | count | Africa/Johannesburg | 15s | PERSISTED_STATE / LIVE_ACCOUNT | UNKNOWN | live bots: `len(live positions)` (owned filter for uPNL; count is account-level — labelled) | AVAILABLE |
| bot.trades | Trades | Closed trade count | `bots[].trades` ← `state.total_trades` | as-stored | count | Africa/Johannesburg | 15s | PERSISTED_STATE | UNKNOWN | vs `/history` length | AVAILABLE |
| bot.win_rate | WR | Wins / total | `bots[].win_rate` | wins/total×100 (0 if total=0) | % | Africa/Johannesburg | 15s | BACKEND_DERIVED | UNKNOWN (total=0 → 0.0 with trades=0 context) | total=0 renders 0% alongside "0 trades" | AVAILABLE |
| bot.regime | Regime | Runner-classified market regime | `bots[].regime` ← `state.regime` | as-stored | label | Africa/Johannesburg | 15s | RUNNER_STATE | UNKNOWN (renders "?") | shared classifier; missing → "?" not inferred | AVAILABLE |
| bot.state_age | Data freshness | State-file mtime age | `bots[].state_age_sec` ← `_file_age()` | now − mtime | s | Africa/Johannesburg | per-fetch | BACKEND_DERIVED | None → "never" red | STALE_WARN 120s / STALE_CRIT 600s bands + text | AVAILABLE |
| bot.governor | Governor | Risk-governor state | `bots[].governor` ← `state.governor_state` or RED-if-dd≥crit | as-stored or derived | label | Africa/Johannesburg | 15s | RISK_STATE | "?" | halted = dd ≥ per-bot crit (`RISK_DD_CRITICAL_MAP`) | AVAILABLE |
| bot.halted | Halted | Drawdown halt engaged | `bots[].halted` | dd ≥ crit | bool | Africa/Johannesburg | 15s | RISK_STATE | UNKNOWN → treated as not-halted=false only when reachable; unreachable renders FAILED | vs `/risk risk_halted` | AVAILABLE |
| bot.kill_armed | Kill armed | Human kill switch armed | `bots[].kill_armed` | as-stored | bool | Africa/Johannesburg | 15s | RISK_STATE | False when reachable; unreachable renders FAILED | vs kill ledger tail | AVAILABLE |
| bot.trading_enabled | Trading enabled | Entries on/off (exits still resolve) | `bots[].trading_enabled` | as-stored, default True | bool | Africa/Johannesburg | 15s | RUNNER_STATE | True default only when reachable | vs `/system pending_command` | AVAILABLE |

## Health (source: `GET /fleet_health` — deterministic derivation, no new state)

| metric_id | display | definition | source | formula | unit | tz | refresh | authority | fallback | validation | status |
|---|---|---|---|---|---|---|---|---|---|---|---|
| health.status | Bot status | WORST-first verdict | `/fleet_health` → `bots[].status` | FAILED if unreachable; DEGRADED if kill_armed/halted/paused/stale>120s; HEALTHY else; UNKNOWN if age None and reachable (never happens — age None → DEGRADED stale) | label | Africa/Johannesburg | 15s | BACKEND_DERIVED | UNKNOWN | every status carries `reasons[]` text; colour never sole indicator | AVAILABLE (new, Phase 1) |
| health.state_age | State age | File-mtime age per bot | `/fleet_health` → `bots[].state_age_sec` | now − mtime | s | Africa/Johannesburg | per-fetch | BACKEND_DERIVED | None → "never" | thresholds 120/600s | AVAILABLE (new) |
| health.pricefeed_age | Pricefeed age | Tape status file age per venue | `/fleet_health` → `venues.testnet/mainnet.age_sec` | now − mtime | s | Africa/Johannesburg | per-fetch | BACKEND_DERIVED | None → missing warning | limit 300s (matches `/alerts`) | AVAILABLE (new) |
| health.market_data_age | Market-data age | Per-symbol quote staleness | — | — | — | — | — | — | NOT TELEMETRIED | — | NOT TELEMETRIED (Phase 1; runner `price_history` tails exist but no per-symbol age gauge) |
| health.inference_age | Inference age | Model/probability staleness | — | — | — | — | — | — | NOT TELEMETRIED | — | NOT TELEMETRIED (no validated telemetry; per §28 no invented drift/prob gauges) |

## Reconciliation (source: `GET /reconciliation` — deterministic check, never auto-correct)

| metric_id | display | definition | formula | tolerance | authority | fallback | status |
|---|---|---|---|---|---|---|---|
| reconcile.equity | Fleet equity reconciliation | Σ reachable bot equity vs reported fleet total | expected=Σ bot equity; observed=`total_equity`; diff=observed−expected | 0.01 USDT (float dust); live-tail snap documented as expected break at curve tail only, NOT in totals | ACCOUNTING_STATE | UNKNOWN when no reachable bots (status RECONCILIATION_UNKNOWN, never PASS-on-empty) | AVAILABLE (new, Phase 1) |
| reconcile.unrealized | Unrealized reconciliation | Σ bot unrealized vs fleet total | same pattern | 0.01 USDT | ACCOUNTING_STATE | UNKNOWN when empty | AVAILABLE (new) |
| reconcile.open | Open-count reconciliation | Σ bot open vs fleet total | exact integer equality | 0 | ACCOUNTING_STATE | UNKNOWN when empty | AVAILABLE (new) |
| reconcile.trades | Trade-count reconciliation | Σ bot trades vs fleet total (fleet total derived same-call) | exact integer equality | 0 | PERSISTED_STATE | UNKNOWN when empty | AVAILABLE (new) |

On `RECONCILIATION_FAILURE`: display expected, observed, difference, timestamp, source — no silent correction (§4, §10).

## Alerts (source: `GET /alerts` — existing contract, surfaced read-only)

Fields per alert: severity, bot, rule, detail, action, ts (= WHAT/WHY/EVIDENCE/SEVERITY/ACTION/STATUS/TIMESTAMP per §29).
Rules: unreachable (critical), stale-feed crit>600s / warn>120s, kill-armed (critical),
paused (warning), governor-halt (critical), high-drawdown ≥15% (warning),
pricefeed-stale per venue (warning, 300s). Sorted critical→warning→info with counts.
`audit_tail` = last 20 `command_audit.jsonl` rows verbatim. No automatic intervention (§29).

## Events (source: `GET /events` — unified read-only tail, no new event system)

Entries preserve original ts/source/payload semantics: `command_audit.jsonl` (operator commands),
per-bot kill ledgers (`*_kill_log.csv` tail 5), `omega_autonomy.jsonl` (autonomy events),
`alpha_omega_history.jsonl` (omega history), `candidate_events.jsonl` (research lineage preview).
Each entry: `{ts, source, bot, kind, summary, raw}`. Missing files → source listed as unavailable,
never synthesised. Windowed tails (default 20-50 rows) with cutoff timestamp (§9, §30).

## Explicitly NOT TELEMETRIED in Phase 1 (no-fabrication §7)

Correlation (pairwise bot returns, symbol/directional overlap), model/feature/probability/
calibration/performance/data drift with thresholds, execution latency/slippage/retries/fill-ratio,
margin utilisation/free-margin (paper), daily loss limit + distance, effective-independent-strategies
scalar. Any future drift work is a separate research/validation task (§28).

## Phase 2 appendix — decision observability (source: `GET /decisions?bot=`)

| metric_id | display | definition | source | status |
|---|---|---|---|---|
| decisions.counters | Lifetime counters | total_trades/wins/losses from state (currently 0 fleet-wide post-reset) | state counters | AVAILABLE |
| decisions.open | Open decisions | open_positions rows with entry/TP/SL/age/entry_regime (currently flat) | state.open_positions | AVAILABLE |
| decisions.funnel | Windowed funnel | META-PASS/FILTER, MAXPOS/MARGIN-SKIP, CLOSED-by-reason, halts (log tail, labelled window) | runner logs via get_funnel() | DERIVED |
| decisions.stores | Store flags | trades-CSV present/absent (absent fleet-wide → /history trades unavailable) | filesystem check | AVAILABLE |
| decisions.coverage | Chain coverage | 13-link §21 map: AVAILABLE (base_model, threshold, risk, sizing, position, outcome) / DERIVED (market_event, meta_filter, exit) / NOT_TELEMETRIED (features, probability, order, execution) | static map + live stores | AVAILABLE |

## Phase 3 appendix — integrity (source: `GET /integrity`)

Expected = `scripts/meta_labeler_config.py` (imported read-only) + `binance_config` universe;
runtime = per-bot `*_tune.json` + state fields + joblib artifact via `GET /model`.
Runner modules never imported (mutex). `TUNE_OVERRIDE` = authorised mechanism, not a fault.
Live values: alpha3 0.59 PASS (manual revert), alpha5 0.65 TUNE_OVERRIDE (experiment-2b),
stake 0.12 / leverage 20 PASS uniform, artifact RF 50/d6 PASS, K/H/TP/SL UNKNOWN-by-design
(pointers to `test_alpha3_model_consistency.py` + `test_config_consistency.py`).

## Phase 4 appendix — attribution (source: `GET /attribution`)

P&L by bot (= `/fleet` counters, cross-tested), fleet closes-by-reason + skips summed over
per-bot `get_funnel()` windows (labelled cutoff), current regime snapshot. Correlation,
overlaps, drift, probability-bucket and model-version attribution: NOT_TELEMETRIED, listed
in-response, never synthesised. No effective-independent-strategies scalar (§27).

## Phase 5 appendix — research (source: `GET /research`)

Experiments tail (alpha4 jsonl, capped 15), candidate card (reuses `GET /model_candidate`),
validation summaries (oos/metrics/mc files, key-only), ADR/docs/reproducibility listings
(name/size/mtime, capped 30/40/20). Binaries and GB-scale CSVs never read. Promotion stays
human-only via existing `POST /model/promote` + audit trail.
