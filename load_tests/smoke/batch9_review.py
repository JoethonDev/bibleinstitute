"""Batch 9 review smoke: outline navigation, form drafts and calendar labels.

Runtime checks run inside one rolled-back transaction on a disposable database.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from datetime import date

from django.contrib.messages import get_messages
from django.db import transaction
from django.test import Client
from django.test.utils import setup_test_environment, teardown_test_environment
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Course,
    CourseOffering,
    Enrollment,
    Lesson,
    Level,
    MobileAppRelease,
    PublicationStatus,
    Quiz,
    Role,
    User,
)
from management_system.student_experience.lesson import build_lesson_context
from management_system.utils.student_data import student_calendar_data

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


class Rollback(Exception):
    pass


setup_test_environment()


def make_user(username, role_code):
    role = Role.objects.get(role=role_code)
    user = User.objects.create_user(
        username=username, email=f"{username}@example.test", password="TempPass!234"
    )
    user.role = role
    user.application_status = "active"
    user.save(update_fields=["role", "application_status"])
    return user


try:
    with transaction.atomic():
        year = AcademicYear.objects.create(
            name="B9R-2026", starts_on=date(2026, 9, 1), ends_on=date(2027, 6, 30),
            is_active=True, ordering=970,
        )
        level = Level.objects.create(ordering=970, name_en="ZZ Review Level", name_ar="")
        scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
        course = Course.objects.create(name="B9R Course", level=level)
        offering = CourseOffering.objects.create(
            course=course, academic_year_level=scope, status=PublicationStatus.PUBLISHED,
        )
        student = make_user("b9r_student", "student")
        Enrollment.objects.create(
            student=student, academic_year_level=scope, course_offering=None,
            enrollment_type=Enrollment.Type.NORMAL, status=Enrollment.Status.ACTIVE,
        )
        admin = make_user("b9r_admin", "admin")
        admin.is_superuser = True
        admin.save(update_fields=["is_superuser"])

        first = Lesson.objects.create(
            name="B9R Lesson 01", links="[]", course_offering=offering,
            status=PublicationStatus.PUBLISHED,
        )
        middle = None
        twentieth = None
        last = None
        for index in range(2, 26):
            lesson = Lesson.objects.create(
                name=f"B9R Lesson {index:02d}", links="[]", course_offering=offering,
                status=PublicationStatus.PUBLISHED,
            )
            if index == 2:
                middle = lesson
            if index == 20:
                twentieth = lesson
            if index == 25:
                last = lesson

        context = build_lesson_context(student, offering, last, [])
        check(
            "lesson 25 keeps its previous neighbour and position",
            context["previous_lesson"] is not None
            and context["previous_lesson"].name == "B9R Lesson 24"
            and context["lesson_position"] == 25
            and context["lesson_total"] == 25
            and context["next_lesson"] is None,
            (context["lesson_position"], context["lesson_total"]),
        )
        context = build_lesson_context(student, offering, twentieth, [])
        check(
            "lesson 20 links to lesson 21 beyond the first outline page",
            context["next_lesson"] is not None
            and context["next_lesson"].name == "B9R Lesson 21"
            and context["lesson_position"] == 20,
            context["next_lesson"].name if context["next_lesson"] else None,
        )
        context = build_lesson_context(student, offering, middle, [])
        check(
            "lesson 2 points back to lesson 1",
            context["previous_lesson"] is not None
            and context["previous_lesson"].pk == first.pk
            and context["lesson_position"] == 2,
        )

        context = student_calendar_data(student, language="ar")
        check(
            "calendar scope falls back to the English level name",
            context and context["scope"] and context["scope"]["level"] == "ZZ Review Level",
            context["scope"]["level"] if context and context["scope"] else None,
        )

        # --- form drafts -------------------------------------------------
        other_level = Level.objects.create(ordering=971, name_en="B9R Extra", name_ar="")
        client = Client()
        client.force_login(admin)

        response = client.post(
            reverse("academic-year-create"),
            {
                "name": "B9R Draft Year",
                "levels": [str(level.pk), str(other_level.pk)],
                "starts_on": "2027-01-01",
                "ends_on": "2026-01-01",
                "ordering": "971",
            },
        )
        page = client.get(response["Location"])
        year_form = page.context["year_form"]
        values = year_form["levels"].value() or []
        check(
            "failed year create keeps every selected level",
            year_form.is_bound and len(values) == 2 and {str(level.pk), str(other_level.pk)} == set(values),
            values,
        )
        check(
            "the create draft is consumed once",
            "academic_year_create_draft" not in client.session,
        )

        years = []
        for offset in range(12):
            years.append(
                AcademicYear.objects.create(
                    name=f"B9R Year {offset + 1:02d}",
                    starts_on=date(2026, 9, 1),
                    ends_on=date(2027, 6, 30),
                    ordering=980 + offset,
                )
            )
        target_year = years[-1]
        response = client.post(
            reverse("academic-year-edit", args=[target_year.pk]),
            {
                "name": "B9R Year 12 edited",
                "levels": [str(level.pk)],
                "starts_on": "2027-01-01",
                "ends_on": "2026-01-01",
                "ordering": "991",
            },
        )
        page = client.get(response["Location"])
        page_years = [row.pk for row in page.context["year_page_obj"].object_list]
        check(
            "a failed edit renders on the page that holds the year",
            target_year.pk in page_years
            and b"B9R Year 12 edited" in page.content
            and "academic_year_edit_draft" not in client.session,
            page_years,
        )
        second = client.get(reverse("academic-setup"))
        check(
            "the edit draft never reappears on a later visit",
            b"B9R Year 12 edited" not in second.content,
        )

        # --- legacy calendar scope form ----------------------------------
        prior_year = AcademicYear.objects.create(
            name="B9R-2025", starts_on=date(2025, 9, 1), ends_on=date(2026, 6, 30),
            is_active=False, ordering=969,
        )
        prior_scope = AcademicYearLevel.objects.create(
            academic_year=prior_year, level=level,
        )
        Enrollment.objects.create(
            student=student, academic_year_level=prior_scope, course_offering=None,
            enrollment_type=Enrollment.Type.NORMAL, status=Enrollment.Status.COMPLETED,
        )
        current_enrollment = Enrollment.objects.get(
            student=student, academic_year_level=scope
        )
        student_client = Client()
        student_client.force_login(student)
        legacy = student_client.get(
            f"{reverse('student-calendar')}?enrollment_scope={current_enrollment.pk}"
            "&month=2026-10",
        )
        check(
            "legacy calendar posts an absolute YYYY-M month",
            legacy.status_code == 200
            and b'name="month" value="2026-10"' in legacy.content,
            legacy.status_code,
        )

        release_count = MobileAppRelease.objects.count()
        release_response = client.post(
            reverse("app-release-manage"),
            {"version_name": "", "version_code": "99999", "release_notes": ""},
        )
        release_messages = [
            str(message) for message in get_messages(release_response.wsgi_request)
        ]
        check(
            "a missing app version name stops before the upload check",
            release_response.status_code == 302
            and MobileAppRelease.objects.count() == release_count
            and release_messages
            == [_("Version name and a positive version code are required.")],
            release_messages,
        )

        now = timezone.now()
        for index in range(20):
            Quiz.objects.create(
                name=f"B9R Closed Quiz {index + 1:02d}",
                course_offering=offering,
                status=PublicationStatus.PUBLISHED,
                total_grade=10,
                opening_date=now - timezone.timedelta(days=2),
                closing_date=now - timezone.timedelta(days=1),
                duration_minutes=0,
                reminders_enabled=False,
            )
        quiz_21 = Quiz.objects.create(
            name="B9R Open Quiz 21",
            course_offering=offering,
            status=PublicationStatus.PUBLISHED,
            total_grade=10,
            opening_date=now - timezone.timedelta(hours=1),
            closing_date=now + timezone.timedelta(hours=2),
            duration_minutes=0,
            reminders_enabled=False,
        )
        lesson_context = build_lesson_context(student, offering, first, [])
        check(
            "the lesson next quiz carries its URL from page two",
            lesson_context["next_quiz"] is not None
            and lesson_context["next_quiz"]["id"] == quiz_21.pk
            and lesson_context["next_quiz"]["url"]
            == reverse("quiz-details", args=[offering.pk, quiz_21.pk]),
            lesson_context["next_quiz"],
        )

        raise Rollback()
except Rollback:
    pass

teardown_test_environment()

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)
