"""Automatic live lecture attendance eligibility and award finalization."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from .models import (
    AttendancePolicy,
    LiveLectureAttendanceEvidence,
    LiveLectureFragment,
    LiveLecturePlatformOutage,
    LiveLectureSession,
    MAX_COMPLETION_DURATION_MS,
)

REASON_SESSION_NOT_STOPPED = "session_not_stopped"
REASON_ACTUAL_ELAPSED_MISSING = "actual_elapsed_missing"
REASON_COMPLETION_MANIFEST_MISSING = "completion_manifest_missing"
REASON_COMPLETION_MANIFEST_INCOMPLETE = "completion_manifest_incomplete"
REASON_COMPLETION_GAPS_UNRESOLVED = "completion_gaps_unresolved"
REASON_COMPLETION_EVIDENCE_MISSING = "completion_evidence_missing"
REASON_BLACK_VIDEO = "black_video_unreviewed"
REASON_NON_MTRACK_AUDIO = "non_mtrack_audio_unreviewed"
REASON_OUTAGE_EVIDENCE_INVALID = "outage_evidence_invalid"
REASON_ELIGIBLE_TIMELINE_ZERO = "eligible_timeline_zero"
REASON_THRESHOLD_NOT_CONFIGURED = "threshold_not_configured"
REASON_THRESHOLD_INVALID = "threshold_invalid"
REASON_THRESHOLD_MET = "threshold_met"
REASON_BELOW_THRESHOLD = "below_threshold"

FINALIZE_BATCH_SIZE = 500
_PERCENT_QUANTUM = Decimal("0.01")


def _is_int(value: object) -> bool:
    return type(value) is int


def merge_intervals(ranges: object) -> list[list[int]]:
    """Return sorted, merged half-open intervals, dropping malformed entries."""
    if not isinstance(ranges, (list, tuple)):
        return []
    result: list[list[int]] = []
    valid: list[tuple[int, int]] = []
    for item in ranges:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        start, end = item
        if not _is_int(start) or not _is_int(end) or start < 0 or end <= start:
            continue
        valid.append((start, end))
    for start, end in sorted(valid):
        if result and start <= result[-1][1]:
            result[-1][1] = max(result[-1][1], end)
        else:
            result.append([start, end])
    return result


def subtract_intervals(base: object, remove: object) -> list[list[int]]:
    """Subtract half-open remove intervals from half-open base intervals."""
    merged_base = merge_intervals(base)
    merged_remove = merge_intervals(remove)
    result: list[list[int]] = []
    remove_index = 0
    for start, end in merged_base:
        cursor = start
        while remove_index < len(merged_remove) and merged_remove[remove_index][1] <= cursor:
            remove_index += 1
        index = remove_index
        while index < len(merged_remove) and merged_remove[index][0] < end:
            remove_start, remove_end = merged_remove[index]
            if remove_start > cursor:
                result.append([cursor, min(remove_start, end)])
            cursor = max(cursor, remove_end)
            if cursor >= end:
                break
            index += 1
        if cursor < end:
            result.append([cursor, end])
    return result


def intersect_intervals(left: object, right: object) -> list[list[int]]:
    """Return the half-open intersection of two interval lists."""
    merged_left = merge_intervals(left)
    merged_right = merge_intervals(right)
    result: list[list[int]] = []
    left_index = 0
    right_index = 0
    while left_index < len(merged_left) and right_index < len(merged_right):
        start = max(merged_left[left_index][0], merged_right[right_index][0])
        end = min(merged_left[left_index][1], merged_right[right_index][1])
        if start < end:
            result.append([start, end])
        if merged_left[left_index][1] <= merged_right[right_index][1]:
            left_index += 1
        else:
            right_index += 1
    return result


def interval_size(ranges: object) -> int:
    return sum(end - start for start, end in merge_intervals(ranges))


def _merge_inclusive_ranges(ranges: object) -> list[list[int]]:
    if not isinstance(ranges, (list, tuple)):
        return []
    valid: list[tuple[int, int]] = []
    for item in ranges:
        if (
            not isinstance(item, (list, tuple))
            or len(item) != 2
            or not _is_int(item[0])
            or not _is_int(item[1])
            or item[0] < 0
            or item[1] < item[0]
        ):
            continue
        valid.append((item[0], item[1]))
    result: list[list[int]] = []
    for start, end in sorted(valid):
        if result and start <= result[-1][1] + 1:
            result[-1][1] = max(result[-1][1], end)
        else:
            result.append([start, end])
    return result


def _sequence_ranges_valid(value: object) -> bool:
    if not isinstance(value, list) or not value:
        return False
    previous_end = -1
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return False
        start, end = item
        if (
            not _is_int(start)
            or not _is_int(end)
            or start < 0
            or end < start
            or start <= previous_end
        ):
            return False
        previous_end = end
    return True


def _missing_sequence_ranges(expected: object, committed: object) -> list[list[int]]:
    if not _sequence_ranges_valid(expected):
        return [[0, 0]]
    committed_ranges = _merge_inclusive_ranges(committed)
    missing: list[list[int]] = []
    for expected_start, expected_end in expected:
        cursor = expected_start
        for committed_start, committed_end in committed_ranges:
            if committed_end < cursor:
                continue
            if committed_start > expected_end:
                break
            if committed_start > cursor:
                missing.append([cursor, min(expected_end, committed_start - 1)])
            cursor = max(cursor, committed_end + 1)
            if cursor > expected_end:
                break
        if cursor <= expected_end:
            missing.append([cursor, expected_end])
    return missing


def _missing_sequence_evidence_unresolved(
    missing_ranges: list[list[int]],
    *,
    expected_ranges: object,
    fragments: list[dict],
    eligible_ranges: list[list[int]],
    elapsed_ms: int,
) -> bool:
    """Return True when a missing sequence range may overlap eligible time.

    Each missing inclusive sequence range is bounded by the nearest committed
    fragment timings (previous fragment end to next fragment start), using the
    session edges only at the leading/trailing end. Unknown, invalid, inverted
    or inconsistent bounds fail closed; a reliable bound is acceptable only
    when it lies entirely inside already-excluded unrecovered outage time.
    """
    if not missing_ranges:
        return False
    timing_by_sequence: dict[int, tuple[int, int]] = {}
    for fragment in fragments:
        if not isinstance(fragment, dict):
            return True
        sequence = fragment.get("sequence")
        start_ms = fragment.get("start_ms")
        end_ms = fragment.get("end_ms")
        if (
            not _is_int(sequence)
            or sequence < 0
            or not any(start <= sequence <= end for start, end in expected_ranges)
            or not _is_int(start_ms)
            or not _is_int(end_ms)
            or start_ms < 0
            or end_ms <= start_ms
            or end_ms > elapsed_ms
            or sequence in timing_by_sequence
        ):
            return True
        timing_by_sequence[sequence] = (start_ms, end_ms)
    for missing_start, missing_end in missing_ranges:
        if any(
            missing_start <= sequence <= missing_end
            for sequence in timing_by_sequence
        ):
            return True
        prior_sequences = [
            sequence for sequence in timing_by_sequence if sequence < missing_start
        ]
        next_sequences = [
            sequence for sequence in timing_by_sequence if sequence > missing_end
        ]
        lower = (
            timing_by_sequence[max(prior_sequences)][1] if prior_sequences else 0
        )
        upper = (
            timing_by_sequence[min(next_sequences)][0]
            if next_sequences
            else elapsed_ms
        )
        if not 0 <= lower < upper <= elapsed_ms:
            return True
        if intersect_intervals([[lower, upper]], eligible_ranges):
            return True
    return False


def _manifest_time_ranges_valid(value: object, duration_ms: int) -> bool:
    if not isinstance(value, list):
        return False
    previous_end = -1
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return False
        start, end = item
        if (
            not _is_int(start)
            or not _is_int(end)
            or start < 0
            or end <= start
            or end > duration_ms
            or start < previous_end
        ):
            return False
        previous_end = end
    return True


def compute_eligible_timeline(
    *,
    capture_state: object,
    live_state: object,
    actual_stop_utc: datetime | None,
    actual_elapsed_ms: object,
    complete_revision: object,
    complete_manifest: object,
    committed_ranges: object,
    fragments: list[dict],
    outages: list[dict],
) -> tuple[list[list[int]], int | None, str]:
    """Return (eligible_ranges_ms, eligible_duration_ms, review_reason).

    Only confirmed platform outages not covered by live-available fragments
    are excluded. Personal disconnects and repairs are never inferred here.
    """
    if (
        capture_state != LiveLectureSession.CaptureState.STOPPED
        or live_state != LiveLectureSession.LiveState.ENDED
        or actual_stop_utc is None
    ):
        return [], None, REASON_SESSION_NOT_STOPPED
    if not _is_int(actual_elapsed_ms) or actual_elapsed_ms < 0:
        return [], None, REASON_ACTUAL_ELAPSED_MISSING
    elapsed_ms = actual_elapsed_ms
    if (
        not _is_int(complete_revision)
        or complete_revision < 1
        or not isinstance(complete_manifest, dict)
        or not complete_manifest
    ):
        return [], None, REASON_COMPLETION_MANIFEST_MISSING

    manifest = complete_manifest
    manifest_duration = manifest.get("actual_duration_ms")
    expected_ranges = manifest.get("expected_sequence_ranges")
    if (
        not _is_int(manifest_duration)
        or manifest_duration < 0
        or abs(manifest_duration - elapsed_ms) > 1000
        or not isinstance(expected_ranges, list)
        or not _sequence_ranges_valid(expected_ranges)
        or not _manifest_time_ranges_valid(
            manifest.get("source_gap_ranges_ms") or [], elapsed_ms
        )
        or not _manifest_time_ranges_valid(
            manifest.get("transport_gap_ranges_ms") or [], elapsed_ms
        )
        or not isinstance(committed_ranges, list)
    ):
        return [], None, REASON_COMPLETION_MANIFEST_INCOMPLETE

    validated_outages: list[list[int]] = []
    for outage in outages:
        start_ms = outage.get("start_ms")
        end_ms = outage.get("end_ms")
        source = outage.get("source", LiveLecturePlatformOutage.Source.ADMIN)
        if (
            not _is_int(start_ms)
            or not _is_int(end_ms)
            or start_ms < 0
            or end_ms <= start_ms
            or end_ms > MAX_COMPLETION_DURATION_MS
            or outage.get("confirmed_at") is None
            or source != LiveLecturePlatformOutage.Source.ADMIN
        ):
            return [], None, REASON_OUTAGE_EVIDENCE_INVALID
        clipped_start = max(0, start_ms)
        clipped_end = min(elapsed_ms, end_ms)
        if clipped_start < clipped_end:
            validated_outages.append([clipped_start, clipped_end])

    available_ranges: list[list[int]] = []
    for fragment in fragments:
        created_at = fragment.get("created_at")
        start_ms = fragment.get("start_ms")
        end_ms = fragment.get("end_ms")
        if created_at is None or created_at > actual_stop_utc:
            continue
        if (
            not _is_int(start_ms)
            or not _is_int(end_ms)
            or start_ms < 0
            or end_ms <= start_ms
        ):
            continue
        clipped_start = max(0, start_ms)
        clipped_end = min(elapsed_ms, end_ms)
        if clipped_start < clipped_end:
            available_ranges.append([clipped_start, clipped_end])

    outage_union = merge_intervals(validated_outages)
    available_union = merge_intervals(available_ranges)
    unrecovered_outages = subtract_intervals(outage_union, available_union)
    eligible_ranges = subtract_intervals([[0, elapsed_ms]], unrecovered_outages)
    eligible_duration_ms = interval_size(eligible_ranges)

    review_reason = ""
    manifest_gap_ranges = merge_intervals(
        list(manifest.get("source_gap_ranges_ms") or [])
        + list(manifest.get("transport_gap_ranges_ms") or [])
    )
    remaining_manifest_gaps = intersect_intervals(manifest_gap_ranges, eligible_ranges)
    missing_ranges = _missing_sequence_ranges(expected_ranges, committed_ranges)
    if remaining_manifest_gaps:
        review_reason = REASON_COMPLETION_GAPS_UNRESOLVED
    elif missing_ranges and _missing_sequence_evidence_unresolved(
        missing_ranges,
        expected_ranges=expected_ranges,
        fragments=fragments,
        eligible_ranges=eligible_ranges,
        elapsed_ms=elapsed_ms,
    ):
        review_reason = REASON_COMPLETION_EVIDENCE_MISSING
    elif any(fragment.get("video_origin") == "black" for fragment in fragments):
        review_reason = REASON_BLACK_VIDEO
    elif any(fragment.get("audio_origin") != "m-track" for fragment in fragments):
        review_reason = REASON_NON_MTRACK_AUDIO
    elif eligible_duration_ms <= 0:
        review_reason = REASON_ELIGIBLE_TIMELINE_ZERO
    return eligible_ranges, eligible_duration_ms, review_reason


def _normalized_threshold(threshold: object) -> tuple[Decimal | None, bool]:
    if threshold is None:
        return None, False
    if not isinstance(threshold, Decimal):
        return None, True
    if not Decimal("1") <= threshold <= Decimal("100"):
        return None, True
    return threshold.quantize(_PERCENT_QUANTUM, rounding=ROUND_HALF_UP), False


def evaluate_live_attendance(
    *,
    watched_ranges_ms: object,
    eligible_ranges_ms: list[list[int]],
    eligible_duration_ms: int | None,
    threshold_percent: object,
    review_reason: str,
) -> dict:
    """Return the canonical evidence outcome for one student and session."""
    threshold, threshold_invalid = _normalized_threshold(threshold_percent)
    eligible_watched_ms: int | None = None
    attendance_percent: Decimal | None = None
    if eligible_duration_ms is not None:
        eligible_watched_ms = interval_size(
            intersect_intervals(watched_ranges_ms, eligible_ranges_ms)
        )
        if eligible_duration_ms > 0:
            attendance_percent = (
                Decimal(eligible_watched_ms) * Decimal(100) / Decimal(eligible_duration_ms)
            ).quantize(_PERCENT_QUANTUM, rounding=ROUND_HALF_UP)

    if review_reason:
        status = LiveLectureAttendanceEvidence.Status.PENDING_REVIEW
        outcome_reason = review_reason
    elif eligible_duration_ms is None or eligible_duration_ms <= 0:
        status = LiveLectureAttendanceEvidence.Status.PENDING_REVIEW
        outcome_reason = REASON_ELIGIBLE_TIMELINE_ZERO
    elif threshold_invalid:
        status = LiveLectureAttendanceEvidence.Status.PENDING_REVIEW
        outcome_reason = REASON_THRESHOLD_INVALID
    elif threshold is None:
        status = LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD
        outcome_reason = REASON_THRESHOLD_NOT_CONFIGURED
    elif attendance_percent is not None and attendance_percent >= threshold:
        status = LiveLectureAttendanceEvidence.Status.AWARDED
        outcome_reason = REASON_THRESHOLD_MET
    else:
        status = LiveLectureAttendanceEvidence.Status.NOT_AWARDED
        outcome_reason = REASON_BELOW_THRESHOLD

    return {
        "status": status,
        "eligible_duration_ms": eligible_duration_ms,
        "eligible_watched_ms": eligible_watched_ms,
        "attendance_percent": attendance_percent,
        "threshold_percent": threshold,
        "outcome_reason": outcome_reason,
    }


def finalize_live_attendance_for_session(
    session_id, *, revoke_awarded: bool = False
) -> dict:
    """Idempotently finalize terminal live attendance for one session.

    Routine calls preserve existing awards. Explicit outage/admin changes pass
    revoke_awarded=True so previously awarded evidence is re-evaluated.
    """
    with transaction.atomic():
        session = (
            LiveLectureSession.objects.select_for_update()
            .filter(pk=session_id)
            .first()
        )
        if session is None:
            return {"session_id": str(session_id), "checked": 0, "updated": 0, "awarded": 0}
        fragments = list(
            LiveLectureFragment.objects.filter(session_id=session.pk)
            .order_by("start_ms", "pk")
            .values(
                "sequence",
                "start_ms",
                "end_ms",
                "created_at",
                "video_origin",
                "audio_origin",
            )
        )
        outages = list(
            LiveLecturePlatformOutage.objects.filter(session_id=session.pk)
            .order_by("start_ms", "pk")
            .values("start_ms", "end_ms", "confirmed_at", "source")
        )
        threshold = (
            AttendancePolicy.objects.filter(singleton="default")
            .values_list("live_attendance_threshold_percent", flat=True)
            .first()
        )
        eligible_ranges, eligible_duration, review_reason = compute_eligible_timeline(
            capture_state=session.capture_state,
            live_state=session.live_state,
            actual_stop_utc=session.actual_stop_utc,
            actual_elapsed_ms=session.actual_elapsed_ms,
            complete_revision=session.complete_revision,
            complete_manifest=session.complete_manifest,
            committed_ranges=session.committed_ranges,
            fragments=fragments,
            outages=outages,
        )
        now = timezone.now()
        checked = 0
        updated = 0
        awarded = 0
        last_pk = 0
        while True:
            batch = list(
                LiveLectureAttendanceEvidence.objects.select_for_update()
                .filter(lecture_session_id=session.pk, pk__gt=last_pk)
                .order_by("pk")[:FINALIZE_BATCH_SIZE]
            )
            if not batch:
                break
            last_pk = batch[-1].pk
            changed = []
            for evidence in batch:
                checked += 1
                was_awarded = (
                    evidence.status == LiveLectureAttendanceEvidence.Status.AWARDED
                )
                if was_awarded and not revoke_awarded:
                    continue
                evaluation = evaluate_live_attendance(
                    watched_ranges_ms=evidence.watched_ranges_ms,
                    eligible_ranges_ms=eligible_ranges,
                    eligible_duration_ms=eligible_duration,
                    threshold_percent=threshold,
                    review_reason=review_reason,
                )
                is_awarded = (
                    evaluation["status"] == LiveLectureAttendanceEvidence.Status.AWARDED
                )
                awarded_at = (evidence.awarded_at or now) if is_awarded else None
                values = {**evaluation, "awarded_at": awarded_at}
                if all(getattr(evidence, field) == value for field, value in values.items()):
                    continue
                for field, value in values.items():
                    setattr(evidence, field, value)
                evidence.evaluated_at = now
                evidence.updated_at = now
                changed.append(evidence)
                if is_awarded and not was_awarded:
                    awarded += 1
            if changed:
                LiveLectureAttendanceEvidence.objects.bulk_update(
                    changed,
                    [
                        "status",
                        "eligible_duration_ms",
                        "eligible_watched_ms",
                        "attendance_percent",
                        "threshold_percent",
                        "awarded_at",
                        "evaluated_at",
                        "outcome_reason",
                        "updated_at",
                    ],
                )
                updated += len(changed)
        return {
            "session_id": str(session.pk),
            "checked": checked,
            "updated": updated,
            "awarded": awarded,
        }


__all__ = [
    "compute_eligible_timeline",
    "evaluate_live_attendance",
    "finalize_live_attendance_for_session",
    "intersect_intervals",
    "interval_size",
    "merge_intervals",
    "subtract_intervals",
]
