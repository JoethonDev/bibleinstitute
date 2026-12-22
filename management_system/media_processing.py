"""Shared validation and durable state transitions for media jobs."""

from __future__ import annotations

import re
import json
import hashlib
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
import unicodedata
from contextlib import suppress
from datetime import timedelta
from dataclasses import dataclass
from pathlib import PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

from celery import current_app
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from .live_streaming import (
    LIVE_SUPERSEDED_ERROR,
    academic_backup_receipt_valid,
    live_output_keys,
    publication_receipt_published_at,
    r2_verified_receipt_valid,
)
from .media_storage import (
    MediaOperationCancelled,
    STAGING_UPLOAD_URL_TTL_SECONDS,
    delete_object_exact,
    download_staging_object,
    upload_output_file,
    verify_staging_object,
)
from .live_timing.media import ffmpeg_interval_args
from .models import (
    MediaAttachmentStatus,
    Lesson,
    Level,
    MediaProcessingJob,
    MediaProcessingPhase,
    MediaProcessingStatus,
    MediaCleanupStatus,
    PublicationStatus,
)
from .storage_coordination import (
    assert_storage_namespace_available,
    lock_storage_namespace,
    reserve_media_output_folder,
)
from .storage_ownership import is_private_storage_key
from .student_notifications import create_lesson_publication_event, is_active_published_offering
from .utils.decorators import can_manage_content, is_admin


MEDIA_FILENAME_RE = re.compile(r"[^\w-]+", re.UNICODE)
PART_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
AUDIO_BITRATE_RE = re.compile(r"^[1-9]\d{0,2}k$")
logger = logging.getLogger(__name__)
X264_PRESETS = frozenset({
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
})
SOURCE_EXTENSIONS = {
    ".mp4": "video",
    ".mp3": "audio",
    ".pdf": "document",
}
MAX_FAILURE_HISTORY = 20
MAX_ERROR_MESSAGE_LENGTH = 4000
MAX_STDERR_LENGTH = 8000
MAX_ENCODE_THREADS = 16
MIN_FREE_DISK_BYTES = 4 * 1024**3
MAX_MEDIA_ATTEMPTS = 3
# A retried attachment claim is idempotent only after the previous attempt is
# clearly gone; a short lease lets a task redelivery or the beat recovery
# reclaim it without racing a live run.
ATTACHMENT_RETRY_LEASE_SECONDS = 300
MAX_AUTOMATION_UPLOAD_FILES = 2
ATTEMPT_LIMIT_ERROR = "attempt_limit_exceeded"
ATTEMPT_LIMIT_MESSAGE = _("The maximum number of media processing attempts has been reached.")
AUTOMATION_PART_PREFIX = "automation-"
PUBLICATION_PENDING_ERROR = "publication_pending"
PUBLICATION_FAILED_ERROR = "publish_failed"
PUBLICATION_ERROR_CODES = frozenset({PUBLICATION_PENDING_ERROR, PUBLICATION_FAILED_ERROR})
PUBLICATION_PENDING_MESSAGE = "Publication event is pending."
NON_RETRYABLE_FAILURE_CODES = frozenset({
    "invalid_pdf",
    "invalid_media",
    "invalid_probe",
    "duration_limit",
    "missing_video_stream",
    "missing_audio_stream",
    "invalid_playlist",
    "empty_playlist",
    "output_collision",
    "staging_object_missing",
    "staging_object_incomplete",
    "staging_size_mismatch",
})

ALLOWED_TRANSITIONS = {
    MediaProcessingStatus.AWAITING_UPLOAD: frozenset({MediaProcessingStatus.QUEUED, MediaProcessingStatus.FAILED, MediaProcessingStatus.CANCELLED}),
    MediaProcessingStatus.QUEUED: frozenset({MediaProcessingStatus.PROCESSING, MediaProcessingStatus.FAILED, MediaProcessingStatus.CANCELLED}),
    MediaProcessingStatus.PROCESSING: frozenset({MediaProcessingStatus.QUEUED, MediaProcessingStatus.UPLOADING, MediaProcessingStatus.FAILED, MediaProcessingStatus.CANCELLED}),
    MediaProcessingStatus.UPLOADING: frozenset({MediaProcessingStatus.VERIFYING, MediaProcessingStatus.FAILED, MediaProcessingStatus.CANCELLED}),
    MediaProcessingStatus.VERIFYING: frozenset({MediaProcessingStatus.SUCCEEDED, MediaProcessingStatus.FAILED, MediaProcessingStatus.CANCELLED}),
    MediaProcessingStatus.FAILED: frozenset({MediaProcessingStatus.QUEUED, MediaProcessingStatus.CANCELLED}),
    MediaProcessingStatus.SUCCEEDED: frozenset(),
    MediaProcessingStatus.CANCELLED: frozenset(),
}

ACTIVE_WORKER_STATUSES = frozenset({
    MediaProcessingStatus.PROCESSING,
    MediaProcessingStatus.UPLOADING,
    MediaProcessingStatus.VERIFYING,
})


class MediaJobLeaseLost(Exception):
    """Raised when an older worker attempt no longer owns the job."""

    code = "media_job_lease_lost"


class MediaJobCancelled(MediaOperationCancelled):
    """Raised when an administrator requests a cooperative job stop."""

    code = "media_job_cancelled"

    def __init__(self, output_keys: list[str] | None = None):
        super().__init__("Media job cancellation was requested.")
        self.output_keys = output_keys or []
        self.residual_output_keys: list[str] = []


def _mark_attempt_limit_locked(job: MediaProcessingJob) -> None:
    """Terminally fail a locked job that has exhausted worker attempts."""
    now = timezone.now()
    history = list(job.failure_history or [])
    history.append({
        "attempt": job.attempt_count,
        "code": ATTEMPT_LIMIT_ERROR,
        "message": str(ATTEMPT_LIMIT_MESSAGE),
        "at": now.isoformat(),
    })
    job.failure_history = history[-MAX_FAILURE_HISTORY:]
    job.error_code = ATTEMPT_LIMIT_ERROR
    job.error_message = str(ATTEMPT_LIMIT_MESSAGE)[:MAX_ERROR_MESSAGE_LENGTH]
    job.status = MediaProcessingStatus.FAILED
    job.phase = MediaProcessingPhase.FAILED
    job.finished_at = now
    job.staging_expires_at = now + timedelta(hours=media_limits()["failed_retention_hours"])
    job.save(update_fields=[
        "failure_history", "error_code", "error_message", "status", "phase",
        "finished_at", "staging_expires_at",
    ])


def media_limits() -> dict[str, Any]:
    """Return the bounded media limits from Django settings.

    Encoding values are validated here so a malformed environment value can
    never reach the FFmpeg command line: an unknown x264 preset falls back to
    ``fast``, malformed bitrates to their defaults, and the CRF is clamped to
    the valid H.264 range.
    """
    preset = str(getattr(settings, "MEDIA_VIDEO_PRESET", "fast")).strip().lower()
    if preset not in X264_PRESETS:
        preset = "fast"

    def bitrate_setting(name: str, default: str) -> str:
        value = str(getattr(settings, name, default)).strip().lower()
        return value if AUDIO_BITRATE_RE.fullmatch(value) else default

    bitrate = bitrate_setting("MEDIA_AUDIO_BITRATE", "96k")
    crf = int(getattr(settings, "MEDIA_VIDEO_CRF", 23))
    max_width = int(getattr(settings, "MEDIA_VIDEO_MAX_WIDTH", 854))
    return {
        "max_source_size": int(getattr(settings, "MEDIA_MAX_SOURCE_SIZE", 2 * 1024**3)),
        "max_duration": int(getattr(settings, "MEDIA_MAX_DURATION_SECONDS", 3 * 60 * 60)),
        "job_timeout": int(getattr(settings, "MEDIA_JOB_TIMEOUT_SECONDS", 2 * 60 * 60)),
        "job_budget": int(getattr(settings, "MEDIA_JOB_BUDGET_SECONDS", 4 * 60 * 60)),
        "segment_seconds": max(2, int(getattr(settings, "MEDIA_SEGMENT_SECONDS", 6))),
        "source_retention_hours": int(getattr(settings, "MEDIA_SOURCE_RETENTION_HOURS", 24)),
        "failed_retention_hours": int(getattr(settings, "MEDIA_FAILED_SOURCE_RETENTION_HOURS", 72)),
        "video_crf": max(0, min(51, crf)),
        "video_preset": preset,
        "video_maxrate": bitrate_setting("MEDIA_VIDEO_MAXRATE", "448k"),
        "video_bufsize": bitrate_setting("MEDIA_VIDEO_BUFSIZE", "448k"),
        "video_max_width": 0 if max_width <= 0 else min(max_width, 3840),
        "audio_bitrate": bitrate,
        "audio_mono_bitrate": bitrate_setting("MEDIA_AUDIO_MONO_BITRATE", "64k"),
        "mp3_bitrate": bitrate_setting("MEDIA_MP3_BITRATE", "128k"),
        "max_segment_bytes": max(0, int(getattr(settings, "MEDIA_MAX_SEGMENT_BYTES", 2048000))),
    }


def live_media_limits() -> dict[str, int]:
    """Return additive V2-only limits; recorded uploads keep ``media_limits``."""
    return {
        "max_source_size": int(getattr(settings, "LIVE_MEDIA_MAX_SOURCE_SIZE_BYTES", 3 * 1024**3)),
        "max_duration": int(getattr(settings, "LIVE_MEDIA_MAX_DURATION_SECONDS", 5 * 60 * 60)),
        "job_timeout": int(getattr(settings, "LIVE_MEDIA_JOB_TIMEOUT_SECONDS", 8 * 60 * 60)),
        "job_budget": int(getattr(settings, "LIVE_MEDIA_JOB_BUDGET_SECONDS", 8 * 60 * 60)),
        "remux_timeout": int(getattr(settings, "LIVE_MEDIA_REMUX_TIMEOUT_SECONDS", 30 * 60)),
        "minimum_free_disk_bytes": int(getattr(settings, "LIVE_MEDIA_MIN_FREE_DISK_BYTES", 16 * 1024**3)),
    }


def _cgroup_cpu_allowance() -> float | None:
    """Return the container CPU allowance from cgroup v2/v1, if one is set."""
    with suppress(OSError, ValueError):
        with open("/sys/fs/cgroup/cpu.max", "r", encoding="ascii") as handle:
            fields = handle.read().split()
        if len(fields) == 2 and fields[0] != "max":
            quota, period = int(fields[0]), int(fields[1])
            if quota > 0 and period > 0:
                return quota / period
    with suppress(OSError, ValueError, ZeroDivisionError):
        with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", "r", encoding="ascii") as handle:
            quota = int(handle.read().strip())
        with open("/sys/fs/cgroup/cpu/cpu.cfs_period_us", "r", encoding="ascii") as handle:
            period = int(handle.read().strip())
        if quota > 0 and period > 0:
            return quota / period
    return None


