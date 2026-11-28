"""Batch 1 acceptance smoke: health gate, account lifecycle, progress ordering.

Run against a disposable PostgreSQL database with the full migration chain.
It is a smoke tool, not an application test module.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext, setup_test_environment
from django.urls import reverse

setup_test_environment()

from management_system.account_deletion import account_has_history
from management_system.admin_tables import create_selection_token
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Course,
    CourseOffering,
    LectureProgress,
    Lesson,
    Level,
    PublicationStatus,
    Role,
    User,
)

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


# Repeated runs reuse the same disposable database; clear only this fixture.
User.objects.filter(username__startswith="b1_").delete()
User.objects.filter(username__startswith="perf_b1_").delete()
LectureProgress.objects.filter(lesson__name="B1 Lesson").delete()
Lesson.objects.filter(name="B1 Lesson").delete()
CourseOffering.objects.filter(course__name="B1 Course").delete()
Course.objects.filter(name="B1 Course").delete()
AcademicYearLevel.objects.filter(level__ordering=901).delete()
AcademicYear.objects.filter(name="B1-2026").delete()
Level.objects.filter(ordering=901).delete()


def make_user(username, role_code, superuser=False):
    role = Role.objects.get(role=role_code)
    if superuser:
        user = User.objects.create_superuser(
            username=username, email=f"{username}@example.test", password="Batch1Pass!234"
        )
    else:
        user = User.objects.create_user(
            username=username, email=f"{username}@example.test", password="Batch1Pass!234"
        )
    user.role = role
    user.application_status = "active"
    user.save(update_fields=["role", "application_status"])
    return user


admin = make_user("b1_admin", "admin")
superuser = make_user("b1_super", "admin", superuser=True)
staff = make_user("b1_staff", "staff")

year = AcademicYear.objects.create(
    name="B1-2026", starts_on="2026-09-01", ends_on="2027-06-30",
    is_active=True, ordering=901,
)
level = Level.objects.create(ordering=901, name_en="B1 Level", name_ar="مستوى")
scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
course = Course.objects.create(name="B1 Course", level=level)
offering = CourseOffering.objects.create(
    course=course, academic_year_level=scope, status=PublicationStatus.PUBLISHED
)
lesson = Lesson.objects.create(
    name="B1 Lesson", links="[]", course_offering=offering,
    status=PublicationStatus.PUBLISHED,
)

student_hist = make_user("b1_student_hist", "student")
progress = LectureProgress.objects.create(student=student_hist, lesson=lesson, part_id="p1")
student_empty = make_user("b1_student_empty", "student")
student_bulk_a = make_user("b1_bulk_a", "student")
LectureProgress.objects.create(student=student_bulk_a, lesson=lesson, part_id="p2")
student_bulk_b = make_user("b1_bulk_b", "student")
student_app = make_user("b1_app_hist", "student")
LectureProgress.objects.create(student=student_app, lesson=lesson, part_id="p3")
student_erase = make_user("b1_erase", "student")

client = Client()

# 1. Health endpoint (RUN-02, RUN-03). Unprefixed, database and cache checked.
response = client.get("/healthz/")
check("healthz 200", response.status_code == 200, response.status_code)
check("healthz body", response.json() == {"status": "ok"}, response.content[:80])
check("healthz no-store", response["Cache-Control"] == "no-store", response["Cache-Control"])

# 2. Single delete deactivates an account that owns history (DATA-01).
client.force_login(admin)
response = client.delete(reverse("user-delete", args=[student_hist.pk]))
student_hist.refresh_from_db()
check("DeleteUser deactivates history account", response.status_code == 200 and not student_hist.is_active)
check("history row survives deactivation", LectureProgress.objects.filter(pk=progress.pk).exists())
response = client.delete(reverse("user-delete", args=[student_empty.pk]))
student_empty.refresh_from_db()
check(
    "app-level delete also deactivates a never-used account",
    response.status_code == 200 and not student_empty.is_active,
)
self_delete = client.delete(reverse("user-delete", args=[admin.pk]))
check("self deactivation refused", self_delete.status_code == 400)

# 3. Bulk delete deactivates every selected account and keeps history (DATA-01).
scope_payload = {
    "search": "", "role": "", "role_value": "", "application_status": "",
    "study_mode": "", "account": "",
}
token = create_selection_token(view="user", scope=scope_payload, actor_id=admin.pk)
response = client.delete(
    reverse("bulk-delete-users"),
    data=json.dumps({
        "select_all": False,
        "ids": [student_bulk_a.pk, student_bulk_b.pk],
        "selection_token": token,
    }),
    content_type="application/json",
)
payload = response.json()
student_bulk_a.refresh_from_db()
student_bulk_b.refresh_from_db()
check("bulk delete reports deactivation", response.status_code == 200 and payload["deactivated"] == 2, payload)
check("bulk deactivation keeps accounts", not student_bulk_a.is_active and not student_bulk_b.is_active)
check("bulk deactivation keeps history", account_has_history(student_bulk_a.pk))

# 4. Application delete deactivates instead of cascading (DATA-01).
response = client.post(reverse("application-delete", args=[student_app.pk]))
student_app.refresh_from_db()
check("application delete deactivates history account", response.status_code == 302 and not student_app.is_active)
check("application delete kept history", account_has_history(student_app.pk))
student_applicant = make_user("b1_applicant", "student")
response = client.post(reverse("application-delete", args=[student_applicant.pk]))
check(
    "application delete still removes a pending applicant",
    response.status_code == 302 and not User.objects.filter(pk=student_applicant.pk).exists(),
)

# 5. Archive and superuser erase (DATA-01 escape hatch).
client.force_login(admin)
forbidden = client.get(reverse("student-archive", args=[student_erase.pk]))
check("archive is superuser-only", forbidden.status_code == 403, forbidden.status_code)
client.force_login(superuser)
archive = client.get(reverse("student-archive", args=[student_erase.pk]))
check("archive downloads JSON", archive.status_code == 200 and b'"account"' in archive.content)
wrong = client.post(reverse("student-erase", args=[student_erase.pk]), {"confirm_username": "wrong"})
check("erase refuses a wrong username", wrong.status_code == 302 and User.objects.filter(pk=student_erase.pk).exists())
right = client.post(
    reverse("student-erase", args=[student_erase.pk]),
    {"confirm_username": student_erase.username},
)
check("erase needs and accepts the typed username", right.status_code == 302 and not User.objects.filter(pk=student_erase.pk).exists())

# The erase card is a superuser-only surface on the profile page.
client.force_login(admin)
page = client.get(reverse("user-profile", args=[student_hist.pk]))
check(
    "admin does not see the erase card",
    page.status_code == 200 and reverse("student-archive", args=[student_hist.pk]) not in page.content.decode(),
)
client.force_login(superuser)
page = client.get(reverse("user-profile", args=[student_hist.pk]))
page_html = page.content.decode()
check(
    "superuser sees archive and erase controls",
    page.status_code == 200
    and reverse("student-archive", args=[student_hist.pk]) in page_html
    and reverse("student-erase", args=[student_hist.pk]) in page_html,
)

# 6. Progress dashboard bounds raw rows to a narrowed view (PERF-01).
client.force_login(admin)
with CaptureQueriesContext(connection) as captured:
    response = client.get(reverse("progress-dashboard"), {"academic_year_level": scope.pk})
summary = response.context["progress_summary"]
listed_sql = [
    query["sql"] for query in captured.captured_queries
    if "lectureprogress" in query["sql"].lower() and "order by" in query["sql"].lower()
]
check("progress dashboard renders totals", response.status_code == 200, response.status_code)
check(
    "level view reports totals without listing rows",
    summary and summary["records"] == LectureProgress.objects.filter(
        lesson__course_offering__academic_year_level=scope
    ).count(),
    summary,
)
check("level view runs no row sort", not listed_sql, listed_sql[:1])
with CaptureQueriesContext(connection) as captured:
    response = client.get(
        reverse("progress-dashboard"),
        {"academic_year_level": scope.pk, "lesson": lesson.pk},
    )
progress_sql = [
    query["sql"] for query in captured.captured_queries
    if "lectureprogress" in query["sql"].lower() and "order by" in query["sql"].lower()
]
check("lesson view lists rows", response.status_code == 200 and response.context["progress_summary"] is None)
check(
    "lesson rows ordered by fact keys",
    bool(progress_sql)
    and "student_id" in progress_sql[0]
    and "lesson_id" in progress_sql[0]
    and "part_id" in progress_sql[0],
    progress_sql[0][-160:] if progress_sql else "no progress query captured",
)

# 7. Security settings (RUN-08, RUN-09).
from django.conf import settings as dj_settings
check(
    "cache backend degrades instead of raising",
    dj_settings.CACHES["default"]["BACKEND"] == "management_system.cache.SafeRedisCache",
    dj_settings.CACHES["default"]["BACKEND"],
)
check(
    "broker visibility above media timeout",
    dj_settings.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"]
    > dj_settings.MEDIA_JOB_TIMEOUT_SECONDS,
    dj_settings.CELERY_BROKER_TRANSPORT_OPTIONS,
)

# 8. Authentication limiters fail closed when the cache is unreachable.
from unittest import mock
from django.contrib import admin as django_admin
from management_system import mobile_auth, mobile_otp
from management_system.admin import UserAdmin
from management_system.cache import cache_available

check("cache probe reachable", cache_available() is True)
with mock.patch.object(mobile_auth, "cache_available", return_value=False):
    check(
        "mobile login limit fails closed",
        mobile_auth.mobile_login_rate_limited("someone", "127.0.0.1") is True,
    )
    check(
        "biometric limit fails closed",
        mobile_auth.mobile_biometric_rate_limited("install", "127.0.0.1") is True,
    )
otp_failed_closed = False
with mock.patch.object(mobile_otp, "cache_available", return_value=False):
    try:
        mobile_otp._check_rate_limit("ip", "127.0.0.1", 5)
    except mobile_otp.MobileOtpError as exc:
        otp_failed_closed = exc.status == 503
check("OTP limit fails closed", otp_failed_closed)

# 9. Archive/erase are login-protected; erase cleans storage and is the only
# hard-delete door.
anonymous = Client()
check(
    "anonymous archive redirects to login",
    anonymous.get(reverse("student-archive", args=[student_hist.pk])).status_code == 302,
)
user_admin = UserAdmin(User, django_admin.site)
check(
    "Django admin user delete disabled",
    user_admin.has_delete_permission(superuser) is False,
)
erase_storage = make_user("b1_erase_storage", "student")
erase_storage.identity_front_key = "applications/b1-erase/front.png"
erase_storage.save(update_fields=["identity_front_key"])
LectureProgress.objects.create(student=erase_storage, lesson=lesson, part_id="p4")
client.force_login(superuser)
client.get(reverse("student-archive", args=[erase_storage.pk]))
with mock.patch("management_system.views._delete_user_storage") as cleanup:
    response = client.post(
        reverse("student-erase", args=[erase_storage.pk]),
        {"confirm_username": erase_storage.username},
    )
check(
    "erase removes stored documents after commit",
    response.status_code == 302
    and cleanup.called
    and any(call.args[0] for call in cleanup.call_args_list),
    cleanup.call_args,
)
second = client.delete(reverse("user-delete", args=[student_empty.pk]))
check(
    "inactive account still refreshes the row",
    second.status_code == 200 and second["HX-Refresh"] == "true",
)

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")

# Leave the shared disposable database without an active-year fixture.
User.objects.filter(username__startswith="b1_").delete()
User.objects.filter(username__startswith="perf_b1_").delete()
LectureProgress.objects.filter(lesson__name="B1 Lesson").delete()
Lesson.objects.filter(name="B1 Lesson").delete()
CourseOffering.objects.filter(course__name="B1 Course").delete()
Course.objects.filter(name="B1 Course").delete()
AcademicYearLevel.objects.filter(level__ordering=901).delete()
AcademicYear.objects.filter(name="B1-2026").delete()
Level.objects.filter(ordering=901).delete()

raise SystemExit(0 if passed == len(results) else 1)
