"""HTTP boundary for direct browser-to-R2 file transfers.

Only authorization is exposed as an endpoint: the browser PUTs the bytes to the
presigned private key, and the owning view finalizes the capability inside the
form POST that already carries the domain validation and transaction. There is
no second generic upload endpoint.
"""

from __future__ import annotations

import hashlib
import json
import logging

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from .direct_uploads import (
    APPLICANT_UPLOAD_TTL_SECONDS,
    PURPOSE_LIMITS,
    DirectUploadError,
    authorize_direct_upload,
    discard_direct_upload,
    upload_limits_by_purpose,
)
from .models import DirectUploadAuthorization, User
from .cache import cache_available
from .utils.application_uploads import APPLICATION_DOCUMENT_FIELDS
from .utils.client_identity import client_ip
from .utils.decorators import (
    can_manage_academic_setup,
    can_manage_announcements,
    can_manage_content,
)

logger = logging.getLogger(__name__)

# A signup visitor is not signed in yet, so the document authorization cannot be
# bound to an account. It is bound to the browser session instead and bounded by
# a per-session and a per-IP counter, because that route has no login gate.
APPLICANT_CAPABILITY_LIMIT = 8
APPLICANT_IP_LIMIT = 30
APPLICANT_IP_WINDOW_SECONDS = 60 * 60
APPLICANT_CAPABILITY_TTL_SECONDS = 3600
APPLICANT_SESSION_PREFIX = "direct-upload-applicant:"

ADMIN_PURPOSES = {
    DirectUploadAuthorization.Purpose.APK,
    DirectUploadAuthorization.Purpose.HISTORICAL_INTAKE,
    DirectUploadAuthorization.Purpose.LEGACY_USER_CSV,
}
ANNOUNCEMENT_PURPOSES = {DirectUploadAuthorization.Purpose.TELEGRAM_ATTACHMENT}
CONTENT_PURPOSES = {DirectUploadAuthorization.Purpose.QUIZ_JSON}


def _error(code: str, message: str, status: int = 400) -> JsonResponse:
    response = JsonResponse({"error": message, "code": code}, status=status)
    response["Cache-Control"] = "private, no-store"
    return response


def _payload(request) -> dict:
    try:
        payload = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DirectUploadError("invalid_payload", _("Invalid request format.")) from exc
    if not isinstance(payload, dict):
        raise DirectUploadError("invalid_payload", _("Invalid request format."))
    return payload


def _document_target(user, requested_target) -> str:
    """Bind a document upload to the acting account or an authorized subject."""

    if requested_target in (None, "", "self"):
        if not user.pk:
            raise DirectUploadError("forbidden", _("Sign in to upload this file."), )
        return f"user:{user.pk}"
    try:
        target_id = int(requested_target)
    except (TypeError, ValueError) as exc:
        raise DirectUploadError("invalid_target", _("Invalid upload target.")) from exc
    if target_id == user.pk:
        return f"user:{target_id}"
    if not (can_manage_academic_setup(user) or can_manage_content(user)):
        raise DirectUploadError("forbidden", _("You cannot upload files for this account."))
    if not User.objects.filter(pk=target_id).exists():
        raise DirectUploadError("invalid_target", _("Invalid upload target."))
    return f"user:{target_id}"


def applicant_session_digest(request) -> str:
    """Bind a pre-account capability to this browser session."""

    if not request.session.session_key:
        request.session.create()
    session_key = request.session.session_key or ""
    if not session_key:
        return ""
    return hashlib.sha256(
        f"{APPLICANT_SESSION_PREFIX}{session_key}".encode("utf-8")
    ).hexdigest()[:32]


def _bump_counter(key: str, timeout: int) -> int:
    """Increment a cache counter; the caller has already checked availability."""
    if cache.add(key, 1, timeout=timeout):
        return 1
    count = cache.incr(key)
    if count is None:
        # A race or a backend hiccup: fall back to an explicit read/write.
        count = int(cache.get(key) or 0) + 1
        cache.set(key, count, timeout=timeout)
    return int(count)