def media_encode_threads() -> int:
    """Return the encoder thread budget for one media job.

    Compose ``cpus`` is a CFS quota, so FFmpeg inside the container still sees
    every host CPU and would spawn an encoder thread and a filter thread per
    host core. Those threads are then throttled every period and stall together.
    The budget is the container CPU allowance (rounded up) so one encode can use
    the whole allowance without oversubscribing it; ``MEDIA_ENCODE_THREADS``
    overrides it.
    """
    override = int(getattr(settings, "MEDIA_ENCODE_THREADS", 0) or 0)
    if override > 0:
        return min(override, MAX_ENCODE_THREADS)
    allowance = _cgroup_cpu_allowance()
    if allowance is None:
        allowance = float(os.cpu_count() or 1)
    threads = int(allowance) + (1 if allowance % 1 else 0)
    return max(1, min(threads, MAX_ENCODE_THREADS))


def _scaled_bitrate(value: str, factor: float) -> str:
    """Return a bitrate like ``448k`` scaled by ``factor`` (min 16k)."""
    digits = int(value[:-1])
    scaled = max(16, round(digits * factor))
    return f"{scaled}k"


def video_scale_filter(max_width: int) -> str:
    """Downscale the long side to ``max_width`` without upscaling or squashing.

    Landscape sources cap their width, portrait sources cap their height, and
    ``-2`` keeps the other dimension even for H.264.
    """
    return (
        f"scale='if(gt(iw,ih),min({max_width},iw),-2)':"
        f"'if(gt(iw,ih),-2,min({max_width},ih))'"
    )


def audio_encode_args(probe: MediaProbe, limits: dict[str, Any]) -> list[str]:
    """AAC args tuned for the smallest file at the highest perceivable quality.

    Mono sources are encoded mono (same quality, one third fewer bytes) and
    stereo sources use the configured AAC-LC bitrate, which is transparent for
    speech and good for music at 96k.
    """
    mono = (probe.channels or 2) <= 1
    bitrate = limits["audio_mono_bitrate"] if mono else limits["audio_bitrate"]
    return [
        "-c:a", "aac", "-profile:a", "aac_low", "-b:a", bitrate,
        "-ac", "1" if mono else "2",
    ]


def _oversized_segments(output_dir: str, segment_names: list[str], max_bytes: int) -> list[str]:
    """Return the generated segments that exceed the per-file size cap."""
    if max_bytes <= 0:
        return []
    oversized = []
    for name in segment_names:
        path = os.path.join(output_dir, name)
        with suppress(OSError):
            if os.path.getsize(path) > max_bytes:
                oversized.append(name)
    return oversized


def validate_requested_folder(folder: Any) -> str:
    """Normalize and validate a final R2 destination folder.

    Empty means the bucket root. The private staging prefix is never accepted
    as a final output destination; academic-year prefixes remain valid output
    roots so new-year media can be added beside existing content.
    """
    if not isinstance(folder, str):
        raise ValidationError(_("Requested folder is invalid."))
    folder = folder.strip().strip("/")
    if len(folder) > 1000:
        raise ValidationError(_("Requested folder is too long."))
    if not folder:
        return ""
    if "\\" in folder or "?" in folder or "#" in folder:
        raise ValidationError(_("Requested folder is invalid."))
    if any(ord(char) < 32 or ord(char) == 127 for char in folder):
        raise ValidationError(_("Requested folder is invalid."))
    parts = folder.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        raise ValidationError(_("Requested folder is invalid."))
    if parts[0] == "Raw Files" or is_private_storage_key(folder):
        raise ValidationError(_("This storage folder is reserved."))
    return folder


_ARABIC_SCRIPT = re.compile(r"[\u0600-\u06FF]")


def canonical_academic_media_folder(folder: str) -> str:
    """Use the English level name in the first segment of an academic folder.

    The course and lesson segments may stay Arabic. A folder whose second
    segment is the canonical ``Academic Year - ...`` prefix is treated as an
    academic media path; its first segment is resolved to the matching Level's
    English name, with ``Level <ordering>`` when no English name exists.
    """

    parts = folder.split("/")
    if len(parts) < 2 or not parts[1].startswith("Academic Year - "):
        return folder
    raw_level = parts[0].strip()
    query = Q(name_en__iexact=raw_level) | Q(name_ar=raw_level)
    if raw_level.isdigit():
        query |= Q(ordering=int(raw_level))
    level = Level.objects.filter(query).order_by("ordering").first()
    if level is not None:
        name = (level.name_en or "").strip() or f"Level {level.ordering}"
        parts[0] = name.replace("/", "-")
        return "/".join(parts)
    if _ARABIC_SCRIPT.search(raw_level):
        raise ValidationError(_("The level folder must use the English level name."))
    return folder


def source_kind_for_filename(filename: str) -> str:
    """Classify a source by its allowed extension before ffprobe verification."""
    if not isinstance(filename, str):
        raise ValidationError(_("Invalid file name."))
    suffix = PurePosixPath(filename).suffix.lower()
    try:
        return SOURCE_EXTENSIONS[suffix]
    except KeyError as exc:
        raise ValidationError(_("Unsupported media file type.")) from exc


def safe_output_base_name(filename: str) -> str:
    """Derive a bounded output basename while preserving Unicode letters."""
    if not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename:
        raise ValidationError(_("Invalid file name."))
    stem = PurePosixPath(filename).stem
    normalized = unicodedata.normalize("NFKC", stem)
    normalized = MEDIA_FILENAME_RE.sub("_", normalized).strip("_-")
    normalized = normalized[:200]
    return normalized or "media"


def validate_source_descriptor(filename: Any, size: Any) -> tuple[str, str, int]:
    """Validate one client descriptor and return filename, kind, and size."""
    if not isinstance(filename, str) or not filename or len(filename) > 255:
        raise ValidationError(_("Invalid file name."))
    if any(ord(char) < 32 or ord(char) == 127 for char in filename):
        raise ValidationError(_("Invalid file name."))
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise ValidationError(_("Invalid file size."))
    max_size = media_limits()["max_source_size"]
    if size > max_size:
        raise ValidationError(
            _("File size exceeds the maximum allowed source size of %(size)s bytes.")
            % {"size": max_size}
        )
    return filename, source_kind_for_filename(filename), size


def validate_part_id(part_id: Any) -> str:
    """Validate optional lesson media-part identity."""
    if part_id in (None, ""):
        return ""
    if not isinstance(part_id, str) or not PART_ID_RE.fullmatch(part_id):
        raise ValidationError(_("Media part identifier is invalid."))
    return part_id


def initialize_deadlines(created_at=None) -> tuple[Any, Any]:
    """Return the 30-minute acknowledgement and initial staging deadlines."""
    created_at = created_at or timezone.now()
    return (
        created_at + timedelta(minutes=30),
        created_at + timedelta(hours=media_limits()["source_retention_hours"]),
    )


@transaction.atomic
def transition_job(
    job_id: int,
    target_status: str,
    *,
    phase: str | None = None,
    progress: int | None = None,
    expected_attempt_count: int | None = None,
) -> MediaProcessingJob:
    """Lock one job and apply one legal lifecycle transition."""
    job = MediaProcessingJob.objects.select_for_update().get(pk=job_id)
    if expected_attempt_count is not None and job.attempt_count != expected_attempt_count:
        raise MediaJobLeaseLost
    if target_status != job.status and target_status not in ALLOWED_TRANSITIONS.get(job.status, frozenset()):
        raise ValidationError(
            _("Media job cannot transition from %(current)s to %(target)s.")
            % {"current": job.status, "target": target_status}
        )
    if progress is not None and not 0 <= progress <= 100:
        raise ValidationError(_("Media job progress must be between 0 and 100."))
    job.status = target_status
    if phase is not None:
        job.phase = phase
    if progress is not None:
        job.progress = progress
    update_fields = ["status", "phase", "progress"]
    if target_status in {MediaProcessingStatus.SUCCEEDED, MediaProcessingStatus.FAILED, MediaProcessingStatus.CANCELLED}:
        job.finished_at = timezone.now()
        update_fields.append("finished_at")
    job.save(update_fields=update_fields)
    return job


def media_worker_id() -> str:
    """Return this worker instance identity (container hostname by default)."""
    return str(getattr(settings, "MEDIA_WORKER_ID", "") or "")[:128]


@transaction.atomic
def claim_queued_job(public_id: Any) -> MediaProcessingJob | None:
    """Atomically claim one queued job for a media worker attempt."""
    job = MediaProcessingJob.objects.select_for_update().filter(public_id=public_id).first()
    if (
        job is None
        or job.status != MediaProcessingStatus.QUEUED
        or job.stop_requested_at is not None
        or job.cleanup_status != MediaCleanupStatus.NOT_REQUESTED
    ):
        return None
    if job.attempt_count - job.interrupted_count >= MAX_MEDIA_ATTEMPTS:
        _mark_attempt_limit_locked(job)
        return None
    timestamp = timezone.now()
    job.status = MediaProcessingStatus.PROCESSING
    job.phase = MediaProcessingPhase.DOWNLOAD
    job.progress = 0
    job.attempt_count += 1
    job.worker_id = media_worker_id()
    job.started_at = timestamp
    job.last_heartbeat_at = timestamp
    job.save(update_fields=[
        "status", "phase", "progress", "attempt_count", "worker_id",
        "started_at", "last_heartbeat_at",
    ])
    return job


@transaction.atomic
def record_job_failure(
    job_id: int,
    error_code: str,
    error_message: str,
    *,
    phase: str = MediaProcessingPhase.FAILED,
    expected_attempt_count: int | None = None,
    residual_output_keys: list[str] | None = None,
) -> MediaProcessingJob:
    """Persist a bounded failure record while retaining the job for retry."""
    job = MediaProcessingJob.objects.select_for_update().get(pk=job_id)
    if expected_attempt_count is not None and job.attempt_count != expected_attempt_count:
        return job
    if job.attempt_count - job.interrupted_count >= MAX_MEDIA_ATTEMPTS:
        error_code = ATTEMPT_LIMIT_ERROR
        error_message = ATTEMPT_LIMIT_MESSAGE
    message = str(error_message or _("Media processing failed."))[:MAX_ERROR_MESSAGE_LENGTH]
    history = list(job.failure_history or [])
    history.append({
        "attempt": job.attempt_count,
        "code": str(error_code)[:80],
        "phase": str(phase)[:24],
        "message": message,
        "at": timezone.now().isoformat(),
    })
    job.failure_history = history[-MAX_FAILURE_HISTORY:]
    if residual_output_keys:
        job.output_keys = list(dict.fromkeys([*(job.output_keys or []), *residual_output_keys]))
    job.error_code = str(error_code)[:80]
    job.error_message = message
    job.status = MediaProcessingStatus.FAILED
    job.phase = phase
    job.finished_at = timezone.now()
    job.staging_expires_at = timezone.now() + timedelta(hours=media_limits()["failed_retention_hours"])
    job.save(update_fields=[
        "failure_history", "error_code", "error_message", "status", "phase",
        "finished_at", "staging_expires_at", "output_keys",
    ])
    return job


def _queue_locked_job(job: MediaProcessingJob, *, acknowledged_at=None) -> MediaProcessingJob:
    """Apply the queued transition to a job already locked by the caller."""
    if job.status == MediaProcessingStatus.AWAITING_UPLOAD:
        pass
    elif job.status == MediaProcessingStatus.FAILED and job.source_acknowledged_at:
        pass
    elif job.status == MediaProcessingStatus.QUEUED:
        return job
    else:
        raise ValidationError(_("This media job is not ready to be queued."))
    job.status = MediaProcessingStatus.QUEUED
    job.phase = MediaProcessingPhase.QUEUED
    job.progress = 0
    job.error_code = ""
    job.error_message = ""
    if acknowledged_at is not None:
        job.source_acknowledged_at = acknowledged_at
    job.save(update_fields=["status", "phase", "progress", "error_code", "error_message", "source_acknowledged_at"])
    return job


