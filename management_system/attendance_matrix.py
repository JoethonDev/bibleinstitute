from __future__ import annotations

from typing import Any

from django.core.paginator import Page
from django.db.models import Count, Exists, OuterRef, Q, QuerySet

from .academic_access import READABLE_ENROLLMENT_STATUSES
from .models import (
    AcademicYearLevel,
    AcademicYearLevelMeeting,
    AttendanceRecord,
    Enrollment,
    LiveLectureAttendanceEvidence,
    User,
)
from .utils.attendance import (
    AttendanceDayStatus,
    awarded_live_attendance_keys,
    fully_scanned_attendance_day,
    grade_attendance_day,
)
from .utils.search import normalized_contains_q, normalize_search_text


ATTENDANCE_MATRIX_PAGE_SIZE = 25
ATTENDANCE_MATRIX_STATUS_VALUES = frozenset({"all", "scanned", "not_scanned", "complete", "incomplete", "absent"})


def attendance_matrix_meetings(
    scope: AcademicYearLevel,
    *,
    offering_id: int | None = None,
    starts_on=None,
    ends_on=None,
) -> list[dict[str, Any]]:
    """Return the bounded date/course columns for one academic scope."""
    meetings = AcademicYearLevelMeeting.objects.filter(
        academic_year_level_id=scope.pk,
    ).select_related("course_offering__course").order_by(
        "meeting_date", "course_offering__course__name", "pk"
    )
    if offering_id is not None:
        meetings = meetings.filter(course_offering_id=offering_id)
    if starts_on is not None:
        meetings = meetings.filter(meeting_date__gte=starts_on)
    if ends_on is not None:
        meetings = meetings.filter(meeting_date__lte=ends_on)

    return [
        {
            "id": meeting.pk,
            "date": meeting.meeting_date,
            "offering_id": getattr(meeting, "course_offering_id"),
            "course_name": meeting.course_offering.course.name,
        }
        for meeting in meetings
    ]


DEFAULT_WINDOW_DAYS = 90
MAX_MATRIX_COLUMNS = 60


def _meeting_record_queryset(meetings: list[dict[str, Any]]) -> QuerySet[AttendanceRecord]:
    """Build the common record scope from the selected matrix columns."""
    if not meetings:
        return AttendanceRecord.objects.none()
    meeting_filter = Q()
    for meeting in meetings:
        meeting_filter |= Q(
            course_offering_id=meeting["offering_id"],
            attendance_date=meeting["date"],
        )
    return AttendanceRecord.objects.filter(meeting_filter)


def _meeting_live_filter(meetings: list[dict[str, Any]]) -> Q:
    meeting_ids = [
        meeting["id"] for meeting in meetings if meeting.get("id") is not None
    ]
    if meeting_ids:
        return Q(lecture_session__schedule__meeting_id__in=meeting_ids)
    meeting_filter = Q(pk__in=[])
    for meeting in meetings:
        meeting_filter |= Q(
            lecture_session__schedule__meeting__course_offering_id=meeting["offering_id"],
            lecture_session__schedule__meeting__meeting_date=meeting["date"],
        )
    return meeting_filter


def _meeting_live_keys(
    meetings: list[dict[str, Any]],
    *,
    student_ids: list[int],
) -> set[tuple[int, int, Any]]:
    if not meetings or not student_ids:
        return set()
    meeting_pairs = {
        (meeting["offering_id"], meeting["date"]) for meeting in meetings
    }
    keys = awarded_live_attendance_keys(
        student_ids=student_ids,
        offering_ids=[meeting["offering_id"] for meeting in meetings],
        starts_on=min(meeting["date"] for meeting in meetings),
        ends_on=max(meeting["date"] for meeting in meetings),
    )
    return {
        key
        for key in keys
        if (key[1], key[2]) in meeting_pairs
    }


