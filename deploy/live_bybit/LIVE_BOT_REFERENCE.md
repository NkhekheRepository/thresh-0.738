# Live bot reference — every parameter, guard and behaviour

Reference machine state: 2026-12-17, branch `fix/meta-audit-2026-12-16`.
Values below are what the launchers in this bundle set explicitly. Where the
code default differs, the **live value** is what the launcher passes.

---

## 1. Signal brain — `alpha5_dry_runner.py`

### 1.1 Universe and cadence

| Parameter | Live value | Code / source |
|---|---|---|
| Universe | `ALPHA5_ASSETS`, **211 symbols**, group `mirror211` | `binance_config.py` |
| Reference interval | `INTERVAL = 15` (minutes) | module const |
| Direction window | `K = 60` bars | module const |
| Hold / vertical barrier | `H = 2500` one-minute bars ≈ 41.7 h | module const |
| `BAR_SECONDS` | `60` (age counted in 1m bars, not polls) | module const |
| `WARMUP` | `200` bars | module const |
| Loop | ~10 s poll, reads `dry_data/price_tape/futures` (stale >30 s → HTTP fallback with 3-failure/300 s circuit breaker) | module |
| Launch args | `--stake 0.12 --leverage 20` | `start_live.ps1` |
| Venue mode | `TRADING_MODE=paper`, `BINANCE_USE_LIVE=false`, `BINANCE_USE_TESTNET=false`, `BINANCE_DEMO_LIVE=false`, `ALPHA5_LIVE=false`, `ALPHA5_TESTNET_LIVE=false` | launcher env (no exchange keys exported) |

### 1.2 Barriers (paper ledger)

| Parameter | Value | Meaning |
|---|---|---|
| `WIN_PCT` | `+0.053` | take-profit +5.3% (per tick) |
| `LOSS_PCT` | `-0.028` | stop-loss −2.8% (per tick) |
| Exit | TP, SL, or age ≥ `H` bars (TIMEOUT) | `scripts/barrier.py` |
| Rotation | **disabled** (`ALPHA5_ALLOW_ROTATE=0`) so the H=2500 timeout binds | module |

### 1.3 Selection and risk

| Parameter | Live value | Meaning |
|---|---|---|
| `META_THRESHOLD` | **0.738** | minimum candidate probability for entry |
| `SHORT_MIN_PROB` | 0.738 | equal to gate; no separate shortcut |
| Tune override | `dry_data/alpha5_tune.json` → `threshold: 0.738` (clamped 0.50–0.80) | dashboard/operator |
| `MAX_OPEN_POSITIONS` | `10` | hard cap on concurrent paper legs (mirror adds its own caps) |
| `STAKE_PCT` | `0.12` | paper stake = 12% of equity at 20x |
| `MAX_CONSEC` | `3` | circuit breaker after 3 consecutive losses (was 4) |
| `COOLDOWN` | `50` bars | cooldown after breaker trip |
| `RISK_DD_WARN` | `1e9` | DD-scaled sizing disabled (flat staking) |
| `RISK_DD_CRITICAL` / `LIVE_DD_HALT_PCT` | `1.00` | live entries halt only at 100% DD |
| `ROTATE_MARGIN` / `ROTATE_MAX_UNREALIZED` | 0.05 / 0.002 | used only if rotation re-enabled |
| Ranking helpers | `VOL_BONUS=0.05`, `FREQ_BONUS=0.03`, `VOL_LOOKBACK=30`, `VOL_RECENT=5` | score = prob + volume-ramp tilt + frequency tilt |
| `CAP` (fresh state) | `100.0` USDT | default paper capital on a brand-new state file |

META-THRESHOLD POLICY: the gate is operator-only. Do not lower it to force
trades; report the blockage instead.

### 1.4 Meta model