def queue_verified_job(
    public_id: Any,
    *,
    expected_etag: str | None = None,
    acknowledged_at=None,
) -> tuple[MediaProcessingJob, bool]:
    """Verify a staged source, then atomically acknowledge and queue its job.

    Object verification intentionally happens before the database lock. The
    locked transaction only rechecks the state and records the verified
    metadata, so network storage work never extends a row-lock duration.
    """
    job = MediaProcessingJob.objects.filter(public_id=public_id).first()
    if job is None:
        raise MediaProcessingJob.DoesNotExist
    if job.cleanup_status != MediaCleanupStatus.NOT_REQUESTED:
        raise ValidationError(_("This media job is already being cleaned up."))
    if job.status in {
        MediaProcessingStatus.QUEUED,
        MediaProcessingStatus.PROCESSING,
        MediaProcessingStatus.UPLOADING,
        MediaProcessingStatus.VERIFYING,
        MediaProcessingStatus.SUCCEEDED,
    }:
        return job, False
    if job.status == MediaProcessingStatus.FAILED and job.attempt_count - job.interrupted_count >= MAX_MEDIA_ATTEMPTS:
        raise ValidationError(ATTEMPT_LIMIT_MESSAGE)
    if job.status == MediaProcessingStatus.FAILED and not job.source_acknowledged_at:
        raise ValidationError(_("This media job has no acknowledged source to retry."))
    if job.status not in {MediaProcessingStatus.AWAITING_UPLOAD, MediaProcessingStatus.FAILED}:
        raise ValidationError(_("This media job is not ready to be queued."))

    metadata = verify_staging_object(
        job.source_key,
        expected_size=job.source_size,
        expected_etag=expected_etag,
    )
    with reserve_media_output_folder(job.requested_folder):
        locked = MediaProcessingJob.objects.select_for_update().get(pk=job.pk)
        if (
            locked.stop_requested_at is not None
            or locked.cleanup_status != MediaCleanupStatus.NOT_REQUESTED
        ):
            raise ValidationError(_("This media job has been stopped or is being cleaned up."))
        if locked.status in {
            MediaProcessingStatus.QUEUED,
            MediaProcessingStatus.PROCESSING,
            MediaProcessingStatus.UPLOADING,
            MediaProcessingStatus.VERIFYING,
            MediaProcessingStatus.SUCCEEDED,
        }:
            return locked, False
        queued = _queue_locked_job(locked, acknowledged_at=acknowledged_at)
        queued.source_etag = metadata.get("etag", "")
        queued.last_dispatched_at = timezone.now()
        queued.save(update_fields=["source_etag", "last_dispatched_at"])
    return queued, True


@transaction.atomic
def requeue_stalled_job(
    public_id: Any,
    *,
    dispatched_at=None,
    stale_before=None,
) -> MediaProcessingJob | None:
    """Reset one stalled queued/processing job and return its locked row."""
    job = MediaProcessingJob.objects.select_for_update().filter(public_id=public_id).first()
    recoverable_statuses = {MediaProcessingStatus.QUEUED, MediaProcessingStatus.PROCESSING}
    if job is not None and job.stop_requested_at is not None:
        recoverable_statuses.update(ACTIVE_WORKER_STATUSES)
    if job is None or job.status not in recoverable_statuses:
        return None
    if stale_before is not None:
        marker = (
            job.last_dispatched_at
            if job.status == MediaProcessingStatus.QUEUED
            else job.last_heartbeat_at
        )
        if marker is not None and marker > stale_before:
            return None
    if job.stop_requested_at is not None:
        job.status = MediaProcessingStatus.CANCELLED
        job.phase = MediaProcessingPhase.CANCELLED
        job.finished_at = timezone.now()
        job.cancel_acknowledged_at = job.finished_at
        job.error_code = "cancelled_by_operator"
        job.error_message = str(_("Stopped by an administrator."))
        job.save(update_fields=[
            "status", "phase", "finished_at", "cancel_acknowledged_at",
            "error_code", "error_message",
        ])
        return job
    if (
        job.status == MediaProcessingStatus.QUEUED
        and job.attempt_count - job.interrupted_count >= MAX_MEDIA_ATTEMPTS
    ):
        _mark_attempt_limit_locked(job)
        return job
    job.status = MediaProcessingStatus.QUEUED
    job.phase = MediaProcessingPhase.QUEUED
    job.progress = 0
    job.last_dispatched_at = dispatched_at or timezone.now()
    job.last_heartbeat_at = None
    job.worker_id = ""
    job.interrupted_count = min(job.attempt_count, (job.interrupted_count or 0) + 1)
    job.save(update_fields=[
        "status", "phase", "progress", "last_dispatched_at",
        "last_heartbeat_at", "worker_id", "interrupted_count",
    ])
    return job


def release_worker_jobs(worker_id: Any = None, *, limit: int = 100) -> list[Any]:
    """Return one stopping worker's in-flight jobs to the durable queue.

    Called from the worker shutdown signal (SIGTERM) so a redeploy does not
    leave jobs holding a dead worker's claim. Every row is locked and rechecked,
    so a job that finished, failed or was stopped in the meantime is untouched.
    A released job keeps its attempt number (the interrupted attempt stays on
    record) but loses the worker claim and heartbeat; it is left with
    ``last_dispatched_at = None`` so the next worker's startup recovery, or the
    beat recovery within one minute, dispatches it again. No task is enqueued
    here: the shutting-down pool must not claim its own released jobs.
    """
    owner = str(worker_id if worker_id is not None else media_worker_id())[:128]
    if not owner:
        return []
    job_ids = list(
        MediaProcessingJob.objects.filter(
            worker_id=owner,
            status__in=ACTIVE_WORKER_STATUSES,
        ).order_by("pk").values_list("pk", flat=True)[:limit]
    )
    released: list[Any] = []
    now = timezone.now()
    for job_id in job_ids:
        with transaction.atomic():
            job = MediaProcessingJob.objects.select_for_update().filter(pk=job_id).first()
            if job is None or job.worker_id != owner or job.status not in ACTIVE_WORKER_STATUSES:
                continue
            if job.stop_requested_at is not None:
                job.status = MediaProcessingStatus.CANCELLED
                job.phase = MediaProcessingPhase.CANCELLED
                job.finished_at = now
                job.cancel_acknowledged_at = now
                job.error_code = "cancelled_by_operator"
                job.error_message = str(_("Stopped by an administrator."))
                job.save(update_fields=[
                    "status", "phase", "finished_at", "cancel_acknowledged_at",
                    "error_code", "error_message",
                ])
                continue
            job.status = MediaProcessingStatus.QUEUED
            job.phase = MediaProcessingPhase.QUEUED
            job.progress = 0
            job.last_dispatched_at = None
            job.last_heartbeat_at = None
            job.worker_id = ""
            job.interrupted_count = min(job.attempt_count, (job.interrupted_count or 0) + 1)
            job.save(update_fields=[
                "status", "phase", "progress", "last_dispatched_at",
                "last_heartbeat_at", "worker_id", "interrupted_count",
            ])
            released.append(job.public_id)
    return released


def assert_media_job_lease(job_id: int, attempt_count: int) -> None:
    """Abort work that no longer belongs to the current worker attempt."""
    if not MediaProcessingJob.objects.filter(
        pk=job_id,
        attempt_count=attempt_count,
        status__in=ACTIVE_WORKER_STATUSES,
    ).exists():
        raise MediaJobLeaseLost


def cleanup_job_workdirs(public_id: Any, *, raise_on_error: bool = False) -> int:
    """Remove abandoned temporary work directories for one media job only."""
    work_root = getattr(settings, "MEDIA_WORK_DIR", "/var/lib/lms-media-processing")
    prefix = f"media-{public_id}-"
    removed = 0
    try:
        entries = list(os.scandir(work_root))
    except (FileNotFoundError, NotADirectoryError):
        return 0
    except OSError:
        if raise_on_error:
            raise
        return 0
    root = os.path.realpath(work_root)
    for entry in entries:
        try:
            is_candidate = entry.name.startswith(prefix) and entry.is_dir(follow_symlinks=False)
        except OSError:
            continue
        if not is_candidate:
            continue
        path = os.path.realpath(entry.path)
        if os.path.commonpath((root, path)) != root:
            continue
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError:
            logger.warning("Could not remove abandoned media work directory %s", entry.path, exc_info=True)
            if raise_on_error:
                raise
    return removed


def schedule_media_job_after_commit(public_id: Any) -> None:
    """Dispatch one media job only after its queue transition commits."""
    transaction.on_commit(
        lambda public_id=public_id: _enqueue_media_job(public_id)
    )


def schedule_attachment_retry_after_commit(public_id: Any) -> None:
    """Dispatch one attachment retry only after its claim commits."""
    transaction.on_commit(
        lambda public_id=public_id: _enqueue_attachment_retry(public_id)
    )


def schedule_automation_publication_retry_after_commit(public_id: Any) -> None:
    """Dispatch one publication retry only after its state transition commits."""
    transaction.on_commit(
        lambda public_id=public_id: _enqueue_automation_publication_retry(public_id)
    )


def schedule_media_cleanup_after_commit(public_id: Any, job_ids: list[str]) -> None:
    """Dispatch one cleanup task only after its durable request commits."""
    transaction.on_commit(
        lambda public_id=public_id, job_ids=job_ids: _enqueue_media_cleanup(public_id, job_ids)
    )


def _enqueue_media_job(public_id: Any) -> None:
    current_app.send_task(
        "management_system.media_tasks.process_media_job",
        args=[str(public_id)],
        queue="media",
    )


def _enqueue_attachment_retry(public_id: Any) -> None:
    current_app.send_task(
        "management_system.media_tasks.retry_media_attachment",
        args=[str(public_id)],
        queue="media",
    )


def _enqueue_automation_publication_retry(public_id: Any) -> None:
    try:
        current_app.send_task(
            "management_system.media_tasks.retry_automation_publication",
            args=[str(public_id)],
            queue="media",
        )
    except Exception:
        lesson_id = MediaProcessingJob.objects.filter(public_id=public_id).values_list("lesson_id", flat=True).first()
        if lesson_id:
            MediaProcessingJob.objects.filter(
                lesson_id=lesson_id,
                error_code=PUBLICATION_PENDING_ERROR,
            ).update(
                error_code=PUBLICATION_FAILED_ERROR,
                error_message="Automatic publication failed; retry is required.",
            )
        raise


def _enqueue_media_cleanup(public_id: Any, job_ids: list[str]) -> None:
    current_app.send_task(
        "management_system.media_tasks.cleanup_media_upload",
        args=[str(public_id), job_ids],
        queue="media",
    )


def job_is_visible_to(user, job: MediaProcessingJob) -> bool:
    """Return whether a content manager may inspect/mutate this job."""
    return is_admin(user) or job.created_by_id == getattr(user, "pk", None)


def media_jobs_visible_to(user, queryset=None):
    """Filter media jobs with the same ownership rule as job_is_visible_to."""
    jobs = queryset if queryset is not None else MediaProcessingJob.objects
    if is_admin(user):
        return jobs
    return jobs.filter(created_by=user)


