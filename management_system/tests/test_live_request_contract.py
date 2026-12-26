"""Contract, publication gate, safe-delete and HTTP live adapter tests."""

from __future__ import annotations

import hashlib
import json
import tempfile
import uuid
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from management_system.automation_api import _event_values
from management_system.live_processing import (
    _source_specs_ready,
    backup_and_publish_live_outputs,
    record_verified_r2_outputs,
    remote_processing_status,
    retry_live_media_job,
)
from management_system.live_streaming import (
    _normalize_completion,
    _source_request_specs,
    live_output_keys,
    live_safe_to_delete_local,
    live_status,
    publication_receipt_published_at,
)
from management_system.media_processing import (
    MediaProcessingError,
    publish_live_lesson,
)
from management_system.models import (
    Lesson,
    LiveLectureFragment,
    LiveLectureProcessingJob,
    LiveLectureSession,
    LiveLectureSourceRequest,
    LiveViewingSession,
    MediaAttachmentStatus,
    MediaProcessingJob,
    MediaProcessingStatus,
    PublicationStatus,
)

from .test_live_academic_backup import (
    FFMPEG_AVAILABLE,
    LiveSettingsMixin,
    MemoryR2,
    complete_session,
    ensure_valid_mpegts,
    make_child_job,
    make_fragment,
    make_live_context,
    make_processing_job,
    seed_primary_outputs,
)


class LiveSourceRequestContractTests(SimpleTestCase):
    def test_calendar_exposes_admin_part_ids_without_inference(self):
        meeting = SimpleNamespace(
            academic_year_level=SimpleNamespace(
                academic_year=SimpleNamespace(name="2026"),
                level=SimpleNamespace(display_name="Level 1"),
            ),
            course_offering=SimpleNamespace(
                course=SimpleNamespace(name="Course"),
                pk=23,
            ),
            course_offering_id=23,
            meeting_date=date(2026, 12, 22),
            pk=99,
            live_schedule=SimpleNamespace(room=1, channel=7, intended_parts=["part-a", "part-b"]),
        )
        event = _event_values(meeting, live_streaming_enabled=True)
        self.assertEqual(event["live_lecture"]["intended_parts"], ["part-a", "part-b"])

    def test_status_keeps_backup_blocker_stage_and_error_after_children_succeed(self):
        child = SimpleNamespace(
            status=MediaProcessingStatus.SUCCEEDED,
            attachment_status=MediaAttachmentStatus.ATTACHED,
            phase="complete",
            progress=100,
        )
        job = SimpleNamespace(
            revision=3,
            job_id=UUID("00000000-0000-0000-0000-000000000010"),
            lesson_id=41,
            part_ids=["part-a"],
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="academic_backup_unconfigured",
            progress_percent=100,
            error_code="live_academic_backup_unconfigured",
            publication_receipt=None,
            media_jobs=SimpleNamespace(only=lambda *_fields: [child]),
        )
        session = SimpleNamespace(complete_revision=3)
        status = remote_processing_status(job, session, [])
        self.assertEqual(status["stage"], "academic_backup_unconfigured")
        self.assertEqual(status["error_code"], "live_academic_backup_unconfigured")
        self.assertEqual(status["state"], LiveLectureProcessingJob.State.REVIEW_REQUIRED)

    def test_completion_metadata_accepts_more_than_legacy_three_hour_limit(self):
        duration_ms = 3 * 60 * 60 * 1000 + 1_000
        completion = _normalize_completion({
            "version": 1,
            "revision": 2,
            "expected_sequence_ranges": [[0, 1800]],
            "actual_duration_ms": duration_ms,
            "source_gap_ranges_ms": [],
            "transport_gap_ranges_ms": [],
            "repair_provenance": [],
            "intended_parts": ["part-1"],
        })
        self.assertEqual(completion["actual_duration_ms"], duration_ms)

    def test_original_request_has_stable_id_and_no_inferred_times(self):
        session = SimpleNamespace(
            session_id=UUID("00000000-0000-0000-0000-000000000001"),
            complete_revision=7,
            committed_ranges=[[0, 0]],
            complete_manifest={
                "expected_sequence_ranges": [[0, 2]],
                "source_gap_ranges_ms": [],
                "transport_gap_ranges_ms": [],
                "actual_duration_ms": 18_000,
            },
        )
        first = _source_request_specs(session)
        second = _source_request_specs(session)
        self.assertEqual(first, second)
        self.assertEqual([item["request_id"] for item in first], ["r7-o-1", "r7-o-2"])
        self.assertEqual([item["sequence"] for item in first], [1, 2])
        self.assertTrue(all(item["start_ms"] is None and item["end_ms"] is None for item in first))
        self.assertTrue(all(item["source_kind"] == "original_fragment" for item in first))

    def test_repair_requests_use_only_explicit_manifest_gaps_and_are_bounded(self):
        session = SimpleNamespace(
            session_id=UUID("00000000-0000-0000-0000-000000000002"),
            complete_revision=4,
            committed_ranges=[[0, 0]],
            complete_manifest={
                "expected_sequence_ranges": [[0, 0]],
                "source_gap_ranges_ms": [[2_000, 67_000]],
                "transport_gap_ranges_ms": [],
                "actual_duration_ms": 90_000,
            },
        )
        specs = _source_request_specs(session)
        repairs = [item for item in specs if item["source_kind"] == "muxed_repair"]
        self.assertEqual(
            [(item["start_ms"], item["end_ms"]) for item in repairs],
            [(2_000, 32_000), (32_000, 62_000), (62_000, 67_000)],
        )
        self.assertTrue(all(item["sequence"] is None for item in repairs))
        self.assertTrue(all(item["end_ms"] - item["start_ms"] <= 30_000 for item in repairs))
        self.assertEqual([item["request_id"] for item in repairs], [
            "r4-m-2000-32000", "r4-m-32000-62000", "r4-m-62000-67000",
        ])

    def test_more_than_one_batch_is_not_ready_until_all_requests_are_resolved(self):
        session = SimpleNamespace(
            session_id=UUID("00000000-0000-0000-0000-000000000003"),
            complete_revision=9,
            committed_ranges=[[0, 0]],
            complete_manifest={
                "expected_sequence_ranges": [[0, 17]],
                "source_gap_ranges_ms": [],
                "transport_gap_ranges_ms": [],
                "actual_duration_ms": 180_000,
            },
        )
        first_batch = [
            (f"r9-o-{sequence}", LiveLectureSourceRequest.State.RECEIVED)
            for sequence in range(1, 17)
        ]
        with patch("management_system.live_processing.LiveLectureSourceRequest.objects") as manager:
            manager.filter.return_value.values_list.return_value = first_batch
            self.assertEqual(_source_specs_ready(session), (False, False))
            manager.filter.assert_called_once()

        all_resolved = first_batch + [("r9-o-17", LiveLectureSourceRequest.State.RECEIVED)]
        with patch("management_system.live_processing.LiveLectureSourceRequest.objects") as manager:
            manager.filter.return_value.values_list.return_value = all_resolved
            self.assertEqual(_source_specs_ready(session), (True, False))

        unavailable = first_batch + [("r9-o-17", LiveLectureSourceRequest.State.UNAVAILABLE)]
        with patch("management_system.live_processing.LiveLectureSourceRequest.objects") as manager:
            manager.filter.return_value.values_list.return_value = unavailable
            self.assertEqual(_source_specs_ready(session), (False, True))


