"""Small X-Key API for driving the existing media pipeline.

One create call owns one draft lecture and one media job per source file, so a
lecture may be uploaded as one or two video parts through the same flow.
"""

from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import uuid
from functools import wraps
from typing import Any, Callable

import redis
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from .media_processing import (
    PUBLICATION_ERROR_CODES,
    MediaProcessingPhase,
    MediaProcessingStatus,
    MediaProcessingError,
    automation_part_id,
    canonical_academic_media_folder,
    claim_attachment_retry,
    is_automation_job,
    is_retryable_failed_job,
    publish_automation_lesson,
    queue_verified_job,
    safe_output_base_name,
    schedule_attachment_retry_after_commit,
    schedule_media_job_after_commit,
    validate_requested_folder,
    validate_source_descriptor,
)
from .media_storage import (
    ERR_STAGING_ETAG_MISMATCH,
    ERR_STAGING_FILENAME,
    ERR_STAGING_INCOMPLETE,
    ERR_STAGING_KEY,
    ERR_STAGING_MISSING,
    ERR_STAGING_SIZE_MISMATCH,
    MediaStorageError,
    STAGING_UPLOAD_URL_TTL_SECONDS,
    build_staging_key,
    content_type_for_key,
    create_staging_upload_url,
)
from .models import (
    AcademicYearLevelMeeting,
    Lesson,
    MediaAttachmentStatus,
    MediaCleanupStatus,
    MediaProcessingJob,
    PublicationStatus,
    User,
)
from .storage_coordination import reserve_media_output_folder
from .utils.decorators import can_manage_content
from .utils.client_identity import client_ip


MAX_JSON_BYTES = 64 * 1024
MAX_TEXT_LENGTH = 255
MAX_LECTURE_FILES = 2
NEXT_POLL = "poll"
NEXT_RETRY = "retry"
NEXT_RETRY_ATTACHMENT = "retry_attachment"
NEXT_PUBLISH = "publish"
NEXT_DELETE = "delete_local_source"
NEXT_OPERATOR = "operator_review"
AUTH_FAILURE_WINDOW_SECONDS = 60
AUTH_FAILURE_LIMIT = 20
logger = logging.getLogger(__name__)


class AutomationApiError(Exception):
    def __init__(self, error_code: str, status: int):
        super().__init__(error_code)
        self.error_code = error_code
        self.status = status


def _error(error_code: str, status: int) -> JsonResponse:
    return JsonResponse({"error_code": error_code}, status=status)


def _failed_auth_is_rate_limited(request) -> bool:
    """Throttle failed key attempts with the validated client identity."""
    ip_address = client_ip(request) or "unknown"
    cache_key = f"automation-auth-failure:{ip_address}"
    try:
        if cache.add(cache_key, 1, timeout=AUTH_FAILURE_WINDOW_SECONDS):
            count = 1
        else:
            count = cache.incr(cache_key)
        return count > AUTH_FAILURE_LIMIT
    except Exception:
        logger.warning("automation auth limiter unavailable; failing closed")
        return True


def _automation_authentication_error(request) -> JsonResponse | None:
    configured = str(getattr(settings, "AUTOMATION_API_KEY", "") or "")
    if not configured or len(configured) < 32:
        return _error("automation_not_configured", 503)
    supplied = request.META.get("HTTP_X_KEY")
    # compare_digest raises TypeError on non-ASCII str, which would escape as a
    # 409 and skip the failed-auth limiter. Treat it as an ordinary bad key.
    valid = (
        isinstance(supplied, str)
        and bool(supplied)
        and "," not in supplied
        and supplied.isascii()
        and hmac.compare_digest(supplied, configured)
    )
    if not valid:
        if _failed_auth_is_rate_limited(request):
            return _error("rate_limited", 429)
        return _error("authentication_required", 401)
    if not settings.DEBUG and not request.is_secure():
        return _error("https_required", 400)
    return None


