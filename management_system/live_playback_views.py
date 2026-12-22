"""Student-facing live playback adapters; the existing recorded routes stay unchanged."""

from __future__ import annotations

import json

from django.http import Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django.contrib.auth.decorators import login_required

from .live_playback import (
    LivePlaybackError,
    apply_live_heartbeat,
    build_live_playlist,
    current_live_session_for_offering,
    live_fragment_file_response_headers,
    live_fragment_internal_path,
    live_view_cookie_name,
    live_view_status,
    start_live_viewing_session,
)
from .utils.decorators import api_login_required

MAX_LIVE_HEARTBEAT_BYTES = 8 * 1024


def _live_error(exc: LivePlaybackError) -> JsonResponse:
    response = JsonResponse({"error": {"code": exc.code}}, status=exc.status)
    response["Cache-Control"] = "private, no-store"
    return response


@api_login_required
@require_POST
def live_lecture_join(request, offering_id: int, lecture_session_id):
    lecture_session = current_live_session_for_offering(request.user, offering_id)
    if lecture_session is None or lecture_session.session_id != lecture_session_id:
        raise Http404
    try:
        viewer, token, timeline_start_ms, resume_position_ms = start_live_viewing_session(
            request.user,
            lecture_session,
        )
    except LivePlaybackError as exc:
        return _live_error(exc)
    response = JsonResponse({
        "version": 1,
        "viewer_session_id": viewer.session_id,
        "token": token,
        "timeline_start_ms": timeline_start_ms,
        "resume_position_ms": resume_position_ms,
        "manifest_url": reverse("live-lecture-manifest", args=[lecture_session.session_id]),
        "status_url": reverse("live-lecture-view-status", args=[lecture_session.session_id]),
        "heartbeat_url": reverse("live-lecture-heartbeat"),
        "safe_to_delete_local": False,
    })
    response.set_cookie(
        live_view_cookie_name(lecture_session.session_id),
        token,
        max_age=60,
        httponly=True,
        secure=request.is_secure(),
        samesite="Strict",
        path=f"/live/{lecture_session.session_id}/",
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_GET
def live_lecture_manifest(request, lecture_session_id):
    try:
        playlist = build_live_playlist(
            request.user,
            lecture_session_id,
            request.GET.get("viewer_session", ""),
            request.COOKIES.get(live_view_cookie_name(lecture_session_id), ""),
        )
    except LivePlaybackError as exc:
        return _live_error(exc)
    response = HttpResponse(playlist, content_type="application/vnd.apple.mpegurl")
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_GET
def live_lecture_segment(request, lecture_session_id, sequence: int):
    try:
        internal_path = live_fragment_internal_path(
            request.user,
            lecture_session_id,
            sequence,
            request.GET.get("viewer_session", ""),
            request.COOKIES.get(live_view_cookie_name(lecture_session_id), ""),
        )
    except LivePlaybackError as exc:
        return _live_error(exc)
    response = HttpResponse(status=200)
    for name, value in live_fragment_file_response_headers(internal_path).items():
        response[name] = value
    return response


@api_login_required
@require_POST
def live_lecture_heartbeat(request):
    if len(request.body) > MAX_LIVE_HEARTBEAT_BYTES:
        return JsonResponse({"error": {"code": "live_heartbeat_too_large"}}, status=413)
    try:
        payload = json.loads(request.body)
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({"error": {"code": "invalid_live_heartbeat"}}, status=400)
    try:
        result = apply_live_heartbeat(request.user, payload)
    except LivePlaybackError as exc:
        return _live_error(exc)
    response = JsonResponse(result)
    response.set_cookie(
        live_view_cookie_name(result["lecture_session_id"]),
        payload["token"],
        max_age=60,
        httponly=True,
        secure=request.is_secure(),
        samesite="Strict",
        path=f"/live/{result['lecture_session_id']}/",
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_GET
def live_lecture_view_status(request, lecture_session_id):
    try:
        result = live_view_status(
            request.user,
            lecture_session_id,
            request.GET.get("viewer_session", ""),
            request.headers.get("X-Live-Viewing-Token")
            or request.COOKIES.get(live_view_cookie_name(lecture_session_id), ""),
        )
    except LivePlaybackError as exc:
        return _live_error(exc)
    response = JsonResponse(result)
    response["Cache-Control"] = "private, no-store"
    return response