| Property | Value |
|---|---|
| Path | `models/meta_labeler.joblib` (seed sha256 `4F32F7D208CC0B5A9E450E20BB04D9C3EB7E7E71A90007E76F16E8F3DD2915A3`) |
| Type | `RandomForestClassifier`, 50 trees, `max_depth=6`, `min_samples_leaf=200`, `max_features='sqrt'`, `class_weight='balanced_subsample'`, `random_state=42`, classes `[0,1]` |
| Artifact metadata | `config={K:60,H:100,TP_PCT:0.03,SL_PCT:0.015,FEE_RATE:0.0005}`, `threshold=0.5`, `trained_on="MC-E001 retrain"`, `holdout_auc=0.6584`, `monotonicity_pass=True` |
| Features (36) | `ret_5, ret_10, ret_20, ret_50, rsi_7, rsi_14, macd, macd_signal, macd_hist, vol_10, vol_20, vol_50, atr_14, bb_pos, bb_width, range_ratio, close_position, vol_ratio_10, vol_ratio_20, vol_ratio_50, vol_spike, price_vs_ma20, price_vs_ma50, price_vs_ma100, price_vs_ma200, ma50_ma20_cross, ma100_ma50_cross, trend_slope, consec_direction, hh_streak_5, ll_streak_5, momentum_accel, hour_sin, hour_cos, dow_sin, dow_cos` |
| Top importances | `price_vs_ma100` 0.152, `atr_14` 0.135, `vol_50` 0.082, `bb_width` 0.072, `ma100_ma50_cross` 0.063, `ret_50` 0.061 |
| Live threshold source | `META_THRESHOLD=0.738` + `alpha5_tune.json`; artifact threshold 0.5 is **not** used |
| Calibration shim | `scripts/calibrated_predict.py` — bias 0.0 (no-op, disabled 2026-09-19) |

Calibration map: `models/calibration_alpha5.json` (if present) is applied by
`scripts/per_bot_calibration.py::apply_calibration`; missing map ⇒ identity.

### 1.5 Command interface (`dry_data/alpha5_cmd.json`)

Write one JSON object; alpha5 consumes within ~10–60 s and logs to
`dry_data/alpha5_live_stdout.log` (`TRADING PAUSED/RESUMED via …`).

| action | effect |
|---|---|
| `stop` | `trading_enabled=false` (no new entries; exits still resolve) |
| `start` | `trading_enabled=true` — **always resume after clearing** |
| `flatten` | closes all paper legs, logs `FLATTEN via cmd - closed N legs ($±)`, updates equity |
| `kill` / `disarm` | `kill_armed` flag; kill flattens and pauses |
| `halt_live` / `go_live` | `live_trading_enabled` flag |
| `tune` | persists a threshold override into `alpha5_tune.json` (clamped 0.50–0.80) |

`kill_armed` also flips on when `dry_data/alpha5_kill.flag` exists. Deleting
the flag does not disarm — send `{"action":"disarm"}`.

### 1.6 Log lines worth knowing

- `META-FILTER SYM: long prob=0.xxx < 0.738 … SKIP (cid=…)` — rejected candidate.
- `META-PASS SYM: long prob=0.xxx >= 0.738 … ENTER (cid=…)` — accepted.
- `OPENED SYM: LONG @ $px | stake $X (margin $m x 20x) | TP $t SL $s | TIMEOUT bar 2500`
- `CLOSED SYM LONG: TP (bar) | PnL +5.19% ($+0.69) | MFE +4.55% MAE +2.32% | Equity $6.92`
- `TRADING PAUSED via Telegram` / `FLATTEN via cmd - closed 7 legs ($+2.78)` / `TRADING RESUMED`

---

## 2. Mirror executor — `alpha4_bybit_mirror.py`

### 2.1 Environment (set by `start_live.ps1`, mirrors `start_stack.ps1` / `run_mirror_nohalt2.bat`)

