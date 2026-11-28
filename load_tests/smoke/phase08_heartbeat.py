#!/usr/bin/env python3
"""Disposable Phase 8 heartbeat integration checks; emits no student data.

Exercises the real ``apply_progress_heartbeat`` on PostgreSQL: cumulative range
accounting, the exact replay acknowledgement, stale and gap resync, and the
earned-credit ceiling. The manifest timeline is seeded into the cache so no
provider call is made.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from django.core.cache import cache
from django.db import connection, transaction
from django.utils import timezone

from management_system.media_delivery import create_viewing_session
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Course,
    CourseOffering,
    Enrollment,
    LectureProgress,
    Lesson,
    Level,
    PublicationStatus,
    Role,
    User,
    ViewingSession,
)
from management_system.progress_activity import apply_progress_heartbeat
from management_system.utils.hls_parser import _segments_cache_key

MEDIA_KEY = "phase08/heartbeat/playlist.m3u8"
PART_ID = "part-video"
TIMELINE = [
    {"key": "seg-1.ts", "number": 1, "duration": 30.0, "start": 0.0, "end": 30.0},
    {"key": "seg-2.ts", "number": 2, "duration": 30.0, "start": 30.0, "end": 60.0},
]


def build_fixture(suffix: str):
    today = timezone.localdate()
    role, _ = Role.objects.get_or_create(role="student")
    level = Level.objects.create(
        ordering=(Level.objects.order_by("-ordering").values_list("ordering", flat=True).first() or 0) + 1,
        name_en=f"Heartbeat {suffix}",
    )
    year = AcademicYear.objects.create(
        name=f"HB-{suffix}",
        starts_on=today - timedelta(days=30),
        ends_on=today + timedelta(days=30),
        ordering=(AcademicYear.objects.order_by("-ordering").values_list("ordering", flat=True).first() or 0) + 1,
        is_active=True,
    )
    scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
    course = Course.objects.create(name=f"Heartbeat {suffix}", description="", level=level)
    offering = CourseOffering.objects.create(
        course=course,
        academic_year_level=scope,
        status=PublicationStatus.PUBLISHED,
    )
    lesson = Lesson.objects.create(
        name=f"Heartbeat lesson {suffix}",
        description="",
        links=json.dumps([{"id": MEDIA_KEY, "file_type": "video", "part_id": PART_ID}]),
        course_offering=offering,
        status=PublicationStatus.PUBLISHED,
        opening_date=timezone.now() - timedelta(days=1),
        created_date=today - timedelta(days=2),
    )
    user = User.objects.create_user(
        username=f"hb{suffix}",
        password=uuid.uuid4().hex,
        role=role,
        study_mode="online",
    )
    Enrollment.objects.create(
        student=user,
        academic_year_level=scope,
        status=Enrollment.Status.ACTIVE,
        enrollment_type=Enrollment.Type.NORMAL,
    )
    return user, lesson


def payload(
    session_id: str,
    sequence: int,
    ranges: list,
    active: float,
    ended: bool = False,
    playback_rate: float | None = None,
) -> dict:
    body = {
        "session_id": session_id,
        "sequence": sequence,
        "ranges": ranges,
        "active_seconds": active,
        "ended": ended,
    }
    if playback_rate is not None:
        body["playback_rate"] = playback_rate
    return body


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--confirm-disposable", action="store_true", required=True)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    checks: list[str] = []
    failures: list[str] = []
    if os.environ.get("PHASE08_DISPOSABLE") != "1":
        print("FAILED: PHASE08_DISPOSABLE=1 is required for this smoke check.")
        return 1
    if connection.vendor != "postgresql":
        print("FAILED: the heartbeat checks require PostgreSQL.")
        return 1
    database_name = str(connection.settings_dict.get("NAME", "")).lower()
    if "phase08" not in database_name:
        print("FAILED: the database name must contain phase08 to prove disposable isolation.")
        return 1
    suffix = uuid.uuid4().hex[:10]
    with transaction.atomic():
        user, lesson = build_fixture(suffix)
        cache.set(_segments_cache_key(MEDIA_KEY), TIMELINE, 3600)
        session = create_viewing_session(
            user,
            lesson,
            PART_ID,
            media_key=MEDIA_KEY,
        )
        # Pin the clock and the head start so the expected credit is exact:
        # at rate 1.00, 20 seconds of server time earns 20 seconds of media.
        ViewingSession.objects.filter(pk=session.pk).update(
            started_at=timezone.now() - timedelta(seconds=20)
        )
        LectureProgress.objects.filter(
            student=user, lesson=lesson, part_id=PART_ID
        ).update(edge_slack_remaining_seconds=Decimal("0.00"))

        def accepted_seconds(result) -> float:
            return round(
                sum(
                    float(end) - float(start)
                    for start, end in result.as_payload().get("accepted_ranges", [])
                ),
                2,
            )

        first = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 1, [[0, 30]], 25),
            cloud_client=None,
            bucket_name="unused",
        )
        if first.status != "ok" or first.percent <= 0:
            failures.append(f"first heartbeat: status={first.status} percent={first.percent}")
        elif abs(accepted_seconds(first) - 20) > 1:
            failures.append(f"rate 1.00 credited {accepted_seconds(first)}s instead of 20s")
        else:
            checks.append("first heartbeat accepted and persisted progress")
        payload_ack = first.as_payload()
        if not payload_ack.get("accepted_ranges"):
            failures.append("first heartbeat acknowledgement reported no accepted range")
        else:
            checks.append("acknowledgement lists the accepted range")
        if not payload_ack.get("remaining_ranges"):
            failures.append("acknowledgement did not report the uncredited suffix")
        else:
            checks.append("acknowledgement reports the bounded credit suffix")
        if payload_ack.get("terminal"):
            failures.append("live partial progress was made terminal")
        else:
            checks.append("live partial progress stays retryable")

        # The disposable fixture runs faster than the 2 second report floor, so
        # each deliberate report is given an older last-heartbeat timestamp.
        def age_heartbeat(seconds: int = 60) -> None:
            ViewingSession.objects.filter(pk=session.pk).update(
                last_heartbeat=timezone.now() - timedelta(seconds=seconds)
            )

        age_heartbeat()

        replayed = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 1, [[0, 30]], 25),
            cloud_client=None,
            bucket_name="unused",
        )
        if replayed.as_payload() != first.as_payload():
            failures.append("exact duplicate did not return the stored acknowledgement")
        else:
            checks.append("exact duplicate returns the stored acknowledgement")

        # Ten more seconds of server time: the allowance grows to 30 s, of which
        # 20 s were already spent, so exactly the new [30,40] second fits.
        ViewingSession.objects.filter(pk=session.pk).update(
            started_at=timezone.now() - timedelta(seconds=30)
        )
        age_heartbeat()
        second = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 2, [[0, 30], [20, 40]], 20),
            cloud_client=None,
            bucket_name="unused",
        )
        second_ack = second.as_payload()
        if second_ack.get("sequence") != 2 or second.percent < first.percent:
            failures.append(
                "partial overlap: sequence={seq} percent={percent}".format(
                    seq=second_ack.get("sequence"), percent=second.percent
                )
            )
        elif not second_ack.get("already_saved_ranges"):
            failures.append("overlapping ranges were not recognised as already saved")
        elif not second_ack.get("accepted_ranges"):
            failures.append("the newly covered second was not accepted")
        elif abs(accepted_seconds(second) - 10) > 1:
            failures.append(f"overlap credited {accepted_seconds(second)}s instead of 10s")
        else:
            checks.append("overlapping ranges credit only the new second")

        # A second report inside two seconds is deferred without a write, and
        # the same sequence is offered back so the client retries it later.
        throttled = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 3, [[40, 60]], 5),
            cloud_client=None,
            bucket_name="unused",
        )
        if throttled.status != "resync" or throttled.reason != "throttled":
            failures.append(f"rapid report: status={throttled.status} reason={throttled.reason}")
        remaining = throttled.as_payload().get("remaining_ranges") or []
        if len(remaining) != 1 or [float(value) for value in remaining[0]] != [40.0, 60.0]:
            failures.append(
                f"throttled report did not return its ranges for retry: {remaining!r}"
            )
        else:
            checks.append("a report inside two seconds is deferred, not lost")

        stale = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 1, [[0, 10]], 5),
            cloud_client=None,
            bucket_name="unused",
        )
        if stale.status != "resync" or stale.reason != "stale_sequence":
            failures.append(f"stale sequence: status={stale.status} reason={stale.reason}")
        else:
            checks.append("older sequence resyncs instead of crediting")

        gap = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 5, [[40, 60]], 10),
            cloud_client=None,
            bucket_name="unused",
        )
        if gap.status != "resync" or gap.reason != "sequence_gap":
            failures.append(f"sequence gap: status={gap.status} reason={gap.reason}")
        else:
            checks.append("sequence gap resyncs")

        # Ending the session once is accepted; a client that keeps resending the
        # empty ended flag afterwards must be refused terminally, otherwise it
        # can replay forever inside the seven-day window.
        age_heartbeat()
        ended = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 3, [], 0, ended=True),
            cloud_client=None,
            bucket_name="unused",
        )
        if ended.status != "ok":
            failures.append(f"ended heartbeat: status={ended.status} reason={ended.reason}")
        age_heartbeat()
        ended_replay = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 4, [], 0, ended=True),
            cloud_client=None,
            bucket_name="unused",
        )
        if (
            ended_replay.status != "rejected"
            or not ended_replay.terminal
            or ended_replay.reason != "session_ended"
        ):
            failures.append(
                "empty ended replay: status={status} reason={reason} terminal={terminal}".format(
                    status=ended_replay.status,
                    reason=ended_replay.reason,
                    terminal=ended_replay.terminal,
                )
            )
        else:
            checks.append("an empty ended replay is refused terminally")

        # The guard is only for empty replays: a late flush with real ranges
        # after the session ended is still reconciled inside the window, as
        # long as it fits the frozen earned budget.
        ViewingSession.objects.filter(pk=session.pk).update(
            started_at=timezone.now() - timedelta(seconds=60)
        )
        late_flush = apply_progress_heartbeat(
            user=user,
            payload=payload(session.session_id, 4, [[40, 50]], 0, ended=False),
            cloud_client=None,
            bucket_name="unused",
        )
        if late_flush.status != "ok":
            failures.append(
                f"late ended flush: status={late_flush.status} reason={late_flush.reason}"
            )
        else:
            checks.append("a late flush with ranges is still accepted after the end")
        late_ack = late_flush.as_payload()
        if not late_ack.get("accepted_ranges") or late_ack.get("terminal"):
            failures.append("late ended flush did not accept ranges non-terminally")
        else:
            checks.append("a late flush with budget is accepted non-terminally")

        # A superseded session keeps its frozen budget. Once that budget is
        # spent, another report can never be credited: answer terminally so a
        # stale tab stops replaying its suffix.
        superseded_lesson = Lesson.objects.create(
            name=f"Heartbeat superseded lesson {suffix}",
            description="",
            links=json.dumps([{"id": MEDIA_KEY, "file_type": "video", "part_id": PART_ID}]),
            course_offering=lesson.course_offering,
            status=PublicationStatus.PUBLISHED,
            opening_date=timezone.now() - timedelta(days=1),
            created_date=timezone.localdate() - timedelta(days=2),
        )
        superseded = create_viewing_session(
            user, superseded_lesson, PART_ID, media_key=MEDIA_KEY
        )
        ViewingSession.objects.filter(pk=superseded.pk).update(
            started_at=timezone.now() - timedelta(seconds=30)
        )
        create_viewing_session(user, superseded_lesson, PART_ID, media_key=MEDIA_KEY)
        superseded = ViewingSession.objects.get(pk=superseded.pk)
        # Zero the one-off head start so "budget exhausted" is unambiguous.
        LectureProgress.objects.filter(
            student=user, lesson=superseded_lesson, part_id=PART_ID
        ).update(edge_slack_remaining_seconds=Decimal("0.00"))

        first_superseded = apply_progress_heartbeat(
            user=user,
            payload=payload(superseded.session_id, 1, [[0, 30]], 0),
            cloud_client=None,
            bucket_name="unused",
        )
        superseded_after = ViewingSession.objects.get(pk=superseded.pk)
        if (
            superseded_after.last_heartbeat is None
            or (timezone.now() - superseded_after.last_heartbeat).total_seconds() > 5
        ):
            failures.append("non-live accepted sample did not refresh last_heartbeat")
        else:
            checks.append("non-live accepted sample refreshes last_heartbeat")
        ViewingSession.objects.filter(pk=superseded.pk).update(
            last_heartbeat=timezone.now() - timedelta(seconds=60)
        )
        second_superseded = apply_progress_heartbeat(
            user=user,
            payload=payload(superseded.session_id, 2, [[30, 60]], 0),
            cloud_client=None,
            bucket_name="unused",
        )
        if first_superseded.status != "ok":
            failures.append("valid superseded late flush was not accepted")
        elif (
            second_superseded.status != "rejected"
            or not second_superseded.terminal
            or second_superseded.reason != "credit_budget_exhausted"
        ):
            failures.append(
                "superseded uncreditable remainder: status={status} reason={reason} terminal={terminal}".format(
                    status=second_superseded.status,
                    reason=second_superseded.reason,
                    terminal=second_superseded.terminal,
                )
            )
        else:
            checks.append("superseded uncreditable remainder is refused terminally")

        replay_superseded = apply_progress_heartbeat(
            user=user,
            payload=payload(superseded.session_id, 2, [[30, 60]], 0),
            cloud_client=None,
            bucket_name="unused",
        )
        if (
            replay_superseded.as_payload() != second_superseded.as_payload()
            or replay_superseded.status != "rejected"
            or not replay_superseded.terminal
        ):
            failures.append("a terminal acknowledgement did not replay exactly")
        else:
            checks.append("a terminal acknowledgement replays exactly")

        # A live session with a range outside its own media timeline can never
        # save that range, so it is refused terminally instead of replayed.
        outside_lesson = Lesson.objects.create(
            name=f"Heartbeat outside lesson {suffix}",
            description="",
            links=json.dumps([{"id": MEDIA_KEY, "file_type": "video", "part_id": PART_ID}]),
            course_offering=lesson.course_offering,
            status=PublicationStatus.PUBLISHED,
            opening_date=timezone.now() - timedelta(days=1),
            created_date=timezone.localdate() - timedelta(days=2),
        )
        outside_session = create_viewing_session(
            user, outside_lesson, PART_ID, media_key=MEDIA_KEY
        )
        outside = apply_progress_heartbeat(
            user=user,
            payload=payload(outside_session.session_id, 1, [[60, 70]], 0),
            cloud_client=None,
            bucket_name="unused",
        )
        if (
            outside.status != "rejected"
            or not outside.terminal
            or outside.reason != "outside_media_timeline"
        ):
            failures.append(
                "live outside-timeline range: status={status} reason={reason} terminal={terminal}".format(
                    status=outside.status,
                    reason=outside.reason,
                    terminal=outside.terminal,
                )
            )
        else:
            checks.append("a live outside-timeline range is refused terminally")

        # Ending the session while a range remains leaves it uncreditable: the
        # budget freezes at ended_at, so refuse the remainder terminally even
        # though the session was still live for this report.
        ended_lesson = Lesson.objects.create(
            name=f"Heartbeat ended-remainder lesson {suffix}",
            description="",
            links=json.dumps([{"id": MEDIA_KEY, "file_type": "video", "part_id": PART_ID}]),
            course_offering=lesson.course_offering,
            status=PublicationStatus.PUBLISHED,
            opening_date=timezone.now() - timedelta(days=1),
            created_date=timezone.localdate() - timedelta(days=2),
        )
        ended_session = create_viewing_session(
            user, ended_lesson, PART_ID, media_key=MEDIA_KEY
        )
        ViewingSession.objects.filter(pk=ended_session.pk).update(
            started_at=timezone.now() - timedelta(seconds=10)
        )
        LectureProgress.objects.filter(
            student=user, lesson=ended_lesson, part_id=PART_ID
        ).update(edge_slack_remaining_seconds=Decimal("0.00"))
        ended_remainder = apply_progress_heartbeat(
            user=user,
            payload=payload(ended_session.session_id, 1, [[0, 60]], 0, ended=True),
            cloud_client=None,
            bucket_name="unused",
        )
        ended_ack = ended_remainder.as_payload()
        if (
            ended_remainder.status != "rejected"
            or not ended_remainder.terminal
            or ended_remainder.reason != "partial_progress"
            or not ended_ack.get("accepted_ranges")
            or not ended_ack.get("remaining_ranges")
        ):
            failures.append(
                "ended request with a remainder: status={status} reason={reason} terminal={terminal} accepted={accepted}".format(
                    status=ended_remainder.status,
                    reason=ended_remainder.reason,
                    terminal=ended_remainder.terminal,
                    accepted=ended_ack.get("accepted_ranges"),
                )
            )
        else:
            checks.append("an ended request with an uncreditable remainder is refused terminally")

        # Same elapsed time, but the client says it played at 2x: the allowance
        # doubles, so the whole 30 s claim fits instead of the 20 s above.
        lesson_fast = Lesson.objects.create(
            name=f"Heartbeat fast lesson {suffix}",
            description="",
            links=json.dumps([{"id": MEDIA_KEY, "file_type": "video", "part_id": PART_ID}]),
            course_offering=lesson.course_offering,
            status=PublicationStatus.PUBLISHED,
            opening_date=timezone.now() - timedelta(days=1),
            created_date=timezone.localdate() - timedelta(days=2),
        )
        fast_session = create_viewing_session(
            user, lesson_fast, PART_ID, media_key=MEDIA_KEY
        )
        ViewingSession.objects.filter(pk=fast_session.pk).update(
            started_at=timezone.now() - timedelta(seconds=20)
        )
        LectureProgress.objects.filter(
            student=user, lesson=lesson_fast, part_id=PART_ID
        ).update(edge_slack_remaining_seconds=Decimal("0.00"))
        fast = apply_progress_heartbeat(
            user=user,
            payload=payload(fast_session.session_id, 1, [[0, 30]], 20, playback_rate=2.0),
            cloud_client=None,
            bucket_name="unused",
        )
        fast_seconds = accepted_seconds(fast)
        fast_rate = ViewingSession.objects.get(pk=fast_session.pk).edge_credit_rate
        if abs(fast_seconds - 30) > 1 or Decimal(str(fast_rate)) != Decimal("2.00"):
            failures.append(
                f"2x report credited {fast_seconds}s at rate {fast_rate} instead of 30s at 2.00"
            )
        else:
            checks.append("a 2x report earns twice the credit and persists its rate")

        progress = LectureProgress.objects.get(
            student=user, lesson=lesson, part_id=PART_ID
        )
        if progress.percent < first.percent:
            failures.append(f"persisted percent={progress.percent}")
        else:
            checks.append("persisted percent matches the progress it credited")

        locked = ViewingSession.objects.get(pk=session.pk)
        elapsed = (timezone.now() - locked.started_at).total_seconds()
        honoured = Decimal(str(locked.edge_earned_seconds_consumed))
        ceiling = (Decimal(str(elapsed)) * Decimal(str(locked.edge_credit_rate))).quantize(
            Decimal("0.01")
        )
        if honoured > ceiling + Decimal("1"):
            failures.append(
                f"credit {honoured}s exceeded the elapsed-time ceiling {ceiling}s"
            )
        else:
            checks.append("credit stays inside the elapsed-time ceiling")

        transaction.set_rollback(True)

    cache.delete(_segments_cache_key(MEDIA_KEY))
    if User.objects.filter(username=f"hb{suffix}").count():
        failures.append("check did not roll back its fixtures")

    if failures:
        args.report.write_text("FAIL - " + "; ".join(failures) + "\n", encoding="utf-8")
        print("Phase 8 heartbeat checks failed: " + "; ".join(failures))
        return 1
    args.report.write_text(
        "PASS - disposable PostgreSQL fixture rolled back.\n"
        + "Checks: " + ", ".join(checks) + "\n",
        encoding="utf-8",
    )
    print("Phase 8 heartbeat checks passed: " + ", ".join(checks))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
