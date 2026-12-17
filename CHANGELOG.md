# Changelog

All notable changes to this repository and the live stack snapshot it carries.
Format follows roughly [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions are repository snapshots, not package releases.

## 2026-12-17 — thresh 0.738

### Added
- `deploy/live_bybit/` clone-and-run bundle: `bootstrap.ps1`, `start_live.ps1`,
  `stop_live.ps1`, `verify_live.ps1`, `verify_status.py`, canonical `params.json`,
  pinned `requirements-live.txt`, env template, `seed/` (live meta model sha
  `4F32F7D2…15A3`, tune 0.738, `universe_freq.json`).
- Alpha Command Center bundled in `deploy/live_bybit/web_dashboard/` with
  `portable_paths.py` replacing hardcoded machine paths (backend FastAPI :8000,
  Streamlit :8501 + 16 pages).
- Documentation: `deploy/live_bybit/ARCHITECTURE.md`,
  `deploy/live_bybit/LIVE_BOT_REFERENCE.md`, `VALIDATION.md`, `SECURITY.md`,
  root `README.md`.
- New standalone GitHub repository `NkhekheRepository/thresh-0.738`
  (single-commit export of the live-state tree, old archived state snapshots
  pruned).

### Changed
- `models/meta_labeler.joblib` in this repo is the live MC-E001 retrain
  (working-tree artifact), not the older HEAD artifact.
- `.gitignore` blocks `bybit_alpha4.env` and `bybit_alpha9_test.env`.

### Live state at snapshot
- Gate `META_THRESHOLD = 0.738`; paper TP 5.3% / SL 2.8%, `H=2500`, `K=60`;
  live TP 3% / SL 2%, 20×, 25% equity per leg, buffered $0.30 margin,
  `MAX_TOTAL_NOTIONAL=500`.
- Circuit breaker 3 consecutive losses / 50-bar cooldown; rotation disabled;
  shorts paused.
- Venue: 2 open legs (BARDUSDT, TIAUSDT) with brackets armed; today UTC
  6 closes, gross +$15.89, fees $0.60, net +$15.29.

### Known open (see `VALIDATION.md` §4)
- Barrier mismatch between model training config and paper/live barriers.
- Gate at probability tail (last 4,000 evaluations max 0.704).
- 7-day fee-inclusive net −$1.26 over 488 closes.
- `ALPHA4_BYBIT_MAX_TICKET_MARGIN = 0` (uncapped) pending operator choice.
