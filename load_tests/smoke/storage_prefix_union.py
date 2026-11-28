#!/usr/bin/env python3
"""Checks for the canonical private storage-prefix union and transition rule."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from management_system import media_gate
from management_system.storage_ownership import (
    PRIVATE_STORAGE_PREFIXES,
    filter_visible_storage_entries,
    is_private_storage_key,
    storage_key_transition_allowed,
    user_may_manage_storage_key,
)

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def user(role):
    return SimpleNamespace(role=SimpleNamespace(role=role))


def main() -> int:
    if os.environ.get("STORAGE_PREFIX_UNION_SMOKE") != "1":
        print("Refusing to run: set STORAGE_PREFIX_UNION_SMOKE=1.")
        return 2

    admin = user("admin")
    staff = user("staff")
    student = user("student")
    expected = {
        "applications",
        "admin-operations",
        "galleries",
        "Raw Files",
        "gallery-staging",
        "direct-upload-staging",
        "direct-uploads",
        "Telegram Support",
        "Telegram Broadcast",
        "app-releases",
        "historical-intake",
        "legacy-imports",
    }
    check("The union contains every private prefix", expected.issubset(set(PRIVATE_STORAGE_PREFIXES)))
    check(
        "The edge gate consumes the same union",
        set(media_gate.PRIVATE_MEDIA_PREFIXES) == set(PRIVATE_STORAGE_PREFIXES),
    )

    samples = {
        "applications": "applications/1/identity.png",
        "admin-operations": "admin-operations/export.csv",
        "galleries": "galleries/2026/photo.jpg",
        "Raw Files": "Raw Files/source.mp4",
        "gallery-staging": "gallery-staging/job/source.jpg",
        "direct-upload-staging": "direct-upload-staging/purpose/key.png",
        "direct-uploads": "direct-uploads/purpose/key.png",
        "Telegram Support": "Telegram Support/1/x.png",
        "Telegram Broadcast": "Telegram Broadcast/1/x.pdf",
        "app-releases": "app-releases/build.apk",
        "historical-intake": "historical-intake/intake.csv",
        "legacy-imports": "legacy-imports/users.csv",
    }
    check(
        "Every private prefix is recognized",
        all(is_private_storage_key(key) for key in samples.values()),
    )
    check(
        "Percent-encoded private prefixes are recognized",
        is_private_storage_key(quote(samples["historical-intake"], safe="")),
    )
    check("Public lesson media is not private", not is_private_storage_key("Lessons/1/video.mp4"))

    check(
        "Staff cannot manage a private prefix",
        not user_may_manage_storage_key(staff, samples["Telegram Support"]),
    )
    check(
        "Admin can manage a private prefix",
        user_may_manage_storage_key(admin, samples["Telegram Support"]),
    )
    check(
        "Admin cannot manage worker-only artifacts",
        not user_may_manage_storage_key(admin, samples["admin-operations"]),
    )
    check(
        "Staff still manage public content",
        user_may_manage_storage_key(staff, "Lessons/1/video.mp4"),
    )
    check(
        "Students cannot manage public storage",
        not user_may_manage_storage_key(student, "Lessons/1/video.mp4"),
    )

    check(
        "Private to public transition is refused",
        not storage_key_transition_allowed("Telegram Support/1/x.png", "Lessons/1/x.png"),
    )
    check(
        "Private to a different private namespace is refused",
        not storage_key_transition_allowed("app-releases/x.apk", "direct-uploads/x.apk"),
    )
    check(
        "Private to the same private namespace is allowed",
        storage_key_transition_allowed("Telegram Support/1/x.png", "Telegram Support/2/y.png"),
    )
    check(
        "Application owner cannot move to another student",
        not storage_key_transition_allowed("applications/1/a.png", "applications/2/a.png"),
    )
    check(
        "Application owner can move inside the same student",
        storage_key_transition_allowed("applications/1/a.png", "applications/1/b.png"),
    )
    check(
        "Public to public transition is allowed",
        storage_key_transition_allowed("Lessons/1/a.mp4", "Lessons/2/a.mp4"),
    )

    entries = [
        {"id": "Lessons/1/a.mp4", "name": "a.mp4"},
        {"id": "applications/1/x.png", "name": "x.png"},
        {"id": "Telegram Support/1/x.png", "name": "x.png"},
        {"id": "admin-operations/job.csv", "name": "job.csv"},
    ]
    staff_visible = {entry["id"] for entry in filter_visible_storage_entries(staff, entries)}
    admin_visible = {entry["id"] for entry in filter_visible_storage_entries(admin, entries)}
    check(
        "Staff list hides every private prefix",
        staff_visible == {"Lessons/1/a.mp4"},
    )
    check(
        "Admin list hides worker-only artifacts",
        admin_visible == {"Lessons/1/a.mp4", "applications/1/x.png", "Telegram Support/1/x.png"},
    )

    failed = [name for name, ok in CHECKS if not ok]
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("Failed checks: " + ", ".join(failed))
        return 1
    print("ALL_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