| Variable | Live value | Code default | Meaning |
|---|---|---|---|
| `ALPHA4_BYBIT_AUTOTRADE` | `true` | false | execution gate; false = read-only posture |
| `ALPHA4_SIGNAL_STATE` | `dry_data\alpha5_state.json` | `alpha4_state.json` | paper ledger the mirror follows |
| `ALPHA4_BYBIT_LEVERAGE` | `20` | 10 | isolation + sizing leverage |
| `ALPHA4_BYBIT_MARGIN_PER_LEG` | `0` | 2 | 0 ⇒ compounding `PER_LEG_PCT` mode |
| `ALPHA4_BYBIT_MARGIN_BUFFER` | `0.30` | 0.30 | free-margin buffer above the ticket |
| `ALPHA4_BYBIT_PER_LEG_PCT` | `0.25` | 0 | ticket margin = 25% of live equity |
| `ALPHA4_BYBIT_MAX_TICKET_MARGIN` | `0` (unset) | 0 | 0 = no cap; >0 freezes ticket size so more equity = more legs |
| `ALPHA4_BYBIT_MAX_TOTAL_NOTIONAL` | `500` | 0 | total live notional ceiling (USD) |
| `ALPHA4_BYBIT_TP_PCT` | `0.03` | 0.10 | live take-profit +3% |
| `ALPHA4_BYBIT_SL_PCT` | `0.02` | 0.025 | live stop-loss −2% |
| `ALPHA4_BYBIT_DD_HALT_PCT` | `2.0` | 0.25 | DD breaker disabled (needs ≥200% DD to halt) |
| `ALPHA4_EXTERNAL_CLOSED_TTL` | `900` | 900 | cooldown on venue-closed symbols (seconds) |
| `ALPHA4_MAX_SIGNAL_AGE_S` | `3600` | 120 | refuse signals older than 1 h |
| `ALPHA4_MAX_ENTRY_DRIFT_PCT` | `0.005` | 0.005 | refuse if price moved >0.5% from signal entry |
| `ALPHA4_NO_SHORTS` | `1` | 1 | shorts paused; held shorts closed as orphans |
| `ALPHA4_BYBIT_BRACKET_TOL` | 0.0008 (default) | 0.0008 | bracket drift tolerance (8 bps) |
| `ALPHA4_MIRROR_INTERVAL` | 10 s (default) | 10 | poll interval |
| `ALPHA4_MIRROR_STALE_MS` | 180000 (default) | 3 min | paper ledger stale ⇒ no new opens |
| `ALPHA4_MIRROR_LOCK` | `dry_data/alpha4_bybit_mirror.lock` | — | pid heuristic; stale >120 s ⇒ presumed dead |

Credentials: `bybit_alpha4.env` (gitignored): `BYBIT_ENV=mainnet`,
`BYBIT_API_KEY`, `BYBIT_API_SECRET`, `BYBIT_RECV_WINDOW=5000`,
`BYBIT_ACCOUNT_TYPE=UNIFIED`, `BYBIT_ALLOW_PORTFOLIO_MARGIN=false`.
Required permissions: Read + Trade (linear) only. No Spot, Withdraw, Transfer.

### 2.2 Sizing math

With `MARGIN_PER_LEG=0` and `PER_LEG_PCT=0.25`:

```
ticket_margin = max(equity * 0.25, MIN_NOTIONAL * PAD / leverage)
              = max(equity * 0.25, 5 * 1.4 / 20 = 0.35)
if MAX_TICKET_MARGIN > 0:
    ticket_margin = max(min(ticket_margin, MAX_TICKET_MARGIN), floor)
if free_margin < ticket_margin + 0.30: refuse (insufficient free margin)
notional = ticket_margin * 20
```

`MAX_TOTAL_NOTIONAL_USD=500` caps the sum of open notional. With the cap and
alpha5's 10-leg cap, the practical leg ceiling is
`min(10, floor(500 / notional), floor(free / (ticket + 0.30)))`.

| Live equity | Ticket margin | Notional/leg | Max legs by margin | Max legs by $500 cap |
|---:|---:|---:|---:|---:|
| $13 | $3.25 | $65 | ~3 | 7 |
| $30 | $7.50 | $150 | ~3 | 3 |
| $58 | $14.50 | $290 | ~3 | 1 |
| $120 | $30.00 | $600 | ~3 | 0 (cap blocks) |

