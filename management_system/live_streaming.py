"""Durable state and private storage for live lecture fragment ingest."""

from __future__ import annotations

import hashlib
import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as datetime_timezone
from fractions import Fraction
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .live_attendance import finalize_live_attendance_for_session
from .models import (
    Lesson,
    LiveLectureAttendanceEvidence,
    LiveLectureFragment,
    LiveLectureProcessingJob,
    LiveLectureSchedule,
    LiveLectureSession,
    LiveLectureSourceRequest,
    LiveViewingSession,
    MAX_COMPLETION_DURATION_MS,
    MediaAttachmentStatus,
    MediaProcessingJob,
    MediaProcessingStatus,
    PublicationStatus,
)


MAX_METADATA_BYTES = 2048
MAX_FRAGMENT_BYTES = 8 * 1024 * 1024
MAX_FRAGMENT_DURATION_MS = 15_000
MAX_FRAGMENT_SEQUENCE = 6000
LIVE_DISK_RESERVE_BYTES = 10 * 1024**3
MAX_COMPLETION_JSON_BYTES = 64 * 1024
MAX_REPAIR_DURATION_MS = 30_000
MAX_OUTSTANDING_SOURCE_REQUESTS = 16
LIVE_SUPERSEDED_STAGE = "superseded_revision"
LIVE_SUPERSEDED_ERROR = "live_processing_superseded_revision"
_LIVE_FRAGMENT_FILE_RE = re.compile(r"[0-9]{4}\.ts")
_LIVE_REPAIR_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}\.ts")
_LIVE_SOURCE_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}\.ts")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PART_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")


class LiveLectureError(Exception):
    """A safe machine-readable live-ingest rejection."""

    def __init__(self, error_code: str, status: int = 400, reason: str | None = None):
        super().__init__(error_code)
        self.error_code = error_code
        self.status = status
        self.reason = reason


def _fail(code: str, status: int = 400, *, reason: str | None = None) -> None:
    raise LiveLectureError(code, status, reason=reason)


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


def parse_utc_timestamp(value: object) -> datetime | None:
    """Parse one strict timedelta-zero UTC timestamp or return None."""
    try:
        return _utc_datetime(value, code="invalid_utc_timestamp")
    except LiveLectureError:
        return None


def _bounded_text(value: object, *, maximum: int) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    return value


def _valid_part_id_list(value: object) -> list[str] | None:
    if not isinstance(value, list) or not 1 <= len(value) <= 2:
        return None
    if any(not isinstance(part, str) or not _PART_ID_RE.fullmatch(part) for part in value):
        return None
    if len(set(value)) != len(value):
        return None
    return list(value)


def publication_receipt_published_at(
    receipt: object,
    *,
    revision: int,
    lesson_id: object,
    part_ids: object,
) -> datetime | None:
    """Return the verified UTC publication time for one exact receipt shape."""
    keys = {
        "revision", "lesson_id", "part_ids", "r2_verified",
        "academic_backup_verified", "published_at_utc",
    }
    if not isinstance(receipt, dict) or set(receipt) != keys:
        return None
    if type(receipt.get("revision")) is not int or receipt["revision"] != revision or revision < 1:
        return None
    lesson_text = _bounded_text(receipt.get("lesson_id"), maximum=100)
    if lesson_id is None or lesson_text is None or lesson_text != str(lesson_id):
        return None
    expected_parts = _valid_part_id_list(part_ids)
    receipt_parts = _valid_part_id_list(receipt.get("part_ids"))
    if expected_parts is None or receipt_parts != expected_parts:
        return None
    if receipt.get("r2_verified") is not True or receipt.get("academic_backup_verified") is not True:
        return None
    return parse_utc_timestamp(receipt.get("published_at_utc"))


def r2_verified_receipt_valid(
    receipt: object,
    *,
    revision: int,
    lesson_id: object,
    part_ids: object,
    output_keys_sha256: str,
    media_job_ids: list[str] | None = None,
) -> bool:
    """Validate the persisted R2 verification receipt against current outputs."""
    keys = {
        "version", "revision", "lesson_id", "part_ids", "media_job_ids",
        "output_object_count", "output_keys_sha256", "verification_method",
        "verified_at_utc",
    }
    if not isinstance(receipt, dict) or set(receipt) != keys:
        return False
    if receipt.get("version") != 1 or isinstance(receipt.get("version"), bool):
        return False
    if type(receipt.get("revision")) is not int or receipt["revision"] != revision or revision < 1:
        return False
    lesson_text = _bounded_text(receipt.get("lesson_id"), maximum=100)
    expected_parts = _valid_part_id_list(part_ids)
    if (
        lesson_id is None
        or lesson_text is None
        or lesson_text != str(lesson_id)
        or expected_parts is None
        or _valid_part_id_list(receipt.get("part_ids")) != expected_parts
    ):
        return False
    jobs = receipt.get("media_job_ids")
    if (
        not isinstance(jobs, list)
        or len(jobs) != len(expected_parts)
        or any(_bounded_text(item, maximum=100) is None for item in jobs)
        or len(set(jobs)) != len(jobs)
    ):
        return False
    if media_job_ids is not None and jobs != list(media_job_ids):
        return False
    count = receipt.get("output_object_count")
    if type(count) is not int or not 1 <= count <= 10000:
        return False
    if receipt.get("output_keys_sha256") != output_keys_sha256:
        return False
    if _bounded_text(receipt.get("verification_method"), maximum=200) is None:
        return False
    return parse_utc_timestamp(receipt.get("verified_at_utc")) is not None