def attachment_requested(job: MediaProcessingJob) -> bool:
    return bool(job.lesson_id and job.part_id)


def is_automation_job(job: MediaProcessingJob) -> bool:
    """Return whether the job belongs to the automation-owned media namespace."""
    return bool(job.lesson_id and (job.part_id or "").startswith(AUTOMATION_PART_PREFIX))


def media_upload_job_queryset(job: MediaProcessingJob):
    """Return one browser job or its bounded automation-upload siblings."""
    saved_group_ids = job.cleanup_group_ids or []
    if (
        isinstance(saved_group_ids, list)
        and 1 <= len(saved_group_ids) <= MAX_AUTOMATION_UPLOAD_FILES
        and all(isinstance(value, str) and value for value in saved_group_ids)
    ):
        return MediaProcessingJob.objects.filter(public_id__in=saved_group_ids)
    match = re.fullmatch(r"automation-([a-f0-9]{12})-p\d{2}", job.part_id or "")
    if not job.lesson_id or match is None:
        return MediaProcessingJob.objects.filter(pk=job.pk)
    prefix = f"automation-{match.group(1)}-p"
    return MediaProcessingJob.objects.filter(
        lesson_id=job.lesson_id,
        part_id__startswith=prefix,
    )


@transaction.atomic
def request_media_job_stop(public_id: Any) -> tuple[list[MediaProcessingJob], bool]:
    """Request cancellation of one job or all files in its automation upload."""
    root = MediaProcessingJob.objects.filter(public_id=public_id).first()
    if root is None:
        raise MediaProcessingJob.DoesNotExist
    jobs = list(
        media_upload_job_queryset(root).select_for_update().order_by("pk")[:MAX_AUTOMATION_UPLOAD_FILES + 1]
    )
    if not any(job.pk == root.pk for job in jobs):
        raise MediaProcessingJob.DoesNotExist
    if len(jobs) > MAX_AUTOMATION_UPLOAD_FILES:
        raise ValidationError(_("This upload contains an unexpected number of media jobs."))
    if any(
        job.cleanup_status in {MediaCleanupStatus.QUEUED, MediaCleanupStatus.RUNNING}
        for job in jobs
    ):
        raise ValidationError(_("This upload is already being cleaned up."))

    now = timezone.now()
    changed = False
    stopping = False
    for job in jobs:
        if job.status in {MediaProcessingStatus.AWAITING_UPLOAD, MediaProcessingStatus.QUEUED}:
            job.status = MediaProcessingStatus.CANCELLED
            job.phase = MediaProcessingPhase.CANCELLED
            job.finished_at = now
            job.cancel_acknowledged_at = now
            job.error_code = "cancelled_by_operator"
            job.error_message = str(_("Stopped by an administrator."))
            job.save(update_fields=[
                "status", "phase", "finished_at", "cancel_acknowledged_at",
                "error_code", "error_message",
            ])
            changed = True
        elif job.status in ACTIVE_WORKER_STATUSES:
            stopping = True
            if job.stop_requested_at is None:
                job.stop_requested_at = now
                job.save(update_fields=["stop_requested_at"])
                changed = True

    if not changed and not stopping:
        raise ValidationError(_("No active media processing remains to stop."))
    return jobs, stopping


@transaction.atomic
def request_media_job_cleanup(public_id: Any) -> tuple[list[MediaProcessingJob], bool]:
    """Queue exact, idempotent cleanup after every job in the upload is terminal."""
    root = MediaProcessingJob.objects.filter(public_id=public_id).first()
    if root is None:
        raise MediaProcessingJob.DoesNotExist
    lock_storage_namespace(root.requested_folder)
    root = MediaProcessingJob.objects.select_for_update().get(pk=root.pk)
    jobs = list(
        media_upload_job_queryset(root).select_for_update().order_by("pk")[:MAX_AUTOMATION_UPLOAD_FILES + 1]
    )
    if not any(job.pk == root.pk for job in jobs):
        raise MediaProcessingJob.DoesNotExist
    if len(jobs) > MAX_AUTOMATION_UPLOAD_FILES:
        raise ValidationError(_("This upload contains an unexpected number of media jobs."))
    terminal_statuses = {
        MediaProcessingStatus.CANCELLED,
        MediaProcessingStatus.FAILED,
        MediaProcessingStatus.SUCCEEDED,
    }
    if any(job.status not in terminal_statuses for job in jobs):
        raise ValidationError(_("Stop processing before requesting full cleanup."))
    if any(
        job.status == MediaProcessingStatus.CANCELLED
        and job.stop_requested_at is not None
        and job.cancel_acknowledged_at is None
        for job in jobs
    ):
        raise ValidationError(_("The worker has not confirmed that processing stopped."))
    if any(
        job.status == MediaProcessingStatus.SUCCEEDED
        and job.attachment_status == MediaAttachmentStatus.PENDING
        for job in jobs
    ):
        raise ValidationError(_("Wait for the lesson attachment to finish before cleanup."))
    if (
        all(job.status == MediaProcessingStatus.SUCCEEDED for job in jobs)
        and any(job.error_code == PUBLICATION_PENDING_ERROR for job in jobs)
    ):
        raise ValidationError(_("Wait for lesson publication to finish before cleanup."))
    if all(job.cleanup_status == MediaCleanupStatus.COMPLETE for job in jobs):
        return jobs, False
    if any(job.cleanup_status in {MediaCleanupStatus.QUEUED, MediaCleanupStatus.RUNNING} for job in jobs):
        return jobs, False

    assert_storage_namespace_available(
        root.requested_folder,
        ignore_media_job_ids=tuple(job.pk for job in jobs),
    )
    now = timezone.now()
    cleanup_not_before = max(
        (
            job.source_upload_url_expires_at
            or job.created_at + timedelta(seconds=STAGING_UPLOAD_URL_TTL_SECONDS)
            for job in jobs
        )
    ) + timedelta(seconds=60)
    for job in jobs:
        job.cleanup_status = MediaCleanupStatus.QUEUED
        job.cleanup_requested_at = now
        job.cleanup_not_before = cleanup_not_before
        job.cleanup_last_dispatched_at = now
        job.cleanup_started_at = None
        job.cleanup_finished_at = None
        job.cleanup_preserved_keys = []
    cleanup_group_ids = [str(job.public_id) for job in jobs]
    for job in jobs:
        job.cleanup_group_ids = cleanup_group_ids
        job.save(update_fields=[
            "cleanup_status", "cleanup_requested_at", "cleanup_started_at",
            "cleanup_not_before", "cleanup_last_dispatched_at",
            "cleanup_finished_at", "cleanup_preserved_keys",
            "cleanup_group_ids",
        ])
    schedule_media_cleanup_after_commit(root.public_id, cleanup_group_ids)
    return jobs, True


@transaction.atomic
def request_automation_publication_retry(public_id: Any) -> list[MediaProcessingJob]:
    """Queue one recoverable publication retry for an automation upload."""
    root = MediaProcessingJob.objects.filter(public_id=public_id).first()
    if root is None:
        raise MediaProcessingJob.DoesNotExist
    if not is_automation_job(root) or not root.lesson_id:
        raise ValidationError(_("This upload cannot continue publication."))
    jobs = list(
        media_upload_job_queryset(root).select_for_update().order_by("pk")[:MAX_AUTOMATION_UPLOAD_FILES + 1]
    )
    if not any(job.pk == root.pk for job in jobs):
        raise MediaProcessingJob.DoesNotExist
    if len(jobs) > MAX_AUTOMATION_UPLOAD_FILES:
        raise ValidationError(_("This upload contains an unexpected number of media jobs."))
    if root.error_code != PUBLICATION_FAILED_ERROR:
        raise ValidationError(_("Publication is not ready to retry."))
    if any(
        job.status != MediaProcessingStatus.SUCCEEDED
        or job.attachment_status != MediaAttachmentStatus.ATTACHED
        or not job.staging_deleted_at
        or job.cleanup_status != MediaCleanupStatus.NOT_REQUESTED
        for job in jobs
    ):
        raise ValidationError(_("The upload is not ready to continue publication."))

    for job in jobs:
        job.error_code = PUBLICATION_PENDING_ERROR
        job.error_message = PUBLICATION_PENDING_MESSAGE
        job.save(update_fields=["error_code", "error_message"])
    schedule_automation_publication_retry_after_commit(root.public_id)
    return jobs


def automation_part_id(lesson_token: str, position: int) -> str:
    """Deterministic automation part identity: token plus zero-padded position.

    The zero padding keeps link ordering stable when several source files of one
    lecture finish in a different order than they were uploaded in.
    """
    if not isinstance(lesson_token, str) or not lesson_token or not PART_ID_RE.fullmatch(lesson_token):
        raise ValidationError(_("Media part identifier is invalid."))
    if not isinstance(position, int) or isinstance(position, bool) or position < 1:
        raise ValidationError(_("Media part identifier is invalid."))
    return validate_part_id(f"{AUTOMATION_PART_PREFIX}{lesson_token}-p{position:02d}")


def automation_lesson_media_complete(lesson_id: Any, *, exclude_job_id: Any = None) -> bool:
    """True when every media job of a lesson has verified attached outputs.

    Publication is a lesson-level transition, so a multi-file lesson may only be
    published after the last source file has been processed, attached, and had
    its staging object removed.
    """
    pending = MediaProcessingJob.objects.filter(lesson_id=lesson_id)
    if exclude_job_id is not None:
        pending = pending.exclude(pk=exclude_job_id)
    return not pending.exclude(
        status=MediaProcessingStatus.SUCCEEDED,
        attachment_status=MediaAttachmentStatus.ATTACHED,
        staging_deleted_at__isnull=False,
    ).exists()


def is_retryable_media_failure(error_code: Any) -> bool:
    """Return whether a failed source can be safely retried unchanged."""
    return str(error_code or "") not in NON_RETRYABLE_FAILURE_CODES


def is_retryable_failed_job(job: MediaProcessingJob) -> bool:
    """Apply the shared retry gate for retained failed media jobs."""
    return bool(
        job.status == MediaProcessingStatus.FAILED
        and job.cleanup_status == MediaCleanupStatus.NOT_REQUESTED
        and job.attempt_count - job.interrupted_count < MAX_MEDIA_ATTEMPTS
        and job.source_acknowledged_at
        and not job.staging_deleted_at
        and is_retryable_media_failure(job.error_code)
    )


class MediaProcessingError(Exception):
    """Bounded processing failure with a stable operator-facing code."""

    def __init__(self, message: str, code: str = "processing_failed"):
        super().__init__(message)
        self.code = code


class _ParallelStageAborted(MediaProcessingError):
    """Internal signal that the sibling media stage stopped this one.

    It never reaches the job record: ``run_media_job`` replaces it with the
    failure (or cancellation) that stopped the sibling stage.
    """

    def __init__(self):
        super().__init__("The sibling media stage stopped.", "parallel_stage_aborted")


def mark_publication_failed(job_id: Any) -> None:
    """Persist a safe recovery marker without storing provider exception text."""
    MediaProcessingJob.objects.filter(pk=job_id).update(
        error_code=PUBLICATION_FAILED_ERROR,
        error_message="Automatic publication failed; retry is required.",
    )