Note the interaction: at higher equity the $500 total-notional cap binds first.
Set `ALPHA4_BYBIT_MAX_TICKET_MARGIN` (e.g. `8`) if the intent is "more equity ⇒
more legs, same ticket size".

### 2.3 Reconcile order (each cycle)

0. Refresh state heartbeat; detect external closes (`_mark_external_closes`);
   compute equity and DD breaker tick.
1. **Orphans**: live legs whose symbol is not in the paper book → closed with
   reason `orphan: no paper leg`.
2. **Desired legs** sorted by `entry_prob` descending:
   - skip `exchange_closed` (in `_EXTERNAL_CLOSED` cooldown, TTL 900 s);
   - skip if `signal_trading` paused (close opposite leg instead);
   - skip if live DD breaker halted;
   - skip if `_skip_reason` active (temporary margin failures retry faster than
     permanent unknown-symbol skips, `SKIP_RETRY_S=3600`);
   - skip all opens if paper ledger stale;
   - **entry staleness**: signal age > 3600 s, or price drift vs signal entry
     > 0.5% ⇒ `late entry blocked (…)` / drift message; no open;
   - opposite live direction ⇒ close then open (`flip`);
   - else `_open_one` (sizing, order, fill verification, bracket attachment).
3. Bracket re-arm for every held leg where `_bracket_ok()` fails (missing or
   drifted >8 bps) — runs even when entries are paused.
4. Write snapshot to `alpha4_bybit_mirror_state.json`.

### 2.4 Bracket policy and known failure mode

On open the mirror attaches the venue TP/SL at `entry × 1.03` / `entry × 0.98`
(short: mirrored). At 20x the venue liquidates around ±3%, so the 2% stop fires
first. Every cycle re-asserts the bracket if it is missing or drifted.

Known edge case: if price is already beyond `entry × TP` when the bracket is
attached, Bybit rejects with `10001 TakeProfit … should be higher than
base_price`; the mirror then closes the leg via `stop did not stick - closing
unprotected`. This is a real, observed loss mode (ARK 2026-12-16, −$0.78).

### 2.5 Log strings (for operators)

`late entry blocked (signal is Ns old (> 3600s)); no open` ·
`paper ledger stale (Ns); no new opens` ·
`exchange_closed cooldown expired (Ns) -> eligible to reopen` ·
`flat on exchange but still in paper book -> exchange_closed (skip reopen; another asset takes the slot)` ·
`open:SYM:long` / `close-orphan:SYM` / `skip-late:SYM` / `skip:SYM:<reason>`

State snapshot fields: `paper_positions`, `live_positions` (with `tp`, `sl`,
`leverage`, `unrealized_pnl`), `account` (equity, available, free_margin,
unrealized), `sync` (`missing_live`, `extra_live`, `unmirrorable`, `in_sync`),
`external_closed`, `equity_peak`, `breaker`, `actions`.

---

## 3. Command Center

| Piece | Where | Port | Notes |
|---|---|---|---|
| API | `web_dashboard/backend.py` (FastAPI) | 127.0.0.1:8000 | `/health`, `/state`, `/history`, `/risk`, `/model`, `/bybit_account`, `/fleet`, `/performance`, `/command`, `/fleet_health`, … |
| UI | `web_dashboard/frontend.py` + `panels.py` + `pages/*` (Streamlit) | 0.0.0.0:8501 | Fleet-first home, 16 sub-pages |
| Paths | `web_dashboard/portable_paths.py` | — | resolves repo root; `ALPHA_SYSTEM_ROOT` override |
| Env | `DASH_BOT=alpha5`, `DASH_BOT_NAME="Alpha 5"`, `DASH_API_BASE=http://127.0.0.1:8000` | | |

The dashboard reads only local files (and the read-only Bybit account snapshot
the mirror already wrote). It **never** places orders or makes signed exchange
calls. `POST /command` writes `dry_data/alpha5_cmd.json` and appends to
`dry_data/command_audit.jsonl`.

---

