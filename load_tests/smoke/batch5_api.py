"""Batch 5 smoke: API and page contract findings (API-04/05/06/08/09)."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.http import Http404
from django.test import Client
from django.urls import reverse

from management_system import gallery_views, graduation_gallery as gg, pwa_views
from management_system.utils.r2_manager import R2Manager

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


def role_user(role, pk=1):
    return SimpleNamespace(
        is_authenticated=True,
        is_active=True,
        pk=pk,
        role=SimpleNamespace(role=role),
    )


repo = Path(__file__).resolve().parents[2]


def source(path):
    return (repo / path).read_text(encoding="utf-8")


# API-05: JSON API paths answer 401, browser pages still redirect.
client = Client()
for url_name, args in (("api-list-files", []), ("admin-operation-status", [uuid4()])):
    response = client.get(reverse(url_name, args=args))
    payload = response.json() if response.get("Content-Type", "").startswith("application/json") else {}
    check(
        f"API-05 {url_name} answers JSON 401",
        response.status_code == 401
        and payload.get("error", {}).get("code") == "authentication_required",
        (response.status_code, payload),
    )
browser = client.get(reverse("quiz-dashboard"))
check(
    "API-05 browser pages still use the login redirect",
    browser.status_code == 302 and "login" in browser.headers.get("Location", ""),
    (browser.status_code, browser.headers.get("Location")),
)

# API-06: the one gallery predicate permits management and denies a plain student.
staff = role_user("staff")
student = role_user("student")
scope = SimpleNamespace(level_id=1, academic_year=None)
check(
    "API-06 gallery_has_access permits management",
    gg.gallery_has_access(staff, scope) is True,
)
check(
    "API-06 gallery_has_access still denies a non-graduate student",
    gg.gallery_has_access(student, scope) is False,
)

# API-08: a job outside the actor's scopes (or not own) is not resolved.
job = SimpleNamespace(public_id="job", academic_year_level_id=7, created_by_id=1)
scopes_allowed = mock.Mock()
scopes_allowed.filter.return_value.exists.return_value = True
scopes_denied = mock.Mock()
scopes_denied.filter.return_value.exists.return_value = False
with mock.patch.object(gallery_views, "get_object_or_404", return_value=job):
    with mock.patch.object(
        gallery_views.gg, "graduation_scopes_for_user", return_value=scopes_allowed
    ):
        resolved = gallery_views._gallery_job_for_actor(staff, "job")
    check("API-08 an in-scope job resolves", resolved is job)
    with mock.patch.object(
        gallery_views.gg, "graduation_scopes_for_user", return_value=scopes_denied
    ):
        denied = False
        try:
            gallery_views._gallery_job_for_actor(staff, "job")
        except Http404:
            denied = True
    check("API-08 an out-of-scope job is hidden", denied)
    foreign = SimpleNamespace(public_id="job", academic_year_level_id=7, created_by_id=99)
    with mock.patch.object(gallery_views, "get_object_or_404", return_value=foreign):
        denied = False
        try:
            gallery_views._gallery_job_for_actor(student, "job")
        except Http404:
            denied = True
    check("API-08 another account's job is hidden", denied)

# API-09: folder creation runs the safe-object-key check.
views_src = source("management_system/views.py")
check(
    "API-09 create-folder validates the object key",
    'folder_path = folder_path.rstrip("/")' in views_src
    and "R2_MANAGER._is_safe_object_key(folder_path)" in views_src,
)
check(
    "API-09 the safe-key rule rejects unsafe folder names",
    all(
        not R2Manager._is_safe_object_key(key)
        for key in ("Lecture.mp4/", "a//b", "a?b", "x" * 100000, "../x")
    )
    and R2Manager._is_safe_object_key("Media/Lectures"),
)

# API-04: offline validation uses two bulk queries, not two per item.
student = role_user("student")
view = pwa_views.pwa_validate_offline
while hasattr(view, "__wrapped__"):
    view = view.__wrapped__
request = SimpleNamespace(
    body=json.dumps(
        {"items": [{"offering_id": i, "lesson_id": i} for i in range(100)]}
    ).encode("utf-8"),
    user=student,
)
offerings = mock.Mock()
offerings.filter.return_value.values_list.return_value = []
with mock.patch.object(pwa_views, "accessible_offerings", return_value=offerings) as accessible:
    with mock.patch.object(pwa_views.Lesson.objects, "filter") as lesson_filter:
        lesson_filter.return_value.only.return_value = []
        response = view(request)
check(
    "API-04 offline validation uses two bounded IN queries",
    accessible.call_count == 1 and lesson_filter.call_count == 1,
    (accessible.call_count, lesson_filter.call_count),
)
payload = json.loads(response.content)
check(
    "API-04 invalid items are dropped without failing the response",
    response.status_code == 200 and payload == {"ok": True, "allowed": []},
    payload,
)

from management_system import error_views
from management_system.utils.decorators import is_api_path

check(
    "API-05 localized API paths use the JSON envelope",
    is_api_path("/ar/api/r2/files/list/")
    and error_views._is_json_request(
        SimpleNamespace(path_info="/ar/api/r2/files/list/", headers={})
    ),
)
check(
    "API-05 player media endpoints use the API login gate",
    "@api_login_required\n@require_POST\ndef start_viewing_session" in views_src
    and "@api_login_required\n@require_GET\ndef media_gate_refresh" in views_src,
)

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)
