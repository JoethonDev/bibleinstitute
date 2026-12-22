"""V2-only bridge from verified muxed fragments to the existing media worker."""

from __future__ import annotations

import hashlib
import fcntl
import json
import os
import re
import stat
import shutil
import tempfile
import uuid
from pathlib import Path
from datetime import timedelta

from celery import current_app
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .live_streaming import (
    LIVE_SUPERSEDED_ERROR,
    LIVE_SUPERSEDED_STAGE,
    _source_request_specs,
    _stored_file_matches,
    academic_backup_receipt_valid,
    fragment_storage_path,
    live_output_keys,
    publication_receipt_published_at,
    r2_verified_receipt_valid,
)
from .live_timing.deterministic_timing import (
    DETERMINISTIC_TIMING_VERSION,
    analyze_audio,
    validate_deterministic_timing,
)
from .live_timing.media import concatenate_muxed_sources, remux_muxed_sources
from .live_timing.source import UPSTREAM_SOURCE_BLOBS
from .media_processing import (
    _queue_locked_job,
    live_media_limits,
    media_limits,
    media_worker_id,
    claim_attachment_retry,
    safe_output_base_name,
    schedule_attachment_retry_after_commit,
    publish_live_lesson,
    schedule_media_job_after_commit,
)
from .media_storage import (
    ERR_OUTPUT_COLLISION,
    ERR_OUTPUT_MISSING,
    MediaStorageError,
    upload_output_file,
    verify_output_object,
)
from .models import (
    LiveLectureFragment,
    LiveLectureProcessingJob,
    LiveLectureSession,
    LiveLectureSourceRequest,
    MediaAttachmentStatus,
    MediaProcessingJob,
    MediaProcessingPhase,
    MediaProcessingStatus,
    PublicationStatus,
)
from .utils.storage_operations import get_r2_client


class LiveProcessingError(Exception):
    def __init__(self, code: str, *, review: bool = False):
        super().__init__(code)
        self.code = code
        self.review = review


LIVE_PROCESSING_DISPATCH_GRACE_SECONDS = 60
LIVE_BACKUP_DISPATCH_GRACE_SECONDS = 60
BACKUP_PENDING_STAGES = frozenset({"academic_backup_required", "publication_ready"})


def _session_complete_revision(session_id) -> int:
    return int(
        LiveLectureSession.objects.filter(pk=session_id).values_list(
            "complete_revision", flat=True,
        ).first() or 0
    )


def supersede_stale_live_processing_job(job_id: int, session_complete_revision: int) -> bool:
    """Mark one non-published job for an older revision superseded."""
    if not isinstance(session_complete_revision, int) or session_complete_revision <= 0:
        return False
    updated = bool(LiveLectureProcessingJob.objects.filter(
        pk=job_id,
        revision__lt=session_complete_revision,
    ).exclude(
        state=LiveLectureProcessingJob.State.PUBLISHED,
    ).exclude(
        state=LiveLectureProcessingJob.State.FAILED,
        stage=LIVE_SUPERSEDED_STAGE,
        error_code=LIVE_SUPERSEDED_ERROR,
    ).update(
        state=LiveLectureProcessingJob.State.FAILED,
        stage=LIVE_SUPERSEDED_STAGE,
        progress_percent=None,
        error_code=LIVE_SUPERSEDED_ERROR,
        updated_at=timezone.now(),
    ))
    if updated:
        MediaProcessingJob.objects.filter(
            live_processing_job_id=job_id,
            status__in=[
                MediaProcessingStatus.AWAITING_UPLOAD,
                MediaProcessingStatus.QUEUED,
            ],
        ).update(
            status=MediaProcessingStatus.CANCELLED,
            phase=MediaProcessingPhase.CANCELLED,
            finished_at=timezone.now(),
            error_code=LIVE_SUPERSEDED_ERROR,
            error_message="Live processing revision was superseded.",
        )
    return updated


def supersede_stale_live_processing_jobs(
    session_id,
    session_complete_revision: int,
    *,
    limit: int = 100,
) -> int:
    """Supersede stale non-published jobs for one session in bounded order."""
    if not isinstance(session_complete_revision, int) or session_complete_revision <= 0:
        return 0
    job_ids = list(
        LiveLectureProcessingJob.objects.filter(
            session_id=session_id,
            revision__lt=session_complete_revision,
        ).exclude(
            state=LiveLectureProcessingJob.State.PUBLISHED,
        ).exclude(
            state=LiveLectureProcessingJob.State.FAILED,
            stage=LIVE_SUPERSEDED_STAGE,
            error_code=LIVE_SUPERSEDED_ERROR,
        ).order_by("pk").values_list("pk", flat=True)[:max(1, int(limit))]
    )
    return sum(
        1 for job_pk in job_ids
        if supersede_stale_live_processing_job(job_pk, session_complete_revision)
    )


def _live_processing_owner() -> str:
    return (media_worker_id() or "media-worker")[:128]


def _live_backup_children(parent: LiveLectureProcessingJob):
    """Return verified children, sorted keys and key digest or None."""
    expected_parts = parent.part_ids if isinstance(parent.part_ids, list) else []
    children = list(parent.media_jobs.order_by("part_id", "pk"))
    if (
        not expected_parts
        or len(expected_parts) not in {1, 2}
        or len(children) != len(expected_parts)
        or {child.part_id for child in children} != set(expected_parts)
        or any(
            child.lesson_id != parent.lesson_id
            or child.status != MediaProcessingStatus.SUCCEEDED
            or child.attachment_status != MediaAttachmentStatus.ATTACHED
            for child in children
        )
    ):
        return None
    keys = live_output_keys(children)
    if not keys:
        return None
    key_digest = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()
    return children, keys, key_digest


def _backup_blocker_identity(exc: Exception) -> tuple[str, str]:
    """Map backup failures to stable admin-visible stage and error codes."""
    code = getattr(exc, "code", "")
    if not isinstance(code, str):
        code = ""
    code = code[:80]
    mapping = {
        "live_academic_backup_destination_invalid": (
            "academic_backup_invalid_destination", "live_academic_backup_destination_invalid",
        ),
        "live_backup_object_unreadable": ("academic_backup_copy_failed", "live_backup_object_unreadable"),
        "live_backup_size_mismatch": ("academic_backup_size_mismatch", "live_backup_size_mismatch"),
        "live_backup_hash_mismatch": ("academic_backup_hash_mismatch", "live_backup_hash_mismatch"),
        "live_backup_manifest_path_invalid": (
            "academic_backup_manifest_invalid", "live_backup_manifest_path_invalid",
        ),
        "live_backup_manifest_mismatch": (
            "academic_backup_manifest_mismatch", "live_backup_manifest_mismatch",
        ),
        "live_backup_receipt_stale": ("academic_backup_receipt_stale", "live_backup_receipt_stale"),
        "live_output_identity_invalid": ("academic_backup_copy_failed", "live_output_identity_invalid"),
        "output_object_missing": ("academic_backup_copy_failed", "live_backup_object_missing"),
        "output_object_collision": ("academic_backup_copy_failed", "live_backup_object_collision"),
        "output_size_mismatch": ("academic_backup_size_mismatch", "live_backup_size_mismatch"),
        "output_content_type_mismatch": (
            "academic_backup_manifest_mismatch", "live_backup_manifest_mismatch",
        ),
        "storage_client_error": ("academic_backup_copy_failed", "live_backup_copy_failed"),
        "storage_configuration": ("academic_backup_copy_failed", "live_backup_copy_failed"),
    }
    if code in mapping:
        return mapping[code]
    if code and re.fullmatch(r"[a-z0-9_]{1,80}", code):
        return "academic_backup_failed", code
    return "academic_backup_copy_failed", "live_backup_copy_failed"


def _task_name() -> str:
    return "management_system.media_tasks.process_live_lecture"


def _dispatch(session_id: str, revision: int) -> None:
    current_app.send_task(_task_name(), args=[session_id, revision], queue="media")


