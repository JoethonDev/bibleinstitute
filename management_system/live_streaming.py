"""Durable state and private storage for live lecture fragment ingest."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import uuid
from datetime import datetime, timedelta, timezone as datetime_timezone
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (
    LiveLectureAttendanceEvidence,
    LiveLectureFragment,
    LiveLectureSchedule,
    LiveLectureSession,
    LiveStreamingSettings,
    PublicationStatus,
)


MAX_METADATA_BYTES = 2048
MAX_FRAGMENT_BYTES = 8 * 1024 * 1024
MAX_FRAGMENT_DURATION_MS = 15_000
MAX_FRAGMENT_SEQUENCE = 6000
LIVE_DISK_RESERVE_BYTES = 10 * 1024**3
MAX_COMPLETION_JSON_BYTES = 64 * 1024
MAX_COMPLETION_DURATION_MS = 24 * 60 * 60 * 1000
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PART_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")


class LiveLectureError(Exception):
    """A safe machine-readable live-ingest rejection."""

    def __init__(self, error_code: str, status: int = 400):
        super().__init__(error_code)
        self.error_code = error_code
        self.status = status


def _fail(code: str, status: int = 400) -> None:
    raise LiveLectureError(code, status)


def _integer(value, *, minimum: int, maximum: int, code: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        _fail(code)
    return value


def _utc_datetime(value, *, code: str) -> datetime:
    if not isinstance(value, str) or not value or len(value) > 40:
        _fail(code)
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        _fail(code)
    if timezone.is_naive(parsed) or parsed.utcoffset() != timedelta(0):
        _fail(code)
    return parsed.astimezone(datetime_timezone.utc)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(datetime_timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_open_payload(payload: object) -> dict:
    keys = {
        "version", "recording_session_id", "capture_run_id", "room", "channel",
        "offering_id", "scheduled_start_utc", "effective_stop_utc", "capture_anchor_utc",
        "video", "audio",
    }
    if not isinstance(payload, dict) or set(payload) != keys:
        _fail("invalid_session")
    if payload["version"] != 1 or isinstance(payload["version"], bool):
        _fail("invalid_session")
    for field in ("recording_session_id", "capture_run_id"):
        value = payload[field]
        if not isinstance(value, str) or not _SESSION_ID_RE.fullmatch(value):
            _fail("invalid_session")
    room = _integer(payload["room"], minimum=1, maximum=32_767, code="invalid_session")
    channel = _integer(payload["channel"], minimum=1, maximum=32_767, code="invalid_session")
    offering_id = _integer(payload["offering_id"], minimum=1, maximum=2_147_483_647, code="invalid_session")
    scheduled_start = _utc_datetime(payload["scheduled_start_utc"], code="invalid_session")
    effective_stop = _utc_datetime(payload["effective_stop_utc"], code="invalid_session")
    capture_anchor = _utc_datetime(payload["capture_anchor_utc"], code="invalid_session")
    if effective_stop <= scheduled_start or capture_anchor > scheduled_start:
        _fail("invalid_session")

    video = payload["video"]
    if not isinstance(video, dict) or set(video) != {
        "codec", "width", "height", "fps", "bitrate_limit_kbps",
    } or any(type(video[key]) is not int for key in ("width", "height", "fps", "bitrate_limit_kbps")) or video != {
        "codec": "h264", "width": 1280, "height": 720, "fps": 12,
        "bitrate_limit_kbps": 1024,
    }:
        _fail("unsupported_stream_profile")
    audio = payload["audio"]
    if not isinstance(audio, dict) or set(audio) != {"codec", "channels", "bitrate_kbps"} or any(
        type(audio[key]) is not int for key in ("channels", "bitrate_kbps")
    ) or audio != {
        "codec": "aac", "channels": 1, "bitrate_kbps": 128,
    }:
        _fail("unsupported_stream_profile")

    return {
        "version": 1,
        "recording_session_id": payload["recording_session_id"],
        "capture_run_id": payload["capture_run_id"],
        "room": room,
        "channel": channel,
        "offering_id": offering_id,
        "scheduled_start_utc": _iso_utc(scheduled_start),
        "effective_stop_utc": _iso_utc(effective_stop),
        "capture_anchor_utc": _iso_utc(capture_anchor),
        "video": video.copy(),
        "audio": audio.copy(),
    }


def _merge_sequence(ranges: list, sequence: int) -> list[list[int]]:
    merged: list[list[int]] = []
    for start, end in sorted([list(item) for item in ranges] + [[sequence, sequence]]):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _normalize_sequence_ranges(value: object) -> list[list[int]]:
    if not isinstance(value, list) or len(value) > MAX_FRAGMENT_SEQUENCE:
        _fail("invalid_completion")
    result: list[list[int]] = []
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            _fail("invalid_completion")
        start = _integer(item[0], minimum=0, maximum=MAX_FRAGMENT_SEQUENCE - 1, code="invalid_completion")
        end = _integer(item[1], minimum=start, maximum=MAX_FRAGMENT_SEQUENCE - 1, code="invalid_completion")
        if result and start <= result[-1][1]:
            _fail("invalid_completion")
        if result and start == result[-1][1] + 1:
            result[-1][1] = end
        else:
            result.append([start, end])
    return result


def _subtract_sequence_ranges(expected: list[list[int]], committed: list[list[int]]) -> list[list[int]]:
    missing: list[list[int]] = []
    for expected_start, expected_end in expected:
        cursor = expected_start
        for committed_start, committed_end in committed:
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


def _normalize_time_ranges(value: object, duration_ms: int) -> list[list[int]]:
    if not isinstance(value, list) or len(value) > MAX_FRAGMENT_SEQUENCE:
        _fail("invalid_completion")
    result: list[list[int]] = []
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            _fail("invalid_completion")
        start = _integer(item[0], minimum=0, maximum=duration_ms, code="invalid_completion")
        end = _integer(item[1], minimum=1, maximum=duration_ms, code="invalid_completion")
        if end <= start or (result and start < result[-1][1]):
            _fail("invalid_completion")
        result.append([start, end])
    return result


def _normalize_repair_provenance(value: object) -> list[dict]:
    if not isinstance(value, list) or len(value) > MAX_FRAGMENT_SEQUENCE:
        _fail("invalid_completion")
    records = []
    for record in value:
        if not isinstance(record, dict) or not record:
            _fail("invalid_completion")
        normalized = {}
        for key, item in record.items():
            if not isinstance(key, str) or not 1 <= len(key) <= 64:
                _fail("invalid_completion")
            if isinstance(item, bool) or item is None:
                normalized[key] = item
            elif isinstance(item, int) and 0 <= item <= 2_147_483_647:
                normalized[key] = item
            elif isinstance(item, str) and len(item) <= 255 and not any(ord(char) < 32 for char in item):
                normalized[key] = item
            else:
                _fail("invalid_completion")
        records.append(normalized)
    return records


def _normalize_completion(payload: object) -> dict:
    keys = {
        "version", "revision", "expected_sequence_ranges", "actual_duration_ms",
        "source_gap_ranges_ms", "transport_gap_ranges_ms", "repair_provenance", "intended_parts",
    }
    if not isinstance(payload, dict) or set(payload) != keys:
        _fail("invalid_completion")
    if payload["version"] != 1 or isinstance(payload["version"], bool):
        _fail("invalid_completion")
    revision = _integer(payload["revision"], minimum=1, maximum=65_535, code="invalid_completion")
    duration = _integer(
        payload["actual_duration_ms"],
        minimum=0,
        maximum=MAX_COMPLETION_DURATION_MS,
        code="invalid_completion",
    )
    parts = payload["intended_parts"]
    if not isinstance(parts, list) or not 1 <= len(parts) <= 2:
        _fail("invalid_completion")
    normalized_parts = []
    for part_id in parts:
        if not isinstance(part_id, str) or not _PART_ID_RE.fullmatch(part_id) or part_id in normalized_parts:
            _fail("invalid_completion")
        normalized_parts.append(part_id)
    result = {
        "version": 1,
        "revision": revision,
        "expected_sequence_ranges": _normalize_sequence_ranges(payload["expected_sequence_ranges"]),
        "actual_duration_ms": duration,
        "source_gap_ranges_ms": _normalize_time_ranges(payload["source_gap_ranges_ms"], duration),
        "transport_gap_ranges_ms": _normalize_time_ranges(payload["transport_gap_ranges_ms"], duration),
        "repair_provenance": _normalize_repair_provenance(payload["repair_provenance"]),
        "intended_parts": normalized_parts,
    }
    try:
        encoded = json.dumps(result, separators=(",", ":"), sort_keys=True).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise LiveLectureError("invalid_completion") from exc
    if len(encoded) > MAX_COMPLETION_JSON_BYTES:
        _fail("invalid_completion")
    return result


def _expected_ranges(session: LiveLectureSession) -> list[list[int]]:
    if session.complete_revision:
        return session.complete_manifest.get("expected_sequence_ranges", [])
    if not session.committed_ranges:
        return []
    return [[0, session.committed_ranges[-1][1]]]


def live_status(session: LiveLectureSession) -> dict:
    committed = session.committed_ranges or []
    return {
        "version": 1,
        "session_id": str(session.session_id),
        "committed_ranges": committed,
        "missing_ranges": _subtract_sequence_ranges(_expected_ranges(session), committed),
        "capture_state": session.capture_state,
        "live_state": session.live_state,
        "processing_state": session.processing_state,
        "accepted_deadline_version": session.accepted_deadline_version,
        # R2, academic backup, publication, terminal close and references must
        # all be verified before an upstream spool can be removed.
        "safe_to_delete_local": False,
    }


def _find_session(session_id: uuid.UUID, *, lock: bool = False) -> LiveLectureSession:
    queryset = LiveLectureSession.objects
    if lock:
        queryset = queryset.select_for_update()
    session = queryset.filter(session_id=session_id).first()
    if session is None:
        _fail("session_not_found", 404)
    return session


def open_live_session(payload: object) -> tuple[LiveLectureSession, bool]:
    """Open or resume a local capture identity against the admin schedule map."""
    if not settings.LIVE_STREAMING_DEPLOYMENT_ENABLED:
        _fail("live_streaming_disabled", 503)
    normalized = _normalize_open_payload(payload)
    with transaction.atomic():
        existing = LiveLectureSession.objects.select_for_update().filter(
            recording_session_id=normalized["recording_session_id"],
        ).first()
        if existing:
            if existing.request_metadata != normalized:
                _fail("session_conflict", 409)
            return existing, False

        settings_row = LiveStreamingSettings.objects.select_for_update().filter(singleton="default").first()
        if settings_row is None or not settings_row.is_enabled:
            _fail("live_streaming_disabled", 503)

        scheduled_start = _utc_datetime(normalized["scheduled_start_utc"], code="invalid_session")
        meeting_date = timezone.localdate(scheduled_start)
        schedule = LiveLectureSchedule.objects.select_for_update().select_related(
            "meeting__course_offering__academic_year_level__academic_year",
        ).filter(
            meeting_date=meeting_date,
            room=normalized["room"],
            channel=normalized["channel"],
            meeting__course_offering_id=normalized["offering_id"],
            meeting__course_offering__status=PublicationStatus.PUBLISHED,
            meeting__academic_year_level__academic_year__is_active=True,
        ).first()
        if schedule is None:
            _fail("lecture_not_scheduled", 409)

        if LiveLectureSession.objects.filter(schedule=schedule).exists():
            _fail("session_conflict", 409)

        session = LiveLectureSession(
            recording_session_id=normalized["recording_session_id"],
            capture_run_id=normalized["capture_run_id"],
            schedule=schedule,
            request_metadata=normalized,
            scheduled_start_utc=_utc_datetime(normalized["scheduled_start_utc"], code="invalid_session"),
            effective_stop_utc=_utc_datetime(normalized["effective_stop_utc"], code="invalid_session"),
            capture_anchor_utc=_utc_datetime(normalized["capture_anchor_utc"], code="invalid_session"),
        )
        session.full_clean()
        try:
            with transaction.atomic():
                session.save(force_insert=True)
        except IntegrityError as exc:
            existing = LiveLectureSession.objects.filter(
                recording_session_id=normalized["recording_session_id"],
            ).first()
            if existing and existing.request_metadata == normalized:
                return existing, False
            raise LiveLectureError("session_conflict", 409) from exc
        return session, True


def _normalize_fragment_metadata(session_id: uuid.UUID, sequence: int, metadata: object, body_size: int) -> dict:
    keys = {
        "version", "session_id", "sequence", "generation", "start_ms", "end_ms",
        "duration_ms", "size_bytes", "sha256", "video_origin", "audio_origin", "discontinuity",
    }
    if not isinstance(metadata, dict) or set(metadata) != keys:
        _fail("invalid_fragment_metadata")
    if metadata["version"] != 1 or isinstance(metadata["version"], bool):
        _fail("invalid_fragment_metadata")
    if metadata["session_id"] != str(session_id):
        _fail("invalid_fragment_metadata")
    if _integer(metadata["sequence"], minimum=0, maximum=MAX_FRAGMENT_SEQUENCE - 1, code="invalid_fragment_metadata") != sequence:
        _fail("invalid_fragment_metadata")
    generation = _integer(metadata["generation"], minimum=0, maximum=65_535, code="invalid_fragment_metadata")
    start_ms = _integer(metadata["start_ms"], minimum=0, maximum=2_147_483_647, code="invalid_fragment_metadata")
    duration_ms = _integer(metadata["duration_ms"], minimum=1000, maximum=MAX_FRAGMENT_DURATION_MS, code="invalid_fragment_metadata")
    end_ms = _integer(metadata["end_ms"], minimum=1, maximum=2_147_483_647, code="invalid_fragment_metadata")
    if end_ms != start_ms + duration_ms:
        _fail("invalid_fragment_metadata")
    size_bytes = _integer(metadata["size_bytes"], minimum=1, maximum=MAX_FRAGMENT_BYTES, code="fragment_too_large")
    max_by_duration = min(
        MAX_FRAGMENT_BYTES,
        math.ceil(3 * 1_152_000 * duration_ms / 8000 + 262_144),
    )
    if size_bytes != body_size or body_size > max_by_duration:
        _fail("fragment_size_mismatch")
    digest = metadata["sha256"]
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        _fail("invalid_fragment_metadata")
    if not isinstance(metadata["video_origin"], str) or metadata["video_origin"] not in {"camera", "black"}:
        _fail("invalid_fragment_metadata")
    if not isinstance(metadata["audio_origin"], str) or metadata["audio_origin"] not in {"m-track", "silence", "missing"}:
        _fail("invalid_fragment_metadata")
    if not isinstance(metadata["discontinuity"], bool):
        _fail("invalid_fragment_metadata")
    normalized = dict(metadata)
    normalized["sha256"] = digest.lower()
    return normalized


def _storage_root() -> Path:
    root = Path(settings.LIVE_STREAM_DIR)
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o755)
        if root.is_symlink() or not root.is_dir():
            _fail("live_storage_unavailable", 503)
        # Nginx serves only Django-approved X-Accel redirects from its
        # read-only volume mount, so it needs directory traversal permission.
        root.chmod(0o755)
    except OSError as exc:
        raise LiveLectureError("live_storage_unavailable", 503) from exc
    return root


def fragment_storage_path(session_id: uuid.UUID, sequence: int) -> Path:
    return _storage_root() / str(session_id) / f"{sequence:04d}.ts"


def _stored_file_matches(path: Path, *, size_bytes: int, digest: str) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        if path.stat().st_size != size_bytes:
            return False
        hasher = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                hasher.update(chunk)
        return hasher.hexdigest() == digest
    except OSError:
        return False


def _write_fragment(path: Path, body: bytes) -> None:
    try:
        free_bytes = shutil.disk_usage(path.parent.parent).free
    except OSError as exc:
        raise LiveLectureError("live_storage_unavailable", 503) from exc
    if free_bytes < LIVE_DISK_RESERVE_BYTES + len(body):
        _fail("live_storage_pressure", 503)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".fragment-", suffix=".tmp", delete=False,
        ) as output:
            temporary = Path(output.name)
            os.fchmod(output.fileno(), 0o644)
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise LiveLectureError("live_storage_unavailable", 503) from exc


def _sequence_is_expected(session: LiveLectureSession, sequence: int) -> bool:
    if not session.complete_revision:
        return True
    return any(start <= sequence <= end for start, end in _expected_ranges(session))


def _refresh_processing_state(session: LiveLectureSession) -> str:
    if not session.complete_revision:
        return LiveLectureSession.ProcessingState.NOT_READY
    manifest = session.complete_manifest
    expected = manifest.get("expected_sequence_ranges", [])
    if not expected or _subtract_sequence_ranges(expected, session.committed_ranges or []):
        return LiveLectureSession.ProcessingState.NOT_READY
    if manifest.get("source_gap_ranges_ms") or manifest.get("transport_gap_ranges_ms"):
        return LiveLectureSession.ProcessingState.REVIEW
    if session.fragments.filter(video_origin="black").exists() or session.fragments.exclude(audio_origin="m-track").exists():
        return LiveLectureSession.ProcessingState.REVIEW
    return LiveLectureSession.ProcessingState.READY


def _refresh_attendance_state(session: LiveLectureSession) -> None:
    """Keep attendance evidence pending when coverage or source quality is unresolved."""
    review_required = False
    if session.complete_revision:
        manifest = session.complete_manifest
        review_required = bool(
            manifest.get("source_gap_ranges_ms")
            or manifest.get("transport_gap_ranges_ms")
            or _subtract_sequence_ranges(
                manifest.get("expected_sequence_ranges", []),
                session.committed_ranges or [],
            )
            or session.fragments.filter(video_origin="black").exists()
            or session.fragments.exclude(audio_origin="m-track").exists()
        )
    status = (
        LiveLectureAttendanceEvidence.Status.PENDING_REVIEW
        if review_required
        else LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD
    )
    session.attendance_evidence.exclude(status=status).update(status=status)


def ingest_fragment(
    session_id: uuid.UUID,
    sequence: int,
    metadata: object,
    body: bytes,
) -> tuple[LiveLectureSession, bool]:
    """Verify and durably accept one immutable fragment under a session lock."""
    if not isinstance(body, bytes) or not body:
        _fail("invalid_fragment")
    normalized = _normalize_fragment_metadata(session_id, sequence, metadata, len(body))
    actual_digest = hashlib.sha256(body).hexdigest()
    if actual_digest != normalized["sha256"]:
        _fail("fragment_checksum_mismatch")

    with transaction.atomic():
        session = _find_session(session_id, lock=True)
        # One settings row serializes disk-reserve checks and fragment writes
        # across rooms and web workers, so concurrent sessions cannot all
        # consume the same free-space cushion.
        storage_guard = LiveStreamingSettings.objects.select_for_update().filter(singleton="default").first()
        if storage_guard is None:
            _fail("live_streaming_disabled", 503)
        if not _sequence_is_expected(session, sequence):
            _fail("completion_manifest_conflict", 409)
        previous = session.fragments.filter(sequence__lt=sequence).order_by("-sequence").values("end_ms").first()
        following = session.fragments.filter(sequence__gt=sequence).order_by("sequence").values("start_ms").first()
        if (previous and normalized["start_ms"] < previous["end_ms"]) or (
            following and normalized["end_ms"] > following["start_ms"]
        ):
            _fail("fragment_timeline_conflict", 409)

        path = fragment_storage_path(session.session_id, sequence)
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            if path.parent.is_symlink() or not path.parent.is_dir():
                _fail("live_storage_unavailable", 503)
            path.parent.chmod(0o755)
        except OSError as exc:
            raise LiveLectureError("live_storage_unavailable", 503) from exc
        existing = LiveLectureFragment.objects.filter(session=session, sequence=sequence).first()
        if existing:
            if existing.metadata != normalized:
                _fail("fragment_conflict", 409)
            if _stored_file_matches(path, size_bytes=len(body), digest=actual_digest):
                return session, False
            if path.exists() or path.is_symlink():
                _fail("fragment_storage_corrupt", 409)
            _write_fragment(path, body)
            return session, False

        if path.exists() or path.is_symlink():
            if not _stored_file_matches(path, size_bytes=len(body), digest=actual_digest):
                _fail("fragment_storage_conflict", 409)
        else:
            _write_fragment(path, body)

        fragment = LiveLectureFragment(
            session=session,
            sequence=sequence,
            generation=normalized["generation"],
            start_ms=normalized["start_ms"],
            end_ms=normalized["end_ms"],
            duration_ms=normalized["duration_ms"],
            size_bytes=normalized["size_bytes"],
            sha256=normalized["sha256"],
            video_origin=normalized["video_origin"],
            audio_origin=normalized["audio_origin"],
            discontinuity=normalized["discontinuity"],
            metadata=normalized,
        )
        fragment.full_clean()
        try:
            fragment.save(force_insert=True)
        except IntegrityError as exc:
            raise LiveLectureError("fragment_conflict", 409) from exc
        session.committed_ranges = _merge_sequence(session.committed_ranges or [], sequence)
        session.processing_state = _refresh_processing_state(session)
        session.save(update_fields=["committed_ranges", "processing_state", "updated_at"])
        _refresh_attendance_state(session)
        return session, True


def extend_live_deadline(session_id: uuid.UUID, payload: object) -> LiveLectureSession:
    if not isinstance(payload, dict) or set(payload) != {"version", "effective_stop_utc"}:
        _fail("invalid_deadline")
    version = _integer(payload["version"], minimum=1, maximum=65_535, code="invalid_deadline")
    deadline = _utc_datetime(payload["effective_stop_utc"], code="invalid_deadline")
    with transaction.atomic():
        session = _find_session(session_id, lock=True)
        if session.capture_state != LiveLectureSession.CaptureState.RECORDING:
            _fail("session_stopped", 409)
        if version == session.accepted_deadline_version and deadline == session.effective_stop_utc:
            return session
        if version != session.accepted_deadline_version + 1:
            _fail("deadline_version_conflict", 409)
        if deadline <= session.effective_stop_utc or deadline > session.effective_stop_utc + timedelta(minutes=15):
            _fail("invalid_deadline")
        session.effective_stop_utc = deadline
        session.accepted_deadline_version = version
        session.save(update_fields=["effective_stop_utc", "accepted_deadline_version", "updated_at"])
        return session


def stop_live_session(session_id: uuid.UUID, payload: object) -> LiveLectureSession:
    keys = {"version", "reason", "actual_stop_utc", "actual_elapsed_ms"}
    if not isinstance(payload, dict) or set(payload) != keys:
        _fail("invalid_stop")
    if payload["version"] != 1 or isinstance(payload["version"], bool):
        _fail("invalid_stop")
    reason = payload["reason"]
    if not isinstance(reason, str) or reason not in {"scheduled", "manual"}:
        _fail("invalid_stop")
    stop_at = _utc_datetime(payload["actual_stop_utc"], code="invalid_stop")
    elapsed_ms = _integer(
        payload["actual_elapsed_ms"], minimum=0, maximum=MAX_COMPLETION_DURATION_MS, code="invalid_stop",
    )
    with transaction.atomic():
        session = _find_session(session_id, lock=True)
        normalized = {
            "version": 1,
            "reason": reason,
            "actual_stop_utc": _iso_utc(stop_at),
            "actual_elapsed_ms": elapsed_ms,
        }
        if session.capture_state == LiveLectureSession.CaptureState.STOPPED:
            if session.stop_metadata == normalized:
                return session
            _fail("stop_conflict", 409)
        elapsed_from_anchor = round((stop_at - session.capture_anchor_utc).total_seconds() * 1000)
        if stop_at < session.capture_anchor_utc or abs(elapsed_from_anchor - elapsed_ms) > 1000:
            _fail("invalid_stop")
        session.capture_state = LiveLectureSession.CaptureState.STOPPED
        session.live_state = LiveLectureSession.LiveState.ENDED
        session.actual_stop_utc = stop_at
        session.actual_elapsed_ms = elapsed_ms
        session.stop_metadata = normalized
        session.save(update_fields=[
            "capture_state", "live_state", "actual_stop_utc", "actual_elapsed_ms",
            "stop_metadata", "updated_at",
        ])
        return session


def complete_live_session(session_id: uuid.UUID, payload: object) -> LiveLectureSession:
    manifest = _normalize_completion(payload)
    with transaction.atomic():
        session = _find_session(session_id, lock=True)
        if session.capture_state != LiveLectureSession.CaptureState.STOPPED:
            _fail("session_not_stopped", 409)
        if session.actual_elapsed_ms is not None and abs(
            manifest["actual_duration_ms"] - session.actual_elapsed_ms
        ) > 1000:
            _fail("invalid_completion")
        revision = manifest["revision"]
        if revision == session.complete_revision and manifest == session.complete_manifest:
            return session
        if revision != session.complete_revision + 1:
            _fail("completion_revision_conflict", 409)
        expected = manifest["expected_sequence_ranges"]
        for start, end in session.committed_ranges or []:
            if not any(expected_start <= start and end <= expected_end for expected_start, expected_end in expected):
                _fail("invalid_completion")
        session.complete_revision = revision
        session.complete_manifest = manifest
        session.processing_state = LiveLectureSession.ProcessingState.NOT_READY
        session.processing_state = _refresh_processing_state(session)
        session.save(update_fields=["complete_revision", "complete_manifest", "processing_state", "updated_at"])
        _refresh_attendance_state(session)
        return session


__all__ = [
    "LiveLectureError",
    "complete_live_session",
    "extend_live_deadline",
    "fragment_storage_path",
    "ingest_fragment",
    "live_status",
    "open_live_session",
    "stop_live_session",
]
