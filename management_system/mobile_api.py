"""JSON API for the native mobile client."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from io import BytesIO

from django.contrib.auth import authenticate
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count
from django.http import Http404, HttpResponse, HttpResponseRedirect, StreamingHttpResponse
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils import translation
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
import qrcode

from .academic_access import get_accessible_offering_or_403
from .forms import SignupDetailsForm
from . import graduation_gallery as gg
from .mobile_auth import (
    MobileBiometricError,
    MobilePushDeliveryInProgress,
    enroll_mobile_biometric,
    issue_mobile_session,
    clear_mobile_login_failures,
    normalize_mobile_installation_id,
    mobile_installation_conflict,
    mobile_login_rate_limited,
    normalize_language,
    revoke_other_account_biometric,
    revoke_mobile_biometric,
    require_mobile_session,
    revoke_mobile_session,
    record_mobile_login_failure,
    unlock_mobile_biometric,
)
from .mobile_http import json_api_response
from .mobile_otp import (
    OTP_RESEND_INTERVAL,
    MobileOtpError,
    request_mobile_otp,
    verify_mobile_otp,
)
from .mobile_versioning import (
    build_version_payload,
    enforce_app_version,
    request_client_version,
)
from .mobile_downloads import (
    download_policy_payload,
    enforce_download_purpose,
)
from .models import (
    PublicationStatus,
    Quiz,
    QuizSettings,
    LectureProgress,
    MobilePushDevice,
    AcademicYearLevel,
    GraduationGalleryItem,
    User,
    ViewingSession,
)
from .utils.client_identity import client_ip
from .utils.student_data import (
    PAGE_SIZE,
    notification_payload,
    page_metadata,
    student_calendar_data,
    student_course_data,
    student_courses_data,
    student_grades_queryset,
    student_lesson_data,
    student_notification_data,
    student_notifications_queryset,
    student_overview_data,
    student_profile_data,
    student_progress_data,
    student_quiz_data,
    student_quiz_statuses,
    unread_notification_count,
)
from .utils.validators import normalize_username
from .media_delivery import (
    MediaAccessError,
    build_manifest_playlist,
    create_viewing_session,
    open_book_document,
    resolve_audio_download,
    resolve_media_link,
    sign_session,
    valid_session_token,
)
from .progress_activity import ProgressHeartbeatError, apply_progress_heartbeat
from .storage_clients import CLOUD_CLIENT, bucket_name

from .quiz_attempts import quiz_snapshot_result, start_quiz_attempt, submit_answers
from .utils.helpers import build_scan_url, user_has_management_role


logger = logging.getLogger(__name__)

MEDIA_RESOURCE_URL_TTL = 3600


def _localized(request, message: str) -> str:
    with translation.override(normalize_language(request)):
        return _(message)


def _json_body(request) -> dict | None:
    try:
        payload = json.loads(request.body or b"{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _error(request, code: str, message: str, status: int, details: dict | None = None):
    error = {"code": code, "message": message}
    if details:
        error["details"] = details
    return json_api_response(request, {"error": error}, status=status)


def _mobile_installation_id(request, payload: dict) -> str | None:
    value = request.headers.get("X-Installation-ID")
    if value is None:
        value = payload.get("installation_id")
    return normalize_mobile_installation_id(value)


def _form_error(request, form, message: str, status: int = 400):
    fields = {
        name: [str(error) for error in errors]
        for name, errors in form.errors.items()
    }
    return json_api_response(
        request,
        {"error": {"code": "validation_error", "message": message, "field_errors": fields}},
        status=status,
    )


def _page_value(request, parameter: str = "page") -> int:
    try:
        return max(1, int(request.GET.get(parameter, "1")))
    except (TypeError, ValueError):
        return 1


def _paginated_payload(page_obj, items: list[dict]) -> dict:
    return {
        "items": items,
        "pagination": page_metadata(page_obj),
    }


@csrf_exempt
@require_POST
@enforce_app_version
def login(request):
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    username = payload.get("username")
    password = payload.get("password")
    remote_addr = client_ip(request)
    username = normalize_username(username) if isinstance(username, str) else ""
    username_key = username
    if mobile_login_rate_limited(username_key, remote_addr):
        logger.warning(
            "mobile login rate limited",
            extra={"event": "mobile_login_rate_limited", "attempted_username": username_key},
        )
        return _error(request, "authentication_rate_limited", _localized(request, "Too many login attempts. Try again later."), 429)
    if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
        record_mobile_login_failure(username_key, remote_addr)
        logger.warning(
            "mobile login failed",
            extra={"event": "mobile_login_failed", "attempted_username": username_key},
        )
        return _error(request, "invalid_credentials", _localized(request, "Invalid username or password."), 401)
    user = authenticate(request=request, username=username, password=password)
    if (
        user is None
        or not user.is_active
        or user.application_status != "active"
    ):
        record_mobile_login_failure(username_key, remote_addr)
        logger.warning(
            "mobile login failed",
            extra={"event": "mobile_login_failed", "attempted_username": username_key},
        )
        return _error(request, "invalid_credentials", _localized(request, "Invalid username or password."), 401)
    clear_mobile_login_failures(username_key, remote_addr)
    installation_id = payload.get("installation_id")
    if isinstance(installation_id, str) and mobile_installation_conflict(user, installation_id):
        logger.warning(
            "mobile login device conflict",
            extra={"event": "mobile_login_device_conflict", "user_id": user.pk},
        )
        return _error(request, "device_conflict", _localized(request, "This push device belongs to another account."), 409)
    revoke_other_account_biometric(
        user,
        normalize_mobile_installation_id(payload.get("biometric_installation_id")),
    )
    token, session = issue_mobile_session(
        user,
    )
    logger.info(
        "mobile login succeeded",
        extra={"event": "mobile_login_succeeded", "user_id": user.pk, "session_id": session.pk},
    )
    return json_api_response(request, {
        "token": token,
        "token_type": "Bearer",
        "expires_at": session.expires_at.isoformat(),
        "user": student_profile_data(user),
    })


@csrf_exempt
@require_POST
@enforce_app_version
def otp_request(request):
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    try:
        challenge = request_mobile_otp(
            payload.get("phone_number", ""),
            payload.get("installation_id", ""),
            client_ip(request),
        )
    except MobileOtpError as exc:
        logger.warning(
            "mobile OTP request failed",
            extra={"event": "mobile_otp_request_failed", "code": exc.code},
        )
        response = _error(
            request,
            exc.code,
            _localized(request, exc.message),
            exc.status,
            getattr(exc, "details", None),
        )
        if exc.retry_after is not None:
            response["Retry-After"] = str(exc.retry_after)
        return response
    logger.info(
        "mobile OTP requested",
        extra={"event": "mobile_otp_requested", "challenge_id": str(challenge.challenge_id)},
    )
    return json_api_response(
        request,
        {
            "status": "otp_sent",
            "challenge_id": str(challenge.challenge_id),
            "expires_at": challenge.expires_at.isoformat(),
            "delivery": "telegram",
            "retry_after_seconds": int(OTP_RESEND_INTERVAL.total_seconds()),
        },
        status=202,
    )


@csrf_exempt
@require_POST
@enforce_app_version
def otp_verify(request):
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    try:
        user = verify_mobile_otp(
            payload.get("challenge_id", ""),
            payload.get("otp", ""),
            payload.get("installation_id", ""),
            payload.get("phone_number", ""),
        )
    except MobileOtpError as exc:
        logger.warning(
            "mobile OTP verification failed",
            extra={"event": "mobile_otp_failed", "code": exc.code},
        )
        response = _error(
            request,
            exc.code,
            _localized(request, exc.message),
            exc.status,
            getattr(exc, "details", None),
        )
        if exc.retry_after is not None:
            response["Retry-After"] = str(exc.retry_after)
        return response
    revoke_other_account_biometric(
        user,
        normalize_mobile_installation_id(payload.get("biometric_installation_id")),
    )
    token, session = issue_mobile_session(user)
    logger.info(
        "mobile OTP verified",
        extra={"event": "mobile_otp_succeeded", "user_id": user.pk, "session_id": session.pk},
    )
    return json_api_response(
        request,
        {
            "token": token,
            "token_type": "Bearer",
            "expires_at": session.expires_at.isoformat(),
            "user": student_profile_data(user),
        },
    )


@csrf_exempt
@require_mobile_session
@require_POST
def logout(request):
    payload = _json_body(request) or {}
    installation_id = _mobile_installation_id(request, payload)
    if installation_id is None:
        return _error(
            request,
            "installation_required",
            _localized(request, "A device installation ID is required."),
            400,
        )
    try:
        revoked = revoke_mobile_session(request, installation_id)
    except MobilePushDeliveryInProgress:
        logger.warning(
            "mobile logout blocked by active push delivery",
            extra={"event": "mobile_logout_blocked", "user_id": request.user.pk, "reason": "push_delivery_in_progress"},
        )
        return _error(
            request,
            "push_delivery_in_progress",
            _localized(request, "A push notification is being sent to this device. Try logging out again shortly."),
            409,
        )
    if not revoked:
        return _error(request, "authentication_required", _("Authentication required."), 401)
    logger.info("mobile logout", extra={"event": "mobile_logout", "user_id": request.user.pk})
    return json_api_response(request, {"status": "logged_out"})


@csrf_exempt
@require_mobile_session
@require_POST
def biometric_enroll(request):
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    installation_id = _mobile_installation_id(request, payload)
    if installation_id is None:
        return _error(request, "installation_required", _localized(request, "A device installation ID is required."), 400)
    try:
        credential = enroll_mobile_biometric(request.user, installation_id)
    except MobileBiometricError as exc:
        logger.warning(
            "mobile biometric enroll failed",
            extra={"event": "mobile_biometric_failed", "user_id": request.user.pk, "code": exc.code},
        )
        return _error(request, exc.code, _localized(request, exc.message), exc.status)
    logger.info(
        "mobile biometric enrolled",
        extra={"event": "biometric_enrolled", "user_id": request.user.pk},
    )
    return json_api_response(
        request,
        {"status": "enrolled", "credential": credential},
    )


@csrf_exempt
@require_POST
@enforce_app_version
def biometric_unlock(request):
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    installation_id = _mobile_installation_id(request, payload)
    if installation_id is None:
        return _error(request, "installation_required", _localized(request, "A device installation ID is required."), 400)
    try:
        token, session, user = unlock_mobile_biometric(
            installation_id,
            payload.get("credential"),
            client_ip(request),
        )
    except MobileBiometricError as exc:
        logger.warning(
            "mobile biometric unlock failed",
            extra={"event": "mobile_biometric_failed", "code": exc.code},
        )
        return _error(request, exc.code, _localized(request, exc.message), exc.status)
    logger.info(
        "mobile biometric unlocked",
        extra={"event": "biometric_unlock_succeeded", "user_id": user.pk, "session_id": session.pk},
    )
    return json_api_response(
        request,
        {
            "token": token,
            "token_type": "Bearer",
            "expires_at": session.expires_at.isoformat(),
            "user": student_profile_data(user),
        },
    )


@csrf_exempt
@require_mobile_session
@require_http_methods(["DELETE"])
def biometric_revoke(request):
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    installation_id = _mobile_installation_id(request, payload)
    if installation_id is None:
        return _error(request, "installation_required", _localized(request, "A device installation ID is required."), 400)
    try:
        updated = revoke_mobile_biometric(request.user, installation_id)
    except MobileBiometricError as exc:
        logger.warning(
            "mobile biometric revoke failed",
            extra={"event": "mobile_biometric_failed", "user_id": request.user.pk, "code": exc.code},
        )
        return _error(request, exc.code, _localized(request, exc.message), exc.status)
    logger.info(
        "mobile biometric revoked",
        extra={"event": "biometric_revoked", "user_id": request.user.pk, "revoked_count": updated},
    )
    return json_api_response(request, {"status": "revoked", "updated": updated})


@require_http_methods(["GET"])
def app_version(request):
    """Public backend-controlled update check (no auth, never 426 itself)."""
    platform, client_code, client_name = request_client_version(request)
    if platform is None:
        return _error(
            request,
            "invalid_request",
            _localized(request, "Invalid request format."),
            400,
        )
    if client_code is None:
        return _error(
            request,
            "invalid_request",
            _localized(request, "Invalid request format."),
            400,
        )
    return json_api_response(
        request, build_version_payload(platform, client_code, client_name)
    )


@require_http_methods(["GET"])
def download_policy(request):
    """Public backend-controlled download switches (no auth)."""
    return json_api_response(request, download_policy_payload())


@require_mobile_session
@require_http_methods(["GET"])
def me(request):
    return json_api_response(request, {"user": student_profile_data(request.user)})


@require_mobile_session
@require_http_methods(["GET", "PATCH"])
@csrf_exempt
def profile(request):
    if request.method == "GET":
        return json_api_response(request, {"user": student_profile_data(request.user)})
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _("Invalid request format."), 400)
    new_password = payload.get("password")
    if new_password:
        current_password = payload.get("current_password")
        if (
            not isinstance(current_password, str)
            or not current_password
            or not request.user.check_password(current_password)
        ):
            return _error(
                request,
                "current_password_required",
                _("Enter your current password to set a new password."),
                400,
            )
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=request.user.pk)
        form = SignupDetailsForm(payload, instance=user)
        if not form.is_valid():
            return _form_error(request, form, _("Please correct the highlighted fields."))
        user = form.save()
    request.user = user
    return json_api_response(request, {"user": student_profile_data(user)})


@require_mobile_session
@require_http_methods(["GET"])
def profile_qr(request):
    if not request.user.qr_token:
        return _error(request, "qr_unavailable", _("The QR code is unavailable."), 404)
    qr_data = build_scan_url(request, request.user.qr_token)
    image = qrcode.make(qr_data)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    response = HttpResponse(buffer.getvalue(), content_type="image/png")
    response["Cache-Control"] = "private, no-store"
    return response


@require_mobile_session
@require_http_methods(["GET"])
def courses(request):
    language = normalize_language(request)
    page_obj, items = student_courses_data(
        request.user,
        language,
        _page_value(request),
        _page_value(request, "lesson_page"),
        _page_value(request, "quiz_page"),
    )
    return json_api_response(request, _paginated_payload(page_obj, items))


@require_mobile_session
@require_http_methods(["GET"])
def overview(request):
    return json_api_response(
        request,
        student_overview_data(
            request.user,
            normalize_language(request),
            _page_value(request),
        ),
    )


@require_mobile_session
@require_http_methods(["GET"])
def course_detail(request, offering_id):
    data = student_course_data(
        request.user,
        offering_id,
        normalize_language(request),
        _page_value(request, "lesson_page"),
        _page_value(request, "quiz_page"),
    )
    if data is None:
        return _error(request, "forbidden", _("You do not have access to this offering."), 403)
    return json_api_response(request, {"course": data})


@require_mobile_session
@require_http_methods(["GET"])
def lesson_detail(request, offering_id, lesson_id):
    data = student_lesson_data(request.user, offering_id, lesson_id)
    if data is None:
        return _error(request, "forbidden", _("You do not have access to this lesson."), 403)
    return json_api_response(request, {"lesson": data})


@require_mobile_session
@require_http_methods(["GET"])
def quiz_detail(request, offering_id, quiz_id):
    data = student_quiz_data(request.user, offering_id, quiz_id, normalize_language(request))
    if data is None:
        return _error(request, "forbidden", _("You do not have access to this quiz."), 403)
    return json_api_response(request, data)


@csrf_exempt
@require_mobile_session
@require_POST
def quiz_start(request, offering_id, quiz_id):

    try:
        offering = get_accessible_offering_or_403(
            request.user, offering_id, write=True, allow_management=True
        )
        if user_has_management_role(request.user):
            return _error(request, "forbidden", _localized(request, "You do not have access to start this quiz."), 403)
        quiz = Quiz.objects.get(
            pk=quiz_id,
            course_offering=offering,
            status=PublicationStatus.PUBLISHED,
        )
    except (Http404, PermissionDenied, Quiz.DoesNotExist):
        return _error(request, "forbidden", _localized(request, "You do not have access to this quiz."), 403)

    try:
        start_quiz_attempt(quiz.pk, request.user)
    except PermissionDenied as exc:
        return _error(request, "attempt_unavailable", str(exc), 409)
    data = student_quiz_data(request.user, offering_id, quiz.pk, normalize_language(request))
    if data is None:
        return _error(request, "forbidden", _localized(request, "You do not have access to this quiz."), 403)
    return json_api_response(request, data)


@require_mobile_session
@require_http_methods(["GET"])
def quiz_status(request, offering_id):
    data = student_quiz_statuses(request.user, offering_id)
    if data is None:
        return _error(request, "forbidden", _("You do not have access to this offering."), 403)
    return json_api_response(request, {"quizzes": data})


@csrf_exempt
@require_mobile_session
@require_POST
def quiz_submit(request, offering_id, quiz_id):
    if len(request.body) > 1100000:
        return _error(request, "invalid_request", _localized(request, "Invalid quiz answers."), 400)
    payload = _json_body(request)
    if payload is None or not isinstance(payload.get("answers"), (list, dict)):
        return _error(request, "invalid_request", _("Invalid quiz submission."), 400)
    # Mobile and web share the same finalization operation; only the JSON
    # parsing/response adapter lives here.

    try:
        offering = get_accessible_offering_or_403(
            request.user, offering_id, write=True, allow_management=True
        )
        quiz_filters = {"pk": quiz_id, "course_offering": offering}
        if not user_has_management_role(request.user):
            quiz_filters["status"] = PublicationStatus.PUBLISHED
        quiz = Quiz.objects.get(**quiz_filters)
    except (Http404, PermissionDenied, Quiz.DoesNotExist):
        return _error(request, "forbidden", _("You do not have access to this quiz."), 403)

    answers = payload["answers"]
    if isinstance(answers, dict):
        answer_rows = [{"id": key, "answer": value} for key, value in answers.items()]
    else:
        answer_rows = answers
    if len(answer_rows) > 500 or any(not isinstance(row, dict) for row in answer_rows):
        return _error(request, "invalid_request", _("Invalid quiz submission."), 400)

    normalized_answers = {}
    for row in answer_rows:
        question_id = row.get("id")
        if not str(question_id).isdigit():
            return _error(request, "invalid_request", _("Invalid quiz submission."), 400)
        answer = row.get("answer", "")
        if isinstance(answer, (dict, list)):
            answer = json.dumps(answer, ensure_ascii=False)
        normalized_answers[str(question_id)] = answer if isinstance(answer, str) else str(answer)

    try:
        grade = submit_answers(
            quiz.pk,
            request.user,
            normalized_answers,
            require_complete=QuizSettings.load().require_all_answers,
        )
    except PermissionDenied:
        return _error(request, "submission_closed", _("The quiz is closed or already submitted."), 400)
    except ValidationError as exc:
        return _error(request, "invalid_request", "; ".join(exc.messages), 400)
    return json_api_response(request, {
        "status": "submitted",
        "grade": {"total_grade": grade.total_grade, "submitted_at": grade.submitted_at},
    })


@require_mobile_session
@require_http_methods(["GET"])
def calendar(request):
    scope_param = request.GET.get("scope_id")
    if scope_param is not None and not scope_param.isdigit():
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    month = request.GET.get("month")
    if month is not None and (
        len(month) != 7
        or month[4] != "-"
        or not month[:4].isdigit()
        or not month[5:].isdigit()
    ):
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    try:
        data = student_calendar_data(
            request.user,
            normalize_language(request),
            int(scope_param) if scope_param is not None else None,
            month,
        )
    except ValueError:
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    if data is None:
        return _error(request, "forbidden", _localized(request, "You do not have access to this offering."), 403)
    return json_api_response(request, {"calendar": data})


@require_mobile_session
@require_http_methods(["GET"])
def progress(request):
    raw_ids = request.GET.get("offering_ids", "")
    offering_ids = None
    if raw_ids:
        values = raw_ids.split(",")
        if not values or any(not value.isdigit() for value in values):
            return _error(request, "invalid_request", _localized(request, "Invalid offering identifier."), 400)
        offering_ids = [int(value) for value in values]
    page_obj, items = student_progress_data(request.user, offering_ids, _page_value(request))
    return json_api_response(request, _paginated_payload(page_obj, items))


@require_mobile_session
@require_http_methods(["GET"])
def grades(request):
    page_obj = Paginator(student_grades_queryset(request.user), PAGE_SIZE).get_page(_page_value(request))
    items = [
        {
            "id": grade.pk,
            "quiz_id": grade.quiz_id,
            "quiz": grade.quiz.name,
            "offering_id": grade.quiz.course_offering_id,
            "course": grade.quiz.course_offering.course.name,
            "total_grade": grade.total_grade,
            "submitted_at": grade.submitted_at.isoformat(),
        }
        for grade in page_obj.object_list
    ]
    return json_api_response(request, _paginated_payload(page_obj, items))


@require_mobile_session
@require_http_methods(["GET"])
def notifications(request):
    page_obj, unread_count = student_notification_data(
        request.user, _page_value(request)
    )
    language = normalize_language(request)
    items = [notification_payload(row, language) for row in page_obj.object_list]
    result = _paginated_payload(page_obj, items)
    result["unread_count"] = unread_count
    return json_api_response(request, result)


@require_mobile_session
@require_http_methods(["GET"])
def notification_unread_count(request):
    return json_api_response(
        request, {"unread_count": unread_notification_count(request.user)}
    )


@csrf_exempt
@require_mobile_session
@require_POST
def notification_read(request, notification_id):
    with transaction.atomic():
        notification = (
            student_notifications_queryset(request.user)
            .select_for_update()
            .filter(pk=notification_id)
            .first()
        )
        if notification is None:
            return _error(request, "forbidden", _("You do not have access to this notification."), 403)
        if notification.read_at is None:
            notification.read_at = timezone.now()
            notification.save(update_fields=["read_at", "updated_at"])
    return json_api_response(request, {"status": "read", "notification_id": notification_id})


@csrf_exempt
@require_mobile_session
@require_POST
def notification_read_all(request):
    updated = student_notifications_queryset(request.user).filter(
        read_at__isnull=True
    ).update(read_at=timezone.now(), updated_at=timezone.now())
    return json_api_response(request, {"status": "read", "updated": updated})


@csrf_exempt
@require_mobile_session
@require_http_methods(["GET", "POST"])
def push_devices(request):
    if request.method == "GET":
        devices = MobilePushDevice.objects.filter(user=request.user).order_by("-last_seen_at", "-pk")
        return json_api_response(request, {"devices": [
            {"id": device.pk, "installation_id": device.installation_id, "platform": device.platform, "is_active": device.is_active}
            for device in devices
        ]})
    payload = _json_body(request)
    token = payload.get("expo_push_token") if payload else None
    installation_id = normalize_mobile_installation_id(
        payload.get("installation_id") if payload else None
    )
    platform = payload.get("platform") if payload else None
    language = normalize_language(request)
    if (
        (token is not None and (
            not isinstance(token, str)
            or not token.startswith("ExponentPushToken[")
            or len(token) > 255
        ))
        or installation_id is None
        or platform not in {MobilePushDevice.Platform.ANDROID, MobilePushDevice.Platform.IOS}
    ):
        return _error(request, "invalid_request", _("Invalid push-device registration."), 400)
    if mobile_installation_conflict(request.user, installation_id):
        return _error(request, "device_conflict", _("This push device belongs to another account."), 409)
    try:
        with transaction.atomic():
            conflicting_installation = MobilePushDevice.objects.select_for_update().filter(
                installation_id=installation_id,
            ).exclude(user=request.user).exists()
            if conflicting_installation:
                return _error(request, "device_conflict", _("This push device belongs to another account."), 409)
            existing_token = None
            if token is not None:
                existing_token = MobilePushDevice.objects.select_for_update().filter(expo_push_token=token).first()
                if existing_token and existing_token.user_id != request.user.pk:
                    return _error(request, "device_conflict", _("This push device belongs to another account."), 409)
            device = MobilePushDevice.objects.select_for_update().filter(
                user=request.user, installation_id=installation_id
            ).first()
            if device and existing_token and device.pk != existing_token.pk:
                return _error(request, "device_conflict", _("This push device belongs to another account."), 409)
            now = timezone.now()
            if device is None:
                if token is None:
                    # Opt-out: record the install as inactive with no push
                    # target. A NULL token never matches another row, so
                    # multiple opted-out installs coexist safely.
                    device = MobilePushDevice.objects.create(
                        user=request.user,
                        expo_push_token=None,
                        installation_id=installation_id,
                        platform=platform,
                        language=language,
                        is_active=False,
                        disabled_at=now,
                    )
                elif existing_token is None:
                    device = MobilePushDevice.objects.create(
                        user=request.user,
                        expo_push_token=token,
                        installation_id=installation_id,
                        platform=platform,
                        language=language,
                    )
                else:
                    # A same-account registration may rotate its installation ID.
                    device = existing_token
                    device.installation_id = installation_id
                    device.platform = platform
                    device.language = language
                    device.is_active = True
                    device.disabled_at = None
                    device.last_seen_at = now
                    device.save(update_fields=[
                        "user", "installation_id", "platform", "language", "is_active",
                        "disabled_at", "last_seen_at", "updated_at",
                    ])
            elif token is None:
                # The install declined notifications; keep ownership visible
                # without retaining a push target.
                device.expo_push_token = None
                device.platform = platform
                device.language = language
                device.is_active = False
                device.disabled_at = now
                device.last_seen_at = now
                device.save(update_fields=[
                    "expo_push_token", "platform", "language", "is_active",
                    "disabled_at", "last_seen_at", "updated_at",
                ])
            else:
                device.expo_push_token = token
                device.platform = platform
                device.language = language
                device.is_active = True
                device.disabled_at = None
                device.last_seen_at = now
                device.save(update_fields=["expo_push_token", "platform", "language", "is_active", "disabled_at", "last_seen_at", "updated_at"])
    except IntegrityError:
        return _error(request, "device_conflict", _("This push device belongs to another account."), 409)
    return json_api_response(request, {"device": {"id": device.pk, "installation_id": device.installation_id, "platform": device.platform, "is_active": device.is_active}})


@csrf_exempt
@require_mobile_session
@require_http_methods(["DELETE"])
def push_device_deactivate(request):
    installation_id = request.headers.get("X-Installation-ID")
    if not installation_id:
        payload = _json_body(request) or {}
        installation_id = payload.get("installation_id")
    if not isinstance(installation_id, str) or not installation_id:
        return _error(request, "invalid_request", _("Installation ID is required."), 400)
    updated = MobilePushDevice.objects.filter(
        user=request.user, installation_id=installation_id, is_active=True
    ).update(is_active=False, disabled_at=timezone.now(), updated_at=timezone.now())
    return json_api_response(request, {"status": "deactivated", "updated": updated})


@csrf_exempt
@require_mobile_session
@require_POST
def media_session(request, offering_id, lesson_id, file_index):
    try:
        media = resolve_media_link(
            user=request.user,
            offering_id=offering_id,
            lesson_id=lesson_id,
            file_index=file_index,
            allowed_types=("video", "audio"),
        )
    except MediaAccessError as exc:
        if exc.code == "forbidden":
            return _error(request, "forbidden", _("You do not have access to this lesson."), 403)
        if exc.code == "not_found":
            return _error(request, "forbidden", _("You do not have access to this lesson."), 403)
        return _error(request, "invalid_media", _("Invalid media file."), 400)
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _localized(request, "Invalid request format."), 400)
    # Keep heartbeat sequences isolated per player/tab, including token refresh.
    session = create_viewing_session(
        request.user,
        media.lesson,
        media.part_id,
        mobile_session=request.mobile_session,
        media_key=media.media_key,
    )
    progress_row = LectureProgress.objects.filter(
        student=request.user, lesson=media.lesson, part_id=media.part_id
    ).values("percent", "last_position_seconds").first()
    progress_percent = int(progress_row["percent"] or 0) if progress_row else 0
    resume_seconds = int(progress_row["last_position_seconds"] or 0) if progress_row else 0
    return json_api_response(request, {
        "session_id": session.session_id,
        "token": sign_session(
            session.session_id,
            session.expires_at,
            audience="mobile",
            mobile_session_id=request.mobile_session.pk,
        ),
        "media_audience": "mobile",
        "expires_at": session.expires_at.isoformat(),
        "manifest_url": request.build_absolute_uri(reverse("mobile-v1:media-manifest", kwargs={"offering_id": offering_id, "lesson_id": lesson_id, "file_index": file_index})),
        "progress_percent": max(0, min(int(progress_percent), 100)),
        "resume_seconds": max(0, resume_seconds),
    })


@require_http_methods(["GET"])
def media_manifest(request, offering_id, lesson_id, file_index):
    session_id = request.GET.get("session_id", "")
    token = request.GET.get("token", "")
    if not session_id or not token:
        return _error(request, "viewing_session_required", _("Viewing session is required."), 401)
    session = ViewingSession.objects.filter(
        session_id=session_id,
    ).select_related("student", "mobile_session").first()
    if (
        session is None
        or session.access_channel != ViewingSession.AccessChannel.MOBILE
        or session.mobile_session_id is None
        or session.mobile_session.revoked_at is not None
        or session.mobile_session.expires_at <= timezone.now()
        or not session.student.is_active
        or session.student.application_status != "active"
    ):
        return _error(request, "viewing_session_required", _("Viewing session is required."), 401)
    if session.ended_at is not None or timezone.now() >= session.expires_at:
        return _error(request, "viewing_session_expired", _("Viewing session expired."), 401)
    if not valid_session_token(
        token,
        session,
        audience="mobile",
        mobile_session_id=session.mobile_session_id,
    ):
        return _error(request, "invalid_viewing_session", _("Invalid viewing session token."), 403)
    request.user = session.student
    request.media_audience = "mobile"
    try:
        media = resolve_media_link(
            user=session.student,
            offering_id=offering_id,
            lesson_id=lesson_id,
            file_index=file_index,
            allowed_types=("video", "audio"),
        )
    except MediaAccessError as exc:
        if exc.code in {"forbidden", "not_found"}:
            return _error(request, "forbidden", _("You do not have access to this lesson."), 403)
        return _error(request, "invalid_viewing_session", _("The viewing session is invalid."), 403)
    if (
        session.lesson_id != media.lesson.pk
        or session.part_id != media.part_id
        or (session.media_key and session.media_key != media.media_key)
    ):
        return _error(request, "invalid_viewing_session", _("The viewing session is invalid."), 403)
    # The signed viewing session is the media credential. Native HLS requests
    # must not carry the mobile bearer token to the segment endpoint.
    try:
        playlist = build_manifest_playlist(
            user=session.student,
            media=media,
            session=session,
            audience="mobile",
            cloud_client=CLOUD_CLIENT,
            bucket_name=bucket_name,
        )
    except MediaAccessError as exc:
        if exc.code == "expired":
            return _error(request, "viewing_session_expired", _("Viewing session expired."), 401)
        if exc.code == "forbidden":
            return _error(request, "invalid_viewing_session", _("The viewing session is invalid."), 403)
        return _error(request, "media_unavailable", _("The media is unavailable."), 404)
    response = HttpResponse(playlist, content_type="application/vnd.apple.mpegurl")
    response["Cache-Control"] = "private, no-store"
    return response


@require_mobile_session
@require_http_methods(["GET"])
def lesson_audio(request, offering_id, lesson_id):
    try:
        file_index = int(request.GET.get("file_index", "-1"))
    except (TypeError, ValueError):
        return _error(request, "invalid_media", _("Invalid media file."), 400)
    try:
        media = resolve_media_link(
            user=request.user,
            offering_id=offering_id,
            lesson_id=lesson_id,
            file_index=file_index,
            allowed_types=("audio",),
        )
    except MediaAccessError as exc:
        if exc.code in {"forbidden", "not_found"}:
            return _error(request, "forbidden", _("You do not have access to this lesson."), 403)
        return _error(request, "invalid_media", _("Invalid audio file."), 400)
    try:
        download = resolve_audio_download(
            media=media,
            cloud_client=CLOUD_CLIENT,
            bucket_name=bucket_name,
        )
    except MediaAccessError as exc:
        if exc.code == "unavailable":
            return _error(request, "audio_unavailable", _("Audio download is temporarily unavailable."), 503)
        return _error(request, "invalid_media", _("Invalid audio file."), 400)
    response = HttpResponseRedirect(download.url)
    response["Cache-Control"] = "private, no-store"
    return response


@require_mobile_session
@require_http_methods(["GET"])
def lesson_media_resource(request, offering_id, lesson_id, file_index):
    """Issue a short-lived read URL for an authorized audio file.

    The returned URL is a temporary capability. The mobile client must keep it
    only in memory and must not forward its bearer token to the storage host.
    """
    try:
        media = resolve_media_link(
            user=request.user,
            offering_id=offering_id,
            lesson_id=lesson_id,
            file_index=file_index,
            allowed_types=("audio",),
        )
    except MediaAccessError as exc:
        if exc.code in {"forbidden", "not_found"}:
            return _error(request, "forbidden", _localized(request, "You do not have access to this lesson."), 403)
        return _error(request, "invalid_media", _localized(request, "Invalid media file."), 400)

    blocked = enforce_download_purpose(request)
    if blocked is not None:
        return blocked

    try:
        download = resolve_audio_download(
            media=media,
            cloud_client=CLOUD_CLIENT,
            bucket_name=bucket_name,
            expires_in=MEDIA_RESOURCE_URL_TTL,
        )
    except MediaAccessError as exc:
        if exc.code == "invalid_media":
            return _error(request, "invalid_media", _localized(request, "Invalid media file."), 400)
        return _error(
            request,
            "audio_unavailable",
            _localized(request, "Audio download is temporarily unavailable."),
            503,
        )
    if not isinstance(download.url, str) or not download.url.startswith("https://"):
        return _error(request, "media_unavailable", _localized(request, "The media is unavailable."), 503)
    result = json_api_response(request, {
        "url": download.url,
        "expires_at": (timezone.now() + timedelta(seconds=MEDIA_RESOURCE_URL_TTL)).isoformat(),
        "media_type": "audio/mpeg",
    })
    result["Cache-Control"] = "private, no-store"
    return result


@require_mobile_session
@require_http_methods(["GET"])
def lesson_book_document(request, offering_id, lesson_id, file_index):
    """Range-stream one authorized PDF without exposing an object-store URL."""
    try:
        media = resolve_media_link(
            user=request.user,
            offering_id=offering_id,
            lesson_id=lesson_id,
            file_index=file_index,
            allowed_types=("book",),
        )
    except MediaAccessError as exc:
        if exc.code in {"forbidden", "not_found"}:
            return _error(request, "forbidden", _localized(request, "You do not have access to this lesson."), 403)
        return _error(request, "invalid_media", _localized(request, "Invalid media file."), 400)

    # The online reader sends no purpose, so reading keeps working while
    # in-app saves are disabled. The app marks offline-library saves with
    # ``purpose=in_app``.
    blocked = enforce_download_purpose(request)
    if blocked is not None:
        return blocked

    try:
        document = open_book_document(
            media=media,
            range_header=request.headers.get("Range", ""),
            cloud_client=CLOUD_CLIENT,
            bucket_name=bucket_name,
        )
    except MediaAccessError as exc:
        if exc.code == "invalid_range":
            return _error(request, "invalid_range", _localized(request, "Invalid media file."), 400)
        if exc.code == "range_not_satisfiable":
            return HttpResponse(status=416)
        return _error(
            request,
            "media_unavailable",
            _localized(request, "The media is unavailable."),
            503,
        )

    body = document.body

    def stream_chunks():
        try:
            yield from body.iter_chunks(chunk_size=64 * 1024)
        finally:
            body.close()

    response = StreamingHttpResponse(
        stream_chunks(),
        status=document.status_code,
        content_type=document.content_type,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Accept-Ranges"] = document.accept_ranges
    response["Content-Disposition"] = "inline"
    if document.content_length is not None:
        response["Content-Length"] = str(document.content_length)
    if document.content_range:
        response["Content-Range"] = document.content_range
    return response


def _call_existing_progress(request, lesson_id=None, offering_id=None):
    payload = _json_body(request)
    if payload is None:
        return _error(request, "invalid_request", _("Invalid request format."), 400)
    session_id = payload.get("session_id")
    viewing_token = payload.get("viewing_token")
    if not isinstance(viewing_token, str) or not viewing_token:
        return _error(request, "viewing_session_required", _("Viewing session is required."), 401)
    session = ViewingSession.objects.select_related("lesson__course_offering").filter(
        session_id=session_id,
        student=request.user,
        access_channel=ViewingSession.AccessChannel.MOBILE,
        mobile_session=request.mobile_session,
    ).first()
    if session is None or (lesson_id is not None and session.lesson_id != lesson_id) or (
        offering_id is not None and session.lesson.course_offering_id != offering_id
    ):
        return _error(request, "forbidden", _("You do not have access to this viewing session."), 403)
    if not valid_session_token(
        viewing_token,
        session,
        audience="mobile",
        mobile_session_id=request.mobile_session.pk,
        allow_expired=True,
    ):
        return _error(request, "forbidden", _("You do not have access to this viewing session."), 403)
    try:
        result = apply_progress_heartbeat(
            user=request.user,
            payload=payload,
            cloud_client=CLOUD_CLIENT,
            bucket_name=bucket_name,
            allow_management=True,
            session=session,
        )
    except ProgressHeartbeatError as exc:
        status = {
            "unauthenticated": 401,
            "forbidden": 403,
            "expired": 403,
            "session_not_found": 404,
            "media_unavailable": 503,
            "ack_too_large": 500,
        }.get(exc.code, 400)
        return _error(request, "progress_failed", _("Progress could not be saved."), status)
    return json_api_response(request, result.as_payload())


@csrf_exempt
@require_mobile_session
@require_POST
def lesson_progress(request, offering_id, lesson_id):
    return _call_existing_progress(request, lesson_id, offering_id)


@require_mobile_session
@require_http_methods(["GET"])
def galleries(request):
    """List graduation albums the bearer may view (newest year first)."""
    scopes = gg.graduation_scopes_for_user(request.user).annotate(
        items_count=Count("gallery_items")
    ).filter(items_count__gt=0)
    page_obj = Paginator(scopes, PAGE_SIZE).get_page(_page_value(request))
    albums = page_obj.object_list
    covers = gg.album_covers([scope.pk for scope in albums])
    items = []
    for scope in albums:
        cover = covers.get(scope.pk)
        cover_url = gg.gallery_file_url(cover.display_key) if cover is not None else None
        items.append(
            {
                "scope_id": scope.pk,
                "academic_year": scope.academic_year.name,
                "academic_year_id": scope.academic_year_id,
                "level": scope.level.display_name,
                "level_id": scope.level_id,
                "level_ordering": scope.level.ordering,
                "items_count": scope.items_count,
                "cover": {"display_url": cover_url, "kind": getattr(cover, "kind", "image")} if cover is not None else None,
            }
        )
    return json_api_response(request, _paginated_payload(page_obj, items))


@require_mobile_session
@require_http_methods(["GET"])
def gallery_items(request, scope_id: int):
    """List paginated items of one graduation album."""
    scope = AcademicYearLevel.objects.select_related("academic_year", "level").filter(pk=scope_id).first()
    if scope is None:
        return _error(request, "not_found", _("Gallery not found."), 404)
    if not gg.gallery_has_access(request.user, scope):
        return _error(request, "forbidden", _("You do not have access to this gallery."), 403)
    queryset = GraduationGalleryItem.objects.filter(academic_year_level=scope).order_by("-created_at", "-pk")
    page_obj = Paginator(queryset, PAGE_SIZE).get_page(_page_value(request))
    rows = []
    for row in page_obj.object_list:
        display_url, download_url = gg.gallery_item_urls(row)
        rows.append(
            {
                "id": row.pk,
                "kind": row.kind,
                "display_url": display_url,
                "download_url": download_url,
                "width": row.width,
                "height": row.height,
                "created_at": row.created_at.isoformat(),
            }
        )
    return json_api_response(
        request,
        {
            "scope": {
                "scope_id": scope.pk,
                "academic_year": scope.academic_year.name,
                "level": scope.level.display_name,
            },
            **_paginated_payload(page_obj, rows),
        },
    )


@csrf_exempt
@require_mobile_session
@require_POST
def quiz_snapshot_save(request, offering_id, quiz_id):
    if len(request.body) > 1100000:
        return _error(request, "invalid_request", _localized(request, "Invalid quiz answers."), 400)
    payload = _json_body(request)
    if payload is None or not isinstance(payload, dict):
        return _error(request, "invalid_request", _localized(request, "Invalid quiz answers."), 400)
    reconcile = payload.get("reconcile") is True
    try:
        offering = get_accessible_offering_or_403(
            request.user,
            offering_id,
            write=not reconcile,
            allow_management=True,
        )
        quiz = Quiz.objects.get(
            pk=quiz_id,
            course_offering=offering,
            status=PublicationStatus.PUBLISHED,
        )
    except (Http404, PermissionDenied, Quiz.DoesNotExist):
        return _error(request, "forbidden", _localized(request, "You do not have access to this quiz."), 403)
    try:
        return json_api_response(
            request,
            quiz_snapshot_result(quiz=quiz, user=request.user, payload=payload),
        )
    except ValidationError as exc:
        status = 409 if getattr(exc, "code", None) == "snapshot_conflict" else 400
        return _error(request, "invalid_request", "; ".join(exc.messages), status)
    except (ValueError, TypeError, UnicodeDecodeError):
        return _error(request, "invalid_request", _localized(request, "Invalid quiz answers."), 400)
