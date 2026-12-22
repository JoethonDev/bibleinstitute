"""V2-only bridge from verified muxed fragments to the existing media worker."""

from __future__ import annotations

import hashlib
import fcntl
import os
import stat
import shutil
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
    media_limits,
    claim_attachment_retry,
    safe_output_base_name,
    schedule_attachment_retry_after_commit,
    schedule_media_job_after_commit,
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
    previous_generation = None
    for fragment in fragments:
        path = fragment_storage_path(session.session_id, fragment.sequence)
        if not _stored_file_matches(path, size_bytes=fragment.size_bytes, digest=fragment.sha256):
            raise LiveProcessingError("live_fragment_storage_corrupt", review=True)
        if fragment.video_origin != "camera" or fragment.audio_origin != "m-track":
            raise LiveProcessingError("live_source_quality_review", review=True)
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
        if metadata.get("audio_origin") != "m-track" or metadata.get("video_origin") != "camera":
            raise LiveProcessingError("live_repair_source_quality_review", review=True)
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
        if job is None or job.state != LiveLectureProcessingJob.State.QUEUED:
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
        limits = media_limits()
        if source_size <= 0 or source_size > limits["max_source_size"]:
            raise LiveProcessingError("live_source_size_out_of_range", review=True)
        media_root = Path(settings.MEDIA_WORK_DIR)
        media_root.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(media_root).free
        if free_bytes < source_size + 10 * 1024**3:
            raise LiveProcessingError("live_media_storage_pressure", review=True)
        source_directory = media_root / "live-source" / str(session_id)
        source_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if source_directory.is_symlink():
            raise LiveProcessingError("live_source_path_invalid", review=True)
        source_path = source_directory / f"r{revision}.ts"
        normalize_timestamps = any(entry[7] for entry in entries)
        if normalize_timestamps:
            source_size_written, source_digest = remux_muxed_sources(
                [(entry[2], entry[1] - entry[0]) for entry in entries],
                source_path,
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

        probe = probe_source(str(source_path), "video")
        if not probe.has_video or not probe.has_audio or not probe.duration:
            raise LiveProcessingError("live_muxed_av_required", review=True)
        if abs(round(probe.duration * 1000) - session.complete_manifest["actual_duration_ms"]) > 1000:
            raise LiveProcessingError("live_source_duration_mismatch", review=True)

        if job.timing_report and job.approved_keep_ranges_ms:
            timing_report = job.timing_report
            ranges = _normalized_keep_ranges(job.approved_keep_ranges_ms, session.actual_elapsed_ms)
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
        current_app.send_task(_task_name(), args=[session_id, revision], queue="media", countdown=5)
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
            "progress_percent": None, "requested_sources": requested_sources, "publication_receipt": None,
        }
    children = list(job.media_jobs.only("status", "phase", "progress", "attachment_status"))
    state, stage, progress = job.state, job.stage or None, job.progress_percent
    if children:
        failed = any(child.status == MediaProcessingStatus.FAILED for child in children)
        succeeded = all(
            child.status == MediaProcessingStatus.SUCCEEDED
            and child.attachment_status == MediaAttachmentStatus.ATTACHED
            for child in children
        )
        if failed:
            state, stage, progress = LiveLectureProcessingJob.State.FAILED, "media_failed", None
        elif succeeded:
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
        "requested_sources": requested_sources,
        "publication_receipt": job.publication_receipt,
    }
