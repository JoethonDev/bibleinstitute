"""Per-recipient withdrawal of saved inbox, push and Telegram notifications.

One withdrawal is always one recipient: the `StudentNotification` row carries
the inbox state, its push and Telegram delivery rows carry the channel outcomes,
and the bot deletion window is provider-owned. Withdrawing a whole message is
therefore a bounded, resumable job over that canonical per-recipient operation,
never a second bulk rule.
"""

from __future__ import annotations

from dataclasses import dataclass

import telebot
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from .admin_operations import (
    AdminOperationError,
    assert_admin_operation_progress,
    require_admin_operation_actor,
)
from .models import (
    AdminOperationJob,
    PushDelivery,
    StudentNotification,
    TelegramBotConfig,
    TelegramNotificationDelivery,
    User,
    WebPushDelivery,
)
from .notification_history import NOTIFICATION_IDENTITY_FIELDS, notification_message_scope
from .telegram.configuration import stored_token
from .telegram.deletion import delete_bot_message
from .utils.decorators import can_manage_announcements


WITHDRAWAL_BATCH_SIZE = 100

# Each channel has its own withdrawal timestamp so an operator can remove one
# channel without cancelling the others. ``withdrawn_at`` remains the all-channel
# marker used by the mobile recall cursor and the history status.
WITHDRAWAL_CHANNEL_FIELDS = {
    "inbox": "inbox_withdrawn_at",
    "web_push": "web_push_withdrawn_at",
    "mobile_push": "mobile_push_withdrawn_at",
    "telegram": "telegram_withdrawn_at",
}
WITHDRAWAL_CHANNELS = tuple(WITHDRAWAL_CHANNEL_FIELDS)


class NotificationWithdrawalError(Exception):
    """A safe failure from the admin notification withdrawal boundary."""


def normalize_withdrawal_channels(channels) -> tuple[str, ...]:
    """Validate and order a channel selection; ``None`` means every channel."""
    if channels is None:
        return WITHDRAWAL_CHANNELS
    requested = set(channels)
    if not requested or requested - set(WITHDRAWAL_CHANNELS):
        raise NotificationWithdrawalError(
            _("Choose at least one valid channel to withdraw.")
        )
    return tuple(channel for channel in WITHDRAWAL_CHANNELS if channel in requested)


@dataclass(frozen=True)
class NotificationWithdrawalResult:
    already_withdrawn: bool
    telegram_deleted: int
    telegram_expired: int
    telegram_failed: int
    push_pending_recall: int
    channels: tuple[str, ...]


def _require_admin(actor: User) -> None:
    if not can_manage_announcements(actor):
        raise NotificationWithdrawalError(_("You are not allowed to withdraw notifications."))


def _active_config():
    return TelegramBotConfig.objects.filter(is_active=True).first()


def _bot_for_config(config) -> telebot.TeleBot | None:
    if config is None:
        return None
    try:
        return telebot.TeleBot(stored_token(config), parse_mode=None, threaded=False)
    except Exception:
        return None


@transaction.atomic
def _withdraw_notification(
    notification_id: int,
    actor: User,
    channels: tuple[str, ...],
) -> tuple[StudentNotification, bool]:
    _require_admin(actor)
    try:
        notification = StudentNotification.objects.select_for_update().get(pk=notification_id)
    except StudentNotification.DoesNotExist as exc:
        raise NotificationWithdrawalError(_("This notification is no longer available.")) from exc
    already_withdrawn = all(
        getattr(notification, WITHDRAWAL_CHANNEL_FIELDS[channel]) is not None
        for channel in channels
    )
    if not already_withdrawn:
        now = timezone.now()
        for channel in channels:
            field = WITHDRAWAL_CHANNEL_FIELDS[channel]
            if getattr(notification, field) is None:
                setattr(notification, field, now)
        fully_withdrawn = all(
            getattr(notification, field) is not None
            for field in WITHDRAWAL_CHANNEL_FIELDS.values()
        )
        if fully_withdrawn:
            notification.withdrawn_at = notification.withdrawn_at or now
            notification.withdrawn_by = actor
            notification.cancelled_at = notification.cancelled_at or now
        notification.save(
            update_fields=[
                "inbox_withdrawn_at",
                "web_push_withdrawn_at",
                "mobile_push_withdrawn_at",
                "telegram_withdrawn_at",
                "withdrawn_at",
                "withdrawn_by",
                "cancelled_at",
                "updated_at",
            ],
        )
        if "web_push" in channels:
            WebPushDelivery.objects.filter(
                notification_id=notification.pk,
                status=WebPushDelivery.Status.QUEUED,
            ).update(
                status=WebPushDelivery.Status.SKIPPED,
                error_code="notification_withdrawn",
                error_message="The web push notification was withdrawn before delivery.",
                next_attempt_at=now,
                updated_at=now,
            )
        if "mobile_push" in channels:
            PushDelivery.objects.filter(
                notification_id=notification.pk,
                status=PushDelivery.Status.QUEUED,
            ).update(
                status=PushDelivery.Status.SKIPPED,
                error_code="notification_withdrawn",
                error_message="The notification was withdrawn before delivery.",
                updated_at=now,
            )
        if "telegram" in channels:
            TelegramNotificationDelivery.objects.filter(
                student_notification_id=notification.pk,
                status=TelegramNotificationDelivery.Status.QUEUED,
            ).update(
                status=TelegramNotificationDelivery.Status.SKIPPED,
                last_error=_("The notification was withdrawn before delivery."),
                updated_at=now,
            )
    return notification, already_withdrawn