def automation_key_required(view: Callable) -> Callable:
    """Authenticate only the exact configured X-Key header before the view."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        authentication_error = _automation_authentication_error(request)
        if authentication_error is not None:
            return authentication_error
        return view(request, *args, **kwargs)

    return wrapper


def automation_endpoint(method: str) -> Callable:
    """Apply the machine-only auth, CSRF, method, and JSON error boundary."""
    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def method_guard(request, *args, **kwargs):
            if request.method != method:
                return _error("method_not_allowed", 405)
            return view(request, *args, **kwargs)

        authenticated_view = automation_key_required(method_guard)

        @csrf_exempt
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            try:
                return authenticated_view(request, *args, **kwargs)
            except Exception as exc:
                logger.error(
                    "automation_api_failed",
                    extra={
                        "automation_method": request.method,
                        "automation_route": f"{view.__module__}.{view.__name__}",
                        "exception_type": type(exc).__name__,
                    },
                )
                return _error("operator_review", 409)

        return wrapper

    return decorator


def _parse_json(request, *, allow_empty: bool = False) -> dict[str, Any]:
    if len(request.body or b"") > MAX_JSON_BYTES:
        raise AutomationApiError("invalid_lecture", 400)
    if not request.body and allow_empty:
        return {}
    try:
        payload = json.loads(request.body or b"")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise AutomationApiError("invalid_lecture", 400) from exc
    if not isinstance(payload, dict):
        raise AutomationApiError("invalid_lecture", 400)
    return payload


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT_LENGTH:
        raise AutomationApiError("invalid_lecture", 400)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise AutomationApiError("invalid_lecture", 400)
    return value.strip()


def _parse_date(value: Any) -> dt.date:
    if (
        not isinstance(value, str)
        or len(value) != 10
        or value[4] != "-"
        or value[7] != "-"
    ):
        raise AutomationApiError("invalid_date", 400)
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise AutomationApiError("invalid_date", 400) from exc


def _event_values(
    meeting: AcademicYearLevelMeeting,
    *,
    live_streaming_enabled: bool = False,
) -> dict[str, Any]:
    scope = meeting.academic_year_level
    live_schedule = getattr(meeting, "live_schedule", None)
    return {
        "course": meeting.course_offering.course.name,
        "academic_year": scope.academic_year.name,
        "level": scope.level.display_name,
        # Keep the original display fields above stable while adding exact IDs
        # and the explicit live source assignment for recorder discovery.
        "date": meeting.meeting_date.isoformat(),
        "meeting_id": str(meeting.pk),
        "offering_id": meeting.course_offering_id,
        "live_lecture": (
            {
                "room": live_schedule.room,
                "channel": live_schedule.channel,
                "intended_parts": list(live_schedule.intended_parts or []),
            }
            if live_schedule is not None
            else None
        ),
        "live_streaming_enabled": live_streaming_enabled,
    }


def _meetings_for_date(meeting_date: dt.date):
    return AcademicYearLevelMeeting.objects.select_related(
        "academic_year_level__academic_year",
        "academic_year_level__level",
        "course_offering__course",
        "live_schedule",
    ).filter(
        meeting_date=meeting_date,
        course_offering__academic_year_level_id=F("academic_year_level_id"),
        course_offering__status=PublicationStatus.PUBLISHED,
        academic_year_level__academic_year__is_active=True,
    ).order_by(
        "course_offering__course__name",
        "academic_year_level__academic_year__name",
        "academic_year_level__level__ordering",
        "pk",
    )


def _resolve_event(payload: dict[str, Any]) -> AcademicYearLevelMeeting:
    meeting_date = _parse_date(payload.get("date"))
    requested = {
        "course": _text(payload, "course"),
        "academic_year": _text(payload, "academic_year"),
        "level": _text(payload, "level"),
    }
    level_filter = Q(academic_year_level__level__name_en=requested["level"])
    level_filter |= Q(
        academic_year_level__level__name_en="",
        academic_year_level__level__name_ar=requested["level"],
    )
    if requested["level"].isdigit():
        level_filter |= Q(
            academic_year_level__level__name_en="",
            academic_year_level__level__name_ar="",
            academic_year_level__level__ordering=int(requested["level"]),
        )
    matches = list(
        _meetings_for_date(meeting_date)
        .filter(
            course_offering__course__name=requested["course"],
            academic_year_level__academic_year__name=requested["academic_year"],
        )
        .filter(level_filter)[:2]
    )
    if not matches:
        raise AutomationApiError("calendar_event_not_found", 404)
    if len(matches) != 1:
        raise AutomationApiError("calendar_event_ambiguous", 409)
    return matches[0]


def _canonical_folder(meeting: AcademicYearLevelMeeting) -> str:
    values = _event_values(meeting)
    year = values["academic_year"].replace("/", "-")
    try:
        folder = canonical_academic_media_folder(
            f'{values["level"]}/Academic Year - {year}/{values["course"]}/Lectures'
        )
        return validate_requested_folder(folder)
    except ValidationError as exc:
        raise AutomationApiError(NEXT_OPERATOR, 409) from exc


def _automation_user() -> User:
    user = User.objects.select_related("role").filter(
        is_active=True,
        role__role="admin",
    ).order_by("pk").first()
    if user is None:
        user = User.objects.select_related("role").filter(
            pk=2,
            is_active=True,
        ).first()
    if user is None or not can_manage_content(user):
        raise AutomationApiError("automation_not_configured", 503)
    return user


def _safe_storage_error(exc: MediaStorageError, *, start: bool = False) -> AutomationApiError:
    if exc.code in {ERR_STAGING_MISSING, ERR_STAGING_INCOMPLETE}:
        return AutomationApiError("staging_object_missing", 400)
    if exc.code == ERR_STAGING_SIZE_MISMATCH:
        return AutomationApiError("staging_size_mismatch", 400)
    if exc.code == ERR_STAGING_ETAG_MISMATCH:
        return AutomationApiError("operator_review", 409)
    return AutomationApiError("operator_review" if start else "processing_failed", 409)


def _live_progress_client():
    try:
        return redis.Redis.from_url(
            getattr(settings, "CELERY_BROKER_URL", "redis://redis:6379/0"),
            decode_responses=True,
        )
    except Exception:
        return None


def _live_progress(public_id: uuid.UUID, client=None) -> dict[str, str]:
    try:
        client = client or _live_progress_client()
        if client is None:
            return {}
        return client.hgetall(f"media:job:{public_id}")
    except Exception:
        return {}


def _status_contract(lesson: Lesson, job: MediaProcessingJob, live: dict[str, str] | None = None) -> dict[str, Any]:
    live = live or {}
    status = live.get("status", job.status)
    phase = live.get("phase", job.phase)
    try:
        progress = max(0, min(100, int(live.get("progress", job.progress))))
    except (TypeError, ValueError):
        progress = int(job.progress)

    if job.status == MediaProcessingStatus.SUCCEEDED:
        if job.attachment_status == MediaAttachmentStatus.FAILED:
            return {
                "status": "attachment_failed",
                "phase": phase,
                "progress": progress,
                "next_action": NEXT_RETRY_ATTACHMENT,
                "safe_to_delete_local": False,
            }
        if job.attachment_status != MediaAttachmentStatus.ATTACHED:
            return {
                "status": status,
                "phase": phase,
                "progress": progress,
                "next_action": NEXT_POLL,
                "safe_to_delete_local": False,
            }
        if lesson.status == PublicationStatus.PUBLISHED and job.error_code in PUBLICATION_ERROR_CODES:
            return {
                "status": "publish_failed",
                "phase": "publication",
                "progress": 100,
                "next_action": NEXT_PUBLISH,
                "safe_to_delete_local": False,
            }
        if lesson.status == PublicationStatus.PUBLISHED and job.staging_deleted_at:
            return {
                "status": "published",
                "phase": MediaProcessingPhase.COMPLETE,
                "progress": 100,
                "next_action": NEXT_DELETE,
                "safe_to_delete_local": True,
            }
        if job.error_code in PUBLICATION_ERROR_CODES and lesson.status == PublicationStatus.DRAFT:
            return {
                "status": "publish_failed",
                "phase": "publication",
                "progress": 100,
                "next_action": NEXT_PUBLISH,
                "safe_to_delete_local": False,
            }
        return {
            "status": status,
            "phase": phase,
            "progress": progress,
            "next_action": NEXT_OPERATOR,
            "safe_to_delete_local": False,
        }

    if job.status == MediaProcessingStatus.FAILED:
        if is_retryable_failed_job(job):
            return {
                "status": status,
                "phase": phase,
                "progress": progress,
                "next_action": NEXT_RETRY,
                "safe_to_delete_local": False,
            }
        return {
            "status": status,
            "phase": phase,
            "progress": progress,
            "next_action": NEXT_OPERATOR,
            "safe_to_delete_local": False,
        }

    if job.status == MediaProcessingStatus.CANCELLED:
        next_action = NEXT_OPERATOR
    else:
        next_action = NEXT_POLL
    return {
        "status": status,
        "phase": phase,
        "progress": progress,
        "next_action": next_action,
        "safe_to_delete_local": False,
    }


def _automation_job(job_id: uuid.UUID) -> MediaProcessingJob:
    job = MediaProcessingJob.objects.filter(public_id=job_id).first()
    if job is None or not is_automation_job(job):
        raise AutomationApiError(NEXT_OPERATOR, 404)
    return job


def _lesson_jobs(lesson_id: int) -> tuple[Lesson, list[MediaProcessingJob]]:
    lesson = Lesson.objects.select_related("course_offering").filter(pk=lesson_id).first()
    if lesson is None:
        raise AutomationApiError(NEXT_OPERATOR, 404)
    jobs = list(MediaProcessingJob.objects.filter(lesson_id=lesson.pk).order_by("part_id", "pk"))
    if not jobs or not all(is_automation_job(job) for job in jobs):
        raise AutomationApiError(NEXT_OPERATOR, 409)
    return lesson, jobs


def _lesson_status_contract(lesson: Lesson, jobs: list[MediaProcessingJob]) -> dict[str, Any]:
    """Aggregate one lecture's per-file status plus a lesson-level action.

    The client deletes each local source only when that file reports
    ``delete_local_source``; the top-level action is safe to delete only when
    every file of the lecture is published.
    """
    entries = []
    live_client = _live_progress_client()
    for job in jobs:
        entries.append({
            "job_id": str(job.public_id),
            "filename": job.original_filename,
            **_status_contract(lesson, job, _live_progress(job.public_id, live_client)),
        })
    actions = [entry["next_action"] for entry in entries]
    if NEXT_OPERATOR in actions:
        action = NEXT_OPERATOR
    elif NEXT_RETRY_ATTACHMENT in actions:
        action = NEXT_RETRY_ATTACHMENT
    elif NEXT_RETRY in actions:
        action = NEXT_RETRY
    elif all(item == NEXT_DELETE for item in actions):
        action = NEXT_DELETE
    elif lesson.status == PublicationStatus.DRAFT and all(
        item in {NEXT_PUBLISH, NEXT_DELETE} for item in actions
    ):
        action = NEXT_PUBLISH
    else:
        action = NEXT_POLL
    if action in {NEXT_OPERATOR, NEXT_RETRY, NEXT_RETRY_ATTACHMENT}:
        representative = next(entry for entry in entries if entry["next_action"] == action)
    else:
        representative = min(entries, key=lambda entry: entry["progress"])
    if action == NEXT_PUBLISH:
        status, phase, progress = "publish_failed", "publication", 100
    elif action == NEXT_DELETE:
        status, phase, progress = "published", MediaProcessingPhase.COMPLETE, 100
    else:
        status = representative["status"]
        phase = representative["phase"]
        progress = min(entry["progress"] for entry in entries)
    return {
        "status": status,
        "phase": phase,
        "progress": progress,
        "next_action": action,
        "safe_to_delete_local": action == NEXT_DELETE,
        "jobs": entries,
    }


@automation_endpoint("GET")
def calendar_events(request):
    try:
        selected_date = _parse_date(request.GET.get("date")) if request.GET.get("date") else timezone.localdate()
        # This is deployment readiness for the recorder. Routine enablement
        # remains on its local admin UI; the server gate only fails closed.
        live_streaming_enabled = settings.LIVE_STREAMING_DEPLOYMENT_ENABLED
        return JsonResponse(
            [
                _event_values(meeting, live_streaming_enabled=live_streaming_enabled)
                for meeting in _meetings_for_date(selected_date)
            ],
            safe=False,
        )
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)


@automation_endpoint("POST")
def lecture_upload(request):
    try:
        payload = _parse_json(request)
        if set(payload) - {
            "date", "course", "academic_year", "level", "lecture_name", "files",
        }:
            raise AutomationApiError("invalid_lecture", 400)
        files = payload.get("files")
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_LECTURE_FILES:
            raise AutomationApiError("invalid_lecture", 400)
        descriptors = []
        seen_filenames = set()
        seen_output_names = set()
        for item in files:
            if not isinstance(item, dict) or set(item) != {"filename", "size"}:
                raise AutomationApiError("invalid_lecture", 400)
            filename, source_kind, source_size = validate_source_descriptor(item.get("filename"), item.get("size"))
            output_name = safe_output_base_name(filename)
            if filename.lower() in seen_filenames or output_name in seen_output_names:
                # Two sources must never produce the same destination basename.
                raise AutomationApiError("invalid_lecture", 400)
            seen_filenames.add(filename.lower())
            seen_output_names.add(output_name)
            descriptors.append((filename, source_kind, source_size, output_name))
        meeting = _resolve_event(payload)
        lecture_name = _text(payload, "lecture_name")
        folder = _canonical_folder(meeting)
        user = _automation_user()
        lesson_token = uuid.uuid4().hex[:12]
        prepared = []
        for filename, source_kind, source_size, output_name in descriptors:
            public_id = uuid.uuid4()
            source_key = build_staging_key(str(public_id), filename)
            authorization = create_staging_upload_url(
                source_key,
                content_type=content_type_for_key(filename),
                expires_in=STAGING_UPLOAD_URL_TTL_SECONDS,
            )
            prepared.append({
                "public_id": public_id,
                "filename": filename,
                "source_kind": source_kind,
                "source_size": source_size,
                "output_name": output_name,
                "source_key": source_key,
                "upload_url": authorization["url"],
                "content_type": authorization["headers"]["Content-Type"],
                "upload_url_expires_at": (
                    timezone.now() + dt.timedelta(seconds=STAGING_UPLOAD_URL_TTL_SECONDS)
                ),
            })
        with reserve_media_output_folder(folder):
            lesson = Lesson.objects.create(
                name=lecture_name,
                description=None,
                links="[]",
                course_offering=meeting.course_offering,
                status=PublicationStatus.DRAFT,
            )
            jobs = []
            for position, item in enumerate(prepared, start=1):
                jobs.append(MediaProcessingJob.objects.create(
                    public_id=item["public_id"],
                    created_by=user,
                    requested_folder=folder,
                    original_filename=item["filename"],
                    output_base_name=item["output_name"],
                    source_kind=item["source_kind"],
                    source_key=item["source_key"],
                    source_size=item["source_size"],
                    lesson=lesson,
                    # Existing part_id is the durable per-lesson media identity;
                    # this namespace also lets the worker distinguish the new
                    # automation-owned draft from the browser's existing-lesson
                    # upload flow without a schema change. The zero-padded
                    # position keeps the uploaded file order stable.
                    part_id=automation_part_id(lesson_token, position),
                    attachment_status=MediaAttachmentStatus.PENDING,
                    upload_ack_deadline_at=timezone.now() + dt.timedelta(minutes=30),
                    staging_expires_at=timezone.now() + dt.timedelta(hours=24),
                    source_upload_url_expires_at=item["upload_url_expires_at"],
                ))
        return JsonResponse({
            "lesson_id": lesson.pk,
            "jobs": [
                {
                    "job_id": str(job.public_id),
                    "filename": job.original_filename,
                    "upload_url": prepared[index]["upload_url"],
                    "content_type": prepared[index]["content_type"],
                }
                for index, job in enumerate(jobs)
            ],
        }, status=201)
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)
    except MediaStorageError as exc:
        if exc.code in {ERR_STAGING_FILENAME, ERR_STAGING_KEY}:
            return _error("invalid_lecture", 400)
        return _error("operator_review", 409)
    except (ValidationError, TypeError, ValueError, OverflowError):
        return _error("invalid_lecture", 400)


@automation_endpoint("POST")
def media_start(request, job_id: uuid.UUID):
    try:
        payload = _parse_json(request, allow_empty=True)
        if set(payload) - {"size", "etag"}:
            raise AutomationApiError("invalid_lecture", 400)
        if "size" in payload and (
            not isinstance(payload["size"], int)
            or isinstance(payload["size"], bool)
            or payload["size"] <= 0
        ):
            raise AutomationApiError("invalid_lecture", 400)
        etag = payload.get("etag")
        if etag is not None and (
            not isinstance(etag, str)
            or not etag
            or len(etag) > 255
            or any(ord(char) < 32 or ord(char) == 127 for char in etag)
        ):
            raise AutomationApiError("invalid_lecture", 400)
        job = _automation_job(job_id)
        if job.status != MediaProcessingStatus.AWAITING_UPLOAD:
            if job.status in {
                MediaProcessingStatus.QUEUED,
                MediaProcessingStatus.PROCESSING,
                MediaProcessingStatus.UPLOADING,
                MediaProcessingStatus.VERIFYING,
                MediaProcessingStatus.SUCCEEDED,
            }:
                return JsonResponse({"status": job.status}, status=202)
            raise AutomationApiError("processing_failed", 409)
        if "size" in payload and payload["size"] != job.source_size:
            raise AutomationApiError("staging_size_mismatch", 400)
        try:
            queued, transitioned = queue_verified_job(
                job.public_id,
                expected_etag=etag,
                acknowledged_at=timezone.now(),
            )
        except MediaStorageError as exc:
            raise _safe_storage_error(exc, start=True) from exc
        if not transitioned:
            return JsonResponse({"status": queued.status}, status=202)
        schedule_media_job_after_commit(queued.public_id)
        return JsonResponse({"status": "queued"}, status=202)
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)
    except (ValidationError, MediaStorageError):
        return _error("processing_failed", 409)


@automation_endpoint("POST")
def media_upload_refresh(request, job_id: uuid.UUID):
    """Authorize a replacement PUT for an automation job's same staging key."""
    try:
        payload = _parse_json(request, allow_empty=True)
        if payload:
            raise AutomationApiError("invalid_lecture", 400)
        job = _automation_job(job_id)
        if job.status != MediaProcessingStatus.AWAITING_UPLOAD:
            raise AutomationApiError("media_not_ready", 409)
        authorization = create_staging_upload_url(
            job.source_key,
            content_type=content_type_for_key(job.original_filename),
            expires_in=STAGING_UPLOAD_URL_TTL_SECONDS,
        )
        with transaction.atomic():
            locked = MediaProcessingJob.objects.select_for_update().get(pk=job.pk)
            if (
                locked.status != MediaProcessingStatus.AWAITING_UPLOAD
                or locked.cleanup_status != MediaCleanupStatus.NOT_REQUESTED
            ):
                raise AutomationApiError("media_not_ready", 409)
            locked.source_upload_url_expires_at = (
                timezone.now() + dt.timedelta(seconds=STAGING_UPLOAD_URL_TTL_SECONDS)
            )
            locked.save(update_fields=["source_upload_url_expires_at"])
        return JsonResponse({
            "upload_url": authorization["url"],
            "content_type": authorization["headers"]["Content-Type"],
        })
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)
    except MediaStorageError:
        return _error("operator_review", 409)


