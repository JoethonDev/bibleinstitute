"""Batch 8 smoke: one canonical admin gate (MAINT-04)."""
import os
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()


from django.db import transaction
from django.test import Client
from django.urls import reverse

from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Announcement,
    Course,
    CourseOffering,
    Enrollment,
    Level,
    PublicationStatus,
    Role,
    User,
)
from management_system import academic_copy, academic_enrollment, academic_formula
from management_system import announcements, media_processing, notification_withdrawal
from management_system.telegram import broadcasts, support

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


def user(role, *, active=True):
    return SimpleNamespace(
        is_authenticated=True,
        is_active=active,
        pk=7,
        role=SimpleNamespace(role=role),
    )


admin = user("admin")
inactive_admin = user("admin", active=False)
superuser = user("admin")
superuser.is_superuser = True
staff = user("staff")
moderator = user("moderator")
student = user("student")

def allowed(func, actor):
    try:
        func(actor)
        return True
    except Exception:
        return False


announcement_gates = (
    ("announcement", announcements._require_admin),
    ("broadcast", broadcasts._require_admin),
    ("support", support._require_admin),
    ("withdrawal", notification_withdrawal._require_admin),
)
admin_gates = (
    ("formula", academic_formula._require_admin),
    ("enrollment", academic_enrollment._require_admin),
    ("copy", academic_copy._require_admin),
)

check(
    "the active admin passes every module gate",
    all(allowed(func, admin) for _name, func in announcement_gates + admin_gates),
)
check(
    "an inactive admin is refused by every module gate",
    all(
        not allowed(func, inactive_admin)
        for _name, func in announcement_gates + admin_gates
    ),
)
check(
    "staff manage announcements but are refused academic admin gates",
    all(allowed(func, staff) for _name, func in announcement_gates)
    and all(not allowed(func, staff) for _name, func in admin_gates),
)
check(
    "students are refused by every module gate",
    all(
        not allowed(func, student)
        for _name, func in announcement_gates + admin_gates
    ),
)

from management_system.utils import decorators

matrix = (
    # (function, admin, staff, moderator, superuser)
    ("can_view_today", True, True, False, True),
    ("can_view_students", True, True, False, True),
    ("can_manage_users", True, False, False, True),
    ("can_manage_applications", True, True, False, True),
    ("can_view_academic_setup", True, True, True, True),
    ("can_manage_academic_setup", True, False, False, True),
    ("can_view_content", True, True, True, True),
    ("can_manage_content", True, True, False, True),
    ("can_delete_content", True, False, False, True),
    ("can_grade", True, False, False, True),
    ("can_scan_attendance", True, True, True, True),
    ("can_correct_attendance", True, True, False, True),
    ("can_view_calendar", True, True, True, True),
    ("can_view_reports", True, False, False, True),
    ("can_manage_media", False, False, False, True),
    ("can_manage_announcements", True, True, False, True),
    ("can_view_jobs", False, False, False, True),
    ("can_manage_releases", False, False, False, True),
)
for name, admin_expected, staff_expected, moderator_expected, superuser_expected in matrix:
    check(
        f"role matrix: {name}",
        bool(getattr(decorators, name)(admin)) == admin_expected
        and bool(getattr(decorators, name)(staff)) == staff_expected
        and bool(getattr(decorators, name)(moderator)) == moderator_expected
        and bool(getattr(decorators, name)(superuser)) == superuser_expected,
        (
            getattr(decorators, name)(admin),
            getattr(decorators, name)(staff),
            getattr(decorators, name)(moderator),
            getattr(decorators, name)(superuser),
        ),
    )

job = SimpleNamespace(created_by_id=99)
check(
    "media job visibility uses the active-admin predicate",
    media_processing.job_is_visible_to(admin, job)
    and not media_processing.job_is_visible_to(inactive_admin, job)
    and media_processing.job_is_visible_to(staff, SimpleNamespace(created_by_id=staff.pk)),
)