def withdraw_student_notification(
    *,
    notification_id: int,
    actor: User,
    channels=None,
    bot_cache: dict | None = None,
) -> NotificationWithdrawalResult:
    """Withdraw the selected channels for one student's notification.

    The inbox row, browser push, mobile push and Telegram each carry their own
    withdrawal timestamp, so one channel can be removed without cancelling the
    others. All-channel withdrawal also sets ``withdrawn_at``, the marker the
    mobile recall cursor and the history status use.

    Expo/FCM/APNs cannot remove an already-delivered system notification from
    the server. The mobile client consumes the withdrawal cursor and dismisses
    matching notifications when it next becomes active.
    """
    selected = normalize_withdrawal_channels(channels)
    notification, already_withdrawn = _withdraw_notification(
        notification_id,
        actor,
        selected,
    )
    rows = []
    if "telegram" in selected:
        rows = list(
            TelegramNotificationDelivery.objects.filter(
                student_notification_id=notification.pk,
                status=TelegramNotificationDelivery.Status.SENT,
            ).exclude(
                telegram_deletion_status__in=(
                    TelegramNotificationDelivery.DeletionStatus.DELETED,
                    TelegramNotificationDelivery.DeletionStatus.EXPIRED,
                ),
            ).select_related("bot_config").order_by("pk")
        )
    bots: dict[int | None, telebot.TeleBot | None] = (
        bot_cache if bot_cache is not None else {}
    )
    if rows:
        fallback = None
        for delivery in rows:
            if delivery.bot_config_id in bots:
                continue
            if delivery.bot_config_id is None and fallback is None:
                fallback = _active_config()
            bots[delivery.bot_config_id] = _bot_for_config(
                delivery.bot_config or fallback
            )
    now = timezone.now()
    counts = {"deleted": 0, "expired": 0, "failed": 0}
    for delivery in rows:
        bot = bots.get(delivery.bot_config_id)
        if bot is None:
            status, error = "failed", _("The Telegram bot is not active.")
        else:
            status, error = delete_bot_message(
                bot,
                chat_id=delivery.telegram_chat_id,
                message_id=delivery.telegram_message_id,
                sent_at=delivery.sent_at,
            )
        values = {
            "telegram_deletion_status": status,
            "telegram_deleted_by_id": actor.pk if status == "deleted" else None,
            "telegram_deleted_at": now if status == "deleted" else None,
            "telegram_deletion_error": error,
            "updated_at": now,
        }
        TelegramNotificationDelivery.objects.filter(pk=delivery.pk).exclude(
            telegram_deletion_status=TelegramNotificationDelivery.DeletionStatus.DELETED,
        ).update(**values)
        counts[status] += 1
    push_pending_recall = 0
    if "mobile_push" in selected:
        push_pending_recall = PushDelivery.objects.filter(
            notification_id=notification.pk,
            status__in=(
                PushDelivery.Status.SENDING,
                PushDelivery.Status.TICKETED,
                PushDelivery.Status.DELIVERED,
            ),
        ).count()
    return NotificationWithdrawalResult(
        already_withdrawn=already_withdrawn,
        telegram_deleted=counts["deleted"],
        telegram_expired=counts["expired"],
        telegram_failed=counts["failed"],
        push_pending_recall=push_pending_recall,
        channels=selected,
    )