def _valid_receipt(**overrides):
    receipt = {
        "revision": 3,
        "lesson_id": "41",
        "part_ids": ["part-a", "part-b"],
        "r2_verified": True,
        "academic_backup_verified": True,
        "published_at_utc": "2026-12-22T10:00:00Z",
    }
    receipt.update(overrides)
    return receipt


class LivePublicationReceiptValidationTests(SimpleTestCase):
    def test_accepts_exact_utc_receipt_shapes(self):
        for timestamp in ("2026-12-22T10:00:00Z", "2026-12-22T10:00:00+00:00"):
            parsed = publication_receipt_published_at(
                _valid_receipt(published_at_utc=timestamp),
                revision=3, lesson_id=41, part_ids=["part-a", "part-b"],
            )
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.utcoffset(), timedelta(0))

    def test_rejects_non_utc_missing_extra_and_out_of_bounds_receipts(self):
        invalid = {
            "missing_key": {k: v for k, v in _valid_receipt().items() if k != "r2_verified"},
            "extra_key": {**_valid_receipt(), "extra": True},
            "revision_bool": _valid_receipt(revision=True),
            "revision_string": _valid_receipt(revision="3"),
            "revision_wrong": _valid_receipt(revision=4),
            "lesson_wrong": _valid_receipt(lesson_id="42"),
            "lesson_empty": _valid_receipt(lesson_id=""),
            "lesson_too_long": _valid_receipt(lesson_id="4" * 101),
            "part_empty": _valid_receipt(part_ids=[]),
            "part_three": _valid_receipt(part_ids=["part-a", "part-b", "part-c"]),
            "part_duplicate": _valid_receipt(part_ids=["part-a", "part-a"]),
            "part_invalid_chars": _valid_receipt(part_ids=["part a"]),
            "part_order": _valid_receipt(part_ids=["part-b", "part-a"]),
            "r2_truthy_int": _valid_receipt(r2_verified=1),
            "r2_false": _valid_receipt(r2_verified=False),
            "backup_false": _valid_receipt(academic_backup_verified=False),
            "naive_timestamp": _valid_receipt(published_at_utc="2026-12-22T10:00:00"),
            "offset_timestamp": _valid_receipt(published_at_utc="2026-12-22T10:00:00+02:00"),
            "non_string_timestamp": _valid_receipt(published_at_utc=123),
            "invalid_timestamp": _valid_receipt(published_at_utc="not-a-date"),
        }
        for name, receipt in invalid.items():
            with self.subTest(name=name):
                self.assertIsNone(publication_receipt_published_at(
                    receipt, revision=3, lesson_id=41, part_ids=["part-a", "part-b"],
                ))

    def test_status_rejects_invalid_published_receipt_and_preserves_invalid_marker(self):
        childless_job = SimpleNamespace(
            revision=3,
            job_id=uuid.uuid4(),
            lesson_id=41,
            part_ids=["part-a"],
            state=LiveLectureProcessingJob.State.PUBLISHED,
            stage="published",
            progress_percent=100,
            error_code="",
            publication_receipt=_valid_receipt(
                revision=3, lesson_id="41", part_ids=["part-a"],
                published_at_utc="2026-12-22T10:00:00",
            ),
            media_jobs=SimpleNamespace(only=lambda *_fields: []),
        )
        session = SimpleNamespace(complete_revision=3)
        status = remote_processing_status(childless_job, session, [])
        self.assertEqual(status["state"], LiveLectureProcessingJob.State.REVIEW_REQUIRED)
        self.assertEqual(status["stage"], "publication_receipt_invalid")
        self.assertEqual(status["error_code"], "live_publication_receipt_invalid")
        self.assertIsNone(status["publication_receipt"])

        valid_job = SimpleNamespace(**{
            **childless_job.__dict__,
            "publication_receipt": _valid_receipt(
                revision=3, lesson_id="41", part_ids=["part-a"],
            ),
        })
        valid_status = remote_processing_status(valid_job, session, [])
        self.assertEqual(valid_status["state"], LiveLectureProcessingJob.State.PUBLISHED)
        self.assertEqual(valid_status["stage"], "published")
        self.assertEqual(valid_status["publication_receipt"]["part_ids"], ["part-a"])


