#!/usr/bin/env python3
"""One-off/ops: bring candidate_events.* back to a sane size.

The CSV had grown to 11.2 GB by 2026-12-13, filled C:, and killed Alpha5 with
ENOSPC. Growth is now bounded by ``candidate_logger`` (256 MB rotation), so
this script only ever needs to run once -- or manually after a rotation change.

Strategy, in order of data preservation:
  1. Measure how well the file compresses on a 32 MB sample.
  2. If the projected archive fits with headroom, gzip the whole file (history
     preserved) and start a fresh file.
  3. Otherwise keep only the newest rows and say so.

Run with the writers stopped: the file is replaced atomically, but rows written
between the final read and the swap would be lost.
"""
from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from log_maintenance import MB, free_mb, keep_tail  # noqa: E402

DATA = ROOT / "dry_data"
SAMPLE = 32 * MB
MARGIN = 512 * MB


def compression_ratio(path: Path) -> float:
    """Compressed/uncompressed size of a leading sample (1.0 if unknown)."""
    tmp = path.with_name("." + path.name + ".ratio")
    try:
        with open(path, "rb") as raw:
            sample = raw.read(SAMPLE)
        with gzip.open(tmp, "wb", compresslevel=6) as out:
            out.write(sample)
        return tmp.stat().st_size / max(len(sample), 1)
    except OSError:
        return 1.0
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def archive(path: Path) -> Path | None:
    """Stream-compress ``path`` to ``path.archived.gz``; remove the source."""
    dest = path.with_name(path.name + ".archived.gz")
    written = 0
    try:
        with open(path, "rb") as raw, gzip.open(dest, "wb", compresslevel=6) as out:
            while True:
                chunk = raw.read(4 * MB)
                if not chunk:
                    break
                out.write(chunk)
                written += len(chunk)
                if free_mb(path) < 256:
                    raise OSError("free space fell below 256 MB while archiving")
        os.remove(path)
        return dest
    except OSError as exc:
        print(f"  archive failed after {written / MB:.0f} MB: {exc}")
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def reset_csv(path: Path, header: str) -> None:
    tmp = path.with_name("." + path.name + ".reset")
    tmp.write_text(header + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description="Compact candidate_events.*")
    ap.add_argument("--keep-mb", type=int, default=200,
                    help="rows to keep when a full archive does not fit")
    ap.add_argument("--no-archive", action="store_true",
                    help="skip compression, keep only the newest rows")
    args = ap.parse_args()

    from candidate_logger import CSV_HEADER

    targets = [DATA / "candidate_events.csv", DATA / "candidate_events.jsonl"]
    for path in targets:
        if not path.exists():
            print(f"{path.name}: absent, nothing to do")
            continue
        size = path.stat().st_size
        print(f"{path.name}: {size / MB:.0f} MB, free {free_mb(path):.0f} MB")
        if size < 300 * MB:
            print("  small enough, left alone")
            continue

        ratio = compression_ratio(path)
        projected = size * ratio
        budget = free_mb(path) * MB - MARGIN
        print(f"  sample ratio {ratio:.3f} -> projected archive {projected / MB:.0f} MB "
              f"(budget {budget / MB:.0f} MB)")

        if not args.no_archive and projected < budget:
            result = archive(path)
            if result:
                print(f"  archived to {result.name} ({result.stat().st_size / MB:.0f} MB)")
                if path.suffix == ".csv":
                    reset_csv(path, ",".join(CSV_HEADER))
                else:
                    path.write_text("", encoding="utf-8")
                print(f"  free now {free_mb(path):.0f} MB")
                continue
            print("  falling back to tail keep")

        kept = keep_tail(path, max_bytes=args.keep_mb * MB)
        if kept:
            before, after = kept
            print(f"  kept newest {after / MB:.0f} MB of {before / MB:.0f} MB "
                  f"(older rows discarded); free {free_mb(path):.0f} MB")
        else:
            print("  nothing changed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