def academic_backup_receipt_valid(
    receipt: object,
    *,
    revision: int,
    lesson_id: object,
    part_ids: object,
    session_id: object,
    output_keys_sha256: str,
    output_object_count: int,
) -> bool:
    """Validate the academic backup receipt against current outputs and revision."""
    keys = {
        "version", "revision", "lesson_id", "part_ids", "bucket", "prefix",
        "output_object_count", "total_size_bytes", "output_keys_sha256",
        "output_objects_sha256", "manifest_key", "manifest_sha256",
        "verification_method", "verified_at_utc",
    }
    if not isinstance(receipt, dict) or set(receipt) != keys:
        return False
    if receipt.get("version") != 1 or isinstance(receipt.get("version"), bool):
        return False
    if type(receipt.get("revision")) is not int or receipt["revision"] != revision or revision < 1:
        return False
    lesson_text = _bounded_text(receipt.get("lesson_id"), maximum=100)
    expected_parts = _valid_part_id_list(part_ids)
    if (
        lesson_id is None
        or lesson_text is None
        or lesson_text != str(lesson_id)
        or expected_parts is None
        or _valid_part_id_list(receipt.get("part_ids")) != expected_parts
    ):
        return False
    bucket = receipt.get("bucket")
    if (
        not isinstance(bucket, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
        or bucket in {
            str(getattr(settings, "R2_BUCKET_NAME", "") or "").strip(),
            str(getattr(settings, "BACKUP_R2_BUCKET", "") or "").strip(),
        }
    ):
        return False
    prefix = f"live-academic/{session_id}/r{revision}/"
    if receipt.get("prefix") != prefix:
        return False
    if (
        type(receipt.get("output_object_count")) is not int
        or receipt["output_object_count"] != output_object_count
        or output_object_count < 1
        or type(receipt.get("total_size_bytes")) is not int
        or receipt["total_size_bytes"] < output_object_count
    ):
        return False
    if receipt.get("output_keys_sha256") != output_keys_sha256:
        return False
    for field in ("output_objects_sha256", "manifest_sha256"):
        value = receipt.get(field)
        if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
            return False
    if receipt.get("manifest_key") != f"{prefix}MANIFEST.json":
        return False
    if _bounded_text(receipt.get("verification_method"), maximum=200) is None:
        return False
    return parse_utc_timestamp(receipt.get("verified_at_utc")) is not None


def live_output_keys(children) -> list[str]:
    """Return the sorted unique output keys owned by the live media children."""
    return sorted({
        key
        for child in children
        for key in [
            *(child.output_keys or []),
            child.manifest_key,
            child.audio_manifest_key,
            child.download_key,
        ]
        if isinstance(key, str) and key
    })


def live_safe_to_delete_local(
    session: LiveLectureSession,
    job: LiveLectureProcessingJob | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True only for 24h-eligible disposable local live spool cleanup.

    Original audio and used raw media are never covered by this eligibility.
    """
    now = now or timezone.now()
    if job is None or not session.complete_revision:
        return False
    if job.session_id != session.session_id or job.revision != session.complete_revision:
        return False
    if job.state != LiveLectureProcessingJob.State.PUBLISHED:
        return False
    schedule = session.schedule
    expected_lesson_id = schedule.lesson_id
    expected_parts = list(schedule.intended_parts or [])
    if (
        not expected_lesson_id
        or job.lesson_id != expected_lesson_id
        or not 1 <= len(expected_parts) <= 2
        or job.part_ids != expected_parts
    ):
        return False
    if not Lesson.objects.filter(pk=expected_lesson_id, status=PublicationStatus.PUBLISHED).exists():
        return False
    published_at = publication_receipt_published_at(
        job.publication_receipt,
        revision=session.complete_revision,
        lesson_id=expected_lesson_id,
        part_ids=expected_parts,
    )
    if published_at is None or now - published_at < timedelta(hours=24):
        return False
    children = list(job.media_jobs.order_by("part_id", "pk"))
    if (
        len(children) != len(expected_parts)
        or {child.part_id for child in children} != set(expected_parts)
        or any(
            child.lesson_id != expected_lesson_id
            or child.status != MediaProcessingStatus.SUCCEEDED
            or child.attachment_status != MediaAttachmentStatus.ATTACHED
            for child in children
        )
    ):
        return False
    keys = live_output_keys(children)
    if not keys:
        return False
    key_digest = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()
    if (
        not r2_verified_receipt_valid(
            job.r2_verified_receipt,
            revision=session.complete_revision,
            lesson_id=expected_lesson_id,
            part_ids=expected_parts,
            output_keys_sha256=key_digest,
            media_job_ids=[str(child.public_id) for child in children],
        )
        or not academic_backup_receipt_valid(
            job.academic_backup_receipt,
            revision=session.complete_revision,
            lesson_id=expected_lesson_id,
            part_ids=expected_parts,
            session_id=session.session_id,
            output_keys_sha256=key_digest,
            output_object_count=len(keys),
        )
    ):
        return False
    if (
        session.capture_state != LiveLectureSession.CaptureState.STOPPED
        or session.live_state != LiveLectureSession.LiveState.ENDED
        or session.actual_stop_utc is None
    ):
        return False
    if LiveViewingSession.objects.filter(
        lecture_session=session,
        ended_at__isnull=True,
        expires_at__gt=now,
    ).exists():
        return False
    if LiveLectureProcessingJob.objects.filter(
        session=session,
        revision__gte=session.complete_revision,
    ).filter(
        Q(state=LiveLectureProcessingJob.State.WAITING_FOR_SOURCES)
        | Q(state=LiveLectureProcessingJob.State.QUEUED)
        | Q(state=LiveLectureProcessingJob.State.PROCESSING)
    ).exists():
        return False
    if MediaProcessingJob.objects.filter(
        live_processing_job__session=session,
        live_processing_job__revision__gte=session.complete_revision,
    ).filter(
        Q(status=MediaProcessingStatus.QUEUED)
        | Q(status=MediaProcessingStatus.PROCESSING)
        | Q(status=MediaProcessingStatus.UPLOADING)
        | Q(status=MediaProcessingStatus.VERIFYING)
        | Q(status=MediaProcessingStatus.AWAITING_UPLOAD)
    ).exists():
        return False
    if LiveLectureSourceRequest.objects.filter(
        session=session,
        revision=session.complete_revision,
        state=LiveLectureSourceRequest.State.PENDING,
    ).exists():
        return False
    return True


def _live_temp_directory(root: Path, *parts: str) -> Path | None:
    """Return a verified existing temp directory inside ``root`` only."""
    try:
        root_resolved = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not root_resolved.is_dir():
        return None
    expected = root_resolved.joinpath(*parts)
    candidate = root.joinpath(*parts)
    try:
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if resolved != expected or not resolved.is_dir():
        return None
    return resolved


def _remove_live_temp_files(directory: Path | None, pattern: re.Pattern) -> tuple[int, int, int]:
    if directory is None:
        return 0, 0, 0
    deleted = 0
    bytes_freed = 0
    failed = 0
    try:
        with os.scandir(directory) as iterator:
            entries = list(iterator)
    except OSError:
        return 0, 0, 1
    for entry in entries:
        if not pattern.fullmatch(entry.name):
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            if Path(entry.path).parent.resolve() != directory:
                failed += 1
                continue
            size = entry.stat(follow_symlinks=False).st_size
            os.unlink(entry.path)
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError):
            failed += 1
            continue
        deleted += 1
        bytes_freed += size
    return deleted, bytes_freed, failed


def _remove_live_session_temp_files(session_id) -> dict:
    session_key = str(session_id)
    live_root = Path(settings.LIVE_STREAM_DIR)
    media_root = Path(settings.MEDIA_WORK_DIR)
    targets = (
        (_live_temp_directory(live_root, session_key), _LIVE_FRAGMENT_FILE_RE),
        (_live_temp_directory(live_root, session_key, "repairs"), _LIVE_REPAIR_FILE_RE),
        (_live_temp_directory(media_root, "live-source", session_key), _LIVE_SOURCE_FILE_RE),
    )
    files_deleted = 0
    bytes_freed = 0
    files_failed = 0
    for directory, pattern in targets:
        deleted, freed, failed = _remove_live_temp_files(directory, pattern)
        files_deleted += deleted
        bytes_freed += freed
        files_failed += failed
    return {
        "files_deleted": files_deleted,
        "bytes_freed": bytes_freed,
        "files_failed": files_failed,
    }


def cleanup_eligible_live_session_media(session_id, *, now: datetime | None = None) -> dict:
    """Remove one eligible session's VPS temp artifacts after locked recheck."""
    try:
        session_key = uuid.UUID(str(session_id))
    except (TypeError, ValueError, AttributeError):
        return {
            "status": "invalid_session_id",
            "session_id": str(session_id),
            "files_deleted": 0,
            "bytes_freed": 0,
            "files_failed": 0,
        }
    from .live_processing import release_live_v2_lock, try_acquire_live_v2_lock

    descriptor = try_acquire_live_v2_lock()
    if descriptor is None:
        return {
            "status": "deferred",
            "session_id": str(session_key),
            "files_deleted": 0,
            "bytes_freed": 0,
            "files_failed": 0,
        }
    try:
        with transaction.atomic():
            session = LiveLectureSession.objects.select_for_update(of=("self",)).select_related(
                "schedule__meeting__course_offering__academic_year_level__academic_year",
                "schedule__lesson",
            ).filter(session_id=session_key).first()
            if session is None:
                return {
                    "status": "missing",
                    "session_id": str(session_key),
                    "files_deleted": 0,
                    "bytes_freed": 0,
                    "files_failed": 0,
                }
            job = LiveLectureProcessingJob.objects.select_related("lesson").filter(
                session=session,
                revision=session.complete_revision,
            ).first()
            if not live_safe_to_delete_local(session, job, now=now):
                return {
                    "status": "skipped",
                    "session_id": str(session_key),
                    "files_deleted": 0,
                    "bytes_freed": 0,
                    "files_failed": 0,
                }
            return {
                "status": "cleaned",
                "session_id": str(session_key),
                **_remove_live_session_temp_files(session.session_id),
            }
    finally:
        release_live_v2_lock(descriptor)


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


def _range_size(ranges: list[list[int]]) -> int:
    return sum(end - start for start, end in ranges)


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


def live_status(session: LiveLectureSession, operation_receipt: dict | None = None) -> dict:
    committed = session.committed_ranges or []
    requested_sources = []
    if session.complete_revision:
        _ensure_live_source_requests(session)
        requested_sources = [
            {
                "request_id": item.request_id,
                "revision": item.revision,
                "source_kind": item.source_kind,
                "sequence": item.sequence,
                "start_ms": item.start_ms,
                "end_ms": item.end_ms,
                "reason": item.reason,
                "max_size_bytes": item.max_size_bytes,
                "expected_sha256": item.expected_sha256,
            }
            for item in LiveLectureSourceRequest.objects.filter(
                session=session,
                revision=session.complete_revision,
                state=LiveLectureSourceRequest.State.PENDING,
            ).order_by("created_at", "pk")[:MAX_OUTSTANDING_SOURCE_REQUESTS]
        ]
    from .live_processing import ensure_live_processing_job, remote_processing_status

    processing = ensure_live_processing_job(session) if session.complete_revision else None
    remote_processing = remote_processing_status(processing, session, requested_sources)
    return {
        "version": 1,
        "session_id": str(session.session_id),
        "committed_ranges": committed,
        "missing_ranges": _subtract_sequence_ranges(_expected_ranges(session), committed),
        "capture_state": session.capture_state,
        "live_state": session.live_state,
        "processing_state": session.processing_state,
        "accepted_deadline_version": session.accepted_deadline_version,
        # R2, academic backup, publication, terminal close, lease expiry,
        # reference checks and 24h retention must all pass before local spool
        # cleanup is eligible; protected original/raw media is never included.
        "safe_to_delete_local": live_safe_to_delete_local(session, processing),
        "remote_processing": remote_processing,
        "operation_receipt": operation_receipt,
    }


def _source_request_specs(session: LiveLectureSession) -> list[dict]:
    """Return only source requests backed by exact manifest evidence."""
    manifest = session.complete_manifest
    if not session.complete_revision or not manifest:
        return []
    missing_sequences = _subtract_sequence_ranges(
        manifest.get("expected_sequence_ranges", []),
        session.committed_ranges or [],
    )
    specs = []
    for start, end in missing_sequences:
        for sequence in range(start, end + 1):
            specs.append({
                "request_id": f"r{session.complete_revision}-o-{sequence}",
                "revision": session.complete_revision,
                "source_kind": LiveLectureSourceRequest.SourceKind.ORIGINAL_FRAGMENT,
                "sequence": sequence,
                "start_ms": None,
                "end_ms": None,
                "reason": "missing_transport",
                "max_size_bytes": MAX_FRAGMENT_BYTES,
                "expected_sha256": None,
            })
    # Completion intervals are the sole authority for repair timing. Missing
    # sequence timing is deliberately not inferred from neighboring fragments.
    for ranges, reason in (
        (manifest.get("source_gap_ranges_ms", []), "source_gap"),
        (manifest.get("transport_gap_ranges_ms", []), "missing_transport"),
    ):
        for range_start, range_end in ranges:
            start = range_start
            while start < range_end:
                end = min(range_end, start + MAX_REPAIR_DURATION_MS)
                specs.append({
                    "request_id": f"r{session.complete_revision}-m-{start}-{end}",
                    "revision": session.complete_revision,
                    "source_kind": LiveLectureSourceRequest.SourceKind.MUXED_REPAIR,
                    "sequence": None,
                    "start_ms": start,
                    "end_ms": end,
                    "reason": reason,
                    "max_size_bytes": MAX_FRAGMENT_BYTES,
                    "expected_sha256": None,
                })
                start = end
    return specs


def _ensure_live_source_requests(session: LiveLectureSession) -> None:
    """Persist at most 16 pending source requests for the current revision."""
    with transaction.atomic():
        locked = _find_session(session.session_id, lock=True)
        if not locked.complete_revision:
            return
        pending_count = LiveLectureSourceRequest.objects.filter(
            session=locked,
            revision=locked.complete_revision,
            state=LiveLectureSourceRequest.State.PENDING,
        ).count()
        if pending_count >= MAX_OUTSTANDING_SOURCE_REQUESTS:
            return
        existing_ids = set(LiveLectureSourceRequest.objects.filter(
            session=locked,
            revision=locked.complete_revision,
        ).values_list("request_id", flat=True))
        for spec in _source_request_specs(locked):
            if spec["request_id"] in existing_ids:
                continue
            LiveLectureSourceRequest.objects.create(session=locked, **spec)
            existing_ids.add(spec["request_id"])
            pending_count += 1
            if pending_count >= MAX_OUTSTANDING_SOURCE_REQUESTS:
                break


def _request_operation_receipt(request: LiveLectureSourceRequest) -> dict:
    return {
        "kind": request.source_kind if request.source_kind == "original_fragment" else "muxed_repair",
        "request_id": request.request_id,
        "revision": request.revision,
        "sha256": request.received_sha256 or None,
        "durable": request.state in {
            LiveLectureSourceRequest.State.RECEIVED,
            LiveLectureSourceRequest.State.UNAVAILABLE,
        },
    }


def _mark_requested_fragment_received(
    session_id: uuid.UUID,
    request_id: str,
    sequence: int,
    metadata: dict,
) -> dict:
    with transaction.atomic():
        request = LiveLectureSourceRequest.objects.select_for_update().select_related("session").filter(
            session_id=session_id,
            request_id=request_id,
        ).order_by("-revision").first()
        if (
            request is None
            or request.source_kind != LiveLectureSourceRequest.SourceKind.ORIGINAL_FRAGMENT
            or request.sequence != sequence
        ):
            _fail("source_request_not_found", 409)
        if request.expected_sha256 and request.expected_sha256 != metadata["sha256"]:
            _fail("source_request_checksum_conflict", 409)
        if request.state == LiveLectureSourceRequest.State.RECEIVED:
            if request.received_sha256 != metadata["sha256"] or request.received_metadata != metadata:
                _fail("source_request_conflict", 409)
            return _request_operation_receipt(request)
        if request.state != LiveLectureSourceRequest.State.PENDING or request.revision != request.session.complete_revision:
            _fail("source_request_conflict", 409)
        request.state = LiveLectureSourceRequest.State.RECEIVED
        request.received_sha256 = metadata["sha256"]
        request.received_size_bytes = metadata["size_bytes"]
        request.received_metadata = metadata
        request.resolved_at = timezone.now()
        request.save(update_fields=[
            "state", "received_sha256", "received_size_bytes", "received_metadata", "resolved_at",
        ])
        return _request_operation_receipt(request)


def ingest_requested_fragment(
    session_id: uuid.UUID,
    sequence: int,
    metadata: object,
    body: bytes,
    request_id: str | None,
) -> tuple[LiveLectureSession, bool, dict | None]:
    """Apply the shared immutable fragment ingest and reconcile a requested ACK."""
    pending = LiveLectureSourceRequest.objects.filter(
        session_id=session_id,
        revision=LiveLectureSession.objects.filter(session_id=session_id).values_list("complete_revision", flat=True).first(),
        source_kind=LiveLectureSourceRequest.SourceKind.ORIGINAL_FRAGMENT,
        sequence=sequence,
        state=LiveLectureSourceRequest.State.PENDING,
    ).first()
    if pending is not None and request_id != pending.request_id:
        _fail("source_request_id_required", 409)
    if request_id is None:
        session, created = ingest_fragment(session_id, sequence, metadata, body)
        return session, created, None
    normalized = _normalize_fragment_metadata(session_id, sequence, metadata, len(body))
    request = LiveLectureSourceRequest.objects.filter(
        session_id=session_id,
        request_id=request_id,
        source_kind=LiveLectureSourceRequest.SourceKind.ORIGINAL_FRAGMENT,
        sequence=sequence,
    ).first()
    if request is None:
        _fail("source_request_not_found", 409)
    session, created = ingest_fragment(session_id, sequence, metadata, body)
    receipt = _mark_requested_fragment_received(session_id, request_id, sequence, normalized)
    return session, created, receipt


def _normalize_live_repair_metadata(
    session_id: uuid.UUID,
    request_id: str,
    metadata: object,
    body_size: int,
) -> tuple[LiveLectureSourceRequest, dict]:
    keys = {
        "version", "request_id", "revision", "start_ms", "end_ms", "size_bytes", "sha256",
        "video_origin", "audio_origin", "provenance",
    }
    if not isinstance(metadata, dict) or set(metadata) != keys or metadata.get("version") != 1:
        _fail("invalid_repair_metadata")
    if metadata["request_id"] != request_id:
        _fail("invalid_repair_metadata")
    revision = _integer(metadata["revision"], minimum=1, maximum=2_147_483_647, code="invalid_repair_metadata")
    start_ms = _integer(metadata["start_ms"], minimum=0, maximum=MAX_COMPLETION_DURATION_MS, code="invalid_repair_metadata")
    end_ms = _integer(metadata["end_ms"], minimum=start_ms + 1, maximum=MAX_COMPLETION_DURATION_MS, code="invalid_repair_metadata")
    if end_ms - start_ms > MAX_REPAIR_DURATION_MS:
        _fail("invalid_repair_metadata")
    size_bytes = _integer(metadata["size_bytes"], minimum=1, maximum=MAX_FRAGMENT_BYTES, code="fragment_too_large")
    digest = metadata["sha256"]
    if size_bytes != body_size or not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        _fail("invalid_repair_metadata")
    if (
        not isinstance(metadata["video_origin"], str)
        or metadata["video_origin"] not in {"camera", "black"}
        or not isinstance(metadata["audio_origin"], str)
        or metadata["audio_origin"] not in {"m-track", "silence", "missing"}
    ):
        _fail("invalid_repair_metadata")
    provenance_records = _normalize_repair_provenance([metadata["provenance"]])
    request = LiveLectureSourceRequest.objects.filter(
        session_id=session_id,
        revision=revision,
        request_id=request_id,
        source_kind=LiveLectureSourceRequest.SourceKind.MUXED_REPAIR,
    ).select_related("session").first()
    if request is None or request.start_ms != start_ms or request.end_ms != end_ms:
        _fail("source_request_not_found", 409)
    if request.expected_sha256 and request.expected_sha256.lower() != digest.lower():
        _fail("source_request_checksum_conflict", 409)
    normalized = {
        **metadata,
        "revision": revision,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "size_bytes": size_bytes,
        "sha256": digest.lower(),
        "provenance": provenance_records[0],
    }
    return request, normalized


def ingest_live_repair(
    session_id: uuid.UUID,
    request_id: str,
    metadata: object,
    body: bytes,
) -> tuple[LiveLectureSession, bool, dict]:
    if not isinstance(body, bytes) or not body:
        _fail("invalid_fragment")
    request, normalized = _normalize_live_repair_metadata(session_id, request_id, metadata, len(body))
    digest = hashlib.sha256(body).hexdigest()
    if digest != normalized["sha256"]:
        _fail("fragment_checksum_mismatch")
    path = _storage_root() / str(session_id) / "repairs" / f"{hashlib.sha256(request_id.encode()).hexdigest()}.ts"
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        if path.parent.is_symlink() or not path.parent.is_dir():
            _fail("live_storage_unavailable", 503)
    except OSError as exc:
        raise LiveLectureError("live_storage_unavailable", 503) from exc
    repair_probe = {
        "duration_ms": normalized["end_ms"] - normalized["start_ms"],
        "audio_origin": normalized["audio_origin"],
    }
    with _storage_write_lock(_storage_root()):
        with transaction.atomic():
            locked = LiveLectureSourceRequest.objects.select_for_update().select_related("session").get(pk=request.pk)
            if locked.revision != locked.session.complete_revision:
                _fail("source_request_conflict", 409)
            if locked.state == LiveLectureSourceRequest.State.RECEIVED:
                if locked.received_sha256 != digest or locked.received_metadata != normalized:
                    _fail("source_request_conflict", 409)
                if not _stored_file_matches(path, size_bytes=len(body), digest=digest):
                    _fail("repair_storage_corrupt", 409)
                return locked.session, False, _request_operation_receipt(locked)
            if locked.state != LiveLectureSourceRequest.State.PENDING:
                _fail("source_request_conflict", 409)
            temporary = _prepare_fragment(path, body)
    try:
        _validate_fragment_transport_stream(temporary, repair_probe)
        with _storage_write_lock(_storage_root()):
            with transaction.atomic():
                locked = LiveLectureSourceRequest.objects.select_for_update().select_related("session").get(pk=request.pk)
                if locked.state == LiveLectureSourceRequest.State.RECEIVED:
                    if locked.received_sha256 != digest or locked.received_metadata != normalized:
                        _fail("source_request_conflict", 409)
                    return locked.session, False, _request_operation_receipt(locked)
                if locked.state != LiveLectureSourceRequest.State.PENDING or locked.revision != locked.session.complete_revision:
                    _fail("source_request_conflict", 409)
                _commit_fragment_file(temporary, path)
                temporary = None
                locked.state = LiveLectureSourceRequest.State.RECEIVED
                locked.received_sha256 = digest
                locked.received_size_bytes = len(body)
                locked.received_metadata = normalized
                locked.resolved_at = timezone.now()
                locked.save(update_fields=[
                    "state", "received_sha256", "received_size_bytes", "received_metadata", "resolved_at",
                ])
                return locked.session, True, _request_operation_receipt(locked)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def mark_live_source_unavailable(session_id: uuid.UUID, request_id: str, payload: object) -> tuple[LiveLectureSession, bool, dict]:
    if not isinstance(payload, dict) or set(payload) != {"version", "revision", "reason"}:
        _fail("invalid_source_unavailable")
    if payload["version"] != 1 or isinstance(payload["version"], bool):
        _fail("invalid_source_unavailable")
    revision = _integer(payload["revision"], minimum=1, maximum=2_147_483_647, code="invalid_source_unavailable")
    reason = payload["reason"]
    if not isinstance(reason, str) or reason not in {"source_missing", "source_corrupt", "recovery_not_permitted"}:
        _fail("invalid_source_unavailable")
    with transaction.atomic():
        request = LiveLectureSourceRequest.objects.select_for_update().select_related("session").filter(
            session_id=session_id,
            revision=revision,
            request_id=request_id,
        ).first()
        if request is None:
            _fail("source_request_not_found", 409)
        if request.state == LiveLectureSourceRequest.State.UNAVAILABLE:
            if request.unavailable_reason != reason:
                _fail("source_request_conflict", 409)
            return request.session, False, {
                "kind": "unavailable", "request_id": request.request_id,
                "revision": request.revision, "sha256": None, "durable": True,
            }
        if request.state != LiveLectureSourceRequest.State.PENDING or request.revision != request.session.complete_revision:
            _fail("source_request_conflict", 409)
        request.state = LiveLectureSourceRequest.State.UNAVAILABLE
        request.unavailable_reason = reason
        request.resolved_at = timezone.now()
        request.save(update_fields=["state", "unavailable_reason", "resolved_at"])
        return request.session, True, {
            "kind": "unavailable", "request_id": request.request_id,
            "revision": request.revision, "sha256": None, "durable": True,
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
    duration_ms = _integer(metadata["duration_ms"], minimum=1, maximum=MAX_FRAGMENT_DURATION_MS, code="invalid_fragment_metadata")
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


def _validate_fragment_transport_stream(path: Path, metadata: dict) -> None:
    command = [
        settings.FFPROBE_BINARY,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        "-show_frames",
        "-show_entries",
        "format=format_name,duration:stream=index,codec_type,codec_name,width,height,channels,avg_frame_rate:frame=media_type,key_frame",
        "-err_detect", "crccheck+explode",
        "-i", str(path),
    ]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LiveLectureError(
            "live_media_validation_unavailable", 503, "ffprobe_unavailable_or_timed_out",
        ) from exc
    if result.returncode or result.stderr.strip():
        _fail("invalid_fragment_media", 400, reason="ffprobe_rejected_transport_stream")
    try:
        probe = json.loads(result.stdout)
        streams = probe.get("streams") or []
        media_format = probe.get("format") or {}
        format_names = str(media_format.get("format_name") or "").split(",")
        format_duration = float(media_format.get("duration") or 0)
        frames = probe.get("frames") or []
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise LiveLectureError("invalid_fragment_media", 400, "ffprobe_result_invalid") from exc

    if "mpegts" not in format_names:
        _fail("invalid_fragment_media", 400, reason="container_format_mismatch")
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(videos) != 1:
        _fail("invalid_fragment_media", 400, reason="video_stream_count_invalid")
    video = videos[0]
    try:
        frame_rate = float(Fraction(video.get("avg_frame_rate", "0/1")))
    except (TypeError, ValueError, ZeroDivisionError):
        frame_rate = 0
    if (
        video.get("codec_name") != "h264"
        or video.get("width") != 1280
        or video.get("height") != 720
        or not 11.5 <= frame_rate <= 12.5
    ):
        _fail("invalid_fragment_media", 400, reason="video_profile_mismatch")

    first_video_frame = next(
        (frame for frame in frames if frame.get("media_type") == "video"),
        None,
    )
    if first_video_frame is None or first_video_frame.get("key_frame") != 1:
        _fail("invalid_fragment_media", 400, reason="first_video_frame_not_keyframe")
    video_frame_count = sum(frame.get("media_type") == "video" for frame in frames)
    expected_video_frames = round(metadata["duration_ms"] * 12 / 1000)
    if video_frame_count != expected_video_frames:
        _fail("invalid_fragment_media", 400, reason="video_frame_count_mismatch")

    if len(audios) > 1 or (metadata["audio_origin"] != "missing" and len(audios) != 1):
        _fail("invalid_fragment_media", 400, reason="audio_stream_count_invalid")
    if audios and (audios[0].get("codec_name") != "aac" or audios[0].get("channels") != 1):
        _fail("invalid_fragment_media", 400, reason="audio_profile_mismatch")

    measured_duration_ms = round(format_duration * 1000)
    if measured_duration_ms <= 0 or abs(measured_duration_ms - metadata["duration_ms"]) > 250:
        _fail("invalid_fragment_media", 400, reason="fragment_duration_mismatch")


@contextmanager
def _storage_write_lock(root: Path):
    """Serialize durable writes and free-space reservations across app workers."""
    lock_path = root / ".ingest.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = None
    try:
        descriptor = os.open(lock_path, flags, 0o600)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("storage lock is not a regular file")
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
    except OSError as exc:
        if descriptor is not None:
            os.close(descriptor)
        raise LiveLectureError("live_storage_unavailable", 503, "storage_lock_failed") from exc
    try:
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _prepare_fragment(path: Path, body: bytes) -> Path:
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
        return temporary
    except OSError as exc:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise LiveLectureError("live_storage_unavailable", 503) from exc


def _commit_fragment_file(temporary: Path, path: Path) -> None:
    try:
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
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
    """Keep live attendance evidence pending when coverage or quality is unresolved."""
    if session.capture_state == LiveLectureSession.CaptureState.STOPPED:
        return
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
    session.attendance_evidence.exclude(
        status=LiveLectureAttendanceEvidence.Status.AWARDED
    ).update(status=status)


def _clip_attendance_at_stop(session: LiveLectureSession, elapsed_ms: int) -> None:
    """Remove any reported future intervals once the local terminal time is known."""
    for evidence in session.attendance_evidence.select_for_update().order_by("pk"):
        original = evidence.watched_ranges_ms or []
        clipped = [
            [start, min(end, elapsed_ms)]
            for start, end in original
            if start < elapsed_ms
        ]
        if clipped == original and (
            evidence.last_position_ms is None or evidence.last_position_ms <= elapsed_ms
        ):
            continue
        evidence.watched_ranges_ms = clipped
        evidence.unique_watched_ms = _range_size(clipped)
        if evidence.last_position_ms is not None:
            evidence.last_position_ms = min(evidence.last_position_ms, elapsed_ms)
        evidence.status = LiveLectureAttendanceEvidence.Status.PENDING_REVIEW
        evidence.save(update_fields=[
            "watched_ranges_ms", "unique_watched_ms", "last_position_ms", "status", "updated_at",
        ])


def _validate_fragment_order(session: LiveLectureSession, sequence: int, metadata: dict) -> None:
    if not _sequence_is_expected(session, sequence):
        _fail("completion_manifest_conflict", 409)
    previous = session.fragments.filter(sequence__lt=sequence).order_by("-sequence").values("end_ms").first()
    following = session.fragments.filter(sequence__gt=sequence).order_by("sequence").values("start_ms").first()
    if (previous and metadata["start_ms"] < previous["end_ms"]) or (
        following and metadata["end_ms"] > following["start_ms"]
    ):
        _fail("fragment_timeline_conflict", 409)


def _finalize_late_fragment_attendance(session: LiveLectureSession) -> None:
    if (
        session.capture_state == LiveLectureSession.CaptureState.STOPPED
        and session.complete_revision
    ):
        finalize_live_attendance_for_session(
            session.session_id, revoke_awarded=True
        )


def ingest_fragment(
    session_id: uuid.UUID,
    sequence: int,
    metadata: object,
    body: bytes,
) -> tuple[LiveLectureSession, bool]:
    """Validate media, then atomically persist a receipt and immutable file."""
    if not isinstance(body, bytes) or not body:
        _fail("invalid_fragment")
    normalized = _normalize_fragment_metadata(session_id, sequence, metadata, len(body))
    actual_digest = hashlib.sha256(body).hexdigest()
    if actual_digest != normalized["sha256"]:
        _fail("fragment_checksum_mismatch")
    root = _storage_root()
    path = root / str(session_id) / f"{sequence:04d}.ts"
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        if path.parent.is_symlink() or not path.parent.is_dir():
            _fail("live_storage_unavailable", 503, reason="fragment_directory_invalid")
        path.parent.chmod(0o755)
    except OSError as exc:
        raise LiveLectureError("live_storage_unavailable", 503, "fragment_directory_unavailable") from exc

    existing_session = None
    with _storage_write_lock(root):
        existing = LiveLectureFragment.objects.select_related("session").filter(
            session_id=session_id,
            sequence=sequence,
        ).first()
        if existing:
            if existing.metadata != normalized:
                _fail("fragment_conflict", 409)
            if not _stored_file_matches(path, size_bytes=len(body), digest=actual_digest):
                if path.exists() or path.is_symlink():
                    _fail("fragment_storage_corrupt", 409)
                temporary = _prepare_fragment(path, body)
                try:
                    # This exact immutable receipt was validated before its first
                    # acknowledgement; a missing byte-for-byte file can be restored.
                    _commit_fragment_file(temporary, path)
                    temporary = None
                finally:
                    if temporary is not None:
                        try:
                            temporary.unlink(missing_ok=True)
                        except OSError:
                            pass
            existing_session = existing.session
        else:
            preflight = _find_session(session_id)
            if not _sequence_is_expected(preflight, sequence):
                _fail("completion_manifest_conflict", 409)
            temporary = _prepare_fragment(path, body)
    if existing_session is not None:
        # A crash after the fragment transaction may have skipped attendance
        # reconciliation. Retries re-run the idempotent finalizer after locks.
        _finalize_late_fragment_attendance(existing_session)
        return existing_session, False

    committed_path = False
    created = False
    session = None
    try:
        # Probe the already-fsynced temporary file without holding the global
        # reserve/write lock. ffprobe has a hard timeout; keeping it outside the
        # lock lets the two rooms validate concurrently.
        _validate_fragment_transport_stream(temporary, normalized)
        with _storage_write_lock(root):
            try:
                with transaction.atomic():
                    session = _find_session(session_id, lock=True)
                    _validate_fragment_order(session, sequence, normalized)
                    existing = LiveLectureFragment.objects.filter(session=session, sequence=sequence).first()
                    if existing:
                        if existing.metadata != normalized:
                            _fail("fragment_conflict", 409)
                        if not _stored_file_matches(path, size_bytes=len(body), digest=actual_digest):
                            if path.exists() or path.is_symlink():
                                _fail("fragment_storage_corrupt", 409)
                            _commit_fragment_file(temporary, path)
                            temporary = None
                    else:
                        if path.exists() or path.is_symlink():
                            if not _stored_file_matches(path, size_bytes=len(body), digest=actual_digest):
                                _fail("fragment_storage_conflict", 409)
                        else:
                            _commit_fragment_file(temporary, path)
                            temporary = None
                            committed_path = True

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
                        created = True
                        session.committed_ranges = _merge_sequence(session.committed_ranges or [], sequence)
                        session.processing_state = _refresh_processing_state(session)
                        session.save(update_fields=["committed_ranges", "processing_state", "updated_at"])
                        _refresh_attendance_state(session)
            except Exception:
                if committed_path:
                    # The file rename may outlive a rolled-back database write.
                    # Keep it only if the matching receipt became durable.
                    receipt = LiveLectureFragment.objects.filter(
                        session_id=session_id,
                        sequence=sequence,
                        sha256=actual_digest,
                        size_bytes=len(body),
                    ).exists()
                    if not receipt:
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
                raise
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    _finalize_late_fragment_attendance(session)
    return session, created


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
                finalize_live_attendance_for_session(session.session_id)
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
        _clip_attendance_at_stop(session, elapsed_ms)
        finalize_live_attendance_for_session(session.session_id)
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
        if session.schedule.intended_parts and manifest["intended_parts"] != session.schedule.intended_parts:
            _fail("completion_parts_conflict", 409)
        revision = manifest["revision"]
        if revision == session.complete_revision and manifest == session.complete_manifest:
            finalize_live_attendance_for_session(session.session_id)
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
        finalize_live_attendance_for_session(
            session.session_id, revoke_awarded=True
        )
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
