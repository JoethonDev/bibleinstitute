#!/usr/bin/env python3
"""Disposable checks for the English level segment in academic media folders."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from django.core.exceptions import ValidationError
from django.db import connection, transaction

from management_system.media_processing import canonical_academic_media_folder
from management_system.models import Level

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def main() -> int:
    db_name = connection.settings_dict["NAME"]
    if os.environ.get("MEDIA_LEVEL_SMOKE") != "1" or "media_level" not in db_name:
        print(
            "Refusing to run: set MEDIA_LEVEL_SMOKE=1 and use a disposable "
            "database whose name contains 'media_level'."
        )
        return 2

    with transaction.atomic():
        Level.objects.create(ordering=3, name_en="Third Year", name_ar="السنه الدراسيه الثالثه")
        Level.objects.create(ordering=4, name_en="", name_ar="السنه الدراسيه الرابعه")
        arabic = "السنه الدراسيه الثالثه/Academic Year - 2026-2027/خلفيات الكتاب المقدس/Lectures"
        expected = "Third Year/Academic Year - 2026-2027/خلفيات الكتاب المقدس/Lectures"
        check(
            "Arabic level is replaced with its English name",
            canonical_academic_media_folder(arabic) == expected,
        )
        check(
            "A blank English level falls back to Level <ordering>",
            canonical_academic_media_folder(
                "السنه الدراسيه الرابعه/Academic Year - 2026-2027/خلفيات الكتاب المقدس/Lectures"
            )
            == "Level 4/Academic Year - 2026-2027/خلفيات الكتاب المقدس/Lectures",
        )
        check(
            "An English level is kept",
            canonical_academic_media_folder(expected) == expected,
        )
        check(
            "An unknown English level is kept",
            canonical_academic_media_folder(
                "Visitors/Academic Year - 2026-2027/خلفيات الكتاب المقدس/Lectures"
            )
            == "Visitors/Academic Year - 2026-2027/خلفيات الكتاب المقدس/Lectures",
        )
        check(
            "A non-academic folder is untouched",
            canonical_academic_media_folder("Raw Content/خلفيات/Lectures")
            == "Raw Content/خلفيات/Lectures",
        )
        try:
            canonical_academic_media_folder(
                "سنه غير معروفة/Academic Year - 2026-2027/خلفيات الكتاب المقدس/Lectures"
            )
        except ValidationError:
            unknown_arabic_rejected = True
        else:
            unknown_arabic_rejected = False
        check("An unknown Arabic level is rejected", unknown_arabic_rejected)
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