@transaction.atomic
def publish_attached_lesson(job_id: Any) -> MediaProcessingJob:
    """Publish an attached automation lesson and persist its notification state.

    The lesson/job transition is committed before notification fan-out. The
    durable pending marker makes a worker crash recoverable without holding
    row locks while thousands of student events are inserted.
    """
    job = MediaProcessingJob.objects.select_for_update().get(pk=job_id)
    if not job.lesson_id:
        return job
    live_parent = None
    is_live_job = bool(job.live_processing_job_id)
    if is_live_job:
        from .models import LiveLectureProcessingJob

        live_parent = LiveLectureProcessingJob.objects.select_for_update().get(pk=job.live_processing_job_id)
        if live_parent.revision < live_parent.session.complete_revision:
            raise MediaProcessingError(
                "Live publication revision was superseded.", LIVE_SUPERSEDED_ERROR,
            )
        expected_parts = live_parent.part_ids if isinstance(live_parent.part_ids, list) else []
        children = list(live_parent.media_jobs.order_by("part_id", "pk"))
        keys = live_output_keys(children)
        key_digest = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest() if keys else ""
        if (
            job.lesson_id != live_parent.lesson_id
            or job.part_id not in expected_parts
            or not expected_parts
            or len(expected_parts) not in {1, 2}
            or len(children) != len(expected_parts)
            or {child.part_id for child in children} != set(expected_parts)
            or any(
                child.lesson_id != live_parent.lesson_id
                or child.status != MediaProcessingStatus.SUCCEEDED
                or child.attachment_status != MediaAttachmentStatus.ATTACHED
                for child in children
            )
            or not keys
            or not r2_verified_receipt_valid(
                live_parent.r2_verified_receipt,
                revision=live_parent.revision,
                lesson_id=live_parent.lesson_id,
                part_ids=live_parent.part_ids,
                output_keys_sha256=key_digest,
                media_job_ids=[str(child.public_id) for child in children],
            )
            or not academic_backup_receipt_valid(
                live_parent.academic_backup_receipt,
                revision=live_parent.revision,
                lesson_id=live_parent.lesson_id,
                part_ids=live_parent.part_ids,
                session_id=live_parent.session_id,
                output_keys_sha256=key_digest,
                output_object_count=len(keys),
            )
        ):
            raise MediaProcessingError("Live outputs do not have verified backup receipts.", PUBLICATION_FAILED_ERROR)
    elif not is_automation_job(job):
        raise MediaProcessingError("Media job is not owned by automation.", PUBLICATION_FAILED_ERROR)
    if (
        job.status != MediaProcessingStatus.SUCCEEDED
        or job.attachment_status != MediaAttachmentStatus.ATTACHED
        or (not is_live_job and not job.staging_deleted_at)
    ):
        raise MediaProcessingError("Media job is not ready for publication.", PUBLICATION_FAILED_ERROR)
    if job.cleanup_status != MediaCleanupStatus.NOT_REQUESTED:
        raise MediaProcessingError("Media upload cleanup has been requested.", PUBLICATION_FAILED_ERROR)
    if is_live_job:
        children = list(live_parent.media_jobs.order_by("part_id", "pk"))
        expected_parts = live_parent.part_ids if isinstance(live_parent.part_ids, list) else []
        if (
            len(expected_parts) not in {1, 2}
            or {child.part_id for child in children} != set(expected_parts)
            or len(children) != len(expected_parts)
            or any(
                child.lesson_id != live_parent.lesson_id
                or child.status != MediaProcessingStatus.SUCCEEDED
                or child.attachment_status != MediaAttachmentStatus.ATTACHED
                for child in children
            )
        ):
            raise MediaProcessingError("Live media parts are still processing.", PUBLICATION_FAILED_ERROR)
    elif not automation_lesson_media_complete(job.lesson_id, exclude_job_id=job.pk):
        # A multi-file lecture publishes once, after every source file is ready.
        raise MediaProcessingError("Media files are still processing.", PUBLICATION_FAILED_ERROR)

    lesson = Lesson.objects.select_for_update().get(pk=job.lesson_id)
    offering = lesson.course_offering
    if not is_active_published_offering(offering):
        raise MediaProcessingError(
            "The lesson offering is not active for publication.",
            PUBLICATION_FAILED_ERROR,
        )
    if lesson.status == PublicationStatus.DRAFT:
        if job.error_code not in PUBLICATION_ERROR_CODES and not is_live_job:
            raise MediaProcessingError("Media job has no pending publication.", PUBLICATION_FAILED_ERROR)
        lesson.status = PublicationStatus.PUBLISHED
        lesson.publication_event_version += 1
        lesson.save(update_fields=["status", "updated_date", "publication_event_version"])
        job.error_code = PUBLICATION_PENDING_ERROR
        job.error_message = PUBLICATION_PENDING_MESSAGE
        job.save(update_fields=["error_code", "error_message"])
    elif lesson.status != PublicationStatus.PUBLISHED:
        raise MediaProcessingError("The lesson is not an editable draft.", PUBLICATION_FAILED_ERROR)
    elif job.error_code not in PUBLICATION_ERROR_CODES:
        return job

    # The transaction decorator commits before this function returns. The
    # caller performs notification fan-out after that commit.
    return job


def publish_live_lesson(job_id: Any) -> MediaProcessingJob:
    """Publish a V2 lesson only after R2 and academic-backup receipts exist."""
    prepared = publish_attached_lesson(job_id)
    if prepared.error_code in PUBLICATION_ERROR_CODES:
        published = finish_lesson_publication(job_id)
    else:
        published = prepared
    if not published.live_processing_job_id or published.lesson.status != PublicationStatus.PUBLISHED:
        raise MediaProcessingError("Live lesson publication did not complete.", PUBLICATION_FAILED_ERROR)
    from .models import LiveLectureProcessingJob

    with transaction.atomic():
        parent = LiveLectureProcessingJob.objects.select_for_update().get(pk=published.live_processing_job_id)
        expected_parts = parent.part_ids if isinstance(parent.part_ids, list) else []
        children = list(parent.media_jobs.order_by("part_id", "pk"))
        keys = live_output_keys(children)
        key_digest = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest() if keys else ""
        if (
            parent.lesson_id != published.lesson_id
            or not expected_parts
            or len(expected_parts) not in {1, 2}
            or len(children) != len(expected_parts)
            or {child.part_id for child in children} != set(expected_parts)
            or any(
                child.lesson_id != parent.lesson_id
                or child.status != MediaProcessingStatus.SUCCEEDED
                or child.attachment_status != MediaAttachmentStatus.ATTACHED
                for child in children
            )
            or not keys
            or not r2_verified_receipt_valid(
                parent.r2_verified_receipt,
                revision=parent.revision,
                lesson_id=parent.lesson_id,
                part_ids=parent.part_ids,
                output_keys_sha256=key_digest,
                media_job_ids=[str(child.public_id) for child in children],
            )
            or not academic_backup_receipt_valid(
                parent.academic_backup_receipt,
                revision=parent.revision,
                lesson_id=parent.lesson_id,
                part_ids=parent.part_ids,
                session_id=parent.session_id,
                output_keys_sha256=key_digest,
                output_object_count=len(keys),
            )
        ):
            raise MediaProcessingError("Live publication receipts are missing.", PUBLICATION_FAILED_ERROR)
        if parent.state == LiveLectureProcessingJob.State.PUBLISHED:
            if publication_receipt_published_at(
                parent.publication_receipt,
                revision=parent.revision,
                lesson_id=parent.lesson_id,
                part_ids=parent.part_ids,
            ) is None:
                raise MediaProcessingError("Live publication receipt is invalid.", PUBLICATION_FAILED_ERROR)
        else:
            now = timezone.now()
            receipt = {
                "revision": parent.revision,
                "lesson_id": str(parent.lesson_id),
                "part_ids": list(parent.part_ids or []),
                "r2_verified": True,
                "academic_backup_verified": True,
                "published_at_utc": now.isoformat().replace("+00:00", "Z"),
            }
            if publication_receipt_published_at(
                receipt,
                revision=parent.revision,
                lesson_id=parent.lesson_id,
                part_ids=parent.part_ids,
            ) is None:
                raise MediaProcessingError("Live publication receipt is invalid.", PUBLICATION_FAILED_ERROR)
            parent.publication_receipt = receipt
            parent.state = LiveLectureProcessingJob.State.PUBLISHED
            parent.stage = "published"
            parent.progress_percent = 100
            parent.error_code = ""
            parent.save(update_fields=[
                "publication_receipt", "state", "stage", "progress_percent", "error_code", "updated_at",
            ])
    published.refresh_from_db()
    return published


def finish_lesson_publication(job_id: Any) -> MediaProcessingJob:
    """Fan out idempotent publication events, then clear the recovery markers."""
    job = MediaProcessingJob.objects.get(pk=job_id)
    if not job.lesson_id:
        return job
    lesson = Lesson.objects.get(pk=job.lesson_id)
    try:
        create_lesson_publication_event(lesson)
    except Exception:
        mark_publication_failed(job_id)
        raise
    with transaction.atomic():
        # Every file of the lesson shares one publication event; clear the
        # pending marker on all of them, not only on the job that published.
        MediaProcessingJob.objects.filter(
            lesson_id=job.lesson_id,
            error_code__in=PUBLICATION_ERROR_CODES,
        ).update(error_code="", error_message="")
        return MediaProcessingJob.objects.select_for_update().get(pk=job_id)


def publish_automation_lesson(job_id: Any) -> MediaProcessingJob:
    """Run the short publication transition followed by idempotent fan-out."""
    try:
        prepared = publish_attached_lesson(job_id)
        if prepared.error_code not in PUBLICATION_ERROR_CODES:
            return prepared
        return finish_lesson_publication(job_id)
    except Exception:
        mark_publication_failed(job_id)
        raise


def validate_browser_part_id(part_id: Any) -> str:
    """Validate a browser part while keeping the automation namespace reserved."""
    value = validate_part_id(part_id)
    if value.startswith(AUTOMATION_PART_PREFIX):
        raise ValidationError(_("This media part identifier is reserved."))
    return value


@dataclass(frozen=True)
class MediaProbe:
    source_kind: str
    duration: float
    video_codec: str = ""
    audio_codec: str = ""
    width: int = 0
    height: int = 0
    sample_rate: int = 0
    channels: int = 0

    @property
    def has_video(self) -> bool:
        return bool(self.video_codec)

    @property
    def has_audio(self) -> bool:
        return bool(self.audio_codec)


def _binary_command(binary: str, args: list[str]) -> list[str]:
    return [binary, *args]


def _run_probe_command(command: list[str], *, timeout: int, cancellation_check=None):
    """Run ffprobe with bounded cancellation polling and process-group cleanup."""
    if cancellation_check:
        cancellation_check()
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=(os.name != "nt"),
            creationflags=creationflags if os.name == "nt" else 0,
        )
    except OSError as exc:
        raise MediaProcessingError(
            _("The uploaded media could not be inspected."), "ffprobe_failed"
        ) from exc

    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancellation_check:
                cancellation_check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process(process)
                raise MediaProcessingError(
                    _("The uploaded media could not be inspected."), "ffprobe_failed"
                )
            try:
                stdout, stderr = process.communicate(timeout=min(1.0, remaining))
                return subprocess.CompletedProcess(
                    command, process.returncode, stdout, stderr
                )
            except subprocess.TimeoutExpired:
                continue
    except Exception:
        _terminate_process(process)
        raise


