"""Contract checks for bounded recorder source requests."""

from types import SimpleNamespace
from uuid import UUID
from datetime import date
from unittest.mock import patch

from django.test import SimpleTestCase

from management_system.live_processing import _source_specs_ready, remote_processing_status
from management_system.live_streaming import _normalize_completion, _source_request_specs
from management_system.automation_api import _event_values
from management_system.models import (
    LiveLectureProcessingJob,
    LiveLectureSourceRequest,
    MediaAttachmentStatus,
    MediaProcessingStatus,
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


if __name__ == "__main__":
    import unittest

    unittest.main()
