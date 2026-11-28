#!/usr/bin/env python3
"""Disposable checks for OPEN-31: removing a quiz question that has answers.

Run against a disposable PostgreSQL database whose name contains
``question_removal`` with ``QUESTION_REMOVAL_SMOKE=1``. The fixture rolls back.
"""

from __future__ import annotations

import json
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
from django.utils import timezone, translation

from management_system import admin_today
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Course,
    CourseOffering,
    Enrollment,
    Grade,
    Level,
    PublicationStatus,
    Question,
    Quiz,
    QuizType,
    Role,
    Submission,
    User,
)
from management_system.quiz_attempts import normalize_answers
from management_system.utils.csv_export import (
    build_quiz_detail_csv,
    export_single_submission_to_csv,
)
from management_system.utils.student_data import student_quiz_data

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def form_data(quiz, questions, *, removal_choice=None):
    data = {
        "quiz_name": quiz.name,
        "opening_date": quiz.opening_date.strftime("%Y-%m-%dT%H:%M"),
        "closing_date": quiz.closing_date.strftime("%Y-%m-%dT%H:%M"),
        "duration_minutes": str(quiz.duration_minutes),
        "status": quiz.status,
        "course_offering": str(quiz.course_offering_id),
        "quiz_type": str(quiz.quiz_type_id),
        "reminders_enabled": "on",
    }
    for index, question in enumerate(questions):
        prefix = f"questions[{index}]"
        data[f"{prefix}[id]"] = str(question.pk)
        data[f"{prefix}[name]"] = question.title
        data[f"{prefix}[type]"] = question.question_type
        data[f"{prefix}[grade]"] = str(question.grade)
        data[f"{prefix}[answer]"] = question.correct_answer or ""
        data[f"{prefix}[config]"] = json.dumps(question.get_config())
        if question.question_type == "mcq":
            data[f"{prefix}[choices]"] = question.get_choices_list()
    if removal_choice:
        data["removal_choice"] = removal_choice
    return data


def make_quiz(name, offering, quiz_type, *, total_grade):
    now = timezone.now()
    return Quiz.objects.create(
        name=name,
        course_offering=offering,
        quiz_type=quiz_type,
        status=PublicationStatus.DRAFT,
        total_grade=total_grade,
        opening_date=now - timedelta(hours=1),
        closing_date=now + timedelta(hours=2),
        duration_minutes=0,
        reminders_enabled=False,
    )