def try_acquire_live_v2_lock() -> int | None:
    """Serialize V2 source analysis and encodes across media worker processes."""
    root = Path(settings.MEDIA_WORK_DIR)
    root.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(root / ".live-v2-processing.lock", flags, 0o600)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise LiveProcessingError("live_processing_lock_invalid")
    os.fchmod(descriptor, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def release_live_v2_lock(descriptor: int | None) -> None:
    if descriptor is None:
        return
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _keep_ranges_excluded_evidence(
    ranges: list[list[int]],
    evidence: dict | None,
) -> str | None:
    if not isinstance(evidence, dict):
        return None
    for key, code in (
        ("missing_audio_ranges_ms", "live_missing_audio_in_kept_range"),
        ("silent_audio_ranges_ms", "live_silent_audio_in_kept_range"),
    ):
        intervals = evidence.get(key)
        if not isinstance(intervals, list):
            continue
        for interval in intervals:
            if not isinstance(interval, list) or len(interval) != 2:
                continue
            start, end = interval
            if not isinstance(start, int) or not isinstance(end, int) or end <= start:
                continue
            if any(range_start < end and start < range_end for range_start, range_end in ranges):
                return code
    return None


def queue_live_processing_job(job_id: int, user=None) -> bool:
    """Queue an explicitly reviewed timing range once, from the admin action."""
    with transaction.atomic():
        job = LiveLectureProcessingJob.objects.select_for_update(of=("self",)).select_related("session").get(pk=job_id)
        if job.revision < job.session.complete_revision:
            supersede_stale_live_processing_job(job.pk, job.session.complete_revision)
            return False
        if job.state not in {LiveLectureProcessingJob.State.REVIEW_REQUIRED, LiveLectureProcessingJob.State.FAILED}:
            return False
        if job.media_jobs.exists():
            raise LiveProcessingError("live_media_jobs_have_separate_retry", review=True)
        ranges = _normalized_keep_ranges(job.approved_keep_ranges_ms, job.session.actual_elapsed_ms)
        if not ranges or len(ranges) != len(job.part_ids or []):
            raise LiveProcessingError("approved_live_ranges_invalid", review=True)
        blocker = _keep_ranges_excluded_evidence(ranges, job.review_evidence)
        if blocker:
            raise LiveProcessingError(blocker, review=True)
        job.reviewed_at = timezone.now()
        if user is not None:
            job.reviewed_by = user
        job.state = LiveLectureProcessingJob.State.QUEUED
        job.stage = "manual_review_retry"
        job.progress_percent = 0
        job.error_code = ""
        job.owner_id = ""
        job.heartbeat_at = None
        job.save(update_fields=[
            "reviewed_at", "reviewed_by", "state", "stage", "progress_percent",
            "error_code", "owner_id", "heartbeat_at", "updated_at",
        ])
        transaction.on_commit(lambda sid=str(job.session_id), rev=job.revision: _dispatch(sid, rev))
        return True


def retry_failed_live_processing_job(job_id: int, user=None) -> bool:
    """Queue one operational failed source job with no child media jobs."""
    if not settings.LIVE_STREAMING_DEPLOYMENT_ENABLED:
        raise LiveProcessingError("live_streaming_disabled", review=True)
    with transaction.atomic():
        job = LiveLectureProcessingJob.objects.select_for_update().get(pk=job_id)
        complete_revision = _session_complete_revision(job.session_id)
        if job.revision < complete_revision:
            supersede_stale_live_processing_job(job.pk, complete_revision)
            return False
        if job.state != LiveLectureProcessingJob.State.FAILED:
            return False
        if job.media_jobs.exists():
            raise LiveProcessingError("live_media_jobs_have_separate_retry", review=True)
        if job.publication_receipt or job.state == LiveLectureProcessingJob.State.PUBLISHED:
            return False
        job.state = LiveLectureProcessingJob.State.QUEUED
        job.stage = "manual_retry"
        job.progress_percent = 0
        job.error_code = ""
        job.owner_id = ""
        job.heartbeat_at = None
        job.save(update_fields=[
            "state", "stage", "progress_percent", "error_code", "owner_id",
            "heartbeat_at", "updated_at",
        ])
        transaction.on_commit(lambda sid=str(job.session_id), rev=job.revision: _dispatch(sid, rev))
        return True


def retry_live_media_job(job_id: int) -> bool:
    """Manually retry one existing live child using standard worker entrypoints."""
    with transaction.atomic():
        job = MediaProcessingJob.objects.select_for_update().get(pk=job_id)
        if not job.live_processing_job_id:
            return False
        parent_info = LiveLectureProcessingJob.objects.filter(
            pk=job.live_processing_job_id,
        ).values_list("revision", "session_id").first()
        if parent_info is not None:
            complete_revision = _session_complete_revision(parent_info[1])
            if parent_info[0] < complete_revision:
                supersede_stale_live_processing_job(job.live_processing_job_id, complete_revision)
                return False
        if job.status == MediaProcessingStatus.FAILED and job.source_acknowledged_at:
            _queue_locked_job(job, acknowledged_at=job.source_acknowledged_at)
            LiveLectureProcessingJob.objects.filter(pk=job.live_processing_job_id).update(
                state=LiveLectureProcessingJob.State.PROCESSING,
                stage="media_retry",
                progress_percent=0,
                error_code="",
                updated_at=timezone.now(),
            )
            schedule_media_job_after_commit(job.public_id)
            return True
        if job.status == MediaProcessingStatus.SUCCEEDED and job.attachment_status == MediaAttachmentStatus.FAILED:
            claim_attachment_retry(job.public_id)
            schedule_attachment_retry_after_commit(job.public_id)
            return True
        return False


def record_verified_r2_outputs(processing_job_id: int) -> bool:
    """Persist existing worker HEAD-verification evidence after all parts attach."""
    with transaction.atomic():
        parent = LiveLectureProcessingJob.objects.select_for_update().get(pk=processing_job_id)
        if parent.state == LiveLectureProcessingJob.State.PUBLISHED:
            return publication_receipt_published_at(
                parent.publication_receipt,
                revision=parent.revision,
                lesson_id=parent.lesson_id,
                part_ids=parent.part_ids,
            ) is not None
        complete_revision = _session_complete_revision(parent.session_id)
        if parent.revision < complete_revision:
            supersede_stale_live_processing_job(parent.pk, complete_revision)
            return False
        ready = _live_backup_children(parent)
        if ready is None:
            return False
        children, keys, key_digest = ready
        media_job_ids = [str(child.public_id) for child in children]
        if isinstance(parent.academic_backup_receipt, dict):
            if (
                parent.academic_backup_receipt.get("output_keys_sha256") != key_digest
                or not academic_backup_receipt_valid(
                    parent.academic_backup_receipt,
                    revision=parent.revision,
                    lesson_id=parent.lesson_id,
                    part_ids=parent.part_ids,
                    session_id=parent.session_id,
                    output_keys_sha256=key_digest,
                    output_object_count=len(keys),
                )
                or not r2_verified_receipt_valid(
                    parent.r2_verified_receipt,
                    revision=parent.revision,
                    lesson_id=parent.lesson_id,
                    part_ids=parent.part_ids,
                    output_keys_sha256=key_digest,
                    media_job_ids=media_job_ids,
                )
            ):
                parent.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
                parent.stage = "academic_backup_failed"
                parent.error_code = "live_backup_source_revision_changed"
                parent.save(update_fields=["state", "stage", "error_code", "updated_at"])
                return False
            return True
        existing = parent.r2_verified_receipt
        if (
            isinstance(existing, dict)
            and r2_verified_receipt_valid(
                existing,
                revision=parent.revision,
                lesson_id=parent.lesson_id,
                part_ids=parent.part_ids,
                output_keys_sha256=key_digest,
                media_job_ids=media_job_ids,
            )
        ):
            return True
        now = timezone.now()
        parent.r2_verified_receipt = {
            "version": 1,
            "revision": parent.revision,
            "lesson_id": str(parent.lesson_id),
            "part_ids": list(parent.part_ids or []),
            "media_job_ids": media_job_ids,
            "output_object_count": len(keys),
            "output_keys_sha256": key_digest,
            "verification_method": "existing media worker upload_output_file HEAD check",
            "verified_at_utc": now.isoformat().replace("+00:00", "Z"),
        }
        parent.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
        parent.stage = "academic_backup_required"
        parent.progress_percent = 100
        parent.error_code = ""
        parent.backup_dispatched_at = None
        parent.save(update_fields=[
            "r2_verified_receipt", "state", "stage", "progress_percent",
            "error_code", "backup_dispatched_at", "updated_at",
        ])
        return True


def schedule_live_backup_and_publication(processing_job_id: int, *, force: bool = False) -> bool:
    """Queue one backup/publication attempt when pending and not already sent."""
    now = timezone.now()
    with transaction.atomic():
        parent = LiveLectureProcessingJob.objects.select_for_update().filter(pk=processing_job_id).first()
        if parent is None:
            return False
        complete_revision = _session_complete_revision(parent.session_id)
        if parent.revision < complete_revision:
            if parent.state != LiveLectureProcessingJob.State.PUBLISHED:
                supersede_stale_live_processing_job(parent.pk, complete_revision)
            return False
        if parent.state == LiveLectureProcessingJob.State.PUBLISHED:
            if publication_receipt_published_at(
                parent.publication_receipt,
                revision=parent.revision,
                lesson_id=parent.lesson_id,
                part_ids=parent.part_ids,
            ) is not None:
                return False
        if not isinstance(parent.r2_verified_receipt, dict) or not parent.r2_verified_receipt:
            return False
        if _live_backup_children(parent) is None:
            return False
        if force:
            pending_retry = parent.stage in BACKUP_PENDING_STAGES
            if (
                pending_retry
                and parent.backup_dispatched_at is not None
                and now - parent.backup_dispatched_at
                < timedelta(seconds=LIVE_BACKUP_DISPATCH_GRACE_SECONDS)
            ):
                return False
            parent.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            parent.stage = "academic_backup_required"
            parent.error_code = ""
        else:
            if parent.stage not in BACKUP_PENDING_STAGES:
                return False
            if (
                parent.backup_dispatched_at is not None
                and now - parent.backup_dispatched_at
                < timedelta(seconds=LIVE_BACKUP_DISPATCH_GRACE_SECONDS)
            ):
                return False
        parent.backup_dispatched_at = now
        parent.save(update_fields=[
            "state", "stage", "error_code", "backup_dispatched_at", "updated_at",
        ])
        transaction.on_commit(lambda job_id=parent.pk: current_app.send_task(
            "management_system.media_tasks.backup_live_outputs",
            args=[job_id],
            queue="media",
        ))
        return True


def _hash_r2_object(client, bucket: str, key: str, expected_size: int) -> str:
    response = client.get_object(Bucket=bucket, Key=key)
    body = response.get("Body")
    if body is None:
        raise LiveProcessingError("live_backup_object_unreadable", review=True)
    digest = hashlib.sha256()
    byte_count = 0
    try:
        while True:
            block = body.read(8 * 1024 * 1024)
            if not block:
                break
            if not isinstance(block, bytes):
                raise LiveProcessingError("live_backup_object_unreadable", review=True)
            byte_count += len(block)
            if byte_count > expected_size:
                raise LiveProcessingError("live_backup_size_mismatch", review=True)
            digest.update(block)
    finally:
        body.close()
    if byte_count != expected_size:
        raise LiveProcessingError("live_backup_size_mismatch", review=True)
    return digest.hexdigest()


def _live_backup_destination(bucket: str, parent: LiveLectureProcessingJob, source_key: str) -> str:
    extension = Path(source_key).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", extension):
        extension = ".bin"
    key_digest = hashlib.sha256(source_key.encode("utf-8")).hexdigest()
    return f"live-academic/{parent.session_id}/r{parent.revision}/{key_digest}{extension}"


def _backup_output_objects(parent: LiveLectureProcessingJob, keys: list[str], bucket: str) -> dict:
    source_bucket = str(getattr(settings, "R2_BUCKET_NAME", "") or "").strip()
    database_backup_bucket = str(getattr(settings, "BACKUP_R2_BUCKET", "") or "").strip()
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
        or not source_bucket
        or bucket in {source_bucket, database_backup_bucket}
    ):
        raise LiveProcessingError("live_academic_backup_destination_invalid", review=True)
    client = get_r2_client()
    prefix = f"live-academic/{parent.session_id}/r{parent.revision}/"
    records = []
    for source_key in keys:
        source_meta = verify_output_object(source_key, client=client, bucket=source_bucket)
        source_size = source_meta["size"]
        source_etag = source_meta["etag"]
        if not isinstance(source_size, int) or source_size <= 0 or not source_etag:
            raise LiveProcessingError("live_output_identity_invalid", review=True)
        destination_key = _live_backup_destination(bucket, parent, source_key)
        try:
            backup_meta = verify_output_object(destination_key, client=client, bucket=bucket)
        except MediaStorageError as exc:
            if exc.code != ERR_OUTPUT_MISSING:
                raise
            client.copy_object(
                Bucket=bucket,
                Key=destination_key,
                CopySource={"Bucket": source_bucket, "Key": source_key},
                CopySourceIfMatch=f'"{source_etag}"',
                MetadataDirective="COPY",
            )
            backup_meta = verify_output_object(
                destination_key,
                expected_size=source_size,
                client=client,
                bucket=bucket,
            )
        if backup_meta["size"] != source_size:
            raise LiveProcessingError("live_backup_size_mismatch", review=True)
        source_digest = _hash_r2_object(client, source_bucket, source_key, source_size)
        backup_digest = _hash_r2_object(client, bucket, destination_key, source_size)
        if source_digest != backup_digest:
            raise LiveProcessingError("live_backup_hash_mismatch", review=True)
        records.append({
            "source_key": source_key,
            "backup_key": destination_key,
            "size_bytes": source_size,
            "sha256": source_digest,
        })
    records.sort(key=lambda item: item["source_key"])
    source_keys_sha256 = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()
    manifest = {
        "version": 1,
        "revision": parent.revision,
        "session_id": str(parent.session_id),
        "lesson_id": str(parent.lesson_id),
        "part_ids": list(parent.part_ids or []),
        "source_bucket": source_bucket,
        "academic_backup_bucket": bucket,
        "source_keys_sha256": source_keys_sha256,
        "objects": records,
    }
    canonical = json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode("utf-8")
    manifest_key = f"{prefix}MANIFEST.json"
    manifest_digest = hashlib.sha256(canonical).hexdigest()
    upload_path = None
    try:
        try:
            verify_output_object(manifest_key, expected_size=len(canonical), client=client, bucket=bucket)
        except MediaStorageError as exc:
            if exc.code != ERR_OUTPUT_MISSING:
                raise
            temp_root = Path(getattr(settings, "MEDIA_WORK_DIR", "/var/lib/lms-media-processing"))
            temp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if temp_root.is_symlink() or not temp_root.is_dir():
                raise LiveProcessingError("live_backup_manifest_path_invalid", review=True)
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=temp_root,
                prefix=".live-backup-manifest-", suffix=".json", delete=False,
            ) as handle:
                upload_path = handle.name
                os.fchmod(handle.fileno(), 0o600)
                handle.write(canonical)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                upload_output_file(
                    manifest_key,
                    upload_path,
                    content_type="application/json",
                    client=client,
                    bucket=bucket,
                )
            except MediaStorageError as upload_error:
                if upload_error.code != ERR_OUTPUT_COLLISION:
                    raise
        manifest_meta = verify_output_object(
            manifest_key,
            expected_size=len(canonical),
            expected_content_type="application/json",
            client=client,
            bucket=bucket,
        )
        if manifest_meta["size"] != len(canonical) or _hash_r2_object(
            client, bucket, manifest_key, len(canonical),
        ) != manifest_digest:
            raise LiveProcessingError("live_backup_manifest_mismatch", review=True)
    finally:
        if upload_path:
            try:
                os.unlink(upload_path)
            except OSError:
                pass
    return {
        "version": 1,
        "revision": parent.revision,
        "lesson_id": str(parent.lesson_id),
        "part_ids": list(parent.part_ids or []),
        "bucket": bucket,
        "prefix": prefix,
        "output_object_count": len(records),
        "total_size_bytes": sum(item["size_bytes"] for item in records),
        "output_keys_sha256": source_keys_sha256,
        "output_objects_sha256": hashlib.sha256(
            json.dumps(records, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "manifest_key": manifest_key,
        "manifest_sha256": manifest_digest,
        "verification_method": "R2 copy, HEAD size, streamed source/backup/manifest SHA-256",
        "verified_at_utc": timezone.now().isoformat().replace("+00:00", "Z"),
    }


def _set_live_backup_blocker(processing_job_id: int, stage: str, error_code: str) -> None:
    LiveLectureProcessingJob.objects.filter(pk=processing_job_id).exclude(
        state=LiveLectureProcessingJob.State.PUBLISHED
    ).update(
        state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
        stage=stage[:64],
        error_code=error_code[:80],
        updated_at=timezone.now(),
    )


def backup_and_publish_live_outputs(processing_job_id: int) -> str:
    """Serialize backup/publication under the shared V2 lock."""
    parent = LiveLectureProcessingJob.objects.select_related("lesson").filter(pk=processing_job_id).first()
    if parent is None:
        return "ignored"
    if (
        parent.state == LiveLectureProcessingJob.State.PUBLISHED
        and publication_receipt_published_at(
            parent.publication_receipt,
            revision=parent.revision,
            lesson_id=parent.lesson_id,
            part_ids=parent.part_ids,
        ) is not None
    ):
        return "published"
    complete_revision = _session_complete_revision(parent.session_id)
    if parent.revision < complete_revision:
        if parent.state == LiveLectureProcessingJob.State.PUBLISHED:
            return "ignored"
        supersede_stale_live_processing_job(parent.pk, complete_revision)
        return "blocked"
    descriptor = try_acquire_live_v2_lock()
    if descriptor is None:
        LiveLectureProcessingJob.objects.filter(pk=parent.pk).exclude(
            state=LiveLectureProcessingJob.State.PUBLISHED
        ).update(backup_dispatched_at=None, updated_at=timezone.now())
        return "deferred"
    try:
        return _backup_and_publish_live_outputs_locked(processing_job_id)
    finally:
        release_live_v2_lock(descriptor)


def _backup_and_publish_live_outputs_locked(processing_job_id: int) -> str:
    """Copy verified outputs to academic backup and publish idempotently."""
    parent = LiveLectureProcessingJob.objects.select_related("lesson").filter(pk=processing_job_id).first()
    if parent is None:
        return "ignored"
    if (
        parent.state == LiveLectureProcessingJob.State.PUBLISHED
        and publication_receipt_published_at(
            parent.publication_receipt,
            revision=parent.revision,
            lesson_id=parent.lesson_id,
            part_ids=parent.part_ids,
        ) is not None
    ):
        return "published"
    complete_revision = _session_complete_revision(parent.session_id)
    if parent.revision < complete_revision:
        if parent.state == LiveLectureProcessingJob.State.PUBLISHED:
            return "ignored"
        supersede_stale_live_processing_job(parent.pk, complete_revision)
        return "blocked"
    ready = _live_backup_children(parent)
    if ready is None:
        return "ignored"
    children, keys, key_digest = ready
    if not r2_verified_receipt_valid(
        parent.r2_verified_receipt,
        revision=parent.revision,
        lesson_id=parent.lesson_id,
        part_ids=parent.part_ids,
        output_keys_sha256=key_digest,
        media_job_ids=[str(child.public_id) for child in children],
    ):
        _set_live_backup_blocker(
            parent.pk, "r2_receipt_invalid", "live_r2_receipt_invalid",
        )
        return "blocked"
    destination_bucket = str(getattr(settings, "LIVE_ACADEMIC_MEDIA_BACKUP_BUCKET", "") or "").strip()
    if not destination_bucket:
        _set_live_backup_blocker(
            parent.pk, "academic_backup_unconfigured", "live_academic_backup_unconfigured",
        )
        return "blocked"
    try:
        receipt = _backup_output_objects(parent, keys, destination_bucket)
    except Exception as exc:
        stage, code = _backup_blocker_identity(exc)
        _set_live_backup_blocker(parent.pk, stage, code)
        return "blocked"
    try:
        with transaction.atomic():
            locked = LiveLectureProcessingJob.objects.select_for_update().get(pk=parent.pk)
            if (
                locked.state == LiveLectureProcessingJob.State.PUBLISHED
                and publication_receipt_published_at(
                    locked.publication_receipt,
                    revision=locked.revision,
                    lesson_id=locked.lesson_id,
                    part_ids=locked.part_ids,
                ) is not None
            ):
                return "published"
            locked_complete_revision = _session_complete_revision(locked.session_id)
            if locked.revision < locked_complete_revision:
                if locked.state != LiveLectureProcessingJob.State.PUBLISHED:
                    locked.state = LiveLectureProcessingJob.State.FAILED
                    locked.stage = LIVE_SUPERSEDED_STAGE
                    locked.progress_percent = None
                    locked.error_code = LIVE_SUPERSEDED_ERROR
                    locked.save(update_fields=[
                        "state", "stage", "progress_percent", "error_code", "updated_at",
                    ])
                return "blocked"
            if (
                locked.revision != receipt["revision"]
                or locked.lesson_id != parent.lesson_id
                or locked.part_ids != parent.part_ids
                or not isinstance(locked.r2_verified_receipt, dict)
                or locked.r2_verified_receipt.get("output_keys_sha256") != key_digest
                or not r2_verified_receipt_valid(
                    locked.r2_verified_receipt,
                    revision=locked.revision,
                    lesson_id=locked.lesson_id,
                    part_ids=locked.part_ids,
                    output_keys_sha256=key_digest,
                    media_job_ids=[str(child.public_id) for child in children],
                )
                or not academic_backup_receipt_valid(
                    receipt,
                    revision=locked.revision,
                    lesson_id=locked.lesson_id,
                    part_ids=locked.part_ids,
                    session_id=locked.session_id,
                    output_keys_sha256=key_digest,
                    output_object_count=len(keys),
                )
            ):
                raise LiveProcessingError("live_backup_receipt_stale", review=True)
            locked.academic_backup_receipt = receipt
            locked.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            locked.stage = "publication_ready"
            locked.error_code = ""
            locked.save(update_fields=[
                "academic_backup_receipt", "state", "stage", "error_code", "updated_at",
            ])
    except Exception as exc:
        stage, code = _backup_blocker_identity(exc)
        _set_live_backup_blocker(parent.pk, stage, code)
        return "blocked"
    publish_complete_revision = _session_complete_revision(parent.session_id)
    if parent.revision < publish_complete_revision:
        supersede_stale_live_processing_job(parent.pk, publish_complete_revision)
        return "blocked"
    try:
        publish_live_lesson(children[0].pk)
        published = LiveLectureProcessingJob.objects.filter(pk=parent.pk).first()
        if (
            published is None
            or published.state != LiveLectureProcessingJob.State.PUBLISHED
            or publication_receipt_published_at(
                published.publication_receipt,
                revision=published.revision,
                lesson_id=published.lesson_id,
                part_ids=published.part_ids,
            ) is None
        ):
            raise LiveProcessingError("live_publication_receipt_invalid", review=True)
        return "published"
    except Exception as exc:
        code = getattr(exc, "code", "") if isinstance(exc, LiveProcessingError) else ""
        if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", code):
            code = "live_publication_failed"
        if code == LIVE_SUPERSEDED_ERROR:
            supersede_stale_live_processing_job(
                parent.pk, _session_complete_revision(parent.session_id),
            )
            return "blocked"
        if code in {"publish_failed", "attachment_failed"}:
            code = "live_publication_failed"
        _set_live_backup_blocker(parent.pk, "publication_failed", code)
        return "blocked"


def _source_specs_ready(session: LiveLectureSession) -> tuple[bool, bool]:
    expected_ids = {
        spec["request_id"]
        for spec in _source_request_specs(session)
    }
    if not expected_ids:
        return True, False
    existing = dict(
        LiveLectureSourceRequest.objects.filter(
            session=session,
            revision=session.complete_revision,
            request_id__in=expected_ids,
        ).values_list("request_id", "state")
    )
    states = [existing.get(request_id) for request_id in expected_ids]
    if LiveLectureSourceRequest.State.UNAVAILABLE in states:
        return False, True
    if any(state != LiveLectureSourceRequest.State.RECEIVED for state in states):
        return False, False
    return True, False



def ensure_live_processing_job(session: LiveLectureSession) -> LiveLectureProcessingJob | None:
    """Create the one idempotent processing/review row for a completed revision."""
    if not session.complete_revision:
        return None
    job, _ = LiveLectureProcessingJob.objects.get_or_create(
        session=session,
        revision=session.complete_revision,
        defaults={
            "lesson_id": session.schedule.lesson_id,
            "part_ids": list(session.schedule.intended_parts or []),
        },
    )
    supersede_stale_live_processing_jobs(session.session_id, session.complete_revision)
    schedule = session.schedule
    preserve_states = [
        LiveLectureProcessingJob.State.PUBLISHED,
        LiveLectureProcessingJob.State.PROCESSING,
        LiveLectureProcessingJob.State.REVIEW_REQUIRED,
        LiveLectureProcessingJob.State.FAILED,
    ]
    if not schedule.lesson_id or not schedule.intended_parts:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).exclude(
            state__in=preserve_states
        ).update(
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="mapping_required",
            progress_percent=None,
            error_code="live_mapping_required",
            updated_at=timezone.now(),
        )
        job.refresh_from_db()
        return job
    if job.stage == "mapping_required" and not job.lesson_id and not job.part_ids:
        with transaction.atomic():
            locked = LiveLectureProcessingJob.objects.select_for_update().get(pk=job.pk)
            if locked.stage == "mapping_required" and not locked.lesson_id and not locked.part_ids:
                locked.lesson_id = schedule.lesson_id
                locked.part_ids = list(schedule.intended_parts)
                locked.state = LiveLectureProcessingJob.State.WAITING_FOR_SOURCES
                locked.stage = "source_recovery"
                locked.error_code = ""
                locked.save(update_fields=[
                    "lesson", "part_ids", "state", "stage", "error_code", "updated_at",
                ])
        job.refresh_from_db()
    actual_duration_ms = (session.complete_manifest or {}).get("actual_duration_ms")
    if (
        isinstance(actual_duration_ms, int)
        and actual_duration_ms > live_media_limits()["max_duration"] * 1000
    ):
        LiveLectureProcessingJob.objects.filter(pk=job.pk).exclude(
            state__in=preserve_states
        ).update(
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="duration_limit",
            progress_percent=None,
            error_code="live_processing_duration_limit",
            updated_at=timezone.now(),
        )
        return LiveLectureProcessingJob.objects.filter(pk=job.pk).first()
    ready, unavailable = _source_specs_ready(session)
    if unavailable:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).exclude(
            state__in=preserve_states
        ).update(
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="source_unavailable",
            progress_percent=None,
            error_code="live_source_unavailable",
            updated_at=timezone.now(),
        )
    elif not ready:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).exclude(
            state__in=preserve_states
        ).update(
            state=LiveLectureProcessingJob.State.WAITING_FOR_SOURCES,
            stage="source_recovery",
            progress_percent=None,
            updated_at=timezone.now(),
        )
    elif not settings.LIVE_STREAMING_DEPLOYMENT_ENABLED:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).exclude(
            state__in=preserve_states
        ).update(
            state=LiveLectureProcessingJob.State.WAITING_FOR_SOURCES,
            stage="deployment_gate_closed",
            progress_percent=None,
            updated_at=timezone.now(),
        )
    elif job.state == LiveLectureProcessingJob.State.WAITING_FOR_SOURCES:
        with transaction.atomic():
            locked = LiveLectureProcessingJob.objects.select_for_update().get(pk=job.pk)
            if locked.state == LiveLectureProcessingJob.State.WAITING_FOR_SOURCES:
                locked.state = LiveLectureProcessingJob.State.QUEUED
                locked.stage = "source_assembly"
                locked.progress_percent = 0
                locked.save(update_fields=["state", "stage", "progress_percent", "updated_at"])
                transaction.on_commit(lambda sid=str(session.session_id), rev=session.complete_revision: _dispatch(sid, rev))
    return LiveLectureProcessingJob.objects.filter(pk=job.pk).first()


