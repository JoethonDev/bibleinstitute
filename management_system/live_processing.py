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

from .live_streaming import _stored_file_matches, fragment_storage_path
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


def queue_live_processing_job(job_id: int, user=None) -> bool:
    """Queue an explicitly reviewed timing range once, from the admin action."""
    with transaction.atomic():
        job = LiveLectureProcessingJob.objects.select_for_update().select_related("session", "lesson").get(pk=job_id)
        if job.state not in {LiveLectureProcessingJob.State.REVIEW_REQUIRED, LiveLectureProcessingJob.State.FAILED}:
            return False
        if job.media_jobs.exists():
            raise LiveProcessingError("live_media_jobs_have_separate_retry", review=True)
        ranges = _normalized_keep_ranges(job.approved_keep_ranges_ms, job.session.actual_elapsed_ms)
        if not ranges or len(ranges) != len(job.part_ids or []):
            raise LiveProcessingError("approved_live_ranges_invalid", review=True)
        job.reviewed_at = timezone.now()
        if user is not None:
            job.reviewed_by = user
        job.state = LiveLectureProcessingJob.State.QUEUED
        job.stage = "manual_review_retry"
        job.progress_percent = 0
        job.error_code = ""
        job.save(update_fields=["reviewed_at", "reviewed_by", "state", "stage", "progress_percent", "error_code", "updated_at"])
        transaction.on_commit(lambda sid=str(job.session_id), rev=job.revision: _dispatch(sid, rev))
        return True


