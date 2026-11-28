#!/usr/bin/env python3
"""Disposable checks that independent storage renames are not serialized."""

from __future__ import annotations

import os
import sys
import uuid
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from management_system.models import (
    MediaProcessingJob,
    MediaProcessingStatus,
    Role,
    User,
)
from management_system.storage_jobs import enqueue_storage_rename

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def blocked(call):
    try:
        call()
    except ValidationError:
        return True
    return False


def main() -> int:
    db_name = connection.settings_dict["NAME"]
    if os.environ.get("STORAGE_RENAME_SMOKE") != "1" or "storage_rename" not in db_name:
        print(
            "Refusing to run: set STORAGE_RENAME_SMOKE=1 and use a disposable "
            "database whose name contains 'storage_rename'."
        )
        return 2

    with transaction.atomic():
        admin_role = Role.objects.get_or_create(role="admin")[0]
        admin = User.objects.create(
            username="rename_admin",
            role=admin_role,
            application_status="active",
        )
        folder = "First Year/Academic Year - 2026-2027/Course/Lectures"
        MediaProcessingJob.objects.create(
            public_id=uuid.uuid4(),
            created_by=admin,
            requested_folder=folder,
            original_filename="lecture1.mp4",
            output_base_name="lecture1",
            source_kind="video",
            source_key="direct-upload-staging/lecture1.mp4",
            source_size=1024,
            upload_ack_deadline_at=timezone.now() + timedelta(minutes=10),
            status=MediaProcessingStatus.AWAITING_UPLOAD,
        )

        first = enqueue_storage_rename(
            actor=admin,
            old_key=f"{folder}/other.mp4",
            new_key=f"{folder}/other2.mp4",
            is_folder=False,
        )
        check("A different file can be renamed while a media job is active", first is not None)
        second = enqueue_storage_rename(
            actor=admin,
            old_key=f"{folder}/second.mp4",
            new_key=f"{folder}/second2.mp4",
            is_folder=False,
        )
        check(
            "A second independent rename is queued, not blocked by the first",
            second is not None and second.pk != first.pk,
        )
        check(
            "A rename of the media job's own base is blocked",
            blocked(
                lambda: enqueue_storage_rename(
                    actor=admin,
                    old_key=f"{folder}/lecture1.mp4",
                    new_key=f"{folder}/lecture1b.mp4",
                    is_folder=False,
                )
            ),
        )
        check(
            "A folder rename that contains the media outputs is blocked",
            blocked(
                lambda: enqueue_storage_rename(
                    actor=admin,
                    old_key=folder,
                    new_key=f"{folder}2",
                    is_folder=True,
                )
            ),
        )
        check(
            "A sibling folder rename is allowed",
            enqueue_storage_rename(
                actor=admin,
                old_key="First Year/Academic Year - 2026-2027/Course/Other",
                new_key="First Year/Academic Year - 2026-2027/Course/Other2",
                is_folder=True,
            )
            is not None,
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
