#!/usr/bin/env python3
"""Disposable checks for attendance correction, reconciliation lookback and lock scope."""

from __future__ import annotations

import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from management_system.attendance_tasks import reconcile_daily_attendance
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    AttendanceRecord,
    Course,
    CourseOffering,
    Enrollment,
    EvaluationResult,
    Level,
    PublicationStatus,
    Role,
    TelegramConversation,
    User,
    ViewingSession,
)

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def main() -> int:
    db_name = connection.settings_dict["NAME"]
    if os.environ.get("ATTENDANCE_CORRECTION_SMOKE") != "1" or "attendance_correction" not in db_name:
        print(
            "Refusing to run: set ATTENDANCE_CORRECTION_SMOKE=1 and use a disposable "
            "database whose name contains 'attendance_correction'."
        )
        return 2

    with transaction.atomic():
        admin_role = Role.objects.get_or_create(role="admin")[0]
        student_role = Role.objects.get_or_create(role="student")[0]
        admin = User.objects.create(username="correction_admin", role=admin_role, application_status="active")
        student = User.objects.create(
            username="correction_student", role=student_role, application_status="active",
        )
        reconcile_student = User.objects.create(
            username="correction_reconcile_student", role=student_role, application_status="active",
        )
        year = AcademicYear.objects.create(
            name="2026/2027",
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 6, 30),
            is_active=True,
            ordering=1,
        )
        level = Level.objects.create(ordering=1, name_en="First", name_ar="First")
        scope = AcademicYearLevel.objects.create(
            academic_year=year, level=level, meeting_weekdays=[0],
        )
        course = Course.objects.create(name="Correction Course", level=level)
        offering = CourseOffering.objects.create(
            course=course, academic_year_level=scope, status=PublicationStatus.PUBLISHED,
        )

        monday = date(2026, 11, 23)
        next_monday = date(2026, 11, 16)
        tuesday = date(2026, 11, 24)
        target = AttendanceRecord.objects.create(
            student=student,
            course_offering=offering,
            attendance_date=monday,
            action=AttendanceRecord.Action.ENTRANCE,
            source=AttendanceRecord.Source.SCAN,
        )
        AttendanceRecord.objects.create(
            student=student,
            course_offering=offering,
            attendance_date=monday,
            action=AttendanceRecord.Action.EXIT,
            source=AttendanceRecord.Source.SCAN,
        )

        client = Client()
        client.force_login(admin)
        url = reverse("attendance-correction", args=[target.pk])

        def post(payload):
            response = client.post(url, payload)
            target.refresh_from_db()
            return response

        response = post({"attendance_date": monday.isoformat(), "action": "bogus"})
        check(
            "Invalid action is rejected without writing",
            response.status_code == 302
            and target.attendance_date == monday
            and target.action == AttendanceRecord.Action.ENTRANCE
            and target.corrected_at is None,
        )
        response = post({"attendance_date": "not-a-date", "action": "exit"})
        check(
            "Invalid date is rejected without writing",
            response.status_code == 302
            and target.attendance_date == monday
            and target.action == AttendanceRecord.Action.ENTRANCE,
        )
        response = post({"attendance_date": "2027-07-01", "action": "exit"})
        check(
            "Out-of-year date is rejected without writing",
            response.status_code == 302 and target.attendance_date == monday,
        )
        response = post({"attendance_date": tuesday.isoformat(), "action": "exit"})
        check(
            "Unscheduled date is rejected without writing",
            response.status_code == 302 and target.attendance_date == monday,
        )
        response = post({"attendance_date": monday.isoformat(), "action": "exit"})
        check(
            "Duplicate record is rejected without writing",
            response.status_code == 302
            and target.attendance_date == monday
            and target.action == AttendanceRecord.Action.ENTRANCE,
        )
        response = post({"attendance_date": next_monday.isoformat(), "action": "exit"})
        target.refresh_from_db()
        check(
            "Valid correction writes once and records the actor",
            response.status_code == 302
            and target.attendance_date == next_monday
            and target.action == AttendanceRecord.Action.EXIT
            and target.corrected_by_id == admin.pk
            and target.corrected_at is not None,
        )

        # Reconciliation lookback: yesterday is repaired, two days ago is not.
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        older = today - timedelta(days=2)
        for target_date in (yesterday, older):
            AttendanceRecord.objects.create(
                student=reconcile_student,
                course_offering=offering,
                attendance_date=target_date,
                action=AttendanceRecord.Action.ENTRANCE,
                source=AttendanceRecord.Source.SCAN,
            )
        created = reconcile_daily_attendance()
        check(
            "Reconciliation repairs yesterday",
            AttendanceRecord.objects.filter(
                student=reconcile_student,
                course_offering=offering,
                attendance_date=yesterday,
                action=AttendanceRecord.Action.EXIT,
            ).exists(),
        )
        check(
            "Reconciliation does not reach further than yesterday",
            not AttendanceRecord.objects.filter(
                student=reconcile_student,
                course_offering=offering,
                attendance_date=older,
                action=AttendanceRecord.Action.EXIT,
            ).exists(),
        )
        check("Reconciliation reports created exits", created >= 1)

        # Lock scope: related shared rows must not be locked by the scoped queries.
        lock_queries = {
            "heartbeat": ViewingSession.objects.select_for_update(of=("self",)).select_related(
                "lesson__course_offering__academic_year_level__academic_year"
            ),
            "evaluation result": EvaluationResult.objects.select_for_update(of=("self",)).select_related(
                "formula__academic_year_level__academic_year"
            ),
            "enrollment": Enrollment.objects.select_for_update(of=("self",)).select_related(
                "student", "academic_year_level__academic_year"
            ),
            "telegram conversation": TelegramConversation.objects.select_for_update(of=("self",)).select_related(
                "claimed_by", "handled_by"
            ),
        }
        check(
            "Scoped locks render FOR UPDATE OF",
            all("FOR UPDATE OF" in str(queryset.query).upper() for queryset in lock_queries.values()),
        )

        transaction.set_rollback(True)

    failed = [name for name, ok in CHECKS if not ok]
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("Failed checks: " + ", ".join(failed))
        return 1
    print("ALL_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
