"""Batch 11 smoke: maintainability consolidation (MAINT-01..16)."""
import json
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation

from management_system.academic_access import (
    offering_access_annotations,
    offering_access_kind,
)
from management_system.calendar_grid import weekday_header_labels
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Course,
    CourseOffering,
    Enrollment,
    Grade,
    Lesson,
    Level,
    PublicationStatus,
    Question,
    Quiz,
    Role,
    Submission,
    User,
)
from management_system.utils.student_data import (
    student_courses_data,
    student_lesson_data,
)
from management_system.utils.helpers import (
    iter_lesson_links,
    parse_lesson_links,
    safe_download_filename,
)

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


repo = Path(__file__).resolve().parents[2]


def source(path):
    return (repo / path).read_text(encoding="utf-8")


class Rollback(Exception):
    pass


helpers = source("management_system/utils/helpers.py")
views = source("management_system/views.py")
lesson_view = source("management_system/student_experience/lesson.py")
notifications = source("management_system/student_notifications.py")
access = source("management_system/academic_access.py")
learning = source("management_system/student_experience/learning.py")
student_data = source("management_system/utils/student_data.py")
quiz_grading = source("management_system/quiz_grading.py")
media_processing = source("management_system/media_processing.py")
context_processors = source("management_system/context_processors.py")
calendar_grid = source("management_system/calendar_grid.py")
student_calendar = source("management_system/student_experience/calendar.py")
urls = source("management_system/urls.py")
job_monitor = source("management_system/job_monitor.py")
csv_export = source("management_system/utils/csv_export.py")
pwa_views = source("management_system/pwa_views.py")
student_quiz = source("management_system/student_experience/quiz.py")

check(
    "MAINT-01 one lesson-links parser serves the display paths",
    "def parse_lesson_links(raw) -> list[dict]:" in helpers
    and "parse_lesson_links(lesson.links)" in views
    and "def _parse_links" not in source("management_system/utils/student_data.py")
    and "def _parse_links" not in source("management_system/content_qa.py")
    and "json.loads(lesson.links)" not in source("management_system/utils/hls_parser.py"),
)
check(
    "MAINT-02 one channel-cancellation helper covers Web Push",
    "def _cancel_pending_deliveries(*, scope, reason, log_event, log_context) -> int:" in notifications
    and notifications.count("_cancel_pending_deliveries(") == 3
    and "WebPushDelivery.objects.filter(" in notifications
    and "cancel_future_lesson_publication_events" in notifications
    and "cancel_future_quiz_opening_events" in notifications,
)
check(
    "MAINT-03 one access-kind vocabulary serves both shells",
    "def offering_access_kind(offering, *, management_preview: bool = False) -> str:" in access
    and "offering_access_kind(offering)" in learning
    and "access_kind = offering_access_kind(\n            first, management_preview=management_preview" in views
    and "offering_access_kind(" in student_data
    and "def _access_kind" not in student_data
    and 'section.access_kind == \'exceptional\' or section.access_kind == \'targeted\'' in source("management_system/templates/course_view.html"),
)
check(
    "MAINT-05 no username lookup of the request user remains",
    "User.objects.get(username=request.user)" not in views
    and "User.objects.get(username=request.user)" not in source("management_system/utils/helpers.py")
    and "User.objects.get(username=request.user)" not in source("management_system/utils/decorators.py"),
)
check(
    "MAINT-07 the grading total has one owner",
    "def regrade_submission(" in quiz_grading
    and "regrade_submission(grade, corrections)" in views
    and '.aggregate(total=Sum("grade"))["total"]' not in views,
)
check(
    "MAINT-08 one media-job visibility predicate",
    "def media_jobs_visible_to(user, queryset=None):" in media_processing
    and "media_jobs_visible_to(" in views
    and 'getattr(getattr(request.user, "role", None), "role", None) != "admin"' not in views,
)
check(
    "MAINT-09 the dashboard docstring is live and the gate is gone",
    'def render_dashboard(request, obj, view, context, parameters=None):\n    """' in helpers
    and "check_role_permission" not in helpers
    and "actor_id=request.user.pk" in helpers,
)
check(
    "MAINT-09 the superseded role helper is gone",
    "check_role_permission" not in source("management_system/utils/decorators.py")
    and "check_role_permission" not in helpers,
)
check(
    "MAINT-10 context processors log their fallbacks",
    'extra={"event": "graduation_gallery_visibility_failed"}' in context_processors
    and 'extra={"event": "student_banners_query_failed"}' in context_processors,
)
check(
    "MAINT-11 one weekday-header builder feeds both calendars",
    "def weekday_header_labels(firstweekday: int = 0) -> list[str]:" in calendar_grid
    and "weekday_header_labels()" in views
    and "weekday_header_labels(6)" in student_calendar
    and "date(2000, 1," not in views
    and "date(2000, 1," not in student_calendar,
)
check(
    "MAINT-12 urls.py imports the views it routes explicitly",
    "from management_system.views import *" not in urls
    and "from management_system.views import (" in urls
    and "ProfileDetail," in urls
    and "view_lesson_details," in urls,
)
check(
    "MAINT-14 one progress-percent rule",
    "def progress_percent(processed, total, status) -> int:" in job_monitor
    and job_monitor.count("progress_percent(processed, total") == 4
    and job_monitor.count("min(100, round(processed * 100 / total))") == 1,
)
check(
    "MAINT-15 one download filename sanitizer",
    "def safe_download_filename(value, fallback: str = \"download\") -> str:" in helpers
    and "def _safe_filename" not in csv_export
    and "def _safe_filename" not in pwa_views
    and "safe_download_filename(" in csv_export
    and "safe_download_filename(" in pwa_views
    and "safe_download_filename(" in views
    and "safe_download_filename(" in source("management_system/evaluation_export.py"),
)
check(
    "MAINT-16 the student quiz window uses the canonical date format",
    "return format_human_datetime(value, user) if value else \"\"" in student_quiz
    and 'formats.date_format(localized, "l, j F Y, H:i")' not in student_quiz,
)

