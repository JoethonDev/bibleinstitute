"""Focused live V2 backup, recovery, concurrency and fixture tests."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import tempfile
import threading
import uuid
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID

from django.db import close_old_connections, connection
from django.test import (
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.utils import timezone

from management_system.live_processing import (
    LiveProcessingError,
    _backup_output_objects,
    backup_and_publish_live_outputs,
    process_live_lecture_revision,
    record_verified_r2_outputs,
    retry_failed_live_processing_job,
    schedule_live_backup_and_publication,
    release_live_v2_lock,
    try_acquire_live_v2_lock,
)
from management_system.live_streaming import (
    LiveLectureError,
    academic_backup_receipt_valid,
    ingest_fragment,
    live_output_keys,
    publication_receipt_published_at,
    r2_verified_receipt_valid,
)
from management_system.media_tasks import recover_pending_media_jobs
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    AcademicYearLevelMeeting,
    Course,
    CourseOffering,
    Enrollment,
    Lesson,
    Level,
    LiveLectureFragment,
    LiveLectureProcessingJob,
    LiveLectureSchedule,
    LiveLectureSession,
    LiveLectureSourceRequest,
    MediaAttachmentStatus,
    MediaProcessingJob,
    MediaProcessingStatus,
    PublicationStatus,
    Role,
    User,
)

FFMPEG_AVAILABLE = bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))


class _MemoryR2:
    def __init__(self):
        self.objects = {"primary": {"lecture/part.ts": b"muxed-ts-fixture"}, "academic-backup": {}}

    def head_object(self, *, Bucket, Key):
        try:
            body = self.objects[Bucket][Key]
        except KeyError as exc:
            raise _MissingKey from exc
        return {
            "ContentLength": len(body),
            "ContentType": "application/json" if Key.endswith(".json") else "video/mp2t",
            "ETag": '"' + hashlib.md5(body).hexdigest() + '"',
        }

    def copy_object(self, *, Bucket, Key, CopySource, **_kwargs):
        self.objects[Bucket][Key] = self.objects[CopySource["Bucket"]][CopySource["Key"]]

    def put_object(self, *, Bucket, Key, Body, **_kwargs):
        self.objects[Bucket][Key] = Body.read()

    def get_object(self, *, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Bucket][Key])}


class _MissingKey(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class LiveAcademicBackupTests(SimpleTestCase):
    @override_settings(R2_BUCKET_NAME="primary", BACKUP_R2_BUCKET="database-backup")
    def test_backup_manifest_maps_and_hashes_every_object_and_retry_is_exact(self):
        client = _MemoryR2()
        source_keys = ["lecture/part.ts"]
        parent = SimpleNamespace(
            session_id=UUID("00000000-0000-0000-0000-000000000007"),
            revision=3,
            lesson_id=41,
            part_ids=["part-a"],
            r2_verified_receipt={
                "output_keys_sha256": hashlib.sha256("\n".join(source_keys).encode()).hexdigest(),
            },
        )
        with tempfile.TemporaryDirectory() as work_dir, override_settings(MEDIA_WORK_DIR=work_dir):
            with patch("management_system.live_processing.get_r2_client", return_value=client):
                first = _backup_output_objects(parent, source_keys, "academic-backup")
                second = _backup_output_objects(parent, source_keys, "academic-backup")

        self.assertEqual(first["output_objects_sha256"], second["output_objects_sha256"])
        self.assertEqual(first["output_keys_sha256"], parent.r2_verified_receipt["output_keys_sha256"])
        self.assertEqual(first["output_object_count"], 1)
        self.assertEqual(first["manifest_key"], second["manifest_key"])
        manifest_bytes = client.objects["academic-backup"][first["manifest_key"]]
        self.assertEqual(hashlib.sha256(manifest_bytes).hexdigest(), first["manifest_sha256"])
        manifest = json.loads(manifest_bytes)
        self.assertEqual(manifest["objects"][0]["source_key"], "lecture/part.ts")
        backup_key = manifest["objects"][0]["backup_key"]
        self.assertEqual(client.objects["academic-backup"][backup_key], b"muxed-ts-fixture")
        self.assertEqual(manifest["objects"][0]["sha256"], hashlib.sha256(b"muxed-ts-fixture").hexdigest())



def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class LiveSettingsMixin:
    """Isolated private work/live directories and reserve-like settings."""

    def setUp(self):
        super().setUp()
        self._tempdir = TemporaryDirectory(prefix="live-v2-test-")
        self.live_root = Path(self._tempdir.name)
        self.media_root = self.live_root / "media"
        self.live_storage = self.live_root / "live"
        self.media_root.mkdir()
        self.live_storage.mkdir()
        self._settings_override = override_settings(
            MEDIA_WORK_DIR=str(self.media_root),
            LIVE_STREAM_DIR=str(self.live_storage),
            R2_BUCKET_NAME="primary",
            BACKUP_R2_BUCKET="database-backup",
            LIVE_ACADEMIC_MEDIA_BACKUP_BUCKET="academic-backup",
            LIVE_STREAMING_DEPLOYMENT_ENABLED=True,
            LIVE_PROCESSING_OWNER_STALE_SECONDS=3600,
        )
        self._settings_override.enable()

    def tearDown(self):
        self._settings_override.disable()
        self._tempdir.cleanup()
        super().tearDown()


def make_role(role_name: str) -> Role:
    role, _created = Role.objects.get_or_create(role=role_name)
    return role


def make_user(role_name: str):
    return User.objects.create_user(
        username=_unique(role_name),
        password="test-password",
        role=make_role(role_name),
        is_active=True,
    )


def make_live_context(
    *,
    intended_parts: list[str] | None = None,
    with_student: bool = False,
    lesson_status: str = PublicationStatus.DRAFT,
):
    parts = list(intended_parts or ["part-a"])
    next_level_order = (Level.objects.order_by("-ordering").values_list("ordering", flat=True).first() or 0) + 1
    next_year_order = (AcademicYear.objects.order_by("-ordering").values_list("ordering", flat=True).first() or 0) + 1
    level = Level.objects.create(ordering=next_level_order, name_en="Level 1", name_ar="")
    AcademicYear.objects.filter(is_active=True).update(is_active=False)
    year = AcademicYear.objects.create(
        name=_unique("2026"),
        starts_on=date(2026, 9, 1),
        ends_on=date(2027, 7, 1),
        is_active=True,
        ordering=next_year_order,
    )
    academic_year_level = AcademicYearLevel.objects.create(
        academic_year=year,
        level=level,
        meeting_weekdays=[0, 1, 2, 3, 4, 5, 6],
    )
    course = Course.objects.create(name=_unique("Course"), level=level)
    offering = CourseOffering.objects.create(
        course=course,
        academic_year_level=academic_year_level,
        status=PublicationStatus.PUBLISHED,
    )
    schedule_date = date(2026, 9, 1) + timedelta(days=LiveLectureSchedule.objects.count())
    meeting = AcademicYearLevelMeeting.objects.create(
        academic_year_level=academic_year_level,
        meeting_date=schedule_date,
        course_offering=offering,
    )
    lesson = Lesson.objects.create(
        name=_unique("Lesson"),
        description="",
        links="[]",
        course_offering=offering,
        status=lesson_status,
        opening_date=timezone.now(),
    )
    schedule = LiveLectureSchedule.objects.bulk_create([
        LiveLectureSchedule(
            meeting=meeting,
            meeting_date=meeting.meeting_date,
            room=1,
            channel=1,
            lesson=lesson,
            intended_parts=parts,
        ),
    ])[0]
    start = timezone.now().replace(microsecond=0)
    session = LiveLectureSession.objects.create(
        recording_session_id=_unique("recording"),
        capture_run_id=_unique("run"),
        schedule=schedule,
        request_metadata={},
        scheduled_start_utc=start,
        effective_stop_utc=start + timedelta(hours=3),
        capture_anchor_utc=start,
    )
    student = make_user("student") if with_student else None
    if student is not None:
        Enrollment.objects.create(
            student=student,
            academic_year_level=academic_year_level,
            enrollment_type=Enrollment.Type.NORMAL,
            status=Enrollment.Status.ACTIVE,
        )
    return SimpleNamespace(
        admin=make_user("admin"),
        student=student,
        level=level,
        year=year,
        academic_year_level=academic_year_level,
        course=course,
        offering=offering,
        meeting=meeting,
        lesson=lesson,
        schedule=schedule,
        session=session,
    )


def complete_session(session, *, duration_ms: int, sequences: list[int] | None = None,
                     source_gap=None, transport_gap=None, revision: int = 1,
                     actual_elapsed_ms: int | None = None):
    sequences = sequences if sequences is not None else [0]
    manifest = {
        "version": 1,
        "revision": revision,
        "expected_sequence_ranges": [[min(sequences), max(sequences)]],
        "actual_duration_ms": duration_ms,
        "source_gap_ranges_ms": list(source_gap or []),
        "transport_gap_ranges_ms": list(transport_gap or []),
        "repair_provenance": [],
        "intended_parts": list(session.schedule.intended_parts or []),
    }
    LiveLectureSession.objects.filter(pk=session.pk).update(
        complete_revision=revision,
        complete_manifest=manifest,
        committed_ranges=[[min(sequences), max(sequences)]],
        actual_elapsed_ms=actual_elapsed_ms if actual_elapsed_ms is not None else duration_ms,
        processing_state=LiveLectureSession.ProcessingState.REVIEW
        if (source_gap or transport_gap) else LiveLectureSession.ProcessingState.READY,
    )
    session.refresh_from_db()
    return manifest


def make_fragment(session, sequence: int, *, start_ms: int, duration_ms: int = 6000,
                  video_origin: str = "camera", audio_origin: str = "m-track",
                  storage_root=None, body: bytes | None = None, discontinuity: bool = False):
    body = body if body is not None else (f"fragment-{sequence}-".encode() * 32)
    if storage_root is not None:
        path = storage_root / str(session.session_id) / f"{sequence:04d}.ts"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return LiveLectureFragment.objects.create(
        session=session,
        sequence=sequence,
        generation=1,
        start_ms=start_ms,
        end_ms=start_ms + duration_ms,
        duration_ms=duration_ms,
        size_bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        video_origin=video_origin,
        audio_origin=audio_origin,
        discontinuity=discontinuity,
        metadata={},
    )


def make_received_repair(session, job, request_id: str, *, start_ms: int, end_ms: int,
                         video_origin: str = "camera", audio_origin: str = "m-track",
                         storage_root=None, body: bytes | None = None):
    body = body if body is not None else f"repair-{request_id}".encode()
    if storage_root is not None:
        path = storage_root / str(session.session_id) / "repairs" / (
            f"{hashlib.sha256(request_id.encode()).hexdigest()}.ts"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    metadata = {
        "version": 1,
        "request_id": request_id,
        "revision": job.revision,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "size_bytes": len(body),
        "sha256": digest,
        "video_origin": video_origin,
        "audio_origin": audio_origin,
        "provenance": {"source": "local"},
    }
    return LiveLectureSourceRequest.objects.create(
        session=session,
        revision=job.revision,
        request_id=request_id,
        source_kind=LiveLectureSourceRequest.SourceKind.MUXED_REPAIR,
        sequence=None,
        start_ms=start_ms,
        end_ms=end_ms,
        reason="source_gap",
        max_size_bytes=8 * 1024 * 1024,
        state=LiveLectureSourceRequest.State.RECEIVED,
        received_sha256=digest,
        received_size_bytes=len(body),
        received_metadata=metadata,
        resolved_at=timezone.now(),
    )


def make_processing_job(ctx, *, state=None, parts=None, **kwargs):
    parts = list(parts if parts is not None else (ctx.schedule.intended_parts or ["part-a"]))
    defaults = {
        "session": ctx.session,
        "revision": ctx.session.complete_revision or 1,
        "lesson": ctx.lesson,
        "part_ids": parts,
        "state": state or LiveLectureProcessingJob.State.WAITING_FOR_SOURCES,
    }
    defaults.update(kwargs)
    return LiveLectureProcessingJob.objects.create(**defaults)


def make_child_job(parent, part_id: str, *, admin, status=None, attachment=None,
                   output_keys=None, manifest_key=None, lesson=None):
    suffix = uuid.uuid4().hex[:8]
    manifest_key = manifest_key if manifest_key is not None else f"out/{part_id}/{suffix}/index.m3u8"
    output_keys = list(output_keys if output_keys is not None else [f"out/{part_id}/{suffix}/seg-0.ts"])
    now = timezone.now()
    return MediaProcessingJob.objects.create(
        public_id=uuid.uuid4(),
        created_by=admin,
        requested_folder="live-test-folder",
        original_filename=f"live-{part_id}.ts",
        output_base_name=f"live_{part_id}",
        source_kind="video",
        source_key=f"live-v2/test/{uuid.uuid4().hex}/{part_id}",
        source_size=1024,
        source_sha256="a" * 64,
        lesson=lesson or parent.lesson,
        part_id=part_id,
        live_processing_job=parent,
        live_part_start_ms=0,
        live_part_end_ms=6000,
        status=status or MediaProcessingStatus.SUCCEEDED,
        attachment_status=attachment or MediaAttachmentStatus.ATTACHED,
        output_keys=output_keys,
        manifest_key=manifest_key,
        upload_ack_deadline_at=now + timedelta(hours=24),
        staging_expires_at=now + timedelta(hours=72),
        finished_at=now,
        last_heartbeat_at=now,
    )


def seed_primary_outputs(parent, children, r2):
    bucket = r2.objects["primary"]
    for child in children:
        for key in [*(child.output_keys or []), child.manifest_key]:
            if key:
                bucket[key] = (f"media-{key}".encode())


class MemoryR2:
    """Thread-safe in-memory R2 client with optional copy corruption."""

    def __init__(self):
        self.objects = {"primary": {}, "database-backup": {}, "academic-backup": {}}
        self.lock = threading.Lock()
        self.corrupt_copy = False
        self.fail_copy = False
        self.copy_delay_seconds = 0.0

    def head_object(self, *, Bucket, Key):
        with self.lock:
            try:
                body = self.objects[Bucket][Key]
            except KeyError as exc:
                raise MemoryMissingKey from exc
        return {
            "ContentLength": len(body),
            "ContentType": "application/json" if Key.endswith(".json") else "video/mp2t",
            "ETag": '"' + hashlib.md5(body).hexdigest() + '"',
        }

    def copy_object(self, *, Bucket, Key, CopySource, **_kwargs):
        if self.copy_delay_seconds:
            import time
            time.sleep(self.copy_delay_seconds)
        if self.fail_copy:
            raise RuntimeError("copy unavailable")
        with self.lock:
            body = self.objects[CopySource["Bucket"]][CopySource["Key"]]
            if self.corrupt_copy:
                body = body[:-1] + bytes([body[-1] ^ 0xFF])
            self.objects[Bucket][Key] = body

    def put_object(self, *, Bucket, Key, Body, **_kwargs):
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        with self.lock:
            if Key in self.objects.get(Bucket, {}):
                raise RuntimeError("condition failed")
            self.objects.setdefault(Bucket, {})[Key] = data

    def get_object(self, *, Bucket, Key):
        with self.lock:
            try:
                body = self.objects[Bucket][Key]
            except KeyError as exc:
                raise MemoryMissingKey from exc
        return {"Body": io.BytesIO(body)}


class MemoryMissingKey(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class FakeTimingResult:
    def __init__(self, start_s: float, end_s: float, *, break_start_s=None, break_end_s=None):
        self.structure = "SINGLE" if break_start_s is None else "PAIR"
        self.selection_explanation = "test"
        self.voice_interval_count = 1
        self.sustained_interval_count = 0
        self.minor_blip_count = 0
        self.media_duration_seconds = end_s
        for name, value in (
            ("start", start_s),
            ("break_start", break_start_s),
            ("break_end", break_end_s),
            ("end", end_s),
        ):
            setattr(self, name, SimpleNamespace(
                value_seconds=value,
                source="test",
                status="verified" if value is not None else "missing",
                evidence="fixture",
                reason="",
            ))


def fake_validate(validation):
    return SimpleNamespace(
        valid=True,
        auto_process=validation,
        errors=[],
        warnings=[],
    )


def ensure_valid_mpegts(path: Path, *, frequency: int = 440, duration_seconds: str = "6") -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=12",
            "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=44100",
            "-t", duration_seconds, "-c:v", "libx264", "-preset", "ultrafast",
            "-b:v", "1024k", "-g", "24", "-keyint_min", "24", "-sc_threshold", "0",
            "-force_key_frames", "expr:gte(t,n_forced*2)",
            "-c:a", "aac", "-b:a", "128k", "-ac", "1",
            "-f", "mpegts", "-y", str(path),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return path.read_bytes()



def _key_digest(children):
    keys = live_output_keys(children)
    import hashlib
    return keys, hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()


class LiveProcessingRecoveryTests(LiveSettingsMixin, TestCase):
    def test_orphaned_processing_owner_is_failed_once_and_preserves_evidence(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=6000)
        old = timezone.now() - timedelta(hours=2)
        job = make_processing_job(
            ctx,
            state=LiveLectureProcessingJob.State.PROCESSING,
            stage="source_assembly",
            owner_id="dead-worker",
            attempt_count=2,
            source_path="/var/lib/lms-media-processing/live-source/x.ts",
            source_sha256="a" * 64,
            timing_report={"version": "test", "marker": 1},
        )
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            heartbeat_at=old, updated_at=old,
        )
        with (
            patch("management_system.media_tasks.media_worker_liveness", return_value=False) as liveness,
            patch("management_system.media_tasks.current_app") as celery_app,
            self.assertLogs("management_system.media_tasks", level="WARNING") as logs,
        ):
            first = recover_pending_media_jobs(limit=10)
        job.refresh_from_db()
        self.assertEqual(first["live_processing_failed"], 1)
        self.assertEqual(job.state, LiveLectureProcessingJob.State.FAILED)
        self.assertEqual(job.stage, "source_assembly")
        self.assertEqual(job.error_code, "live_processing_owner_lost")
        self.assertEqual(job.source_path, "/var/lib/lms-media-processing/live-source/x.ts")
        self.assertEqual(job.source_sha256, "a" * 64)
        self.assertEqual(job.timing_report, {"version": "test", "marker": 1})
        self.assertEqual(job.attempt_count, 2)
        self.assertFalse(job.media_jobs.exists())
        liveness.assert_called_with("dead-worker")
        celery_app.send_task.assert_not_called()
        self.assertTrue(any(
            getattr(record, "event", None) == "live_processing_owner_lost"
            for record in logs.records
        ))

        with (
            patch("management_system.media_tasks.media_worker_liveness", return_value=False),
            patch("management_system.media_tasks.current_app") as celery_app,
        ):
            second = recover_pending_media_jobs(limit=10)
        self.assertEqual(second["live_processing_failed"], 0)
        celery_app.send_task.assert_not_called()

    def test_fresh_or_fallback_heartbeat_is_not_marked_owner_lost_early(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=6000)
        job = make_processing_job(
            ctx,
            state=LiveLectureProcessingJob.State.PROCESSING,
            stage="source_assembly",
            owner_id="worker-x",
        )
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            heartbeat_at=timezone.now(), updated_at=timezone.now(),
        )
        with (
            patch("management_system.media_tasks.media_worker_liveness", return_value=None),
            patch("management_system.media_tasks.current_app") as celery_app,
        ):
            result = recover_pending_media_jobs(limit=10)
        job.refresh_from_db()
        self.assertEqual(result["live_processing_failed"], 0)
        self.assertEqual(job.state, LiveLectureProcessingJob.State.PROCESSING)
        celery_app.send_task.assert_not_called()

    def test_manual_retry_requires_deployment_gate_and_dispatches_once(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=6000)
        job = make_processing_job(
            ctx,
            state=LiveLectureProcessingJob.State.FAILED,
            stage="source_assembly",
            error_code="live_processing_owner_lost",
            source_path="/preserved/source.ts",
            source_sha256="b" * 64,
        )
        with override_settings(LIVE_STREAMING_DEPLOYMENT_ENABLED=False):
            with self.assertRaises(LiveProcessingError) as raised:
                retry_failed_live_processing_job(job.pk, ctx.admin)
            self.assertEqual(raised.exception.code, "live_streaming_disabled")
        job.refresh_from_db()
        self.assertEqual(job.state, LiveLectureProcessingJob.State.FAILED)

        with (
            patch("management_system.live_processing.current_app") as celery_app,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(retry_failed_live_processing_job(job.pk, ctx.admin))
            self.assertFalse(retry_failed_live_processing_job(job.pk, ctx.admin))
        job.refresh_from_db()
        self.assertEqual(job.state, LiveLectureProcessingJob.State.QUEUED)
        self.assertEqual(job.stage, "manual_retry")
        self.assertEqual(job.error_code, "")
        self.assertEqual(job.source_path, "/preserved/source.ts")
        self.assertEqual(job.source_sha256, "b" * 64)
        celery_app.send_task.assert_called_once_with(
            "management_system.media_tasks.process_live_lecture",
            args=[str(ctx.session.session_id), job.revision],
            queue="media",
        )

    def test_manual_retry_refuses_job_with_child_media_jobs(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=6000)
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.FAILED, stage="media_failed",
        )
        make_child_job(
            job, "part-a", admin=ctx.admin, status=MediaProcessingStatus.FAILED,
            attachment=MediaAttachmentStatus.PENDING,
        )
        with self.assertRaises(LiveProcessingError) as raised:
            retry_failed_live_processing_job(job.pk, ctx.admin)
        self.assertEqual(raised.exception.code, "live_media_jobs_have_separate_retry")
        job.refresh_from_db()
        self.assertEqual(job.state, LiveLectureProcessingJob.State.FAILED)

    def test_queued_recovery_dispatches_once_for_duplicate_files_calls(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=6000)
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.QUEUED, stage="source_assembly",
        )
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            updated_at=timezone.now() - timedelta(minutes=5),
        )
        with patch("management_system.media_tasks.current_app") as celery_app:
            first = recover_pending_media_jobs(limit=10)
            second = recover_pending_media_jobs(limit=10)
        self.assertEqual(first["live_processing_recovered"], 1)
        self.assertEqual(second["live_processing_recovered"], 0)
        celery_app.send_task.assert_called_once_with(
            "management_system.media_tasks.process_live_lecture",
            args=[str(ctx.session.session_id), job.revision],
            queue="media",
        )

    def test_lock_busy_defers_without_sticking_processing_state(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=6000)
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.QUEUED, stage="source_assembly",
        )
        lock = try_acquire_live_v2_lock()
        self.assertIsNotNone(lock)
        try:
            result = process_live_lecture_revision(str(ctx.session.session_id), job.revision)
        finally:
            release_live_v2_lock(lock)
        job.refresh_from_db()
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(job.state, LiveLectureProcessingJob.State.QUEUED)
        self.assertFalse(job.media_jobs.exists())

    def test_duplicate_delivery_while_processing_does_not_duplicate_children(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=6000)
        job = make_processing_job(
            ctx,
            state=LiveLectureProcessingJob.State.PROCESSING,
            stage="source_assembly",
            owner_id="another-worker",
            heartbeat_at=timezone.now(),
        )
        result = process_live_lecture_revision(str(ctx.session.session_id), job.revision)
        self.assertEqual(result["status"], "already_processing")
        job.refresh_from_db()
        self.assertEqual(job.state, LiveLectureProcessingJob.State.PROCESSING)
        self.assertFalse(job.media_jobs.exists())


class LiveBackupLifecycleTests(LiveSettingsMixin, TestCase):
    def _verified_parent(self, parts=("part-a", "part-b")):
        ctx = make_live_context(intended_parts=list(parts))
        complete_session(ctx.session, duration_ms=12000, sequences=[0, 1])
        parent = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="academic_backup_required", parts=list(parts),
        )
        children = [
            make_child_job(parent, part_id, admin=ctx.admin)
            for part_id in parts
        ]
        self.assertTrue(record_verified_r2_outputs(parent.pk))
        parent.refresh_from_db()
        return ctx, parent, children

    @override_settings(LIVE_ACADEMIC_MEDIA_BACKUP_BUCKET="")
    def test_unconfigured_backup_preserves_specific_blocker_in_status(self):
        _ctx, parent, _children = self._verified_parent(parts=("part-a",))
        status = backup_and_publish_live_outputs(parent.pk)
        self.assertEqual(status, "blocked")
        parent.refresh_from_db()
        self.assertEqual(parent.state, LiveLectureProcessingJob.State.REVIEW_REQUIRED)
        self.assertEqual(parent.stage, "academic_backup_unconfigured")
        self.assertEqual(parent.error_code, "live_academic_backup_unconfigured")
        self.assertIsNone(parent.academic_backup_receipt)
        from management_system.live_processing import remote_processing_status

        remote = remote_processing_status(parent, parent.session, [])
        self.assertEqual(remote["state"], LiveLectureProcessingJob.State.REVIEW_REQUIRED)
        self.assertEqual(remote["stage"], "academic_backup_unconfigured")
        self.assertEqual(remote["error_code"], "live_academic_backup_unconfigured")
        self.assertIsNone(remote["publication_receipt"])

    @override_settings(LIVE_ACADEMIC_MEDIA_BACKUP_BUCKET="primary")
    def test_invalid_backup_destination_preserves_blocker(self):
        _ctx, parent, _children = self._verified_parent(parts=("part-a",))
        with patch("management_system.live_processing.get_r2_client") as get_client:
            get_client.side_effect = AssertionError("no client")
            status = backup_and_publish_live_outputs(parent.pk)
        parent.refresh_from_db()
        self.assertEqual(status, "blocked")
        self.assertEqual(parent.stage, "academic_backup_invalid_destination")
        self.assertEqual(parent.error_code, "live_academic_backup_destination_invalid")
        self.assertIsNone(parent.academic_backup_receipt)

    def test_copy_hash_and_manifest_failures_keep_specific_blockers(self):
        ctx, parent, children = self._verified_parent(parts=("part-a",))
        client = MemoryR2()
        seed_primary_outputs(parent, children, client)

        client.fail_copy = True
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "blocked")
        parent.refresh_from_db()
        self.assertEqual(parent.stage, "academic_backup_copy_failed")
        self.assertEqual(parent.error_code, "live_backup_copy_failed")

        LiveLectureProcessingJob.objects.filter(pk=parent.pk).update(
            stage="academic_backup_required", error_code="",
            backup_dispatched_at=None,
        )
        client.fail_copy = False
        client.corrupt_copy = True
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "blocked")
        parent.refresh_from_db()
        self.assertEqual(parent.stage, "academic_backup_hash_mismatch")
        self.assertEqual(parent.error_code, "live_backup_hash_mismatch")

        LiveLectureProcessingJob.objects.filter(pk=parent.pk).update(
            stage="academic_backup_required", error_code="",
            backup_dispatched_at=None,
        )
        with (
            patch(
                "management_system.live_processing._backup_output_objects",
                side_effect=LiveProcessingError("live_backup_manifest_mismatch", review=True),
            ),
            patch("management_system.live_processing.get_r2_client", return_value=client),
        ):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "blocked")
        parent.refresh_from_db()
        self.assertEqual(parent.stage, "academic_backup_manifest_mismatch")
        self.assertEqual(parent.error_code, "live_backup_manifest_mismatch")
        self.assertIsNone(parent.academic_backup_receipt)

    def test_publication_failure_keeps_lesson_draft_and_specific_blocker(self):
        _ctx, parent, children = self._verified_parent(parts=("part-a",))
        client = MemoryR2()
        seed_primary_outputs(parent, children, client)
        with (
            patch("management_system.live_processing.get_r2_client", return_value=client),
            patch(
                "management_system.live_processing.publish_live_lesson",
                side_effect=RuntimeError("publication unavailable"),
            ),
        ):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "blocked")
        parent.refresh_from_db()
        parent.lesson.refresh_from_db()
        self.assertEqual(parent.stage, "publication_failed")
        self.assertEqual(parent.error_code, "live_publication_failed")
        self.assertEqual(parent.state, LiveLectureProcessingJob.State.REVIEW_REQUIRED)
        self.assertEqual(parent.lesson.status, PublicationStatus.DRAFT)
        self.assertIsNone(parent.publication_receipt)
        self.assertIsNotNone(parent.academic_backup_receipt)
        from management_system.live_processing import remote_processing_status

        remote = remote_processing_status(parent, parent.session, [])
        self.assertEqual(remote["state"], LiveLectureProcessingJob.State.REVIEW_REQUIRED)
        self.assertEqual(remote["stage"], "publication_failed")
        self.assertEqual(remote["error_code"], "live_publication_failed")

    def test_backup_lock_busy_is_deferred_and_recovery_redispatches_once(self):
        _ctx, parent, _children = self._verified_parent(parts=("part-a",))
        lock = try_acquire_live_v2_lock()
        self.assertIsNotNone(lock)
        try:
            result = backup_and_publish_live_outputs(parent.pk)
        finally:
            release_live_v2_lock(lock)
        parent.refresh_from_db()
        self.assertEqual(result, "deferred")
        self.assertEqual(parent.state, LiveLectureProcessingJob.State.REVIEW_REQUIRED)
        self.assertEqual(parent.stage, "academic_backup_required")
        self.assertIsNone(parent.backup_dispatched_at)
        self.assertFalse(parent.publication_receipt)

        with (
            patch("management_system.media_tasks.current_app") as celery_app,
            patch("management_system.live_processing.current_app") as live_app,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                first = recover_pending_media_jobs(limit=10)
            second = recover_pending_media_jobs(limit=10)
        self.assertEqual(first["live_backup_recovered"], 1)
        self.assertEqual(second["live_backup_recovered"], 0)
        live_app.send_task.assert_called_once_with(
            "management_system.media_tasks.backup_live_outputs",
            args=[parent.pk],
            queue="media",
        )
        celery_app.send_task.assert_not_called()

    def test_schedule_dedup_and_published_retry_is_noop(self):
        _ctx, parent, children = self._verified_parent(parts=("part-a",))
        client = MemoryR2()
        seed_primary_outputs(parent, children, client)
        with (
            patch("management_system.live_processing.get_r2_client", return_value=client),
            patch("management_system.live_processing.current_app") as celery_app,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(schedule_live_backup_and_publication(parent.pk))
            self.assertFalse(schedule_live_backup_and_publication(parent.pk))
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
            self.assertFalse(schedule_live_backup_and_publication(parent.pk, force=True))
            self.assertEqual(celery_app.send_task.call_count, 1)
        parent.refresh_from_db()
        self.assertEqual(parent.state, LiveLectureProcessingJob.State.PUBLISHED)

    def test_backup_and_publication_build_valid_receipts_and_manifest(self):
        _ctx, parent, children = self._verified_parent(parts=("part-a", "part-b"))
        client = MemoryR2()
        seed_primary_outputs(parent, children, client)
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
        parent.refresh_from_db()
        parent.lesson.refresh_from_db()
        children = list(parent.media_jobs.order_by("part_id", "pk"))
        keys, digest = _key_digest(children)
        self.assertTrue(r2_verified_receipt_valid(
            parent.r2_verified_receipt,
            revision=parent.revision,
            lesson_id=parent.lesson_id,
            part_ids=parent.part_ids,
            output_keys_sha256=digest,
            media_job_ids=[str(child.public_id) for child in children],
        ))
        self.assertTrue(academic_backup_receipt_valid(
            parent.academic_backup_receipt,
            revision=parent.revision,
            lesson_id=parent.lesson_id,
            part_ids=parent.part_ids,
            session_id=parent.session_id,
            output_keys_sha256=digest,
            output_object_count=len(keys),
        ))
        published_at = publication_receipt_published_at(
            parent.publication_receipt,
            revision=parent.revision,
            lesson_id=parent.lesson_id,
            part_ids=parent.part_ids,
        )
        self.assertIsNotNone(published_at)
        self.assertEqual(parent.publication_receipt["r2_verified"], True)
        self.assertEqual(parent.publication_receipt["academic_backup_verified"], True)
        self.assertEqual(parent.state, LiveLectureProcessingJob.State.PUBLISHED)
        self.assertEqual(parent.lesson.status, PublicationStatus.PUBLISHED)
        self.assertEqual(parent.lesson.publication_event_version, 1)
        backup = parent.academic_backup_receipt
        self.assertIn(backup["manifest_key"], client.objects["academic-backup"])
        self.assertEqual(len(backup["prefix"]), len(f"live-academic/{parent.session_id}/r{parent.revision}/"))
        # A second call is a no-op and preserves the single receipt.
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
        parent.refresh_from_db()
        self.assertEqual(parent.lesson.publication_event_version, 1)


class LiveBackupConcurrencyTests(LiveSettingsMixin, TransactionTestCase):
    def _verified_parent(self):
        ctx = make_live_context(intended_parts=["part-a"])
        complete_session(ctx.session, duration_ms=6000)
        parent = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="academic_backup_required", parts=["part-a"],
        )
        children = [make_child_job(parent, "part-a", admin=ctx.admin)]
        self.assertTrue(record_verified_r2_outputs(parent.pk))
        parent.refresh_from_db()
        return ctx, parent, children

    def test_concurrent_backup_publication_serializes_and_does_not_double_publish(self):
        _ctx, parent, children = self._verified_parent()
        client = MemoryR2()
        client.copy_delay_seconds = 0.25
        seed_primary_outputs(parent, children, client)
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                results.append(backup_and_publish_live_outputs(parent.pk))
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)
            finally:
                connection.close()

        with patch("management_system.live_processing.get_r2_client", return_value=client):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), ["deferred", "published"])
        parent.refresh_from_db()
        parent.lesson.refresh_from_db()
        self.assertEqual(parent.state, LiveLectureProcessingJob.State.PUBLISHED)
        self.assertEqual(parent.lesson.status, PublicationStatus.PUBLISHED)
        self.assertEqual(parent.lesson.publication_event_version, 1)
        self.assertIsNotNone(publication_receipt_published_at(
            parent.publication_receipt,
            revision=parent.revision,
            lesson_id=parent.lesson_id,
            part_ids=parent.part_ids,
        ))
        self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
        parent.lesson.refresh_from_db()
        self.assertEqual(parent.lesson.publication_event_version, 1)

    def test_concurrent_manual_retry_dispatches_single_message(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=6000)
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.FAILED, stage="source_assembly",
            error_code="live_processing_owner_lost",
        )
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                results.append(retry_failed_live_processing_job(job.pk, None))
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)
            finally:
                connection.close()

        with patch("management_system.live_processing.current_app") as celery_app:
            with patch.object(celery_app, "send_task") as send_task:
                threads = [threading.Thread(target=worker) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=30)
                send_count = send_task.call_count
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(send_count, 1)
        job.refresh_from_db()
        self.assertEqual(job.state, LiveLectureProcessingJob.State.QUEUED)


def _fragment_metadata(session, body: bytes, *, sequence: int = 0) -> dict:
    return {
        "version": 1,
        "session_id": str(session.session_id),
        "sequence": sequence,
        "generation": 1,
        "start_ms": 0,
        "end_ms": 6000,
        "duration_ms": 6000,
        "size_bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "video_origin": "camera",
        "audio_origin": "m-track",
        "discontinuity": False,
    }


@skipUnless(FFMPEG_AVAILABLE, "ffmpeg and ffprobe are required for synthetic MPEG-TS fixtures")
class LiveFragmentConcurrencyTests(LiveSettingsMixin, TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fixture_dir = TemporaryDirectory(prefix="live-v2-fragments-")
        cls.ts_a = Path(cls._fixture_dir.name) / "a.ts"
        cls.ts_b = Path(cls._fixture_dir.name) / "b.ts"
        cls.body_a = ensure_valid_mpegts(cls.ts_a, frequency=440)
        cls.body_b = ensure_valid_mpegts(cls.ts_b, frequency=660)

    @classmethod
    def tearDownClass(cls):
        cls._fixture_dir.cleanup()
        super().tearDownClass()

    def _run_two_ingests(self, session, calls):
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []
        lock = threading.Lock()

        def worker(index):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                metadata, body = calls[index]
                _session, created = ingest_fragment(
                    session.session_id, 0, metadata, body,
                )
                with lock:
                    outcomes.append((index, "created" if created else "existing"))
            except LiveLectureError as exc:
                with lock:
                    outcomes.append((index, "error"))
                    errors.append((index, exc.error_code, exc.status))
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                with lock:
                    errors.append((index, type(exc).__name__, str(exc)))
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        return outcomes, errors

    def test_two_simultaneous_exact_duplicate_uploads_create_one_row_and_file(self):
        ctx = make_live_context()
        metadata = _fragment_metadata(ctx.session, self.body_a)
        outcomes, errors = self._run_two_ingests(
            ctx.session, [(metadata, self.body_a), (dict(metadata), self.body_a)],
        )
        self.assertEqual(errors, [])
        self.assertEqual(sorted(label for _index, label in outcomes), ["created", "existing"])
        self.assertEqual(LiveLectureFragment.objects.filter(session=ctx.session).count(), 1)
        fragment = LiveLectureFragment.objects.get(session=ctx.session)
        self.assertEqual(fragment.sequence, 0)
        self.assertEqual(fragment.sha256, hashlib.sha256(self.body_a).hexdigest())
        session_dir = self.live_storage / str(ctx.session.session_id)
        files = sorted(path.name for path in session_dir.iterdir() if path.is_file())
        self.assertEqual(files, ["0000.ts"])
        self.assertEqual((session_dir / "0000.ts").read_bytes(), self.body_a)

    def test_two_simultaneous_conflicting_uploads_accept_one_and_conflict_other(self):
        ctx = make_live_context()
        calls = [
            (_fragment_metadata(ctx.session, self.body_a), self.body_a),
            (_fragment_metadata(ctx.session, self.body_b), self.body_b),
        ]
        outcomes, errors = self._run_two_ingests(ctx.session, calls)
        by_index = dict(outcomes)
        self.assertEqual(sorted(by_index.values()), ["created", "error"])
        self.assertEqual(len(errors), 1)
        error_index, error_code, status = errors[0]
        self.assertEqual(error_code, "fragment_conflict")
        self.assertEqual(status, 409)
        self.assertNotEqual(by_index[error_index], "created")
        winner_index = next(index for index, label in by_index.items() if label == "created")
        expected = [self.body_a, self.body_b][winner_index]
        self.assertEqual(LiveLectureFragment.objects.filter(session=ctx.session).count(), 1)
        fragment = LiveLectureFragment.objects.get(session=ctx.session)
        self.assertEqual(fragment.sha256, hashlib.sha256(expected).hexdigest())
        session_dir = self.live_storage / str(ctx.session.session_id)
        files = sorted(path.name for path in session_dir.iterdir() if path.is_file())
        self.assertEqual(files, ["0000.ts"])
        self.assertEqual((session_dir / "0000.ts").read_bytes(), expected)
