"""Primary deterministic timing analyzer (docs/DETERMINISTIC_TIMING_V1.md).

Orchestrates the shared validated implementations — NEVER duplicated here:

    activity_clusters (Phase 1: dominant continuous activity clustering)
        ↓
    timing_energy_refinement (Phase 2A: sustained-onset refinement of
    START and BREAK RESUME only)
        ↓
    timing proposal + boundary authority statuses + safety validation

Zero AI, zero network. Gemini is not invoked on this path; see the explicit
manual fallback endpoint instead.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .compat import BreakCandidate, LectureTimingResult
from . import activity_clusters, timing_energy_refinement
from .compat import TimingValidation
from .voice_activity import find_voice_intervals

DETERMINISTIC_TIMING_VERSION = "deterministic-timing-v2"

STATUS_VERIFIED = "VERIFIED"
STATUS_REVIEW_REQUIRED = "REVIEW_REQUIRED"

# A refined onset whose local active-second count sits at or within one
# second above the gate minimum is threshold-sensitive: keep the timestamp,
# drop the authority (generic rule, no fixture special-casing).
BORDERLINE_ACTIVE_COUNT_MARGIN = 1


@dataclass(slots=True)
class TimingBoundary:
    value_seconds: float | None
    source: str
    status: str
    evidence: str
    reason: str = ""


@dataclass(slots=True)
class DeterministicTimingResult:
    structure: str  # SINGLE | PAIR | PAIR_WITH_MARGIN | REVIEW_STRUCTURE
    selection_explanation: str
    clusters: list[activity_clusters.ActivityCluster] = field(default_factory=list)
    start: TimingBoundary = field(
        default_factory=lambda: TimingBoundary(None, activity_clusters.DETECTOR_VERSION,
                                               STATUS_REVIEW_REQUIRED, "no dominant structure")
    )
    break_start: TimingBoundary = field(
        default_factory=lambda: TimingBoundary(None, activity_clusters.DETECTOR_VERSION,
                                               STATUS_REVIEW_REQUIRED, "no dominant structure")
    )
    break_end: TimingBoundary = field(
        default_factory=lambda: TimingBoundary(None, activity_clusters.DETECTOR_VERSION,
                                               STATUS_REVIEW_REQUIRED, "no dominant structure")
    )
    end: TimingBoundary = field(
        default_factory=lambda: TimingBoundary(None, activity_clusters.DETECTOR_VERSION,
                                               STATUS_REVIEW_REQUIRED, "no dominant structure")
    )
    voice_interval_count: int = 0
    sustained_interval_count: int = 0
    minor_blip_count: int = 0
    media_duration_seconds: float = 0.0
    runtime_seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)


def minimum_required_active_seconds(
    activity_window_seconds: float = timing_energy_refinement.ACTIVITY_WINDOW_SECONDS,
    minimum_ratio: float = timing_energy_refinement.MIN_ACTIVE_RATIO,
) -> int:
    return int(math.ceil(activity_window_seconds * minimum_ratio))


def analyze_audio(
    ffmpeg_binary: str,
    analysis_audio: Path,
    media_duration_seconds: float,
    working_directory: Path,
    window_label: str,
) -> DeterministicTimingResult:
    """Full deterministic analysis of one prepared analysis audio file."""
    run_started = time.perf_counter()
    voice_intervals = find_voice_intervals(
        ffmpeg_binary, analysis_audio, media_duration_seconds
    )
    sustained_intervals, blip_intervals = activity_clusters.split_significant_intervals(
        voice_intervals
    )
    clusters = activity_clusters.build_activity_clusters(
        sustained_intervals, minor_intervals=blip_intervals
    )
    for cluster in clusters:
        activity_clusters.score_activity_cluster(cluster)
    selection = activity_clusters.select_dominant_clusters(clusters)
    by_label = {cluster.label: cluster for cluster in clusters}
    for label in selection.selected_labels:
        if label in by_label:
            by_label[label].dominant = True
    result = DeterministicTimingResult(
        structure=selection.status,
        selection_explanation=selection.explanation,
        clusters=clusters,
        voice_interval_count=len(voice_intervals),
        sustained_interval_count=len(sustained_intervals),
        minor_blip_count=len(blip_intervals),
        media_duration_seconds=media_duration_seconds,
    )
    if selection.status == "PAIR_WITH_MARGIN":
        result.warnings.append("third qualifying cluster present: " + selection.explanation)
    provisional = activity_clusters.provisional_timing(clusters, selection)
    if provisional is None:
        result.warnings.append("no dominant cluster structure: " + selection.explanation)
        result.runtime_seconds = round(time.perf_counter() - run_started, 1)
        return result

    start_refinement = timing_energy_refinement.refine_onset_around(
        ffmpeg_binary, analysis_audio, media_duration_seconds,
        provisional["start_seconds"], working_directory, f"{window_label}_start",
    )
    result.start = _refine_onset_boundary(provisional["start_seconds"], start_refinement, "start")

    if provisional["break_start_seconds"] is not None:
        # Validated limitation: energy must not refine break start (a real
        # fixture holds no recoverable energy there). Cluster geometry only.
        result.break_start = TimingBoundary(
            value_seconds=round(provisional["break_start_seconds"], 1),
            source=activity_clusters.DETECTOR_VERSION,
            status=STATUS_REVIEW_REQUIRED,
            evidence="Phase-1 cluster boundary; energy must not refine break start",
            reason="break_start_unresolved",
        )
        result.warnings.append("break start requires semantic verification")
    if provisional["break_end_seconds"] is not None:
        resume_refinement = timing_energy_refinement.refine_onset_around(
            ffmpeg_binary, analysis_audio, media_duration_seconds,
            provisional["break_end_seconds"], working_directory,
            f"{window_label}_resume",
        )
        result.break_end = _refine_onset_boundary(
            provisional["break_end_seconds"], resume_refinement, "resume"
        )
    result.end = TimingBoundary(
        value_seconds=round(provisional["rough_end_seconds"], 1),
        source=timing_energy_refinement.REFINEMENT_VERSION + "+rough",
        status=STATUS_REVIEW_REQUIRED,
        evidence="Phase-1 rough end; may include closing prayer",
        reason="rough_end_unverified",
    )
    result.warnings.append("rough end may include closing prayer (no prayer detection)")
    result.runtime_seconds = round(time.perf_counter() - run_started, 1)
    return result


def _refine_onset_boundary(
    phase1_value_seconds: float, refinement: dict, boundary_label: str
) -> TimingBoundary:
    """Shared onset mapping for START and BREAK RESUME (same gate, same evidence)."""
    refined = refinement.get("refined_seconds")
    if refined is None:
        return TimingBoundary(
            value_seconds=round(phase1_value_seconds, 1),
            source=activity_clusters.DETECTOR_VERSION,
            status=STATUS_REVIEW_REQUIRED,
            evidence=(
                f"no sustained {boundary_label} found ({refinement.get('status')}); "
                "Phase-1 cluster boundary kept"
            ),
            reason="no_sustained_onset",
        )
    status, evidence = STATUS_VERIFIED, f"Phase-2A sustained {boundary_label} confirmed"
    diagnostics_count = refinement.get("local_active_count")
    if isinstance(diagnostics_count, int):
        required_count = minimum_required_active_seconds()
        if diagnostics_count <= required_count + BORDERLINE_ACTIVE_COUNT_MARGIN:
            status = STATUS_REVIEW_REQUIRED
            evidence = (
                f"{boundary_label} onset has {diagnostics_count} active seconds "
                f"in its 20 s window (gate minimum {required_count}): "
                "threshold-edge (threshold_edge)"
            )
    return TimingBoundary(
        value_seconds=round(float(refined), 1),
        source=timing_energy_refinement.REFINEMENT_VERSION,
        status=status,
        evidence=evidence,
    )


def to_lecture_timing_result(result: DeterministicTimingResult) -> LectureTimingResult:
    """Revision-compatible timing (processing cuts breaks; review via ambiguities).

    Confidence values are intentionally 0.0 (no claimed confidence) and every
    REVIEW_REQUIRED boundary is listed as an ambiguity; authority lives in
    the revision status + validation, never in a percentage.
    """
    if result.start.value_seconds is None or result.end.value_seconds is None:
        raise ValueError("deterministic result has no usable start/end")
    breaks: list[BreakCandidate] = []
    if (
        result.break_start.value_seconds is not None
        and result.break_end.value_seconds is not None
        and result.break_end.value_seconds > result.break_start.value_seconds
    ):
        breaks.append(
            BreakCandidate(
                start_seconds=result.break_start.value_seconds,
                end_seconds=result.break_end.value_seconds,
                reason="implicit_break",
                confidence=0.0,
                evidence=(
                    "Deterministic activity-cluster boundary "
                    "(break start needs verification)"
                ),
            )
        )
    ambiguities = [
        f"{name}: {boundary.evidence}"
        for name, boundary in (
            ("start", result.start),
            ("break_start", result.break_start),
            ("break_end", result.break_end),
            ("end", result.end),
        )
        if boundary.status == STATUS_REVIEW_REQUIRED and boundary.value_seconds is not None
    ]
    return LectureTimingResult(
        lecture_start_seconds=result.start.value_seconds,
        lecture_end_seconds=result.end.value_seconds,
        overall_confidence=0.0,
        breaks=breaks,
        ambiguities=ambiguities,
        detected_languages=[],
    )


def validate_deterministic_timing(result: DeterministicTimingResult) -> TimingValidation:
    """Safety gate: APPROVED only when every cut-required boundary is VERIFIED."""
    errors: list[str] = []
    warnings: list[str] = []
    if result.structure == "REVIEW_STRUCTURE":
        errors.append("no dominant cluster structure")
    for boundary_name, boundary in (
        ("start", result.start),
        ("break_start", result.break_start),
        ("break_end", result.break_end),
        ("end", result.end),
    ):
        if boundary.value_seconds is None:
            continue
        if not (0 <= boundary.value_seconds <= result.media_duration_seconds + 2.0):
            errors.append(f"{boundary_name} is outside the analysis media")
        if boundary.status == STATUS_REVIEW_REQUIRED:
            warnings.append(f"{boundary_name} requires verification: {boundary.evidence}")
    if (
        result.start.value_seconds is not None
        and result.end.value_seconds is not None
        and result.end.value_seconds <= result.start.value_seconds
    ):
        errors.append("lecture end must be after lecture start")
    if (
        result.break_start.value_seconds is not None
        and result.break_end.value_seconds is not None
    ):
        if result.break_end.value_seconds <= result.break_start.value_seconds:
            errors.append("break end must be after break start")
        if not (
            result.start.value_seconds is not None
            and result.end.value_seconds is not None
            and result.start.value_seconds < result.break_start.value_seconds
            and result.break_end.value_seconds < result.end.value_seconds
        ):
            errors.append("break lies outside lecture bounds")
    required_statuses = [
        result.start.status,
        result.end.status,
    ]
    if result.break_start.value_seconds is not None:
        required_statuses.append(result.break_start.status)
    if result.break_end.value_seconds is not None:
        required_statuses.append(result.break_end.status)
    auto_process = not errors and all(status == STATUS_VERIFIED for status in required_statuses)
    return TimingValidation(
        valid=not errors,
        auto_process=auto_process,
        errors=errors,
        warnings=warnings + list(result.warnings),
    )


def result_to_note_payload(result: DeterministicTimingResult) -> dict[str, Any]:
    """Structured evidence persisted alongside the revision (JSON in note)."""
    return {
        "algorithm_version": DETERMINISTIC_TIMING_VERSION,
        "structure": result.structure,
        "selection_explanation": result.selection_explanation,
        "phase1_constants": {
            "significant_voice_seconds": 5.0,
            "continuity_gap_seconds": activity_clusters.CONTINUITY_GAP_SECONDS,
            "minimum_dominant_cluster_seconds": activity_clusters.MIN_DOMINANT_CLUSTER_SECONDS,
        },
        "phase2a_constants": {
            "level_dbfs": timing_energy_refinement.PRIMARY_ENERGY_LEVEL_DBFS,
            "activity_window_seconds": timing_energy_refinement.ACTIVITY_WINDOW_SECONDS,
            "minimum_ratio": timing_energy_refinement.MIN_ACTIVE_RATIO,
            "continuation_delay_seconds": timing_energy_refinement.CONTINUATION_DELAY_SECONDS,
            "continuation_horizon_seconds": timing_energy_refinement.CONTINUATION_HORIZON_SECONDS,
            "continuation_minimum_ratio": timing_energy_refinement.CONTINUATION_MIN_RATIO,
            "minimum_coverage_seconds": timing_energy_refinement.MIN_FORWARD_COVERAGE_SECONDS,
        },
    }