def _run_command(
    command: list[str],
    *,
    timeout: int,
    progress_callback=None,
    duration: float = 0.0,
    cancellation_check=None,
) -> str:
    """Run a native command without a shell and kill its process group on timeout."""
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    if cancellation_check:
        cancellation_check()
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=(os.name != "nt"),
            creationflags=creationflags if os.name == "nt" else 0,
        )
    except OSError as exc:
        raise MediaProcessingError(_("Native media tools are unavailable."), "media_tools_unavailable") from exc

    timed_out = threading.Event()

    def stop_for_timeout():
        timed_out.set()
        _terminate_process(process)

    watchdog = threading.Timer(timeout, stop_for_timeout)
    watchdog.daemon = True
    watchdog.start()
    progress: dict[str, str] = {}
    try:
        assert process.stdout is not None
        for line in process.stdout:
            if cancellation_check:
                cancellation_check()
            line = line.strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            progress[key] = value
            if key == "out_time_ms" and progress_callback and duration > 0:
                try:
                    percent = max(0, min(99, round((int(value) / 1_000_000) / duration * 100)))
                except (TypeError, ValueError):
                    continue
                progress_callback(percent)
        stderr = (process.stderr.read() if process.stderr else "")[-MAX_STDERR_LENGTH:]
        return_code = process.wait(timeout=5)
    except subprocess.TimeoutExpired as exc:
        _terminate_process(process)
        raise MediaProcessingError(_("Media processing exceeded the allowed time."), "processing_timeout") from exc
    except Exception:
        _terminate_process(process)
        raise
    finally:
        watchdog.cancel()
    if timed_out.is_set():
        raise MediaProcessingError(_("Media processing exceeded the allowed time."), "processing_timeout")
    if cancellation_check:
        cancellation_check()
    if return_code:
        raise MediaProcessingError(stderr or _("Native media processing failed."), "ffmpeg_failed")
    if progress_callback:
        progress_callback(100)
    return stderr


def _terminate_process(process) -> None:
    try:
        if process.poll() is not None:
            return
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
            process.wait(timeout=5)
        else:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


def probe_source(
    source_path: str,
    source_kind: str,
    *,
    cancellation_check=None,
    max_duration_seconds: int | None = None,
    timeout_seconds: int | None = None,
) -> MediaProbe:
    """Inspect a downloaded source with ffprobe and enforce basic limits."""
    if cancellation_check:
        cancellation_check()
    if source_kind == "document":
        try:
            with open(source_path, "rb") as source:
                if source.read(5) != b"%PDF-":
                    raise MediaProcessingError(_("The uploaded PDF is invalid."), "invalid_pdf")
        except OSError as exc:
            raise MediaProcessingError(_("The uploaded source cannot be read."), "source_read_failed") from exc
        return MediaProbe(source_kind="document", duration=0)

    command = _binary_command("ffprobe", [
        "-v", "error", "-print_format", "json", "-show_format", "-show_streams", source_path,
    ])
    limits = media_limits()
    completed = _run_probe_command(
        command,
        timeout=timeout_seconds if timeout_seconds is not None else limits["job_timeout"],
        cancellation_check=cancellation_check,
    )
    if completed.returncode:
        raise MediaProcessingError(
            completed.stderr[-MAX_STDERR_LENGTH:] or _("The uploaded media is corrupt."),
            "invalid_media",
        )
    try:
        payload = json.loads(completed.stdout)
        streams = payload.get("streams") or []
        format_duration = float((payload.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise MediaProcessingError(_("The media inspection result is invalid."), "invalid_probe") from exc
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), {})
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), {})
    def stream_duration(stream):
        try:
            return float(stream.get("duration") or 0)
        except (TypeError, ValueError):
            return 0.0

    duration = max(format_duration, stream_duration(video), stream_duration(audio))
    duration_limit = max_duration_seconds if max_duration_seconds is not None else limits["max_duration"]
    if duration <= 0 or duration > duration_limit:
        raise MediaProcessingError(_("The media duration exceeds the allowed limit."), "duration_limit")
    if source_kind == "video" and not video:
        raise MediaProcessingError(_("The video source has no video stream."), "missing_video_stream")
    if source_kind == "audio" and not audio:
        raise MediaProcessingError(_("The audio source has no audio stream."), "missing_audio_stream")
    return MediaProbe(
        source_kind=source_kind,
        duration=duration,
        video_codec=str(video.get("codec_name") or ""),
        audio_codec=str(audio.get("codec_name") or ""),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        sample_rate=int(audio.get("sample_rate") or 0),
        channels=int(audio.get("channels") or 0),
    )


def _hls_segment_names(playlist_path: str) -> list[str]:
    try:
        lines = open(playlist_path, "r", encoding="utf-8").read().splitlines()
    except OSError as exc:
        raise MediaProcessingError(_("Generated HLS playlist cannot be read."), "playlist_read_failed") from exc
    names: list[str] = []
    for line in lines:
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        if not value.lower().endswith(".ts") or value.startswith(("/", "http://", "https://")):
            raise MediaProcessingError(_("Generated HLS playlist contains an invalid segment."), "invalid_playlist")
        path = PurePosixPath(value)
        if len(path.parts) != 1 or path.name in {".", ".."}:
            raise MediaProcessingError(_("Generated HLS playlist contains an unsafe path."), "invalid_playlist")
        names.append(path.name)
    if not names:
        raise MediaProcessingError(_("Generated HLS playlist contains no segments."), "empty_playlist")
    return names


def _write_rewritten_playlist(playlist_path: str, segment_folder: str) -> str:
    try:
        lines = open(playlist_path, "r", encoding="utf-8").read().splitlines()
    except OSError as exc:
        raise MediaProcessingError(_("Generated HLS playlist cannot be read."), "playlist_read_failed") from exc
    rewritten: list[str] = []
    for line in lines:
        value = line.strip()
        if value and not value.startswith("#") and value.lower().endswith(".ts"):
            value = f"{segment_folder}/{PurePosixPath(value).name}"
        rewritten.append(value)
    rewritten_path = f"{playlist_path}.rewritten"
    try:
        with open(rewritten_path, "w", encoding="utf-8", newline="\n") as output:
            output.write("\n".join(rewritten) + "\n")
    except OSError as exc:
        raise MediaProcessingError(_("Generated HLS playlist cannot be written."), "playlist_write_failed") from exc
    return rewritten_path


