from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime, time
from typing import Iterator

from django.db.models import Q
from django.utils import timezone

from ..models import AttendancePolicy, AttendanceRecord, Enrollment, Grade, Lesson, PublicationStatus
from .attendance import (
    DAY_GRADE_FULL,
    DAY_GRADE_PARTIAL,
    awarded_live_attendance_keys,
    fully_scanned_attendance_day,
    grade_attendance_day,
    merge_attendance_pairs,
    pair_attendance_records,
)
from .search import normalized_contains_q
from ..progress_activity import online_attendance_for_students

REPORT_BATCH_SIZE = 500


@dataclass(frozen=True)
class ReportFacts:
    """Scope-wide report facts loaded once per bounded run or page."""

    policy: AttendancePolicy
    expected_count: int
    offering_ids: tuple[int, ...]
    window_start: datetime
    window_end: datetime


@dataclass(frozen=True)
class ReportBatch:
    """One bounded enrollment page plus the facts needed to render its sheets."""

    rows: list
    attendance_by_student: dict
    live_attendance_by_student: dict
    facts: ReportFacts


def report_enrollments(academic_year_level, student_search=None, study_mode=None):
    """Return one SQL-backed normal-enrollment row per student in a scope."""
    # Totals are computed by the canonical row builder from the bounded grade
    # detail query; annotating them here duplicated that work and made the
    # paginator/count SQL more expensive without any consumer.
    enrollments = Enrollment.objects.filter(
        academic_year_level=academic_year_level,
        enrollment_type=Enrollment.Type.NORMAL,
        course_offering__isnull=True,
        status__in=[Enrollment.Status.ACTIVE, Enrollment.Status.COMPLETED],
    ).select_related(
        "student", "student__role", "academic_year_level__academic_year", "academic_year_level__level"
    )
    if student_search:
        search_filter = normalized_contains_q(
            ("student__username", "student__first_name", "student__last_name", "student__email"),
            student_search,
        )
        if str(student_search).isdigit():
            search_filter |= Q(student_id=int(student_search))
        enrollments = enrollments.filter(search_filter)
    if study_mode in ("online", "offline"):
        enrollments = enrollments.filter(student__study_mode=study_mode)
    return enrollments.order_by("student__last_name", "student__first_name", "student__username")


def load_report_facts(academic_year_level, course_offering_id=None) -> ReportFacts:
    """Load scope facts once for the paginated report or bounded export."""

    lesson_counts = Lesson.objects.filter(
        course_offering__academic_year_level=academic_year_level,
        status=PublicationStatus.PUBLISHED,
    )
    if course_offering_id:
        lesson_counts = lesson_counts.filter(course_offering_id=course_offering_id)
    offerings = academic_year_level.course_offerings.all()
    if course_offering_id:
        offerings = offerings.filter(pk=course_offering_id)
    year = academic_year_level.academic_year
    year_end = timezone.make_aware(datetime.combine(year.ends_on, time.max))
    return ReportFacts(
        policy=AttendancePolicy.load(),
        expected_count=lesson_counts.count(),
        offering_ids=tuple(offerings.values_list("pk", flat=True)),
        window_start=timezone.make_aware(datetime.combine(year.starts_on, time.min)),
        # An archived year's window must not grow with later content.
        window_end=min(timezone.now(), year_end),
    )


