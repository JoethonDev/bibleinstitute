"""Deterministic voice-activity boundaries for one analysis audio file.

The operator asked for reliability over content semantics: where clear voice
exists, the media must start; where voice stops at the edges, the media must
end. This module derives those boundaries from FFmpeg's ``silencedetect``
filter (per-pair audio only), independent of Gemini.

Policy (operator-selected):
- lecture start = first significant voice interval start;
- lecture end = last significant voice interval end + a 5-second margin;
- ordinary silence is NEVER a break: waiting for students, thinking, and
  discussion pauses stay inside the lecture;
- a long stop with no announcement (voice gap of 5 minutes or more) becomes
  an implicit break;
- Gemini-classified breaks (explicit announcement or implicit non-teaching
  interval) are verified against a real voice gap; unverifiable breaks are
  dropped;
- suspicious gaps Gemini cannot classify remain for human review.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .compat import BreakCandidate, LectureTimingResult

VOICE_NOISE_FLOOR_DECIBELS = -35.0
VOICE_MIN_SILENCE_SECONDS = 1.5
VOICE_MIN_VOICE_SECONDS = 0.5
# Voice runs shorter than this are noise blips (coughs, clicks, room noise):
# they never define the lecture start/end and never split a break gap.
VOICE_SIGNIFICANT_VOICE_SECONDS = 5.0
VOICE_END_SAFETY_MARGIN_SECONDS = 5.0
# A long stop with NO announcement still counts as a break: a voice gap of five
# minutes or more becomes an implicit break. The primary cluster detector uses
# the same threshold.
VOICE_LONG_SILENCE_BREAK_SECONDS = 300.0
# An announced break whose boundaries miss the real silence by up to this much
# is snapped to the nearest voice gap; announcements further away are dropped.
VOICE_EXPLICIT_BREAK_SNAP_TOLERANCE_SECONDS = 120.0
# A break announcement is never anchored on a sub-10-second microphone pause: a
# pause that short is not a break, so the nearest real gap is used instead.
VOICE_EXPLICIT_BREAK_MINIMUM_GAP_SECONDS = 10.0

SILENCE_START_PATTERN = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
SILENCE_END_PATTERN = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")


@dataclass(slots=True)
class VoiceInterval:
    start_seconds: float
    end_seconds: float


def parse_silence_intervals(silencedetect_stderr: str) -> list[tuple[float, float]]:
    """Parsed (start, end) silence intervals from FFmpeg silencedetect output.

    A trailing silence_start without a matching end is closed at the last
    observed timestamp so the final voice interval stays correct.
    """
    intervals: list[tuple[float, float]] = []
    pending_start: float | None = None
    for line in (silencedetect_stderr or "").splitlines():
        start_match = SILENCE_START_PATTERN.search(line)
        if start_match:
            pending_start = float(start_match.group(1))
            continue
        end_match = SILENCE_END_PATTERN.search(line)
        if end_match and pending_start is not None:
            intervals.append((max(0.0, pending_start), float(end_match.group(1))))
            pending_start = None
    return intervals


def voice_intervals_from_silence(
    silence_intervals: list[tuple[float, float]], duration_seconds: float
) -> list[VoiceInterval]:
    """Voice (non-silence) intervals between the silence intervals.

    Silence intervals separated by less than ``VOICE_MIN_VOICE_SECONDS`` are
    merged first: FFmpeg's silencedetect emits adjacent pairs on floating
    boundaries (for example a 0.0001 s blip), and those must never split one
    real pause into two or fabricate a one-frame voice burst.
    """
    merged_silence: list[tuple[float, float]] = []
    for silence_start, silence_end in silence_intervals:
        bounded_start = min(max(0.0, silence_start), duration_seconds)
        bounded_end = min(max(0.0, silence_end), duration_seconds)
        if merged_silence and bounded_start - merged_silence[-1][1] < VOICE_MIN_VOICE_SECONDS:
            previous_start, previous_end = merged_silence[-1]
            merged_silence[-1] = (previous_start, max(previous_end, bounded_end))
            continue
        merged_silence.append((bounded_start, bounded_end))
    intervals: list[VoiceInterval] = []
    cursor = 0.0
    for silence_start, silence_end in merged_silence:
        if silence_start > cursor:
            intervals.append(VoiceInterval(cursor, silence_start))
        cursor = max(cursor, silence_end)
    if duration_seconds > cursor:
        intervals.append(VoiceInterval(cursor, duration_seconds))
    return [
        interval
        for interval in intervals
        if interval.end_seconds - interval.start_seconds >= VOICE_MIN_VOICE_SECONDS
    ]


def find_voice_intervals(
    ffmpeg_path: str,
    audio_path: Path,
    duration_seconds: float,
    noise_floor_decibels: float = VOICE_NOISE_FLOOR_DECIBELS,
    min_silence_seconds: float = VOICE_MIN_SILENCE_SECONDS,
) -> list[VoiceInterval]:
    """Run FFmpeg silencedetect once and return the voice intervals."""
    if duration_seconds <= 0:
        return []
    command = [
        ffmpeg_path,
        "-hide_banner",
        "-nostdin",
        "-i",
        str(audio_path),
        "-af",
        f"silencedetect=noise={noise_floor_decibels}dB:d={min_silence_seconds}",
        "-f",
        "null",
        "-",
    ]
    # Bounded so a hung FFmpeg child can never stall the single jobs loop
    # forever: decode runs many times faster than realtime, so 30 minutes
    # of headroom can only trigger on a genuine hang (then retry/review).
    bounded_timeout = min(max(60, int(duration_seconds) + 60), 1800)
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=bounded_timeout,
        check=False,
    )
    silence_intervals = parse_silence_intervals(completed.stderr or "")
    return voice_intervals_from_silence(silence_intervals, duration_seconds)


def _break_overlaps_gap(candidate: BreakCandidate, gap_start: float, gap_end: float) -> bool:
    return candidate.start_seconds < gap_end and candidate.end_seconds > gap_start


def _interval_distance(
    first_start: float, first_end: float, second_start: float, second_end: float
) -> float:
    """Seconds between two intervals; zero when they touch or overlap."""
    if first_end < second_start:
        return second_start - first_end
    if second_end < first_start:
        return first_start - second_end
    return 0.0


def merge_voice_timing(
    voice_intervals: list[VoiceInterval],
    gemini_timing: LectureTimingResult,
    duration_seconds: float,
) -> LectureTimingResult:
    """Voice-activity boundaries merged with Gemini's explicit breaks.

    Returns the Gemini result unchanged when no voice was detected at all, so
    a totally silent/short file keeps its own review path.
    """
    if not voice_intervals:
        return gemini_timing

    significant_intervals = [
        interval
        for interval in voice_intervals
        if interval.end_seconds - interval.start_seconds >= VOICE_SIGNIFICANT_VOICE_SECONDS
    ]
    if not significant_intervals:
        return gemini_timing

    start_seconds = significant_intervals[0].start_seconds
    end_seconds = min(
        duration_seconds,
        significant_intervals[-1].end_seconds + VOICE_END_SAFETY_MARGIN_SECONDS,
    )
    if end_seconds <= start_seconds:
        return gemini_timing

    all_gaps: list[tuple[float, float]] = []
    for previous_interval, following_interval in zip(
        significant_intervals, significant_intervals[1:]
    ):
        gap_start = previous_interval.end_seconds
        gap_end = following_interval.start_seconds
        if gap_end - gap_start >= VOICE_MIN_SILENCE_SECONDS:
            all_gaps.append((gap_start, gap_end))
    anchor_gaps = [
        gap
        for gap in all_gaps
        if gap[1] - gap[0] >= VOICE_EXPLICIT_BREAK_MINIMUM_GAP_SECONDS
    ]

    breaks: list[BreakCandidate] = []
    for candidate in gemini_timing.breaks:
        clamped_start = max(candidate.start_seconds, start_seconds)
        clamped_end = min(candidate.end_seconds, end_seconds)
        if clamped_end <= clamped_start:
            continue
        if candidate.reason in {"explicit_break", "implicit_break"}:
            # Silence on its own is NEVER a break: a gap caused by waiting for
            # students, thinking, or discussion stays inside the lecture. Only
            # Gemini's semantic classification may become a break, and it is
            # verified against a real voice gap: prefer the gap it overlaps,
            # otherwise (explicit only) snap to the nearest gap within
            # tolerance. Unverifiable breaks are dropped.
            overlapping_gaps = [
                (gap_start, gap_end)
                for gap_start, gap_end in anchor_gaps
                if clamped_start < gap_end and clamped_end > gap_start
            ]
            snapped_gap: tuple[float, float] | None = None
            if overlapping_gaps:
                snapped_gap = max(
                    overlapping_gaps,
                    key=lambda gap: min(gap[1], clamped_end) - max(gap[0], clamped_start),
                )
            elif candidate.reason == "explicit_break" and anchor_gaps:
                nearest_gap = min(
                    anchor_gaps,
                    key=lambda gap: _interval_distance(
                        clamped_start, clamped_end, gap[0], gap[1]
                    ),
                )
                if (
                    _interval_distance(clamped_start, clamped_end, nearest_gap[0], nearest_gap[1])
                    <= VOICE_EXPLICIT_BREAK_SNAP_TOLERANCE_SECONDS
                ):
                    snapped_gap = nearest_gap
            if snapped_gap is None:
                continue
            breaks.append(
                BreakCandidate(
                    start_seconds=snapped_gap[0],
                    end_seconds=snapped_gap[1],
                    reason=candidate.reason,
                    confidence=candidate.confidence,
                    evidence=candidate.evidence,
                )
            )
            continue
        # Suspicious gaps Gemini could not classify stay for human review.
        breaks.append(
            BreakCandidate(
                start_seconds=clamped_start,
                end_seconds=clamped_end,
                reason=candidate.reason,
                confidence=candidate.confidence,
                evidence=candidate.evidence,
            )
        )
    for gap_start, gap_end in all_gaps:
        if gap_end - gap_start < VOICE_LONG_SILENCE_BREAK_SECONDS:
            continue
        if any(_break_overlaps_gap(candidate, gap_start, gap_end) for candidate in breaks):
            continue
        breaks.append(
            BreakCandidate(
                start_seconds=gap_start,
                end_seconds=gap_end,
                reason="implicit_break",
                confidence=0.9,
                evidence=(
                    "No voice for "
                    f"{int((gap_end - gap_start) // 60)} minutes "
                    "(long stop without an announcement)."
                ),
            )
        )
    breaks.sort(key=lambda candidate: candidate.start_seconds)
    breaks = [
        candidate
        for candidate in breaks
        if candidate.start_seconds >= start_seconds and candidate.end_seconds <= end_seconds
    ]
    # Deterministic boundaries resolve content ambiguity: the merged result is
    # accepted or rejected by the deterministic validator, not by notes.
    return LectureTimingResult(
        lecture_start_seconds=start_seconds,
        lecture_end_seconds=end_seconds,
        overall_confidence=gemini_timing.overall_confidence,
        breaks=breaks,
        ambiguities=[],
        detected_languages=list(gemini_timing.detected_languages),
    )