class LivePublicationFlowTests(LiveSettingsMixin, TestCase):
    def _parent(self, parts=("part-a",)):
        ctx = make_live_context(intended_parts=list(parts))
        complete_session(ctx.session, duration_ms=6000 * len(parts), sequences=list(range(len(parts))))
        parent = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.PROCESSING,
            stage="media_processing", parts=list(parts),
        )
        children = {}
        for part_id in parts:
            children[part_id] = make_child_job(parent, part_id, admin=ctx.admin)
        return ctx, parent, children

    def test_two_parts_stay_hidden_on_one_failure_then_retry_publishes_once(self):
        ctx, parent, children = self._parent(parts=("part-a", "part-b"))
        failed = children["part-a"]
        MediaProcessingJob = failed.__class__
        MediaProcessingJob.objects.filter(pk=failed.pk).update(
            status=MediaProcessingStatus.FAILED,
            attachment_status=MediaAttachmentStatus.PENDING,
            error_code="media_processing_failed",
            source_acknowledged_at=timezone.now(),
        )
        parent.refresh_from_db()
        status = remote_processing_status(parent, ctx.session, [])
        self.assertEqual(status["state"], LiveLectureProcessingJob.State.FAILED)
        self.assertEqual(status["stage"], "media_failed")
        self.assertEqual(status["error_code"], "media_processing_failed")
        ctx.lesson.refresh_from_db()
        self.assertEqual(ctx.lesson.status, PublicationStatus.DRAFT)
        self.assertIsNone(parent.publication_receipt)

        with (
            patch("management_system.media_processing.current_app"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(retry_live_media_job(failed.pk))
        parent.refresh_from_db()
        failed.refresh_from_db()
        self.assertEqual(failed.status, MediaProcessingStatus.QUEUED)
        self.assertEqual(parent.state, LiveLectureProcessingJob.State.PROCESSING)
        self.assertEqual(parent.stage, "media_retry")

        # Simulate the retried child completing successfully.
        MediaProcessingJob.objects.filter(pk=failed.pk).update(
            status=MediaProcessingStatus.SUCCEEDED,
            attachment_status=MediaAttachmentStatus.ATTACHED,
            error_code="",
            finished_at=timezone.now(),
        )
        client = MemoryR2()
        seed_primary_outputs(parent, [failed, children["part-b"]], client)
        self.assertTrue(record_verified_r2_outputs(parent.pk))
        parent.refresh_from_db()
        self.assertEqual(parent.stage, "academic_backup_required")
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
        parent.refresh_from_db()
        ctx.lesson.refresh_from_db()
        self.assertEqual(ctx.lesson.status, PublicationStatus.PUBLISHED)
        self.assertEqual(ctx.lesson.publication_event_version, 1)
        receipt = parent.publication_receipt
        self.assertEqual(receipt["revision"], parent.revision)
        self.assertEqual(receipt["lesson_id"], str(ctx.lesson.pk))
        self.assertEqual(receipt["part_ids"], ["part-a", "part-b"])
        self.assertTrue(receipt["r2_verified"])
        self.assertTrue(receipt["academic_backup_verified"])
        self.assertIsNotNone(publication_receipt_published_at(
            receipt,
            revision=parent.revision,
            lesson_id=parent.lesson_id,
            part_ids=parent.part_ids,
        ))
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
        ctx.lesson.refresh_from_db()
        self.assertEqual(ctx.lesson.publication_event_version, 1)

    def test_publish_live_lesson_requires_valid_backup_receipt(self):
        ctx, parent, children = self._parent(parts=("part-a",))
        self.assertTrue(record_verified_r2_outputs(parent.pk))
        parent.refresh_from_db()
        self.assertIsNotNone(parent.r2_verified_receipt)
        self.assertIsNone(parent.academic_backup_receipt)
        with self.assertRaises(MediaProcessingError):
            publish_live_lesson(children["part-a"].pk)
        ctx.lesson.refresh_from_db()
        self.assertEqual(ctx.lesson.status, PublicationStatus.DRAFT)

        client = MemoryR2()
        seed_primary_outputs(parent, [children["part-a"]], client)
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
        parent.refresh_from_db()
        parent.academic_backup_receipt = {
            **parent.academic_backup_receipt,
            "verified_at_utc": "2026-12-22T10:00:00",
        }
        parent.state = LiveLectureProcessingJob.State.REVIEW_REQUIRED
        parent.stage = "publication_ready"
        parent.publication_receipt = None
        parent.save(update_fields=[
            "academic_backup_receipt", "state", "stage", "publication_receipt", "updated_at",
        ])
        Lesson.objects.filter(pk=ctx.lesson.pk).update(status=PublicationStatus.DRAFT)
        with self.assertRaises(MediaProcessingError):
            publish_live_lesson(children["part-a"].pk)
        ctx.lesson.refresh_from_db()
        self.assertEqual(ctx.lesson.status, PublicationStatus.DRAFT)

    def test_crash_between_lesson_publish_and_parent_receipt_is_safely_finished(self):
        ctx, parent, children = self._parent(parts=("part-a",))
        self.assertTrue(record_verified_r2_outputs(parent.pk))
        parent.refresh_from_db()
        client = MemoryR2()
        seed_primary_outputs(parent, [children["part-a"]], client)
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
        parent.refresh_from_db()
        # Rewind to the crash point: lesson published + event fanned out, but
        # parent publication_receipt/state not committed yet.
        Lesson.objects.filter(pk=ctx.lesson.pk).update(
            status=PublicationStatus.PUBLISHED,
            publication_event_version=1,
        )
        LiveLectureProcessingJob.objects.filter(pk=parent.pk).update(
            state=LiveLectureProcessingJob.State.REVIEW_REQUIRED,
            stage="publication_ready",
            publication_receipt=None,
            backup_dispatched_at=None,
        )
        parent.refresh_from_db()
        with patch("management_system.live_processing.get_r2_client", return_value=client):
            self.assertEqual(backup_and_publish_live_outputs(parent.pk), "published")
        parent.refresh_from_db()
        ctx.lesson.refresh_from_db()
        self.assertEqual(parent.state, LiveLectureProcessingJob.State.PUBLISHED)
        self.assertEqual(ctx.lesson.publication_event_version, 1)
        self.assertIsNotNone(publication_receipt_published_at(
            parent.publication_receipt,
            revision=parent.revision,
            lesson_id=parent.lesson_id,
            part_ids=parent.part_ids,
        ))


class LiveSafeToDeleteTests(LiveSettingsMixin, TestCase):
    def _published_fixture(self, *, published_delta=timedelta(hours=25), stop=True):
        ctx = make_live_context(with_student=True)
        complete_session(ctx.session, duration_ms=6000, sequences=[0])
        if stop:
            LiveLectureSession.objects.filter(pk=ctx.session.pk).update(
                capture_state=LiveLectureSession.CaptureState.STOPPED,
                live_state=LiveLectureSession.LiveState.ENDED,
                actual_stop_utc=timezone.now(),
                actual_elapsed_ms=6000,
            )
        ctx.session.refresh_from_db()
        Lesson.objects.filter(pk=ctx.lesson.pk).update(status=PublicationStatus.PUBLISHED)
        now = timezone.now()
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.PUBLISHED,
            stage="published", parts=["part-a"],
        )
        child = make_child_job(job, "part-a", admin=ctx.admin)
        keys = live_output_keys([child])
        key_digest = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()
        prefix = f"live-academic/{ctx.session.session_id}/r{job.revision}/"
        timestamp = now.isoformat().replace("+00:00", "Z")
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            r2_verified_receipt={
                "version": 1,
                "revision": job.revision,
                "lesson_id": str(ctx.lesson.pk),
                "part_ids": ["part-a"],
                "media_job_ids": [str(child.public_id)],
                "output_object_count": len(keys),
                "output_keys_sha256": key_digest,
                "verification_method": "test fixture",
                "verified_at_utc": timestamp,
            },
            academic_backup_receipt={
                "version": 1,
                "revision": job.revision,
                "lesson_id": str(ctx.lesson.pk),
                "part_ids": ["part-a"],
                "bucket": "academic-backup",
                "prefix": prefix,
                "output_object_count": len(keys),
                "total_size_bytes": 1024,
                "output_keys_sha256": key_digest,
                "output_objects_sha256": "b" * 64,
                "manifest_key": prefix + "MANIFEST.json",
                "manifest_sha256": "c" * 64,
                "verification_method": "test fixture",
                "verified_at_utc": timestamp,
            },
            publication_receipt={
                "revision": job.revision,
                "lesson_id": str(ctx.lesson.pk),
                "part_ids": ["part-a"],
                "r2_verified": True,
                "academic_backup_verified": True,
                "published_at_utc": (
                    now - published_delta
                ).isoformat().replace("+00:00", "Z"),
            },
        )
        job.refresh_from_db()
        ctx.session.refresh_from_db()
        return ctx, job, now

    def test_eligible_published_24h_stopped_session_is_safe_to_delete_local(self):
        ctx, job, now = self._published_fixture()
        self.assertTrue(live_safe_to_delete_local(ctx.session, job, now=now))
        status = live_status(ctx.session)
        self.assertTrue(status["safe_to_delete_local"])
        self.assertEqual(status["remote_processing"]["state"], "published")

    def test_each_unmet_gate_keeps_safe_to_delete_local_false(self):
        cases = []
        ctx, job, now = self._published_fixture(published_delta=timedelta(hours=23, minutes=59))
        cases.append(("under_24h", ctx, job, now))

        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            publication_receipt={
                **job.publication_receipt,
                "published_at_utc": "2026-12-22T10:00:00",
            },
        )
        job.refresh_from_db()
        cases.append(("naive_receipt_time", ctx, job, now))

        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            publication_receipt={**job.publication_receipt, "r2_verified": False},
        )
        job.refresh_from_db()
        cases.append(("r2_unverified", ctx, job, now))

        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(publication_receipt=None)
        job.refresh_from_db()
        cases.append(("missing_receipt", ctx, job, now))

        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            publication_receipt={
                **job.publication_receipt,
                "lesson_id": str(ctx.lesson.pk + 999),
            },
        )
        job.refresh_from_db()
        cases.append(("lesson_mismatch", ctx, job, now))

        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            publication_receipt={**job.publication_receipt, "part_ids": ["part-b"]},
        )
        job.refresh_from_db()
        cases.append(("part_mismatch", ctx, job, now))

        ctx, job, now = self._published_fixture(stop=False)
        cases.append(("capture_not_stopped", ctx, job, now))

        ctx, job, now = self._published_fixture()
        LiveViewingSession.objects.create(
            student=ctx.student,
            lecture_session=ctx.session,
            session_id=f"view-{uuid.uuid4().hex}",
            token_hash="a" * 64,
            last_heartbeat=now,
            expires_at=now + timedelta(seconds=60),
        )
        cases.append(("active_viewer_lease", ctx, job, now))

        ctx, job, now = self._published_fixture()
        make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.PROCESSING,
            parts=["part-b"], revision=job.revision + 1,
        )
        cases.append(("active_processing_job", ctx, job, now))

        ctx, job, now = self._published_fixture()
        MediaProcessingJob.objects.filter(
            live_processing_job=job, part_id="part-a",
        ).update(
            status=MediaProcessingStatus.PROCESSING,
            attachment_status=MediaAttachmentStatus.PENDING,
        )
        cases.append(("active_media_job", ctx, job, now))

        ctx, job, now = self._published_fixture()
        LiveLectureSourceRequest.objects.create(
            session=ctx.session,
            revision=ctx.session.complete_revision,
            request_id="r1-o-9",
            source_kind=LiveLectureSourceRequest.SourceKind.ORIGINAL_FRAGMENT,
            sequence=1,
            start_ms=None,
            end_ms=None,
            reason="missing_transport",
            state=LiveLectureSourceRequest.State.PENDING,
        )
        cases.append(("pending_source_request", ctx, job, now))

        for name, ctx, job, now in cases:
            with self.subTest(name=name):
                self.assertFalse(live_safe_to_delete_local(ctx.session, job, now=now))

    def test_publication_flags_require_current_r2_and_academic_backup_receipts(self):
        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(r2_verified_receipt=None)
        job.refresh_from_db()
        self.assertFalse(live_safe_to_delete_local(ctx.session, job, now=now))

        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(academic_backup_receipt=None)
        job.refresh_from_db()
        self.assertFalse(live_safe_to_delete_local(ctx.session, job, now=now))

        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            r2_verified_receipt={**job.r2_verified_receipt, "output_keys_sha256": "d" * 64},
        )
        job.refresh_from_db()
        self.assertFalse(live_safe_to_delete_local(ctx.session, job, now=now))

        ctx, job, now = self._published_fixture()
        LiveLectureProcessingJob.objects.filter(pk=job.pk).update(
            academic_backup_receipt={
                **job.academic_backup_receipt,
                "verified_at_utc": "2026-12-22T10:00:00",
            },
        )
        job.refresh_from_db()
        self.assertFalse(live_safe_to_delete_local(ctx.session, job, now=now))

        ctx, job, now = self._published_fixture()
        MediaProcessingJob.objects.filter(
            live_processing_job=job, part_id="part-a",
        ).update(attachment_status=MediaAttachmentStatus.FAILED)
        self.assertFalse(live_safe_to_delete_local(ctx.session, job, now=now))

    def test_committed_fragment_ack_alone_is_not_deletion_permission(self):
        ctx = make_live_context(with_student=True)
        complete_session(ctx.session, duration_ms=6000, sequences=[0])
        make_fragment(ctx.session, 0, start_ms=0, storage_root=self.live_storage)
        job = make_processing_job(
            ctx, state=LiveLectureProcessingJob.State.PROCESSING,
            stage="media_processing", parts=["part-a"],
        )
        self.assertFalse(live_safe_to_delete_local(ctx.session, job))
        status = live_status(ctx.session)
        self.assertFalse(status["safe_to_delete_local"])
        self.assertEqual(status["remote_processing"]["state"], "processing")

    def test_expired_or_ended_viewer_lease_and_resolved_requests_do_not_block(self):
        ctx, job, now = self._published_fixture()
        view = LiveViewingSession.objects.create(
            student=ctx.student,
            lecture_session=ctx.session,
            session_id=f"view-{uuid.uuid4().hex}",
            token_hash="a" * 64,
            last_heartbeat=now,
            expires_at=now + timedelta(seconds=60),
        )
        LiveViewingSession.objects.filter(pk=view.pk).update(
            expires_at=now - timedelta(seconds=1),
            created_at=now - timedelta(seconds=120),
        )
        self.assertTrue(live_safe_to_delete_local(ctx.session, job, now=now))
        LiveViewingSession.objects.filter(pk=view.pk).update(
            expires_at=now + timedelta(seconds=60),
            ended_at=now,
        )
        self.assertTrue(live_safe_to_delete_local(ctx.session, job, now=now))
        LiveLectureSourceRequest.objects.create(
            session=ctx.session,
            revision=ctx.session.complete_revision,
            request_id="r1-o-9",
            source_kind=LiveLectureSourceRequest.SourceKind.ORIGINAL_FRAGMENT,
            sequence=1,
            start_ms=None,
            end_ms=None,
            reason="missing_transport",
            state=LiveLectureSourceRequest.State.UNAVAILABLE,
            unavailable_reason="source_missing",
            resolved_at=now,
        )
        self.assertTrue(live_safe_to_delete_local(ctx.session, job, now=now))


