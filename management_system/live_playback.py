"""Protected student playback and bounded live attendance evidence."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.urls import reverse

from .academic_access import user_can_write_offering_activity
from .live_streaming import MAX_COMPLETION_DURATION_MS, fragment_storage_path
from .models import (
    LiveLectureAttendanceEvidence,
    LiveLectureFragment,
    LiveLectureSession,
    LiveViewingSession,
    User,
)

LIVE_HEARTBEAT_MS = 15_000
LIVE_LEASE_SECONDS = 60
LIVE_PLAYLIST_SEGMENTS = 10
LIVE_MAX_HEARTBEAT_RANGES = 4


def live_view_cookie_name(lecture_session_id) -> str:
    return f"live_view_{lecture_session_id}"


class LivePlaybackError(Exception):
    """Expected, safe student live-playback rejection."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


def _fail(code: str, status: int = 400) -> None:
    raise LivePlaybackError(code, status)


def _merge_ranges(ranges: list[list[int]]) -> list[list[int]]:
    result: list[list[int]] = []
    for start, end in sorted(ranges):
        if result and start <= result[-1][1]:
            result[-1][1] = max(result[-1][1], end)
        else:
            result.append([start, end])
    return result


def _range_size(ranges: list[list[int]]) -> int:
    return sum(end - start for start, end in ranges)


def _heartbeat_credit_ms(active_ms: int, elapsed_ms: int) -> int:
    """Cap client playback time by measured server elapsed time and cadence."""
    server_elapsed_ms = max(0, min(LIVE_HEARTBEAT_MS, elapsed_ms))
    return min(active_ms, server_elapsed_ms)


def _contains_ranges(available: list[list[int]], requested: list[list[int]]) -> bool:
    index = 0
    for start, end in requested:
        while index < len(available) and available[index][1] <= start:
            index += 1
        if index >= len(available) or available[index][0] > start or available[index][1] < end:
            return False
    return True


def _lecture_session_for_offering(offering_id: int) -> LiveLectureSession | None:
    now = timezone.now()
    return (
        LiveLectureSession.objects.select_related(
            "schedule__meeting__course_offering__academic_year_level__academic_year",
        )
        .filter(
            schedule__meeting__course_offering_id=offering_id,
            schedule__meeting__course_offering__status="published",
            schedule__meeting__academic_year_level__academic_year__is_active=True,
            capture_state=LiveLectureSession.CaptureState.RECORDING,
            live_state=LiveLectureSession.LiveState.ACTIVE,
            effective_stop_utc__gt=now,
            actual_stop_utc__isnull=True,
        )
        .order_by("-created_at")
        .first()
    )


def current_live_session_for_offering(user, offering_id: int) -> LiveLectureSession | None:
    """Return a currently active lecture only to an actively enrolled student."""
    if not settings.LIVE_STREAMING_DEPLOYMENT_ENABLED:
        return None
    if not user.is_authenticated or not user.role or user.role.role != "student":
        return None
    session = _lecture_session_for_offering(offering_id)
    if session is None:
        return None
    offering = session.schedule.meeting.course_offering
    return session if user_can_write_offering_activity(user, offering) else None


def _check_student_access(user, lecture_session: LiveLectureSession) -> None:
    if not user.is_authenticated or not user.role or user.role.role != "student":
        _fail("forbidden", 403)
    offering = lecture_session.schedule.meeting.course_offering
    if not user_can_write_offering_activity(user, offering):
        _fail("forbidden", 403)


def _session_is_live(lecture_session: LiveLectureSession, now) -> bool:
    return bool(
        settings.LIVE_STREAMING_DEPLOYMENT_ENABLED
        and lecture_session.capture_state == LiveLectureSession.CaptureState.RECORDING
        and lecture_session.live_state == LiveLectureSession.LiveState.ACTIVE
        and lecture_session.actual_stop_utc is None
        and now < lecture_session.effective_stop_utc
    )


def _playlist_window(
    lecture_session: LiveLectureSession,
    position_ms: int | None = None,
) -> tuple[list[LiveLectureFragment], int]:
    ranges = lecture_session.committed_ranges or []
    if not ranges:
        return [], 0
    start, end = ranges[-1]
    first_sequence = max(start, end - LIVE_PLAYLIST_SEGMENTS + 1)
    if position_ms is not None:
        resume_fragment = lecture_session.fragments.filter(
            start_ms__lte=position_ms,
            end_ms__gt=position_ms,
        ).order_by("sequence").first()
        if resume_fragment is None:
            # A resume cursor in a media gap must wait for a backfill or an
            # explicit later resume. Do not jump the student to the live edge.
            return [], 0
        containing_range = next(
            ((range_start, range_end) for range_start, range_end in ranges
             if range_start <= resume_fragment.sequence <= range_end),
            None,
        )
        if containing_range is None:
            return [], 0
        start, end = containing_range
        first_sequence = max(start, resume_fragment.sequence - 2)
    fragments = list(
        lecture_session.fragments.filter(sequence__gte=first_sequence, sequence__lte=end)
        .filter(sequence__lte=first_sequence + LIVE_PLAYLIST_SEGMENTS - 1)
        .order_by("sequence")
    )
    expected_count = min(end, first_sequence + LIVE_PLAYLIST_SEGMENTS - 1) - first_sequence + 1
    if not fragments or len(fragments) != expected_count:
        return [], first_sequence
    return fragments, first_sequence