def _repair_storage_path(session_id, request_id: str) -> Path:
    return Path(settings.LIVE_STREAM_DIR) / str(session_id) / "repairs" / f"{hashlib.sha256(request_id.encode()).hexdigest()}.ts"


def _merge_time_ranges(ranges: list[list[int]]) -> list[list[int]]:
    merged: list[list[int]] = []
    for start, end in sorted([list(item) for item in ranges]):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _ranges_overlap(intervals: list[list[int]], ranges: list[list[int]]) -> list[list[int]]:
    return [
        [start, end]
        for start, end in intervals
        if any(range_start < end and start < range_end for range_start, range_end in ranges)
    ]


def _media_sources(session: LiveLectureSession, job: LiveLectureProcessingJob):
    """Assemble the exact source timeline and collect persisted review evidence."""
    expected = session.complete_manifest.get("expected_sequence_ranges", [])
    expected_sequences = {
        sequence
        for start, end in expected
        for sequence in range(start, end + 1)
    }
    fragments = list(
        LiveLectureFragment.objects.filter(session=session).order_by("start_ms", "sequence")
    )
    if {fragment.sequence for fragment in fragments} != expected_sequences:
        raise LiveProcessingError("live_source_sequence_gap", review=False)
    entries = []
    missing_audio = []
    black_video = []
    silent_audio = []
    repair_ranges = []
    previous_generation = None
    for fragment in fragments:
        path = fragment_storage_path(session.session_id, fragment.sequence)
        if not _stored_file_matches(path, size_bytes=fragment.size_bytes, digest=fragment.sha256):
            raise LiveProcessingError("live_fragment_storage_corrupt", review=True)
        if fragment.video_origin not in {"camera", "black"}:
            raise LiveProcessingError("live_source_quality_review", review=True)
        if fragment.audio_origin not in {"m-track", "silence", "missing"}:
            raise LiveProcessingError("live_source_quality_review", review=True)
        if fragment.video_origin == "black":
            black_video.append([fragment.start_ms, fragment.end_ms])
        if fragment.audio_origin == "missing":
            missing_audio.append([fragment.start_ms, fragment.end_ms])
        elif fragment.audio_origin == "silence":
            silent_audio.append([fragment.start_ms, fragment.end_ms])
        entries.append((
            fragment.start_ms, fragment.end_ms, path, fragment.sha256, fragment.size_bytes,
            fragment.video_origin, fragment.audio_origin,
            fragment.discontinuity or (
                previous_generation is not None and fragment.generation != previous_generation
            ),
        ))
        previous_generation = fragment.generation
    repairs_by_interval = {}
    current_repairs = []
    for repair in LiveLectureSourceRequest.objects.filter(
        session=session,
        revision__lte=job.revision,
        source_kind=LiveLectureSourceRequest.SourceKind.MUXED_REPAIR,
        state=LiveLectureSourceRequest.State.RECEIVED,
    ).order_by("start_ms", "end_ms", "revision", "pk"):
        key = (repair.start_ms, repair.end_ms)
        if repair.revision == job.revision:
            current_repairs.append(repair)
        existing = repairs_by_interval.get(key)
        if existing is None or repair.revision >= existing.revision:
            repairs_by_interval[key] = repair
    fragment_ranges = [(fragment.start_ms, fragment.end_ms) for fragment in fragments]
    current_ranges = [(repair.start_ms, repair.end_ms) for repair in current_repairs]
    repairs = []
    for repair in sorted(
        repairs_by_interval.values(),
        key=lambda item: (item.start_ms, item.request_id),
    ):
        if repair.revision < job.revision:
            start_ms, end_ms = repair.start_ms, repair.end_ms
            if any(start_ms < end and start < end_ms for start, end in fragment_ranges):
                continue
            if any(start_ms < end and start < end_ms for start, end in current_ranges):
                continue
        repairs.append(repair)
    for repair in repairs:
        metadata = repair.received_metadata or {}
        path = _repair_storage_path(session.session_id, repair.request_id)
        if not repair.received_sha256 or not repair.received_size_bytes or not _stored_file_matches(
            path,
            size_bytes=repair.received_size_bytes,
            digest=repair.received_sha256,
        ):
            raise LiveProcessingError("live_repair_storage_corrupt", review=True)
        start_ms, end_ms = metadata.get("start_ms"), metadata.get("end_ms")
        if not isinstance(start_ms, int) or not isinstance(end_ms, int):
            raise LiveProcessingError("live_repair_metadata_invalid", review=True)
        video_origin = metadata.get("video_origin")
        audio_origin = metadata.get("audio_origin")
        if video_origin not in {"camera", "black"}:
            raise LiveProcessingError("live_repair_source_quality_review", review=True)
        if audio_origin not in {"m-track", "silence", "missing"}:
            raise LiveProcessingError("live_repair_source_quality_review", review=True)
        repair_ranges.append([start_ms, end_ms])
        if video_origin == "black":
            black_video.append([start_ms, end_ms])
        if audio_origin == "missing":
            missing_audio.append([start_ms, end_ms])
        elif audio_origin == "silence":
            silent_audio.append([start_ms, end_ms])
        entries.append((
            start_ms, end_ms, path, repair.received_sha256, repair.received_size_bytes,
            video_origin, audio_origin, True,
        ))
    entries.sort(key=lambda entry: (entry[0], entry[1]))
    cursor = 0
    for start_ms, end_ms, *_ in entries:
        if start_ms != cursor or end_ms <= start_ms:
            raise LiveProcessingError("live_source_timeline_gap_or_overlap", review=True)
        cursor = end_ms
    if cursor != session.complete_manifest.get("actual_duration_ms"):
        raise LiveProcessingError("live_source_duration_mismatch", review=True)
    evidence = {
        "version": 1,
        "missing_audio_ranges_ms": _merge_time_ranges(missing_audio),
        "black_video_ranges_ms": _merge_time_ranges(black_video),
        "silent_audio_ranges_ms": _merge_time_ranges(silent_audio),
        "repair_ranges_ms": _merge_time_ranges(repair_ranges),
    }
    return entries, evidence


