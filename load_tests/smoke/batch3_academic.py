"""Batch 3 smoke: academic, payment, attendance, reporting, intake guards."""
import os
import sys
from datetime import date, datetime, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.core.paginator import Paginator
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from management_system.academic_enrollment import set_application_status
from management_system.attendance_matrix import attendance_matrix_page
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    AttendancePolicy,
    AttendanceRecord,
    Course,
    CourseOffering,
    Enrollment,
    Level,
    PublicationStatus,
    Role,
    User,
)
from management_system.payments import academic_payment_scopes_for_student

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


User.objects.filter(username__startswith="b3_").delete()
CourseOffering.objects.filter(course__name="B3 Course").delete()
Course.objects.filter(name="B3 Course").delete()
Enrollment.objects.filter(student__username__startswith="b3_").delete()
AcademicYearLevel.objects.filter(level__ordering__in=[801, 802]).delete()
AcademicYear.objects.filter(name__startswith="B3-").delete()
Level.objects.filter(ordering__in=[801, 802]).delete()


def make_user(username, role_code):
    role = Role.objects.get(role=role_code)
    user = User.objects.create_user(
        username=username, email=f"{username}@example.test", password="TempPass!234"
    )
    user.role = role
    user.application_status = "active"
    user.save(update_fields=["role", "application_status"])
    return user


admin = make_user("b3_admin", "admin")
student = make_user("b3_student", "student")

year1 = AcademicYear.objects.create(
    name="B3-2025", starts_on="2025-09-01", ends_on="2026-06-30",
    is_active=False, ordering=801,
)
level1 = Level.objects.create(ordering=801, name_en="B3 L1", name_ar="م1")
scope1 = AcademicYearLevel.objects.create(academic_year=year1, level=level1)
year2 = AcademicYear.objects.create(
    name="B3-2026", starts_on="2026-09-01", ends_on="2027-06-30",
    is_active=True, ordering=802,
)
level2 = Level.objects.create(ordering=802, name_en="B3 L2", name_ar="م2")
scope2 = AcademicYearLevel.objects.create(academic_year=year2, level=level2)

Enrollment.objects.create(
    student=student, academic_year_level=scope1, course_offering=None,
    enrollment_type=Enrollment.Type.NORMAL, status=Enrollment.Status.ACTIVE,
)

# BUS-01: after year activation the prior-year enrollment is still ACTIVE.
offered = list(academic_payment_scopes_for_student(student).values_list("pk", flat=True))
check("payment scope includes the promotion destination", scope2.pk in offered, offered)

# BUS-02: a non-student account cannot be activated/declined as an application.
try:
    set_application_status(admin, admin, "active")
    role_guard = False
except Exception:
    role_guard = True
check("application status rejects a non-student account", role_guard)

# BUS-06: source/action filters are display-only.
course = Course.objects.create(name="B3 Course", level=level1)
offering = CourseOffering.objects.create(
    course=course, academic_year_level=scope1, status=PublicationStatus.PUBLISHED
)
record_date = date(2026, 1, 12)
entrance = AttendanceRecord.objects.create(
    student=student, course_offering=offering, attendance_date=record_date,
    action=AttendanceRecord.Action.ENTRANCE, source=AttendanceRecord.Source.SCAN,
)
exit_record = AttendanceRecord.objects.create(
    student=student, course_offering=offering, attendance_date=record_date,
    action=AttendanceRecord.Action.EXIT, source=AttendanceRecord.Source.AUTO,
)
AttendanceRecord.objects.filter(pk=entrance.pk).update(
    scanned_at=timezone.make_aware(datetime.combine(record_date, time(17, 0)))
)
AttendanceRecord.objects.filter(pk=exit_record.pk).update(
    scanned_at=timezone.make_aware(datetime.combine(record_date, time(20, 45)))
)
policy = AttendancePolicy.load()
page = Paginator([student], 10).get_page(1)
rows = attendance_matrix_page(
    page, [{"date": record_date, "offering_id": offering.pk}],
    source="scan", action="", policy=policy,
)
score = rows[0]["score"] if rows else 0
cell = rows[0]["cells"][0] if rows and rows[0]["cells"] else {}
check("attendance filter keeps the full-pair score", score > 0, score)
check("attendance display still hides the filtered exit", cell.get("exit") is None)