def _resume_offset_ms(fragments: list[LiveLectureFragment], position_ms: int) -> int:
    """Translate a capture-time cursor into HLS playlist time across gaps."""
    offset_ms = 0
    for fragment in fragments:
        if fragment.start_ms <= position_ms < fragment.end_ms:
            return offset_ms + position_ms - fragment.start_ms
        if fragment.end_ms <= position_ms:
            offset_ms += fragment.duration_ms
        else:
            _fail("live_waiting_for_media", 503)
    _fail("live_waiting_for_media", 503)


def start_live_viewing_session(
    user,
    lecture_session: LiveLectureSession,
) -> tuple[LiveViewingSession, str, int, int | None]:
    """Replace the student's prior live lease and issue a one-use bearer secret."""
    now = timezone.now()
    if not _session_is_live(lecture_session, now):
        _fail("live_ended", 410)

    token = secrets.token_urlsafe(32)
    with transaction.atomic():
        # Serialize new-device starts on the account row; the conditional unique
        # constraint is a second guard for concurrent login/device requests.
        User.objects.select_for_update().get(pk=user.pk)
        lecture_session = (
            LiveLectureSession.objects.select_for_update(of=("self",))
            .select_related("schedule__meeting__course_offering__academic_year_level__academic_year")
            .get(session_id=lecture_session.session_id)
        )
        _check_student_access(user, lecture_session)
        if not _session_is_live(lecture_session, timezone.now()):
            _fail("live_ended", 410)
        LiveViewingSession.objects.select_for_update().filter(
            student=user,
            ended_at__isnull=True,
        ).update(ended_at=now)
        view = LiveViewingSession.objects.create(
            student=user,
            lecture_session=lecture_session,
            session_id=secrets.token_urlsafe(32),
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            last_heartbeat=now,
            expires_at=now + timedelta(seconds=LIVE_LEASE_SECONDS),
        )
        evidence, _created = LiveLectureAttendanceEvidence.objects.get_or_create(
            student=user,
            lecture_session=lecture_session,
        )
        if (
            lecture_session.complete_manifest.get("source_gap_ranges_ms")
            or lecture_session.complete_manifest.get("transport_gap_ranges_ms")
            or lecture_session.fragments.filter(video_origin="black").exists()
            or lecture_session.fragments.exclude(audio_origin="m-track").exists()
        ):
            evidence.status = LiveLectureAttendanceEvidence.Status.PENDING_REVIEW
            evidence.save(update_fields=["status", "updated_at"])

    resume_position = evidence.last_position_ms
    fragments, _first_sequence = _playlist_window(lecture_session, resume_position)
    first_start = fragments[0].start_ms if fragments else (resume_position or 0)
    return view, token, int(first_start), resume_position


def _view_session(
    user,
    viewer_session_id: str,
    token: str,
    *,
    check_access: bool = True,
) -> LiveViewingSession:
    if not user.is_authenticated:
        _fail("unauthenticated", 401)
    if not isinstance(viewer_session_id, str) or len(viewer_session_id) > 64:
        _fail("session_not_found", 404)
    if not isinstance(token, str) or not 32 <= len(token) <= 64:
        _fail("forbidden", 403)
    view = (
        LiveViewingSession.objects.select_related(
            "lecture_session__schedule__meeting__course_offering__academic_year_level__academic_year",
        )
        .filter(session_id=viewer_session_id)
        .first()
    )
    if view is None or view.student_id != user.pk:
        _fail("session_not_found", 404)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(digest, view.token_hash):
        _fail("forbidden", 403)
    if check_access:
        _check_student_access(user, view.lecture_session)
    return view


def authorize_live_view(user, viewer_session_id: str, token: str) -> LiveViewingSession:
    view = _view_session(user, viewer_session_id, token)
    now = timezone.now()
    if view.ended_at is not None or now >= view.expires_at:
        _fail("viewer_expired", 401)
    if not _session_is_live(view.lecture_session, now):
        _fail("live_ended", 410)
    return view