def _normalized_keep_ranges(value, actual_duration_ms: int | None) -> list[list[int]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 2 or not isinstance(actual_duration_ms, int):
        return []
    result = []
    previous_end = -1
    for interval in value:
        if not isinstance(interval, list) or len(interval) != 2:
            return []
        start_ms, end_ms = interval
        if (
            not isinstance(start_ms, int) or isinstance(start_ms, bool)
            or not isinstance(end_ms, int) or isinstance(end_ms, bool)
            or start_ms < 0 or end_ms <= start_ms or end_ms > actual_duration_ms
            or start_ms < previous_end
        ):
            return []
        result.append([start_ms, end_ms])
        previous_end = end_ms
    return result


def _timing_report(result, validation) -> dict:
    boundaries = {}
    for name in ("start", "break_start", "break_end", "end"):
        boundary = getattr(result, name)
        boundaries[name] = {
            "value_seconds": boundary.value_seconds,
            "source": boundary.source,
            "status": boundary.status,
            "evidence": boundary.evidence,
            "reason": boundary.reason,
        }
    return {
        "version": result.structure,
        "algorithm_version": DETERMINISTIC_TIMING_VERSION,
        "source_blobs": UPSTREAM_SOURCE_BLOBS,
        "selection_explanation": result.selection_explanation,
        "boundaries": boundaries,
        "voice_interval_count": result.voice_interval_count,
        "sustained_interval_count": result.sustained_interval_count,
        "minor_blip_count": result.minor_blip_count,
        "media_duration_seconds": result.media_duration_seconds,
        "validation": {
            "valid": validation.valid,
            "auto_process": validation.auto_process,
            "errors": validation.errors,
            "warnings": validation.warnings,
        },
        "physical_room_source_identity_verified": False,
    }


def _live_evidence_with_ranges(
    evidence: dict,
    ranges: list[list[int]],
    *,
    manual_reviewed: bool,
) -> dict:
    result = dict(evidence or {})
    result["version"] = 1
    for key in (
        "missing_audio_ranges_ms", "black_video_ranges_ms",
        "silent_audio_ranges_ms", "repair_ranges_ms",
    ):
        value = result.get(key)
        result[key] = _merge_time_ranges(value) if isinstance(value, list) else []
    result["kept_ranges_ms"] = [list(range_item) for range_item in ranges]
    result["manual_reviewed"] = manual_reviewed
    result["missing_audio_in_kept_range"] = _ranges_overlap(
        result["missing_audio_ranges_ms"], ranges,
    )
    result["black_video_in_kept_range"] = _ranges_overlap(
        result["black_video_ranges_ms"], ranges,
    )
    result["silent_audio_in_kept_range"] = _ranges_overlap(
        result["silent_audio_ranges_ms"], ranges,
    )
    return result


def _touch_live_processing_heartbeat(job_pk: int, owner_id: str) -> bool:
    now = timezone.now()
    return bool(LiveLectureProcessingJob.objects.filter(
        pk=job_pk,
        state=LiveLectureProcessingJob.State.PROCESSING,
        owner_id=owner_id,
    ).update(heartbeat_at=now, updated_at=now))


def _process_live_lecture_revision_locked(session_id: str, revision: int, owner_id: str) -> dict:
    """Assemble exact TS sources, run pinned timing, and queue existing media jobs."""
    review_evidence = None
    timing_report = {}
    with transaction.atomic():
        job = LiveLectureProcessingJob.objects.select_for_update(of=("self",)).select_related(
            "session__schedule__meeting__course_offering", "lesson",
        ).filter(session_id=session_id, revision=revision).first()
        if job is None:
            return {"status": "ignored", "session_id": session_id, "revision": revision}
        session = job.session
        if job.revision < session.complete_revision:
            if job.state != LiveLectureProcessingJob.State.PUBLISHED:
                job.state = LiveLectureProcessingJob.State.FAILED
                job.stage = LIVE_SUPERSEDED_STAGE
                job.progress_percent = None
                job.error_code = LIVE_SUPERSEDED_ERROR
                job.save(update_fields=[
                    "state", "stage", "progress_percent", "error_code", "updated_at",
                ])
                return {
                    "status": "failed", "reason": LIVE_SUPERSEDED_ERROR,
                    "session_id": session_id, "revision": revision,
                }
            return {"status": "ignored", "session_id": session_id, "revision": revision}
        if job.state == LiveLectureProcessingJob.State.PROCESSING:
            if job.media_jobs.exists():
                return {"status": "already_queued", "session_id": session_id, "revision": revision}
            return {"status": "already_processing", "session_id": session_id, "revision": revision}
        if job.state != LiveLectureProcessingJob.State.QUEUED:
            return {"status": "ignored", "session_id": session_id, "revision": revision}
        if not settings.LIVE_STREAMING_DEPLOYMENT_ENABLED:
            job.state = LiveLectureProcessingJob.State.WAITING_FOR_SOURCES
            job.stage = "deployment_gate_closed"
            job.progress_percent = None
            job.error_code = ""
            job.owner_id = ""
            job.heartbeat_at = None
            job.save(update_fields=[
                "state", "stage", "progress_percent", "error_code", "owner_id",
                "heartbeat_at", "updated_at",
            ])
            return {"status": "disabled", "session_id": session_id, "revision": revision}
        if not session.schedule.lesson_id or not session.schedule.intended_parts:
            job.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            job.stage = "mapping_required"
            job.error_code = "live_mapping_required"
            job.owner_id = ""
            job.heartbeat_at = None
            job.save(update_fields=["state", "stage", "error_code", "owner_id", "heartbeat_at", "updated_at"])
            return {"status": "review_required", "reason": job.error_code}
        if job.lesson_id != session.schedule.lesson_id or job.part_ids != session.schedule.intended_parts:
            job.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            job.stage = "mapping_changed"
            job.error_code = "live_mapping_changed"
            job.owner_id = ""
            job.heartbeat_at = None
            job.save(update_fields=["state", "stage", "error_code", "owner_id", "heartbeat_at", "updated_at"])
            return {"status": "review_required", "reason": job.error_code}
        actual_duration_ms = (session.complete_manifest or {}).get("actual_duration_ms")
        if (
            isinstance(actual_duration_ms, int)
            and actual_duration_ms > live_media_limits()["max_duration"] * 1000
        ):
            job.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            job.stage = "duration_limit"
            job.progress_percent = None
            job.error_code = "live_processing_duration_limit"
            job.owner_id = ""
            job.heartbeat_at = None
            job.save(update_fields=[
                "state", "stage", "progress_percent", "error_code", "owner_id",
                "heartbeat_at", "updated_at",
            ])
            return {"status": "review_required", "reason": job.error_code}
        if job.lesson.status != PublicationStatus.DRAFT:
            job.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            job.stage = "lesson_not_draft"
            job.error_code = "live_lesson_not_draft"
            job.owner_id = ""
            job.heartbeat_at = None
            job.save(update_fields=["state", "stage", "error_code", "owner_id", "heartbeat_at", "updated_at"])
            return {"status": "review_required", "reason": job.error_code}
        now = timezone.now()
        job.state = LiveLectureProcessingJob.State.PROCESSING
        job.stage = "source_assembly"
        job.progress_percent = 5
        job.error_code = ""
        job.owner_id = owner_id
        job.heartbeat_at = now
        job.attempt_count = (job.attempt_count or 0) + 1
        job.save(update_fields=[
            "state", "stage", "progress_percent", "error_code", "owner_id",
            "heartbeat_at", "attempt_count", "updated_at",
        ])

    try:
        entries, review_evidence = _media_sources(session, job)
        if not _touch_live_processing_heartbeat(job.pk, owner_id):
            return {"status": "ignored", "session_id": session_id, "revision": revision}
        source_size = sum(entry[4] for entry in entries)
        limits = live_media_limits()
        if source_size <= 0 or source_size > limits["max_source_size"]:
            raise LiveProcessingError("live_source_size_out_of_range", review=True)
        media_root = Path(settings.MEDIA_WORK_DIR)
        media_root.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(media_root).free
        normalize_timestamps = any(entry[7] for entry in entries)
        required_free_bytes = source_size * (2 if normalize_timestamps else 1) + limits["minimum_free_disk_bytes"]
        if free_bytes < required_free_bytes:
            raise LiveProcessingError("live_media_storage_pressure", review=True)
        source_directory = media_root / "live-source" / str(session_id)
        source_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if source_directory.is_symlink():
            raise LiveProcessingError("live_source_path_invalid", review=True)
        source_path = source_directory / f"r{revision}.ts"
        if normalize_timestamps:
            source_size_written, source_digest = remux_muxed_sources(
                [(entry[2], entry[1] - entry[0]) for entry in entries],
                source_path,
                timeout_seconds=limits["remux_timeout"],
            )
        else:
            source_size_written, source_digest = concatenate_muxed_sources(
                [entry[2] for entry in entries], source_path,
            )
        if not normalize_timestamps and source_size_written != source_size:
            raise LiveProcessingError("live_source_size_mismatch", review=True)
        if job.reviewed_at and job.source_sha256 and source_digest != job.source_sha256:
            raise LiveProcessingError("live_source_changed_after_review", review=True)
        if not LiveLectureProcessingJob.objects.filter(
            pk=job.pk,
            state=LiveLectureProcessingJob.State.PROCESSING,
            owner_id=owner_id,
        ).update(
            source_path=str(source_path),
            source_size_bytes=source_size_written,
            source_sha256=source_digest,
            heartbeat_at=timezone.now(),
            updated_at=timezone.now(),
        ):
            return {"status": "ignored", "session_id": session_id, "revision": revision}
        if not _touch_live_processing_heartbeat(job.pk, owner_id):
            return {"status": "ignored", "session_id": session_id, "revision": revision}
        from .media_processing import probe_source

        probe = probe_source(
            str(source_path),
            "video",
            max_duration_seconds=limits["max_duration"],
            timeout_seconds=limits["job_timeout"],
        )
        if not probe.has_video or not probe.has_audio or not probe.duration:
            if review_evidence.get("missing_audio_ranges_ms") and not probe.has_audio:
                raise LiveProcessingError("live_missing_audio_review_required", review=True)
            raise LiveProcessingError("live_muxed_av_required", review=True)
        if abs(round(probe.duration * 1000) - session.complete_manifest["actual_duration_ms"]) > 1000:
            raise LiveProcessingError("live_source_duration_mismatch", review=True)

        manual_review_requested = bool(job.approved_keep_ranges_ms)
        saved_auto_timing = None
        if (
            not manual_review_requested
            and job.source_sha256 == source_digest
            and isinstance(job.timing_report, dict)
            and isinstance(job.review_evidence, dict)
        ):
            saved_validation = job.timing_report.get("validation")
            saved_ranges = _normalized_keep_ranges(
                job.review_evidence.get("kept_ranges_ms"),
                session.actual_elapsed_ms,
            )
            if (
                isinstance(saved_validation, dict)
                and saved_validation.get("auto_process") is True
                and saved_ranges
                and len(saved_ranges) == len(job.part_ids or [])
                and not job.review_evidence.get("manual_reviewed")
            ):
                saved_auto_timing = (dict(job.timing_report), saved_ranges)

        if manual_review_requested:
            ranges = _normalized_keep_ranges(job.approved_keep_ranges_ms, session.actual_elapsed_ms)
            if not ranges or len(ranges) != len(job.part_ids or []) or not job.reviewed_at:
                raise LiveProcessingError("approved_live_ranges_invalid", review=True)
            review_evidence = _live_evidence_with_ranges(
                review_evidence, ranges, manual_reviewed=True,
            )
            if review_evidence["missing_audio_in_kept_range"]:
                raise LiveProcessingError("live_missing_audio_in_kept_range", review=True)
            if review_evidence["silent_audio_in_kept_range"]:
                raise LiveProcessingError("live_silent_audio_in_kept_range", review=True)
            timing_report = dict(job.timing_report or {})
            timing_report["manual_review"] = {
                "reviewed_at_utc": job.reviewed_at.isoformat().replace("+00:00", "Z"),
                "reviewed_by_id": str(job.reviewed_by_id) if job.reviewed_by_id else None,
                "approved_keep_ranges_ms": ranges,
                "source_quality_gate": "admin_approved",
            }
            timing_report["review_evidence"] = review_evidence
        elif saved_auto_timing is not None:
            timing_report, ranges = saved_auto_timing
            review_evidence = _live_evidence_with_ranges(
                review_evidence, ranges, manual_reviewed=False,
            )
            timing_report["review_evidence"] = review_evidence
        else:
            if not _touch_live_processing_heartbeat(job.pk, owner_id):
                return {"status": "ignored", "session_id": session_id, "revision": revision}
            result = analyze_audio("ffmpeg", source_path, probe.duration, source_path.parent, f"live-{session_id}")
            from .live_timing.deterministic_timing import validate_deterministic_timing

            validation = validate_deterministic_timing(result)
            timing_report = _timing_report(result, validation)
            ranges = []
            if validation.auto_process and result.start.value_seconds is not None and result.end.value_seconds is not None:
                if result.break_start.value_seconds is not None and result.break_end.value_seconds is not None:
                    ranges = [
                        [round(result.start.value_seconds * 1000), round(result.break_start.value_seconds * 1000)],
                        [round(result.break_end.value_seconds * 1000), round(result.end.value_seconds * 1000)],
                    ]
                else:
                    ranges = [[round(result.start.value_seconds * 1000), round(result.end.value_seconds * 1000)]]
            ranges = _normalized_keep_ranges(ranges, session.actual_elapsed_ms)
            review_evidence = _live_evidence_with_ranges(
                review_evidence, ranges, manual_reviewed=False,
            )
            timing_report["review_evidence"] = review_evidence

        now = timezone.now()
        persisted = LiveLectureProcessingJob.objects.filter(
            pk=job.pk,
            state=LiveLectureProcessingJob.State.PROCESSING,
            owner_id=owner_id,
        ).update(
            source_path=str(source_path),
            source_size_bytes=source_size_written,
            source_sha256=source_digest,
            timing_version=DETERMINISTIC_TIMING_VERSION,
            timing_source_sha256=UPSTREAM_SOURCE_BLOBS["deterministic_timing.py"],
            timing_report=timing_report,
            review_evidence=review_evidence,
            heartbeat_at=now,
            updated_at=now,
        )
        if not persisted:
            return {"status": "ignored", "session_id": session_id, "revision": revision}

        if not manual_review_requested:
            review_reason = None
            review_stage = None
            if not ranges or len(ranges) != len(job.part_ids or []):
                review_reason, review_stage = "live_timing_review_required", "timing_review"
            elif review_evidence["missing_audio_ranges_ms"]:
                review_reason, review_stage = "live_missing_audio_review_required", "missing_audio_review"
            elif review_evidence["black_video_in_kept_range"]:
                review_reason, review_stage = "live_black_video_review_required", "source_quality_review"
            elif review_evidence["silent_audio_in_kept_range"]:
                review_reason, review_stage = "live_silent_audio_review_required", "source_quality_review"
            if review_reason:
                if _session_complete_revision(session.pk) > job.revision:
                    if not LiveLectureProcessingJob.objects.filter(
                        pk=job.pk,
                        state=LiveLectureProcessingJob.State.PROCESSING,
                        owner_id=owner_id,
                    ).update(
                        state=LiveLectureProcessingJob.State.FAILED,
                        stage=LIVE_SUPERSEDED_STAGE,
                        progress_percent=None,
                        error_code=LIVE_SUPERSEDED_ERROR,
                        updated_at=timezone.now(),
                    ):
                        return {"status": "ignored", "session_id": session_id, "revision": revision}
                    return {
                        "status": "failed", "reason": LIVE_SUPERSEDED_ERROR,
                        "session_id": session_id, "revision": revision,
                    }
                if not LiveLectureProcessingJob.objects.filter(
                    pk=job.pk,
                    state=LiveLectureProcessingJob.State.PROCESSING,
                    owner_id=owner_id,
                ).update(
                    state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
                    stage=review_stage,
                    progress_percent=100,
                    error_code=review_reason,
                    updated_at=timezone.now(),
                ):
                    return {"status": "ignored", "session_id": session_id, "revision": revision}
                return {"status": "review_required", "reason": review_reason}

        # Manual ranges are accepted only after an explicit admin save and queue
        # action. Automatic ranges came only from the pinned core's auto gate.
        if job.approved_keep_ranges_ms:
            ranges = _normalized_keep_ranges(job.approved_keep_ranges_ms, session.actual_elapsed_ms)
            if not ranges or len(ranges) != len(job.part_ids or []) or not job.reviewed_at:
                raise LiveProcessingError("approved_live_ranges_invalid", review=True)
        from .automation_api import _automation_user, _canonical_folder

        user = _automation_user()
        folder = _canonical_folder(session.schedule.meeting)
        with transaction.atomic():
            locked = LiveLectureProcessingJob.objects.select_for_update().get(pk=job.pk)
            session_complete_revision = LiveLectureSession.objects.select_for_update(
                of=("self",),
            ).filter(pk=session.pk).values_list("complete_revision", flat=True).first() or 0
            if locked.revision < session_complete_revision:
                if locked.state != LiveLectureProcessingJob.State.PUBLISHED:
                    locked.state = LiveLectureProcessingJob.State.FAILED
                    locked.stage = LIVE_SUPERSEDED_STAGE
                    locked.progress_percent = None
                    locked.error_code = LIVE_SUPERSEDED_ERROR
                    locked.save(update_fields=[
                        "state", "stage", "progress_percent", "error_code", "updated_at",
                    ])
                    return {
                        "status": "failed", "reason": LIVE_SUPERSEDED_ERROR,
                        "session_id": session_id, "revision": revision,
                    }
                return {"status": "ignored", "session_id": session_id, "revision": revision}
            if (
                locked.state != LiveLectureProcessingJob.State.PROCESSING
                or locked.owner_id != owner_id
            ):
                return {"status": "ignored", "session_id": session_id, "revision": revision}
            if locked.media_jobs.exists():
                locked.stage = "media_processing"
                locked.progress_percent = 55
                locked.save(update_fields=["stage", "progress_percent", "updated_at"])
                return {"status": "already_queued", "session_id": session_id, "revision": revision}
            locked.source_path = str(source_path)
            locked.source_size_bytes = source_size_written
            locked.source_sha256 = source_digest
            locked.timing_version = DETERMINISTIC_TIMING_VERSION
            locked.timing_source_sha256 = UPSTREAM_SOURCE_BLOBS["deterministic_timing.py"]
            locked.timing_report = timing_report
            locked.review_evidence = review_evidence
            locked.heartbeat_at = now
            created_jobs = []
            now = timezone.now()
            for index, (part_id, interval) in enumerate(zip(locked.part_ids, ranges), start=1):
                start_ms, end_ms = interval
                child_job, created = MediaProcessingJob.objects.get_or_create(
                    live_processing_job=locked,
                    part_id=part_id,
                    defaults={
                        "public_id": uuid.uuid4(),
                        "created_by": user,
                        "requested_folder": folder,
                        "original_filename": f"live-{session_id}-r{revision}-p{index}.ts",
                        "output_base_name": safe_output_base_name(
                            f"{locked.lesson.name}_live_{str(session_id)[:8]}_r{revision}_part_{index}"
                        ),
                        "source_kind": "video",
                        "source_key": f"live-v2/{session_id}/r{revision}/p{index}",
                        "source_size": source_size_written,
                        "source_sha256": source_digest,
                        "lesson": locked.lesson,
                        "live_part_start_ms": start_ms,
                        "live_part_end_ms": end_ms,
                        "attachment_status": MediaAttachmentStatus.PENDING,
                        "upload_ack_deadline_at": now + timedelta(hours=24),
                        "staging_expires_at": now + timedelta(hours=72),
                    },
                )
                if not created and (
                    child_job.live_part_start_ms != start_ms
                    or child_job.live_part_end_ms != end_ms
                ):
                    raise LiveProcessingError("live_media_job_conflict", review=True)
                if created:
                    # This child uses the existing worker path but its source is
                    # local to the private media volume; no redundant R2 source.
                    _queue_locked_job(child_job, acknowledged_at=now)
                    created_jobs.append(child_job)
            locked.state = LiveLectureProcessingJob.State.PROCESSING
            locked.stage = "media_processing"
            locked.progress_percent = 55
            locked.error_code = ""
            locked.heartbeat_at = now
            locked.save(update_fields=[
                "source_path", "source_size_bytes", "source_sha256", "timing_version",
                "timing_source_sha256", "timing_report", "review_evidence",
                "state", "stage", "progress_percent", "error_code", "heartbeat_at",
                "updated_at",
            ])
            for child in created_jobs:
                schedule_media_job_after_commit(child.public_id)
        return {"status": "queued", "session_id": session_id, "revision": revision}
    except LiveProcessingError as exc:
        now = timezone.now()
        fields = {
            "state": (
                LiveLectureProcessingJob.State.REVIEW_REQUIRED
                if exc.review
                else LiveLectureProcessingJob.State.FAILED
            ),
            "stage": "source_review" if exc.review else "source_assembly",
            "progress_percent": None,
            "error_code": exc.code,
            "updated_at": now,
        }
        if job.revision < _session_complete_revision(session.pk):
            fields.update({
                "state": LiveLectureProcessingJob.State.FAILED,
                "stage": LIVE_SUPERSEDED_STAGE,
                "error_code": LIVE_SUPERSEDED_ERROR,
            })
        if review_evidence is not None:
            fields["review_evidence"] = review_evidence
        updated = LiveLectureProcessingJob.objects.filter(
            pk=job.pk,
            state=LiveLectureProcessingJob.State.PROCESSING,
            owner_id=owner_id,
        ).update(**fields)
        if not updated:
            return {"status": "ignored", "session_id": session_id, "revision": revision}
        return {"status": "review_required" if exc.review else "failed", "reason": exc.code}
    except Exception:
        fields = {
            "state": LiveLectureProcessingJob.State.FAILED,
            "stage": "processing",
            "progress_percent": None,
            "error_code": "live_processing_failed",
            "updated_at": timezone.now(),
        }
        if job.revision < _session_complete_revision(session.pk):
            fields.update({
                "stage": LIVE_SUPERSEDED_STAGE,
                "error_code": LIVE_SUPERSEDED_ERROR,
            })
        if review_evidence is not None:
            fields["review_evidence"] = review_evidence
        LiveLectureProcessingJob.objects.filter(
            pk=job.pk,
            state=LiveLectureProcessingJob.State.PROCESSING,
            owner_id=owner_id,
        ).update(**fields)
        raise


def process_live_lecture_revision(session_id: str, revision: int) -> dict:
    descriptor = try_acquire_live_v2_lock()
    if descriptor is None:
        return {"status": "deferred", "session_id": session_id, "revision": revision}
    try:
        return _process_live_lecture_revision_locked(
            session_id, revision, _live_processing_owner(),
        )
    finally:
        release_live_v2_lock(descriptor)


def remote_processing_status(job: LiveLectureProcessingJob | None, session: LiveLectureSession, requested_sources: list[dict]) -> dict:
    revision = max(session.complete_revision, 1)
    if job is None:
        mapping = bool(session.complete_revision and session.schedule.lesson_id and session.schedule.intended_parts)
        state = LiveLectureProcessingJob.State.REVIEW_REQUIRED if session.complete_revision and not mapping else LiveLectureProcessingJob.State.WAITING_FOR_SOURCES
        return {
            "revision": revision, "job_id": None, "state": state,
            "stage": "mapping_required" if session.complete_revision and not mapping else None,
            "progress_percent": None, "error_code": "live_mapping_required" if session.complete_revision and not mapping else None,
            "requested_sources": requested_sources, "publication_receipt": None,
        }
    if job.state != LiveLectureProcessingJob.State.PUBLISHED and job.revision < session.complete_revision:
        return {
            "revision": job.revision,
            "job_id": str(job.job_id),
            "state": LiveLectureProcessingJob.State.FAILED,
            "stage": LIVE_SUPERSEDED_STAGE,
            "progress_percent": None,
            "error_code": LIVE_SUPERSEDED_ERROR,
            "requested_sources": requested_sources,
            "publication_receipt": None,
        }
    children = list(job.media_jobs.only("status", "phase", "progress", "attachment_status", "error_code"))
    state, stage, progress = job.state, job.stage or None, job.progress_percent
    status_error_code = job.error_code or None
    receipt = job.publication_receipt if isinstance(job.publication_receipt, dict) else None
    published_receipt_valid = bool(
        job.state == LiveLectureProcessingJob.State.PUBLISHED
        and publication_receipt_published_at(
            receipt,
            revision=job.revision,
            lesson_id=job.lesson_id,
            part_ids=job.part_ids,
        ) is not None
    )
    if published_receipt_valid:
        state, stage, progress = LiveLectureProcessingJob.State.PUBLISHED, "published", 100
    elif job.state == LiveLectureProcessingJob.State.PUBLISHED:
        state, stage, progress = LiveLectureProcessingJob.State.REVIEW_REQUIRED, "publication_receipt_invalid", None
        status_error_code = "live_publication_receipt_invalid"
    elif children:
        failed = any(child.status == MediaProcessingStatus.FAILED for child in children)
        succeeded = all(
            child.status == MediaProcessingStatus.SUCCEEDED
            and child.attachment_status == MediaAttachmentStatus.ATTACHED
            for child in children
        )
        if failed:
            state, stage, progress = LiveLectureProcessingJob.State.FAILED, "media_failed", None
            failed_child = next(child for child in children if child.status == MediaProcessingStatus.FAILED)
            status_error_code = failed_child.error_code or "media_processing_failed"
        elif succeeded:
            blocker_stages = {
                "academic_backup_required",
                "academic_backup_unconfigured",
                "academic_backup_invalid_destination",
                "academic_backup_copy_failed",
                "academic_backup_hash_mismatch",
                "academic_backup_size_mismatch",
                "academic_backup_manifest_mismatch",
                "academic_backup_manifest_invalid",
                "academic_backup_output_invalid",
                "academic_backup_receipt_stale",
                "academic_backup_failed",
                "r2_receipt_invalid",
                "publication_ready",
                "publication_failed",
                "published",
                "publication_receipt_invalid",
            }
            if job.state not in {
                LiveLectureProcessingJob.State.REVIEW_REQUIRED,
                LiveLectureProcessingJob.State.FAILED,
            } or stage not in blocker_stages:
                # Encoding/attachment are not publication and do not prove an
                # academic backup. Keep the mapped lesson hidden as a draft.
                state, stage, progress = LiveLectureProcessingJob.State.REVIEW_REQUIRED, "academic_backup_required", 100
        else:
            state = LiveLectureProcessingJob.State.PROCESSING
            current = next((child for child in children if child.status != MediaProcessingStatus.SUCCEEDED), None)
            stage = current.phase if current else "media_processing"
            progress = round(sum(child.progress for child in children) / len(children))
    return {
        "revision": job.revision,
        "job_id": str(job.job_id),
        "state": state,
        "stage": stage,
        "progress_percent": progress,
        "error_code": status_error_code,
        "requested_sources": requested_sources,
        "publication_receipt": receipt if published_receipt_valid else None,
    }