@automation_endpoint("GET")
def lecture_status(request, lesson_id: int):
    try:
        lesson, jobs = _lesson_jobs(lesson_id)
        return JsonResponse(_lesson_status_contract(lesson, jobs))
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)


@automation_endpoint("POST")
def media_retry(request, job_id: uuid.UUID):
    try:
        payload = _parse_json(request, allow_empty=True)
        if payload:
            raise AutomationApiError("invalid_lecture", 400)
        job = _automation_job(job_id)
        if job.status == MediaProcessingStatus.SUCCEEDED and job.attachment_status == MediaAttachmentStatus.FAILED:
            try:
                with transaction.atomic():
                    pending = claim_attachment_retry(job.public_id)
                    schedule_attachment_retry_after_commit(pending.public_id)
            except (ValidationError, MediaProcessingJob.DoesNotExist) as exc:
                raise AutomationApiError("attachment_failed", 409) from exc
            return JsonResponse({"status": "queued"}, status=202)
        if job.status != MediaProcessingStatus.FAILED or not job.source_acknowledged_at or job.staging_deleted_at:
            raise AutomationApiError("media_not_ready", 409)
        if not is_retryable_failed_job(job):
            error_code = "output_collision" if job.error_code == "output_collision" else NEXT_OPERATOR
            raise AutomationApiError(error_code, 409)
        try:
            queued, transitioned = queue_verified_job(
                job.public_id,
                acknowledged_at=job.source_acknowledged_at,
            )
        except MediaStorageError as exc:
            raise _safe_storage_error(exc) from exc
        if not transitioned:
            return JsonResponse({"status": queued.status}, status=202)
        schedule_media_job_after_commit(queued.public_id)
        return JsonResponse({"status": "queued"}, status=202)
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)
    except (ValidationError, MediaStorageError):
        return _error("processing_failed", 409)


