# Alpha5 â†’ Bybit Mirror â€” clone-and-run bundle

Everything needed to put a **new Windows PC** into the same live state as the
reference machine: Alpha 5 paper brain (signal source + meta gate), the Alpha 4
Bybit mirror (real-money executor on Bybit V5 mainnet), the Binance futures
price feed, and the **Alpha Command Center** front end (`:8000` API +
`:8501` Streamlit UI).

- Architecture: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- Every parameter, guard, formula and runbook: [`LIVE_BOT_REFERENCE.md`](LIVE_BOT_REFERENCE.md)
- Canonical parameter values: [`params.json`](params.json)
- Validation status & research-hygiene gaps: [`../../VALIDATION.md`](../../VALIDATION.md)
- Drift / conformal diagnostics: [`../../docs/CONCEPT_DRIFT_CONFORMAL.md`](../../docs/CONCEPT_DRIFT_CONFORMAL.md) — run `python deploy\live_bybit\drift_conformal_diag.py` (read-only)

## What gets cloned and what does not

| Item | Cloned by this bundle |
|---|---|
| Code | yes (the git repo) |
| All live parameters / thresholds / env | yes (`params.json` + launchers) |
| Live meta-labeler artifact (`models/meta_labeler.joblib`, sha `4F32F7â€¦15A3`) | yes (`seed/`) |
| `dry_data/alpha5_tune.json` (gate 0.738), `universe_freq.json` | yes (`seed/`) |
| Command Center (backend + frontend + pages) | yes (`web_dashboard/`, paths made portable) |
| Bybit API key/secret | **no â€” you paste them** |
| Bybit equity, open positions, realized PnL | **no â€” they live on the venue account** |
| Paper ledger history (721 trades) | no â€” fresh paper state (capital 100 USDT); set your own if needed |

## Prerequisites

- Windows 10/11, PowerShell 5.1+, **Python 3.12 x64** on the machine (only used
  to create the venv; the bots then use `.venv`).
- Outbound HTTPS to `api.bybit.com` (mirror), `fapi.binance.com` (price feed),
  `api.binance.com` (fallback prices).
- A Bybit API key with **Read + Trade (linear) only** â€” no Spot, no Withdraw,
  no Transfer, IP allow-listed. See `bybit_alpha4.env.template`.

## Quick start (3 commands)

```powershell
# 0) clone the repo (default branch main = live config)
git clone https://github.com/NkhekheRepository/thresh-0.738.git alpha_system
cd alpha_system

# 1) create venv, pin deps, seed model + tune + dashboard
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\bootstrap.ps1

# 2) paste your Bybit key/secret into bybit_alpha4.env  (never committed)
notepad bybit_alpha4.env

# 3) start the stack, then verify
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\start_live.ps1
powershell -ExecutionPolicy Bypass -File deploy\live_bybit\verify_live.ps1
```

Open the Command Center: **http://127.0.0.1:8501**  (API: `http://127.0.0.1:8000/health`).

## Repository layout used by the bundle

```
alpha_system/
â”œâ”€ alpha5_dry_runner.py        # signal brain + meta gate (paper)
â”œâ”€ alpha4_bybit_mirror.py      # Bybit V5 mainnet executor
â”œâ”€ pricefeed.py                # Binance fapi tape (20 s) -> dry_data/price_tape/futures
â”œâ”€ binance_config.py           # ALPHA5_ASSETS = 211 symbols
â”œâ”€ scripts/â€¦                   # barrier, meta_features, regime, bybit_trading, exchanges/bybit_adapter â€¦
â”œâ”€ models/meta_labeler.joblib  # RandomForest, 36 features (seeded by bootstrap)
â”œâ”€ bybit_alpha4.env            # your keys (gitignored; created from template)
â”œâ”€ dry_data/                   # state, logs, tape
â”‚   â”œâ”€ alpha5_state.json
â”‚   â”œâ”€ alpha5_tune.json        # threshold 0.738
â”‚   â”œâ”€ alpha5_cmd.json         # control file (stop/flatten/start)
â”‚   â””â”€ alpha4_bybit_mirror_state.json
â””â”€ deploy/live_bybit/
   â”œâ”€ bootstrap.ps1 / start_live.ps1 / stop_live.ps1 / verify_live.ps1
   â”œâ”€ verify_status.py
   â”œâ”€ params.json / requirements-live.txt
   â”œâ”€ bybit_alpha4.env.template
   â”œâ”€ seed/  (alpha5_tune.json, universe_freq.json, meta_labeler.joblib)
   â””â”€ web_dashboard/  (Alpha Command Center: backend.py, frontend.py, panels.py, pages/â€¦)
```

## Ops cheatsheet

| Action | How |
|---|---|
| Start everything | `deploy\live_bybit\start_live.ps1` (idempotent) |
| Start without UI | `start_live.ps1 -NoDashboard` |
| Stop processes | `deploy\live_bybit\stop_live.ps1` (does **not** flatten Bybit legs) |
| Pause new entries | write `dry_data/alpha5_cmd.json` = `{"action":"stop"}` |
| Flatten paper book | `{"action":"flatten"}` then verify (live legs close as orphans within ~10 s) |
| Resume | `{"action":"start"}` â€” **always resume after clearing** |
| Health check | `deploy\live_bybit\verify_live.ps1` |
| Change gate | edit `dry_data/alpha5_tune.json` (`threshold`, 0.50â€“0.80 clamp) â€” never lower it unilaterally to force trades |
| Bybit brackets | armed by the mirror on open and re-asserted each cycle (TP 3% / SL 2%) |

## Safety rules baked in

- **One writer only**: `alpha4_bybit_mirror.py` is the only process that talks
  to Bybit. A single-instance lock (`dry_data/alpha4_bybit_mirror.lock`) and a
  named mutex on Alpha 5 prevent duplicates.
- **Fail closed**: the mirror refuses to start trading without
  `bybit_alpha4.env`; `ALPHA4_BYBIT_AUTOTRADE` is passed explicitly by the
  launcher as in the reference stack.
- **No secrets in git**: `bybit_alpha4.env` is gitignored. `seed/` contains no API
  keys. The bundled Command Center makes **no signed exchange calls** â€” it only
  reads local state files.
- **Old alpha bots are archived, not deleted** (see repo archive manifest).
- **Do not lower `META_THRESHOLD` to force trades** â€” operator-only setting.
