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


def remux_muxed_sources(
    sources: Iterable[tuple[Path, int]],
    destination: Path,
    *,
    ffmpeg_binary: str = "ffmpeg",
    timeout_seconds: int = 600,
) -> tuple[int, str]:
    """Remux ordered muxed TS inputs using manifest durations to reset PTS."""
    source_specs = list(sources)
    if not source_specs or timeout_seconds <= 0:
        raise ValueError("live remux needs sources and a positive timeout")
    for source_path, duration_ms in source_specs:
        if (
            not isinstance(duration_ms, int)
            or isinstance(duration_ms, bool)
            or duration_ms <= 0
            or source_path.is_symlink()
            or not source_path.is_file()
            or not stat.S_ISREG(source_path.stat().st_mode)
        ):
            raise ValueError("live remux source is invalid")
        if any(character in str(source_path) for character in "'\r\n\x00"):
            raise ValueError("live remux path is invalid")

    destination.parent.mkdir(parents=True, exist_ok=True)
    list_path = output_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=destination.parent,
            prefix=".live-concat-", suffix=".ffconcat", delete=False,
        ) as handle:
            list_path = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            handle.write("ffconcat version 1.0\n")
            for source_path, duration_ms in source_specs:
                handle.write(f"file '{source_path.resolve().as_posix()}'\n")
                handle.write(f"duration {duration_ms / 1000:.3f}\n")
            handle.flush()
            os.fsync(handle.fileno())

        with tempfile.NamedTemporaryFile(
            mode="wb", dir=destination.parent, prefix=".live-remux-", suffix=".ts", delete=False,
        ) as handle:
            output_path = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)

        command = [
            ffmpeg_binary, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-fflags", "+genpts", "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
            "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", str(output_path),
        ]
        subprocess.run(command, capture_output=True, timeout=timeout_seconds, check=True)
        size = output_path.stat().st_size
        if size < 188:
            raise ValueError("live remux output is empty")
        digest = hashlib.sha256()
        with output_path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        os.replace(output_path, destination)
        output_path = None
        dir_fd = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return size, digest.hexdigest()
    finally:
        if list_path is not None:
            list_path.unlink(missing_ok=True)
        if output_path is not None:
            output_path.unlink(missing_ok=True)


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