def message_withdrawal_candidates(message_id: int, channels=None, upper_pk: int | None = None):
    """Return the message identity and recipients missing any selected channel."""
    notification = StudentNotification.objects.filter(pk=message_id).only(
        *NOTIFICATION_IDENTITY_FIELDS, "pk", "group_key",
    ).first()
    if notification is None:
        return None, StudentNotification.objects.none()
    selected = normalize_withdrawal_channels(channels)
    missing_channel = Q()
    for channel in selected:
        missing_channel |= Q(**{f"{WITHDRAWAL_CHANNEL_FIELDS[channel]}__isnull": True})
    recipients = StudentNotification.objects.filter(
        **notification_message_scope(notification),
    ).filter(missing_channel)
    if upper_pk:
        recipients = recipients.filter(pk__lte=upper_pk)
    return notification, recipients


def execute_notification_withdrawal(job, token) -> dict:
    """J01 executor: withdraw every pending recipient of one message.

    Resumable by notification id. Each recipient goes through the canonical
    ``withdraw_student_notification`` operation, so inbox, pending push/Telegram
    sends and the 48-hour bot deletion window keep their single rule; a provider
    failure for one recipient is counted, never retried as a second path.
    """
    require_admin_operation_actor(job)
    if not can_manage_announcements(job.actor):
        raise AdminOperationError(
            "not_permitted",
            _("You are no longer allowed to withdraw notifications."),
        )
    try:
        message_id = int((job.input or {}).get("message_id") or 0)
    except (TypeError, ValueError) as exc:
        raise AdminOperationError("invalid_input", _("Invalid notification message.")) from exc
    try:
        channels = normalize_withdrawal_channels((job.input or {}).get("channels"))
    except NotificationWithdrawalError as exc:
        raise AdminOperationError("invalid_input", str(exc)) from exc
    notification, recipients = message_withdrawal_candidates(
        message_id,
        channels,
        upper_pk=int((job.input or {}).get("upper_pk") or 0) or None,
    )
    if notification is None:
        raise AdminOperationError("not_found", _("This notification is no longer available."))

    total = int(job.total or 0) or recipients.count()
    cursor = int((job.cursor or {}).get("after") or 0)
    processed = int(job.processed or 0)
    succeeded = int(job.succeeded or 0)
    failed = int(job.failed or 0)
    skipped = int(job.skipped or 0)
    previous_telegram = dict((job.result or {}).get("telegram") or {})
    telegram = {
        "deleted": int(previous_telegram.get("deleted") or 0),
        "expired": int(previous_telegram.get("expired") or 0),
        "failed": int(previous_telegram.get("failed") or 0),
    }
    bot_cache: dict[int | None, object] = {}
    while True:
        batch = list(
            recipients.filter(pk__gt=cursor).order_by("pk").values_list("pk", flat=True)[
                :WITHDRAWAL_BATCH_SIZE
            ]
        )
        if not batch:
            break
        for notification_id in batch:
            try:
                result = withdraw_student_notification(
                    notification_id=notification_id,
                    actor=job.actor,
                    channels=channels,
                    bot_cache=bot_cache,
                )
            except NotificationWithdrawalError:
                failed += 1
            except Exception:  # noqa: BLE001 - one recipient must not abort the message
                failed += 1
            else:
                if result.already_withdrawn:
                    skipped += 1
                else:
                    succeeded += 1
                telegram["deleted"] += result.telegram_deleted
                telegram["expired"] += result.telegram_expired
                telegram["failed"] += result.telegram_failed
            processed += 1
        cursor = batch[-1]
        assert_admin_operation_progress(
            job.pk,
            token,
            processed=processed,
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
            total=total,
            cursor={"after": cursor},
        )

    status = AdminOperationJob.Status.COMPLETED
    if failed:
        status = AdminOperationJob.Status.PARTIAL if (succeeded or skipped) else AdminOperationJob.Status.FAILED
    return {
        "status": status,
        "result": {
            "message_id": notification.pk,
            "total": total,
            "withdrawn": succeeded,
            "skipped": skipped,
            "failed": failed,
            "telegram": telegram,
        },
    }