# --- runtime checks (rolled back) ---------------------------------------
for sample, expected in (
    ("", 0),
    (None, 0),
    ("not json", 0),
    ('{"a": 1}', 0),
    ('[{"id": "x"}, "bad", 3, {"id": "y"}]', 2),
):
    parsed = parse_lesson_links(sample)
    check(f"MAINT-01 parser handles {sample!r}", len(parsed) == expected, parsed)

check(
    "MAINT-01 media indexes keep the raw lesson-links position",
    list(iter_lesson_links('["junk", {"id": "x"}, {"id": "y"}]'))
    == [(1, {"id": "x"}), (2, {"id": "y"})],
)
check(
    "MAINT-01/15 the QA and export callers use the shared rules",
    "raw_links = parse_json_value(lesson.links, default=[])" in source("management_system/content_qa.py")
    and 'safe_download_filename(grade.user.username, "student")' in source("management_system/utils/csv_export.py")
    and 'management_preview=user_has_management_role(user)' in student_data,
)

with translation.override("en"):
    check(
        "MAINT-11 Monday-first header starts on Monday",
        weekday_header_labels(0)[0] == "Mon" and weekday_header_labels(0)[6] == "Sun",
        weekday_header_labels(0),
    )
    check(
        "MAINT-11 Sunday-first header starts on Sunday",
        weekday_header_labels(6)[0] == "Sun" and weekday_header_labels(6)[1] == "Mon",
        weekday_header_labels(6),
    )

check(
    "MAINT-15 filenames are ASCII and header-safe",
    safe_download_filename("Quiz 1/2", "quiz") == "Quiz_1_2"
    and safe_download_filename("مادة 1", "quiz") == "1"
    and safe_download_filename("", "report") == "report"
    and len(safe_download_filename("a" * 400, "x")) == 120,
    safe_download_filename("Quiz 1/2", "quiz"),
)