repo = Path(__file__).resolve().parents[2]
sources = {
    path: (repo / path).read_text(encoding="utf-8")
    for path in (
        "management_system/views.py",
        "management_system/notification_redelivery.py",
        "management_system/academic_evaluation.py",
        "management_system/media_processing.py",
        "management_system/telegram_views.py",
        "management_system/announcements.py",
    )
}
check(
    "no private role.role admin comparison remains outside is_admin",
    "role.role != \"admin\"" not in sources["management_system/views.py"]
    and "role.role != \"admin\"" not in sources["management_system/notification_redelivery.py"]
    and "is_admin(request.user)" in sources["management_system/views.py"]
    and "can_manage_announcements(parent.actor)" in sources["management_system/notification_redelivery.py"]
    and "can_manage_announcements(job.actor)" in sources["management_system/notification_redelivery.py"]
    and "is_admin(actor)" in sources["management_system/academic_evaluation.py"]
    and "is_admin(request.user)" in sources["management_system/telegram_views.py"]
    and "can_manage_announcements(announcement.created_by)"
    in sources["management_system/announcements.py"]
    and "if not can_manage_media(request.user):" in sources["management_system/views.py"],
)


class Rollback(Exception):
    pass


try:
    with transaction.atomic():
        year = AcademicYear.objects.create(
            name="B8-2026",
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 6, 30),
            is_active=True,
            ordering=995,
        )
        inactive_role = Role.objects.get(role="admin")
        creator = User.objects.create_user(
            username="b8_inactive_admin",
            email="b8_inactive_admin@example.test",
            password="TempPass!234",
        )
        creator.role = inactive_role
        creator.application_status = "active"
        creator.is_active = False
        creator.save(update_fields=["role", "application_status", "is_active"])
        announcement = Announcement.objects.create(
            academic_year=year,
            title="B8 announcement",
            body="Body",
            created_by=creator,
            status=Announcement.Status.QUEUED,
        )
        created = announcements.fan_out_announcement(announcement.pk)
        announcement.refresh_from_db()
        check(
            "an announcement by a deactivated admin is cancelled, not fanned out",
            created == 0 and announcement.status == Announcement.Status.CANCELLED,
            (created, announcement.status),
        )
        raise Rollback()
except Rollback:
    pass

def make_db_user(username, role_code, *, superuser=False):
    role = Role.objects.get(role=role_code)
    if superuser:
        account = User.objects.create_superuser(
            username=username, email=f"{username}@example.test", password="TempPass!234"
        )
    else:
        account = User.objects.create_user(
            username=username, email=f"{username}@example.test", password="TempPass!234"
        )
    account.role = role
    account.application_status = "active"
    account.is_superuser = superuser
    account.save(update_fields=["role", "application_status", "is_superuser"])
    return account


class Rollback(Exception):
    pass


