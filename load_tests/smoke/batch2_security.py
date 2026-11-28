"""Batch 2 smoke: password policy, PII gate, palette scope, session CSRF.

Run against a disposable PostgreSQL database with the full migration chain.
"""
import os
import sys
import uuid
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.core.cache import cache
from django.test import Client, RequestFactory
from django.test.utils import setup_test_environment
from django.urls import reverse
from django.utils import timezone

from management_system.admin_tables import user_queryset, user_scope
from management_system.command_palette import palette_results
from management_system.direct_upload_views import _applicant_capability_allowed
from management_system.direct_uploads import expire_abandoned_direct_uploads
from management_system.forms import SignupDetailsForm, SignupForm
from management_system.models import (
    DirectUploadAuthorization,
    MediaProcessingJob,
    Role,
    StudentNotification,
    User,
)
from management_system.pwa_views import _subscription_payload
from management_system.utils.network import public_https_endpoint

setup_test_environment()
results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


MediaProcessingJob.objects.filter(source_key__startswith="b2/").delete()
User.objects.filter(username__startswith="b2_").delete()


def make_user(username, role_code):
    role = Role.objects.get(role=role_code)
    user = User.objects.create_user(
        username=username, email=f"{username}@example.test", password="TempPass!234"
    )
    user.role = role
    user.application_status = "active"
    user.save(update_fields=["role", "application_status"])
    return user


admin = make_user("b2_admin", "admin")
staff = make_user("b2_staff", "staff")
student = make_user("b2_student", "student")
student.phone = "01099887766"
student.priest_name = "B2 Confessor"
student.priest_phone = "01011223344"
student.church = "B2 Church"
student.save(update_fields=["phone", "priest_name", "priest_phone", "church"])

# SEC-02: self-service password validation; admin paths keep any length.
signup_data = {
    "username": "b2_signup",
    "password": "123",
    "full_name": "B2 Signup User",
    "email": "b2_signup@example.test",
    "phone": "01000000001",
    "priest_name": "Confessor",
    "priest_phone": "01000000002",
    "church": "Church",
    "city": "Cairo",
    "country": "EG",
    "education_or_job": "Student",
    "identity_type": "national_id",
    "identity_number": "29001010100000",
    "time_zone": "Africa/Cairo",
    "agree_terms": "on",
    "direct_upload_token_identity_front": "token",
    "direct_upload_token_profile": "token",
    "direct_upload_token_identity_back": "token",
}
weak_signup = SignupForm(data=signup_data)
check("signup rejects a weak password", not weak_signup.is_valid() and bool(weak_signup.errors.get("password")), weak_signup.errors.get("password"))
signup_data["password"] = "Str0ng-Pass-2026"
strong_signup = SignupForm(data=signup_data)
check("signup accepts a strong password field", not strong_signup.errors.get("password"))
weak_profile = SignupDetailsForm(data={"password": "123"}, instance=student)
check("profile change rejects a weak password", not weak_profile.is_valid() and bool(weak_profile.errors.get("password")), weak_profile.errors.get("password"))

# SEC-10: staff sees no phone/confessor/church; admin does.
client = Client()
client.force_login(staff)
staff_page = client.get(reverse("user-profile", args=[student.pk]))
staff_html = staff_page.content.decode()
check(
    "staff profile hides phone/confessor/church",
    staff_page.status_code == 200
    and "01099887766" not in staff_html
    and "B2 Confessor" not in staff_html
    and "B2 Church" not in staff_html,
)
check("staff profile keeps email", student.email in staff_html)
client.force_login(admin)
admin_page = client.get(reverse("user-profile", args=[student.pk]))
admin_html = admin_page.content.decode()
check(
    "admin profile keeps phone/confessor/church",
    admin_page.status_code == 200
    and "01099887766" in admin_html
    and "B2 Confessor" in admin_html
    and "B2 Church" in admin_html,
)
factory = RequestFactory()
staff_request = factory.get("/", {"name": "01099887766"})
staff_request.user = staff
admin_request = factory.get("/", {"name": "01099887766"})
admin_request.user = admin
staff_scope = user_scope(staff_request)
admin_scope = user_scope(admin_request)
check("staff scope excludes contact search", staff_scope["include_contact"] is False and not user_queryset(staff_scope).exists())
check("admin scope includes contact search", admin_scope["include_contact"] is True and user_queryset(admin_scope).filter(pk=student.pk).exists())

# SEC-12: palette media results follow the media page creator scope.
def make_job(owner, name, key):
    from django.utils import timezone

    return MediaProcessingJob.objects.create(
        public_id=uuid.uuid4(),
        created_by=owner,
        requested_folder="b2",
        original_filename=name,
        output_base_name=name.rsplit(".", 1)[0],
        source_kind="upload",
        source_key=key,
        source_size=10,
        upload_ack_deadline_at=timezone.now(),
    )


staff_job = make_job(staff, "b2-staff-lecture.mp4", "b2/staff.mp4")
admin_job = make_job(admin, "b2-admin-lecture.mp4", "b2/admin.mp4")
staff_hits = palette_results("lecture", actor=staff)
admin_hits = palette_results("lecture", actor=admin)
no_actor_hits = palette_results("lecture")
staff_media = [hit for hit in staff_hits if hit.get("type") == "media"]
admin_media = [hit for hit in admin_hits if hit.get("type") == "media"]
check("palette staff sees only own media", all("b2-staff" in hit.get("label", "") for hit in staff_media) and bool(staff_media), staff_media)
check("palette admin sees both media jobs", len(admin_media) >= 2, len(admin_media))
check("palette without actor shows no media", not [hit for hit in no_actor_hits if hit.get("type") == "media"])

