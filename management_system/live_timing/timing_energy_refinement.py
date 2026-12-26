"""Narrow-window audio-energy refinement (deterministic, zero AI).

Implements the validated Phase-2A generic primitive
``find_sustained_activity_onset``: enough local activity AND continued
activity afterwards. Only ever decodes narrow windows around Phase-1
boundaries (never the full lecture) as mono 16 kHz 16-bit PCM, streamed
one second at a time. No analyzer, no Gemini, no transcription imports.
"""

from __future__ import annotations

import math
import subprocess
import wave
from pathlib import Path

REFINEMENT_VERSION = "timing_energy_refinement_v1"

ENERGY_SAMPLE_RATE_HERTZ = 16000
FULL_SCALE_AMPLITUDE = 32768.0
MINIMUM_DBFS = -90.0

# Validated Phase-2A operating point (do NOT retune here).
PRIMARY_ENERGY_LEVEL_DBFS = -40.0
ACTIVITY_WINDOW_SECONDS = 20.0
MIN_ACTIVE_RATIO = 0.40
CONTINUATION_DELAY_SECONDS = 30.0
CONTINUATION_HORIZON_SECONDS = 120.0
CONTINUATION_MIN_RATIO = 0.30
MIN_FORWARD_COVERAGE_SECONDS = 20.0

# Refinement search windows around Phase-1 boundaries (clamped to media).
REFINE_SEARCH_BEFORE_SECONDS = 60.0
REFINE_SEARCH_AFTER_SECONDS = 360.0


def decibels_from_rms(root_mean_square: float) -> float:
    if root_mean_square <= 0.0:
        return MINIMUM_DBFS
    return max(MINIMUM_DBFS, 20.0 * math.log10(root_mean_square))


def second_rms_dbfs_values(wav_path: Path) -> list[float]:
    """Per-second RMS dBFS of a mono 16-bit wav, streamed one second at a time."""
    values: list[float] = []
    with wave.open(str(wav_path), "rb") as wav_file:
        if wav_file.getsampwidth() != 2 or wav_file.getnchannels() != 1:
            raise ValueError(f"expected mono 16-bit wav: {wav_path}")
        sample_rate = wav_file.getframerate()
        if sample_rate <= 0:
            raise ValueError(f"invalid wav sample rate: {wav_path}")
        while True:
            frames = wav_file.readframes(sample_rate)
            if not frames:
                break
            sample_count = len(frames) // 2
            if sample_count == 0:
                break
            mean_square = 0.0
            for offset in range(0, len(frames) - 1, 2):
                sample = int.from_bytes(frames[offset : offset + 2], "little", signed=True)
                normalized = sample / FULL_SCALE_AMPLITUDE
                mean_square += normalized * normalized
            values.append(
                round(decibels_from_rms(math.sqrt(mean_square / sample_count)), 1)
            )
    return values


