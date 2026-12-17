#!/usr/bin/env python3
"""Candidate + trade enrichment logger (Phase-0 instrumentation).

Append-only bookkeeping for every base signal a runner evaluates, plus the
enrichment fields written onto closed trades. Instrumentation is strictly
observational: nothing here may change direction, exits, threshold or sizing,
and no failure here may stop a runner.

Files (under ``dry_data/``):
    candidate_events.jsonl  canonical record, one JSON object per line
    candidate_events.csv    header + same rows, for dashboards and audits

Growth is bounded: both files rotate at ``ALPHA_CANDIDATE_MAX_MB`` (default
256 MB) into ``*.archived.gz``, keeping the newest two archives. Before the
2026-12-13 ENOSPC outage the CSV had reached 11.2 GB and killed Alpha5.

Barrier fields (``barrier_outcome`` and friends) are unknown at candidate time.
They stay empty here and are backfilled by
``scripts/compute_candidate_outcomes.py``; an empty outcome never means "skip".
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from log_maintenance import rotate

BASE = Path(__file__).resolve().parent
DATA_DIR = BASE / "dry_data"
CANDIDATE_JSONL = DATA_DIR / "candidate_events.jsonl"
CANDIDATE_CSV = DATA_DIR / "candidate_events.csv"

ARCHIVE_KEEP = 2
_MAX_MB = float(os.environ.get("ALPHA_CANDIDATE_MAX_MB", "256"))
_MAX_BYTES = int(_MAX_MB * 1024 * 1024)

TRADE_CSV_EXTRA = [
    "gross_pnl", "fee", "holding_bars", "mae", "mfe",
    "model_version", "threshold_at_entry", "candidate_id",
]

CSV_HEADER = [
    "candidate_id", "ts", "bot", "symbol", "direction",
    "entry_price", "prob", "threshold", "meta_pass",
    "model_version", "K", "H", "TP_PCT", "SL_PCT",
    "regime", "barrier_outcome", "barrier_bar", "barrier_pnl_pct",
    "holding_bars", "mae", "mfe",
]

# Instrumentation failures are counted, not hidden: a silent "err" for every
# candidate looks exactly like a healthy but quiet bot.
_failures = 0


def _model_version(model_path: Path) -> str:
    """Content hash + mtime of a model file, used to attribute predictions."""
    try:
        digest = hashlib.sha256(Path(model_path).read_bytes()).hexdigest()[:16]
        return f"{digest}:{int(Path(model_path).stat().st_mtime)}"
    except OSError:
        return "unknown"


def _candidate_id(
    bot: str, symbol: str, ts_iso: str, direction: str,
    prob: float | None = None, meta_pass: bool | None = None,
) -> str:
    """Content-addressed id: identical events dedupe, near-identical ones don't.

    ``prob``/``meta_pass`` are part of the key because a runner logs the same
    symbol twice per cycle (filtered, then passed) and the two rows share a
    microsecond timestamp -- without them both rows got one id.
    """
    raw = f"{bot}|{symbol}|{ts_iso}|{direction}|{prob!r}|{meta_pass}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _build_record(
    *,
    bot: str,
    symbol: str,
    direction: str,
    entry_price: float,
    prob: float | None,
    threshold: float,
    meta_pass: bool,
    model_version: str,
    k: int,
    h: int,
    tp_pct: float,
    sl_pct: float,
    regime: str,
    ts_iso: str,
    candidate_id: str,
) -> dict:
    return {
        "candidate_id": candidate_id,
        "ts": ts_iso,
        "bot": bot,
        "symbol": symbol,
        "direction": direction,
        "entry_price": float(entry_price or 0.0),
        "prob": None if prob is None else float(prob),
        "threshold": float(threshold),
        "meta_pass": bool(meta_pass),
        "model_version": model_version,
        "K": k,
        "H": h,
        "TP_PCT": tp_pct,
        "SL_PCT": sl_pct,
        "regime": regime,
        "barrier_outcome": None,
        "barrier_bar": None,
        "barrier_pnl_pct": None,
        "holding_bars": None,
        "mae": None,
        "mfe": None,
    }


def _append(record: dict) -> None:
    """Append one record to the JSONL canon and the CSV mirror."""
    for path, write in (
        (CANDIDATE_JSONL, _write_jsonl),
        (CANDIDATE_CSV, _write_csv),
    ):
        rotate(path, max_bytes=_MAX_BYTES, keep=ARCHIVE_KEEP)
        write(path, record)


def _write_jsonl(path: Path, record: dict) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _write_csv(path: Path, record: dict) -> None:
    fresh = not path.exists() or path.stat().st_size == 0
    with open(path, "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_HEADER)
        if fresh:
            writer.writeheader()
        writer.writerow({key: record.get(key) for key in CSV_HEADER})


def _warn_failure(exc: Exception) -> None:
    global _failures
    _failures += 1
    if _failures == 1 or _failures % 100 == 0:
        try:
            print(f"  candidate_logger: {_failures} write failure(s): {exc}", file=sys.stderr)
        except Exception:
            pass


def log_candidate(
    bot: str,
    symbol: str,
    direction: str,
    entry_price: float,
    prob: float | None,
    threshold: float,
    meta_pass: bool,
    model_version: str,
    K: int,
    H: int,
    TP_PCT: float,
    SL_PCT: float,
    regime: str,
    ts: datetime | None = None,
) -> str:
    """Record one evaluated candidate. Returns its id, or ``"err"`` on failure."""
    try:
        ts_iso = (ts or datetime.now(timezone.utc)).isoformat()
        prob_value = None if prob is None else float(prob)
        pass_value = bool(meta_pass)
        cid = _candidate_id(bot, symbol, ts_iso, direction, prob_value, pass_value)
        _append(
            _build_record(
                bot=bot,
                symbol=symbol,
                direction=direction,
                entry_price=entry_price,
                prob=prob_value,
                threshold=threshold,
                meta_pass=meta_pass,
                model_version=model_version,
                k=K,
                h=H,
                tp_pct=TP_PCT,
                sl_pct=SL_PCT,
                regime=regime,
                ts_iso=ts_iso,
                candidate_id=cid,
            )
        )
        return cid
    except Exception as exc:  # instrumentation must never break trading
        _warn_failure(exc)
        return "err"


def enrich_trade_fields(
    trade: dict,
    pos: dict,
    entry_price: float,
    exit_price: float,
    quantity: float,
    fee: float,
    model_version: str,
    threshold: float,
    candidate_id: str,
    price_history: list | None = None,
) -> dict:
    """Add gross/fee/holding/MAE/MFE attribution to a closed trade (in place)."""
    try:
        trade["gross_pnl"] = round(_gross_pnl(trade, entry_price, exit_price, quantity), 6)
        trade["fee"] = round(float(fee), 6)
        bars = _holding_bars(trade, pos)
        trade["holding_bars"] = bars
        trade["candidate_id"] = candidate_id
        trade["model_version"] = model_version
        trade["threshold_at_entry"] = float(threshold)
        trade["mfe"], trade["mae"] = _excursions(
            trade.get("direction"), entry_price, exit_price, price_history, bars
        )
    except Exception:
        pass
    return trade


def _gross_pnl(trade: dict, entry: float, exit: float, quantity: float) -> float:
    move = exit - entry if trade.get("direction") == "long" else entry - exit
    return float(quantity) * move


def _holding_bars(trade: dict, pos: dict) -> int:
    try:
        entered = datetime.fromisoformat(pos.get("entry_time", ""))
        exited = datetime.fromisoformat(
            trade.get("exit_time") or datetime.now(timezone.utc).isoformat()
        )
        return int((exited - entered).total_seconds() // 60)
    except Exception:
        return int(pos.get("age", 0))


def _excursions(
    direction: str | None,
    entry: float,
    exit: float,
    price_history: list | None,
    bars: int,
) -> tuple[float, float]:
    """Best-effort MFE/MAE from the recorded price history slice."""
    if not price_history or len(price_history) < 2 or not entry:
        return 0.0, 0.0
    window = price_history[-bars - 1:] if bars > 0 else [entry, exit]
    closes = [float(bar.get("close", entry)) for bar in window] or [entry, exit]
    if direction == "long":
        return (
            round(max((c - entry) / entry for c in closes), 6),
            round(min((c - entry) / entry for c in closes), 6),
        )
    return (
        round(max((entry - c) / entry for c in closes), 6),
        round(min((entry - c) / entry for c in closes), 6),
    )