try:
    with transaction.atomic():
        year = AcademicYear.objects.create(
            name="B8M-2026", starts_on=date(2026, 9, 1), ends_on=date(2027, 6, 30),
            is_active=True, ordering=996,
        )
        level = Level.objects.create(ordering=996, name_en="B8M Level", name_ar="")
        scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
        course = Course.objects.create(name="B8M Course", level=level)
        CourseOffering.objects.create(
            course=course, academic_year_level=scope,
            status=PublicationStatus.PUBLISHED,
        )
        admin_db = make_db_user("b8m_admin", "admin")
        super_db = make_db_user("b8m_super", "admin", superuser=True)
        staff_db = make_db_user("b8m_staff", "staff")
        moderator_db = make_db_user("b8m_moderator", "moderator")
        student_db = make_db_user("b8m_student", "student")
        Enrollment.objects.create(
            student=student_db, academic_year_level=scope, course_offering=None,
            enrollment_type=Enrollment.Type.NORMAL, status=Enrollment.Status.ACTIVE,
        )
        clients = {}
        for key, account in (
            ("admin", admin_db), ("super", super_db), ("staff", staff_db),
            ("moderator", moderator_db), ("student", student_db),
        ):
            client = Client()
            client.force_login(account)
            clients[key] = client
        route_matrix = (
            # (name, args, allowed roles)
            ("admin-panel", [], {"admin", "super", "staff"}),
            ("user-dashboard", [], {"admin", "super", "staff"}),
            ("user-create", [], {"admin", "super"}),
            ("applications-dashboard", [], {"admin", "super", "staff"}),
            ("academic-setup", [], {"admin", "super", "staff", "moderator"}),
            ("levels-dashboard", [], {"admin", "super", "staff", "moderator"}),
            ("course-dashboard", [], {"admin", "super", "staff", "moderator"}),
            ("lesson-dashboard", [], {"admin", "super", "staff", "moderator"}),
            ("quiz-dashboard", [], {"admin", "super", "staff"}),
            ("attendance-management", [], {"admin", "super", "staff", "moderator"}),
            ("calendar-management", [], {"admin", "super", "staff", "moderator"}),
            ("report-dashboard", [], {"admin", "super"}),
            ("promotion-history", [], {"admin", "super"}),
            ("upload-files", [], {"super"}),
            ("background-jobs", [], {"super"}),
            ("app-release-manage", [], {"super"}),
            ("notifications-management", [], {"admin", "super", "staff"}),
            ("telegram-config", [], {"super"}),
        )
        responses = {}
        for name, args, allowed_roles in route_matrix:
            for role, client in clients.items():
                try:
                    response = client.get(reverse(name, args=args))
                    code = response.status_code
                    responses[(role, name)] = response.content
                except Exception as exc:  # noqa: BLE001 - smoke reports the failure
                    code = f"{type(exc).__name__}: {exc}"[:80]
                if role in allowed_roles:
                    ok = code in {200, 302}
                else:
                    ok = code in {302, 403}
                check(f"route matrix: {role} {name}", ok, code)

        moderator_courses = responses.get(("moderator", "course-dashboard"), b"")
        moderator_lessons = responses.get(("moderator", "lesson-dashboard"), b"")
        admin_courses = responses.get(("admin", "course-dashboard"), b"")
        staff_academic = responses.get(("staff", "academic-setup"), b"")
        check(
            "moderator sees course/lesson lists without write actions",
            reverse("course-create").encode() not in moderator_courses
            and b"/update/" not in moderator_courses
            and reverse("lesson-create").encode() not in moderator_lessons
            and b"/update/" not in moderator_lessons,
        )
        check(
            "admin keeps the course create action",
            reverse("course-create").encode() in admin_courses,
        )
        check(
            "staff academic setup is read-only",
            reverse("academic-year-create").encode() not in staff_academic
            and reverse("copy-course-offerings").encode() not in staff_academic
            and reverse("course-offering-create").encode() not in staff_academic,
        )
        admin_nav = clients["admin"].get(reverse("admin-panel")).content
        staff_nav = clients["staff"].get(reverse("admin-panel")).content
        super_nav = clients["super"].get(reverse("admin-panel")).content
        check(
            "media and jobs navigation follow the Super Admin rule",
            reverse("media-processing-status").encode() not in admin_nav
            and reverse("background-jobs").encode() not in admin_nav
            and reverse("media-processing-status").encode() in super_nav
            and reverse("background-jobs").encode() in super_nav,
        )
        check(
            "notification history follows the announcements rule",
            reverse("notification-history").encode() in admin_nav
            and reverse("notification-history").encode() in staff_nav
            and reverse("notification-history").encode() in super_nav,
        )

        applicant = make_db_user("b8m_applicant", "student")
        applicant.phone = "01088888888"
        applicant.priest_name = "Confessor B8"
        applicant.priest_phone = "01077777777"
        applicant.church = "Church B8"
        applicant.identity_number = "29801011234567"
        applicant.save(update_fields=["phone", "priest_name", "priest_phone", "church", "identity_number"])
        staff_review = clients["staff"].get(reverse("application-review", args=[applicant.pk]))
        admin_review = clients["admin"].get(reverse("application-review", args=[applicant.pk]))
        check(
            "staff application review hides contact PII",
            staff_review.status_code == 200
            and b"01088888888" not in staff_review.content
            and b"Confessor B8" not in staff_review.content
            and b"Church B8" not in staff_review.content
            and b"29801011234567" not in staff_review.content,
            staff_review.status_code,
        )
        check(
            "admin application review keeps contact PII",
            admin_review.status_code == 200 and b"01088888888" in admin_review.content,
            admin_review.status_code,
        )
        staff_accounts = clients["staff"].get(reverse("telegram-accounts"))
        admin_accounts = clients["admin"].get(reverse("telegram-accounts"))
        check(
            "staff Telegram accounts hide phone values",
            staff_accounts.status_code == 200
            and b"01088888888" not in staff_accounts.content
            and b"01077777777" not in staff_accounts.content
            and b"01088888888" in admin_accounts.content,
            staff_accounts.status_code,
        )
        raise Rollback()
except Rollback:
    pass

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)