@automation_endpoint("POST")
def lecture_publish(request, lesson_id: int):
    try:
        payload = _parse_json(request, allow_empty=True)
        if payload:
            raise AutomationApiError("invalid_lecture", 400)
        lesson, jobs = _lesson_jobs(lesson_id)
        current = _lesson_status_contract(lesson, jobs)
        if current["status"] == "published" and current["safe_to_delete_local"]:
            return JsonResponse(
                {
                    "status": "published",
                    "next_action": NEXT_DELETE,
                    "safe_to_delete_local": True,
                }
            )
        if current["next_action"] != NEXT_PUBLISH:
            raise AutomationApiError("media_not_ready", 409)
        publisher = next(
            (job for job in jobs if job.error_code in PUBLICATION_ERROR_CODES),
            None,
        )
        if publisher is None:
            raise AutomationApiError("media_not_ready", 409)
        try:
            publish_automation_lesson(publisher.pk)
        except MediaProcessingError as exc:
            raise AutomationApiError("media_not_ready", 409) from exc
        except Exception as exc:
            raise AutomationApiError("publish_failed", 409) from exc
        return JsonResponse(
            {
                "status": "published",
                "next_action": NEXT_DELETE,
                "safe_to_delete_local": True,
            }
        )
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)


__all__ = [
    "automation_key_required",
    "calendar_events",
    "lecture_publish",
    "lecture_status",
    "lecture_upload",
    "media_retry",
    "media_start",
    "media_upload_refresh",
]