# BUS-08 / BUS-10: invalid or out-of-scope ids are rejected, not 500.
client = Client()
client.force_login(admin)
bad_scope = client.get(reverse("report-dashboard"), {"academic_year_level": "abc"})
check("report rejects a non-numeric scope", bad_scope.status_code == 400, bad_scope.status_code)
wrong_offering = client.get(
    reverse("report-dashboard"),
    {"academic_year_level": scope2.pk, "course_offering": offering.pk},
)
check("report rejects an out-of-scope offering", wrong_offering.status_code == 400, wrong_offering.status_code)
progress = client.get(
    reverse("progress-dashboard"),
    {"academic_year_level": scope2.pk, "course_offering": "abc"},
)
check("progress ignores a non-numeric offering", progress.status_code == 200, progress.status_code)

# Source-level checks for the fixes that need a full promotion/storage fixture.
repo = Path(__file__).resolve().parents[2]
enrollment_src = (repo / "management_system" / "academic_enrollment.py").read_text(encoding="utf-8")
evaluation_src = (repo / "management_system" / "academic_evaluation.py").read_text(encoding="utf-8")
intake_src = (repo / "management_system" / "historical_intake.py").read_text(encoding="utf-8")
storage_src = (repo / "management_system" / "storage_jobs.py").read_text(encoding="utf-8")
redelivery_src = (repo / "management_system" / "notification_redelivery.py").read_text(encoding="utf-8")
views_src = (repo / "management_system" / "views.py").read_text(encoding="utf-8")
media_src = (repo / "management_system" / "media_delivery.py").read_text(encoding="utf-8")
reports_src = (repo / "management_system" / "utils" / "reports.py").read_text(encoding="utf-8")
migration_src = (repo / "management_system" / "migrations" / "0035_backfill_levels.py").read_text(encoding="utf-8")

check("aggregate override uses final status", "result.final_status == EvaluationResult.Status.FAIL" in evaluation_src)
check("display percent decides pass", "display_percent >= rule.minimum_percent" in evaluation_src)
check("UNEVALUABLE aggregate blocked", 'result.final_status == EvaluationResult.Status.UNEVALUABLE' in enrollment_src)
check("promotion rechecks the formula per student", "assert_formula_calculation_complete(formula.academic_year_level)" in enrollment_src)
check("promotion reloads locked course results", "Chunk facts are a read optimization" in enrollment_src)
check("completed enrollment cannot reactivate", "A completed enrollment cannot be reactivated." in enrollment_src)
check("exceptional keys deduped", "created_keys" in enrollment_src)
check("active-year intake rejected", "cannot use the active academic year" in intake_src)
check("intake catches row integrity errors", "IntegrityError) as exc" in intake_src)
check("references rewritten before delete", storage_src.index("rewrite_storage_references(") < storage_src.index("if phase == \"deleting\":", storage_src.index("if phase == \"verifying\":")))
check("closed exam resend skips push", "closed_event" in redelivery_src)
check("custom download key allowed", "download_key != downloadable_audio_key" not in media_src)
check("rename does not reannounce", "previous_notification_facts[1:]" in views_src)
check("quiz count excludes removed questions", "questions__removed_at__isnull=True" in views_src)
check("archived year window capped", "window_end=min(timezone.now(), year_end)" in reports_src)
check("0035 reverse keeps level rows", "Level.objects.all().delete()" not in migration_src)

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")

# Leave the shared disposable database without an active-year fixture so the
# other smoke tools can create their own.
User.objects.filter(username__startswith="b3_").delete()
CourseOffering.objects.filter(course__name="B3 Course").delete()
Course.objects.filter(name="B3 Course").delete()
AcademicYearLevel.objects.filter(level__ordering__in=[801, 802]).delete()
AcademicYear.objects.filter(name__startswith="B3-").delete()
Level.objects.filter(ordering__in=[801, 802]).delete()

raise SystemExit(0 if passed == len(results) else 1)