def _attempt_timeout(job_timeout: int, deadline: float | None) -> int:
    """Cap one FFmpeg attempt by the remaining wall-clock job budget."""
    if deadline is None:
        return job_timeout
    remaining = int(deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError(_("The media job exceeded its time budget."))
    return min(job_timeout, remaining)


def _run_hls(
    input_path: str,
    output_dir: str,
    base_name: str,
    stream: str,
    duration: float,
    progress_callback=None,
    *,
    probe: MediaProbe | None = None,
    rate_scale: float = 1.0,
    segment_seconds: float | None = None,
    cancellation_check=None,
    deadline: float | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    limits: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Encode one HLS rendition from a local source.

    Video output is always re-encoded (H.264 High profile with a capped-CRF
    rate window and a forced keyframe on every segment boundary) and keeps the
    source audio muxed as AAC-LC, so the video player carries sound and every
    segment stays inside the configured size cap. The extracted audio
    intermediate is segmented separately for the audio player and MP3.
    """
    os.makedirs(output_dir, exist_ok=True)
    limits = limits or media_limits()
    segment_seconds = segment_seconds or limits["segment_seconds"]
    playlist = os.path.join(output_dir, f"{base_name}.m3u8")
    segment_pattern = os.path.join(output_dir, f"{base_name}_%03d.ts")
    interval_args = ffmpeg_interval_args(start_ms, end_ms)
    muxer = [
        "-f", "hls", "-hls_time", str(segment_seconds),
        "-hls_list_size", "0", "-hls_playlist_type", "vod", "-hls_flags", "independent_segments",
        "-hls_segment_filename", segment_pattern, "-progress", "pipe:1", "-nostats",
        playlist,
    ]
    if stream == "v:0":
        threads = media_encode_threads()
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-filter_threads", str(threads),
            "-i", input_path, *interval_args,
            "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "libx264", "-crf", str(limits["video_crf"]), "-preset", limits["video_preset"],
            "-maxrate", _scaled_bitrate(limits["video_maxrate"], rate_scale),
            "-bufsize", _scaled_bitrate(limits["video_bufsize"], rate_scale),
            "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-threads", str(threads),
        ]
        if limits["video_max_width"]:
            command += ["-vf", video_scale_filter(limits["video_max_width"])]
        command += [
            "-force_key_frames", f"expr:gte(t,n_forced*{segment_seconds})",
            *audio_encode_args(probe or MediaProbe(source_kind="video", duration=0.0, channels=2), limits),
            *muxer,
        ]
    else:
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", input_path,
            *interval_args,
            "-map", "0:a:0", "-vn", "-c:a", "copy",
            *muxer,
        ]
    _run_command(
        command,
        timeout=_attempt_timeout(limits["job_timeout"], deadline),
        progress_callback=progress_callback,
        duration=duration,
        cancellation_check=cancellation_check,
    )
    names = _hls_segment_names(playlist)
    return playlist, names


def _encode_hls_with_size_cap(
    input_path: str,
    output_dir: str,
    base_name: str,
    stream: str,
    duration: float,
    progress_callback=None,
    *,
    probe: MediaProbe | None = None,
    cancellation_check=None,
    deadline: float | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    limits: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Encode HLS with an adaptive segment-size target.

    Capped-CRF normally keeps segments below the configured target. Difficult
    sources get progressively shorter segments and lower rate windows. The
    final generated output is accepted with a warning if the target is still
    exceeded: the size check is an operational quality target, not a reason to
    reject an otherwise valid uploaded source.
    """
    limits = limits or media_limits()
    target_seconds = limits["segment_seconds"]
    attempts = []
    for rate_scale, seconds in (
        (1.0, target_seconds),
        (0.8, max(2, round(target_seconds * 0.5))),
        (0.6, max(1, round(target_seconds * 0.25))),
        (0.4, 1),
    ):
        profile = (rate_scale, float(seconds))
        if profile not in attempts:
            attempts.append(profile)

    playlist = ""
    names: list[str] = []
    oversized: list[str] = []
    for attempt, (rate_scale, seconds) in enumerate(attempts):
        if cancellation_check:
            cancellation_check()
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(_("The media job exceeded its time budget."))
        if attempt:
            logger.warning(
                "media_segment_over_cap retrying_adaptive_profile oversized=%s base=%s "
                "rate_scale=%s segment_seconds=%s",
                len(oversized),
                base_name,
                rate_scale,
                seconds,
            )
        playlist, names = _run_hls(
            input_path,
            output_dir,
            base_name,
            stream,
            duration,
            progress_callback,
            probe=probe,
            rate_scale=rate_scale,
            segment_seconds=seconds,
            cancellation_check=cancellation_check,
            deadline=deadline,
            start_ms=start_ms,
            end_ms=end_ms,
            limits=limits,
        )
        oversized = _oversized_segments(output_dir, names, limits["max_segment_bytes"])
        if not oversized:
            return playlist, names

    logger.warning(
        "media_segment_over_cap accepting_best_effort_output oversized=%s base=%s "
        "max_bytes=%s",
        len(oversized),
        base_name,
        limits["max_segment_bytes"],
    )
    return playlist, names


def _prepare_audio(
    source_path: str,
    probe: MediaProbe,
    work_dir: str,
    duration: float,
    progress_callback=None,
    cancellation_check=None,
    deadline: float | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    limits: dict[str, Any] | None = None,
) -> str:
    """Return the AAC audio source used for the audio HLS and MP3 outputs.

    Video sources are always re-encoded to the configured AAC bitrate so the
    extracted track is compressed independently of the video container. An MP3
    source is already a compressed deliverable and is reused unchanged.
    """
    if probe.source_kind == "audio" and source_path.lower().endswith(".mp3") and probe.audio_codec == "mp3":
        return source_path
    limits = limits or media_limits()
    output = os.path.join(work_dir, "audio-intermediate.m4a")
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", source_path,
        *ffmpeg_interval_args(start_ms, end_ms),
        "-map", "0:a:0", "-vn",
        *audio_encode_args(probe, limits),
        "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", output,
    ]
    _run_command(
        command,
        timeout=_attempt_timeout(limits["job_timeout"], deadline),
        progress_callback=progress_callback,
        duration=duration,
        cancellation_check=cancellation_check,
    )
    return output


def _copy_file_with_cancellation(source_path: str, output_path: str, cancellation_check=None) -> None:
    if cancellation_check is None:
        shutil.copyfile(source_path, output_path)
        return
    with open(source_path, "rb") as source, open(output_path, "wb") as output:
        while True:
            cancellation_check()
            chunk = source.read(8 * 1024 * 1024)
            if not chunk:
                break
            output.write(chunk)


def _make_mp3(
    audio_path: str,
    source_path: str,
    source_kind: str,
    work_dir: str,
    duration: float,
    progress_callback=None,
    cancellation_check=None,
    deadline: float | None = None,
    limits: dict[str, Any] | None = None,
) -> str:
    limits = limits or media_limits()
    output = os.path.join(work_dir, "downloadable.mp3")
    if source_kind == "audio" and source_path.lower().endswith(".mp3"):
        _copy_file_with_cancellation(source_path, output, cancellation_check)
        return output
    _run_command(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", audio_path, "-vn", "-c:a", "libmp3lame", "-b:a", limits["mp3_bitrate"], "-progress", "pipe:1", "-nostats", output],
        timeout=_attempt_timeout(limits["job_timeout"], deadline),
        progress_callback=progress_callback,
        duration=duration,
        cancellation_check=cancellation_check,
    )
    return output


def _destination_key(folder: str, *parts: str) -> str:
    return "/".join(part for part in (folder, *parts) if part)


def _upload_hls_outputs(
    playlist_path: str,
    segment_names: list[str],
    output_dir: str,
    folder: str,
    base_name: str,
    segment_folder: str,
    created_keys: list[str],
    progress_callback=None,
    cancellation_check=None,
    output_key_callback=None,
) -> tuple[str, list[str]]:
    for index, name in enumerate(segment_names, start=1):
        if cancellation_check:
            cancellation_check()
        key = _destination_key(folder, segment_folder, name)
        upload_output_file(
            key,
            os.path.join(output_dir, name),
            content_type="video/mp2t",
            cancellation_check=cancellation_check,
            output_key_callback=output_key_callback,
        )
        created_keys.append(key)
        if progress_callback:
            progress_callback(round(index / len(segment_names) * 90))
    rewritten = _write_rewritten_playlist(playlist_path, segment_folder)
    manifest_key = _destination_key(folder, f"{base_name}.m3u8")
    if cancellation_check:
        cancellation_check()
    upload_output_file(
        manifest_key,
        rewritten,
        content_type="application/vnd.apple.mpegurl",
        cancellation_check=cancellation_check,
        output_key_callback=output_key_callback,
    )
    created_keys.append(manifest_key)
    return manifest_key, [_destination_key(folder, segment_folder, name) for name in segment_names]


def _attach_outputs(job: MediaProcessingJob, manifest_key: str, audio_manifest_key: str, download_key: str) -> None:
    if not attachment_requested(job):
        return

    with transaction.atomic():
        lesson = job.lesson.__class__.objects.select_for_update().get(pk=job.lesson_id)
        if not can_manage_content(job.created_by):
            raise MediaProcessingError(_("The lesson is no longer editable."), "attachment_not_editable")
        try:
            links = json.loads(lesson.links or "[]")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise MediaProcessingError(_("The lesson media links are invalid."), "attachment_invalid_links") from exc
        if not isinstance(links, list):
            raise MediaProcessingError(_("The lesson media links are invalid."), "attachment_invalid_links")
        if job.live_processing_job_id:
            previous_ids: set[str] = set()
            previous_jobs = MediaProcessingJob.objects.filter(
                live_processing_job__session_id=job.live_processing_job.session_id,
                lesson_id=lesson.pk,
                part_id=job.part_id,
            ).exclude(pk=job.pk).values_list(
                "manifest_key", "audio_manifest_key", "download_key",
            )
            for video_manifest, audio_manifest, download in previous_jobs:
                previous_ids.update(value for value in (video_manifest, audio_manifest, download) if value)
            if previous_ids:
                links = [
                    link for link in links
                    if not (
                        isinstance(link, dict)
                        and link.get("part_id") == job.part_id
                        and (link.get("id") in previous_ids or link.get("download_id") in previous_ids)
                    )
                ]
        existing_ids = {link.get("id") for link in links if isinstance(link, dict) and link.get("id")}
        existing_downloads = {
            link.get("download_id")
            for link in links
            if isinstance(link, dict) and link.get("download_id")
        }
        generated = []
        if manifest_key:
            generated.append({
                "file_type": "video" if job.source_kind == "video" else "audio",
                "name": job.output_base_name,
                "id": manifest_key,
                "part_id": job.part_id,
            })
        if audio_manifest_key:
            generated.append({
                "file_type": "audio",
                "name": f"{job.output_base_name}_audio",
                "id": audio_manifest_key,
                "part_id": job.part_id,
                "download_id": download_key,
            })
        if not generated and job.source_kind == "document":
            generated.append({
                "file_type": "book",
                "name": job.output_base_name,
                "id": _destination_key(job.requested_folder, f"{job.output_base_name}.pdf"),
                "part_id": job.part_id,
            })
        if any(
            link["id"] in existing_ids
            or (link.get("download_id") and link["download_id"] in existing_downloads)
            for link in generated
        ):
            raise MediaProcessingError(_("The lesson already contains one of these media files."), "attachment_collision")
        if is_automation_job(job):
            # Automation part ids are zero-padded, so inserting each finished
            # file in part order keeps the lecture parts stable no matter which
            # upload finishes first.
            position = 0
            for index, link in enumerate(links):
                existing_part = link.get("part_id", "") if isinstance(link, dict) else ""
                if existing_part.startswith(AUTOMATION_PART_PREFIX) and existing_part > job.part_id:
                    break
                position = index + 1
            links[position:position] = generated
        else:
            links.extend(generated)
        lesson.links = json.dumps(links, ensure_ascii=False)
        lesson.save(update_fields=["links", "updated_date"])


@transaction.atomic
def claim_attachment_retry(public_id: Any) -> MediaProcessingJob:
    """Mark a successful job's failed lesson attachment as pending retry."""
    job = MediaProcessingJob.objects.select_for_update().get(public_id=public_id)
    if job.cleanup_status != MediaCleanupStatus.NOT_REQUESTED:
        raise ValidationError(_("This media job is already being cleaned up."))
    stale_before = timezone.now() - timedelta(seconds=ATTACHMENT_RETRY_LEASE_SECONDS)
    retryable = job.attachment_status == MediaAttachmentStatus.FAILED or (
        job.attachment_status == MediaAttachmentStatus.PENDING
        and (job.last_heartbeat_at is None or job.last_heartbeat_at <= stale_before)
    )
    if job.status != MediaProcessingStatus.SUCCEEDED or not retryable:
        raise ValidationError(_("Only successful jobs with a failed lesson attachment can be retried."))
    job.attachment_status = MediaAttachmentStatus.PENDING
    job.error_code = ""
    job.error_message = ""
    # Stamp the claim: PENDING is both "claimed" and "reclaimable after the
    # lease", so the beat and the operator path must see a fresh heartbeat.
    job.last_heartbeat_at = timezone.now()
    job.save(update_fields=["attachment_status", "error_code", "error_message", "last_heartbeat_at"])
    return job


@transaction.atomic
def finish_attachment_retry(public_id: Any, *, error: Exception | None = None) -> MediaProcessingJob:
    """Persist the terminal result of an attachment-only retry."""
    job = MediaProcessingJob.objects.select_for_update().get(public_id=public_id)
    if error is None:
        job.attachment_status = MediaAttachmentStatus.ATTACHED
        if job.error_code == "attachment_failed":
            job.error_code = ""
            job.error_message = ""
    else:
        job.attachment_status = MediaAttachmentStatus.FAILED
        job.error_code = "attachment_failed"
        job.error_message = str(error)[:MAX_ERROR_MESSAGE_LENGTH]
    job.save(update_fields=["attachment_status", "error_code", "error_message"])
    return job


def _capacity_snapshot(work_root: str) -> dict[str, int | None]:
    """Return the free disk and memory available to this worker instance."""
    try:
        free_disk = shutil.disk_usage(work_root).free
    except OSError:
        free_disk = None
    free_memory = None
    with suppress(OSError, ValueError):
        with open("/proc/meminfo", "r", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    free_memory = int(line.split()[1]) * 1024
                    break
    return {"free_disk_bytes": free_disk, "free_memory_bytes": free_memory}


def run_media_job(
    job: MediaProcessingJob,
    *,
    progress_callback=None,
    heartbeat_callback=None,
    cancellation_check=None,
    output_key_callback=None,
) -> dict:
    """Process one claimed job and return verified output metadata."""
    created_keys: list[str] = []
    # One wall-clock budget covers every adaptive re-encode, so a repeated
    # oversize retry cannot hold a media slot for hours.
    is_live_job = bool(job.live_processing_job_id)
    limits = {**media_limits(), **(live_media_limits() if is_live_job else {})}
    deadline = time.monotonic() + limits["job_budget"]
    base_cancellation_check = cancellation_check

    def deadline_cancellation_check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError(_("The media job exceeded its time budget."))
        if base_cancellation_check:
            base_cancellation_check()

    cancellation_check = deadline_cancellation_check
    if cancellation_check:
        cancellation_check()
    folder = validate_requested_folder(job.requested_folder)
    work_root = getattr(settings, "MEDIA_WORK_DIR", "/var/lib/lms-media-processing")
    os.makedirs(work_root, exist_ok=True)
    capacity = _capacity_snapshot(work_root)
    logger.info(
        "media worker capacity",
        extra={
            "event": "media_worker_capacity",
            "public_id": str(job.public_id),
            **capacity,
        },
    )
    if capacity["free_disk_bytes"] is not None and capacity["free_disk_bytes"] < MIN_FREE_DISK_BYTES:
        logger.warning(
            "media work volume is below the concurrency headroom",
            extra={
                "event": "media_worker_low_disk",
                "public_id": str(job.public_id),
                "free_disk_bytes": capacity["free_disk_bytes"],
            },
        )
    try:
        with TemporaryDirectory(prefix=f"media-{job.public_id}-", dir=work_root) as work_dir:
            source_path = os.path.join(work_dir, "source")
            start_ms = None
            end_ms = None
            if cancellation_check:
                cancellation_check()
            if job.live_processing_job_id:
                live_job = job.live_processing_job
                source_path = live_job.source_path
                source_root = os.path.realpath(work_root)
                resolved_source = os.path.realpath(source_path)
                try:
                    within_work_volume = os.path.commonpath([source_root, resolved_source]) == source_root
                except ValueError:
                    within_work_volume = False
                if (
                    not within_work_volume
                    or os.path.islink(source_path)
                    or not os.path.isfile(resolved_source)
                    or os.path.getsize(resolved_source) != live_job.source_size_bytes
                ):
                    raise MediaProcessingError("Live lecture source is unavailable.", "live_source_unavailable")
                source_size = os.path.getsize(resolved_source)
                if source_size > limits["max_source_size"]:
                    raise MediaProcessingError("Live lecture source exceeds the V2 source limit.", "live_source_size_limit")
                if (
                    capacity["free_disk_bytes"] is not None
                    and capacity["free_disk_bytes"] < source_size + limits["minimum_free_disk_bytes"]
                ):
                    raise MediaProcessingError("Live media work volume is below its configured reserve.", "live_media_storage_pressure")
                live_digest = hashlib.sha256()
                with open(resolved_source, "rb") as live_source:
                    while True:
                        if cancellation_check:
                            cancellation_check()
                        chunk = live_source.read(1024 * 1024)
                        if not chunk:
                            break
                        live_digest.update(chunk)
                if live_digest.hexdigest() != live_job.source_sha256:
                    raise MediaProcessingError("Live lecture source checksum changed.", "live_source_changed")
                start_ms, end_ms = job.live_part_start_ms, job.live_part_end_ms
                if start_ms is None or end_ms is None or end_ms <= start_ms:
                    raise MediaProcessingError("Live lecture part interval is invalid.", "live_interval_invalid")
            else:
                verify_staging_object(job.source_key, expected_size=job.source_size)
                download_staging_object(
                    job.source_key,
                    source_path,
                    expected_size=job.source_size,
                    cancellation_check=cancellation_check,
                )
            if heartbeat_callback:
                heartbeat_callback(MediaProcessingPhase.PROBE, 5)
            probe = probe_source(
                source_path,
                job.source_kind,
                cancellation_check=cancellation_check,
                **({
                    "max_duration_seconds": limits["max_duration"],
                    "timeout_seconds": limits["job_timeout"],
                } if is_live_job else {}),
            )
            if start_ms is not None and end_ms is not None and end_ms > round(probe.duration * 1000):
                raise MediaProcessingError("Live lecture part is outside its source.", "live_interval_invalid")
            effective_duration = (end_ms - start_ms) / 1000 if start_ms is not None else probe.duration
            if heartbeat_callback:
                heartbeat_callback(MediaProcessingPhase.ENCODE, 10)
            if job.source_kind == "document":
                output_path = os.path.join(work_dir, f"{job.output_base_name}.pdf")
                _copy_file_with_cancellation(source_path, output_path, cancellation_check)
                key = _destination_key(folder, f"{job.output_base_name}.pdf")
                if heartbeat_callback:
                    heartbeat_callback(MediaProcessingPhase.UPLOAD_OUTPUT, 70)
                upload_output_file(
                    key,
                    output_path,
                    content_type="application/pdf",
                    cancellation_check=cancellation_check,
                    output_key_callback=output_key_callback,
                )
                created_keys.append(key)
                manifest_key = ""
                audio_manifest_key = ""
                download_key = ""
            else:
                video_output_dir = os.path.join(work_dir, "video-hls")
                audio_output_dir = os.path.join(work_dir, "audio-hls")
                manifest_key = ""
                audio_manifest_key = ""
                download_key = ""
                parallel_stages = probe.has_video and probe.has_audio
                audio_outputs: dict[str, Any] = {}
                audio_errors: list[BaseException] = []
                video_stopped = threading.Event()
                audio_stopped = threading.Event()
                stage_seconds: dict[str, float] = {}

                def audio_cancellation_check() -> None:
                    if video_stopped.is_set():
                        raise _ParallelStageAborted()
                    if not parallel_stages and cancellation_check:
                        cancellation_check()

                def encode_audio_outputs() -> None:
                    started = time.monotonic()
                    stage_progress = None if parallel_stages else progress_callback
                    try:
                        audio_path = _prepare_audio(
                            source_path,
                            probe,
                            work_dir,
                            effective_duration,
                            stage_progress,
                            audio_cancellation_check,
                            deadline=deadline,
                            start_ms=start_ms,
                            end_ms=end_ms,
                            limits=limits,
                        )
                        audio_playlist, audio_names = _encode_hls_with_size_cap(
                            audio_path, audio_output_dir, f"{job.output_base_name}_audio",
                            "a:0", effective_duration, stage_progress, probe=probe,
                            cancellation_check=audio_cancellation_check,
                            deadline=deadline,
                            limits=limits,
                        )
                        mp3_path = _make_mp3(
                            audio_path,
                            source_path,
                            job.source_kind,
                            work_dir,
                            probe.duration,
                            stage_progress,
                            audio_cancellation_check,
                            deadline=deadline,
                            limits=limits,
                        )
                        audio_outputs.update(
                            playlist=audio_playlist,
                            names=audio_names,
                            mp3=mp3_path,
                        )
                    except BaseException as exc:
                        audio_errors.append(exc)
                        audio_stopped.set()
                    finally:
                        stage_seconds["audio"] = time.monotonic() - started

                audio_thread = None
                if parallel_stages:
                    # The audio deliverables read only the staged source and
                    # write their own work directory, so they are independent
                    # of the video encode and run beside it on the idle core.
                    audio_thread = threading.Thread(
                        target=encode_audio_outputs,
                        name=f"media-audio-{job.public_id}",
                        daemon=True,
                    )
                    audio_thread.start()
                elif probe.has_audio:
                    encode_audio_outputs()

                video_error: BaseException | None = None
                try:
                    if probe.has_video:
                        def video_cancellation_check() -> None:
                            if audio_stopped.is_set():
                                raise _ParallelStageAborted()
                            if cancellation_check:
                                cancellation_check()

                        video_started = time.monotonic()
                        manifest_path, video_names = _encode_hls_with_size_cap(
                            source_path, video_output_dir, job.output_base_name, "v:0",
                            effective_duration, progress_callback, probe=probe,
                            cancellation_check=video_cancellation_check,
                            deadline=deadline,
                            start_ms=start_ms,
                            end_ms=end_ms,
                            limits=limits,
                        )
                        stage_seconds["video"] = time.monotonic() - video_started
                        if manifest_path:
                            if heartbeat_callback:
                                heartbeat_callback(MediaProcessingPhase.UPLOAD_OUTPUT, 70)
                            manifest_key, _ = _upload_hls_outputs(
                                manifest_path, video_names, video_output_dir, folder,
                                job.output_base_name, "Video Segments", created_keys,
                                (lambda value: heartbeat_callback(MediaProcessingPhase.UPLOAD_OUTPUT, value)) if heartbeat_callback else None,
                                cancellation_check=video_cancellation_check,
                                output_key_callback=output_key_callback,
                            )
                except BaseException as exc:
                    video_error = exc
                    video_stopped.set()
                finally:
                    if audio_thread is not None:
                        audio_thread.join()
                if parallel_stages:
                    logger.info(
                        "media stages completed",
                        extra={
                            "event": "media_stages_completed",
                            "public_id": str(job.public_id),
                            "video_ms": round(stage_seconds.get("video", 0.0) * 1000),
                            "audio_ms": round(stage_seconds.get("audio", 0.0) * 1000),
                            "encode_threads": media_encode_threads(),
                        },
                    )
                failures = [error for error in (*audio_errors, video_error) if error is not None]
                primary_failure = next(
                    (error for error in failures if not isinstance(error, _ParallelStageAborted)),
                    failures[0] if failures else None,
                )
                if primary_failure is not None:
                    raise primary_failure
                if probe.has_audio:
                    if heartbeat_callback:
                        heartbeat_callback(MediaProcessingPhase.UPLOAD_OUTPUT, 70)
                    audio_manifest_key, _ = _upload_hls_outputs(
                        audio_outputs["playlist"], audio_outputs["names"], audio_output_dir, folder,
                        f"{job.output_base_name}_audio", "Audio Segments", created_keys,
                        (lambda value: heartbeat_callback(MediaProcessingPhase.UPLOAD_OUTPUT, value)) if heartbeat_callback else None,
                        cancellation_check=cancellation_check,
                        output_key_callback=output_key_callback,
                    )
                    download_key = _destination_key(folder, "Downloadable Files", f"{job.output_base_name}.mp3")
                    upload_output_file(
                        download_key,
                        audio_outputs["mp3"],
                        content_type="audio/mpeg",
                        cancellation_check=cancellation_check,
                        output_key_callback=output_key_callback,
                    )
                    created_keys.append(download_key)
            if heartbeat_callback:
                heartbeat_callback(MediaProcessingPhase.VERIFY, 95)
            return {
                "output_keys": created_keys,
                "manifest_key": manifest_key,
                "audio_manifest_key": audio_manifest_key,
                "download_key": download_key,
            }
    except Exception as exc:
        cleanup_keys = list(created_keys)
        for key in getattr(exc, "output_keys", []) or []:
            if isinstance(key, str) and key not in cleanup_keys:
                cleanup_keys.append(key)
        if isinstance(exc, MediaJobCancelled):
            exc.output_keys = cleanup_keys
        undeleted = []
        for key in cleanup_keys:
            try:
                delete_object_exact(key)
            except Exception:
                undeleted.append(key)
        if undeleted:
            setattr(exc, "residual_output_keys", undeleted)
        raise


__all__ = [
    "ALLOWED_TRANSITIONS",
    "ACTIVE_WORKER_STATUSES",
    "ATTEMPT_LIMIT_ERROR",
    "ATTEMPT_LIMIT_MESSAGE",
    "AUTOMATION_PART_PREFIX",
    "MAX_MEDIA_ATTEMPTS",
    "MediaProcessingPhase",
    "MediaProcessingStatus",
    "MediaJobLeaseLost",
    "MediaJobCancelled",
    "NON_RETRYABLE_FAILURE_CODES",
    "PUBLICATION_ERROR_CODES",
    "PUBLICATION_FAILED_ERROR",
    "PUBLICATION_PENDING_ERROR",
    "PUBLICATION_PENDING_MESSAGE",
    "attachment_requested",
    "claim_queued_job",
    "assert_media_job_lease",
    "cleanup_job_workdirs",
    "claim_attachment_retry",
    "canonical_academic_media_folder",
    "finish_attachment_retry",
    "finish_lesson_publication",
    "initialize_deadlines",
    "is_automation_job",
    "is_retryable_failed_job",
    "is_retryable_media_failure",
    "job_is_visible_to",
    "mark_publication_failed",
    "media_limits",
    "media_encode_threads",
    "media_worker_id",
    "release_worker_jobs",
    "publish_attached_lesson",
    "publish_automation_lesson",
    "queue_verified_job",
    "requeue_stalled_job",
    "record_job_failure",
    "safe_output_base_name",
    "schedule_attachment_retry_after_commit",
    "schedule_media_cleanup_after_commit",
    "schedule_media_job_after_commit",
    "source_kind_for_filename",
    "transition_job",
    "validate_browser_part_id",
    "validate_part_id",
    "validate_requested_folder",
    "validate_source_descriptor",
]
