#!/usr/bin/env python3
"""Bounded-growth helpers for append-only logs and data files.

One responsibility: stop operational files from eating the disk, without ever
truncating a file mid-write or leaving a half-written replacement in place.

Every mutating helper writes a temporary sibling and then swaps it in with
``os.replace`` (atomic on the same volume). If a helper cannot complete safely
-- no space, locked file, missing path -- it returns ``None`` and leaves the
original file untouched. Callers are never forced to handle exceptions: these
run in trading loops where an instrumentation failure must not stop the bot.
"""
from __future__ import annotations

import gzip
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional, Tuple

MB = 1024 * 1024

# Never start a write that could take the volume below this. Trading bots need
# headroom for their own state files; running at zero free bytes is how the
# 2026-12-13 Alpha5 outage happened.
DEFAULT_MIN_FREE_MB = 256.0

_CHUNK = 4 * MB


def free_mb(path: os.PathLike | str) -> float:
    """Free megabytes on the volume holding ``path`` (0.0 if unknown)."""
    try:
        target = Path(path)
        anchor = target if target.exists() else target.parent
        return shutil.disk_usage(anchor).free / MB
    except OSError:
        return 0.0


def has_headroom(path: os.PathLike | str, min_mb: float = DEFAULT_MIN_FREE_MB) -> bool:
    """True when the volume has at least ``min_mb`` free."""
    return free_mb(path) >= min_mb


def rotate(
    path: os.PathLike | str,
    *,
    max_bytes: int,
    keep: int = 2,
    compress: bool = True,
    min_free_mb: float = DEFAULT_MIN_FREE_MB,
) -> Optional[Path]:
    """Rotate ``path`` aside once it exceeds ``max_bytes``.

    ``path`` becomes the live file again (recreated by its writer). The old
    contents move to ``path.1`` (optionally gzipped to ``path.1.gz``), and only
    the newest ``keep`` archives survive. Returns the archive path, or ``None``
    when the file is still small enough, missing, or could not be moved.
    """
    src = Path(path)
    try:
        if not src.exists() or src.stat().st_size <= max_bytes:
            return None
    except OSError:
        return None

    stamp = f"{src.name}.archived"
    archive = src.with_name(stamp)
    try:
        os.replace(src, archive)
    except OSError:
        return None

    if compress:
        archive = _gzip_in_place(archive, min_free_mb=min_free_mb) or archive

    _prune_archives(src, keep=keep)
    return archive


def _gzip_in_place(path: Path, *, min_free_mb: float) -> Optional[Path]:
    """Compress ``path`` to ``path.gz`` and delete the source.

    Falls back to leaving the uncompressed file in place when there is not
    enough room for the output, so a failed rotation never loses data.
    """
    dest = path.with_suffix(path.suffix + ".gz")
    needed = max(path.stat().st_size * 0.6, min_free_mb * MB)
    if free_mb(path) < needed / MB:
        return None
    try:
        with open(path, "rb") as raw, gzip.open(dest, "wb", compresslevel=6) as out:
            shutil.copyfileobj(raw, out, _CHUNK)
        os.remove(path)
        return dest
    except OSError:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _prune_archives(live: Path, *, keep: int) -> None:
    """Delete all but the newest ``keep`` archives of ``live``."""
    try:
        family = sorted(
            (p for p in live.parent.glob(live.name + ".archived*")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for stale in family[max(keep, 1):]:
        try:
            stale.unlink()
        except OSError:
            pass


def keep_tail(
    path: os.PathLike | str,
    *,
    max_lines: Optional[int] = None,
    max_bytes: Optional[int] = None,
) -> Optional[Tuple[int, int]]:
    """Rewrite ``path`` to its last ``max_lines`` lines / ``max_bytes`` bytes.

    Used to compact files that grew before rotation existed. The tail is read
    by seeking from the end, so an 11 GB file costs one small temporary file
    rather than a full copy. Returns ``(bytes_before, bytes_after)`` or ``None``
    when nothing was done.
    """
    src = Path(path)
    if not src.exists() or (max_lines is None and max_bytes is None):
        return None

    size_before = src.stat().st_size
    if max_bytes is not None and size_before <= max_bytes and max_lines is None:
        return None

    tmp_fd, tmp_name = tempfile.mkstemp(prefix="." + src.name + ".", suffix=".tmp", dir=str(src.parent))
    try:
        kept = 0
        with os.fdopen(tmp_fd, "wb") as out:
            if max_lines is None:
                start = max(size_before - int(max_bytes or 0), 0)
                with open(src, "rb") as raw:
                    raw.seek(start)
                    if start:
                        raw.readline()  # drop the partial first line
                    shutil.copyfileobj(raw, out, _CHUNK)
                    kept = 1
            else:
                kept = _copy_last_lines(src, out, max_lines)
        if kept == 0:
            return None
        os.replace(tmp_name, src)
        return size_before, src.stat().st_size
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        return None


def _copy_last_lines(src: Path, out, max_lines: int) -> int:
    """Copy the final ``max_lines`` lines of ``src`` into ``out`` (bounded read)."""
    with open(src, "rb") as raw:
        raw.seek(0, os.SEEK_END)
        end = raw.tell()
        window = 256 * 1024
        pos = max(end - window, 0)
        buf = b""
        while True:
            raw.seek(pos)
            buf = raw.read(end - pos) + buf
            if buf.count(b"\n") > max_lines or pos == 0:
                break
            pos = max(pos - window, 0)
            window *= 2
        lines = buf.splitlines(keepends=True)[-max_lines:]
        for line in lines:
            out.write(line)
        return len(lines)


def install_stream_guard(stream, *, on_error=None):
    """Wrap a text stream so write failures never raise.

    ``print()`` raising ``OSError: [Errno 28]`` is what killed Alpha5 on
    2026-12-13: the except-handler printed the error and raised again. A full
    disk must degrade logging, never stop trading.
    """
    return _GuardedStream(stream, on_error)


class _GuardedStream:
    """Text stream proxy that swallows write/flush failures."""

    def __init__(self, stream, on_error=None):
        self._stream = stream
        self._on_error = on_error
        self._reported = False

    def write(self, data):
        if self._stream is None:
            return len(data)
        try:
            return self._stream.write(data)
        except (OSError, ValueError):
            self._report()
            return len(data)

    def flush(self):
        try:
            if self._stream is not None:
                self._stream.flush()
        except (OSError, ValueError):
            self._report()

    def _report(self):
        if self._reported:
            return
        self._reported = True
        if self._on_error is not None:
            try:
                self._on_error()
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self._stream, name)