## 4. Ops runbook

### Start
```powershell
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\start_live.ps1
```
Starts, in order: pricefeed → alpha5 → mirror → dashboard API → dashboard UI.
Each role skipped if already running. Logs in `dry_data/*_stdout.log`.

### Verify (read-only)
```powershell
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\verify_live.ps1
```
Checks: 5 processes up; `alpha5_state.json` and mirror state fresh (<180 s);
tune threshold 0.738; model sha; paper vs live position lists; mirror sync
status; venue equity/available; every venue leg's `tp%/sl%`; closed-pnl today
(net after fees); HTTP 200 on `:8000/health` and `:8501`.

### Clear the book (stop → flatten → start)
```powershell
Set-Content dry_data\alpha5_cmd.json '{"action":"stop"}'
# wait ~15 s, confirm trading_enabled=false in state
Set-Content dry_data\alpha5_cmd.json '{"action":"flatten"}'
# wait ~15 s, paper open_positions should be {}
Set-Content dry_data\alpha5_cmd.json '{"action":"start"}'
# ALWAYS resume, then re-verify venue positions
```
When the paper book empties, mirror closes any live leg as an orphan within one
~10 s cycle (reason `orphan: no paper leg`).

### Stop
```powershell
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\stop_live.ps1
```
Hard-kills the local child processes only. Bybit positions keep their venue
brackets. Flatten first if you want the book flat.

### Change the gate
Edit `dry_data/alpha5_tune.json` `"threshold"` (0.50–0.80 clamp) or send
`{"action":"tune","threshold":0.738}` through the command file/dashboard. Take
effect on the next alpha5 cycle; log line `tune active (alpha5): threshold=…`.

---

## 5. Known issues and caveats (as of 2026-12-17)

1. **Model barrier mismatch** — the artifact was trained for `H=100 bars` /
   TP 3% / SL 1.5%, while the paper book trades `H=2500` / TP 5.3% / SL 2.8%.
   The gate scores a trade it never learned. This was flagged in
   `models/BARRIER_VERDICT.md` (2026-12-03) and is still open.
2. **Model artifact is uncommitted** — the working-tree
   `models/meta_labeler.joblib` differs from git HEAD (HEAD is a
   better-documented 2026-09-14 artifact, OOF AUC 0.6621, threshold 0.59).
   The bundle seeds the working-tree artifact because that is what is live.
3. **Gate sits at the model's tail** — over 4,000 recent live evaluations the
   maximum probability was 0.704; nothing reached 0.738. Entries arrive in rare
   clusters (8 passes in 2.5 h on 2026-12-16, then none for hours).
4. **Fee drag is material** — `closedPnl` excludes fees; at current ticket size
   fees are ≈ $0.12–0.17/trade (0.118–0.126% of notional). Over the 488-close
   sample (2026-12-10→17): gross +$22.45, fees $23.71, **net −$1.26**.
5. **Realized payoff below nominal** — avg win +1.37–1.87% of notional vs the
   +3% TP; avg loss −1.28–1.35% vs −2% SL; payoff 1.07–1.39 instead of 1.5.
6. **Live vs paper barriers differ by design** — paper 5.3/2.8, live 3/2.
   Paper equity is not live equity and paper trades are not live trades.
7. **Old alpha bots are archived**, not deleted (`dry_data/_removed_alpha12367_archive_20261216/`).
   The bundle only runs alpha5 + the Bybit mirror.
8. **Equity can move without trading** — operator self-transfers between
   UNIFIED and FUND wallets are not PnL; `closed-pnl` + fees is the trading
   measure.

---

## 6. Quick parameter index

| Scope | Where |
|---|---|
| `params.json` | canonical snapshot of every value in this document |
| `start_live.ps1` | env actually exported to each child process |
| `requirements-live.txt` | pinned runtime (Python 3.12.8 reference) |
| `seed/` | `alpha5_tune.json` (0.738), `universe_freq.json`, `meta_labeler.joblib` |
| `web_dashboard/` | Alpha Command Center (portable paths) |