def live_view_status(user, lecture_session_id, viewer_session_id: str, token: str) -> dict:
    view = _view_session(user, viewer_session_id, token)
    if str(view.lecture_session_id) != str(lecture_session_id):
        _fail("forbidden", 403)
    now = timezone.now()
    lecture_session = view.lecture_session
    ended = not _session_is_live(lecture_session, now)
    expired = view.ended_at is not None or now >= view.expires_at
    evidence = LiveLectureAttendanceEvidence.objects.filter(
        student=view.student,
        lecture_session=lecture_session,
    ).first()
    resume_position = evidence.last_position_ms if evidence else None
    fragments, _first_sequence = _playlist_window(lecture_session, resume_position)
    timeline_start_ms = fragments[0].start_ms if fragments else (resume_position or 0)
    return {
        "version": 1,
        "live_state": "ended" if ended else "active",
        "viewer_state": "expired" if expired else "active",
        "effective_stop_utc": lecture_session.effective_stop_utc.isoformat(),
        "actual_stop_utc": lecture_session.actual_stop_utc.isoformat() if lecture_session.actual_stop_utc else None,
        "timeline_start_ms": timeline_start_ms,
        "safe_to_delete_local": False,
    }


def build_live_playlist(user, lecture_session_id, viewer_session_id: str, token: str) -> str:
    view = authorize_live_view(user, viewer_session_id, token)
    if str(view.lecture_session_id) != str(lecture_session_id):
        _fail("forbidden", 403)
    lecture_session = view.lecture_session
    evidence = LiveLectureAttendanceEvidence.objects.filter(
        student=view.student,
        lecture_session=lecture_session,
    ).first()
    resume_position = evidence.last_position_ms if evidence else None
    fragments, first_sequence = _playlist_window(lecture_session, resume_position)
    if not fragments:
        _fail("live_waiting_for_media", 503)
    target_duration = max(1, math.ceil(max(fragment.duration_ms for fragment in fragments) / 1000))
    query = urlencode({"viewer_session": view.session_id})
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target_duration}",
        f"#EXT-X-MEDIA-SEQUENCE:{first_sequence}",
    ]
    if resume_position is not None and fragments:
        resume_offset = _resume_offset_ms(fragments, resume_position) / 1000.0
        lines.append(f"#EXT-X-START:TIME-OFFSET={resume_offset:.3f},PRECISE=YES")
    for fragment in fragments:
        if fragment.discontinuity:
            lines.append("#EXT-X-DISCONTINUITY")
        lines.extend([
            f"#EXT-X-PROGRAM-DATE-TIME:{(lecture_session.capture_anchor_utc + timedelta(milliseconds=fragment.start_ms)).isoformat().replace('+00:00', 'Z')}",
            f"#EXTINF:{fragment.duration_ms / 1000:.3f},",
            f"{reverse('live-lecture-segment', args=[lecture_session.session_id, fragment.sequence])}?{query}",
        ])
    return "\n".join(lines) + "\n"


def live_fragment_internal_path(user, lecture_session_id, sequence: int, viewer_session_id: str, token: str) -> str:
    view = authorize_live_view(user, viewer_session_id, token)
    if str(view.lecture_session_id) != str(lecture_session_id):
        _fail("forbidden", 403)
    fragment = LiveLectureFragment.objects.filter(
        session_id=lecture_session_id,
        sequence=sequence,
    ).first()
    if fragment is None:
        _fail("segment_not_found", 404)
    path = fragment_storage_path(view.lecture_session_id, sequence)
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        _fail("segment_unavailable", 503)
    try:
        if path.stat().st_size != fragment.size_bytes:
            _fail("segment_unavailable", 503)
    except OSError:
        _fail("segment_unavailable", 503)
    return f"/_protected_live_media/{view.lecture_session_id}/{sequence:04d}.ts"


def _normalize_heartbeat(payload: object) -> tuple[str, str, int, int, list[list[int]], str]:
    keys = {"version", "viewer_session_id", "token", "sequence", "active_ms", "watched_ranges_ms"}
    if not isinstance(payload, dict) or set(payload) != keys:
        _fail("invalid_live_heartbeat")
    if type(payload["version"]) is not int or payload["version"] != 1:
        _fail("invalid_live_heartbeat")
    viewer_session_id = payload["viewer_session_id"]
    token = payload["token"]
    if not isinstance(viewer_session_id, str) or not 1 <= len(viewer_session_id) <= 64:
        _fail("invalid_live_heartbeat")
    if not isinstance(token, str) or not 32 <= len(token) <= 64:
        _fail("invalid_live_heartbeat")
    sequence = payload["sequence"]
    active_ms = payload["active_ms"]
    if type(sequence) is not int or not 1 <= sequence <= 2_147_483_647:
        _fail("invalid_live_heartbeat")
    if type(active_ms) is not int or not 0 <= active_ms <= LIVE_HEARTBEAT_MS:
        _fail("invalid_live_heartbeat")
    raw_ranges = payload["watched_ranges_ms"]
    if not isinstance(raw_ranges, list) or len(raw_ranges) > LIVE_MAX_HEARTBEAT_RANGES:
        _fail("invalid_live_heartbeat")
    ranges = []
    for item in raw_ranges:
        if not isinstance(item, list) or len(item) != 2:
            _fail("invalid_live_heartbeat")
        start, end = item
        if type(start) is not int or type(end) is not int or start < 0 or end <= start or end > MAX_COMPLETION_DURATION_MS:
            _fail("invalid_live_heartbeat")
        ranges.append([start, end])
    normalized_ranges = _merge_ranges(ranges)
    canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return viewer_session_id, token, sequence, active_ms, normalized_ranges, digest