def attendance_matrix_student_queryset(
    scope: AcademicYearLevel,
    meetings: list[dict[str, Any]],
    *,
    name: str = "",
    source: str = "",
    action: str = "",
    status: str = "all",
) -> QuerySet[User]:
    """Return the SQL-paginated offline roster for the selected matrix."""
    queryset = User.objects.filter(
        role__role="student",
        study_mode="offline",
        application_status="active",
        enrollments__academic_year_level_id=scope.pk,
        enrollments__status__in=READABLE_ENROLLMENT_STATUSES,
        enrollments__enrollment_type=Enrollment.Type.NORMAL,
        enrollments__course_offering__isnull=True,
    )
    if name:
        normalized_name = normalize_search_text(name)
        queryset = queryset.filter(
            normalized_contains_q(("first_name", "last_name", "username", "email"), normalized_name)
        )

    # Source/action are display filters: completion membership and scores use
    # the complete entrance/exit pairs and awarded live-attendance days, never
    # the filtered subset. No AttendanceRecord is synthesized for live awards.
    records = _meeting_record_queryset(meetings)
    queryset = queryset.annotate(
        _has_live_award=Exists(
            LiveLectureAttendanceEvidence.objects.filter(
                status=LiveLectureAttendanceEvidence.Status.AWARDED,
                student_id=OuterRef("pk"),
            ).filter(_meeting_live_filter(meetings))
        )
    )

    student_ids = records.values("student_id")
    if status in {"scanned", "complete", "incomplete"}:
        if status == "scanned":
            queryset = queryset.filter(
                Q(pk__in=student_ids) | Q(_has_live_award=True)
            )
        elif status == "complete":
            complete_days = (
                records.values(
                    "student_id", "course_offering_id", "attendance_date"
                )
                .annotate(action_count=Count("action", distinct=True))
                .filter(action_count=2)
            )
            queryset = queryset.filter(
                Q(pk__in=complete_days.values("student_id"))
                | Q(_has_live_award=True)
            )
        else:
            same_day_live_award = LiveLectureAttendanceEvidence.objects.filter(
                status=LiveLectureAttendanceEvidence.Status.AWARDED,
                student_id=OuterRef("student_id"),
                lecture_session__schedule__meeting__course_offering_id=OuterRef(
                    "course_offering_id"
                ),
                lecture_session__schedule__meeting__meeting_date=OuterRef(
                    "attendance_date"
                ),
            )
            incomplete_days = (
                records.values(
                    "student_id", "course_offering_id", "attendance_date"
                )
                .annotate(action_count=Count("action", distinct=True))
                .filter(action_count=1)
                .filter(~Exists(same_day_live_award))
            )
            queryset = queryset.filter(
                pk__in=incomplete_days.values("student_id")
            )
    elif status in {"not_scanned", "absent"}:
        queryset = queryset.exclude(
            Q(pk__in=student_ids) | Q(_has_live_award=True)
        )

    return queryset.distinct().order_by("last_name", "first_name", "username", "pk")


def _record_source_label(record: AttendanceRecord | None) -> str:
    if record is None:
        return "-"
    return str(dict(AttendanceRecord.Source.choices).get(record.source, record.source))


def _record_by_label(record: AttendanceRecord | None) -> str:
    if record is None:
        return "-"
    actor = getattr(record, "scanned_by", None)
    if getattr(record, "scanned_by_id", None) and actor:
        return actor.get_full_name() or actor.username
    return _record_source_label(record)


def attendance_matrix_page(
    page: Page,
    meetings: list[dict[str, Any]],
    *,
    source: str = "",
    action: str = "",
    policy,
) -> list[dict[str, Any]]:
    """Shape one bounded student page without queries inside the row loop."""
    students = list(page.object_list)
    student_ids = [student.pk for student in students]
    if not students or not meetings:
        return []

    records = _meeting_record_queryset(meetings).filter(student_id__in=student_ids)
    records = records.select_related("scanned_by")
    live_keys = _meeting_live_keys(meetings, student_ids=student_ids)
    # Filters are presentation-only: grading always uses the complete pair, so
    # selecting Source=Scan cannot turn a scanned entrance + reconciled exit
    # into an incomplete day or change the score.
    record_map: dict[tuple[int, int, Any], dict[str, AttendanceRecord]] = {}
    display_map: dict[tuple[int, int, Any], dict[str, AttendanceRecord]] = {}
    for record in records:
        student_id = getattr(record, "student_id")
        offering_id = getattr(record, "course_offering_id")
        key = (student_id, offering_id, record.attendance_date)
        record_map.setdefault(key, {})[record.action] = record
        if source and record.source != source:
            continue
        if action and record.action != action:
            continue
        display_map.setdefault(key, {})[record.action] = record

    rows = []
    for student in students:
        cells = []
        full_days = fully_scanned_days = partial_days = incomplete_days = absent_days = 0
        score = 0
        for meeting in meetings:
            key = (student.pk, meeting["offering_id"], meeting["date"])
            pair = record_map.get(key, {})
            display_pair = display_map.get(key, {})
            live_awarded = key in live_keys
            fully_scanned_days += int(fully_scanned_attendance_day(pair))
            day = grade_attendance_day(
                pair.get("entrance"),
                pair.get("exit"),
                policy,
                live_awarded=live_awarded,
            )
            if day.status == AttendanceDayStatus.ON_TIME:
                full_days += 1
            elif day.status in {
                AttendanceDayStatus.LATE_ENTRANCE,
                AttendanceDayStatus.EARLY_EXIT,
                AttendanceDayStatus.LATE_AND_EARLY,
            }:
                partial_days += 1
            elif day.status == AttendanceDayStatus.INCOMPLETE:
                incomplete_days += 1
            else:
                absent_days += 1
            score += day.grade
            cells.append({
                "meeting": meeting,
                "entrance": display_pair.get("entrance"),
                "exit": display_pair.get("exit"),
                "status": day.status,
                "status_label": AttendanceDayStatus(day.status).label,
                "grade": day.grade,
                "entrance_source_label": _record_source_label(display_pair.get("entrance")),
                "exit_source_label": _record_source_label(display_pair.get("exit")),
                "entrance_by_label": _record_by_label(display_pair.get("entrance")),
                "exit_by_label": _record_by_label(display_pair.get("exit")),
                "live_awarded": live_awarded,
            })
        rows.append({
            "student": student,
            "cells": cells,
            "full_days": full_days,
            "fully_scanned_days": fully_scanned_days,
            "partial_days": partial_days,
            "incomplete_days": incomplete_days,
            "absent_days": absent_days,
            "score": score,
        })
    return rows
