#!/usr/bin/env python3
"""Disposable checks that lesson/quiz hard delete preserves student history."""

from __future__ import annotations

import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from django.contrib.messages import get_messages
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation

from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Course,
    CourseOffering,
    Grade,
    LectureProgress,
    Level,
    Lesson,
    PublicationStatus,
    Question,
    Quiz,
    Role,
    User,
)

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def make_quiz(name, offering):
    now = timezone.now()
    return Quiz.objects.create(
        name=name,
        course_offering=offering,
        total_grade=10,
        opening_date=now - timedelta(hours=1),
        closing_date=now + timedelta(hours=1),
        duration_minutes=0,
    )


def main() -> int:
    db_name = connection.settings_dict["NAME"]
    if os.environ.get("PROTECTED_DELETE_SMOKE") != "1" or "protected_delete" not in db_name:
        print(
            "Refusing to run: set PROTECTED_DELETE_SMOKE=1 and use a disposable "
            "database whose name contains 'protected_delete'."
        )
        return 2

    with transaction.atomic():
        admin_role = Role.objects.get_or_create(role="admin")[0]
        student_role = Role.objects.get_or_create(role="student")[0]
        admin = User.objects.create(username="protect_admin", role=admin_role, application_status="active")
        student = User.objects.create(username="protect_student", role=student_role, application_status="active")
        year = AcademicYear.objects.create(
            name="2026/2027",
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 6, 30),
            is_active=True,
            ordering=1,
        )
        level = Level.objects.create(ordering=1, name_en="First", name_ar="First")
        scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
        course = Course.objects.create(name="Protect Course", level=level)
        offering = CourseOffering.objects.create(
            course=course,
            academic_year_level=scope,
            status=PublicationStatus.PUBLISHED,
        )
        lesson = Lesson.objects.create(
            name="Protected Lesson",
            links="[]",
            course_offering=offering,
        )
        LectureProgress.objects.create(
            student=student,
            lesson=lesson,
            part_id="p1",
        )
        quiz = make_quiz("Protected Quiz", offering)
        Question.objects.create(
            quiz=quiz,
            title="Protected question",
            question_type="written",
            choices=None,
            grade=5,
            auto_grade=False,
        )
        Grade.objects.create(user=student, quiz=quiz, total_grade=5)

        client = Client()
        client.force_login(admin)
        with translation.override("en"):
            lesson_response = client.post(reverse("lesson-delete", args=[lesson.pk]))
            quiz_response = client.post(reverse("quiz-delete", args=[quiz.pk]))
        check(
            "Lesson delete with progress is refused with 409",
            lesson_response.status_code == 409,
        )
        check("The lesson and its progress remain", Lesson.objects.filter(pk=lesson.pk).exists() and LectureProgress.objects.filter(lesson=lesson).exists())
        check(
            "Quiz delete with a question/grade is refused with 409",
            quiz_response.status_code == 409,
        )
        check("The quiz and its grade remain", Quiz.objects.filter(pk=quiz.pk).exists() and Grade.objects.filter(quiz=quiz).exists())
        with translation.override("en"):
            lesson_delete_response = client.delete(reverse("lesson-delete", args=[lesson.pk]))
            quiz_delete_response = client.delete(reverse("quiz-delete", args=[quiz.pk]))
        check(
            "Lesson DELETE (the row action) is refused with 409",
            lesson_delete_response.status_code == 409,
        )
        check(
            "Quiz DELETE (the row action) is refused with 409",
            quiz_delete_response.status_code == 409,
        )
        check(
            "The DELETE attempts keep the lesson, quiz and their history",
            Lesson.objects.filter(pk=lesson.pk).exists()
            and LectureProgress.objects.filter(lesson=lesson).exists()
            and Quiz.objects.filter(pk=quiz.pk).exists()
            and Grade.objects.filter(quiz=quiz).exists(),
        )
        check(
            "A refused POST delete queues no success message",
            list(get_messages(lesson_response.wsgi_request)) == []
            and list(get_messages(quiz_response.wsgi_request)) == [],
        )
        check(
            "A refused DELETE queues no success message",
            list(get_messages(lesson_delete_response.wsgi_request)) == []
            and list(get_messages(quiz_delete_response.wsgi_request)) == [],
        )

        empty_lesson = Lesson.objects.create(
            name="Empty Lesson",
            links="[]",
            course_offering=offering,
        )
        empty_quiz = make_quiz("Empty Quiz", offering)
        with translation.override("en"):
            empty_lesson_response = client.post(reverse("lesson-delete", args=[empty_lesson.pk]))
            empty_quiz_response = client.post(reverse("quiz-delete", args=[empty_quiz.pk]))
        check(
            "A lesson without student history still deletes",
            empty_lesson_response.status_code == 302
            and not Lesson.objects.filter(pk=empty_lesson.pk).exists(),
        )
        check(
            "A quiz without questions or grades still deletes",
            empty_quiz_response.status_code == 302
            and not Quiz.objects.filter(pk=empty_quiz.pk).exists(),
        )

        from management_system.academic_enrollment import lock_academic_transition

        lock_academic_transition()
        lock_academic_transition()
        check("The academic transition advisory lock is reentrant", True)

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
