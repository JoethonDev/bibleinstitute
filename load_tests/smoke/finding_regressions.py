"""Focused checks for the accepted-finding fixes that are runtime-visible.

Disposable database only: the management command path must pass the same guard
as the other smokes. Every fixture rolls back.
"""

import io
import os
import sys
import zipfile
from datetime import date
from io import BytesIO

import django


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DB_NAME = os.environ.get("POSTGRES_DB", "")
if os.environ.get("FINDING_SMOKE") != "1" or "finding" not in DB_NAME:
    print("Refusing to run: set FINDING_SMOKE=1 and use a disposable 'finding' database.")
    sys.exit(1)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.db import transaction  # noqa: E402

from management_system import graduation_gallery as gg  # noqa: E402
from management_system.gallery_tasks import _upload_video  # noqa: E402
from management_system.models import (  # noqa: E402
    AcademicYear,
    AcademicYearLevel,
    Enrollment,
    Level,
    Role,
    StudentNotification,
    User,
    student_notification_group_key,
)
from management_system.payments import academic_payment_scopes_for_student  # noqa: E402
from management_system.portal_views import _validate_apk  # noqa: E402
from management_system.telegram.linking import TelegramLinkError, _eligible_phone_matches  # noqa: E402
from management_system.utils.validators import parse_bool  # noqa: E402

checks = []


def check(label, condition):
    checks.append(bool(condition))
    print(("PASS " if condition else "FAIL ") + label)


class FakeJob:
    academic_year_level = None
    created_by_id = None


class FakeUpload(io.BytesIO):
    def __init__(self, data, name, content_type):
        super().__init__(data)
        self.name = name
        self.content_type = content_type
        self.size = len(data)


def build_zip(entries):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def main():
    check("parse_bool accepts a real boolean", parse_bool(True) is True)
    check("parse_bool defaults on None", parse_bool(None, default=True) is True)
    check("parse_bool rejects text without the text flag", _raises(lambda: parse_bool("true")))
    check("parse_bool accepts HTML checkbox text", parse_bool(" on ", text=True) is True)
    check("parse_bool rejects unknown text", _raises(lambda: parse_bool("maybe", text=True)))

    base = SocialNotification()
    renamed = SocialNotification()
    renamed.title_ar = "عنوان مختلف"
    renamed.title_en = "Different title"
    self_key = student_notification_group_key(base)
    check("The group key is a stable hash", self_key == student_notification_group_key(base))
    check(
        "A different title does not change the group key",
        self_key == student_notification_group_key(renamed),
    )
    first_reply = SocialNotification()
    first_reply.notification_type = StudentNotification.NotificationType.SUPPORT_MESSAGE
    first_reply.idempotency_key = "support_chat:1"
    second_reply = SocialNotification()
    second_reply.notification_type = StudentNotification.NotificationType.SUPPORT_MESSAGE
    second_reply.idempotency_key = "support_chat:2"
    check(
        "Two generic support replies stay separate groups",
        student_notification_group_key(first_reply)
        != student_notification_group_key(second_reply),
    )

    with transaction.atomic():
        role, _ = Role.objects.get_or_create(role="student")
        year = AcademicYear.objects.create(
            name="FY-Finding-2027",
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 6, 30),
            is_active=True,
            ordering=90,
        )
        level_one = Level.objects.create(ordering=91, name_en="Finding One", name_ar="الأول")
        level_two = Level.objects.create(ordering=92, name_en="Finding Two", name_ar="الثاني")
        scope_one = AcademicYearLevel.objects.create(academic_year=year, level=level_one)
        scope_two = AcademicYearLevel.objects.create(academic_year=year, level=level_two)
        student = User.objects.create_user(
            username="finding_student", password="LocalDevPass!234", role=role,
            phone="+20 100 123 4567", application_status="active",
        )
        check("Saving a user fills the normalized phone", student.phone_normalized == "+201001234567")
        matches = _eligible_phone_matches("0020 1001234567")
        check("Phone linking matches through the normalized column", [row.pk for row in matches] == [student.pk])
        duplicate = User.objects.create_user(
            username="finding_duplicate", password="LocalDevPass!234", role=role,
            phone="01001234567", application_status="active",
        )
        try:
            duplicate_matches = _eligible_phone_matches("01001234567")
        except TelegramLinkError:
            duplicate_matches = []
        check(
            "Two rows with the same normalized phone stay ambiguous",
            len(duplicate_matches) == 2,
        )
        duplicate.delete()

        previous_year = AcademicYear.objects.create(
            name="FY-Finding-2026",
            starts_on=date(2025, 9, 1),
            ends_on=date(2026, 6, 30),
            is_active=False,
            ordering=89,
        )
        previous_scope = AcademicYearLevel.objects.create(
            academic_year=previous_year, level=level_one
        )
        Enrollment.objects.create(
            student=student, academic_year_level=previous_scope,
            enrollment_type=Enrollment.Type.NORMAL, status=Enrollment.Status.COMPLETED,
        )
        scopes = list(academic_payment_scopes_for_student(student))
        check("A completed level is not payable again", scope_one not in scopes)
        check("The promotion target level is payable", scope_two in scopes)
        transaction.set_rollback(True)

    source = _jpeg_bytes()
    display, width, height, mime = gg.optimize_gallery_image(source)
    check("Image optimization reports the decoded MIME", mime == "image/jpeg")
    check("Image optimization still returns a WebP display", display[:4] == b"RIFF" and width > 0)
    first_keys = gg.build_image_keys("2026-2027", 1, "photo.jpg", "abc123")
    second_keys = gg.build_image_keys("2026-2027", 1, "photo.jpg", "abc123")
    check("A supplied gallery suffix makes retried keys deterministic", first_keys == second_keys)

    try:
        _upload_video(None, "bucket", FakeJob(), "clip.mp4", b"<html>not a video</html>")
        rejected = False
    except ValueError:
        rejected = True
    check("A non-video payload is refused before publish", rejected)

    _validate_apk(FakeUpload(build_zip([("AndroidManifest.xml", b"x"), ("classes.dex", b"x")]), "app.apk", "application/vnd.android.package-archive"))
    check("A package-shaped zip passes APK validation", True)
    try:
        _validate_apk(FakeUpload(build_zip([("readme.txt", b"x")]), "app.apk", "application/vnd.android.package-archive"))
        rejected = False
    except ValueError:
        rejected = True
    check("A plain zip is refused as an APK", rejected)

    print(f"{sum(checks)}/{len(checks)} checks passed")
    if all(checks):
        print("ALL_CHECKS_PASSED")
    else:
        sys.exit(1)


def _raises(callable_):
    try:
        callable_()
    except ValueError:
        return True
    return False


def _jpeg_bytes():
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (48, 32), (120, 90, 60)).save(buffer, format="JPEG")
    return buffer.getvalue()


def SocialNotification():
    return StudentNotification(
        notification_type=StudentNotification.NotificationType.LESSON_PUBLISHED,
        entity_id=1,
        offering_id=2,
        announcement_id=None,
        title_ar="عنوان",
        title_en="Title",
        body_ar="body",
        body_en="body",
    )


main()