try:
    with transaction.atomic():
        year = AcademicYear.objects.create(
            name="B11-2026", starts_on=date(2026, 9, 1), ends_on=date(2027, 6, 30),
            is_active=True, ordering=985,
        )
        level = Level.objects.create(ordering=985, name_en="B11 Level", name_ar="")
        scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
        course = Course.objects.create(name="B11 Course", level=level)
        offering = CourseOffering.objects.create(
            course=course, academic_year_level=scope, status=PublicationStatus.PUBLISHED,
        )
        role = Role.objects.get(role="student")
        student = User.objects.create_user(
            username="b11_student", email="b11@example.test", password="TempPass!234",
        )
        student.role = role
        student.application_status = "active"
        student.save(update_fields=["role", "application_status"])
        enrollment = Enrollment.objects.create(
            student=student, academic_year_level=scope, course_offering=None,
            enrollment_type=Enrollment.Type.NORMAL, status=Enrollment.Status.ACTIVE,
        )
        annotated = CourseOffering.objects.filter(pk=offering.pk).annotate(
            **offering_access_annotations(student)
        ).get()
        check(
            "MAINT-03 an active normal enrollment is current",
            offering_access_kind(annotated) == "current",
            offering_access_kind(annotated),
        )
        enrollment.status = Enrollment.Status.COMPLETED
        enrollment.save(update_fields=["status"])
        annotated = CourseOffering.objects.filter(pk=offering.pk).annotate(
            **offering_access_annotations(student)
        ).get()
        check(
            "MAINT-03 a completed active-year enrollment is historical in both shells",
            offering_access_kind(annotated) == "historical",
            offering_access_kind(annotated),
        )
        Enrollment.objects.filter(pk=enrollment.pk).delete()
        Enrollment.objects.create(
            student=student, academic_year_level=scope, course_offering=offering,
            enrollment_type=Enrollment.Type.REPEAT, status=Enrollment.Status.ACTIVE,
        )
        annotated = CourseOffering.objects.filter(pk=offering.pk).annotate(
            **offering_access_annotations(student)
        ).get()
        check(
            "MAINT-03 targeted-only access is targeted",
            offering_access_kind(annotated) == "targeted",
            offering_access_kind(annotated),
        )
        Enrollment.objects.filter(student=student).delete()
        Enrollment.objects.create(
            student=student, academic_year_level=scope, course_offering=None,
            enrollment_type=Enrollment.Type.NORMAL, status=Enrollment.Status.COMPLETED,
        )
        from django.test import Client

        client = Client()
        client.force_login(student)
        page = client.get("/en/courses/")
        check(
            "MAINT-03 the legacy courses page renders the canonical label",
            page.status_code == 200 and b"Historical" in page.content,
            page.status_code,
        )

        now = timezone.now()
        quiz = Quiz.objects.create(
            name="B11S Quiz", course_offering=offering,
            status=PublicationStatus.PUBLISHED, total_grade=20,
            opening_date=now - timezone.timedelta(hours=1),
            closing_date=now + timezone.timedelta(hours=2),
            duration_minutes=0, reminders_enabled=False,
        )
        q1 = Question.objects.create(
            quiz=quiz, title="Q1", correct_answer="A", question_type="mcq",
            choices=json.dumps(["A", "B"]), grade=10, auto_grade=True,
        )
        q2 = Question.objects.create(
            quiz=quiz, title="Q2", correct_answer=None, question_type="written",
            choices=json.dumps([]), grade=10, auto_grade=False,
        )
        grade = Grade.objects.create(user=student, quiz=quiz, total_grade=15)
        submission_one = Submission.objects.create(
            user=student, question=q1, submitted_answer="A", grade=10, is_graded=True,
        )
        submission_two = Submission.objects.create(
            user=student, question=q2, submitted_answer="Text", grade=5, is_graded=True,
        )
        admin_role = Role.objects.get(role="admin")
        admin = User.objects.create_user(
            username="b11s_admin", email="b11s_admin@example.test", password="TempPass!234",
        )
        admin.role = admin_role
        admin.application_status = "active"
        admin.save(update_fields=["role", "application_status"])
        admin_client = Client()
        admin_client.force_login(admin)
        response = admin_client.post(
            reverse("submission-user", args=[quiz.pk, student.pk]),
            {
                "questions[0][id]": str(q1.pk),
                "questions[0][manual_grade]": "4",
                "questions[1][id]": str(q2.pk),
                "questions[1][manual_grade]": "9",
            },
        )
        grade.refresh_from_db()
        submission_one.refresh_from_db()
        submission_two.refresh_from_db()
        check(
            "MAINT-07 manual corrections recompute the canonical total",
            response.status_code == 302
            and grade.total_grade == 13
            and submission_one.grade == 4
            and submission_two.grade == 9,
            (response.status_code, grade.total_grade, submission_one.grade, submission_two.grade),
        )
        response = admin_client.post(
            reverse("submission-user", args=[quiz.pk, student.pk]),
            {
                "questions[0][id]": str(q1.pk),
                "questions[0][manual_grade]": "99",
            },
        )
        grade.refresh_from_db()
        check(
            "MAINT-07 an out-of-range correction writes nothing",
            response.status_code == 302 and grade.total_grade == 13 and submission_one.grade == 4,
            (grade.total_grade, submission_one.grade),
        )

        first = Lesson.objects.create(
            name="B11 Lesson",
            course_offering=offering,
            status=PublicationStatus.PUBLISHED,
            links=json.dumps(
                ["junk", {"file_type": "video", "id": "media-key", "part_id": "p1"}]
            ),
        )
        lesson_payload = student_lesson_data(student, offering.pk, first.pk)
        check(
            "MAINT-01 the mobile media index matches the raw links position",
            lesson_payload
            and lesson_payload["media"][0]["index"] == 1,
            lesson_payload["media"] if lesson_payload else None,
        )
        student_client = Client()
        student_client.force_login(student)
        lesson_page = student_client.get(
            reverse("lesson-details", args=[offering.pk, first.pk])
        )
        check(
            "MAINT-01 the web lesson page keeps the raw media index",
            lesson_page.status_code == 200
            and reverse("start-viewing-session", args=[offering.pk, first.pk, 1]).encode()
            in lesson_page.content,
            lesson_page.status_code,
        )
        course_page, course_items = student_courses_data(admin, "en")
        check(
            "MAINT-03 a management mobile payload reports management access",
            any(item["access_kind"] == "management" for item in course_items),
            [item["access_kind"] for item in course_items],
        )
        raise Rollback()
except Rollback:
    pass

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)
