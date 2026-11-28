"""Admin Dashboard views for Telegram bot configuration."""

from __future__ import annotations

import json
import logging
import secrets
from urllib.parse import urlencode

import telebot
from django.contrib import messages
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, OuterRef, Q, Subquery
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from django.core.files.uploadedfile import SimpleUploadedFile

from .direct_uploads import (
    PURPOSE_LIMITS,
    DirectUploadError,
    finalize_direct_upload,
    read_finalized_payload,
)
from .direct_upload_views import body_upload_rejection
from .models import DirectUploadAuthorization
from .job_monitor import monitored_jobs, readable_job
from .models import (
    AcademicYear,
    Enrollment,
    Level,
    TelegramAttachment,
    TelegramAccount,
    TelegramBotConfig,
    TelegramBroadcast,
    TelegramBroadcastDeliveryMessage,
    TelegramConversation,
    TelegramMessage,
    TelegramWebhookUpdate,
    User,
)
from .telegram.configuration import (
    TelegramConfigurationError,
    activate_bot,
    deactivate_bot,
    get_or_create_config,
    rotate_bot,
    save_bot_token,
    stored_token,
    webhook_secret,
)
from .utils.search import normalized_contains_q, normalize_search_text
from .telegram.linking import unlink_telegram_account
from .telegram.support import (
    SupportReplyError,
    claim_conversation,
    count_unread_conversations,
    current_level_labels,
    delete_support_message,
    mark_all_conversations_read,
    mark_conversation_read,
    processed_conversation_filter,
    release_conversation,
    reply_to_conversation,
    reply_with_attachment_to_conversation,
    start_conversation,
    unread_conversation_filter,
)
from .telegram_tasks import process_telegram_update
from .telegram.policy import TELEGRAM_LINKABLE_ROLES, webhook_url
from .utils.validators import normalize_phone
from .utils.helpers import (
    append_message_toasts,
    generate_breadcrumb,
    is_htmx,
    pagination_query_string,
    render_page,
)
from .telegram.broadcasts import (
    ALL_LEVEL_VALUE,
    BroadcastError,
    MAX_BROADCAST_ATTACHMENT_BYTES,
    active_broadcast_year,
    cancel_broadcast,
    confirm_broadcast,
    create_broadcast_draft,
    delete_broadcast_recipient_messages,
    recipient_queryset,
)
from .telegram_forms import TelegramBotConfigForm, TelegramBroadcastForm, TelegramSupportReplyForm
from .support_chat import stream_support_attachment
from .utils.decorators import (
    is_admin,
    can_manage_announcements,
    can_manage_releases,
    capability_required,
)


logger = logging.getLogger(__name__)


def _configuration_context(config, form, config_error=""):
    try:
        target_webhook_url = config.webhook_url or webhook_url(settings.DJANGO_SITE_DOMAIN)
    except ValueError:
        target_webhook_url = ""
    return {
        "config": config,
        "config_form": form,
        "webhook_url": target_webhook_url,
        "breadcrumb_items": generate_breadcrumb([
            (_("Admin"), reverse("admin-panel")),
            (_("Telegram Bot"), None),
        ]),
        "status_label": _("Active") if config.is_active else _("Inactive"),
        "config_error": config_error or config.last_error,
    }


@capability_required(can_manage_releases)
def telegram_config(request):
    config = get_or_create_config()
    form = TelegramBotConfigForm(request.POST or None)

    if request.method == "POST":
        action = request.POST.get("action", "")
        requires_token_validation = action in {"save", "activate", "rotate"}
        if requires_token_validation and not form.is_valid():
            return render_page(request, "telegram_config.html", "partials/telegram_config_content.html", _configuration_context(config, form))

        try:
            token = form.cleaned_data.get("token", "") if requires_token_validation else ""
            if action == "save":
                if not token:
                    form.add_error("token", _("Enter a Telegram bot token to save."))
                    return render_page(request, "telegram_config.html", "partials/telegram_config_content.html", _configuration_context(config, form))
                save_bot_token(config.pk, token)
                messages.success(request, _("Telegram bot token saved securely. The bot remains inactive."))
            elif action == "activate":
                activate_bot(config.pk, request.user, token or None)
                messages.success(request, _("Telegram bot activated and webhook registered."))
            elif action == "rotate":
                rotate_bot(config.pk, request.user, token)
                messages.success(request, _("Telegram bot token rotated successfully."))
            elif action == "deactivate":
                deactivate_bot(config.pk, request.user)
                messages.success(request, _("Telegram bot deactivated."))
            else:
                messages.error(request, _("Invalid Telegram configuration action."))
        except TelegramConfigurationError as exc:
            messages.error(request, str(exc))
        except Exception:
            messages.error(request, _("Telegram configuration could not be updated."))
        return redirect("telegram-config")

    return render_page(request, "telegram_config.html", "partials/telegram_config_content.html", _configuration_context(config, form))


