"""Focused live media validation, review semantics, player and attendance tests."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
import threading
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone, translation

from management_system.admin import (
    LiveLecturePlatformOutageAdmin,
    LiveLectureSessionAdmin,
)
from management_system.forms import AttendancePolicyForm
from management_system.live_attendance import (
    REASON_ACTUAL_ELAPSED_MISSING,
    REASON_BELOW_THRESHOLD,
    REASON_BLACK_VIDEO,
    REASON_COMPLETION_EVIDENCE_MISSING,
    REASON_COMPLETION_GAPS_UNRESOLVED,
    REASON_COMPLETION_MANIFEST_INCOMPLETE,
    REASON_COMPLETION_MANIFEST_MISSING,
    REASON_ELIGIBLE_TIMELINE_ZERO,
    REASON_NON_MTRACK_AUDIO,
    REASON_OUTAGE_EVIDENCE_INVALID,
    REASON_SESSION_NOT_STOPPED,
    REASON_THRESHOLD_MET,
    REASON_THRESHOLD_NOT_CONFIGURED,
    compute_eligible_timeline,
    evaluate_live_attendance,
    finalize_live_attendance_for_session,
    interval_size,
)
from management_system.live_playback import (
    LivePlaybackError,
    _heartbeat_credit_ms,
    _normalize_heartbeat,
    apply_live_heartbeat,
    authorize_live_view,
    build_live_playlist,
    start_live_viewing_session,
)
from management_system.live_processing import (
    LiveProcessingError,
    process_live_lecture_revision,
    queue_live_processing_job,
)
from management_system.live_streaming import (
    LiveLectureError,
    _normalize_fragment_metadata,
    _validate_fragment_transport_stream,
    complete_live_session,
    ingest_fragment,
    stop_live_session,
)
from management_system.attendance_matrix import (
    attendance_matrix_meetings,
    attendance_matrix_page,
    attendance_matrix_student_queryset,
)
from management_system.models import (
    AcademicYearLevelMeeting,
    AttendancePolicy,
    AttendanceRecord,
    Enrollment,
    LiveLectureAttendanceEvidence,
    LiveLectureFragment,
    LiveLecturePlatformOutage,
    LiveLectureProcessingJob,
    LiveLectureSession,
    LiveViewingSession,
    Lesson,
    MediaProcessingJob,
    PublicationStatus,
)
from management_system.report_export import build_report_workbook
from management_system.utils.attendance import (
    AttendanceDayStatus,
    attendance_scores_for_students,
    awarded_live_attendance_keys,
    grade_attendance_day,
)
from management_system.utils.reports import (
    build_report_page_rows,
    iter_report_data,
    load_report_facts,
)
from management_system.utils.student_data import student_course_progress_data
from django.core.paginator import Paginator

from .test_live_academic_backup import (
    FakeTimingResult,
    LiveSettingsMixin,
    complete_session,
    ensure_valid_mpegts,
    fake_validate,
    make_fragment,
    make_live_context,
    make_processing_job,
    make_received_repair,
    make_user,
)

FFMPEG_AVAILABLE = bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))


@skipUnless(FFMPEG_AVAILABLE, "ffmpeg and ffprobe are required for synthetic MPEG-TS fixtures")
class LiveStreamingValidationTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.media_dir = Path(cls.temp_dir.name)
        cls.valid_ts = cls.media_dir / "valid.ts"
        # Keep the .ts suffix to reproduce a container that is mislabeled by
        # the uploader; container validation must inspect the media itself.
        cls.mp4_named_ts = cls.media_dir / "mp4-named-as-ts.ts"
        cls.wrong_fps_ts = cls.media_dir / "wrong-fps.ts"
        cls.stereo_ts = cls.media_dir / "stereo.ts"
        cls.non_keyframe_ts = cls.media_dir / "non-keyframe.ts"
        cls.subsecond_tail_ts = cls.media_dir / "subsecond-tail.ts"

        cls._make_media(cls.valid_ts, fps=12, channels=1, container="mpegts")
        cls._make_media(cls.mp4_named_ts, fps=12, channels=1, container="mp4")
        cls._make_media(cls.wrong_fps_ts, fps=25, channels=1, container="mpegts")
        cls._make_media(cls.stereo_ts, fps=12, channels=2, container="mpegts")
        cls._make_media(cls.subsecond_tail_ts, fps=12, channels=1, container="mpegts", duration_seconds="0.996")
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", str(cls.valid_ts), "-ss", "1", "-t", "5",
                "-c", "copy", "-copyinkf", "-f", "mpegts", "-y", str(cls.non_keyframe_ts),
            ],
            check=True,
            capture_output=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.temp_dir.cleanup()
        super().tearDownClass()

    @staticmethod
    def _make_media(path: Path, *, fps: int, channels: int, container: str, duration_seconds: str = "6") -> None:
        subprocess.run(
            [
                "ffmpeg", "-v", "error",
                "-f", "lavfi", "-i", f"testsrc=size=1280x720:rate={fps}",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", duration_seconds, "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "1024k",
                "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
                "-force_key_frames", "expr:gte(t,n_forced*2)",
                "-c:a", "aac", "-b:a", "128k", "-ac", str(channels),
                "-f", container, "-y", str(path),
            ],
            check=True,
            capture_output=True,
        )

    def _assert_media_rejected(self, path: Path, *, duration_ms: int = 6000) -> None:
        with self.assertRaises(LiveLectureError):
            _validate_fragment_transport_stream(
                path,
                {"duration_ms": duration_ms, "audio_origin": "m-track"},
            )

    def test_accepts_valid_mpegts_and_rejects_mp4_container(self):
        _validate_fragment_transport_stream(
            self.valid_ts,
            {"duration_ms": 6000, "audio_origin": "m-track"},
        )
        self._assert_media_rejected(self.mp4_named_ts)

    def test_accepts_real_996ms_mpegts_tail_without_rounding(self):
        body = self.subsecond_tail_ts.read_bytes()
        metadata = {
            "version": 1,
            "session_id": str(uuid4()),
            "sequence": 1,
            "generation": 2,
            "start_ms": 6000,
            "end_ms": 6996,
            "duration_ms": 996,
            "size_bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "video_origin": "camera",
            "audio_origin": "m-track",
            "discontinuity": False,
        }
        normalized = _normalize_fragment_metadata(metadata["session_id"], 1, metadata, len(body))
        self.assertEqual(normalized["end_ms"] - normalized["start_ms"], 996)
        _validate_fragment_transport_stream(self.subsecond_tail_ts, normalized)

    def test_rejects_wrong_video_rate_and_audio_channel_count(self):
        self._assert_media_rejected(self.wrong_fps_ts)
        self._assert_media_rejected(self.stereo_ts)

    def test_rejects_non_keyframe_start(self):
        self._assert_media_rejected(self.non_keyframe_ts, duration_ms=5000)

    def test_rejects_arbitrary_bytes_and_truncated_transport_stream(self):
        arbitrary = self.media_dir / "arbitrary.ts"
        arbitrary.write_bytes(b"not an MPEG transport stream")
        self._assert_media_rejected(arbitrary)

        truncated = self.media_dir / "truncated.ts"
        truncated.write_bytes(self.valid_ts.read_bytes()[:-188])
        self._assert_media_rejected(truncated)

    def test_rejects_duration_metadata_mismatch(self):
        self._assert_media_rejected(self.valid_ts, duration_ms=9000)

    def test_normalizes_bounded_fragment_metadata(self):
        session_id = uuid4()
        body = b"fixture"
        metadata = {
            "version": 1,
            "session_id": str(session_id),
            "sequence": 7,
            "generation": 1,
            "start_ms": 6000,
            "end_ms": 12000,
            "duration_ms": 6000,
            "size_bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "video_origin": "camera",
            "audio_origin": "m-track",
            "discontinuity": False,
        }
        normalized = _normalize_fragment_metadata(session_id, 7, metadata, len(body))
        self.assertEqual(normalized["sha256"], metadata["sha256"])
        metadata["size_bytes"] += 1
        with self.assertRaises(LiveLectureError):
            _normalize_fragment_metadata(session_id, 7, metadata, len(body))

    def test_heartbeat_credit_is_capped_by_server_elapsed_time(self):
        payload = {
            "version": 1,
            "viewer_session_id": "viewer-session",
            "token": "t" * 32,
            "sequence": 1,
            "active_ms": 15_000,
            "watched_ranges_ms": [[0, 15_000]],
        }
        _viewer, _token, _sequence, active_ms, ranges, _digest = _normalize_heartbeat(payload)
        self.assertEqual(active_ms, 15_000)
        self.assertEqual(_heartbeat_credit_ms(active_ms, 4_000), 4_000)
        self.assertEqual(_heartbeat_credit_ms(active_ms, 60_000), 15_000)
        self.assertEqual(_heartbeat_credit_ms(active_ms, -1), 0)
        self.assertEqual(ranges, [[0, 15_000]])


class LiveReviewSemanticsTests(LiveSettingsMixin, TestCase):
    def _patched_process(self, *, duration_ms, start_s, end_s, has_audio=True):
        def concatenate(sources, destination):
            data = b"".join(Path(source).read_bytes() for source in sources)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            return len(data), hashlib.sha256(data).hexdigest()

        def remux(sources, destination, **_kwargs):
            paths = [source for source, _duration in sources]
            return concatenate(paths, destination)

        from types import SimpleNamespace

        return (
            patch("management_system.live_processing.concatenate_muxed_sources", side_effect=concatenate),
            patch("management_system.live_processing.remux_muxed_sources", side_effect=remux),
            patch(
                "management_system.media_processing.probe_source",
                return_value=SimpleNamespace(
                    has_video=True,
                    has_audio=has_audio,
                    duration=duration_ms / 1000,
                ),
            ),
            patch(
                "management_system.live_processing.analyze_audio",
                return_value=FakeTimingResult(start_s, end_s),
            ),
            patch(
                "management_system.live_timing.deterministic_timing.validate_deterministic_timing",
                return_value=fake_validate(True),
            ),
            patch("management_system.media_processing.current_app"),
        )

    def _run(self, session_id, revision, **kwargs):
        patches = self._patched_process(**kwargs)
        for patcher in patches:
            patcher.start()
        try:
            return process_live_lecture_revision(session_id, revision)
        finally:
            for patcher in reversed(patches):
                patcher.stop()

    def test_missing_audio_auto_requires_review_and_persists_exact_interval(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=12000, sequences=[0, 1])
        make_fragment(ctx.session, 0, start_ms=0, storage_root=self.live_storage)
        make_fragment(
            ctx.session, 1, start_ms=6000, audio_origin="missing",
            storage_root=self.live_storage,
        )
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.QUEUED,
            stage="source_assembly",
        )
        result = self._run(
            str(ctx.session.session_id), job.revision,
            duration_ms=12000, start_s=2.0, end_s=10.0,
        )
        job.refresh_from_db()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["reason"], "live_missing_audio_review_required")
        self.assertEqual(job.state, LiveLectureProcessingJob.State.REVIEW_REQUIRED)
        self.assertEqual(job.stage, "missing_audio_review")
        self.assertEqual(job.error_code, "live_missing_audio_review_required")
        self.assertEqual(job.review_evidence["missing_audio_ranges_ms"], [[6000, 12000]])
        self.assertEqual(job.review_evidence["kept_ranges_ms"], [[2000, 10000]])
        self.assertTrue(job.review_evidence["missing_audio_in_kept_range"])
        self.assertFalse(job.review_evidence["manual_reviewed"])
        self.assertTrue(job.source_path)
        self.assertTrue(job.source_sha256)
        self.assertFalse(job.media_jobs.exists())

        # Admin-approved keep range excluding the missing-audio interval is
        # allowed while the full source timeline is retained.
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            approved_keep_ranges_ms=[[0, 6000]],
            reviewed_at=timezone.now(),
            reviewed_by=ctx.admin,
        )
        job.refresh_from_db()
        with (
            patch("management_system.live_processing.current_app") as celery_app,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(queue_live_processing_job(job.pk, ctx.admin))
        job.refresh_from_db()
        self.assertEqual(job.state, LiveLectureProcessingJob.State.QUEUED)
        result = self._run(
            str(ctx.session.session_id), job.revision,
            duration_ms=12000, start_s=2.0, end_s=10.0,
        )
        job.refresh_from_db()
        self.assertEqual(result["status"], "queued")
        self.assertEqual(job.state, LiveLectureProcessingJob.State.PROCESSING)
        self.assertEqual(job.stage, "media_processing")
        children = list(job.media_jobs.order_by("part_id"))
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0].live_part_start_ms, 0)
        self.assertEqual(children[0].live_part_end_ms, 6000)
        self.assertEqual(job.review_evidence["missing_audio_ranges_ms"], [[6000, 12000]])
        self.assertEqual(job.review_evidence["missing_audio_in_kept_range"], [])
        self.assertTrue(job.review_evidence["manual_reviewed"])
        self.assertEqual(
            Path(job.source_path).stat().st_size,
            sum(
                Path(self.live_storage / str(ctx.session.session_id) / f"{seq:04d}.ts").stat().st_size
                for seq in (0, 1)
            ),
        )
        self.assertEqual(job.media_jobs.count(), 1)

    def test_missing_audio_overlapping_keep_range_is_rejected(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=12000, sequences=[0, 1])
        make_fragment(ctx.session, 0, start_ms=0, storage_root=self.live_storage)
        make_fragment(
            ctx.session, 1, start_ms=6000, audio_origin="missing",
            storage_root=self.live_storage,
        )
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.QUEUED,
            stage="source_assembly",
        )
        self._run(
            str(ctx.session.session_id), job.revision,
            duration_ms=12000, start_s=2.0, end_s=10.0,
        )
        job.refresh_from_db()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            approved_keep_ranges_ms=[[3000, 10000]],
            reviewed_at=timezone.now(),
            reviewed_by=ctx.admin,
        )
        job.refresh_from_db()
        with self.assertRaises(LiveProcessingError) as raised:
            queue_live_processing_job(job.pk, ctx.admin)
        self.assertEqual(raised.exception.code, "live_missing_audio_in_kept_range")

        # Even a queued manual approval that overlaps is rejected at processing.
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            state=LiveLectureProcessingJob.State.QUEUED,
        )
        result = self._run(
            str(ctx.session.session_id), job.revision,
            duration_ms=12000, start_s=2.0, end_s=10.0,
        )
        job.refresh_from_db()
        self.assertEqual(result["reason"], "live_missing_audio_in_kept_range")
        self.assertEqual(job.state, LiveLectureProcessingJob.State.REVIEW_REQUIRED)
        self.assertEqual(job.media_jobs.count(), 0)

    def test_black_video_inside_kept_range_needs_review_and_cut_away_auto_succeeds(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=12000, sequences=[0, 1])
        make_fragment(ctx.session, 0, start_ms=0, storage_root=self.live_storage)
        make_fragment(
            ctx.session, 1, start_ms=6000, video_origin="black",
            storage_root=self.live_storage,
        )
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.QUEUED,
            stage="source_assembly",
        )
        result = self._run(
            str(ctx.session.session_id), job.revision,
            duration_ms=12000, start_s=2.0, end_s=10.0,
        )
        job.refresh_from_db()
        self.assertEqual(result["reason"], "live_black_video_review_required")
        self.assertEqual(job.stage, "source_quality_review")
        self.assertEqual(job.review_evidence["black_video_ranges_ms"], [[6000, 12000]])
        self.assertTrue(job.review_evidence["black_video_in_kept_range"])
        self.assertFalse(job.media_jobs.exists())

        # A new revision that cuts the black interval away needs no review.
        ctx2 = make_live_context()
        complete_session(ctx2.session, duration_ms=12000, sequences=[0, 1])
        make_fragment(ctx2.session, 0, start_ms=0, storage_root=self.live_storage)
        make_fragment(
            ctx2.session, 1, start_ms=6000, video_origin="black",
            storage_root=self.live_storage,
        )
        job2 = make_processing_job(
            ctx2, state=LiveLectureProcessingJob.State.QUEUED,
            stage="source_assembly",
        )
        result = self._run(
            str(ctx2.session.session_id), job2.revision,
            duration_ms=12000, start_s=0.0, end_s=6.0,
        )
        job2.refresh_from_db()
        self.assertEqual(result["status"], "queued")
        self.assertEqual(job2.review_evidence["black_video_ranges_ms"], [[6000, 12000]])
        self.assertEqual(job2.review_evidence["black_video_in_kept_range"], [])
        self.assertFalse(job2.review_evidence["manual_reviewed"])
        self.assertEqual(job2.media_jobs.count(), 1)

    def test_manual_review_allows_black_remaining_in_kept_range(self):
        ctx = make_live_context()
        complete_session(ctx.session, duration_ms=12000, sequences=[0, 1])
        make_fragment(ctx.session, 0, start_ms=0, storage_root=self.live_storage)
        make_fragment(
            ctx.session, 1, start_ms=6000, video_origin="black",
            storage_root=self.live_storage,
        )
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="source_quality_review",
            approved_keep_ranges_ms=[[0, 12000]],
            reviewed_at=timezone.now(),
            reviewed_by=ctx.admin,
            review_evidence={"black_video_ranges_ms": [[6000, 12000]]},
        )
        with (
            patch("management_system.live_processing.current_app") as celery_app,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(queue_live_processing_job(job.pk, ctx.admin))
        result = self._run(
            str(ctx.session.session_id), job.revision,
            duration_ms=12000, start_s=0.0, end_s=12.0,
        )
        job.refresh_from_db()
        self.assertEqual(result["status"], "queued")
        self.assertTrue(job.review_evidence["manual_reviewed"])
        self.assertEqual(job.review_evidence["black_video_in_kept_range"], [[6000, 12000]])
        self.assertEqual(job.media_jobs.count(), 1)

    def test_successful_repair_alone_does_not_create_review_hold(self):
        ctx = make_live_context()
        complete_session(
            ctx.session, duration_ms=12000, sequences=[0],
            source_gap=[[6000, 12000]],
        )
        make_fragment(ctx.session, 0, start_ms=0, storage_root=self.live_storage)
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.QUEUED,
            stage="source_assembly",
        )
        make_received_repair(
            ctx.session, job, "r1-m-6000-12000",
            start_ms=6000, end_ms=12000, storage_root=self.live_storage,
        )
        result = self._run(
            str(ctx.session.session_id), job.revision,
            duration_ms=12000, start_s=0.0, end_s=12.0,
        )
        job.refresh_from_db()
        self.assertEqual(result["status"], "queued")
        self.assertEqual(job.state, LiveLectureProcessingJob.State.PROCESSING)
        self.assertEqual(job.review_evidence["repair_ranges_ms"], [[6000, 12000]])
        self.assertEqual(job.review_evidence["missing_audio_ranges_ms"], [])
        self.assertEqual(job.review_evidence["black_video_ranges_ms"], [])
        self.assertEqual(job.review_evidence["silent_audio_ranges_ms"], [])
        self.assertEqual(job.media_jobs.count(), 1)

    def test_revision_two_reuses_fragments_and_prior_received_repair(self):
        ctx = make_live_context()
        complete_session(
            ctx.session, duration_ms=12000, sequences=[0],
            source_gap=[[6000, 12000]],
        )
        make_fragment(ctx.session, 0, start_ms=0, storage_root=self.live_storage)
        old_job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.QUEUED,
            stage="source_assembly", parts=["part-a"],
        )
        make_received_repair(
            ctx.session, old_job, "r1-m-6000-12000",
            start_ms=6000, end_ms=12000, storage_root=self.live_storage,
        )
        manifest = dict(ctx.session.complete_manifest)
        manifest["revision"] = 2
        LiveLectureSession.objects.filter(pk=ctx.session.pk).update(
            complete_revision=2,
            complete_manifest=manifest,
        )
        ctx.session.refresh_from_db()
        new_job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.QUEUED,
            stage="source_assembly", parts=["part-a"],
        )
        self.assertEqual(new_job.revision, 2)
        result = self._run(
            str(ctx.session.session_id), new_job.revision,
            duration_ms=12000, start_s=0.0, end_s=12.0,
        )
        new_job.refresh_from_db()
        self.assertEqual(result["status"], "queued")
        self.assertEqual(new_job.state, LiveLectureProcessingJob.State.PROCESSING)
        self.assertEqual(new_job.review_evidence["repair_ranges_ms"], [[6000, 12000]])
        self.assertEqual(new_job.media_jobs.count(), 1)


class LiveAttendanceTests(LiveSettingsMixin, TestCase):
    def _active_session(self):
        ctx = make_live_context(with_student=True)
        make_fragment(ctx.session, 0, start_ms=0, duration_ms=6000)
        make_fragment(ctx.session, 1, start_ms=6000, duration_ms=6000)
        LiveLectureSession.objects.filter(pk=ctx.session.pk).update(committed_ranges=[[0, 1]])
        ctx.session.refresh_from_db()
        return ctx

    def _start(self, ctx):
        view, token, _start, _resume = start_live_viewing_session(ctx.student, ctx.session)
        return view, token

    def _heartbeat(self, ctx, view, token, *, sequence, active_ms, ranges):
        return apply_live_heartbeat(ctx.student, {
            "version": 1,
            "viewer_session_id": view.session_id,
            "token": token,
            "sequence": sequence,
            "active_ms": active_ms,
            "watched_ranges_ms": ranges,
        })

    def test_heartbeat_credits_are_server_elapsed_and_client_capped_pending(self):
        ctx = self._active_session()
        view, token = self._start(ctx)
        now = timezone.now()
        LiveViewingSession.objects.filter(pk=view.pk).update(
            last_heartbeat=now - timedelta(seconds=2),
        )
        ack = self._heartbeat(
            ctx, view, token, sequence=1, active_ms=15000, ranges=[[0, 2000]],
        )
        self.assertEqual(ack["attendance_status"], LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD)
        self.assertGreaterEqual(ack["credited_active_ms"], 2000)
        self.assertLess(ack["credited_active_ms"], 4000)
        self.assertEqual(ack["unique_watched_ms"], 2000)

        # A rapid follow-up cannot credit a larger range than server elapsed.
        now = timezone.now()
        LiveViewingSession.objects.filter(pk=view.pk).update(
            last_heartbeat=now - timedelta(milliseconds=100),
        )
        with self.assertRaises(LivePlaybackError) as raised:
            self._heartbeat(
                ctx, view, token, sequence=2, active_ms=15000, ranges=[[6000, 8000]],
            )
        self.assertEqual(raised.exception.code, "invalid_live_heartbeat")

        now = timezone.now()
        LiveViewingSession.objects.filter(pk=view.pk).update(
            last_heartbeat=now - timedelta(milliseconds=200),
        )
        ack = self._heartbeat(
            ctx, view, token, sequence=2, active_ms=15000, ranges=[[6000, 6150]],
        )
        self.assertEqual(ack["attendance_status"], LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD)
        self.assertGreaterEqual(ack["credited_active_ms"], 150)
        self.assertLess(ack["credited_active_ms"], 1000)
        self.assertEqual(ack["unique_watched_ms"], 2150)
        # No approved live threshold exists in the LMS; evidence stays pending.
        self.assertTrue(LiveLectureAttendanceEvidence.objects.filter(
            lecture_session=ctx.session,
            status=LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD,
        ).exists())
        self.assertFalse(LiveLectureAttendanceEvidence.objects.filter(
            lecture_session=ctx.session,
        ).exclude(status=LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD).exists())

    def test_delayed_stop_clips_evidence_and_rejects_post_stop_progress(self):
        ctx = self._active_session()
        view, token = self._start(ctx)
        now = timezone.now()
        LiveViewingSession.objects.filter(pk=view.pk).update(
            last_heartbeat=now - timedelta(seconds=15),
        )
        self._heartbeat(
            ctx, view, token, sequence=1, active_ms=15000, ranges=[[0, 12000]],
        )
        evidence = LiveLectureAttendanceEvidence.objects.get(
            student=ctx.student, lecture_session=ctx.session,
        )
        self.assertEqual(evidence.unique_watched_ms, 12000)

        ctx.session.refresh_from_db()
        stop_at = ctx.session.capture_anchor_utc + timedelta(milliseconds=8000)
        stop_live_session(ctx.session.session_id, {
            "version": 1,
            "reason": "scheduled",
            "actual_stop_utc": stop_at.isoformat().replace("+00:00", "Z"),
            "actual_elapsed_ms": 8000,
        })
        evidence.refresh_from_db()
        self.assertEqual(evidence.watched_ranges_ms, [[0, 8000]])
        self.assertEqual(evidence.unique_watched_ms, 8000)
        self.assertEqual(evidence.last_position_ms, 8000)
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW)

        with self.assertRaises(LivePlaybackError) as raised:
            authorize_live_view(ctx.student, view.session_id, token)
        self.assertEqual(raised.exception.status, 410)
        self.assertEqual(raised.exception.code, "live_ended")
        with self.assertRaises(LivePlaybackError) as raised:
            self._heartbeat(
                ctx, view, token, sequence=2, active_ms=15000, ranges=[[8000, 9000]],
            )
        self.assertEqual(raised.exception.status, 410)
        self.assertEqual(raised.exception.code, "live_ended")
        evidence.refresh_from_db()
        self.assertEqual(evidence.unique_watched_ms, 8000)
        self.assertEqual(evidence.watched_ranges_ms, [[0, 8000]])

    def test_source_gap_evidence_stays_pending_review(self):
        ctx = make_live_context(with_student=True)
        make_fragment(ctx.session, 0, start_ms=0, duration_ms=6000)
        complete_session(
            ctx.session, duration_ms=12000, sequences=[0],
            source_gap=[[6000, 12000]],
        )
        view, token = self._start(ctx)
        now = timezone.now()
        LiveViewingSession.objects.filter(pk=view.pk).update(
            last_heartbeat=now - timedelta(seconds=6),
        )
        ack = self._heartbeat(
            ctx, view, token, sequence=1, active_ms=6000, ranges=[[0, 6000]],
        )
        self.assertEqual(ack["attendance_status"], LiveLectureAttendanceEvidence.Status.PENDING_REVIEW)
        evidence = LiveLectureAttendanceEvidence.objects.get(
            student=ctx.student, lecture_session=ctx.session,
        )
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW)
        self.assertEqual(evidence.unique_watched_ms, 6000)


def _set_attendance_threshold(value):
    AttendancePolicy.objects.update_or_create(
        singleton="default",
        defaults={
            "live_attendance_threshold_percent": (
                None if value is None else Decimal(str(value))
            ),
        },
    )


class LiveAttendanceAwardTests(LiveSettingsMixin, TestCase):
    def _set_threshold(self, value):
        _set_attendance_threshold(value)

    def _terminal_attendance(
        self,
        *,
        elapsed_ms=12_000,
        fragments=None,
        watched_ranges=None,
        threshold=None,
        source_gap=None,
        transport_gap=None,
        outages=(),
    ):
        ctx = make_live_context(with_student=True)
        stop_at = ctx.session.capture_anchor_utc + timedelta(milliseconds=elapsed_ms)
        fragments = list(fragments or [])
        for sequence, spec in enumerate(fragments):
            if isinstance(spec, dict):
                start_ms = spec["start_ms"]
                duration_ms = spec.get("duration_ms", 6000)
                video_origin = spec.get("video_origin", "camera")
                audio_origin = spec.get("audio_origin", "m-track")
            else:
                start_ms, duration_ms = spec[0], spec[1]
                video_origin = spec[2] if len(spec) > 2 else "camera"
                audio_origin = spec[3] if len(spec) > 3 else "m-track"
            make_fragment(
                ctx.session,
                sequence,
                start_ms=start_ms,
                duration_ms=duration_ms,
                video_origin=video_origin,
                audio_origin=audio_origin,
            )
        sequences = list(range(len(fragments))) if fragments else [0]
        complete_session(
            ctx.session,
            duration_ms=elapsed_ms,
            sequences=sequences,
            source_gap=source_gap,
            transport_gap=transport_gap,
        )
        LiveLectureSession.objects.filter(pk=ctx.session.pk).update(
            capture_state=LiveLectureSession.CaptureState.STOPPED,
            live_state=LiveLectureSession.LiveState.ENDED,
            actual_stop_utc=stop_at,
            actual_elapsed_ms=elapsed_ms,
        )
        for outage in outages:
            LiveLecturePlatformOutage.objects.create(session=ctx.session, **outage)
        self._set_threshold(threshold)
        watched = list(watched_ranges or [])
        evidence = LiveLectureAttendanceEvidence.objects.create(
            student=ctx.student,
            lecture_session=ctx.session,
            watched_ranges_ms=watched,
            unique_watched_ms=interval_size(watched),
        )
        ctx.session.refresh_from_db()
        return ctx, evidence

    def test_missing_threshold_stays_pending_then_decides_and_awards_once(self):
        ctx, evidence = self._terminal_attendance(
            elapsed_ms=12_000,
            fragments=[(0, 6000), (6000, 6000)],
            watched_ranges=[[0, 9000]],
            threshold=None,
        )
        result = finalize_live_attendance_for_session(ctx.session.session_id)
        self.assertEqual((result["checked"], result["updated"], result["awarded"]), (1, 1, 0))
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD)
        self.assertEqual(evidence.outcome_reason, REASON_THRESHOLD_NOT_CONFIGURED)
        self.assertEqual(evidence.eligible_duration_ms, 12_000)
        self.assertEqual(evidence.eligible_watched_ms, 9000)
        self.assertEqual(evidence.attendance_percent, Decimal("75.00"))
        self.assertIsNone(evidence.threshold_percent)
        self.assertIsNone(evidence.awarded_at)
        self.assertIsNotNone(evidence.evaluated_at)
        first_evaluated_at = evidence.evaluated_at

        repeated = finalize_live_attendance_for_session(ctx.session.session_id)
        self.assertEqual((repeated["updated"], repeated["awarded"]), (0, 0))
        evidence.refresh_from_db()
        self.assertEqual(evidence.evaluated_at, first_evaluated_at)

        self._set_threshold(80)
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.NOT_AWARDED)
        self.assertEqual(evidence.outcome_reason, REASON_BELOW_THRESHOLD)
        self.assertEqual(evidence.threshold_percent, Decimal("80.00"))
        self.assertEqual(evidence.attendance_percent, Decimal("75.00"))
        self.assertIsNone(evidence.awarded_at)

        self._set_threshold(75)
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.outcome_reason, REASON_THRESHOLD_MET)
        self.assertEqual(evidence.threshold_percent, Decimal("75.00"))
        self.assertIsNotNone(evidence.awarded_at)
        awarded_at = evidence.awarded_at
        evaluated_at = evidence.evaluated_at

        self._set_threshold(90)
        finalize_live_attendance_for_session(ctx.session.session_id)
        self._set_threshold(None)
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.awarded_at, awarded_at)
        self.assertEqual(evidence.evaluated_at, evaluated_at)
        self.assertEqual(evidence.threshold_percent, Decimal("75.00"))

    def test_exact_threshold_boundary_and_zero_watched(self):
        ctx, evidence = self._terminal_attendance(
            elapsed_ms=12_000,
            fragments=[(0, 6000), (6000, 6000)],
            watched_ranges=[[0, 9600]],
            threshold=80,
        )
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.attendance_percent, Decimal("80.00"))
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)

        ctx_zero, zero_evidence = self._terminal_attendance(
            elapsed_ms=12_000,
            fragments=[(0, 6000), (6000, 6000)],
            watched_ranges=[],
            threshold=80,
        )
        finalize_live_attendance_for_session(ctx_zero.session.session_id)
        zero_evidence.refresh_from_db()
        self.assertEqual(zero_evidence.attendance_percent, Decimal("0.00"))
        self.assertEqual(zero_evidence.eligible_watched_ms, 0)
        self.assertEqual(zero_evidence.status, LiveLectureAttendanceEvidence.Status.NOT_AWARDED)
        self.assertEqual(zero_evidence.outcome_reason, REASON_BELOW_THRESHOLD)
        self.assertIsNone(zero_evidence.awarded_at)

    def test_overlapping_watched_ranges_union_and_post_stop_clipping(self):
        ctx, evidence = self._terminal_attendance(
            elapsed_ms=12_000,
            fragments=[(0, 6000), (6000, 6000)],
            watched_ranges=[[0, 4000], [2000, 7000], [6000, 7000], [10000, 30000]],
            threshold=75,
        )
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.eligible_duration_ms, 12_000)
        self.assertEqual(evidence.eligible_watched_ms, 9000)
        self.assertEqual(evidence.attendance_percent, Decimal("75.00"))
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.threshold_percent, Decimal("75.00"))

    def test_stop_and_completion_finalize_once_and_repeat_idempotently(self):
        ctx = make_live_context(with_student=True)
        make_fragment(ctx.session, 0, start_ms=0, duration_ms=6000)
        make_fragment(ctx.session, 1, start_ms=6000, duration_ms=6000)
        LiveLectureSession.objects.filter(pk=ctx.session.pk).update(committed_ranges=[[0, 1]])
        ctx.session.refresh_from_db()
        self._set_threshold(80)
        view, token, _start, _resume = start_live_viewing_session(ctx.student, ctx.session)
        LiveViewingSession.objects.filter(pk=view.pk).update(
            last_heartbeat=timezone.now() - timedelta(seconds=15),
        )
        ack = apply_live_heartbeat(ctx.student, {
            "version": 1,
            "viewer_session_id": view.session_id,
            "token": token,
            "sequence": 1,
            "active_ms": 15_000,
            "watched_ranges_ms": [[0, 12_000]],
        })
        self.assertEqual(
            ack["attendance_status"],
            LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD,
        )
        evidence = LiveLectureAttendanceEvidence.objects.get(
            student=ctx.student, lecture_session=ctx.session,
        )
        self.assertIsNone(evidence.awarded_at)

        stop_at = ctx.session.capture_anchor_utc + timedelta(milliseconds=12_000)
        stop_payload = {
            "version": 1,
            "reason": "scheduled",
            "actual_stop_utc": stop_at.isoformat().replace("+00:00", "Z"),
            "actual_elapsed_ms": 12_000,
        }
        stop_live_session(ctx.session.session_id, stop_payload)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW)
        self.assertEqual(evidence.outcome_reason, REASON_COMPLETION_MANIFEST_MISSING)
        self.assertIsNone(evidence.awarded_at)
        self.assertEqual(evidence.watched_ranges_ms, [[0, 12_000]])

        complete_payload = {
            "version": 1,
            "revision": 1,
            "expected_sequence_ranges": [[0, 1]],
            "actual_duration_ms": 12_000,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [],
            "repair_provenance": [],
            "intended_parts": ["part-a"],
        }
        complete_live_session(ctx.session.session_id, complete_payload)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.eligible_duration_ms, 12_000)
        self.assertEqual(evidence.eligible_watched_ms, 12_000)
        self.assertEqual(evidence.attendance_percent, Decimal("100.00"))
        self.assertEqual(evidence.threshold_percent, Decimal("80.00"))
        self.assertIsNotNone(evidence.awarded_at)
        self.assertIsNotNone(evidence.evaluated_at)
        awarded_at = evidence.awarded_at
        evaluated_at = evidence.evaluated_at

        complete_live_session(ctx.session.session_id, complete_payload)
        stop_live_session(ctx.session.session_id, stop_payload)
        repeated = finalize_live_attendance_for_session(ctx.session.session_id)
        self.assertEqual((repeated["updated"], repeated["awarded"]), (0, 0))
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.awarded_at, awarded_at)
        self.assertEqual(evidence.evaluated_at, evaluated_at)

    def test_connection_only_or_early_finalization_never_awards(self):
        ctx = make_live_context(with_student=True)
        make_fragment(ctx.session, 0, start_ms=0, duration_ms=6000)
        make_fragment(ctx.session, 1, start_ms=6000, duration_ms=6000)
        LiveLectureSession.objects.filter(pk=ctx.session.pk).update(committed_ranges=[[0, 1]])
        ctx.session.refresh_from_db()
        self._set_threshold(50)
        start_live_viewing_session(ctx.student, ctx.session)
        evidence = LiveLectureAttendanceEvidence.objects.get(
            student=ctx.student, lecture_session=ctx.session,
        )
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD)
        self.assertIsNone(evidence.awarded_at)

        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW)
        self.assertEqual(evidence.outcome_reason, REASON_SESSION_NOT_STOPPED)
        self.assertIsNone(evidence.awarded_at)
        self.assertIsNone(evidence.eligible_duration_ms)
        self.assertIsNone(evidence.attendance_percent)

    def test_media_review_conditions_hold_without_award(self):
        cases = [
            (
                dict(
                    fragments=[(0, 6000)],
                    source_gap=[[6000, 12000]],
                ),
                REASON_COMPLETION_GAPS_UNRESOLVED,
            ),
            (
                dict(
                    fragments=[
                        (0, 6000, "black", "m-track"),
                        (6000, 6000),
                    ],
                ),
                REASON_BLACK_VIDEO,
            ),
            (
                dict(
                    fragments=[
                        (0, 6000),
                        (6000, 6000, "camera", "silence"),
                    ],
                ),
                REASON_NON_MTRACK_AUDIO,
            ),
        ]
        for options, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                ctx, evidence = self._terminal_attendance(
                    elapsed_ms=12_000,
                    watched_ranges=[[0, 12_000]],
                    threshold=50,
                    **options,
                )
                finalize_live_attendance_for_session(ctx.session.session_id)
                evidence.refresh_from_db()
                self.assertEqual(
                    evidence.status,
                    LiveLectureAttendanceEvidence.Status.PENDING_REVIEW,
                )
                self.assertEqual(evidence.outcome_reason, expected_reason)
                self.assertIsNone(evidence.awarded_at)

    def test_platform_outage_example_merges_and_bounds_eligibility(self):
        now = timezone.now()
        before_close = now - timedelta(seconds=5)
        after_close = now + timedelta(seconds=1)
        manifest = {
            "version": 1,
            "revision": 1,
            "expected_sequence_ranges": [[0, 0]],
            "actual_duration_ms": 10_800_000,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [],
            "repair_provenance": [],
            "intended_parts": ["part-a"],
        }
        common = {
            "capture_state": LiveLectureSession.CaptureState.STOPPED,
            "live_state": LiveLectureSession.LiveState.ENDED,
            "actual_stop_utc": now,
            "actual_elapsed_ms": 10_800_000,
            "complete_revision": 1,
            "complete_manifest": manifest,
            "committed_ranges": [[0, 0]],
            "fragments": [],
        }
        eligible_ranges, duration, reason = compute_eligible_timeline(
            **common,
            outages=[{
                "start_ms": 1_200_000,
                "end_ms": 2_400_000,
                "confirmed_at": now,
                "source": LiveLecturePlatformOutage.Source.ADMIN,
            }],
        )
        self.assertEqual(duration, 9_600_000)
        self.assertEqual(
            eligible_ranges,
            [[0, 1_200_000], [2_400_000, 10_800_000]],
        )
        self.assertEqual(reason, "")
        watched_ranges = [
            [0, 1_200_000],
            [1_200_000, 2_400_000],
            [2_400_000, 6_000_000],
            [5_000_000, 9_840_000],
            [10_800_000, 11_500_000],
        ]
        awarded = evaluate_live_attendance(
            watched_ranges_ms=watched_ranges,
            eligible_ranges_ms=eligible_ranges,
            eligible_duration_ms=duration,
            threshold_percent=Decimal("90.00"),
            review_reason=reason,
        )
        self.assertEqual(awarded["status"], LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(awarded["eligible_watched_ms"], 8_640_000)
        self.assertEqual(awarded["attendance_percent"], Decimal("90.00"))
        self.assertEqual(awarded["threshold_percent"], Decimal("90.00"))
        self.assertEqual(awarded["outcome_reason"], REASON_THRESHOLD_MET)
        below = evaluate_live_attendance(
            watched_ranges_ms=watched_ranges,
            eligible_ranges_ms=eligible_ranges,
            eligible_duration_ms=duration,
            threshold_percent=Decimal("90.01"),
            review_reason=reason,
        )
        self.assertEqual(below["status"], LiveLectureAttendanceEvidence.Status.NOT_AWARDED)
        self.assertEqual(below["outcome_reason"], REASON_BELOW_THRESHOLD)
        pending = evaluate_live_attendance(
            watched_ranges_ms=watched_ranges,
            eligible_ranges_ms=eligible_ranges,
            eligible_duration_ms=duration,
            threshold_percent=None,
            review_reason=reason,
        )
        self.assertEqual(pending["status"], LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD)
        self.assertEqual(pending["outcome_reason"], REASON_THRESHOLD_NOT_CONFIGURED)
        self.assertEqual(pending["eligible_watched_ms"], 8_640_000)
        self.assertEqual(pending["attendance_percent"], Decimal("90.00"))
        self.assertIsNone(pending["threshold_percent"])

        merged_ranges, merged_duration, merged_reason = compute_eligible_timeline(
            **{
                **common,
                "actual_stop_utc": now,
                "actual_elapsed_ms": 60_000,
                "complete_manifest": {**manifest, "actual_duration_ms": 60_000},
            },
            outages=[
                {"start_ms": 10_000, "end_ms": 30_000, "confirmed_at": now},
                {"start_ms": 20_000, "end_ms": 40_000, "confirmed_at": now},
                {"start_ms": 35_000, "end_ms": 45_000, "confirmed_at": now},
            ],
        )
        self.assertEqual(merged_duration, 25_000)
        self.assertEqual(merged_ranges, [[0, 10_000], [45_000, 60_000]])
        self.assertEqual(merged_reason, "")

        recovered_ranges, recovered_duration, _ = compute_eligible_timeline(
            **{
                **common,
                "actual_elapsed_ms": 60_000,
                "complete_manifest": {**manifest, "actual_duration_ms": 60_000},
                "fragments": [{
                    "start_ms": 15_000,
                    "end_ms": 30_000,
                    "created_at": before_close,
                    "video_origin": "camera",
                    "audio_origin": "m-track",
                }],
            },
            outages=[{"start_ms": 15_000, "end_ms": 30_000, "confirmed_at": now}],
        )
        self.assertEqual(recovered_duration, 60_000)
        self.assertEqual(recovered_ranges, [[0, 60_000]])

        late_ranges, late_duration, _ = compute_eligible_timeline(
            **{
                **common,
                "actual_elapsed_ms": 60_000,
                "complete_manifest": {**manifest, "actual_duration_ms": 60_000},
                "fragments": [{
                    "start_ms": 15_000,
                    "end_ms": 30_000,
                    "created_at": after_close,
                    "video_origin": "camera",
                    "audio_origin": "m-track",
                }],
            },
            outages=[{"start_ms": 15_000, "end_ms": 30_000, "confirmed_at": now}],
        )
        self.assertEqual(late_duration, 45_000)
        self.assertEqual(late_ranges, [[0, 15_000], [30_000, 60_000]])

        _, missing_elapsed_duration, missing_elapsed_reason = compute_eligible_timeline(
            **{**common, "actual_elapsed_ms": None},
            outages=[],
        )
        self.assertIsNone(missing_elapsed_duration)
        self.assertEqual(missing_elapsed_reason, REASON_ACTUAL_ELAPSED_MISSING)
        missing_manifest = {**manifest, "expected_sequence_ranges": []}
        _, missing_manifest_duration, missing_manifest_reason = compute_eligible_timeline(
            **{**common, "complete_manifest": missing_manifest},
            outages=[],
        )
        self.assertIsNone(missing_manifest_duration)
        self.assertEqual(missing_manifest_reason, REASON_COMPLETION_MANIFEST_INCOMPLETE)

        rounded_up = evaluate_live_attendance(
            watched_ranges_ms=[[0, 2000]],
            eligible_ranges_ms=[[0, 3000]],
            eligible_duration_ms=3000,
            threshold_percent=Decimal("66.67"),
            review_reason="",
        )
        self.assertEqual(rounded_up["attendance_percent"], Decimal("66.67"))
        self.assertEqual(rounded_up["status"], LiveLectureAttendanceEvidence.Status.AWARDED)
        rounded_down = evaluate_live_attendance(
            watched_ranges_ms=[[0, 1000]],
            eligible_ranges_ms=[[0, 3000]],
            eligible_duration_ms=3000,
            threshold_percent=Decimal("33.34"),
            review_reason="",
        )
        self.assertEqual(rounded_down["attendance_percent"], Decimal("33.33"))
        self.assertEqual(rounded_down["status"], LiveLectureAttendanceEvidence.Status.NOT_AWARDED)

    def test_platform_outage_exclusion_recovery_and_post_stop_fragments(self):
        ctx, evidence = self._terminal_attendance(
            elapsed_ms=60_000,
            fragments=[(0, 15_000), (30_000, 15_000), (45_000, 15_000)],
            watched_ranges=[[0, 45_000]],
            threshold=60,
            outages=[
                {"start_ms": 15_000, "end_ms": 30_000},
                {"start_ms": 25_000, "end_ms": 28_000},
            ],
        )
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.eligible_duration_ms, 45_000)
        self.assertEqual(evidence.eligible_watched_ms, 30_000)
        self.assertEqual(evidence.attendance_percent, Decimal("66.67"))
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)

        ctx_recovered, recovered = self._terminal_attendance(
            elapsed_ms=60_000,
            fragments=[
                (0, 15_000), (15_000, 15_000),
                (30_000, 15_000), (45_000, 15_000),
            ],
            watched_ranges=[[0, 54_000]],
            threshold=90,
            outages=[{"start_ms": 15_000, "end_ms": 30_000}],
        )
        finalize_live_attendance_for_session(ctx_recovered.session.session_id)
        recovered.refresh_from_db()
        self.assertEqual(recovered.eligible_duration_ms, 60_000)
        self.assertEqual(recovered.eligible_watched_ms, 54_000)
        self.assertEqual(recovered.attendance_percent, Decimal("90.00"))
        self.assertEqual(recovered.status, LiveLectureAttendanceEvidence.Status.AWARDED)

        ctx_late, late = self._terminal_attendance(
            elapsed_ms=60_000,
            fragments=[(0, 15_000), (15_000, 15_000)],
            watched_ranges=[[0, 30_000]],
            threshold=40,
            outages=[{"start_ms": 15_000, "end_ms": 30_000}],
        )
        LiveLectureFragment.objects.filter(
            session=ctx_late.session, sequence=1,
        ).update(
            created_at=ctx_late.session.actual_stop_utc + timedelta(seconds=1),
        )
        finalize_live_attendance_for_session(ctx_late.session.session_id)
        late.refresh_from_db()
        self.assertEqual(late.eligible_duration_ms, 45_000)
        self.assertEqual(late.eligible_watched_ms, 15_000)
        self.assertEqual(late.attendance_percent, Decimal("33.33"))
        self.assertEqual(late.status, LiveLectureAttendanceEvidence.Status.NOT_AWARDED)

    def test_missing_sequence_inside_outage_finalizes_without_review(self):
        ctx = make_live_context(with_student=True)
        stop_at = ctx.session.capture_anchor_utc + timedelta(milliseconds=60_000)
        make_fragment(ctx.session, 0, start_ms=0, duration_ms=15_000)
        make_fragment(ctx.session, 2, start_ms=30_000, duration_ms=15_000)
        make_fragment(ctx.session, 3, start_ms=45_000, duration_ms=15_000)
        manifest = {
            "version": 1,
            "revision": 1,
            "expected_sequence_ranges": [[0, 3]],
            "actual_duration_ms": 60_000,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [],
            "repair_provenance": [],
            "intended_parts": ["part-a"],
        }
        LiveLectureSession.objects.filter(pk=ctx.session.pk).update(
            capture_state=LiveLectureSession.CaptureState.STOPPED,
            live_state=LiveLectureSession.LiveState.ENDED,
            actual_stop_utc=stop_at,
            actual_elapsed_ms=60_000,
            complete_revision=1,
            complete_manifest=manifest,
            committed_ranges=[[0, 0], [2, 3]],
        )
        LiveLecturePlatformOutage.objects.create(
            session=ctx.session, start_ms=15_000, end_ms=30_000,
        )
        self._set_threshold(90)
        evidence = LiveLectureAttendanceEvidence.objects.create(
            student=ctx.student,
            lecture_session=ctx.session,
            watched_ranges_ms=[[0, 15_000], [30_000, 55_500]],
            unique_watched_ms=40_500,
        )
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED,
        )
        self.assertEqual(evidence.outcome_reason, REASON_THRESHOLD_MET)
        self.assertEqual(evidence.eligible_duration_ms, 45_000)
        self.assertEqual(evidence.eligible_watched_ms, 40_500)
        self.assertEqual(evidence.attendance_percent, Decimal("90.00"))
        self.assertIsNotNone(evidence.awarded_at)

    def test_personal_gaps_zero_eligibility_invalid_outage_and_missing_threshold(self):
        ctx_personal, personal = self._terminal_attendance(
            elapsed_ms=60_000,
            fragments=[(0, 15_000), (45_000, 15_000)],
            watched_ranges=[[0, 30_000]],
            threshold=50,
        )
        finalize_live_attendance_for_session(ctx_personal.session.session_id)
        personal.refresh_from_db()
        self.assertEqual(personal.eligible_duration_ms, 60_000)
        self.assertEqual(personal.eligible_watched_ms, 30_000)
        self.assertEqual(personal.attendance_percent, Decimal("50.00"))
        self.assertEqual(personal.status, LiveLectureAttendanceEvidence.Status.AWARDED)

        ctx_zero, zero = self._terminal_attendance(
            elapsed_ms=60_000,
            fragments=[],
            watched_ranges=[[0, 60_000]],
            threshold=50,
            outages=[{"start_ms": 0, "end_ms": 60_000}],
        )
        finalize_live_attendance_for_session(ctx_zero.session.session_id)
        zero.refresh_from_db()
        self.assertEqual(zero.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW)
        self.assertEqual(zero.outcome_reason, REASON_ELIGIBLE_TIMELINE_ZERO)
        self.assertEqual(zero.eligible_duration_ms, 0)
        self.assertEqual(zero.eligible_watched_ms, 0)
        self.assertIsNone(zero.attendance_percent)
        self.assertEqual(zero.threshold_percent, Decimal("50.00"))
        self.assertIsNone(zero.awarded_at)

        ctx_invalid, invalid = self._terminal_attendance(
            elapsed_ms=60_000,
            fragments=[],
            watched_ranges=[[0, 60_000]],
            threshold=50,
            outages=[{"start_ms": 0, "end_ms": 1000, "source": "guess"}],
        )
        finalize_live_attendance_for_session(ctx_invalid.session.session_id)
        invalid.refresh_from_db()
        self.assertEqual(invalid.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW)
        self.assertEqual(invalid.outcome_reason, REASON_OUTAGE_EVIDENCE_INVALID)
        self.assertIsNone(invalid.eligible_duration_ms)
        self.assertIsNone(invalid.eligible_watched_ms)
        self.assertIsNone(invalid.attendance_percent)
        self.assertIsNone(invalid.awarded_at)

        ctx_missing, missing = self._terminal_attendance(
            elapsed_ms=60_000,
            fragments=[(0, 15_000), (45_000, 15_000)],
            watched_ranges=[[0, 60_000]],
            threshold=None,
            outages=[{"start_ms": 15_000, "end_ms": 30_000}],
        )
        finalize_live_attendance_for_session(ctx_missing.session.session_id)
        missing.refresh_from_db()
        self.assertEqual(missing.status, LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD)
        self.assertEqual(missing.outcome_reason, REASON_THRESHOLD_NOT_CONFIGURED)
        self.assertEqual(missing.eligible_duration_ms, 45_000)
        self.assertEqual(missing.eligible_watched_ms, 45_000)
        self.assertEqual(missing.attendance_percent, Decimal("100.00"))
        self.assertIsNone(missing.threshold_percent)
        self.assertIsNone(missing.awarded_at)

    def test_attendance_policy_and_platform_outage_validation_constraints(self):
        policy = AttendancePolicy.objects.create()
        self.assertIsNone(policy.live_attendance_threshold_percent)
        base_data = {
            "entrance_deadline": "08:00",
            "exit_time": "14:00",
            "buffer_minutes": 5,
            "online_full_days": 7,
            "online_partial_days": 14,
            "online_partial_value": "0.50",
            "live_attendance_threshold_percent": "",
        }
        blank_form = AttendancePolicyForm(data=base_data, instance=policy)
        self.assertIn("live_attendance_threshold_percent", blank_form.fields)
        self.assertFalse(blank_form.fields["live_attendance_threshold_percent"].required)
        self.assertTrue(str(blank_form.fields["live_attendance_threshold_percent"].label).strip())
        self.assertTrue(blank_form.fields["live_attendance_threshold_percent"].help_text)
        self.assertTrue(blank_form.is_valid(), blank_form.errors)
        policy = blank_form.save()
        self.assertIsNone(policy.live_attendance_threshold_percent)

        valid_form = AttendancePolicyForm(
            data={**base_data, "live_attendance_threshold_percent": "80.5"},
            instance=policy,
        )
        self.assertTrue(valid_form.is_valid(), valid_form.errors)
        policy = valid_form.save()
        self.assertEqual(policy.live_attendance_threshold_percent, Decimal("80.50"))

        for bad_value in ("0", "0.99", "100.01", "101"):
            invalid_form = AttendancePolicyForm(
                data={**base_data, "live_attendance_threshold_percent": bad_value},
                instance=policy,
            )
            self.assertFalse(invalid_form.is_valid())
            self.assertIn("live_attendance_threshold_percent", invalid_form.errors)

        bad_clean = AttendancePolicy(
            singleton="invalid-clean",
            live_attendance_threshold_percent=Decimal("0"),
        )
        with self.assertRaises(ValidationError):
            bad_clean.full_clean()
        for bad_value in (Decimal("0"), Decimal("100.01")):
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    AttendancePolicy.objects.filter(pk=policy.pk).update(
                        live_attendance_threshold_percent=bad_value,
                    )
        policy.refresh_from_db()
        self.assertEqual(policy.live_attendance_threshold_percent, Decimal("80.50"))

        ctx = make_live_context()
        valid_outage = LiveLecturePlatformOutage(
            session=ctx.session,
            start_ms=0,
            end_ms=1000,
        )
        valid_outage.full_clean()
        valid_outage.save()
        self.assertIsNotNone(valid_outage.confirmed_at)
        self.assertEqual(valid_outage.source, LiveLecturePlatformOutage.Source.ADMIN)
        for start_ms, end_ms in ((-1, 1000), (1000, 1000), (1000, 500), (0, 86_400_001)):
            with self.assertRaises(ValidationError):
                LiveLecturePlatformOutage(
                    session=ctx.session,
                    start_ms=start_ms,
                    end_ms=end_ms,
                ).full_clean()
        for start_ms, end_ms in ((100, 100), (0, 86_400_001), (-1, 1000)):
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    LiveLecturePlatformOutage.objects.create(
                        session=ctx.session,
                        start_ms=start_ms,
                        end_ms=end_ms,
                    )

    def test_revoke_awarded_recomputes_outage_and_default_preserves_award(self):
        ctx, evidence = self._terminal_attendance(
            elapsed_ms=12_000,
            fragments=[],
            watched_ranges=[[0, 10_800]],
            threshold=80,
        )
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.attendance_percent, Decimal("90.00"))
        self.assertEqual(evidence.eligible_duration_ms, 12_000)
        awarded_at = evidence.awarded_at
        evaluated_at = evidence.evaluated_at
        self.assertIsNotNone(awarded_at)
        self.assertIsNotNone(evaluated_at)

        outage = LiveLecturePlatformOutage.objects.create(
            session=ctx.session, start_ms=0, end_ms=1000,
        )
        default_result = finalize_live_attendance_for_session(ctx.session.session_id)
        self.assertEqual((default_result["updated"], default_result["awarded"]), (0, 0))
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.eligible_duration_ms, 12_000)
        self.assertEqual(evidence.awarded_at, awarded_at)
        self.assertEqual(evidence.evaluated_at, evaluated_at)

        still_awarded = finalize_live_attendance_for_session(
            ctx.session.session_id, revoke_awarded=True,
        )
        self.assertEqual((still_awarded["updated"], still_awarded["awarded"]), (1, 0))
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.eligible_duration_ms, 11_000)
        self.assertEqual(evidence.eligible_watched_ms, 9800)
        self.assertEqual(evidence.attendance_percent, Decimal("89.09"))
        self.assertEqual(evidence.awarded_at, awarded_at)
        self.assertIsNotNone(evidence.evaluated_at)
        reevaluated_at = evidence.evaluated_at

        repeated = finalize_live_attendance_for_session(
            ctx.session.session_id, revoke_awarded=True,
        )
        self.assertEqual((repeated["updated"], repeated["awarded"]), (0, 0))
        evidence.refresh_from_db()
        self.assertEqual(evidence.awarded_at, awarded_at)
        self.assertEqual(evidence.evaluated_at, reevaluated_at)
        self.assertEqual(evidence.eligible_duration_ms, 11_000)

        outage.end_ms = 6600
        outage.save(update_fields=["end_ms"])
        revoked = finalize_live_attendance_for_session(
            ctx.session.session_id, revoke_awarded=True,
        )
        self.assertEqual((revoked["updated"], revoked["awarded"]), (1, 0))
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.NOT_AWARDED,
        )
        self.assertEqual(evidence.outcome_reason, REASON_BELOW_THRESHOLD)
        self.assertIsNone(evidence.awarded_at)
        self.assertEqual(evidence.eligible_duration_ms, 5400)
        self.assertEqual(evidence.eligible_watched_ms, 4200)
        self.assertEqual(evidence.attendance_percent, Decimal("77.78"))
        self.assertEqual(evidence.threshold_percent, Decimal("80.00"))
        revoked_evaluated_at = evidence.evaluated_at
        self.assertIsNotNone(revoked_evaluated_at)

        repeated_revoked = finalize_live_attendance_for_session(
            ctx.session.session_id, revoke_awarded=True,
        )
        self.assertEqual((repeated_revoked["updated"], repeated_revoked["awarded"]), (0, 0))
        evidence.refresh_from_db()
        self.assertIsNone(evidence.awarded_at)
        self.assertEqual(evidence.evaluated_at, revoked_evaluated_at)

        outage.delete()
        restored = finalize_live_attendance_for_session(
            ctx.session.session_id, revoke_awarded=True,
        )
        self.assertEqual((restored["updated"], restored["awarded"]), (1, 1))
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.attendance_percent, Decimal("90.00"))
        self.assertIsNotNone(evidence.awarded_at)

    def test_platform_outage_admin_save_and_delete_refinalize_attendance(self):
        ctx, evidence = self._terminal_attendance(
            elapsed_ms=12_000,
            fragments=[],
            watched_ranges=[[0, 10_800]],
            threshold=80,
        )
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        outage_admin = LiveLecturePlatformOutageAdmin(LiveLecturePlatformOutage, admin.site)
        request = SimpleNamespace(user=ctx.admin)

        outage = LiveLecturePlatformOutage(
            session=ctx.session, start_ms=0, end_ms=6600,
        )
        outage_admin.save_model(request, outage, None, False)
        outage.refresh_from_db()
        self.assertEqual(outage.confirmed_by_id, ctx.admin.pk)
        self.assertIsNotNone(outage.confirmed_at)
        self.assertEqual(outage.source, LiveLecturePlatformOutage.Source.ADMIN)
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.NOT_AWARDED,
        )
        self.assertEqual(evidence.attendance_percent, Decimal("77.78"))
        self.assertIsNone(evidence.awarded_at)

        outage.end_ms = 3000
        outage_admin.save_model(request, outage, None, True)
        outage.refresh_from_db()
        self.assertEqual(outage.confirmed_by_id, ctx.admin.pk)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.eligible_duration_ms, 9000)
        self.assertEqual(evidence.eligible_watched_ms, 7800)
        self.assertEqual(evidence.attendance_percent, Decimal("86.67"))
        self.assertIsNotNone(evidence.awarded_at)
        awarded_at = evidence.awarded_at

        outage_admin.delete_model(request, outage)
        self.assertFalse(
            LiveLecturePlatformOutage.objects.filter(pk=outage.pk).exists()
        )
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.eligible_duration_ms, 12_000)
        self.assertEqual(evidence.eligible_watched_ms, 10_800)
        self.assertEqual(evidence.attendance_percent, Decimal("90.00"))
        self.assertEqual(evidence.awarded_at, awarded_at)

        ctx2, evidence2 = self._terminal_attendance(
            elapsed_ms=12_000,
            fragments=[],
            watched_ranges=[[0, 10_800]],
            threshold=80,
        )
        finalize_live_attendance_for_session(ctx2.session.session_id)
        outage1 = LiveLecturePlatformOutage(session=ctx.session, start_ms=0, end_ms=6600)
        outage2 = LiveLecturePlatformOutage(session=ctx2.session, start_ms=0, end_ms=6600)
        outage_admin.save_model(request, outage1, None, False)
        outage_admin.save_model(SimpleNamespace(user=ctx2.admin), outage2, None, False)
        evidence.refresh_from_db()
        evidence2.refresh_from_db()
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.NOT_AWARDED,
        )
        self.assertEqual(
            evidence2.status, LiveLectureAttendanceEvidence.Status.NOT_AWARDED,
        )
        outage_admin.delete_queryset(
            request,
            LiveLecturePlatformOutage.objects.filter(pk__in=[outage1.pk, outage2.pk]),
        )
        self.assertFalse(
            LiveLecturePlatformOutage.objects.filter(
                pk__in=[outage1.pk, outage2.pk],
            ).exists()
        )
        evidence.refresh_from_db()
        evidence2.refresh_from_db()
        for record in (evidence, evidence2):
            self.assertEqual(record.status, LiveLectureAttendanceEvidence.Status.AWARDED)
            self.assertEqual(record.eligible_duration_ms, 12_000)
            self.assertEqual(record.attendance_percent, Decimal("90.00"))
            self.assertIsNotNone(record.awarded_at)

        active_ctx = make_live_context(with_student=True)
        active_evidence = LiveLectureAttendanceEvidence.objects.create(
            student=active_ctx.student,
            lecture_session=active_ctx.session,
            watched_ranges_ms=[[0, 3000]],
            unique_watched_ms=3000,
        )
        active_before = {
            "status": active_evidence.status,
            "outcome_reason": active_evidence.outcome_reason,
            "eligible_duration_ms": active_evidence.eligible_duration_ms,
            "eligible_watched_ms": active_evidence.eligible_watched_ms,
            "attendance_percent": active_evidence.attendance_percent,
            "threshold_percent": active_evidence.threshold_percent,
            "awarded_at": active_evidence.awarded_at,
            "evaluated_at": active_evidence.evaluated_at,
            "updated_at": active_evidence.updated_at,
            "watched_ranges_ms": active_evidence.watched_ranges_ms,
            "unique_watched_ms": active_evidence.unique_watched_ms,
        }
        active_request = SimpleNamespace(user=active_ctx.admin)
        active_outage = LiveLecturePlatformOutage(
            session=active_ctx.session, start_ms=0, end_ms=3000,
        )
        outage_admin.save_model(active_request, active_outage, None, False)
        active_outage.refresh_from_db()
        self.assertEqual(active_outage.confirmed_by_id, active_ctx.admin.pk)
        self.assertTrue(
            LiveLecturePlatformOutage.objects.filter(pk=active_outage.pk).exists()
        )
        active_evidence.refresh_from_db()
        for field, value in active_before.items():
            self.assertEqual(getattr(active_evidence, field), value)

        outage_admin.delete_model(active_request, active_outage)
        self.assertFalse(
            LiveLecturePlatformOutage.objects.filter(pk=active_outage.pk).exists()
        )
        active_evidence.refresh_from_db()
        for field, value in active_before.items():
            self.assertEqual(getattr(active_evidence, field), value)

        active_outage2 = LiveLecturePlatformOutage(
            session=active_ctx.session, start_ms=3000, end_ms=6000,
        )
        outage_admin.save_model(active_request, active_outage2, None, False)
        outage_admin.delete_queryset(
            active_request,
            LiveLecturePlatformOutage.objects.filter(pk=active_outage2.pk),
        )
        self.assertFalse(
            LiveLecturePlatformOutage.objects.filter(pk=active_outage2.pk).exists()
        )
        active_evidence.refresh_from_db()
        for field, value in active_before.items():
            self.assertEqual(getattr(active_evidence, field), value)

    def test_session_admin_reevaluate_action_finalizes_stopped_only(self):
        ctx, evidence = self._terminal_attendance(
            elapsed_ms=12_000,
            fragments=[],
            watched_ranges=[[0, 9000]],
            threshold=None,
        )
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD)
        self.assertEqual(evidence.outcome_reason, REASON_THRESHOLD_NOT_CONFIGURED)
        self._set_threshold(75)

        active_ctx = make_live_context(with_student=True)
        active_evidence = LiveLectureAttendanceEvidence.objects.create(
            student=active_ctx.student,
            lecture_session=active_ctx.session,
            watched_ranges_ms=[[0, 3000]],
            unique_watched_ms=3000,
        )
        active_updated_at = active_evidence.updated_at

        session_admin = LiveLectureSessionAdmin(LiveLectureSession, admin.site)
        request = SimpleNamespace(user=ctx.admin, GET={})
        actions = session_admin.get_actions(request)
        self.assertIn("reevaluate_live_attendance", actions)
        self.assertTrue(str(actions["reevaluate_live_attendance"][2]).strip())
        queryset = LiveLectureSession.objects.filter(
            pk__in=[ctx.session.pk, active_ctx.session.pk],
        )
        with patch.object(session_admin, "message_user") as message_user:
            with translation.override("en"):
                session_admin.reevaluate_live_attendance(request, queryset)
            message_user.assert_called_once()
            message = str(message_user.call_args.args[1])
        self.assertIn("1 stopped session(s)", message)
        self.assertIn("1 evidence record(s) updated, 1 newly awarded", message)
        self.assertIn("skipped 1 non-stopped session(s)", message)

        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.attendance_percent, Decimal("75.00"))
        self.assertEqual(evidence.threshold_percent, Decimal("75.00"))
        self.assertIsNotNone(evidence.awarded_at)
        awarded_at = evidence.awarded_at
        active_evidence.refresh_from_db()
        self.assertEqual(active_evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_THRESHOLD)
        self.assertIsNone(active_evidence.eligible_duration_ms)
        self.assertIsNone(active_evidence.awarded_at)
        self.assertIsNone(active_evidence.evaluated_at)
        self.assertEqual(active_evidence.updated_at, active_updated_at)

        self._set_threshold(100)
        with patch.object(session_admin, "message_user") as message_user:
            with translation.override("en"):
                session_admin.reevaluate_live_attendance(request, queryset)
            message = str(message_user.call_args.args[1])
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertEqual(evidence.awarded_at, awarded_at)
        self.assertEqual(evidence.threshold_percent, Decimal("75.00"))
        self.assertIn("0 evidence record(s) updated, 0 newly awarded", message)
        self.assertIn("skipped 1 non-stopped session(s)", message)


@skipUnless(FFMPEG_AVAILABLE, "ffmpeg and ffprobe are required for synthetic MPEG-TS fixtures")
class LiveLateFragmentAttendanceTests(LiveSettingsMixin, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fixture_dir = tempfile.TemporaryDirectory(prefix="live-v2-late-")
        cls.body = ensure_valid_mpegts(
            Path(cls._fixture_dir.name) / "fragment.ts",
        )

    @classmethod
    def tearDownClass(cls):
        cls._fixture_dir.cleanup()
        super().tearDownClass()

    @staticmethod
    def _metadata(
        session,
        body,
        *,
        sequence,
        start_ms,
        duration_ms=6000,
        video_origin="camera",
        audio_origin="m-track",
    ):
        return {
            "version": 1,
            "session_id": str(session.session_id),
            "sequence": sequence,
            "generation": 1,
            "start_ms": start_ms,
            "end_ms": start_ms + duration_ms,
            "duration_ms": duration_ms,
            "size_bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "video_origin": video_origin,
            "audio_origin": audio_origin,
            "discontinuity": False,
        }

    def _stopped_session(
        self,
        *,
        elapsed_ms,
        expected_ranges,
        committed_ranges,
        fragments,
        watched,
        threshold=80,
        outages=(),
    ):
        ctx = make_live_context(with_student=True)
        anchor = timezone.now() - timedelta(minutes=10)
        LiveLectureSession.objects.filter(pk=ctx.session.pk).update(
            capture_anchor_utc=anchor,
            committed_ranges=list(committed_ranges),
        )
        for sequence, start_ms, duration_ms in fragments:
            make_fragment(
                ctx.session,
                sequence,
                start_ms=start_ms,
                duration_ms=duration_ms,
            )
        for start_ms, end_ms in outages:
            LiveLecturePlatformOutage.objects.create(
                session=ctx.session,
                start_ms=start_ms,
                end_ms=end_ms,
            )
        evidence = LiveLectureAttendanceEvidence.objects.create(
            student=ctx.student,
            lecture_session=ctx.session,
            watched_ranges_ms=list(watched),
            unique_watched_ms=interval_size(watched),
        )
        _set_attendance_threshold(threshold)
        stop_live_session(ctx.session.session_id, {
            "version": 1,
            "reason": "scheduled",
            "actual_stop_utc": (
                (anchor + timedelta(milliseconds=elapsed_ms))
                .isoformat()
                .replace("+00:00", "Z")
            ),
            "actual_elapsed_ms": elapsed_ms,
        })
        complete_live_session(ctx.session.session_id, {
            "version": 1,
            "revision": 1,
            "expected_sequence_ranges": list(expected_ranges),
            "actual_duration_ms": elapsed_ms,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [],
            "repair_provenance": [],
            "intended_parts": list(ctx.session.schedule.intended_parts or []),
        })
        ctx.session.refresh_from_db()
        evidence.refresh_from_db()
        return ctx, evidence, anchor

    def test_late_fragment_resolves_review_without_extra_watch_credit(self):
        ctx, evidence, _anchor = self._stopped_session(
            elapsed_ms=12_000,
            expected_ranges=[[0, 1]],
            committed_ranges=[[0, 0]],
            fragments=[(0, 0, 6000)],
            watched=[[0, 9600]],
            threshold=80,
        )
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW,
        )
        self.assertEqual(
            evidence.outcome_reason, REASON_COMPLETION_EVIDENCE_MISSING,
        )
        self.assertIsNone(evidence.awarded_at)
        self.assertEqual(evidence.watched_ranges_ms, [[0, 9600]])
        self.assertEqual(evidence.unique_watched_ms, 9600)

        metadata = self._metadata(
            ctx.session, self.body, sequence=1, start_ms=6000,
        )
        session, created = ingest_fragment(
            ctx.session.session_id, 1, metadata, self.body,
        )
        self.assertTrue(created)
        self.assertEqual(session.committed_ranges, [[0, 1]])
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED,
        )
        self.assertEqual(evidence.outcome_reason, REASON_THRESHOLD_MET)
        self.assertEqual(evidence.eligible_duration_ms, 12_000)
        self.assertEqual(evidence.eligible_watched_ms, 9600)
        self.assertEqual(evidence.attendance_percent, Decimal("80.00"))
        self.assertIsNotNone(evidence.awarded_at)
        self.assertEqual(evidence.watched_ranges_ms, [[0, 9600]])
        self.assertEqual(evidence.unique_watched_ms, 9600)
        evaluated_at = evidence.evaluated_at
        awarded_at = evidence.awarded_at

        with patch(
            "management_system.live_streaming.finalize_live_attendance_for_session",
            wraps=finalize_live_attendance_for_session,
        ) as finalizer:
            _session, retry_created = ingest_fragment(
                ctx.session.session_id, 1, metadata, self.body,
            )
        self.assertFalse(retry_created)
        finalizer.assert_called_once_with(ctx.session.session_id, revoke_awarded=True)
        evidence.refresh_from_db()
        self.assertEqual(evidence.evaluated_at, evaluated_at)
        self.assertEqual(evidence.awarded_at, awarded_at)

        stored = self.live_storage / str(ctx.session.session_id) / "0001.ts"
        stored.unlink()
        with patch(
            "management_system.live_streaming.finalize_live_attendance_for_session",
            wraps=finalize_live_attendance_for_session,
        ) as finalizer:
            _session, restored_created = ingest_fragment(
                ctx.session.session_id, 1, metadata, self.body,
            )
        self.assertFalse(restored_created)
        finalizer.assert_called_once_with(ctx.session.session_id, revoke_awarded=True)
        self.assertEqual(stored.read_bytes(), self.body)
        evidence.refresh_from_db()
        self.assertEqual(evidence.evaluated_at, evaluated_at)
        self.assertEqual(evidence.awarded_at, awarded_at)

        repeated = finalize_live_attendance_for_session(
            ctx.session.session_id, revoke_awarded=True,
        )
        self.assertEqual((repeated["updated"], repeated["awarded"]), (0, 0))

    def test_late_invalidating_fragment_revokes_award_to_pending_review(self):
        cases = (
            (
                "black",
                {"video_origin": "black"},
                REASON_BLACK_VIDEO,
            ),
            (
                "non_mtrack",
                {"audio_origin": "silence"},
                REASON_NON_MTRACK_AUDIO,
            ),
        )
        for label, overrides, expected_reason in cases:
            with self.subTest(label=label):
                ctx, evidence, _anchor = self._stopped_session(
                    elapsed_ms=18_000,
                    expected_ranges=[[0, 2]],
                    committed_ranges=[[0, 0], [2, 2]],
                    fragments=[(0, 0, 6000), (2, 12_000, 6000)],
                    watched=[[0, 6000], [12_000, 18_000]],
                    threshold=80,
                    outages=[(6000, 12_000)],
                )
                self.assertEqual(
                    evidence.status,
                    LiveLectureAttendanceEvidence.Status.AWARDED,
                )
                self.assertEqual(evidence.eligible_duration_ms, 12_000)
                self.assertEqual(evidence.attendance_percent, Decimal("100.00"))
                self.assertIsNotNone(evidence.awarded_at)

                metadata = self._metadata(
                    ctx.session,
                    self.body,
                    sequence=1,
                    start_ms=6000,
                    **overrides,
                )
                _session, created = ingest_fragment(
                    ctx.session.session_id, 1, metadata, self.body,
                )
                self.assertTrue(created)
                evidence.refresh_from_db()
                self.assertEqual(
                    evidence.status,
                    LiveLectureAttendanceEvidence.Status.PENDING_REVIEW,
                )
                self.assertEqual(evidence.outcome_reason, expected_reason)
                self.assertIsNone(evidence.awarded_at)
                self.assertIsNotNone(evidence.evaluated_at)
                self.assertEqual(evidence.eligible_duration_ms, 12_000)
                self.assertEqual(
                    evidence.watched_ranges_ms,
                    [[0, 6000], [12_000, 18_000]],
                )

    def test_retry_after_finalizer_crash_reconciles_late_fragment(self):
        ctx, evidence, _anchor = self._stopped_session(
            elapsed_ms=18_000,
            expected_ranges=[[0, 2]],
            committed_ranges=[[0, 0], [2, 2]],
            fragments=[(0, 0, 6000), (2, 12_000, 6000)],
            watched=[[0, 6000], [12_000, 18_000]],
            threshold=80,
            outages=[(6000, 12_000)],
        )
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED,
        )
        metadata = self._metadata(
            ctx.session,
            self.body,
            sequence=1,
            start_ms=6000,
            video_origin="black",
        )
        with patch(
            "management_system.live_streaming.finalize_live_attendance_for_session",
            side_effect=RuntimeError("simulated crash after fragment commit"),
        ):
            with self.assertRaises(RuntimeError):
                ingest_fragment(ctx.session.session_id, 1, metadata, self.body)
        self.assertTrue(
            LiveLectureFragment.objects.filter(
                session=ctx.session, sequence=1, video_origin="black",
            ).exists()
        )
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED,
        )

        _session, retry_created = ingest_fragment(
            ctx.session.session_id, 1, metadata, self.body,
        )
        self.assertFalse(retry_created)
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW,
        )
        self.assertEqual(evidence.outcome_reason, REASON_BLACK_VIDEO)
        self.assertIsNone(evidence.awarded_at)
        evaluated_at = evidence.evaluated_at

        _session, second_created = ingest_fragment(
            ctx.session.session_id, 1, metadata, self.body,
        )
        self.assertFalse(second_created)
        evidence.refresh_from_db()
        self.assertEqual(evidence.evaluated_at, evaluated_at)
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.PENDING_REVIEW,
        )

    def test_active_fragment_ingest_does_not_finalize_terminal_attendance(self):
        ctx = make_live_context()
        metadata = self._metadata(
            ctx.session, self.body, sequence=0, start_ms=0,
        )
        with patch(
            "management_system.live_streaming.finalize_live_attendance_for_session"
        ) as finalizer:
            session, created = ingest_fragment(
                ctx.session.session_id, 0, metadata, self.body,
            )
        self.assertTrue(created)
        finalizer.assert_not_called()
        session.refresh_from_db()
        self.assertEqual(session.committed_ranges, [[0, 0]])
        self.assertEqual(
            session.capture_state,
            LiveLectureSession.CaptureState.RECORDING,
        )


class LiveAttendanceConcurrencyTests(LiveSettingsMixin, TransactionTestCase):
    def test_concurrent_finalization_awards_once_without_duplicate_effect(self):
        ctx, evidence = LiveAttendanceAwardTests._terminal_attendance(
            SimpleNamespace(_set_threshold=_set_attendance_threshold),
            elapsed_ms=12_000,
            fragments=[(0, 6000), (6000, 6000)],
            watched_ranges=[[0, 12_000]],
            threshold=80,
        )
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                results.append(finalize_live_attendance_for_session(ctx.session.session_id))
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(result["awarded"] for result in results), [0, 1])
        self.assertEqual(sum(result["updated"] for result in results), 1)
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED)
        self.assertIsNotNone(evidence.awarded_at)
        awarded_at = evidence.awarded_at
        evaluated_at = evidence.evaluated_at

        repeated = finalize_live_attendance_for_session(ctx.session.session_id)
        self.assertEqual((repeated["updated"], repeated["awarded"]), (0, 0))
        evidence.refresh_from_db()
        self.assertEqual(evidence.awarded_at, awarded_at)
        self.assertEqual(evidence.evaluated_at, evaluated_at)


class LivePlayerBehaviorTests(LiveSettingsMixin, TestCase):
    def _active_session(self, fragments, committed_ranges):
        ctx = make_live_context(with_student=True)
        for sequence, start_ms in fragments:
            make_fragment(
                ctx.session, sequence, start_ms=start_ms, duration_ms=6000,
            )
        LiveLectureSession.objects.filter(pk=ctx.session.pk).update(
            committed_ranges=committed_ranges,
        )
        ctx.session.refresh_from_db()
        return ctx

    def test_new_viewing_session_replaces_prior_token(self):
        ctx = self._active_session([(0, 0), (1, 6000)], [[0, 1]])
        view1, token1, _start, _resume = start_live_viewing_session(ctx.student, ctx.session)
        view2, token2, _start2, _resume2 = start_live_viewing_session(ctx.student, ctx.session)
        view1.refresh_from_db()
        self.assertIsNotNone(view1.ended_at)
        with self.assertRaises(LivePlaybackError) as raised:
            authorize_live_view(ctx.student, view1.session_id, token1)
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(raised.exception.code, "viewer_expired")
        self.assertEqual(
            authorize_live_view(ctx.student, view2.session_id, token2).pk,
            view2.pk,
        )

    def test_expired_60s_lease_rejects_heartbeat(self):
        ctx = self._active_session([(0, 0), (1, 6000)], [[0, 1]])
        view, token, _start, _resume = start_live_viewing_session(ctx.student, ctx.session)
        now = timezone.now()
        LiveViewingSession.objects.filter(pk=view.pk).update(
            created_at=now - timedelta(seconds=120),
            expires_at=now - timedelta(seconds=1),
        )
        with self.assertRaises(LivePlaybackError) as raised:
            authorize_live_view(ctx.student, view.session_id, token)
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(raised.exception.code, "viewer_expired")
        with self.assertRaises(LivePlaybackError) as raised:
            apply_live_heartbeat(ctx.student, {
                "version": 1,
                "viewer_session_id": view.session_id,
                "token": token,
                "sequence": 1,
                "active_ms": 0,
                "watched_ranges_ms": [],
            })
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(raised.exception.code, "viewer_expired")

    def test_resume_cursor_in_earlier_committed_range_returns_resume_playlist(self):
        ctx = self._active_session(
            [(0, 0), (1, 6000), (4, 24000), (5, 30000)],
            [[0, 1], [4, 5]],
        )
        view, token, _start, _resume = start_live_viewing_session(ctx.student, ctx.session)
        LiveLectureAttendanceEvidence.objects.filter(
            student=ctx.student, lecture_session=ctx.session,
        ).update(last_position_ms=2000)
        playlist = build_live_playlist(
            ctx.student, ctx.session.session_id, view.session_id, token,
        )
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:0", playlist)
        self.assertIn("#EXT-X-START:TIME-OFFSET=2.000,PRECISE=YES", playlist)
        self.assertIn(reverse("live-lecture-segment", args=[ctx.session.session_id, 0]), playlist)
        self.assertIn(reverse("live-lecture-segment", args=[ctx.session.session_id, 1]), playlist)
        self.assertNotIn(reverse("live-lecture-segment", args=[ctx.session.session_id, 4]), playlist)
        self.assertNotIn(reverse("live-lecture-segment", args=[ctx.session.session_id, 5]), playlist)

    def test_resume_cursor_in_media_gap_waits_for_backfill(self):
        ctx = self._active_session([(0, 0), (2, 12000)], [[0, 0], [2, 2]])
        view, token, _start, _resume = start_live_viewing_session(ctx.student, ctx.session)
        LiveLectureAttendanceEvidence.objects.filter(
            student=ctx.student, lecture_session=ctx.session,
        ).update(last_position_ms=8000)
        with self.assertRaises(LivePlaybackError) as raised:
            build_live_playlist(
                ctx.student, ctx.session.session_id, view.session_id, token,
            )
        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(raised.exception.code, "live_waiting_for_media")

class LiveAttendanceOfflineIntegrationTests(LiveSettingsMixin, TestCase):
    def _offline_live_award(self):
        ctx = make_live_context(with_student=True)
        ctx.student.study_mode = "offline"
        ctx.student.save(update_fields=["study_mode"])
        policy = AttendancePolicy.load()
        evidence = LiveLectureAttendanceEvidence.objects.create(
            student=ctx.student,
            lecture_session=ctx.session,
            status=LiveLectureAttendanceEvidence.Status.AWARDED,
            awarded_at=timezone.now(),
            watched_ranges_ms=[[0, 6000]],
            unique_watched_ms=6000,
        )
        return ctx, evidence, policy

    def test_awarded_live_day_credits_once_without_creating_scan_records(self):
        ctx, _evidence, policy = self._offline_live_award()
        student = ctx.student
        offering = ctx.offering
        scope = ctx.academic_year_level
        meeting_date = ctx.meeting.meeting_date
        self.assertEqual(AttendanceRecord.objects.filter(student=student).count(), 0)
        keys = awarded_live_attendance_keys(
            student_ids=[student.pk],
            offering_ids=[offering.pk],
            starts_on=meeting_date,
            ends_on=meeting_date,
        )
        self.assertEqual(keys, {(student.pk, offering.pk, meeting_date)})
        day = grade_attendance_day(None, None, policy, live_awarded=True)
        self.assertEqual(day.grade, Decimal("1"))
        self.assertEqual(day.status, AttendanceDayStatus.ON_TIME)
        self.assertEqual(
            attendance_scores_for_students(
                student_ids=[student.pk],
                course_offering=offering,
                starts_on=meeting_date,
                ends_on=meeting_date,
                policy=policy,
            ),
            {student.pk: Decimal("1")},
        )

        meetings = attendance_matrix_meetings(
            scope,
            offering_id=offering.pk,
            starts_on=meeting_date,
            ends_on=meeting_date,
        )
        self.assertEqual(len(meetings), 1)
        complete_ids = list(
            attendance_matrix_student_queryset(
                scope, meetings, status="complete"
            ).values_list("pk", flat=True)
        )
        self.assertEqual(complete_ids, [student.pk])
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    scope, meetings, status="incomplete"
                ).values_list("pk", flat=True)
            ),
            [],
        )
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    scope, meetings, status="absent"
                ).values_list("pk", flat=True)
            ),
            [],
        )
        page = Paginator(
            attendance_matrix_student_queryset(scope, meetings), 25
        ).get_page(1)
        matrix_rows = attendance_matrix_page(page, meetings, policy=policy)
        self.assertEqual(len(matrix_rows), 1)
        matrix_row = matrix_rows[0]
        self.assertEqual(matrix_row["full_days"], 1)
        self.assertEqual(matrix_row["fully_scanned_days"], 0)
        self.assertEqual(matrix_row["absent_days"], 0)
        self.assertEqual(matrix_row["score"], 1)
        cell = matrix_row["cells"][0]
        self.assertTrue(cell["live_awarded"])
        self.assertEqual(cell["status"], AttendanceDayStatus.ON_TIME)

        progress = student_course_progress_data(student, [offering])[offering.pk]
        self.assertEqual(progress["attendance_total"], 1)
        self.assertEqual(progress["attendance_scanned"], 1)

        Lesson.objects.create(
            name=f"published-live-credit-{uuid4().hex[:8]}",
            description="",
            links="[]",
            course_offering=offering,
            status=PublicationStatus.PUBLISHED,
            opening_date=timezone.now(),
        )
        enrollment = student.enrollments.get(
            academic_year_level=scope, course_offering__isnull=True
        )
        facts = load_report_facts(scope, offering.pk)
        report_rows = build_report_page_rows(
            [enrollment], scope, course_offering_id=offering.pk, facts=facts
        )
        report_row = report_rows[0]
        self.assertEqual(report_row["expected"], 1)
        self.assertEqual(report_row["valid"], 1)
        self.assertEqual(report_row["fully_scanned"], 0)
        self.assertEqual(report_row["invalid"], 0)
        self.assertEqual(report_row["absent"], 0)
        self.assertEqual(report_row["attendance_score"], Decimal("1"))
        self.assertEqual(report_row["attendance_rate"], 100.0)
        self.assertEqual(report_row["absence_rate"], 0.0)
        streamed_rows = list(
            iter_report_data(scope, course_offering_id=offering.pk)
        )
        self.assertEqual(streamed_rows[0]["valid"], 1)

        with translation.override("en"):
            workbook_file = build_report_workbook(
                scope, course_offering_id=offering.pk
            )
        from openpyxl import load_workbook

        workbook = load_workbook(workbook_file, read_only=True)
        daily_sheet = workbook.worksheets[2]
        daily_rows = list(daily_sheet.iter_rows(values_only=True))
        matching = [
            row
            for row in daily_rows[1:]
            if row[0] == student.pk and str(row[4]) == meeting_date.isoformat()
        ]
        self.assertTrue(matching)
        self.assertIn(matching[0][6], (None, ""))
        self.assertIn(matching[0][7], (None, ""))
        self.assertEqual(matching[0][8], "On time")
        self.assertEqual(matching[0][9], 1)
        workbook.close()

        AttendanceRecord.objects.create(
            student=student,
            course_offering=offering,
            attendance_date=meeting_date,
            action=AttendanceRecord.Action.ENTRANCE,
            source=AttendanceRecord.Source.SCAN,
        )
        AttendanceRecord.objects.create(
            student=student,
            course_offering=offering,
            attendance_date=meeting_date,
            action=AttendanceRecord.Action.EXIT,
            source=AttendanceRecord.Source.SCAN,
        )
        self.assertEqual(
            attendance_scores_for_students(
                student_ids=[student.pk],
                course_offering=offering,
                starts_on=meeting_date,
                ends_on=meeting_date,
                policy=policy,
            ),
            {student.pk: Decimal("1")},
        )
        progress_after = student_course_progress_data(student, [offering])[offering.pk]
        self.assertEqual(progress_after["attendance_scanned"], 1)
        row_after = build_report_page_rows(
            [enrollment], scope, course_offering_id=offering.pk, facts=facts
        )[0]
        self.assertEqual(row_after["valid"], 1)
        self.assertEqual(row_after["fully_scanned"], 1)
        self.assertEqual(row_after["attendance_score"], Decimal("1"))
        self.assertEqual(
            attendance_matrix_page(
                Paginator(
                    attendance_matrix_student_queryset(scope, meetings), 25
                ).get_page(1),
                meetings,
                policy=policy,
            )[0]["score"],
            1,
        )

    def test_incomplete_filter_is_per_day_despite_other_day_live_award(self):
        ctx, _evidence, policy = self._offline_live_award()
        student = ctx.student
        offering = ctx.offering
        scope = ctx.academic_year_level
        first_meeting = ctx.meeting
        second_meeting = AcademicYearLevelMeeting.objects.create(
            academic_year_level=scope,
            meeting_date=first_meeting.meeting_date + timedelta(days=2),
            course_offering=offering,
        )
        AttendanceRecord.objects.create(
            student=student,
            course_offering=offering,
            attendance_date=second_meeting.meeting_date,
            action=AttendanceRecord.Action.ENTRANCE,
            source=AttendanceRecord.Source.SCAN,
        )
        absent_student = make_user("student")
        absent_student.study_mode = "offline"
        absent_student.save(update_fields=["study_mode"])
        Enrollment.objects.create(
            student=absent_student,
            academic_year_level=scope,
            enrollment_type=Enrollment.Type.NORMAL,
            status=Enrollment.Status.ACTIVE,
        )
        meetings = attendance_matrix_meetings(
            scope,
            offering_id=offering.pk,
            starts_on=first_meeting.meeting_date,
            ends_on=second_meeting.meeting_date,
        )
        self.assertEqual(len(meetings), 2)
        incomplete_ids = list(
            attendance_matrix_student_queryset(
                scope, meetings, status="incomplete",
            ).values_list("pk", flat=True)
        )
        self.assertEqual(incomplete_ids, [student.pk])
        filtered_ids = list(
            attendance_matrix_student_queryset(
                scope,
                meetings,
                source="auto",
                action="exit",
                status="incomplete",
            ).values_list("pk", flat=True)
        )
        self.assertEqual(filtered_ids, [student.pk])
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    scope, meetings, status="complete",
                ).values_list("pk", flat=True)
            ),
            [student.pk],
        )
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    scope, meetings, status="scanned",
                ).values_list("pk", flat=True)
            ),
            [student.pk],
        )
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    scope, meetings, status="absent",
                ).values_list("pk", flat=True)
            ),
            [absent_student.pk],
        )
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    scope, meetings, status="not_scanned",
                ).values_list("pk", flat=True)
            ),
            [absent_student.pk],
        )
        page = Paginator(
            attendance_matrix_student_queryset(
                scope, meetings, status="incomplete",
            ),
            25,
        ).get_page(1)
        rows = attendance_matrix_page(page, meetings, policy=policy)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["student"].pk, student.pk)
        self.assertEqual(row["full_days"], 1)
        self.assertEqual(row["incomplete_days"], 1)
        first_cell, second_cell = row["cells"]
        self.assertTrue(first_cell["live_awarded"])
        self.assertEqual(first_cell["status"], AttendanceDayStatus.ON_TIME)
        self.assertFalse(second_cell["live_awarded"])
        self.assertEqual(second_cell["status"], AttendanceDayStatus.INCOMPLETE)

        filtered_page = Paginator(
            attendance_matrix_student_queryset(
                scope,
                meetings,
                source="auto",
                action="exit",
                status="incomplete",
            ),
            25,
        ).get_page(1)
        filtered_rows = attendance_matrix_page(
            filtered_page,
            meetings,
            source="auto",
            action="exit",
            policy=policy,
        )
        self.assertEqual(len(filtered_rows), 1)
        self.assertEqual(filtered_rows[0]["student"].pk, student.pk)
        self.assertEqual(
            filtered_rows[0]["cells"][1]["status"],
            AttendanceDayStatus.INCOMPLETE,
        )
        self.assertIsNone(filtered_rows[0]["cells"][1]["entrance"])

    def test_same_day_live_award_resolves_incomplete_day(self):
        ctx = make_live_context(with_student=True)
        ctx.student.study_mode = "offline"
        ctx.student.save(update_fields=["study_mode"])
        LiveLectureAttendanceEvidence.objects.create(
            student=ctx.student,
            lecture_session=ctx.session,
            status=LiveLectureAttendanceEvidence.Status.AWARDED,
            awarded_at=timezone.now(),
            watched_ranges_ms=[[0, 6000]],
            unique_watched_ms=6000,
        )
        AttendanceRecord.objects.create(
            student=ctx.student,
            course_offering=ctx.offering,
            attendance_date=ctx.meeting.meeting_date,
            action=AttendanceRecord.Action.ENTRANCE,
            source=AttendanceRecord.Source.SCAN,
        )
        policy = AttendancePolicy.load()
        meetings = attendance_matrix_meetings(
            ctx.academic_year_level,
            offering_id=ctx.offering.pk,
            starts_on=ctx.meeting.meeting_date,
            ends_on=ctx.meeting.meeting_date,
        )
        self.assertEqual(len(meetings), 1)
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    ctx.academic_year_level, meetings, status="incomplete",
                ).values_list("pk", flat=True)
            ),
            [],
        )
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    ctx.academic_year_level, meetings, status="complete",
                ).values_list("pk", flat=True)
            ),
            [ctx.student.pk],
        )
        self.assertEqual(
            list(
                attendance_matrix_student_queryset(
                    ctx.academic_year_level, meetings, status="scanned",
                ).values_list("pk", flat=True)
            ),
            [ctx.student.pk],
        )
        page = Paginator(
            attendance_matrix_student_queryset(
                ctx.academic_year_level, meetings, status="all",
            ),
            25,
        ).get_page(1)
        row = attendance_matrix_page(page, meetings, policy=policy)[0]
        self.assertTrue(row["cells"][0]["live_awarded"])
        self.assertEqual(row["cells"][0]["status"], AttendanceDayStatus.ON_TIME)
        self.assertEqual(row["full_days"], 1)
        self.assertEqual(row["incomplete_days"], 0)

    def test_incomplete_filter_paginates_in_sql(self):
        ctx = make_live_context(with_student=True)
        ctx.student.study_mode = "offline"
        ctx.student.save(update_fields=["study_mode"])
        students = [ctx.student]
        for _index in range(2):
            extra = make_user("student")
            extra.study_mode = "offline"
            extra.save(update_fields=["study_mode"])
            Enrollment.objects.create(
                student=extra,
                academic_year_level=ctx.academic_year_level,
                enrollment_type=Enrollment.Type.NORMAL,
                status=Enrollment.Status.ACTIVE,
            )
            students.append(extra)
        for student in students:
            AttendanceRecord.objects.create(
                student=student,
                course_offering=ctx.offering,
                attendance_date=ctx.meeting.meeting_date,
                action=AttendanceRecord.Action.ENTRANCE,
                source=AttendanceRecord.Source.SCAN,
            )
        meetings = attendance_matrix_meetings(
            ctx.academic_year_level,
            offering_id=ctx.offering.pk,
            starts_on=ctx.meeting.meeting_date,
            ends_on=ctx.meeting.meeting_date,
        )
        queryset = attendance_matrix_student_queryset(
            ctx.academic_year_level, meetings, status="incomplete",
        )
        paginator = Paginator(queryset, 2)
        self.assertEqual(paginator.count, 3)
        first_ids = [
            student.pk for student in paginator.get_page(1).object_list
        ]
        second_ids = [
            student.pk for student in paginator.get_page(2).object_list
        ]
        self.assertEqual(len(first_ids), 2)
        self.assertEqual(len(second_ids), 1)
        self.assertEqual(
            set(first_ids + second_ids), {student.pk for student in students},
        )

    def test_manifest_gap_review_requires_overlap_with_eligible_timeline(self):
        now = timezone.now()
        common = dict(
            capture_state=LiveLectureSession.CaptureState.STOPPED,
            live_state=LiveLectureSession.LiveState.ENDED,
            actual_stop_utc=now,
            actual_elapsed_ms=12_000,
            complete_revision=1,
            committed_ranges=[[0, 0]],
            fragments=[],
            outages=[
                {
                    "start_ms": 0,
                    "end_ms": 4000,
                    "confirmed_at": now,
                }
            ],
        )
        gap_inside_outage = {
            "version": 1,
            "revision": 1,
            "expected_sequence_ranges": [[0, 0]],
            "actual_duration_ms": 12_000,
            "source_gap_ranges_ms": [[0, 4000]],
            "transport_gap_ranges_ms": [],
            "repair_provenance": [],
            "intended_parts": ["part-a"],
        }
        _eligible, eligible_duration, reason = compute_eligible_timeline(
            complete_manifest=gap_inside_outage, **common
        )
        self.assertEqual(eligible_duration, 8000)
        self.assertEqual(reason, "")

        transport_gap_inside_outage = {
            **gap_inside_outage,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [[1000, 3000]],
        }
        _eligible, _duration, reason = compute_eligible_timeline(
            complete_manifest=transport_gap_inside_outage, **common
        )
        self.assertEqual(reason, "")

        gap_overlapping_eligible = {
            **gap_inside_outage,
            "source_gap_ranges_ms": [[2000, 6000]],
            "transport_gap_ranges_ms": [],
        }
        _eligible, _duration, reason = compute_eligible_timeline(
            complete_manifest=gap_overlapping_eligible, **common
        )
        self.assertEqual(reason, REASON_COMPLETION_GAPS_UNRESOLVED)

    def _missing_sequence_manifest(self, duration_ms=60_000):
        return {
            "version": 1,
            "revision": 1,
            "expected_sequence_ranges": [[0, 3]],
            "actual_duration_ms": duration_ms,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [],
            "repair_provenance": [],
            "intended_parts": ["part-a"],
        }

    def test_missing_sequence_inside_outage_and_scaled_threshold_math(self):
        now = timezone.now()
        fragments = [
            {
                "sequence": 0,
                "start_ms": 0,
                "end_ms": 15_000,
                "created_at": now,
                "video_origin": "camera",
                "audio_origin": "m-track",
            },
            {
                "sequence": 2,
                "start_ms": 30_000,
                "end_ms": 45_000,
                "created_at": now,
                "video_origin": "camera",
                "audio_origin": "m-track",
            },
            {
                "sequence": 3,
                "start_ms": 45_000,
                "end_ms": 60_000,
                "created_at": now,
                "video_origin": "camera",
                "audio_origin": "m-track",
            },
        ]
        manifest = self._missing_sequence_manifest()
        common = dict(
            capture_state=LiveLectureSession.CaptureState.STOPPED,
            live_state=LiveLectureSession.LiveState.ENDED,
            actual_stop_utc=now,
            actual_elapsed_ms=60_000,
            complete_revision=1,
            complete_manifest=manifest,
            committed_ranges=[[0, 0], [2, 3]],
            fragments=fragments,
        )
        eligible_ranges, duration, reason = compute_eligible_timeline(
            **common,
            outages=[{
                "start_ms": 15_000,
                "end_ms": 30_000,
                "confirmed_at": now,
                "source": LiveLecturePlatformOutage.Source.ADMIN,
            }],
        )
        self.assertEqual(
            eligible_ranges, [[0, 15_000], [30_000, 60_000]],
        )
        self.assertEqual(duration, 45_000)
        self.assertEqual(reason, "")
        watched = [[0, 15_000], [30_000, 55_500]]
        self.assertEqual(interval_size(watched), 40_500)
        awarded = evaluate_live_attendance(
            watched_ranges_ms=watched,
            eligible_ranges_ms=eligible_ranges,
            eligible_duration_ms=duration,
            threshold_percent=Decimal("90.00"),
            review_reason=reason,
        )
        self.assertEqual(
            awarded["status"], LiveLectureAttendanceEvidence.Status.AWARDED,
        )
        self.assertEqual(awarded["attendance_percent"], Decimal("90.00"))
        self.assertEqual(awarded["eligible_watched_ms"], 40_500)

        scaled_duration_ms = 10_800_000
        scaled_manifest = {
            **manifest,
            "expected_sequence_ranges": [[0, 2]],
            "actual_duration_ms": scaled_duration_ms,
        }
        scaled_fragments = [
            {**fragments[0], "end_ms": 1_200_000},
            {
                **fragments[1],
                "start_ms": 2_400_000,
                "end_ms": scaled_duration_ms,
            },
        ]
        scaled_ranges, scaled_duration, scaled_reason = compute_eligible_timeline(
            capture_state=LiveLectureSession.CaptureState.STOPPED,
            live_state=LiveLectureSession.LiveState.ENDED,
            actual_stop_utc=now,
            actual_elapsed_ms=scaled_duration_ms,
            complete_revision=1,
            complete_manifest=scaled_manifest,
            committed_ranges=[[0, 0], [2, 2]],
            fragments=scaled_fragments,
            outages=[{
                "start_ms": 1_200_000,
                "end_ms": 2_400_000,
                "confirmed_at": now,
            }],
        )
        self.assertEqual(scaled_duration, 9_600_000)
        self.assertEqual(scaled_reason, "")
        scaled_watched = [[0, 1_200_000], [2_400_000, 9_840_000]]
        self.assertEqual(interval_size(scaled_watched), 8_640_000)
        scaled_award = evaluate_live_attendance(
            watched_ranges_ms=scaled_watched,
            eligible_ranges_ms=scaled_ranges,
            eligible_duration_ms=scaled_duration,
            threshold_percent=Decimal("90.00"),
            review_reason=scaled_reason,
        )
        self.assertEqual(
            scaled_award["status"],
            LiveLectureAttendanceEvidence.Status.AWARDED,
        )
        self.assertEqual(scaled_award["attendance_percent"], Decimal("90.00"))
        scaled_below = evaluate_live_attendance(
            watched_ranges_ms=scaled_watched,
            eligible_ranges_ms=scaled_ranges,
            eligible_duration_ms=scaled_duration,
            threshold_percent=Decimal("90.01"),
            review_reason=scaled_reason,
        )
        self.assertEqual(
            scaled_below["status"],
            LiveLectureAttendanceEvidence.Status.NOT_AWARDED,
        )

    def test_missing_sequence_eligible_overlap_and_unreliable_bounds_review(self):
        now = timezone.now()
        manifest = self._missing_sequence_manifest()
        fragments = [
            {
                "sequence": 0,
                "start_ms": 0,
                "end_ms": 15_000,
                "created_at": now,
                "video_origin": "camera",
                "audio_origin": "m-track",
            },
            {
                "sequence": 2,
                "start_ms": 30_000,
                "end_ms": 45_000,
                "created_at": now,
                "video_origin": "camera",
                "audio_origin": "m-track",
            },
            {
                "sequence": 3,
                "start_ms": 45_000,
                "end_ms": 60_000,
                "created_at": now,
                "video_origin": "camera",
                "audio_origin": "m-track",
            },
        ]

        def reason_for(
            *,
            fragments_value=None,
            outages=(),
            committed=None,
            manifest_value=None,
            elapsed_ms=60_000,
        ):
            return compute_eligible_timeline(
                capture_state=LiveLectureSession.CaptureState.STOPPED,
                live_state=LiveLectureSession.LiveState.ENDED,
                actual_stop_utc=now,
                actual_elapsed_ms=elapsed_ms,
                complete_revision=1,
                complete_manifest=manifest_value or manifest,
                committed_ranges=committed or [[0, 0], [2, 3]],
                fragments=fragments if fragments_value is None else fragments_value,
                outages=list(outages),
            )[2]

        full_outage = {
            "start_ms": 15_000,
            "end_ms": 30_000,
            "confirmed_at": now,
        }
        self.assertEqual(reason_for(), REASON_COMPLETION_EVIDENCE_MISSING)
        self.assertEqual(
            reason_for(outages=[full_outage]),
            "",
        )
        self.assertEqual(
            reason_for(outages=[{**full_outage, "start_ms": 15_001}]),
            REASON_COMPLETION_EVIDENCE_MISSING,
        )
        self.assertEqual(
            reason_for(outages=[{**full_outage, "end_ms": 29_999}]),
            REASON_COMPLETION_EVIDENCE_MISSING,
        )

        malformed_fragments = [
            [
                {key: value for key, value in fragments[0].items() if key != "sequence"},
                fragments[1],
                fragments[2],
            ],
            [
                {**fragments[0], "end_ms": "15000"},
                fragments[1],
                fragments[2],
            ],
            [
                {**fragments[0], "end_ms": 35_000},
                {**fragments[1], "start_ms": 25_000},
                fragments[2],
            ],
            [
                fragments[0],
                {key: value for key, value in fragments[1].items() if key != "sequence"},
                fragments[2],
            ],
            [
                fragments[0],
                fragments[1],
                {**fragments[2], "end_ms": 60_001},
            ],
            [
                fragments[0],
                {**fragments[0], "end_ms": 16_000},
                fragments[1],
                fragments[2],
            ],
            [
                fragments[0],
                {
                    **fragments[1],
                    "sequence": 1,
                    "start_ms": 20_000,
                    "end_ms": 25_000,
                },
                fragments[2],
            ],
        ]
        for malformed in malformed_fragments:
            with self.subTest(malformed=malformed):
                self.assertEqual(
                    reason_for(fragments_value=malformed, outages=[full_outage]),
                    REASON_COMPLETION_EVIDENCE_MISSING,
                )

        trailing_fragments = [fragments[0]]
        self.assertEqual(
            reason_for(
                fragments_value=trailing_fragments,
                committed=[[0, 0]],
                outages=[{"start_ms": 15_000, "end_ms": 60_000, "confirmed_at": now}],
            ),
            "",
        )
        leading_fragments = [
            {**fragments[2], "sequence": 1, "start_ms": 15_000, "end_ms": 60_000},
        ]
        leading_manifest = {
            **manifest,
            "expected_sequence_ranges": [[0, 1]],
        }
        self.assertEqual(
            reason_for(
                fragments_value=leading_fragments,
                committed=[[1, 1]],
                manifest_value=leading_manifest,
                outages=[{"start_ms": 0, "end_ms": 15_000, "confirmed_at": now}],
            ),
            "",
        )

    def test_overlapping_outages_not_double_counted_with_missing_sequence(self):
        now = timezone.now()
        manifest = {
            "version": 1,
            "revision": 1,
            "expected_sequence_ranges": [[0, 2]],
            "actual_duration_ms": 60_000,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [],
            "repair_provenance": [],
            "intended_parts": ["part-a"],
        }
        fragments = [
            {
                "sequence": 0,
                "start_ms": 0,
                "end_ms": 10_000,
                "created_at": now,
                "video_origin": "camera",
                "audio_origin": "m-track",
            },
            {
                "sequence": 2,
                "start_ms": 40_000,
                "end_ms": 60_000,
                "created_at": now,
                "video_origin": "camera",
                "audio_origin": "m-track",
            },
        ]
        eligible_ranges, duration, reason = compute_eligible_timeline(
            capture_state=LiveLectureSession.CaptureState.STOPPED,
            live_state=LiveLectureSession.LiveState.ENDED,
            actual_stop_utc=now,
            actual_elapsed_ms=60_000,
            complete_revision=1,
            complete_manifest=manifest,
            committed_ranges=[[0, 0], [2, 2]],
            fragments=fragments,
            outages=[
                {"start_ms": 10_000, "end_ms": 30_000, "confirmed_at": now},
                {"start_ms": 20_000, "end_ms": 40_000, "confirmed_at": now},
            ],
        )
        self.assertEqual(
            eligible_ranges, [[0, 10_000], [40_000, 60_000]],
        )
        self.assertEqual(duration, 30_000)
        self.assertEqual(reason, "")
        awarded = evaluate_live_attendance(
            watched_ranges_ms=[[0, 10_000], [40_000, 54_000]],
            eligible_ranges_ms=eligible_ranges,
            eligible_duration_ms=duration,
            threshold_percent=Decimal("80.00"),
            review_reason=reason,
        )
        self.assertEqual(
            awarded["status"], LiveLectureAttendanceEvidence.Status.AWARDED,
        )
        self.assertEqual(awarded["attendance_percent"], Decimal("80.00"))

    def test_new_completion_revision_revokes_award_and_exact_retry_is_idempotent(
        self,
    ):
        ctx, evidence = LiveAttendanceAwardTests._terminal_attendance(
            SimpleNamespace(_set_threshold=_set_attendance_threshold),
            elapsed_ms=12_000,
            fragments=[(0, 6000), (6000, 6000)],
            watched_ranges=[[0, 12_000]],
            threshold=80,
        )
        finalize_live_attendance_for_session(ctx.session.session_id)
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status, LiveLectureAttendanceEvidence.Status.AWARDED
        )
        self.assertEqual(evidence.attendance_percent, Decimal("100.00"))
        self.assertIsNotNone(evidence.awarded_at)

        revision_two = {
            "version": 1,
            "revision": 2,
            "expected_sequence_ranges": [[0, 1]],
            "actual_duration_ms": 12_000,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [[0, 6000]],
            "repair_provenance": [],
            "intended_parts": ["part-a"],
        }
        complete_live_session(ctx.session.session_id, revision_two)
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status,
            LiveLectureAttendanceEvidence.Status.PENDING_REVIEW,
        )
        self.assertEqual(evidence.outcome_reason, REASON_COMPLETION_GAPS_UNRESOLVED)
        self.assertIsNone(evidence.awarded_at)
        self.assertIsNotNone(evidence.evaluated_at)
        evaluated_at = evidence.evaluated_at

        complete_live_session(ctx.session.session_id, revision_two)
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.status,
            LiveLectureAttendanceEvidence.Status.PENDING_REVIEW,
        )
        self.assertIsNone(evidence.awarded_at)
        self.assertEqual(evidence.evaluated_at, evaluated_at)
        ctx.session.refresh_from_db()
        self.assertEqual(ctx.session.complete_revision, 2)
