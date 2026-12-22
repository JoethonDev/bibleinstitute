"""Focused live media validation, review semantics, player and attendance tests."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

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
    stop_live_session,
)
from management_system.models import (
    LiveLectureAttendanceEvidence,
    LiveLectureProcessingJob,
    LiveLectureSession,
    LiveViewingSession,
    MediaProcessingJob,
)

from .test_live_academic_backup import (
    FakeTimingResult,
    LiveSettingsMixin,
    complete_session,
    fake_validate,
    make_fragment,
    make_live_context,
    make_processing_job,
    make_received_repair,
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
