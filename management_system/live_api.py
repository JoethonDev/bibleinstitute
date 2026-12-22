"""Machine-authenticated HTTP adapters for live capture ingest."""

from __future__ import annotations

import json
import logging
import re
import uuid

from django.http import JsonResponse

from .automation_api import AutomationApiError, _error, _parse_json, automation_endpoint
from .live_streaming import (
    MAX_FRAGMENT_BYTES,
    MAX_METADATA_BYTES,
    LiveLectureError,
    complete_live_session,
    extend_live_deadline,
    ingest_live_repair,
    ingest_requested_fragment,
    live_status,
    mark_live_source_unavailable,
    open_live_session,
    stop_live_session,
)
from .models import LiveLectureSession


logger = logging.getLogger(__name__)


def _live_error(exc: LiveLectureError) -> JsonResponse:
    logger.warning(
        "live ingest request rejected: code=%s reason=%s",
        exc.error_code,
        exc.reason or "domain_validation",
    )
    response = _error(exc.error_code, exc.status)
    if exc.status == 503:
        response["Retry-After"] = "5"
    return response


def _fragment_metadata(request) -> dict:
    if request.META.get("CONTENT_TYPE", "").strip().lower() != "video/mp2t":
        raise LiveLectureError("invalid_fragment_content_type", 400, "unsupported_content_type")
    header = request.META.get("HTTP_X_FRAGMENT_METADATA")
    if not isinstance(header, str):
        raise LiveLectureError("invalid_fragment_metadata", 400, "metadata_header_missing")
    try:
        if len(header.encode("utf-8")) > MAX_METADATA_BYTES:
            raise LiveLectureError("invalid_fragment_metadata", 400, "metadata_header_too_large")
        metadata = json.loads(header)
    except (UnicodeEncodeError, TypeError, ValueError, RecursionError) as exc:
        raise LiveLectureError("invalid_fragment_metadata", 400, "metadata_header_invalid_json") from exc
    if not isinstance(metadata, dict):
        raise LiveLectureError("invalid_fragment_metadata", 400, "metadata_must_be_object")
    declared_size = metadata.get("size_bytes")
    if not isinstance(declared_size, int) or isinstance(declared_size, bool) or declared_size <= 0:
        raise LiveLectureError("invalid_fragment_metadata", 400, "metadata_size_invalid")
    if declared_size > MAX_FRAGMENT_BYTES:
        raise LiveLectureError("fragment_too_large", 413, "metadata_size_exceeds_limit")
    content_length = request.META.get("CONTENT_LENGTH")
    if content_length:
        try:
            length = int(content_length)
        except (TypeError, ValueError) as exc:
            raise LiveLectureError("fragment_size_mismatch", 400, "content_length_invalid") from exc
        if length > MAX_FRAGMENT_BYTES:
            raise LiveLectureError("fragment_too_large", 413, "content_length_exceeds_limit")
        if length != declared_size:
            raise LiveLectureError("fragment_size_mismatch", 400, "content_length_differs_from_metadata")
    return metadata


def _fragment_upload_payload(request) -> tuple[dict, bytes, str | None]:
    """Parse one bounded metadata header and one bounded binary request body."""
    metadata = _fragment_metadata(request)
    try:
        body = request.read(MAX_FRAGMENT_BYTES + 1)
    except OSError as exc:
        raise LiveLectureError("live_storage_unavailable", 503, "request_body_read_failed") from exc
    if len(body) > MAX_FRAGMENT_BYTES:
        raise LiveLectureError("fragment_too_large", 413, "request_body_exceeds_limit")
    if len(body) != metadata["size_bytes"]:
        raise LiveLectureError("fragment_size_mismatch", 400, "body_differs_from_metadata")
    request_id = request.META.get("HTTP_X_SOURCE_REQUEST_ID")
    if request_id is not None and (
        not isinstance(request_id, str)
        or not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", request_id)
    ):
        raise LiveLectureError("invalid_source_request_id", 400)
    return metadata, body, request_id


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
    try:
        metadata, body, request_id = _fragment_upload_payload(request)
        session, created, receipt = ingest_requested_fragment(
            session_id, sequence, metadata, body, request_id,
        )
        response = live_status(session)
        response["operation_receipt"] = receipt
        return JsonResponse(response, status=201 if created else 200)
    except LiveLectureError as exc:
        return _live_error(exc)


@automation_endpoint("PUT")
def live_repair_upload(request, session_id: uuid.UUID, request_id: str):
    try:
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", request_id):
            raise LiveLectureError("invalid_source_request_id", 400)
        metadata, body, source_request_id = _fragment_upload_payload(request)
        if source_request_id is not None:
            raise LiveLectureError("invalid_source_request_id", 400)
        session, created, receipt = ingest_live_repair(session_id, request_id, metadata, body)
        response = live_status(session)
        response["operation_receipt"] = receipt
        return JsonResponse(response, status=201 if created else 200)
    except LiveLectureError as exc:
        return _live_error(exc)


@automation_endpoint("POST")
def live_source_unavailable(request, session_id: uuid.UUID, request_id: str):
    try:
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", request_id):
            raise LiveLectureError("invalid_source_request_id", 400)
        session, created, receipt = mark_live_source_unavailable(
            session_id, request_id, _parse_json(request),
        )
        response = live_status(session)
        response["operation_receipt"] = receipt
        return JsonResponse(response, status=201 if created else 200)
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
    "live_repair_upload",
    "live_source_unavailable",
    "live_session_complete",
    "live_session_deadline",
    "live_session_open",
    "live_session_status",
    "live_session_stop",
]