def apply_live_heartbeat(user, payload: object) -> dict:
    viewer_session_id, token, sequence, active_ms, ranges, digest = _normalize_heartbeat(payload)
    view = _view_session(user, viewer_session_id, token, check_access=False)
    with transaction.atomic():
        # Match start/stop lock order: lecture session, viewer lease, evidence.
        lecture_session = LiveLectureSession.objects.select_for_update(of=("self",)).select_related(
            "schedule__meeting__course_offering__academic_year_level__academic_year",
        ).get(pk=view.lecture_session_id)
        view = LiveViewingSession.objects.select_for_update().get(pk=view.pk)
        view.lecture_session = lecture_session
        now = timezone.now()
        _check_student_access(user, lecture_session)
        if view.ended_at is not None or now >= view.expires_at:
            _fail("viewer_expired", 401)
        if not _session_is_live(view.lecture_session, now):
            _fail("live_ended", 410)
        if sequence == view.heartbeat_sequence and digest == view.last_payload_digest:
            return view.last_acknowledgement
        if sequence <= view.heartbeat_sequence:
            _fail("heartbeat_sequence_conflict", 409)

        elapsed_ms = max(0, min(LIVE_HEARTBEAT_MS, int((now - view.last_heartbeat).total_seconds() * 1000)))
        credited_ms = _heartbeat_credit_ms(active_ms, elapsed_ms)
        if _range_size(ranges) > credited_ms:
            _fail("invalid_live_heartbeat")

        evidence = LiveLectureAttendanceEvidence.objects.select_for_update().filter(
            student=user,
            lecture_session=view.lecture_session,
        ).first()
        if evidence is None:
            evidence = LiveLectureAttendanceEvidence.objects.create(
                student=user,
                lecture_session=view.lecture_session,
            )
        if ranges:
            requested_media = Q()
            for start, end in ranges:
                requested_media |= Q(start_ms__lt=end, end_ms__gt=start)
            available = _merge_ranges([
                [start, end]
                for start, end in LiveLectureFragment.objects.filter(
                    session_id=view.lecture_session_id,
                ).filter(requested_media).order_by("start_ms").values_list("start_ms", "end_ms")
            ])
            if not _contains_ranges(available, ranges):
                _fail("live_media_range_unavailable", 409)
            evidence.watched_ranges_ms = _merge_ranges((evidence.watched_ranges_ms or []) + ranges)
            evidence.unique_watched_ms = _range_size(evidence.watched_ranges_ms)
            evidence.last_position_ms = ranges[-1][1]
            if view.lecture_session.complete_manifest.get("source_gap_ranges_ms") or view.lecture_session.complete_manifest.get("transport_gap_ranges_ms"):
                evidence.status = LiveLectureAttendanceEvidence.Status.PENDING_REVIEW
            evidence.save(update_fields=[
                "watched_ranges_ms", "unique_watched_ms", "last_position_ms", "status", "updated_at",
            ])

        view.last_heartbeat = now
        view.expires_at = now + timedelta(seconds=LIVE_LEASE_SECONDS)
        view.heartbeat_sequence = sequence
        acknowledgement = {
            "version": 1,
            "status": "ok",
            "viewer_session_id": view.session_id,
            "lecture_session_id": str(view.lecture_session_id),
            "heartbeat_sequence": sequence,
            "lease_expires_at": view.expires_at.isoformat(),
            "credited_active_ms": credited_ms,
            "unique_watched_ms": evidence.unique_watched_ms,
            "watched_ranges_ms": evidence.watched_ranges_ms,
            "attendance_status": evidence.status,
        }
        view.last_payload_digest = digest
        view.last_acknowledgement = acknowledgement
        view.save(update_fields=[
            "last_heartbeat", "expires_at", "heartbeat_sequence",
            "last_payload_digest", "last_acknowledgement",
        ])
        return acknowledgement


def live_fragment_file_response_headers(path: str) -> dict[str, str]:
    return {
        "X-Accel-Redirect": path,
        "Content-Type": "video/mp2t",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
