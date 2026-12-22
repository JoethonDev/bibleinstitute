from django.urls import path

from .automation_api import (
    calendar_events,
    lecture_publish,
    lecture_status,
    lecture_upload,
    media_retry,
    media_start,
    media_upload_refresh,
)
from .live_api import (
    live_fragment_upload,
    live_repair_upload,
    live_source_unavailable,
    live_session_complete,
    live_session_deadline,
    live_session_open,
    live_session_status,
    live_session_stop,
)


urlpatterns = [
    path("calendar/events/", calendar_events, name="automation-calendar-events"),
    path("lectures/upload/", lecture_upload, name="automation-lecture-upload"),
    path("media/<uuid:job_id>/start/", media_start, name="automation-media-start"),
    path(
        "media/<uuid:job_id>/upload/refresh/",
        media_upload_refresh,
        name="automation-media-upload-refresh",
    ),
    path("lectures/<int:lesson_id>/status/", lecture_status, name="automation-lecture-status"),
    path("media/<uuid:job_id>/retry/", media_retry, name="automation-media-retry"),
    path("lectures/<int:lesson_id>/publish/", lecture_publish, name="automation-lecture-publish"),
    path("live/sessions/", live_session_open, name="automation-live-session-open"),
    path(
        "live/sessions/<uuid:session_id>/segments/<int:sequence>/",
        live_fragment_upload,
        name="automation-live-fragment-upload",
    ),
    path(
        "live/sessions/<uuid:session_id>/repairs/<str:request_id>/",
        live_repair_upload,
        name="automation-live-repair-upload",
    ),
    path(
        "live/sessions/<uuid:session_id>/source-requests/<str:request_id>/unavailable/",
        live_source_unavailable,
        name="automation-live-source-unavailable",
    ),
    path(
        "live/sessions/<uuid:session_id>/status/",
        live_session_status,
        name="automation-live-session-status",
    ),
    path(
        "live/sessions/<uuid:session_id>/deadline/",
        live_session_deadline,
        name="automation-live-session-deadline",
    ),
    path(
        "live/sessions/<uuid:session_id>/stop/",
        live_session_stop,
        name="automation-live-session-stop",
    ),
    path(
        "live/sessions/<uuid:session_id>/complete/",
        live_session_complete,
        name="automation-live-session-complete",
    ),
]
