"""Superadmin content-cache listing and invalidation."""

from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from . import content_cache
from .cache import cache_available
from .utils.decorators import is_superuser
from .utils.helpers import render_page

logger = logging.getLogger(__name__)

PAGE_SIZE = 100


def _require_superuser(user) -> None:
    if not is_superuser(user):
        raise PermissionDenied


@login_required
@require_GET
def content_cache_manage(request):
    _require_superuser(request.user)
    selected_topic = request.GET.get("topic", "")
    if selected_topic not in content_cache.TOPICS:
        selected_topic = ""
    try:
        cursor = max(0, int(request.GET.get("cursor", 0)))
    except (TypeError, ValueError):
        cursor = 0
    query = request.GET.get("q", "").strip()[:100]
    available = cache_available()
    next_cursor, entries = (
        content_cache.list_keys(selected_topic, cursor, PAGE_SIZE) if available else (0, [])
    )
    if query:
        needle = query.casefold()
        entries = [entry for entry in entries if needle in entry["label"].casefold()]

    groups = []
    for topic in content_cache.TOPIC_ORDER:
        rows = [entry for entry in entries if entry["topic"] == topic]
        if rows:
            groups.append(
                {"topic": topic, "label": content_cache.TOPICS[topic], "entries": rows, "count": len(rows)}
            )

    next_url = ""
    if next_cursor:
        params = {"cursor": next_cursor}
        if selected_topic:
            params["topic"] = selected_topic
        if query:
            params["q"] = query
        next_url = "%s?%s" % (reverse("content-cache"), urlencode(params))

    context = {
        "page_eyebrow": _("Site & Apps"),
        "page_title": _("Content cache"),
        "page_description": _(
            "Read-only content cached by id. Invalidate a key after a write, or clear "
            "all content cache when in doubt."
        ),
        "page_head_note": _(
            "Only lms:content keys are listed. Sessions, rate limits, media and "
            "security keys are never shown or deleted here."
        ),
        "groups": groups,
        "topics": [
            (topic, content_cache.TOPICS[topic]) for topic in content_cache.TOPIC_ORDER
        ],
        "selected_topic": selected_topic,
        "query": query,
        "next_url": next_url,
        "next_cursor": next_cursor,
        "cache_available": available,
        "page_size": PAGE_SIZE,
    }
    return render_page(
        request,
        "content_cache.html",
        "partials/content_cache_content.html",
        context,
    )


@login_required
@require_POST
def content_cache_invalidate(request):
    _require_superuser(request.user)
    action = request.POST.get("action", "")
    if action == "clear_all":
        deleted = content_cache.clear_all()
        logger.info(
            "content_cache_clear actor=%s deleted=%s", request.user.pk, deleted
        )
        messages.success(
            request,
            _("Cleared %(count)s content cache entries.") % {"count": deleted},
        )
    else:
        keys = request.POST.getlist("keys")
        deleted = content_cache.delete_keys(keys)
        logger.info(
            "content_cache_delete actor=%s deleted=%s requested=%s",
            request.user.pk,
            deleted,
            len(keys),
        )
        messages.success(
            request,
            _("Deleted %(count)s content cache entries.") % {"count": deleted},
        )
    return redirect("content-cache")