def _http_fragment_metadata(session_id, sequence: int, body: bytes) -> dict:
    return {
        "version": 1,
        "session_id": str(session_id),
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


def _http_repair_metadata(request_id: str, body: bytes) -> dict:
    return {
        "version": 1,
        "request_id": request_id,
        "revision": 1,
        "start_ms": 6000,
        "end_ms": 12000,
        "size_bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "video_origin": "camera",
        "audio_origin": "m-track",
        "provenance": {"source": "local"},
    }


def _iso_utc(value: datetime) -> str:
    return value.astimezone(dt_timezone.utc).isoformat().replace("+00:00", "Z")


@skipUnless(FFMPEG_AVAILABLE, "ffmpeg and ffprobe are required for synthetic MPEG-TS fixtures")
@override_settings(AUTOMATION_API_KEY="a" * 32, LIVE_STREAMING_DEPLOYMENT_ENABLED=True)
class LiveHttpApiContractTests(LiveSettingsMixin, TestCase):
    KEY = "a" * 32

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fixture_dir = tempfile.TemporaryDirectory(prefix="live-v2-http-")
        fixture_root = Path(cls._fixture_dir.name)
        cls.body_a = ensure_valid_mpegts(fixture_root / "a.ts", frequency=440)
        cls.body_b = ensure_valid_mpegts(fixture_root / "b.ts", frequency=660)

    @classmethod
    def tearDownClass(cls):
        cls._fixture_dir.cleanup()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.ctx = make_live_context()
        self.ctx.session.delete()
        self.start = datetime.combine(
            self.ctx.schedule.meeting_date, time(10, 0), tzinfo=dt_timezone.utc,
        )
        self.payload = {
            "version": 1,
            "recording_session_id": f"http-{uuid.uuid4().hex}",
            "capture_run_id": f"run-{uuid.uuid4().hex}",
            "room": self.ctx.schedule.room,
            "channel": self.ctx.schedule.channel,
            "offering_id": self.ctx.offering.pk,
            "scheduled_start_utc": _iso_utc(self.start),
            "effective_stop_utc": _iso_utc(self.start + timedelta(hours=3)),
            "capture_anchor_utc": _iso_utc(self.start),
            "video": {
                "codec": "h264", "width": 1280, "height": 720,
                "fps": 12, "bitrate_limit_kbps": 1024,
            },
            "audio": {"codec": "aac", "channels": 1, "bitrate_kbps": 128},
        }

    def _headers(self, *, key: bool = True) -> dict:
        return {"HTTP_X_KEY": self.KEY} if key else {}

    def _open_session(self) -> str:
        response = self.client.post(
            reverse("automation-live-session-open"),
            data=json.dumps(self.payload),
            content_type="application/json",
            secure=True,
            **self._headers(),
        )
        self.assertEqual(response.status_code, 201)
        return response.json()["session_id"]

    def _put_fragment(self, session_id: str, sequence: int, body: bytes, metadata):
        kwargs = self._headers()
        if isinstance(metadata, str):
            kwargs["HTTP_X_FRAGMENT_METADATA"] = metadata
        else:
            kwargs["HTTP_X_FRAGMENT_METADATA"] = json.dumps(metadata)
        return self.client.put(
            reverse("automation-live-fragment-upload", args=[session_id, sequence]),
            data=body,
            content_type="video/mp2t",
            secure=True,
            **kwargs,
        )

    def test_unauthorized_open_and_idempotent_open_contract(self):
        url = reverse("automation-live-session-open")
        body = json.dumps(self.payload)
        unauthorized = self.client.post(
            url, data=body, content_type="application/json", secure=True,
        )
        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(unauthorized.json()["error_code"], "authentication_required")

        created = self.client.post(
            url, data=body, content_type="application/json", secure=True,
            **self._headers(),
        )
        self.assertEqual(created.status_code, 201)
        session_id = created.json()["session_id"]
        self.assertIs(created.json()["safe_to_delete_local"], False)
        retried = self.client.post(
            url, data=body, content_type="application/json", secure=True,
            **self._headers(),
        )
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.json()["session_id"], session_id)

        status = self.client.get(
            reverse("automation-live-session-status", args=[session_id]),
            secure=True,
            **self._headers(),
        )
        self.assertEqual(status.status_code, 200)
        data = status.json()
        self.assertEqual(data["session_id"], session_id)
        self.assertEqual(data["remote_processing"]["state"], "waiting_for_sources")
        self.assertIsNone(data["operation_receipt"])

    def test_fragment_retry_conflict_malformed_checksum_and_status(self):
        session_id = self._open_session()
        metadata_a = _http_fragment_metadata(session_id, 0, self.body_a)
        first = self._put_fragment(session_id, 0, self.body_a, metadata_a)
        self.assertEqual(first.status_code, 201)
        retry = self._put_fragment(session_id, 0, self.body_a, metadata_a)
        self.assertEqual(retry.status_code, 200)

        metadata_b = _http_fragment_metadata(session_id, 0, self.body_b)
        conflict = self._put_fragment(session_id, 0, self.body_b, metadata_b)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error_code"], "fragment_conflict")

        malformed = self._put_fragment(session_id, 1, self.body_a, "{not-json")
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.json()["error_code"], "invalid_fragment_metadata")

        bad_checksum = _http_fragment_metadata(session_id, 1, self.body_b)
        bad_checksum["sha256"] = hashlib.sha256(self.body_a).hexdigest()
        checksum_response = self._put_fragment(session_id, 1, self.body_b, bad_checksum)
        self.assertEqual(checksum_response.status_code, 400)
        self.assertEqual(checksum_response.json()["error_code"], "fragment_checksum_mismatch")

        status = self.client.get(
            reverse("automation-live-session-status", args=[session_id]),
            secure=True,
            **self._headers(),
        )
        self.assertEqual(status.status_code, 200)
        data = status.json()
        self.assertEqual(data["committed_ranges"], [[0, 0]])
        self.assertEqual(data["missing_ranges"], [])
        self.assertEqual(data["remote_processing"]["requested_sources"], [])
        self.assertIs(data["safe_to_delete_local"], False)
        self.assertEqual(LiveLectureFragment.objects.filter(session_id=session_id).count(), 1)
        self.assertEqual(
            LiveLectureFragment.objects.get(session_id=session_id).sha256,
            hashlib.sha256(self.body_a).hexdigest(),
        )

    def test_completion_source_requests_repair_and_unavailable_receipts(self):
        session_id = self._open_session()
        upload = self._put_fragment(
            session_id, 0, self.body_a,
            _http_fragment_metadata(session_id, 0, self.body_a),
        )
        self.assertEqual(upload.status_code, 201)

        stop = self.client.post(
            reverse("automation-live-session-stop", args=[session_id]),
            data=json.dumps({
                "version": 1,
                "reason": "scheduled",
                "actual_stop_utc": _iso_utc(self.start + timedelta(seconds=12)),
                "actual_elapsed_ms": 12000,
            }),
            content_type="application/json",
            secure=True,
            **self._headers(),
        )
        self.assertEqual(stop.status_code, 200)
        self.assertEqual(stop.json()["capture_state"], "stopped")

        complete = self.client.post(
            reverse("automation-live-session-complete", args=[session_id]),
            data=json.dumps({
                "version": 1,
                "revision": 1,
                "expected_sequence_ranges": [[0, 1]],
                "actual_duration_ms": 12000,
                "source_gap_ranges_ms": [[6000, 12000]],
                "transport_gap_ranges_ms": [],
                "repair_provenance": [],
                "intended_parts": ["part-a"],
            }),
            content_type="application/json",
            secure=True,
            **self._headers(),
        )
        self.assertEqual(complete.status_code, 200)

        status = self.client.get(
            reverse("automation-live-session-status", args=[session_id]),
            secure=True,
            **self._headers(),
        )
        self.assertEqual(status.status_code, 200)
        requests = status.json()["remote_processing"]["requested_sources"]
        self.assertEqual(
            {item["request_id"] for item in requests},
            {"r1-o-1", "r1-m-6000-12000"},
        )

        repair_id = "r1-m-6000-12000"
        repair_metadata = _http_repair_metadata(repair_id, self.body_a)
        repair = self.client.put(
            reverse("automation-live-repair-upload", args=[session_id, repair_id]),
            data=self.body_a,
            content_type="video/mp2t",
            secure=True,
            HTTP_X_FRAGMENT_METADATA=json.dumps(repair_metadata),
            **self._headers(),
        )
        self.assertEqual(repair.status_code, 201)
        receipt = repair.json()["operation_receipt"]
        self.assertEqual(receipt["kind"], "muxed_repair")
        self.assertEqual(receipt["request_id"], repair_id)
        self.assertEqual(receipt["revision"], 1)
        self.assertEqual(receipt["sha256"], hashlib.sha256(self.body_a).hexdigest())
        self.assertIs(receipt["durable"], True)
        repair_retry = self.client.put(
            reverse("automation-live-repair-upload", args=[session_id, repair_id]),
            data=self.body_a,
            content_type="video/mp2t",
            secure=True,
            HTTP_X_FRAGMENT_METADATA=json.dumps(repair_metadata),
            **self._headers(),
        )
        self.assertEqual(repair_retry.status_code, 200)
        self.assertEqual(repair_retry.json()["operation_receipt"], receipt)

        unavailable_url = reverse(
            "automation-live-source-unavailable", args=[session_id, "r1-o-1"],
        )
        unavailable = self.client.post(
            unavailable_url,
            data=json.dumps({"version": 1, "revision": 1, "reason": "source_missing"}),
            content_type="application/json",
            secure=True,
            **self._headers(),
        )
        self.assertEqual(unavailable.status_code, 201)
        unavailable_receipt = unavailable.json()["operation_receipt"]
        self.assertEqual(unavailable_receipt, {
            "kind": "unavailable",
            "request_id": "r1-o-1",
            "revision": 1,
            "sha256": None,
            "durable": True,
        })
        unavailable_retry = self.client.post(
            unavailable_url,
            data=json.dumps({"version": 1, "revision": 1, "reason": "source_missing"}),
            content_type="application/json",
            secure=True,
            **self._headers(),
        )
        self.assertEqual(unavailable_retry.status_code, 200)
        self.assertEqual(unavailable_retry.json()["operation_receipt"], unavailable_receipt)
        unavailable_conflict = self.client.post(
            unavailable_url,
            data=json.dumps({"version": 1, "revision": 1, "reason": "source_corrupt"}),
            content_type="application/json",
            secure=True,
            **self._headers(),
        )
        self.assertEqual(unavailable_conflict.status_code, 409)
        self.assertEqual(unavailable_conflict.json()["error_code"], "source_request_conflict")

        final_status = self.client.get(
            reverse("automation-live-session-status", args=[session_id]),
            secure=True,
            **self._headers(),
        )
        self.assertEqual(final_status.status_code, 200)
        remote = final_status.json()["remote_processing"]
        self.assertEqual(remote["requested_sources"], [])
        self.assertEqual(remote["state"], "review_required")
        self.assertEqual(remote["stage"], "source_unavailable")
        self.assertEqual(remote["error_code"], "live_source_unavailable")
