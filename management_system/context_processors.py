"""Lazy shell context (A24): resolve gallery visibility and banners only on use.

Context processors run for every rendered fragment. Returning callables lets
Django resolve them only when a template actually references them, and a
request-local cache prevents a repeated query when several rendered fragments in
one request need the same value.
"""

from logging import getLogger

from django.conf import settings
from django.db.models import Case, IntegerField, Value, When
from django.urls import translate_url

from management_system.graduation_gallery import graduation_scopes_for_user
from management_system.models import StudentBanner, StudentMode
from management_system.student_experience.mode import resolve_student_mode

logger = getLogger(__name__)


def static_asset_version(request):
    """Expose the deployment release key used by cache-busted static URLs."""
    return {"static_asset_version": settings.STATIC_ASSET_VERSION}


def localized_alternate_urls(request):
    """Expose language-prefixed versions of the current request URL."""
    current_url = request.get_full_path()
    return {
        "localized_url_en": translate_url(current_url, "en"),
        "localized_url_ar": translate_url(current_url, "ar"),
    }


def _memoized(request, key, compute):
    """Return a lazy callable backed by one request-local value."""

    def resolve():
        if not hasattr(request, key):
            setattr(request, key, compute())
        return getattr(request, key)

    return resolve


def graduation_gallery_visibility(request):
    """Expose whether the Graduates tab is visible to the current user."""

    def compute():
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        try:
            role = getattr(getattr(user, "role", None), "role", None)
            if role in {"admin", "staff"}:
                return True
            if role != "student":
                return False
            return graduation_scopes_for_user(user).exists()
        except Exception:
            logger.exception(
                "Graduation gallery visibility failed",
                extra={"event": "graduation_gallery_visibility_failed"},
            )
            return False

    return {"show_graduation_gallery": _memoized(request, "_show_graduation_gallery", compute)}


def pwa_settings(request):
    """Expose browser capability switches and the public VAPID key only."""
    user = getattr(request, "user", None)
    is_student = bool(
        user
        and user.is_authenticated
        and getattr(getattr(user, "role", None), "role", None) == "student"
    )
    return {
        "pwa_enabled": is_student,
        "web_push_enabled": bool(is_student and settings.WEB_PUSH_ENABLED),
        "web_push_vapid_public_key": (
            settings.WEB_PUSH_VAPID_PUBLIC_KEY if is_student else ""
        ),
        "webauthn_enabled": bool(settings.WEBAUTHN_ENABLED),
    }


def student_banners(request):
    """Expose the latest active banner strips for signed-in student pages."""

    def compute():
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return []
        try:
            if getattr(getattr(user, "role", None), "role", None) not in {"student", "admin", "staff"}:
                return []
            if resolve_student_mode(request) != StudentMode.NEW:
                return list(
                    StudentBanner.objects.filter(is_active=True)
                    .order_by("-created_at", "-pk")[:3]
                )
            severity_order = Case(
                When(severity=StudentBanner.Severity.CRITICAL, then=Value(0)),
                When(severity=StudentBanner.Severity.WARNING, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
            return list(
                StudentBanner.objects.filter(is_active=True)
                .annotate(_severity_order=severity_order)
                .order_by("_severity_order", "-created_at", "-pk")[:2]
            )
        except Exception:
            logger.exception(
                "Student banner query failed",
                extra={"event": "student_banners_query_failed"},
            )
            return []

    return {"student_banners": _memoized(request, "_student_banners", compute)}