def decode_window_to_wav(
    ffmpeg_path: str,
    source_audio: Path,
    window_start_seconds: float,
    window_end_seconds: float,
    destination_wav: Path,
) -> None:
    """Decode one narrow window to mono 16 kHz wav (raises on failure)."""
    destination_wav.parent.mkdir(parents=True, exist_ok=True)
    window_duration = window_end_seconds - window_start_seconds
    if window_duration <= 0:
        raise ValueError("empty energy window")
    completed = subprocess.run(
        [
            str(ffmpeg_path),
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-ss",
            f"{window_start_seconds:.3f}",
            "-i",
            str(source_audio),
            "-t",
            f"{window_duration:.3f}",
            "-ac",
            "1",
            "-ar",
            str(ENERGY_SAMPLE_RATE_HERTZ),
            "-sample_fmt",
            "s16",
            "-y",
            str(destination_wav),
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if completed.returncode != 0 or not destination_wav.is_file():
        raise RuntimeError(
            f"energy window decode failed: {(completed.stderr or 'unknown error')[:300]}"
        )


def find_sustained_activity_onset(
    absolute_start_seconds: float,
    rms_dbfs_values: list[float],
    level_dbfs: float = PRIMARY_ENERGY_LEVEL_DBFS,
    activity_window_seconds: float = ACTIVITY_WINDOW_SECONDS,
    minimum_ratio: float = MIN_ACTIVE_RATIO,
    continuation_delay_seconds: float = CONTINUATION_DELAY_SECONDS,
    continuation_horizon_seconds: float = CONTINUATION_HORIZON_SECONDS,
    continuation_minimum_ratio: float = CONTINUATION_MIN_RATIO,
    minimum_coverage_seconds: float = MIN_FORWARD_COVERAGE_SECONDS,
) -> float | None:
    """First second where activity starts AND continues (absolute time).

    Local onset: active ratio across the next activity window is met.
    Continuation: active ratio across [t+delay, t+horizon) is met, so an
    isolated burst followed by long silence is rejected. Returns the
    absolute second or None when nothing sustained is found.
    """
    active_flags = [value >= level_dbfs for value in rms_dbfs_values]
    window_length = int(activity_window_seconds)
    delay_length = int(continuation_delay_seconds)
    horizon_length = int(continuation_horizon_seconds)
    for index in range(len(active_flags)):
        local_segment = active_flags[index : index + window_length]
        if not local_segment:
            break
        local_ratio = sum(1.0 for flag in local_segment if flag) / len(local_segment)
        if local_ratio < minimum_ratio:
            continue
        continuation = active_flags[index + delay_length : index + delay_length + horizon_length]
        if len(continuation) < int(minimum_coverage_seconds):
            continue
        continuation_ratio = sum(1.0 for flag in continuation if flag) / len(continuation)
        if continuation_ratio >= continuation_minimum_ratio:
            return absolute_start_seconds + float(index)
    return None


def refine_onset_around(
    ffmpeg_path: str,
    source_audio: Path,
    media_duration_seconds: float,
    phase1_center_seconds: float,
    working_directory: Path,
    window_label: str,
) -> dict:
    """Refine one boundary via a narrow energy window (never full decode)."""
    window_start = max(0.0, phase1_center_seconds - REFINE_SEARCH_BEFORE_SECONDS)
    window_end = min(
        media_duration_seconds, phase1_center_seconds + REFINE_SEARCH_AFTER_SECONDS
    )
    diagnostics: dict = {
        "window_start_seconds": round(window_start, 1),
        "window_end_seconds": round(window_end, 1),
        "level_dbfs": PRIMARY_ENERGY_LEVEL_DBFS,
        "refinement_version": REFINEMENT_VERSION,
    }
    if window_end - window_start < ACTIVITY_WINDOW_SECONDS + MIN_FORWARD_COVERAGE_SECONDS:
        diagnostics["status"] = "window_too_short"
        diagnostics["refined_seconds"] = None
        return diagnostics
    destination_wav = working_directory / f"{window_label}_energy.wav"
    try:
        decode_window_to_wav(
            ffmpeg_path, source_audio, window_start, window_end, destination_wav
        )
        rms_values = second_rms_dbfs_values(destination_wav)
    except Exception as decoding_error:
        diagnostics["status"] = "decode_failed"
        diagnostics["error"] = str(decoding_error)[:200]
        diagnostics["refined_seconds"] = None
        return diagnostics
    finally:
        destination_wav.unlink(missing_ok=True)
    refined = find_sustained_activity_onset(window_start, rms_values)
    diagnostics["status"] = "refined" if refined is not None else "no_sustained_onset"
    diagnostics["refined_seconds"] = round(refined, 1) if refined is not None else None
    diagnostics["analyzed_seconds"] = len(rms_values)
    if refined is not None:
        # Generic threshold-edge evidence for the caller: active seconds in
        # the onset's own local window (gate minimum is 8 of 20 s).
        onset_index = max(0, int(round(refined - window_start)))
        local_segment = rms_values[onset_index : onset_index + int(ACTIVITY_WINDOW_SECONDS)]
        diagnostics["local_active_count"] = sum(
            1 for value in local_segment if value >= PRIMARY_ENERGY_LEVEL_DBFS
        )
    return diagnostics