# SEC-13: starting a viewing session is POST + CSRF.
csrf_client = Client(enforce_csrf_checks=True)
csrf_client.force_login(student)
start_url = reverse("start-viewing-session", args=[1, 1, 0])
check("start session rejects GET", csrf_client.get(start_url).status_code == 405)
check("start session rejects POST without CSRF", csrf_client.post(start_url).status_code == 403)

# SEC-06: the request-body cap and the signup throttle.
repo = Path(__file__).resolve().parents[2]
nginx_config = (repo / "nginx" / "default.conf").read_text(encoding="utf-8")
check(
    "nginx caps request bodies at 30 MB",
    "client_max_body_size       30m;" in nginx_config
    and "client_max_body_size       2G;" not in nginx_config,
)
check(
    "signup throttle is wired",
    "_signup_rate_limited(request)" in (repo / "management_system" / "views.py").read_text(encoding="utf-8"),
)

# SEC-08: push endpoints must resolve to a public address.
check("public push host accepted", public_https_endpoint("https://example.com/push") is True)
check("localhost push endpoint rejected", public_https_endpoint("https://localhost/push") is False)
check("private literal push endpoint rejected", public_https_endpoint("https://127.0.0.1/push") is False)
check("nip.io loopback push endpoint rejected", public_https_endpoint("https://127.0.0.1.nip.io/push") is False)
try:
    _subscription_payload({
        "endpoint": "https://127.0.0.1.nip.io/push",
        "keys": {"p256dh": "A" * 32, "auth": "B" * 16},
    })
    subscribe_rejected = False
except ValueError:
    subscribe_rejected = True
check("subscribe rejects a resolved-private endpoint", subscribe_rejected)

# SEC-07: IP counter, fail-closed anonymous path, expired-row purge.
from unittest import mock

request = RequestFactory().get("/", REMOTE_ADDR=f"203.0.113.{uuid.uuid4().int % 200 + 1}")
cache.delete(f"direct_upload:applicant:ip:{request.META['REMOTE_ADDR']}")
allowed = [
    _applicant_capability_allowed(f"b2-session-{index}", request)
    for index in range(31)
]
check(
    "IP counter blocks the 31st capability",
    allowed[:30] == [True] * 30 and allowed[30] is False,
    allowed[-3:],
)
with mock.patch(
    "management_system.direct_upload_views.cache_available", return_value=False
):
    check(
        "anonymous uploads fail closed on a cache outage",
        _applicant_capability_allowed("b2-outage", request) is False,
    )
old_upload = DirectUploadAuthorization.objects.create(
    token=f"b2-old-{uuid.uuid4().hex}",
    target="applicant:b2",
    purpose=DirectUploadAuthorization.Purpose.APPLICATION_DOCUMENT,
    staging_key=f"direct-upload-staging/b2/{uuid.uuid4().hex}.png",
    declared_filename="old.png",
    declared_content_type="image/png",
    declared_size=10,
    max_bytes=10,
    expires_at=timezone.now() - timedelta(days=8),
    status=DirectUploadAuthorization.Status.EXPIRED,
)
purge_result = expire_abandoned_direct_uploads(limit=10)
check(
    "old expired upload rows are purged",
    purge_result.get("purged", 0) >= 1
    and not DirectUploadAuthorization.objects.filter(pk=old_upload.pk).exists(),
    purge_result,
)

# SEC-02: the generator is present on the signup/profile shells.
generator_js = (repo / "management_system" / "static" / "js" / "password_tools.js").read_text(encoding="utf-8")
check(
    "password generator is wired",
    "gettext('Generate')" in generator_js and "full_name" in generator_js,
)

# SEC-04: five failures lock the account; admin unlock restores login.
login_client = Client()
login_url = reverse("user_login")
for _attempt in range(5):
    login_client.post(
        login_url, {"username": student.username, "password": "WrongPass!1"}
    )
student.refresh_from_db()
check(
    "five failed logins lock the account",
    bool(student.locked_until and student.locked_until > timezone.now()),
    student.locked_until,
)
check(
    "lock notice is in the inbox",
    StudentNotification.objects.filter(student=student, title_en="Account locked").exists(),
)
locked_login = login_client.post(
    login_url, {"username": student.username, "password": "TempPass!234"}
)
check(
    "locked account refuses the correct password",
    locked_login.status_code == 200 and "_auth_user_id" not in login_client.session,
)
client.force_login(admin)
unlock_response = client.post(reverse("user-unlock", args=[student.pk]))
student.refresh_from_db()
check(
    "admin unlock clears the lock",
    unlock_response.status_code == 302 and student.locked_until is None,
)
login_client = Client()
successful_login = login_client.post(
    login_url, {"username": student.username, "password": "TempPass!234"}
)
check(
    "login succeeds after unlock",
    successful_login.status_code == 302 and "_auth_user_id" in login_client.session,
)

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)