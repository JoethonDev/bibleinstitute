"""Machine-authenticated HTTP adapters for live capture ingest."""

from __future__ import annotations

import json
import logging
import uuid

from django.http import JsonResponse

from .automation_api import AutomationApiError, _error, _parse_json, automation_endpoint
from .live_streaming import (
    MAX_FRAGMENT_BYTES,
    MAX_METADATA_BYTES,
    LiveLectureError,
    complete_live_session,
    extend_live_deadline,
    ingest_fragment,
    live_status,
    open_live_session,
    stop_live_session,
)
from .models import LiveLectureSession


logger = logging.getLogger(__name__)


def _live_error(exc: LiveLectureError) -> JsonResponse:
    response = _error(exc.error_code, exc.status)
    if exc.status == 503:
        response["Retry-After"] = "5"
    return response


def _live_session(session_id: uuid.UUID) -> LiveLectureSession:
    session = LiveLectureSession.objects.filter(session_id=session_id).first()
    if session is None:
        raise LiveLectureError("session_not_found", 404)
    return session


@automation_endpoint("POST")
def live_session_open(request):
    try:
        session, created = open_live_session(_parse_json(request))
        return JsonResponse(live_status(session), status=201 if created else 200)
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)
    except LiveLectureError as exc:
        return _live_error(exc)


@automation_endpoint("PUT")
def live_fragment_upload(request, session_id: uuid.UUID, sequence: int):
    if request.META.get("CONTENT_TYPE", "").strip().lower() != "video/mp2t":
        return _error("invalid_fragment_content_type", 400)
    header = request.META.get("HTTP_X_FRAGMENT_METADATA")
    if not isinstance(header, str):
        return _error("invalid_fragment_metadata", 400)
    try:
        if len(header.encode("utf-8")) > MAX_METADATA_BYTES:
            return _error("invalid_fragment_metadata", 400)
        metadata = json.loads(header)
    except (UnicodeEncodeError, TypeError, ValueError, json.JSONDecodeError):
        return _error("invalid_fragment_metadata", 400)
    if not isinstance(metadata, dict):
        return _error("invalid_fragment_metadata", 400)
    declared_size = metadata.get("size_bytes")
    if not isinstance(declared_size, int) or isinstance(declared_size, bool) or declared_size <= 0:
        return _error("invalid_fragment_metadata", 400)
    if declared_size > MAX_FRAGMENT_BYTES:
        return _error("fragment_too_large", 413)
    content_length = request.META.get("CONTENT_LENGTH")
    if content_length:
        try:
            if int(content_length) != declared_size:
                return _error("fragment_size_mismatch", 400)
        except (TypeError, ValueError):
            return _error("invalid_fragment", 400)
    try:
        body = request.read(MAX_FRAGMENT_BYTES + 1)
    except OSError:
        logger.warning("live fragment body read failed")
        response = _error("live_storage_unavailable", 503)
        response["Retry-After"] = "5"
        return response
    if len(body) > MAX_FRAGMENT_BYTES:
        return _error("fragment_too_large", 413)
    try:
        session, created = ingest_fragment(session_id, sequence, metadata, body)
        return JsonResponse(live_status(session), status=201 if created else 200)
    except LiveLectureError as exc:
        return _live_error(exc)


@automation_endpoint("GET")
def live_session_status(request, session_id: uuid.UUID):
    try:
        return JsonResponse(live_status(_live_session(session_id)))
    except LiveLectureError as exc:
        return _live_error(exc)


@automation_endpoint("POST")
def live_session_deadline(request, session_id: uuid.UUID):
    try:
        session = extend_live_deadline(session_id, _parse_json(request))
        return JsonResponse(live_status(session))
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)
    except LiveLectureError as exc:
        return _live_error(exc)


@automation_endpoint("POST")
def live_session_stop(request, session_id: uuid.UUID):
    try:
        session = stop_live_session(session_id, _parse_json(request))
        return JsonResponse(live_status(session))
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)
    except LiveLectureError as exc:
        return _live_error(exc)


@automation_endpoint("POST")
def live_session_complete(request, session_id: uuid.UUID):
    try:
        session = complete_live_session(session_id, _parse_json(request))
        return JsonResponse(live_status(session))
    except AutomationApiError as exc:
        return _error(exc.error_code, exc.status)
    except LiveLectureError as exc:
        return _live_error(exc)


__all__ = [
    "live_fragment_upload",
    "live_session_complete",
    "live_session_deadline",
    "live_session_open",
    "live_session_status",
    "live_session_stop",
]