def retry_live_media_job(job_id: int) -> bool:
    """Manually retry one existing live child using standard worker entrypoints."""
    with transaction.atomic():
        job = MediaProcessingJob.objects.select_for_update().select_related("live_processing_job").get(pk=job_id)
        if not job.live_processing_job_id:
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
        if (
            parent.state == LiveLectureProcessingJob.State.PUBLISHED
            and isinstance(parent.publication_receipt, dict)
        ):
            return True
        children = list(parent.media_jobs.order_by("part_id", "pk"))
        expected_parts = parent.part_ids if isinstance(parent.part_ids, list) else []
        actual_parts = [child.part_id for child in children]
        if (
            not expected_parts
            or len(expected_parts) not in {1, 2}
            or len(actual_parts) != len(expected_parts)
            or set(actual_parts) != set(expected_parts)
            or any(child.lesson_id != parent.lesson_id for child in children)
            or any(
                child.status != MediaProcessingStatus.SUCCEEDED
                or child.attachment_status != MediaAttachmentStatus.ATTACHED
                for child in children
            )
        ):
            return False
        keys = sorted({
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
        if not keys:
            return False
        key_digest = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()
        if isinstance(parent.academic_backup_receipt, dict):
            if parent.academic_backup_receipt.get("output_keys_sha256") != key_digest:
                parent.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
                parent.stage = "academic_backup_failed"
                parent.error_code = "live_backup_source_revision_changed"
                parent.save(update_fields=["state", "stage", "error_code", "updated_at"])
                return False
            return True
        now = timezone.now()
        parent.r2_verified_receipt = {
            "version": 1,
            "revision": parent.revision,
            "lesson_id": str(parent.lesson_id),
            "part_ids": list(parent.part_ids or []),
            "media_job_ids": [str(child.public_id) for child in children],
            "output_object_count": len(keys),
            "output_keys_sha256": key_digest,
            "verification_method": "existing media worker upload_output_file HEAD check",
            "verified_at_utc": now.isoformat().replace("+00:00", "Z"),
        }
        parent.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
        parent.stage = "academic_backup_required"
        parent.progress_percent = 100
        parent.error_code = ""
        parent.save(update_fields=[
            "r2_verified_receipt", "state", "stage", "progress_percent", "error_code", "updated_at",
        ])
        return True


def schedule_live_backup_and_publication(processing_job_id: int) -> None:
    """Queue bounded backup verification after the child rows commit."""
    transaction.on_commit(lambda job_id=processing_job_id: current_app.send_task(
        "management_system.media_tasks.backup_live_outputs",
        args=[job_id],
        queue="media",
    ))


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


def backup_and_publish_live_outputs(processing_job_id: int) -> bool:
    """Copy each verified object to the explicit academic backup and publish."""
    parent = LiveLectureProcessingJob.objects.select_related("lesson").filter(pk=processing_job_id).first()
    if parent is None:
        return False
    if parent.state == LiveLectureProcessingJob.State.PUBLISHED and parent.publication_receipt:
        return True
    expected_parts = parent.part_ids if isinstance(parent.part_ids, list) else []
    children = list(parent.media_jobs.order_by("part_id", "pk"))
    if (
        not isinstance(parent.r2_verified_receipt, dict)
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
        return False
    keys = sorted({
        key
        for child in children
        for key in [*(child.output_keys or []), child.manifest_key, child.audio_manifest_key, child.download_key]
        if isinstance(key, str) and key
    })
    key_digest = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()
    if (
        not keys
        or parent.r2_verified_receipt.get("revision") != parent.revision
        or parent.r2_verified_receipt.get("lesson_id") != str(parent.lesson_id)
        or parent.r2_verified_receipt.get("part_ids") != expected_parts
        or parent.r2_verified_receipt.get("output_keys_sha256") != key_digest
    ):
        return False
    destination_bucket = str(getattr(settings, "LIVE_ACADEMIC_MEDIA_BACKUP_BUCKET", "") or "").strip()
    if not destination_bucket:
        LiveLectureProcessingJob.objects.filter(pk=parent.pk).exclude(
            state=LiveLectureProcessingJob.State.PUBLISHED
        ).update(
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="academic_backup_unconfigured",
            error_code="live_academic_backup_unconfigured",
            updated_at=timezone.now(),
        )
        return False
    try:
        receipt = _backup_output_objects(parent, keys, destination_bucket)
        with transaction.atomic():
            locked = LiveLectureProcessingJob.objects.select_for_update().get(pk=parent.pk)
            if (
                locked.state == LiveLectureProcessingJob.State.PUBLISHED
                and isinstance(locked.publication_receipt, dict)
            ):
                return True
            if (
                locked.revision != receipt["revision"]
                or locked.lesson_id != parent.lesson_id
                or locked.part_ids != expected_parts
                or not locked.r2_verified_receipt
                or locked.r2_verified_receipt.get("output_keys_sha256") != key_digest
                or locked.revision != parent.revision
            ):
                raise LiveProcessingError("live_backup_receipt_stale", review=True)
            locked.academic_backup_receipt = receipt
            locked.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            locked.stage = "publication_ready"
            locked.error_code = ""
            locked.save(update_fields=[
                "academic_backup_receipt", "state", "stage", "error_code", "updated_at",
            ])
    except Exception:
        LiveLectureProcessingJob.objects.filter(pk=parent.pk).exclude(
            state=LiveLectureProcessingJob.State.PUBLISHED
        ).update(
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="academic_backup_failed",
            error_code="live_academic_backup_failed",
            updated_at=timezone.now(),
        )
        return False
    try:
        publish_live_lesson(children[0].pk)
        return True
    except Exception:
        LiveLectureProcessingJob.objects.filter(pk=parent.pk).exclude(
            state=LiveLectureProcessingJob.State.PUBLISHED
        ).update(
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="publication_failed",
            error_code="live_publication_failed",
            updated_at=timezone.now(),
        )
        return False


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
    schedule = session.schedule
    if not schedule.lesson_id or not schedule.intended_parts:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).exclude(
            state__in=[LiveLectureProcessingJob.State.PUBLISHED, LiveLectureProcessingJob.State.PROCESSING]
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
            state=LiveLectureProcessingJob.State.PUBLISHED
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
            state__in=[LiveLectureProcessingJob.State.PUBLISHED, LiveLectureProcessingJob.State.PROCESSING]
        ).update(
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="source_unavailable",
            progress_percent=None,
            error_code="live_source_unavailable",
            updated_at=timezone.now(),
        )
    elif not ready:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).exclude(
            state__in=[LiveLectureProcessingJob.State.PUBLISHED, LiveLectureProcessingJob.State.PROCESSING]
        ).update(
            state=LiveLectureProcessingJob.State.WAITING_FOR_SOURCES,
            stage="source_recovery",
            progress_percent=None,
            updated_at=timezone.now(),
        )
    elif not settings.LIVE_STREAMING_DEPLOYMENT_ENABLED:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).exclude(
            state__in=[LiveLectureProcessingJob.State.PUBLISHED, LiveLectureProcessingJob.State.PROCESSING]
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


def _media_sources(session: LiveLectureSession, job: LiveLectureProcessingJob) -> list[tuple[int, int, Path, str, int, str, str, bool]]:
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
    approved_ranges = _normalized_keep_ranges(job.approved_keep_ranges_ms, session.actual_elapsed_ms)
    manual_reviewed = bool(job.reviewed_at and approved_ranges)
    previous_generation = None
    for fragment in fragments:
        path = fragment_storage_path(session.session_id, fragment.sequence)
        if not _stored_file_matches(path, size_bytes=fragment.size_bytes, digest=fragment.sha256):
            raise LiveProcessingError("live_fragment_storage_corrupt", review=True)
        if fragment.video_origin not in {"camera", "black"}:
            raise LiveProcessingError("live_source_quality_review", review=True)
        if fragment.audio_origin == "missing":
            raise LiveProcessingError("live_audio_missing_requires_repair", review=True)
        if fragment.audio_origin not in {"m-track", "silence"}:
            raise LiveProcessingError("live_source_quality_review", review=True)
        if fragment.video_origin == "black" and not manual_reviewed:
            raise LiveProcessingError("live_black_video_requires_review", review=True)
        if fragment.audio_origin == "silence" and not manual_reviewed:
            raise LiveProcessingError("live_source_quality_review", review=True)
        if fragment.audio_origin == "silence" and any(
            start < fragment.end_ms and end > fragment.start_ms
            for start, end in approved_ranges
        ):
            raise LiveProcessingError("live_silent_audio_in_kept_range", review=True)
        entries.append((
            fragment.start_ms, fragment.end_ms, path, fragment.sha256, fragment.size_bytes,
            fragment.video_origin, fragment.audio_origin,
            fragment.discontinuity or (
                previous_generation is not None and fragment.generation != previous_generation
            ),
        ))
        previous_generation = fragment.generation
    repairs = LiveLectureSourceRequest.objects.filter(
        session=session,
        revision=job.revision,
        source_kind=LiveLectureSourceRequest.SourceKind.MUXED_REPAIR,
        state=LiveLectureSourceRequest.State.RECEIVED,
    ).order_by("start_ms", "request_id")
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
        if audio_origin == "missing":
            raise LiveProcessingError("live_repair_audio_missing", review=True)
        if audio_origin not in {"m-track", "silence"}:
            raise LiveProcessingError("live_repair_source_quality_review", review=True)
        if video_origin == "black" and not manual_reviewed:
            raise LiveProcessingError("live_repair_black_video_requires_review", review=True)
        if audio_origin == "silence" and not manual_reviewed:
            raise LiveProcessingError("live_repair_silent_audio_requires_review", review=True)
        if audio_origin == "silence" and any(
            start < end_ms and end > start_ms
            for start, end in approved_ranges
        ):
            raise LiveProcessingError("live_silent_audio_in_kept_range", review=True)
        entries.append((
            start_ms, end_ms, path, repair.received_sha256, repair.received_size_bytes,
            metadata.get("video_origin", ""), metadata.get("audio_origin", ""), True,
        ))
    entries.sort(key=lambda entry: (entry[0], entry[1]))
    cursor = 0
    for start_ms, end_ms, *_ in entries:
        if start_ms != cursor or end_ms <= start_ms:
            raise LiveProcessingError("live_source_timeline_gap_or_overlap", review=True)
        cursor = end_ms
    if cursor != session.complete_manifest.get("actual_duration_ms"):
        raise LiveProcessingError("live_source_duration_mismatch", review=True)
    return entries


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


def _process_live_lecture_revision_locked(session_id: str, revision: int) -> dict:
    """Assemble exact TS sources, run pinned timing, and queue existing media jobs."""
    with transaction.atomic():
        job = LiveLectureProcessingJob.objects.select_for_update().select_related(
            "session__schedule__meeting__course_offering", "lesson",
        ).filter(session_id=session_id, revision=revision).first()
        if job is None or job.state not in {
            LiveLectureProcessingJob.State.QUEUED,
            LiveLectureProcessingJob.State.PROCESSING,
        }:
            return {"status": "ignored", "session_id": session_id, "revision": revision}
        session = job.session
        if not session.schedule.lesson_id or not session.schedule.intended_parts:
            job.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            job.stage = "mapping_required"
            job.error_code = "live_mapping_required"
            job.save(update_fields=["state", "stage", "error_code", "updated_at"])
            return {"status": "review_required", "reason": job.error_code}
        if job.lesson_id != session.schedule.lesson_id or job.part_ids != session.schedule.intended_parts:
            job.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            job.stage = "mapping_changed"
            job.error_code = "live_mapping_changed"
            job.save(update_fields=["state", "stage", "error_code", "updated_at"])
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
            job.save(update_fields=["state", "stage", "progress_percent", "error_code", "updated_at"])
            return {"status": "review_required", "reason": job.error_code}
        if job.lesson.status != PublicationStatus.DRAFT:
            job.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
            job.stage = "lesson_not_draft"
            job.error_code = "live_lesson_not_draft"
            job.save(update_fields=["state", "stage", "error_code", "updated_at"])
            return {"status": "review_required", "reason": job.error_code}
        job.state = LiveLectureProcessingJob.State.PROCESSING
        job.stage = "source_assembly"
        job.progress_percent = 5
        job.save(update_fields=["state", "stage", "progress_percent", "updated_at"])

    try:
        entries = _media_sources(session, job)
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
        from .media_processing import probe_source

        probe = probe_source(
            str(source_path),
            "video",
            max_duration_seconds=limits["max_duration"],
            timeout_seconds=limits["job_timeout"],
        )
        if not probe.has_video or not probe.has_audio or not probe.duration:
            raise LiveProcessingError("live_muxed_av_required", review=True)
        if abs(round(probe.duration * 1000) - session.complete_manifest["actual_duration_ms"]) > 1000:
            raise LiveProcessingError("live_source_duration_mismatch", review=True)

        if job.approved_keep_ranges_ms:
            ranges = _normalized_keep_ranges(job.approved_keep_ranges_ms, session.actual_elapsed_ms)
            if not ranges or not job.reviewed_at:
                raise LiveProcessingError("approved_live_ranges_invalid", review=True)
            timing_report = dict(job.timing_report or {})
            timing_report["manual_review"] = {
                "reviewed_at_utc": job.reviewed_at.isoformat().replace("+00:00", "Z"),
                "reviewed_by_id": str(job.reviewed_by_id) if job.reviewed_by_id else None,
                "approved_keep_ranges_ms": ranges,
                "source_quality_gate": "admin_approved",
            }
        else:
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
        if not ranges or len(ranges) != len(job.part_ids or []):
            LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
                source_path=str(source_path),
                source_size_bytes=source_size_written,
                source_sha256=source_digest,
                timing_version=DETERMINISTIC_TIMING_VERSION,
                timing_source_sha256=UPSTREAM_SOURCE_BLOBS["deterministic_timing.py"],
                timing_report=timing_report,
                state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
                stage="timing_review",
                progress_percent=100,
                error_code="live_timing_review_required",
                updated_at=timezone.now(),
            )
            return {"status": "review_required", "reason": "live_timing_review_required"}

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
            if locked.state != LiveLectureProcessingJob.State.PROCESSING:
                return {"status": "ignored", "session_id": session_id, "revision": revision}
            if locked.media_jobs.exists():
                locked.state = LiveLectureProcessingJob.State.PROCESSING
                locked.stage = "media_processing"
                locked.progress_percent = 55
                locked.save(update_fields=["state", "stage", "progress_percent", "updated_at"])
                return {"status": "already_queued", "session_id": session_id, "revision": revision}
            locked.source_path = str(source_path)
            locked.source_size_bytes = source_size_written
            locked.source_sha256 = source_digest
            locked.timing_version = DETERMINISTIC_TIMING_VERSION
            locked.timing_source_sha256 = UPSTREAM_SOURCE_BLOBS["deterministic_timing.py"]
            locked.timing_report = timing_report
            created_jobs = []
            now = timezone.now()
            for index, (part_id, interval) in enumerate(zip(locked.part_ids, ranges), start=1):
                start_ms, end_ms = interval
                job, created = MediaProcessingJob.objects.get_or_create(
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
                if not created and (job.live_part_start_ms != start_ms or job.live_part_end_ms != end_ms):
                    raise LiveProcessingError("live_media_job_conflict", review=True)
                if created:
                    # This child uses the existing worker path but its source is
                    # local to the private media volume; no redundant R2 source.
                    _queue_locked_job(job, acknowledged_at=now)
                    created_jobs.append(job)
            locked.state = LiveLectureProcessingJob.State.PROCESSING
            locked.stage = "media_processing"
            locked.progress_percent = 55
            locked.error_code = ""
            locked.save(update_fields=[
                "source_path", "source_size_bytes", "source_sha256", "timing_version",
                "timing_source_sha256", "timing_report", "state", "stage", "progress_percent",
                "error_code", "updated_at",
            ])
            for child in created_jobs:
                schedule_media_job_after_commit(child.public_id)
        return {"status": "queued", "session_id": session_id, "revision": revision}
    except LiveProcessingError as exc:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            state=(
                LiveLectureProcessingJob.State.REVIEW_REQUIRED
                if exc.review
                else LiveLectureProcessingJob.State.FAILED
            ),
            stage="source_review" if exc.review else "source_assembly",
            progress_percent=None,
            error_code=exc.code,
            updated_at=timezone.now(),
        )
        return {"status": "review_required" if exc.review else "failed", "reason": exc.code}
    except Exception:
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            state=LiveLectureProcessingJob.State.FAILED,
            stage="processing",
            progress_percent=None,
            error_code="live_processing_failed",
            updated_at=timezone.now(),
        )
        raise


def process_live_lecture_revision(session_id: str, revision: int) -> dict:
    descriptor = try_acquire_live_v2_lock()
    if descriptor is None:
        return {"status": "deferred", "session_id": session_id, "revision": revision}
    try:
        return _process_live_lecture_revision_locked(session_id, revision)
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
    children = list(job.media_jobs.only("status", "phase", "progress", "attachment_status", "error_code"))
    state, stage, progress = job.state, job.stage or None, job.progress_percent
    status_error_code = job.error_code or None
    receipt = job.publication_receipt if isinstance(job.publication_receipt, dict) else None
    published_receipt_valid = bool(
        job.state == LiveLectureProcessingJob.State.PUBLISHED
        and receipt
        and receipt.get("revision") == job.revision
        and receipt.get("lesson_id") == str(job.lesson_id)
        and receipt.get("part_ids") == job.part_ids
        and receipt.get("r2_verified") is True
        and receipt.get("academic_backup_verified") is True
        and isinstance(receipt.get("published_at_utc"), str)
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
            if stage not in {
                "academic_backup_required",
                "academic_backup_unconfigured",
                "academic_backup_failed",
                "publication_ready",
                "publication_failed",
                "published",
                "publication_receipt_invalid",
            }:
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