def _private_chat_id(payload: dict) -> int | None:
    candidates = []
    message = payload.get("message")
    if isinstance(message, dict):
        candidates.append(message)
    callback = payload.get("callback_query")
    if isinstance(callback, dict) and isinstance(callback.get("message"), dict):
        candidates.append(callback["message"])
    for candidate in candidates:
        chat = candidate.get("chat")
        if isinstance(chat, dict) and chat.get("type") == "private":
            try:
                return int(chat["id"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def _webhook_sender_context(payload: dict) -> dict:
    """Extract only privacy-safe Telegram sender metadata for webhook diagnostics.

    Values are limited to numeric identifiers, the chat type, and optional
    username/language code. Never include message text, captions, contact or
    phone data, file IDs, URLs, names, or any other payload content.
    """
    context: dict = {}
    update_id = payload.get("update_id")
    try:
        context["update_id"] = int(update_id)
    except (KeyError, TypeError, ValueError):
        pass
    chat = None
    sender = None
    message = payload.get("message")
    if isinstance(message, dict):
        chat = message.get("chat")
        sender = message.get("from")
    callback = payload.get("callback_query")
    if chat is None and isinstance(callback, dict) and isinstance(callback.get("message"), dict):
        chat = callback["message"].get("chat")
        if sender is None:
            sender = callback.get("from")
    if isinstance(chat, dict):
        chat_type = chat.get("type")
        if isinstance(chat_type, str):
            context["chat_type"] = chat_type
        try:
            context["chat_id"] = int(chat["id"])
        except (KeyError, TypeError, ValueError):
            pass
    if isinstance(sender, dict):
        try:
            context["sender_id"] = int(sender["id"])
        except (KeyError, TypeError, ValueError):
            pass
        username = sender.get("username")
        if isinstance(username, str) and username:
            context["sender_username"] = username
        language_code = sender.get("language_code")
        if isinstance(language_code, str) and language_code:
            context["sender_language_code"] = language_code
    return context


def _sender_log_args(context: dict) -> tuple:
    """Flatten safe sender metadata into fixed %-style log arguments."""
    return (
        context.get("update_id"),
        context.get("chat_id"),
        context.get("chat_type"),
        context.get("sender_id"),
        context.get("sender_username"),
        context.get("sender_language_code"),
    )


@csrf_exempt
@require_POST
def telegram_webhook(request):
    """Validate Telegram before parsing and enqueue one private update quickly."""
    config = TelegramBotConfig.objects.filter(is_active=True).first()
    if not config or not config.bot_id:
        logger.warning(
            "event=%s stage=%s reason=%s",
            "webhook_rejected",
            "inactive_config",
            "no_active_bot_configuration",
        )
        return JsonResponse({"ok": False}, status=404)
    try:
        expected_secret = webhook_secret(config)
    except TelegramConfigurationError:
        logger.exception(
            "event=%s stage=%s reason=%s",
            "webhook_rejected",
            "config_secret_unavailable",
            "webhook_secret_unavailable",
        )
        return JsonResponse({"ok": False}, status=503)
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not supplied_secret or not secrets.compare_digest(supplied_secret, expected_secret):
        logger.warning(
            "event=%s stage=%s reason=%s",
            "webhook_rejected",
            "secret_mismatch",
            "missing_or_invalid_secret_header",
        )
        return JsonResponse({"ok": False}, status=403)
    if len(request.body) > 1_000_000:
        logger.warning(
            "event=%s stage=%s reason=%s body_bytes=%s",
            "webhook_rejected",
            "body_too_large",
            "payload_exceeds_limit",
            len(request.body),
        )
        return JsonResponse({"ok": False}, status=413)
    try:
        payload = json.loads(request.body)
    except (TypeError, json.JSONDecodeError):
        logger.exception(
            "event=%s stage=%s reason=%s",
            "webhook_rejected",
            "json_decode",
            "malformed_payload",
        )
        return JsonResponse({"ok": False}, status=400)
    if not isinstance(payload, dict) or isinstance(payload.get("update_id"), bool):
        logger.warning(
            "event=%s stage=%s reason=%s",
            "webhook_rejected",
            "invalid_payload",
            "non_object_payload_or_bool_update_id",
        )
        return JsonResponse({"ok": False}, status=400)
    try:
        update_number = int(payload["update_id"])
    except (KeyError, TypeError, ValueError):
        logger.warning(
            "event=%s stage=%s reason=%s",
            "webhook_rejected",
            "invalid_update_id",
            "update_id_not_an_integer",
        )
        return JsonResponse({"ok": False}, status=400)
    sender = _webhook_sender_context(payload)
    if _private_chat_id(payload) is None:
        logger.info(
            "event=%s reason=%s update_id=%s chat_id=%s chat_type=%s sender_id=%s sender_username=%s sender_language_code=%s",
            "webhook_ignored",
            "non_private_chat",
            *_sender_log_args(sender),
        )
        return JsonResponse({"ok": True, "ignored": True})

    try:
        with transaction.atomic():
            update, created = TelegramWebhookUpdate.objects.get_or_create(
                bot_id=config.bot_id,
                update_id=update_number,
                defaults={"payload": payload},
            )
    except IntegrityError:
        logger.debug(
            "event=%s stage=%s reason=%s update_id=%s",
            "webhook_duplicate_conflict",
            "persist",
            "concurrent_duplicate_insert",
            update_number,
        )
        update = TelegramWebhookUpdate.objects.get(bot_id=config.bot_id, update_id=update_number)
        created = False
    if update.processed_at is None and update.processing_started_at is None:
        # A broker failure after the row commit must not lose the update: the
        # retry sees the same unprocessed row and enqueues it again.
        def _enqueue_update():
            try:
                process_telegram_update.delay(update.pk)
            except Exception:  # noqa: BLE001 - the beat recovery is the fallback
                logger.warning("telegram update enqueue failed", exc_info=True)

        transaction.on_commit(_enqueue_update)
    if created:
        logger.info(
            "event=%s created=%s update_id=%s chat_id=%s chat_type=%s sender_id=%s sender_username=%s sender_language_code=%s",
            "webhook_accepted",
            created,
            *_sender_log_args(sender),
        )
    else:
        logger.info(
            "event=%s created=%s update_id=%s chat_id=%s chat_type=%s sender_id=%s sender_username=%s sender_language_code=%s",
            "webhook_duplicate",
            created,
            *_sender_log_args(sender),
        )
    return JsonResponse({"ok": True, "duplicate": not created})


@require_POST
@login_required
def telegram_unlink(request):
    if not is_admin(request.user):
        return JsonResponse({"error": _("Only administrators may unlink a Telegram account.")}, status=403)
    unlink_telegram_account(request.user)
    messages.success(request, _("Your Telegram account was unlinked."))
    return redirect("view-profile")


TELEGRAM_CONVERSATION_STATUSES = frozenset(
    {
        "pending",
        "processed",
    }
)
TELEGRAM_MESSAGE_POLL_BATCH_SIZE = 100


def _latest_user_message_queryset():
    return TelegramMessage.objects.filter(
        conversation=OuterRef("pk"),
    ).exclude(
        content_type=TelegramMessage.ContentType.DIGEST,
    ).order_by("-created_at", "-pk")


def _latest_inbound_message_queryset():
    return TelegramMessage.objects.filter(
        conversation=OuterRef("pk"),
        direction=TelegramMessage.Direction.INBOUND,
    ).exclude(
        content_type=TelegramMessage.ContentType.DIGEST,
    ).order_by("-created_at", "-pk")


def _conversation_queryset():
    """Conversation rows with the annotations every chat surface depends on."""
    return TelegramConversation.objects.select_related(
        "user", "claimed_by", "handled_by", "admin_read_by",
    ).annotate(
        latest_inbound_at=Subquery(
            _latest_inbound_message_queryset().values("created_at")[:1],
        ),
        is_unread=unread_conversation_filter(),
    )


def _representative_conversations():
    latest_conversation = TelegramConversation.objects.filter(
        user_id=OuterRef("user_id"),
    ).order_by(
        F("last_message_at").desc(nulls_last=True),
        F("updated_at").desc(nulls_last=True),
        "-pk",
    )
    return TelegramConversation.objects.filter(
        pk=Subquery(latest_conversation.values("pk")[:1]),
    )


def _conversation_search_queryset(search: str):
    queryset = _representative_conversations()
    if search:
        search = normalize_search_text(search)
        queryset = queryset.filter(
            normalized_contains_q(
                ("user__username", "user__first_name", "user__last_name", "user__email"),
                search,
            )
            | Q(
                user__telegram_conversations__messages__text__normalized_contains=search
            )
        ).distinct()
    return queryset


def _active_conversation_id(request) -> int | None:
    """Return the conversation id the request marks as open, when valid."""
    try:
        active_id = int(request.GET.get("active", ""))
    except (TypeError, ValueError):
        return None
    return active_id if active_id > 0 else None


def _conversation_list_context(request):
    search = normalize_search_text(request.GET.get("search", "").strip()[:120])
    status = request.GET.get("status", "").strip()
    if status not in TELEGRAM_CONVERSATION_STATUSES:
        status = ""
    searched = _conversation_search_queryset(search).select_related(
        "user", "claimed_by", "handled_by", "admin_read_by",
    ).annotate(
        latest_user_message_at=Subquery(_latest_user_message_queryset().values("created_at")[:1]),
        latest_user_message_text=Subquery(_latest_user_message_queryset().values("text")[:1]),
        latest_user_message_content_type=Subquery(_latest_user_message_queryset().values("content_type")[:1]),
        latest_inbound_at=Subquery(_latest_inbound_message_queryset().values("created_at")[:1]),
    ).annotate(
        is_unread=unread_conversation_filter(),
    )
    conversations = searched
    if status == "pending":
        conversations = conversations.filter(unread_conversation_filter())
    elif status == "processed":
        conversations = conversations.filter(processed_conversation_filter())
    conversations = conversations.order_by(
        F("last_message_at").desc(nulls_last=True), "-pk"
    )
    page_obj = Paginator(conversations, 25).get_page(request.GET.get("page", 1))
    level_labels = current_level_labels(
        conversation.user_id for conversation in page_obj
    )
    for conversation in page_obj:
        conversation.current_level_label = level_labels.get(
            conversation.user_id,
            _("Level not assigned"),
        )
    return {
        "page_obj": page_obj,
        "pagination_query": pagination_query_string(request, exclude=("page", "start_page", "active")),
        "breadcrumb_items": generate_breadcrumb([
            (_("Admin"), reverse("admin-panel")),
            (_("Telegram Support Chat"), None),
        ]),
        "search": search,
        "status": status,
        # The row of the conversation that is open in the panel; it survives a
        # list refresh, which keeps the highlight stable while polling.
        "active_conversation_id": _active_conversation_id(request),
        "conversation_list_url": reverse("telegram-conversations"),
        "mark_all_read_url": reverse("telegram-conversations-mark-all-read"),
        "unread_count": count_unread_conversations(),
    }


@capability_required(can_manage_announcements)
@require_GET
def telegram_conversations(request):
    fragment = request.GET.get("fragment")
    if fragment and not is_htmx(request):
        return redirect("telegram-conversations")
    if not fragment and request.GET.get("page"):
        query = urlencode({key: request.GET[key] for key in ("search", "status") if request.GET.get(key)})
        url = reverse("telegram-conversations")
        return redirect(f"{url}?{query}" if query else url)
    context = _conversation_list_context(request)
    if fragment == "1":
        return render(request, "partials/telegram_conversation_list.html", context)
    if fragment == "items":
        return render(request, "partials/telegram_conversation_items.html", context)

    start_search = normalize_search_text(request.GET.get("start_search", "").strip()[:120])
    linked_users = TelegramAccount.objects.filter(
        is_active=True,
    ).select_related("user", "user__role")
    if start_search:
        linked_users = linked_users.filter(
            normalized_contains_q(
                ("user__username", "user__first_name", "user__last_name", "user__email"),
                start_search,
            )
        )
    active_conversation = TelegramConversation.objects.filter(
        user_id=OuterRef("user_id"),
        status__in=(TelegramConversation.Status.OPEN, TelegramConversation.Status.CLAIMED),
    ).order_by("pk")
    linked_users = linked_users.annotate(
        active_conversation_id=Subquery(active_conversation.values("pk")[:1]),
    ).order_by("user__first_name", "user__last_name", "user__username", "user__pk")
    context.update({
        "start_search": start_search,
        "linked_user_page_obj": Paginator(linked_users, 10).get_page(
            request.GET.get("start_page", 1)
        ),
    })
    # The start-conversation search is a modal list, not a page navigation:
    # answering it with the whole inbox page made every keystroke render the
    # shell only for hx-select to throw it away.
    if fragment == "linked-users":
        return render(request, "partials/telegram_linked_user_list.html", context)
    return render_page(request, "telegram_conversations.html", "partials/telegram_conversations_content.html", context)


def _valid_reply_target(conversation_id: int, value: str | None) -> int | None:
    if not value:
        return None
    try:
        message_id = int(value)
    except (TypeError, ValueError):
        return None
    if message_id <= 0:
        return None
    if not TelegramMessage.objects.filter(
        conversation_id=conversation_id,
        pk=message_id,
        direction=TelegramMessage.Direction.INBOUND,
    ).exists():
        return None
    return message_id


def _conversation_detail_context(
    request,
    conversation,
    reply_form=None,
    panel_notice=None,
    include_conversation_list=False,
):
    own_admin_chat_id = TelegramAccount.objects.filter(
        user_id=request.user.pk,
        is_active=True,
    ).values_list("telegram_chat_id", flat=True).first()
    messages_queryset = TelegramMessage.objects.filter(
        conversation_id=conversation.pk,
    ).exclude(
        content_type=TelegramMessage.ContentType.DIGEST,
    ).select_related(
        "sender_user", "telegram_deleted_by", "resolved_by",
        "resolution_reply", "resolution_reply__sender_user",
        "answered_by", "answer_reply",
    ).prefetch_related("attachments").order_by("created_at", "pk")

    # A digest row is the alert delivered to an admin's Telegram, not a chat
    # message: it is outbound while carrying the student's text, and after a
    # reply its text also contains the answer. Rendering it put the student's
    # message on the admin side and repeated the reply, so the timeline shows
    # only real messages and each inbound row carries its alert state instead.
    def annotate_digest_alerts(messages):
        # Alerts belong to one admin account. Without a linked chat the viewer
        # has no alert of their own to act on, and the delete endpoint would
        # reject the action, so no alert state is attached at all.
        if own_admin_chat_id is None:
            return
        inbound_ids = [
            message.pk for message in messages
            if message.direction == TelegramMessage.Direction.INBOUND
        ]
        if not inbound_ids:
            return
        digests = TelegramMessage.objects.filter(
            source_message_id__in=inbound_ids,
            content_type=TelegramMessage.ContentType.DIGEST,
            telegram_chat_id=own_admin_chat_id,
        ).order_by("pk")
        latest = {}
        for digest in digests:
            latest[digest.source_message_id] = digest
        for message in messages:
            message.digest_alert = latest.get(message.pk)
    after_raw = request.GET.get("after")
    message_items = None
    messages_page_obj = None
    latest_message_pk = None
    oob_state = False
    state_values = TelegramMessage.objects.filter(
        conversation_id=conversation.pk,
    ).aggregate(
        max_pk=Max("pk"),
        max_answered=Max("answered_at"),
        max_resolved=Max("resolved_at"),
        max_sent=Max("sent_at"),
    )
    message_state = "|".join(
        str(value or "")
        for value in (
            state_values["max_pk"],
            state_values["max_answered"],
            state_values["max_resolved"],
            state_values["max_sent"],
        )
    )
    if after_raw is not None:
        try:
            after_id = int(after_raw)
        except (TypeError, ValueError):
            after_id = 0
        poll_state = request.GET.get("state")
        if poll_state and poll_state != message_state:
            message_items = list(
                messages_queryset.order_by("-created_at", "-pk")[
                    :TELEGRAM_MESSAGE_POLL_BATCH_SIZE
                ]
            )[::-1]
            oob_state = True
        else:
            message_items = list(
                messages_queryset.filter(pk__gt=after_id)[:TELEGRAM_MESSAGE_POLL_BATCH_SIZE]
            )
    else:
        paginator = Paginator(messages_queryset, 30)
        requested_page = request.GET.get("page")
        page_number = requested_page or paginator.num_pages or 1
        messages_page_obj = paginator.get_page(page_number)
        latest_message_pk = messages_queryset.values_list("pk", flat=True).last()
    if message_items is not None:
        annotate_digest_alerts(message_items)
    elif messages_page_obj is not None:
        annotate_digest_alerts(list(messages_page_obj.object_list))
    reply_to_message_id = _valid_reply_target(
        conversation.pk,
        request.GET.get("reply_to"),
    )
    if reply_form is None:
        reply_form = TelegramSupportReplyForm(
            initial={
                "reply_to_message_id": reply_to_message_id,
            }
        )
    list_context = None
    if include_conversation_list:
        # The conversations column is page state and no fragment touches it, so
        # a panel/poll/items response never builds that list query.
        list_context = _conversation_list_context(request)
    return {
        **(list_context or {}),
        # The conversations column lives beside the panel on this page too, so
        # the same bounded list context feeds it and the open row is marked.
        "active_conversation_id": conversation.pk,
        "conversation": conversation,
        "show_contact_pii": is_admin(request.user),
        "conversation_level": current_level_labels([conversation.user_id]).get(
            conversation.user_id,
            _("Level not assigned"),
        ),
        "messages_page_obj": messages_page_obj,
        "message_items": message_items,
        "latest_message_pk": latest_message_pk,
        "message_state": message_state,
        "oob_state": oob_state,
        "reply_form": reply_form,
        "reply_url": reverse("telegram-conversation-reply", kwargs={"conversation_id": conversation.pk}),
        "detail_url": reverse("telegram-conversation-detail", kwargs={"conversation_id": conversation.pk}),
        "panel_url": reverse("telegram-conversation-detail", kwargs={"conversation_id": conversation.pk}),
        "mark_read_url": reverse("telegram-conversation-mark-read", kwargs={"conversation_id": conversation.pk}),
        "claim_url": reverse("telegram-conversation-claim", kwargs={"conversation_id": conversation.pk}),
        "release_url": reverse("telegram-conversation-release", kwargs={"conversation_id": conversation.pk}),
        "conversation_list_url": reverse("telegram-conversations"),
        "breadcrumb_items": generate_breadcrumb([
            (_("Admin"), reverse("admin-panel")),
            (_("Telegram Support Chat"), reverse("telegram-conversations")),
            (conversation.user.get_full_name() or conversation.user.username, None),
        ]),
        "search": request.GET.get("search", "").strip()[:120],
        "status": request.GET.get("status", "").strip(),
        "reply_to_message_id": reply_to_message_id,
        "panel_notice": panel_notice,
    }


@capability_required(can_manage_announcements)
@require_GET
def telegram_conversation_detail(request, conversation_id):
    fragment = request.GET.get("fragment")
    if fragment and not is_htmx(request):
        return redirect("telegram-conversation-detail", conversation_id=conversation_id)
    if not fragment and request.GET.get("page"):
        return redirect("telegram-conversation-detail", conversation_id=conversation_id)
    conversation = get_object_or_404(_conversation_queryset(), pk=conversation_id)
    # Only the page render owns the conversations column; the panel, the older
    # page and the poll are single-region fragments.
    context = _conversation_detail_context(
        request,
        conversation,
        include_conversation_list=not fragment,
    )
    if fragment == "panel":
        return render(request, "partials/telegram_chat_panel.html", context)
    if fragment == "items":
        context["message_items"] = list(context["messages_page_obj"].object_list)
        context["include_older_sentinel"] = True
        return render(request, "partials/telegram_message_items.html", context)
    if fragment == "1":
        if context.get("message_items") is not None:
            return render(request, "partials/telegram_message_items.html", context)
        return render(request, "partials/telegram_message_list.html", context)
    return render_page(request, "telegram_conversation_detail.html", "partials/telegram_conversation_detail_content.html", context)


def _finalized_telegram_attachment(
    request,
    field_name: str = "attachment",
    *,
    token: str = "",
    final_folder: str = "Telegram Support/Web",
):
    """Return a browser-uploaded Telegram attachment as an ordinary file object."""

    purpose = DirectUploadAuthorization.Purpose.TELEGRAM_ATTACHMENT
    finalized = finalize_direct_upload(
        actor=request.user,
        token=token or (request.POST.get(f"direct_upload_token_{field_name}") or "").strip(),
        expected_purpose=purpose,
        final_folder=final_folder,
    )
    payload = read_finalized_payload(
        finalized,
        purpose=purpose,
        max_bytes=int(PURPOSE_LIMITS[purpose]["max_bytes"]),
    )
    return SimpleUploadedFile(
        finalized.original_filename,
        payload,
        content_type=finalized.content_type,
    )


@capability_required(can_manage_announcements)
@require_POST
def telegram_conversation_reply(request, conversation_id):
    conversation = get_object_or_404(_conversation_queryset(), pk=conversation_id)
    panel_request = request.GET.get("fragment") == "panel"
    # A browser upload is materialized before validation, because the form's
    # own rule is "text or one attachment" and it must see the attachment.
    files = None
    attachment_error = body_upload_rejection(request, ("attachment",)) or ""
    if not attachment_error and (request.POST.get("direct_upload_token_attachment") or "").strip():
        try:
            files = {"attachment": _finalized_telegram_attachment(request)}
        except DirectUploadError as exc:
            attachment_error = exc.message
    form = TelegramSupportReplyForm(request.POST, files)
    if attachment_error:
        form.add_error("attachment", attachment_error)
    if not form.is_valid():
        context = _conversation_detail_context(
            request,
            conversation,
            form,
            include_conversation_list=not panel_request,
        )
        if panel_request:
            return render(request, "partials/telegram_chat_panel.html", context, status=200)
        return render_page(
            request,
            "telegram_conversation_detail.html",
            "partials/telegram_conversation_detail_content.html",
            context,
            status=400,
        )

    config = TelegramBotConfig.objects.filter(is_active=True).first()
    student_linked = TelegramAccount.objects.filter(
        user_id=conversation.user_id,
        is_active=True,
    ).exists()
    if student_linked and not config:
        error_message = _("Telegram bot is not active.")
        form.add_error(None, error_message)
        if panel_request:
            return render(
                request,
                "partials/telegram_chat_panel.html",
                _conversation_detail_context(request, conversation, form),
            )
        messages.error(request, error_message)
        return redirect("telegram-conversation-detail", conversation_id=conversation.pk)
    try:
        # A student without an active Telegram link is answered in the in-app
        # chat only, so no bot is needed for that conversation.
        bot = (
            telebot.TeleBot(stored_token(config), parse_mode=None, threaded=False)
            if config
            else None
        )
        attachment = form.cleaned_data.get("attachment")
        if attachment is not None:
            reply_with_attachment_to_conversation(
                bot,
                admin=request.user,
                conversation_id=conversation.pk,
                text=form.cleaned_data["message"],
                uploaded_file=attachment,
                target_message_id=form.cleaned_data.get("reply_to_message_id"),
                origin=TelegramMessage.Origin.WEB,
            )
        else:
            reply_to_conversation(
                bot,
                admin=request.user,
                conversation_id=conversation.pk,
                text=form.cleaned_data["message"],
                target_message_id=form.cleaned_data.get("reply_to_message_id"),
                origin=TelegramMessage.Origin.WEB,
            )
    except SupportReplyError as exc:
        form.add_error(None, str(exc))
        if not panel_request:
            messages.error(request, str(exc))
    except TelegramConfigurationError:
        form.add_error(None, _("Telegram bot configuration is unavailable."))
        if not panel_request:
            messages.error(request, _("Telegram bot configuration is unavailable."))
    except Exception:
        form.add_error(None, _("The reply could not be delivered."))
        if not panel_request:
            messages.error(request, _("The reply could not be delivered."))
    else:
        if not panel_request:
            messages.success(request, _("Reply sent successfully."))
    if panel_request:
        refreshed = get_object_or_404(_conversation_queryset(), pk=conversation.pk)
        return render(
            request,
            "partials/telegram_chat_panel.html",
            _conversation_detail_context(
                request,
                refreshed,
                TelegramSupportReplyForm() if not form.errors else form,
                None if form.errors else _("Reply sent successfully."),
            ),
        )
    return redirect("telegram-conversation-detail", conversation_id=conversation.pk)


@capability_required(can_manage_announcements)
@require_POST
def telegram_start_conversation(request, user_id):
    try:
        conversation = start_conversation(admin=request.user, user_id=user_id)
    except SupportReplyError as exc:
        messages.error(request, str(exc))
        # Return to the conversations page: the HTMX transition contract
        # selects #content, which the user profile does not contain.
        return redirect("telegram-conversations")
    return redirect("telegram-conversation-detail", conversation_id=conversation.pk)


@capability_required(can_manage_announcements)
@require_POST
def telegram_conversation_mark_read(request, conversation_id):
    """Record one conversation as read; the panel then hides its unread action."""
    try:
        mark_conversation_read(conversation_id=conversation_id, admin=request.user)
    except SupportReplyError as exc:
        messages.error(request, str(exc))
        return redirect("telegram-conversations")
    if request.GET.get("fragment") == "panel":
        conversation = get_object_or_404(_conversation_queryset(), pk=conversation_id)
        return render(
            request,
            "partials/telegram_chat_panel.html",
            _conversation_detail_context(
                request,
                conversation,
                panel_notice=_("Conversation marked as read."),
            ),
        )
    messages.success(request, _("Conversation marked as read."))
    return redirect("telegram-conversation-detail", conversation_id=conversation_id)


@capability_required(can_manage_announcements)
@require_POST
def telegram_conversation_claim_view(request, conversation_id):
    panel_request = request.GET.get("fragment") == "panel"
    try:
        claim_conversation(conversation_id=conversation_id, admin=request.user)
    except SupportReplyError as exc:
        if not panel_request:
            messages.error(request, str(exc))
            return redirect("telegram-conversation-detail", conversation_id=conversation_id)
        notice = str(exc)
    else:
        notice = _("Conversation assigned to you.")
        if not panel_request:
            messages.success(request, notice)
            return redirect("telegram-conversation-detail", conversation_id=conversation_id)
    conversation = get_object_or_404(_conversation_queryset(), pk=conversation_id)
    return render(
        request,
        "partials/telegram_chat_panel.html",
        _conversation_detail_context(request, conversation, panel_notice=notice),
    )


@capability_required(can_manage_announcements)
@require_POST
def telegram_conversation_release_view(request, conversation_id):
    panel_request = request.GET.get("fragment") == "panel"
    try:
        release_conversation(conversation_id=conversation_id, admin=request.user)
    except SupportReplyError as exc:
        if not panel_request:
            messages.error(request, str(exc))
            return redirect("telegram-conversation-detail", conversation_id=conversation_id)
        notice = str(exc)
    else:
        notice = _("Conversation returned to the open queue.")
        if not panel_request:
            messages.success(request, notice)
            return redirect("telegram-conversation-detail", conversation_id=conversation_id)
    conversation = get_object_or_404(_conversation_queryset(), pk=conversation_id)
    return render(
        request,
        "partials/telegram_chat_panel.html",
        _conversation_detail_context(request, conversation, panel_notice=notice),
    )


@capability_required(can_manage_announcements)
@require_POST
def telegram_conversation_message_delete(request, conversation_id, message_id):
    panel_request = request.GET.get("fragment") == "panel"
    config = TelegramBotConfig.objects.filter(is_active=True).first()
    if config is None:
        error = _("Telegram bot is not active.")
        if panel_request:
            conversation = get_object_or_404(_conversation_queryset(), pk=conversation_id)
            return render(
                request,
                "partials/telegram_chat_panel.html",
                _conversation_detail_context(request, conversation, panel_notice=error),
                status=400,
            )
        messages.error(request, error)
        return redirect("telegram-conversation-detail", conversation_id=conversation_id)
    result = None
    response_status = 200
    try:
        bot = telebot.TeleBot(stored_token(config), parse_mode=None, threaded=False)
        result = delete_support_message(
            bot,
            admin=request.user,
            conversation_id=conversation_id,
            message_id=message_id,
        )
    except SupportReplyError as exc:
        error = str(exc)
        response_status = 400
        if not panel_request:
            messages.error(request, error)
    except TelegramConfigurationError:
        error = _("Telegram bot configuration is unavailable.")
        response_status = 400
        if not panel_request:
            messages.error(request, error)
    except Exception:
        error = _("The Telegram message could not be deleted.")
        response_status = 400
        if not panel_request:
            messages.error(request, error)
    else:
        if result.status == "deleted":
            error = _("Message deleted from Telegram.")
        elif result.status == "expired":
            error = _("This message is older than 48 hours and remains in Telegram.")
        else:
            error = _("Telegram could not delete this message.")
            response_status = 400
        if result.reopened_conversation:
            error = _("Message deleted from Telegram. The conversation is open again.")
        if not panel_request:
            messages.success(request, error)
    if panel_request:
        conversation = get_object_or_404(_conversation_queryset(), pk=conversation_id)
        return render(
            request,
            "partials/telegram_chat_panel.html",
            _conversation_detail_context(request, conversation, panel_notice=error),
            status=response_status,
        )
    return redirect("telegram-conversation-detail", conversation_id=conversation_id)


@capability_required(can_manage_announcements)
@require_POST
def telegram_conversations_mark_all_read(request):
    """Record every unseen inbound conversation as read for the current operator."""
    try:
        marked_count = mark_all_conversations_read(admin=request.user)
    except SupportReplyError as exc:
        messages.error(request, str(exc))
        return redirect("telegram-conversations")
    messages.success(request, _("Marked %(count)s conversation(s) as read.") % {"count": marked_count})
    if is_htmx(request) or request.GET.get("fragment") == "1":
        context = _conversation_list_context(request)
        return append_message_toasts(
            request,
            render(request, "partials/telegram_conversation_list.html", context),
        )
    return redirect("telegram-conversations")


@capability_required(can_manage_announcements)
@require_POST
def telegram_admin_unlink(request, user_id):
    """Unlink the Telegram account of one user from the admin user page."""
    user = get_object_or_404(User, pk=user_id)
    unlink_telegram_account(user)
    messages.success(
        request,
        _("%(name)s's Telegram account was unlinked.")
        % {"name": user.get_full_name() or user.username},
    )
    return redirect("user-profile", user_id=user.pk)


@capability_required(can_manage_announcements)
def telegram_attachment(request, attachment_id):
    """Stream one support attachment with byte-range support for media playback."""
    attachment = get_object_or_404(TelegramAttachment, pk=attachment_id)
    if not attachment.is_available or not attachment.r2_key:
        raise Http404
    return stream_support_attachment(request, attachment)


def _broadcast_year_context():
    links = list(active_broadcast_year())
    active_year = AcademicYear.objects.filter(is_active=True).first()
    choices = [(ALL_LEVEL_VALUE, _("All levels"))]
    choices.extend((str(link.level_id), link.level.display_name) for link in links)
    return active_year, links, choices


def _broadcast_target_label(broadcast):
    if broadcast.level:
        return str(broadcast.level.display_name)
    return str(_("All levels"))


@capability_required(can_manage_announcements)
@require_GET
def telegram_broadcasts(request):
    broadcasts = TelegramBroadcast.objects.select_related(
        "academic_year", "level", "created_by"
    ).order_by("-created_at", "-pk")
    page_obj = Paginator(broadcasts, 25).get_page(request.GET.get("page", 1))
    context = {
        "page_obj": page_obj,
        "pagination_query": pagination_query_string(request),
        "breadcrumb_items": generate_breadcrumb([
            (_("Admin"), reverse("admin-panel")),
            (_("Telegram Broadcasts"), None),
        ]),
        "broadcast_list_url": reverse("telegram-broadcasts"),
        "compose_url": reverse("telegram-broadcast-create"),
    }
    if request.GET.get("fragment") == "1":
        return render(request, "partials/telegram_broadcast_list.html", context)

    # Drawer fragment: one broadcast peek for the shared drawer. A direct browser
    # hit returns to the list instead of rendering a bare fragment.
    if request.GET.get("fragment") == "broadcast":
        if request.headers.get("HX-Request") != "true":
            return redirect("telegram-broadcasts")
        raw_id = request.GET.get("id", "")
        if not raw_id.isdigit():
            return HttpResponse(status=404)
        broadcast = (
            TelegramBroadcast.objects.select_related("academic_year", "level", "created_by")
            .filter(pk=int(raw_id))
            .first()
        )
        if broadcast is None:
            return HttpResponse(status=404)
        return render(request, "partials/drawer/broadcast_peek.html", {
            "broadcast": broadcast,
            "detail_url": reverse("telegram-broadcast-detail", args=[broadcast.pk]),
            "target_label": (
                broadcast.level.display_name if broadcast.level else _("All active students")
            ),
        })

    return render_page(request, "telegram_broadcasts.html", "partials/telegram_broadcasts_content.html", context)


@capability_required(can_manage_announcements)
def telegram_broadcast_create(request):
    active_year, links, choices = _broadcast_year_context()
    form = TelegramBroadcastForm(
        request.POST or None,
        None,
        level_choices=choices,
    )
    broadcast_rejection = (
        body_upload_rejection(request, ("attachments",)) if request.method == "POST" else None
    )
    if broadcast_rejection:
        form.add_error("attachments", broadcast_rejection)
    context = {
        "broadcast_form": form,
        "active_year": active_year,
        "levels": links,
        "compose_url": reverse("telegram-broadcast-create"),
        "broadcast_list_url": reverse("telegram-broadcasts"),
        "breadcrumb_items": generate_breadcrumb([
            (_("Admin"), reverse("admin-panel")),
            (_("Telegram Broadcasts"), reverse("telegram-broadcasts")),
            (_("Compose Broadcast"), None),
        ]),
        "max_attachment_bytes": MAX_BROADCAST_ATTACHMENT_BYTES,
    }
    if request.method != "POST":
        return render_page(request, "telegram_broadcast.html", "partials/telegram_broadcast_content.html", context)
    if not form.is_valid():
        return render_page(request, "telegram_broadcast.html", "partials/telegram_broadcast_content.html", context, status=400)
    attachment_tokens = request.POST.getlist("direct_upload_token_attachments")
    if attachment_tokens:
        try:
            form.cleaned_data["attachments"] = [
                _finalized_telegram_attachment(
                    request,
                    token=token,
                    final_folder="Telegram Broadcast",
                )
                for token in attachment_tokens
            ]
        except DirectUploadError as exc:
            form.add_error("attachments", exc.message)
            return render_page(request, "telegram_broadcast.html", "partials/telegram_broadcast_content.html", context, status=400)
    if active_year is None:
        form.add_error(None, _("There is no active academic year."))
        return render_page(request, "telegram_broadcast.html", "partials/telegram_broadcast_content.html", context, status=400)
    level_value = form.cleaned_data["level"]
    level_id = None if level_value == ALL_LEVEL_VALUE else int(level_value)
    try:
        broadcast = create_broadcast_draft(
            actor=request.user,
            academic_year_id=active_year.pk,
            level_id=level_id,
            message=form.cleaned_data["message"],
            files=form.cleaned_data.get("attachments") or [],
        )
    except (BroadcastError, ValueError) as exc:
        form.add_error(None, str(exc))
        return render_page(request, "telegram_broadcast.html", "partials/telegram_broadcast_content.html", context, status=400)
    return redirect("telegram-broadcast-confirm-page", broadcast_id=broadcast.pk)


@capability_required(can_manage_announcements)
@require_GET
def telegram_broadcast_confirm_page(request, broadcast_id):
    broadcast = get_object_or_404(
        TelegramBroadcast.objects.select_related("academic_year", "level", "created_by"),
        pk=broadcast_id,
    )
    if broadcast.status != TelegramBroadcast.Status.DRAFT:
        messages.info(request, _("This broadcast has already left the confirmation stage."))
        return redirect("telegram-broadcast-detail", broadcast_id=broadcast.pk)
    try:
        active_year, _links, _choices = _broadcast_year_context()
        if active_year is None or active_year.pk != broadcast.academic_year_id:
            raise BroadcastError(_("The broadcast target must use the active academic year."))
        recipient_preview_count = recipient_queryset(broadcast).count()
    except BroadcastError as exc:
        messages.error(request, str(exc))
        return redirect("telegram-broadcasts")
    return render_page(
        request,
        "telegram_broadcast_confirm.html",
        "partials/telegram_broadcast_confirm_content.html",
        {
            "broadcast": broadcast,
            "active_year": active_year,
            "target_level": broadcast.level,
            "target_label": _broadcast_target_label(broadcast),
            "attachments": broadcast.attachments.all(),
            "recipient_preview_count": recipient_preview_count,
            "confirm_url": reverse("telegram-broadcast-confirm", kwargs={"broadcast_id": broadcast.pk}),
            "cancel_url": reverse("telegram-broadcast-cancel", kwargs={"broadcast_id": broadcast.pk}),
            "broadcast_list_url": reverse("telegram-broadcasts"),
            "breadcrumb_items": generate_breadcrumb([
                (_("Admin"), reverse("admin-panel")),
                (_("Telegram Broadcasts"), reverse("telegram-broadcasts")),
                (_("Confirm Broadcast"), None),
            ]),
        },
    )


@capability_required(can_manage_announcements)
@require_POST
def telegram_broadcast_confirm(request, broadcast_id):
    try:
        broadcast = confirm_broadcast(broadcast_id, request.user)
    except (BroadcastError, TelegramBroadcast.DoesNotExist) as exc:
        messages.error(request, str(exc) or _("The broadcast could not be queued."))
        return redirect("telegram-broadcasts")
    messages.success(request, _("The broadcast was confirmed and queued for delivery."))
    return redirect("telegram-broadcast-detail", broadcast_id=broadcast.pk)


@capability_required(can_manage_announcements)
@require_POST
def telegram_broadcast_cancel(request, broadcast_id):
    try:
        cancel_broadcast(broadcast_id, request.user)
    except (BroadcastError, TelegramBroadcast.DoesNotExist) as exc:
        messages.error(request, str(exc) or _("The broadcast could not be cancelled."))
    else:
        messages.success(request, _("The broadcast draft was cancelled."))
    return redirect("telegram-broadcasts")


@capability_required(can_manage_announcements)
@require_GET
def telegram_broadcast_detail(request, broadcast_id):
    broadcast = get_object_or_404(
        TelegramBroadcast.objects.select_related("academic_year", "level", "created_by", "confirmed_by"),
        pk=broadcast_id,
    )
    recipients = broadcast.recipients.annotate(
        telegram_message_count=Count("messages"),
        telegram_messages_deleted=Count(
            "messages",
            filter=Q(messages__deletion_status=TelegramBroadcastDeliveryMessage.DeletionStatus.DELETED),
        ),
        telegram_messages_expired=Count(
            "messages",
            filter=Q(messages__deletion_status=TelegramBroadcastDeliveryMessage.DeletionStatus.EXPIRED),
        ),
        telegram_messages_failed=Count(
            "messages",
            filter=Q(messages__deletion_status=TelegramBroadcastDeliveryMessage.DeletionStatus.FAILED),
        ),
        telegram_messages_remaining=Count(
            "messages",
            filter=~Q(messages__deletion_status__in=(
                TelegramBroadcastDeliveryMessage.DeletionStatus.DELETED,
                TelegramBroadcastDeliveryMessage.DeletionStatus.EXPIRED,
            )),
        ),
    ).order_by("pk")
    recipient_page_obj = Paginator(recipients, 50).get_page(request.GET.get("page", 1))
    monitor_row = monitored_jobs(family="telegram", selection={"telegram": [str(broadcast.pk)]}).first()
    return render_page(
        request,
        "telegram_broadcast_detail.html",
        "partials/telegram_broadcast_detail_content.html",
        {
            "broadcast": broadcast,
            "monitor_job": readable_job(monitor_row) if monitor_row else None,
            "job_status_url": reverse("background-job-status-batch"),
            "target_label": _broadcast_target_label(broadcast),
            "attachments": broadcast.attachments.all(),
            "recipient_page_obj": recipient_page_obj,
            "broadcast_list_url": reverse("telegram-broadcasts"),
            "redelivery_url": reverse("notification-redelivery", args=["telegram", broadcast.pk]),
            "confirm_url": reverse("telegram-broadcast-confirm-page", kwargs={"broadcast_id": broadcast.pk}),
            "cancel_url": reverse("telegram-broadcast-cancel", kwargs={"broadcast_id": broadcast.pk}),
            "breadcrumb_items": generate_breadcrumb([
                (_("Admin"), reverse("admin-panel")),
                (_("Telegram Broadcasts"), reverse("telegram-broadcasts")),
                (_("Broadcast Details"), None),
            ]),
        },
    )


@capability_required(can_manage_announcements)
@require_POST
def telegram_broadcast_recipient_delete(request, broadcast_id, recipient_id):
    try:
        result = delete_broadcast_recipient_messages(
            broadcast_id=broadcast_id,
            recipient_id=recipient_id,
            actor=request.user,
        )
    except BroadcastError as exc:
        messages.error(request, str(exc))
    else:
        if result.deleted:
            messages.success(request, _("Deleted %(count)s Telegram message(s) for this recipient.") % {"count": result.deleted})
        if result.expired:
            messages.warning(request, _("%(count)s Telegram message(s) are older than 48 hours and remain in Telegram.") % {"count": result.expired})
        if result.failed:
            messages.error(request, _("Telegram could not delete %(count)s message(s) for this recipient.") % {"count": result.failed})
        if not any((result.deleted, result.expired, result.failed)):
            messages.info(request, _("There are no Telegram messages left to delete for this recipient."))
    return redirect("telegram-broadcast-detail", broadcast_id=broadcast_id)


TELEGRAM_ACCOUNTS_PAGE_SIZE = 25
TELEGRAM_ACCOUNT_STATUS_VALUES = frozenset({"all", "linked", "unlinked", "mismatch"})
TELEGRAM_ACCOUNT_LEVEL_ALL = "all"


def _telegram_account_clip(value: str, limit: int = 120) -> str:
    return value.strip()[:limit]


def _telegram_account_level_id(value: str) -> int | None:
    """Return a positive Level primary key, or None for the unfiltered value."""
    try:
        level_id = int(value)
    except (TypeError, ValueError):
        return None
    if level_id < 1 or not Level.objects.filter(pk=level_id).exists():
        return None
    return level_id


def telegram_accounts_queryset(search: str = "", level_id: int | None = None, *, include_contact: bool = True):
    """Eligible LMS accounts with their Telegram link state and current level.

    The current level is the level of the student's active normal enrollment in
    the active academic year. Accounts without one (cadre or no active-year
    enrollment) carry no level and only appear under "All levels".
    """
    active_year_id = (
        AcademicYear.objects.filter(is_active=True)
        .values_list("pk", flat=True)
        .first()
    )
    current_level = Subquery(
        Enrollment.objects.filter(
            student=OuterRef("pk"),
            enrollment_type=Enrollment.Type.NORMAL,
            status=Enrollment.Status.ACTIVE,
            academic_year_level__academic_year_id=active_year_id,
        )
        .order_by("-pk")
        .values("academic_year_level__level_id")[:1]
    )
    users = (
        User.objects.filter(
            is_active=True,
            application_status="active",
            role__role__in=TELEGRAM_LINKABLE_ROLES,
        )
        .annotate(current_level_id=current_level)
        .select_related("role", "telegram_account")
        .order_by("first_name", "last_name", "username", "pk")
    )
    if level_id is not None:
        users = users.filter(current_level_id=level_id)
    if search:
        query = normalized_contains_q(
            ("username", "first_name", "last_name", "email"),
            search,
        )
        if include_contact:
            query |= Q(phone__icontains=search) | Q(telegram_account__phone__icontains=search)
        digits = "".join(character for character in search if character.isdigit())
        if digits and len(digits) <= 18:
            query |= Q(telegram_account__telegram_user_id=int(digits))
        users = users.filter(query)
    return users


def _telegram_account_status_queryset(
    status: str,
    search: str = "",
    level_id: int | None = None,
    *,
    include_contact: bool = True,
):
    users = telegram_accounts_queryset(
        search, level_id, include_contact=include_contact
    )
    if status == "linked":
        return users.filter(telegram_account__is_active=True)
    if status == "unlinked":
        return users.exclude(telegram_account__is_active=True)
    if status == "mismatch":
        return users.filter(
            telegram_account__is_active=True,
            telegram_account__phone__isnull=False,
        ).exclude(telegram_account__phone=F("phone"))
    return users


def _telegram_account_match_state(
    is_linked: bool,
    user: User,
    linked_phone: str | None,
) -> str:
    if not is_linked:
        return ""
    if not linked_phone:
        return "not_shared"
    if not user.phone:
        return "no_website_phone"
    return "matched" if normalize_phone(user.phone) == linked_phone else "different"


_TELEGRAM_ACCOUNT_MATCH_LABELS = {
    "matched": (_("Matched"), "success"),
    "different": (_("Not matched"), "danger"),
    "no_website_phone": (_("No website phone"), "warning"),
    "not_shared": (_("Not shared"), "muted"),
}


def _telegram_account_rows(page_obj):
    level_ids = {user.current_level_id for user in page_obj if user.current_level_id}
    level_names = {level.pk: str(level) for level in Level.objects.filter(pk__in=level_ids)}
    rows = []
    for user in page_obj:
        account = getattr(user, "telegram_account", None)
        is_linked = bool(account and account.is_active)
        linked_phone = account.phone if is_linked else None
        match_state = _telegram_account_match_state(is_linked, user, linked_phone)
        label, tone = _TELEGRAM_ACCOUNT_MATCH_LABELS.get(match_state, ("", ""))
        rows.append({
            "user": user,
            "account": account if is_linked else None,
            "is_linked": is_linked,
            "role_name": user.role.get_role_display() if user.role else "",
            "level_name": level_names.get(user.current_level_id, ""),
            "telegram_phone": linked_phone,
            "match_state": match_state,
            "match_label": label,
            "match_tone": tone,
        })
    return rows


@capability_required(can_manage_announcements)
@require_GET
def telegram_accounts(request):
    """Report of eligible accounts and their Telegram link/phone match state."""
    search = _telegram_account_clip(request.GET.get("search", ""))
    status = request.GET.get("status", "all").strip()
    if status not in TELEGRAM_ACCOUNT_STATUS_VALUES:
        status = "all"
    level_id = _telegram_account_level_id(request.GET.get("level", TELEGRAM_ACCOUNT_LEVEL_ALL).strip())
    level = str(level_id) if level_id is not None else TELEGRAM_ACCOUNT_LEVEL_ALL
    show_contact_pii = is_admin(request.user)
    scoped = telegram_accounts_queryset(
        search, level_id, include_contact=show_contact_pii
    )
    page_obj = Paginator(
        _telegram_account_status_queryset(
            status, search, level_id, include_contact=show_contact_pii
        ),
        TELEGRAM_ACCOUNTS_PAGE_SIZE,
    ).get_page(request.GET.get("page", 1))
    # One aggregate for every stat card instead of four separate counts.
    account_counts = scoped.aggregate(
        total=Count("pk"),
        linked=Count("pk", filter=Q(telegram_account__is_active=True)),
        mismatch=Count(
            "pk",
            filter=Q(
                telegram_account__is_active=True,
                telegram_account__phone__isnull=False,
            )
            & ~Q(telegram_account__phone=F("phone")),
        ),
    )
    return render_page(
        request,
        "telegram_accounts.html",
        "partials/telegram_accounts_content.html",
        {
            "title": _("Telegram Accounts"),
            "rows": _telegram_account_rows(page_obj),
            "show_contact_pii": show_contact_pii,
            "page_obj": page_obj,
            "pagination_query": pagination_query_string(request),
            "search": search,
            "status": status,
            "level": level,
            "levels": Level.objects.order_by("ordering"),
            "all_count": account_counts["total"],
            "linked_count": account_counts["linked"],
            "unlinked_count": account_counts["total"] - account_counts["linked"],
            "mismatch_count": account_counts["mismatch"],
            "breadcrumb_items": generate_breadcrumb([
                (_("Admin"), reverse("admin-panel")),
                (_("Telegram Accounts"), None),
            ]),
        },
    )


@capability_required(can_manage_announcements)
@require_POST
def telegram_account_unlink(request, user_id):
    """Unlink one Telegram account from the accounts report and stay on it."""
    user = get_object_or_404(User, pk=user_id)
    unlink_telegram_account(user)
    messages.success(
        request,
        _("%(name)s's Telegram account was unlinked.")
        % {"name": user.get_full_name() or user.username},
    )
    params = {
        key: _telegram_account_clip(request.POST.get(key, ""))
        for key in ("search", "status", "level", "page")
        if request.POST.get(key, "").strip()
    }
    url = reverse("telegram-accounts")
    if params:
        url = f"{url}?{urlencode(params)}"
    return redirect(url)
