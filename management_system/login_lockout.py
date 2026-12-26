"""Per-account login lockout with an admin unlock and a student notice.

Failures are counted on the account row so a restart or a cache outage cannot
erase them. Five failures lock the account for 30 minutes. A successful login
or an admin unlock clears the state. The student receives an in-app notice and,
when linked, a Telegram message in the bot conversation so they can ask for the
unlock there.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from urllib.parse import quote

from django.db import transaction
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from .login_rate_limit import clear_username_rate_limit
from .models import StudentNotification, TelegramAccount, TelegramBotConfig, User
from .tasks import send_account_lock_alert

logger = logging.getLogger(__name__)

LOCKOUT_THRESHOLD = 5
LOCKOUT_MINUTES = 30


def is_account_locked(user) -> bool:
    return bool(user and user.locked_until and user.locked_until > timezone.now())


def register_login_failure(user) -> bool:
    """Count one failure; return True when this attempt locked the account."""
    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        if is_account_locked(locked_user):
            return False
        locked_user.failed_login_count += 1
        just_locked = locked_user.failed_login_count >= LOCKOUT_THRESHOLD
        if just_locked:
            locked_user.locked_until = timezone.now() + timedelta(minutes=LOCKOUT_MINUTES)
            locked_user.failed_login_count = 0
        locked_user.save(update_fields=["failed_login_count", "locked_until"])
    if just_locked:
        logger.warning(
            "account locked after repeated login failures",
            extra={"event": "account_locked", "user_id": user.pk},
        )
        notify_account_lockout(locked_user)
    return just_locked


def clear_login_failures(user) -> None:
    if not user or (not user.failed_login_count and not user.locked_until):
        return
    User.objects.filter(pk=user.pk).update(
        failed_login_count=0,
        locked_until=None,
    )


def unlock_account(user) -> None:
    """Clear lockout, failed attempts, and username rate-limit windows."""
    User.objects.filter(pk=user.pk).update(
        failed_login_count=0,
        locked_until=None,
    )
    clear_username_rate_limit(user.username)


def telegram_unlock_url(user) -> str:
    config = TelegramBotConfig.objects.filter(is_active=True).first()
    if not config or not config.bot_username:
        return ""
    request = quote(f"Please unlock my account: {user.username}", safe="")
    return f"https://t.me/{quote(config.bot_username, safe='')}?text={request}"


def notify_account_lockout(user) -> None:
    """Create the in-app notice and enqueue the Telegram message."""
    if getattr(getattr(user, "role", None), "role", None) != "student":
        return
    telegram_url = telegram_unlock_url(user)
    action_url = telegram_url or reverse("student-support")
    with translation.override("ar"):
        title_ar = _("Account locked")
        body_ar = _(
            "Your account was locked for %(minutes)s minutes after repeated failed "
            "login attempts. Open support or the Telegram bot to request an unlock."
        ) % {"minutes": LOCKOUT_MINUTES}
    with translation.override("en"):
        title_en = _("Account locked")
        body_en = _(
            "Your account was locked for %(minutes)s minutes after repeated failed "
            "login attempts. Open support or the Telegram bot to request an unlock."
        ) % {"minutes": LOCKOUT_MINUTES}
    try:
        now = timezone.now()
        StudentNotification.objects.create(
            student=user,
            notification_type=StudentNotification.NotificationType.ANNOUNCEMENT,
            title_ar=title_ar,
            title_en=title_en,
            body_ar=body_ar,
            body_en=body_en,
            action_label=_("Request unlock"),
            action_url=action_url,
            navigation_type=StudentNotification.NavigationType.NONE,
            offering_id=0,
            entity_id=0,
            scheduled_for=now,
            push_expires_at=now + timedelta(hours=24),
            idempotency_key=f"account-locked:{user.pk}:{user.locked_until.isoformat()}",
        )
    except Exception:  # noqa: BLE001 - the lock is already committed
        logger.exception("could not create the account lock notification")
    if TelegramAccount.objects.filter(user=user, is_active=True).exists():
        try:
            send_account_lock_alert.delay(user.pk)
        except Exception:  # noqa: BLE001 - delivery is advisory
            logger.warning("could not enqueue the Telegram account lock alert")