def _applicant_capability_allowed(digest: str, request) -> bool:
    """Count capabilities per session and per IP; fail closed on a cache outage."""

    if not cache_available():
        return False
    session_key = f"direct_upload:applicant:{digest}"
    ip_key = f"direct_upload:applicant:ip:{client_ip(request) or 'unknown'}"
    try:
        if int(cache.get(session_key) or 0) >= APPLICANT_CAPABILITY_LIMIT:
            return False
        if int(cache.get(ip_key) or 0) >= APPLICANT_IP_LIMIT:
            return False
        if _bump_counter(session_key, APPLICANT_CAPABILITY_TTL_SECONDS) > APPLICANT_CAPABILITY_LIMIT:
            return False
        if _bump_counter(ip_key, APPLICANT_IP_WINDOW_SECONDS) > APPLICANT_IP_LIMIT:
            return False
    except Exception:  # noqa: BLE001 - the anonymous path fails closed
        logger.warning("applicant upload counter unavailable")
        return False
    return True


def _authorize_applicant_document(request):
    """Authorize one signup document for a visitor without an account yet."""

    try:
        payload = _payload(request)
        purpose = DirectUploadAuthorization.Purpose(payload.get("purpose"))
    except ValueError:
        return _error(
            "unsupported_purpose", _("This upload purpose is not supported."), status=400
        )
    except DirectUploadError as exc:
        return _error(exc.code, exc.message, status=400)
    if purpose != DirectUploadAuthorization.Purpose.APPLICATION_DOCUMENT:
        return _error("unauthenticated", _("Authentication required."), status=401)
    document_type = str(payload.get("document_type") or "").strip()
    if document_type not in APPLICATION_DOCUMENT_FIELDS:
        return _error(
            "invalid_document_type", _("Choose which document this file is."), status=400
        )
    digest = applicant_session_digest(request)
    if not digest:
        return _error("unauthenticated", _("Authentication required."), status=401)
    if not cache_available():
        return _error(
            "unavailable",
            _("Uploads are temporarily unavailable. Submit the form with the file instead."),
            status=503,
        )
    if not _applicant_capability_allowed(digest, request):
        return _error(
            "rate_limited",
            _("Too many uploads from this browser. Try again later."),
            status=429,
        )
    try:
        grant = authorize_direct_upload(
            actor=None,
            purpose=purpose,
            target=f"applicant:{digest}",
            filename=str(payload.get("filename") or ""),
            size=payload.get("size"),
            content_type=str(payload.get("content_type") or ""),
            metadata={
                "document_type": document_type,
                "applicant_session": digest,
            },
            ttl_seconds=APPLICANT_UPLOAD_TTL_SECONDS,
        )
    except DirectUploadError as exc:
        status = 413 if exc.code == "file_too_large" else 400
        return _error(exc.code, exc.message, status=status)
    response = JsonResponse(
        {
            "token": grant.token,
            "upload_url": grant.upload_url,
            "key": grant.staging_key,
            "expires_at": grant.expires_at,
            "max_bytes": grant.max_bytes,
            "content_types": list(grant.content_types),
            "extensions": list(grant.extensions),
            "audio_seconds": grant.audio_seconds,
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response


def body_upload_rejection(request, fields: tuple[str, ...] | list[str]) -> str | None:
    """Return the refusal message when a body file arrives on a migrated form.

    Only signup keeps a no-JavaScript body path. Every other migrated caller
    uploads directly to storage, so a body file there is a stale client and is
    refused with an actionable message instead of being silently ignored.
    """

    for field in fields:
        if request.FILES.get(field) is not None:
            return _("Reload the page with JavaScript enabled and attach the file again.")
    return None


@require_POST
def direct_upload_authorize(request):
    """Create one bounded capability for an exact private staging key."""

    if not request.user.is_authenticated:
        return _authorize_applicant_document(request)
    user = request.user
    try:
        payload = _payload(request)
        try:
            purpose = DirectUploadAuthorization.Purpose(payload.get("purpose"))
        except ValueError as exc:
            raise DirectUploadError(
                "unsupported_purpose", _("This upload purpose is not supported.")
            ) from exc
        if purpose in ADMIN_PURPOSES and not can_manage_academic_setup(user):
            return _error("forbidden", _("You cannot upload this file here."), status=403)
        if purpose in ANNOUNCEMENT_PURPOSES and not can_manage_announcements(user):
            return _error("forbidden", _("You cannot upload this file here."), status=403)
        if purpose in CONTENT_PURPOSES and not can_manage_content(user):
            return _error("forbidden", _("You cannot upload this file here."), status=403)

        metadata: dict = {}
        if purpose == DirectUploadAuthorization.Purpose.APPLICATION_DOCUMENT:
            document_type = str(payload.get("document_type") or "").strip()
            if document_type not in APPLICATION_DOCUMENT_FIELDS:
                raise DirectUploadError(
                    "invalid_document_type", _("Choose which document this file is.")
                )
            metadata["document_type"] = document_type
            target = _document_target(user, payload.get("target"))
        elif purpose == DirectUploadAuthorization.Purpose.SUPPORT_ATTACHMENT:
            target = f"user:{user.pk}"
        elif purpose in ADMIN_PURPOSES or purpose in CONTENT_PURPOSES or purpose in ANNOUNCEMENT_PURPOSES:
            target = f"manager:{user.pk}"
        else:
            raise DirectUploadError(
                "unsupported_purpose", _("This upload purpose is not supported.")
            )

        grant = authorize_direct_upload(
            actor=user,
            purpose=purpose,
            target=target,
            filename=str(payload.get("filename") or ""),
            size=payload.get("size"),
            content_type=str(payload.get("content_type") or ""),
            metadata=metadata,
        )
    except DirectUploadError as exc:
        status = 413 if exc.code == "file_too_large" else 403 if exc.code == "forbidden" else 400
        return _error(exc.code, exc.message, status=status)
    except ValidationError as exc:
        return _error("validation_error", " ".join(exc.messages), status=400)
    response = JsonResponse(
        {
            "token": grant.token,
            "upload_url": grant.upload_url,
            "key": grant.staging_key,
            "expires_at": grant.expires_at,
            "max_bytes": grant.max_bytes,
            "content_types": list(grant.content_types),
            "extensions": list(grant.extensions),
            "audio_seconds": grant.audio_seconds,
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response


@require_POST
def direct_upload_discard(request):
    """Remove one pending capability and its staged object."""

    try:
        payload = _payload(request)
    except DirectUploadError as exc:
        return _error(exc.code, exc.message, status=400)
    token = str(payload.get("token") or "").strip()
    if not token:
        return _error("invalid_payload", _("Invalid request format."), status=400)
    try:
        if request.user.is_authenticated:
            discard_direct_upload(actor=request.user, token=token)
        else:
            digest = applicant_session_digest(request)
            if not digest:
                return _error("unauthenticated", _("Authentication required."), status=401)
            discard_direct_upload(actor=None, token=token, applicant_session=digest)
    except DirectUploadError as exc:
        return _error(exc.code, exc.message, status=400)
    response = JsonResponse({"ok": True})
    response["Cache-Control"] = "private, no-store"
    return response


@require_GET
def direct_upload_limits(request):
    """Return the server-owned hard limits so pickers can label them truthfully."""

    if not request.user.is_authenticated:
        return _error("unauthenticated", _("Authentication required."), status=401)
    limits = []
    for purpose in DirectUploadAuthorization.Purpose.values:
        if purpose in ADMIN_PURPOSES and not can_manage_academic_setup(request.user):
            continue
        if purpose in ANNOUNCEMENT_PURPOSES and not can_manage_announcements(request.user):
            continue
        if purpose in CONTENT_PURPOSES and not can_manage_content(request.user):
            continue
        for entry in upload_limits_by_purpose(purpose):
            limits.append({"purpose": purpose, **entry})
    response = JsonResponse({"limits": limits})
    response["Cache-Control"] = "private, no-store"
    return response



__all__ = [
    "PURPOSE_LIMITS",
    "direct_upload_authorize",
    "direct_upload_limits",
]
