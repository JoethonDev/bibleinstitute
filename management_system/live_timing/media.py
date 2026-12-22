"""Bounded local A/V operations for the existing live media worker."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable


def concatenate_muxed_sources(sources: Iterable[Path], destination: Path) -> tuple[int, str]:
    """Concatenate already muxed sources byte-for-byte, preserving TS PTS."""
    source_paths = list(sources)
    if not source_paths:
        raise ValueError("live processing has no muxed sources")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    size = 0
    digest = hashlib.sha256()
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=destination.parent, prefix=".live-source-", suffix=".tmp", delete=False,
        ) as output:
            temporary_path = Path(output.name)
            os.fchmod(output.fileno(), 0o600)
            for source_path in source_paths:
                if source_path.is_symlink() or not source_path.is_file():
                    raise ValueError("live muxed source is not a regular file")
                if not stat.S_ISREG(source_path.stat().st_mode):
                    raise ValueError("live muxed source is not a regular file")
                with source_path.open("rb") as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, destination)
        temporary_path = None
        dir_fd = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return size, digest.hexdigest()
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def ffmpeg_interval_args(start_ms: int | None, end_ms: int | None) -> list[str]:
    """Return accurate output-side trim flags for one approved A/V interval."""
    if start_ms is None and end_ms is None:
        return []
    if (
        not isinstance(start_ms, int)
        or isinstance(start_ms, bool)
        or not isinstance(end_ms, int)
        or isinstance(end_ms, bool)
        or start_ms < 0
        or end_ms <= start_ms
    ):
        raise ValueError("live processing interval is invalid")
    return ["-ss", f"{start_ms / 1000:.3f}", "-t", f"{(end_ms - start_ms) / 1000:.3f}"]


def encode_muxed_interval(
    ffmpeg_binary: str,
    source: Path,
    destination: Path,
    start_ms: int,
    end_ms: int,
    *,
    timeout_seconds: int = 120,
) -> None:
    """Create a synthetic-testable muxed cut with the worker's output-side trim."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg_binary, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", str(source),
        *ffmpeg_interval_args(start_ms, end_ms),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "12", "-keyint_min", "12",
        "-sc_threshold", "0", "-c:a", "aac", "-ac", "1", "-f", "mpegts", str(destination),
    ]
    subprocess.run(command, capture_output=True, timeout=timeout_seconds, check=True)

