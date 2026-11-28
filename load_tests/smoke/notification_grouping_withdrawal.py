#!/usr/bin/env python3
"""Disposable notification grouping and channel-withdrawal checks."""

from __future__ import annotations

import hashlib
import os
import sys
import uuid
from datetime import date, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from management_system import web_push
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    AdminOperationJob,
    Course,
    CourseOffering,
    Level,
    MobilePushDevice,
    PublicationStatus,
    PushDelivery,
    Role,
    StudentNotification,
    TelegramAccount,
    TelegramNotificationDelivery,
    User,
    WebPushDelivery,
    WebPushSubscription,
)
from management_system.notification_history import (
    notification_history_groups,
    notification_history_queryset,
    notification_message_identity,
    notification_message_recipients,
)
from management_system.notification_withdrawal import (
    NotificationWithdrawalError,
    execute_notification_withdrawal,
    withdraw_student_notification,
)
from management_system.utils.student_data import student_notifications_queryset

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def main() -> int:
    db_name = connection.settings_dict["NAME"]
    if os.environ.get("NOTIF_GROUP_SMOKE") != "1" or "notif_group" not in db_name:
        print("Refusing to run: set NOTIF_GROUP_SMOKE=1 and use a disposable 'notif_group' database.")
        return 2

    now = timezone.now()
    with transaction.atomic():
        admin_role = Role.objects.get_or_create(role="admin")[0]
        student_role = Role.objects.get_or_create(role="student")[0]
        admin = User.objects.create(username="group_admin", role=admin_role, application_status="active")
        year = AcademicYear.objects.create(
            name="2026/2027", starts_on=date(2026, 9, 1), ends_on=date(2027, 6, 30),
            is_active=True, ordering=1,
        )
        level = Level.objects.create(ordering=1, name_en="First", name_ar="First")
        scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
        course = Course.objects.create(name="Grouping Course", level=level)
        offering = CourseOffering.objects.create(
            course=course, academic_year_level=scope, status=PublicationStatus.PUBLISHED,
        )
        students = [
            User.objects.create(
                username=f"group_student_{index}",
                role=student_role,
                application_status="active",
                time_zone="Africa/Cairo",
            )
            for index in range(1, 4)
        ]

        group_rows = []
        for index, student in enumerate(students, start=1):
            group_rows.append(StudentNotification.objects.create(
                student=student,
                notification_type=StudentNotification.NotificationType.QUIZ_OPENING,
                quiz=None,
                effective_opening_at=now - timedelta(hours=1),
                effective_closing_at=now + timedelta(hours=2),
                idempotency_key=f"group:quiz-opening:{index}",
                title_ar="Exam available: Grouping Course - Quiz",
                title_en="Exam available: Grouping Course - Quiz",
                body_ar=f"Body for time zone {index}",
                body_en=f"Body for time zone {index}",
                navigation_type=StudentNotification.NavigationType.QUIZ,
                offering_id=offering.pk,
                entity_id=999,
                scheduled_for=now,
                push_expires_at=now + timedelta(hours=2),
            ))

        groups = list(notification_history_groups())
        quiz_groups = [group for group in groups if group["notification_type"] == "quiz_opening"]
        check("Same message with different per-recipient bodies is one row", len(quiz_groups) == 1)
        check("The grouped message counts every recipient", quiz_groups[0]["recipients"] == 3)

        notification, recipients = notification_message_recipients(quiz_groups[0]["group_id"])
        check("The group resolves every recipient", recipients.count() == 3)
        check(
            "The identity ignores per-recipient text",
            StudentNotification.objects.filter(
                **notification_message_identity(notification)
            ).count() == 3,
        )

        StudentNotification.objects.create(
            student=students[0],
            notification_type=StudentNotification.NotificationType.SUPPORT_MESSAGE,
            idempotency_key="group:support:1",
            title_ar="Support reply",
            title_en="Support reply",
            body_ar="First reply",
            body_en="First reply",
            navigation_type=StudentNotification.NavigationType.SUPPORT,
            offering_id=0,
            entity_id=0,
            scheduled_for=now,
            push_expires_at=now + timedelta(hours=2),
        )
        StudentNotification.objects.create(
            student=students[0],
            notification_type=StudentNotification.NotificationType.SUPPORT_MESSAGE,
            idempotency_key="group:support:2",
            title_ar="Support reply",
            title_en="Support reply",
            body_ar="Second reply",
            body_en="Second reply",
            navigation_type=StudentNotification.NavigationType.SUPPORT,
            offering_id=0,
            entity_id=0,
            scheduled_for=now,
            push_expires_at=now + timedelta(hours=2),
        )
        support_groups = [
            group for group in notification_history_groups()
            if group["notification_type"] == "support_message"
        ]
        check("Different support messages stay separate rows", len(support_groups) == 2)

        telegram_account = TelegramAccount.objects.create(
            user=students[0], telegram_user_id=7001, telegram_chat_id=7001, is_active=True,
        )
        telegram_delivery = TelegramNotificationDelivery.objects.create(
            idempotency_key="group:tg:1",
            notification_type=TelegramNotificationDelivery.NotificationType.QUIZ_OPENING,
            user=students[0],
            telegram_account=telegram_account,
            telegram_chat_id=telegram_account.telegram_chat_id,
            student_notification=group_rows[0],
            quiz=None,
            scheduled_for=now,
        )
        endpoint = "https://push.example.invalid/group"
        subscription = WebPushSubscription.objects.create(
            user=students[0],
            endpoint=endpoint,
            endpoint_hash=hashlib.sha256(endpoint.encode()).hexdigest(),
            p256dh="key",
            auth="auth",
            enabled_at=now - timedelta(days=1),
        )
        web_delivery = WebPushDelivery.objects.create(
            notification=group_rows[0], subscription=subscription, next_attempt_at=now,
        )
        device = MobilePushDevice.objects.create(
            user=students[0],
            expo_push_token="ExponentPushToken[group]",
            installation_id="group-install-1",
            platform=MobilePushDevice.Platform.ANDROID,
        )
        mobile_delivery = PushDelivery.objects.create(
            notification=group_rows[0], device=device, next_attempt_at=now,
        )

        result = withdraw_student_notification(
            notification_id=group_rows[0].pk,
            actor=admin,
            channels=("telegram",),
        )
        group_rows[0].refresh_from_db()
        telegram_delivery.refresh_from_db()
        web_delivery.refresh_from_db()
        mobile_delivery.refresh_from_db()
        check("Telegram-only withdrawal marks only that channel", group_rows[0].telegram_withdrawn_at is not None)
        check("Telegram-only withdrawal does not hide the inbox", student_notifications_queryset(students[0]).filter(pk=group_rows[0].pk).exists())
        check("Telegram-only withdrawal is not the all-channel marker", group_rows[0].withdrawn_at is None)
        check(
            "Queued Telegram delivery is skipped",
            telegram_delivery.status == TelegramNotificationDelivery.Status.SKIPPED,
        )
        check("Queued browser push is untouched", web_delivery.status == WebPushDelivery.Status.QUEUED)
        check("Queued mobile push is untouched", mobile_delivery.status == PushDelivery.Status.QUEUED)
        check("The result reports the selected channel", result.channels == ("telegram",))

        withdraw_student_notification(
            notification_id=group_rows[0].pk,
            actor=admin,
            channels=("mobile_push",),
        )
        group_rows[0].refresh_from_db()
        mobile_delivery.refresh_from_db()
        check("Mobile-only withdrawal cancels queued Expo push", mobile_delivery.status == PushDelivery.Status.SKIPPED)
        check("The mobile recall timestamp is set", group_rows[0].mobile_push_withdrawn_at is not None)
        check("The all-channel marker is still unset", group_rows[0].withdrawn_at is None)

        second_endpoint = "https://push.example.invalid/group-2"
        WebPushSubscription.objects.create(
            user=students[0],
            endpoint=second_endpoint,
            endpoint_hash=hashlib.sha256(second_endpoint.encode()).hexdigest(),
            p256dh="key",
            auth="auth",
            enabled_at=now - timedelta(days=1),
        )
        check(
            "A subscribed browser is eligible before the channel withdrawal",
            web_push._active_delivery_scan().filter(pk=group_rows[0].pk).exists(),
        )
        stale_web_delivery = WebPushDelivery.objects.select_related("notification").get(
            pk=web_delivery.pk,
        )
        withdraw_student_notification(
            notification_id=group_rows[0].pk,
            actor=admin,
            channels=("web_push",),
        )
        group_rows[0].refresh_from_db()
        web_delivery.refresh_from_db()
        check("Browser-only withdrawal cancels queued Web Push", web_delivery.status == WebPushDelivery.Status.SKIPPED)
        check("The browser push timestamp is set", group_rows[0].web_push_withdrawn_at is not None)
        check(
            "Web Push materialization excludes the withdrawn channel",
            not web_push._active_delivery_scan().filter(pk=group_rows[0].pk).exists(),
        )
        with patch.object(web_push, "webpush") as provider:
            sent = web_push._send_one(stale_web_delivery)
        check(
            "Web Push send rechecks withdrawal after the claim",
            sent is False and provider.call_count == 0,
        )

        inbox_rows = notification_history_queryset().get(pk=group_rows[0].pk)
        check("Inbox still counts before the inbox channel is withdrawn", inbox_rows.history_inbox_total == 1)
        withdraw_student_notification(
            notification_id=group_rows[0].pk,
            actor=admin,
            channels=("inbox",),
        )
        group_rows[0].refresh_from_db()
        check("Withdrawing the last channel sets the all-channel marker", group_rows[0].withdrawn_at is not None)

        inbox_only = group_rows[2]
        withdraw_student_notification(
            notification_id=inbox_only.pk,
            actor=admin,
            channels=("inbox",),
        )
        inbox_only.refresh_from_db()
        check("Inbox-only withdrawal hides the bell row", not student_notifications_queryset(students[2]).filter(pk=inbox_only.pk).exists())
        check("Inbox-only withdrawal does not set the all-channel marker", inbox_only.withdrawn_at is None)

        result = withdraw_student_notification(
            notification_id=group_rows[0].pk,
            actor=admin,
            channels=("inbox", "web_push", "mobile_push", "telegram"),
        )
        group_rows[0].refresh_from_db()
        check("All channels set the all-channel marker", group_rows[0].withdrawn_at is not None)

        try:
            withdraw_student_notification(
                notification_id=group_rows[1].pk,
                actor=admin,
                channels=("bogus",),
            )
        except NotificationWithdrawalError:
            invalid_rejected = True
        else:
            invalid_rejected = False
        check("Invalid channel selection is rejected", invalid_rejected)

        client = Client()
        client.force_login(admin)
        page = client.get(reverse("notification-history"))
        html = page.content.decode()
        check("Notification history page renders", page.status_code == 200)
        check("The group row exposes channel checkboxes", 'name="channels"' in html and 'value="telegram"' in html)
        refreshed_group = [
            group for group in notification_history_groups()
            if group["notification_type"] == "quiz_opening"
        ][0]
        check("The group reports the inbox withdrawal count", refreshed_group["inbox_withdrawn"] == 2)
        check("The group reports the Telegram withdrawal count", refreshed_group["telegram_withdrawn"] == 1)

        response = client.post(
            reverse("notification-group-withdraw", args=[quiz_groups[0]["group_id"]]),
            {"channels": ["telegram"]},
        )
        job = AdminOperationJob.objects.filter(kind=AdminOperationJob.Kind.NOTIFICATION_WITHDRAWAL).order_by("-created_at").first()
        check("Group withdrawal queues a job", response.status_code == 302 and job is not None)
        check("The job stores the selected channel", job is not None and job.input.get("channels") == ["telegram"])

        job.status = AdminOperationJob.Status.RUNNING
        job.lease_token = uuid.uuid4()
        job.save(update_fields=["status", "lease_token", "updated_at"])
        execution = execute_notification_withdrawal(job, job.lease_token)
        group_rows[1].refresh_from_db()
        group_rows[2].refresh_from_db()
        check(
            "The job applies the selected channel to every pending recipient",
            group_rows[1].telegram_withdrawn_at is not None
            and group_rows[2].telegram_withdrawn_at is not None,
        )
        check(
            "The job leaves unselected channels active",
            group_rows[1].withdrawn_at is None and group_rows[2].withdrawn_at is None,
        )
        check(
            "The job reports completion",
            execution["status"] == AdminOperationJob.Status.COMPLETED,
        )

        response = client.post(
            reverse("notification-group-withdraw", args=[quiz_groups[0]["group_id"]]),
            {"channels": ["bogus"]},
        )
        check("Invalid channels do not queue a job", response.status_code == 302 and AdminOperationJob.objects.filter(kind=AdminOperationJob.Kind.NOTIFICATION_WITHDRAWAL).count() == 1)

        transaction.set_rollback(True)

    failed = [name for name, ok in CHECKS if not ok]
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("Failed checks: " + ", ".join(failed))
        return 1
    print("ALL_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