def _build_report_batch(enrollments, academic_year_level, course_offering_id, facts: ReportFacts) -> ReportBatch:
    """Load one bounded student batch's grades and attendance exactly once."""

    enrollments = list(enrollments)
    if not enrollments:
        return ReportBatch(
            rows=[],
            attendance_by_student={},
            live_attendance_by_student={},
            facts=facts,
        )
    student_ids = [enrollment.student_id for enrollment in enrollments]
    grades = Grade.objects.filter(
        user_id__in=student_ids,
        quiz__course_offering__academic_year_level=academic_year_level,
    )
    if course_offering_id:
        grades = grades.filter(quiz__course_offering_id=course_offering_id)
    grades = grades.select_related("user", "quiz__course_offering__course").order_by(
        "user__last_name", "user__first_name", "quiz__course_offering__course__name", "quiz__name"
    )
    grade_details = defaultdict(list)
    for grade in grades:
        grade_details[grade.user_id].append({
            "quiz_name": grade.quiz.name,
            "course_name": grade.quiz.course_offering.course.name,
            "grade": grade.total_grade,
            "total": grade.quiz.total_grade,
        })

    records = AttendanceRecord.objects.filter(
        student_id__in=student_ids,
        course_offering__academic_year_level=academic_year_level,
    )
    if course_offering_id:
        records = records.filter(course_offering_id=course_offering_id)
    records = records.values("student_id", "course_offering_id", "attendance_date", "action", "source", "scanned_at")
    attendance_by_student = merge_attendance_pairs(pair_attendance_records(records))
    live_keys = awarded_live_attendance_keys(
        student_ids=student_ids,
        academic_year_level_id=academic_year_level.pk,
        course_offering_id=course_offering_id,
    )
    live_attendance_by_student: dict[int, set] = {}
    for live_student_id, _offering_id, live_date in live_keys:
        live_attendance_by_student.setdefault(live_student_id, set()).add(live_date)
    active_online_ids = [
        enrollment.student_id
        for enrollment in enrollments
        if enrollment.status == Enrollment.Status.ACTIVE and enrollment.student.study_mode == "online"
    ]
    online_attendance = online_attendance_for_students(
        student_ids=active_online_ids,
        offering_ids=list(facts.offering_ids),
        window_start=facts.window_start,
        window_end=facts.window_end,
        policy=facts.policy,
    )

    rows = []
    for enrollment in enrollments:
        student = enrollment.student
        details = grade_details[student.pk]
        earned = sum(detail["grade"] for detail in details)
        available = sum(detail["total"] for detail in details)
        if student.study_mode == "online":
            online = online_attendance.get(student.pk)
            if online is not None:
                expected = online["expected"]
                valid = online["valid"]
                invalid = online["partial"]
                absent = online["absent"]
                attendance_score = online["attendance_score"]
                fully_scanned = None
                attendance_rate = round(float(attendance_score) / expected * 100, 1) if expected else 0
                absence_rate = round(absent / expected * 100, 1) if expected else 0
            else:
                expected = valid = invalid = absent = fully_scanned = None
                attendance_score = attendance_rate = absence_rate = None
        else:
            days = attendance_by_student.get(student.pk, {})
            live_days = live_attendance_by_student.get(student.pk, set())
            full = partial = 0
            fully_scanned = 0
            attendance_score = Decimal("0")
            for attendance_day in sorted(set(days) | live_days):
                pair = days.get(attendance_day, {})
                fully_scanned += int(fully_scanned_attendance_day(pair))
                day = grade_attendance_day(
                    pair.get("entrance"),
                    pair.get("exit"),
                    facts.policy,
                    live_awarded=attendance_day in live_days,
                )
                attendance_score += day.grade
                if day.grade == DAY_GRADE_FULL:
                    full += 1
                elif day.grade == DAY_GRADE_PARTIAL:
                    partial += 1
            expected = facts.expected_count
            valid = full
            invalid = partial
            absent = max(facts.expected_count - full - partial, 0)
            attendance_rate = round(float(attendance_score) / expected * 100, 1) if expected else 0
            absence_rate = round(absent / expected * 100, 1) if expected else 0
        rows.append({
            "student_id": student.pk,
            "username": student.username,
            "first_name": student.first_name,
            "last_name": student.last_name,
            "study_mode": student.study_mode or "",
            "level": enrollment.academic_year_level.level.display_name,
            "year_name": academic_year_level.academic_year.name,
            "grade_earned": earned,
            "grade_available": available,
            "grade_percent": round(earned / available * 100, 1) if available else 0,
            "expected": expected,
            "valid": valid,
            "invalid": invalid,
            "absent": absent,
            "fully_scanned": fully_scanned,
            "attendance_score": attendance_score,
            "attendance_rate": attendance_rate,
            "absence_rate": absence_rate,
            "grade_details": details,
        })
    return ReportBatch(
        rows=rows,
        attendance_by_student=attendance_by_student,
        live_attendance_by_student=live_attendance_by_student,
        facts=facts,
    )


def build_report_page_rows(enrollments, academic_year_level, course_offering_id=None, facts=None):
    """Build rows for an already SQL-paginated enrollment page.

    Grades, attendance, policy and the lesson denominator are loaded once for
    the complete page, never once per student.
    """
    enrollments = list(enrollments)
    if not enrollments:
        return []
    facts = facts or load_report_facts(academic_year_level, course_offering_id)
    return _build_report_batch(enrollments, academic_year_level, course_offering_id, facts).rows


def iter_report_batches(
    academic_year_level,
    student_id=None,
    study_mode=None,
    course_offering_id=None,
    facts=None,
) -> Iterator[ReportBatch]:
    """Yield bounded enrollment batches with their loaded facts exactly once.

    Report headings and all three workbook sheets consume these batches; the
    policy and lesson denominator are read once for the whole run, and only
    when the population is non-empty.
    """
    search = str(student_id) if student_id else None
    queryset = report_enrollments(academic_year_level, search, study_mode)
    page = []
    for enrollment in queryset.iterator(chunk_size=REPORT_BATCH_SIZE):
        page.append(enrollment)
        if len(page) >= REPORT_BATCH_SIZE:
            if facts is None:
                facts = load_report_facts(academic_year_level, course_offering_id)
            yield _build_report_batch(page, academic_year_level, course_offering_id, facts)
            page = []
    if page:
        if facts is None:
            facts = load_report_facts(academic_year_level, course_offering_id)
        yield _build_report_batch(page, academic_year_level, course_offering_id, facts)


def iter_report_data(academic_year_level, student_id=None, study_mode=None, course_offering_id=None):
    """Yield report rows in bounded pages for streaming and workbook exports."""
    for batch in iter_report_batches(
        academic_year_level,
        student_id=student_id,
        study_mode=study_mode,
        course_offering_id=course_offering_id,
    ):
        yield from batch.rows