def main() -> int:
    db_name = connection.settings_dict["NAME"]
    if os.environ.get("QUESTION_REMOVAL_SMOKE") != "1" or "question_removal" not in db_name:
        print(
            "Refusing to run: set QUESTION_REMOVAL_SMOKE=1 and use a disposable "
            "database whose name contains 'question_removal'."
        )
        return 2

    with transaction.atomic():
        admin_role = Role.objects.get_or_create(role="admin")[0]
        staff_role = Role.objects.get_or_create(role="staff")[0]
        student_role = Role.objects.get_or_create(role="student")[0]
        admin = User.objects.create(
            username="removal_admin",
            role=admin_role,
            application_status="active",
        )
        staff = User.objects.create(
            username="removal_staff",
            role=staff_role,
            application_status="active",
        )
        student = User.objects.create(
            username="removal_student",
            role=student_role,
            application_status="active",
            time_zone="Africa/Cairo",
        )
        other_student = User.objects.create(
            username="removal_other_student",
            role=student_role,
            application_status="active",
            time_zone="Africa/Cairo",
        )
        year = AcademicYear.objects.create(
            name="2026/2027",
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 6, 30),
            is_active=True,
            ordering=1,
        )
        level = Level.objects.create(ordering=1, name_en="First", name_ar="First")
        scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
        course = Course.objects.create(name="Removal Course", level=level)
        offering = CourseOffering.objects.create(
            course=course,
            academic_year_level=scope,
            status=PublicationStatus.PUBLISHED,
        )
        for learner in (student, other_student):
            Enrollment.objects.create(
                student=learner,
                academic_year_level=scope,
                enrollment_type=Enrollment.Type.NORMAL,
                status=Enrollment.Status.ACTIVE,
            )
        quiz_type = QuizType.objects.get_or_create(
            code="weekly",
            defaults={"name_en": "Weekly", "name_ar": "Weekly"},
        )[0]

        quiz = make_quiz("Removal Quiz", offering, quiz_type, total_grade=20)
        q1 = Question.objects.create(
            quiz=quiz,
            title="Question one",
            correct_answer="A",
            question_type="mcq",
            choices=json.dumps(["A", "B"]),
            grade=5,
            auto_grade=True,
        )
        q2 = Question.objects.create(
            quiz=quiz,
            title="Question two old",
            correct_answer=None,
            question_type="written",
            choices=json.dumps([]),
            grade=10,
            auto_grade=False,
        )
        q3 = Question.objects.create(
            quiz=quiz,
            title="Question three",
            correct_answer="C",
            question_type="mcq",
            choices=json.dumps(["C", "D"]),
            grade=5,
            auto_grade=True,
        )
        grade = Grade.objects.create(user=student, quiz=quiz, total_grade=17)
        Submission.objects.create(
            user=student, question=q1, submitted_answer="A", grade=5, is_graded=True,
        )
        Submission.objects.create(
            user=student, question=q2, submitted_answer="Essay text old",
            grade=7, is_graded=True,
        )
        Submission.objects.create(
            user=student, question=q3, submitted_answer="C", grade=5, is_graded=True,
        )

        client = Client()
        client.force_login(admin)

        with translation.override("en"):
            update_url = reverse("quiz-update", args=[quiz.pk])
            response = client.post(
                update_url,
                form_data(quiz, [q1, q3]),
                follow=True,
            )
        html = response.content.decode()
        q2.refresh_from_db()
        check("Removal asks before saving", q2.removed_at is None)
        check("Removal still keeps the question row", Question.objects.filter(pk=q2.pk).exists())
        check(
            "Confirmation lists the old question and answer",
            "Question two old" in html
            and "These questions are no longer in the form" in html
            and 'name="removal_choice"' in html,
        )
        check(
            "Confirmation offers preserve and does not write submissions",
            Submission.objects.filter(question=q2).count() == 1,
        )

        client.force_login(admin)
        with translation.override("en"):
            response = client.post(
                update_url,
                form_data(quiz, [q1, q3], removal_choice="preserve"),
            )
        q2.refresh_from_db()
        quiz.refresh_from_db()
        grade.refresh_from_db()
        check("Preserve saves the quiz", response.status_code == 302)
        check("Preserve archives the question", q2.removed_at is not None)
        check(
            "Preserve keeps the submitted answer",
            Submission.objects.filter(question=q2, submitted_answer="Essay text old").exists(),
        )
        check("Quiz maximum excludes the removed question", quiz.total_grade == 10)
        check("Student total excludes the removed question", grade.total_grade == 10)
        check(
            "Active questions exclude the archived question",
            list(
                Question.objects.filter(quiz=quiz, removed_at__isnull=True)
                .order_by("pk")
                .values_list("pk", flat=True)
            ) == [q1.pk, q3.pk],
        )
        check(
            "Answer normalization drops the archived question",
            str(q2.pk) not in normalize_answers(quiz, {str(q1.pk): "A", str(q2.pk): "Essay text old"}),
        )

        # The editor keeps a read-only list of the archived question.
        with translation.override("en"):
            editor = client.get(update_url)
        editor_html = editor.content.decode()
        check(
            "Editor lists the removed question",
            "Removed questions" in editor_html and "Question two old" in editor_html,
        )

        # A graded student still sees the old question and answer.
        quiz.status = PublicationStatus.PUBLISHED
        quiz.save()
        client.force_login(student)
        with translation.override("en"):
            review = client.get(reverse("quiz-details", args=[offering.pk, quiz.pk]))
        review_html = review.content.decode()
        check(
            "Student result keeps the old question and answer",
            review.status_code == 200
            and "Question two old" in review_html
            and "Essay text old" in review_html,
        )
        check(
            "Student result marks it removed and not counted",
            "Removed from quiz - not counted" in review_html,
        )

        # Management review keeps the old question but cannot grade it.
        client.force_login(admin)
        with translation.override("en"):
            submission_page = client.get(
                reverse("submission-user", args=[quiz.pk, student.pk])
            )
        submission_html = submission_page.content.decode()
        check(
            "Management submission shows the old question and answer",
            "Question two old" in submission_html and "Essay text old" in submission_html,
        )
        check(
            "Management submission cannot grade the removed question",
            'name="questions[1][manual_grade]"' not in submission_html,
        )

        # Saved-answer queue no longer asks for grading on an archived question.
        before_count = admin_today._ungraded_queue()["count"]
        pending = Submission.objects.create(
            user=other_student,
            question=q2,
            submitted_answer="Pending old answer",
            is_graded=False,
        )
        after_count = admin_today._ungraded_queue()["count"]
        check("Ungraded queue ignores the archived question", before_count == after_count)
        pending.delete()

        # The exam payload and server normalization exclude the archived question.
        payload = student_quiz_data(other_student, offering.pk, quiz.pk, "en")
        check(
            "Exam payload excludes the archived question",
            payload is not None
            and all(row.get("title") != "Question two old" for row in payload["questions"]),
        )
        graded_payload = student_quiz_data(student, offering.pk, quiz.pk, "en")
        removed_rows = [
            row for row in graded_payload["questions"] if row.get("title") == "Question two old"
        ]
        check(
            "Graded payload keeps the archived question with its answer",
            len(removed_rows) == 1
            and removed_rows[0]["removed"] is True
            and removed_rows[0]["submitted_answer"] == "Essay text old",
        )

        # Exports include the old question and mark it.
        with translation.override("en"):
            full_csv = build_quiz_detail_csv(quiz).read().decode("utf-8")
            single_csv = export_single_submission_to_csv(grade.pk).content.decode("utf-8")
        check(
            "Full quiz CSV keeps and marks the removed question",
            "Question two old" in full_csv
            and "Essay text old" in full_csv
            and "Removed" in full_csv,
        )
        check(
            "Single submission CSV keeps and marks the removed question",
            "Question two old" in single_csv
            and "Essay text old" in single_csv
            and "Removed" in single_csv,
        )

        # Permanent deletion removes the saved answers too.
        quiz_two = make_quiz("Removal Quiz Two", offering, quiz_type, total_grade=10)
        q4 = Question.objects.create(
            quiz=quiz_two,
            title="Question four",
            correct_answer="E",
            question_type="mcq",
            choices=json.dumps(["E", "F"]),
            grade=5,
            auto_grade=True,
        )
        q5 = Question.objects.create(
            quiz=quiz_two,
            title="Question five",
            correct_answer="G",
            question_type="mcq",
            choices=json.dumps(["G", "H"]),
            grade=5,
            auto_grade=True,
        )
        grade_two = Grade.objects.create(user=student, quiz=quiz_two, total_grade=5)
        Submission.objects.create(
            user=student, question=q4, submitted_answer="E", grade=5, is_graded=True,
        )
        Submission.objects.create(
            user=student, question=q5, submitted_answer="G", grade=0, is_graded=True,
        )
        client.force_login(admin)
        with translation.override("en"):
            response = client.post(
                reverse("quiz-update", args=[quiz_two.pk]),
                form_data(quiz_two, [q5], removal_choice="delete"),
            )
        quiz_two.refresh_from_db()
        grade_two.refresh_from_db()
        check("Permanent delete saves the quiz", response.status_code == 302)
        check("Permanent delete removes the question", not Question.objects.filter(pk=q4.pk).exists())
        check(
            "Permanent delete removes its saved answers",
            not Submission.objects.filter(question_id=q4.pk).exists(),
        )
        check(
            "Permanent delete keeps the remaining question and total",
            Question.objects.filter(pk=q5.pk).exists() and quiz_two.total_grade == 5,
        )
        check("Permanent delete recalculates the student total", grade_two.total_grade == 0)

        # Removing every question must not miss the total field.
        quiz_three = make_quiz("Removal Quiz Three", offering, quiz_type, total_grade=5)
        q6 = Question.objects.create(
            quiz=quiz_three,
            title="Question six",
            correct_answer="I",
            question_type="mcq",
            choices=json.dumps(["I", "J"]),
            grade=5,
            auto_grade=True,
        )
        grade_three = Grade.objects.create(user=student, quiz=quiz_three, total_grade=5)
        Submission.objects.create(
            user=student, question=q6, submitted_answer="I", grade=5, is_graded=True,
        )
        client.force_login(admin)
        with translation.override("en"):
            response = client.post(
                reverse("quiz-update", args=[quiz_three.pk]),
                form_data(quiz_three, [], removal_choice="preserve"),
            )
        quiz_three.refresh_from_db()
        grade_three.refresh_from_db()
        q6.refresh_from_db()
        check(
            "Removing every question archives it and zeroes the total",
            response.status_code == 302
            and q6.removed_at is not None
            and quiz_three.total_grade == 0
            and grade_three.total_grade == 0,
        )

        # Staff cannot change a quiz that already has submissions.
        quiz.status = PublicationStatus.DRAFT
        quiz.save()
        client.force_login(staff)
        with translation.override("en"):
            response = client.post(
                reverse("quiz-update", args=[quiz.pk]),
                form_data(quiz, [q1, q3], removal_choice="preserve"),
            )
        check("Staff cannot edit a quiz with submissions", response.status_code == 403)

        # Legacy orphan submissions are inert instead of crashing.
        orphan = Submission.objects.create(
            user=student,
            question=None,
            submitted_answer="Legacy answer",
            grade=2,
            is_graded=True,
        )
        serialized = orphan.serialize()
        orphan.assign_grade()
        check(
            "Legacy orphan submissions are inert",
            serialized["removed"] is True and orphan.is_graded is False and orphan.grade == 0,
        )
        orphan.delete()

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
