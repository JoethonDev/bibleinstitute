#!/usr/bin/env python3
"""Disposable exam-reminder integration checks; every fixture rolls back.

Proves the canonical rules on a real PostgreSQL database: submitted students,
in-progress attempts, opted-out students, disabled quizzes, and non-published or
closed quizzes never receive a reminder; the configured offsets cap the number
of sends; Web Push and Telegram materialize deliveries; and the student switch
plus the Telegram stop control turn reminders off without touching other alerts.
"""

from __future__ import annotations

import hashlib
import os
import sys
from datetime import date, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation

from management_system import web_push
from management_system.models import (
    AcademicYear,
    AcademicYearLevel,
    Course,
    CourseOffering,
    Enrollment,
    Grade,
    Level,
    PublicationStatus,
    Quiz,
    QuizAnswerSnapshot,
    QuizSettings,
    QuizStudentOpening,
    Role,
    StudentExperienceOverride,
    StudentNotification,
    TelegramAccount,
    TelegramNotificationDelivery,
    User,
    WebPushDelivery,
    WebPushSubscription,
)
from management_system.quiz_reminders import REMINDER_TYPE, schedule_quiz_reminders
from management_system.telegram.navigation import make_callback, parse_callback
from management_system.telegram.notifications import (
    _authorized_delivery,
    _materialize_due_deliveries,
    _send_delivery,
)
from management_system.telegram_tasks import _handle_callback
from management_system.utils.student_data import filtered_student_notifications_queryset

CHECKS: list[tuple[str, bool]] = []


def check(name: str, condition: object) -> None:
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.answered: list[tuple] = []
        self.markup_edits: list[tuple] = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return object()

    def answer_callback_query(self, callback_id, text=None):
        self.answered.append((callback_id, text))
        return True

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.markup_edits.append((chat_id, message_id, reply_markup))
        return True


def reminder_rows(quiz, student=None):
    queryset = StudentNotification.objects.filter(
        quiz=quiz,
        notification_type=REMINDER_TYPE,
    )
    if student is not None:
        queryset = queryset.filter(student=student)
    return queryset


def make_quiz(name, offering, opening, closing, *, status=PublicationStatus.PUBLISHED, reminders=True):
    return Quiz.objects.create(
        name=name,
        course_offering=offering,
        status=status,
        total_grade=10,
        opening_date=opening,
        closing_date=closing,
        duration_minutes=0,
        reminders_enabled=reminders,
    )


def main() -> int:
    db_name = connection.settings_dict["NAME"]
    if os.environ.get("QUIZ_REMINDER_SMOKE") != "1" or "quiz_reminder" not in db_name:
        print(
            "Refusing to run: set QUIZ_REMINDER_SMOKE=1 and use a disposable "
            "database whose name contains 'quiz_reminder'."
        )
        return 2

    now = timezone.now()
    with transaction.atomic():
        role = Role.objects.get_or_create(role="student")[0]
        year = AcademicYear.objects.create(
            name="2026/2027",
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 6, 30),
            is_active=True,
            ordering=1,
        )
        level = Level.objects.create(ordering=1, name_en="First", name_ar="First")
        scope = AcademicYearLevel.objects.create(academic_year=year, level=level)
        course = Course.objects.create(name="Reminder Course", level=level)
        offering = CourseOffering.objects.create(
            course=course,
            academic_year_level=scope,
            status=PublicationStatus.PUBLISHED,
        )
        students = []
        for index in range(1, 6):
            student = User.objects.create(
                username=f"reminder_student_{index}",
                role=role,
                application_status="active",
                time_zone="Africa/Cairo",
            )
            Enrollment.objects.create(
                student=student,
                academic_year_level=scope,
                enrollment_type=Enrollment.Type.NORMAL,
                status=Enrollment.Status.ACTIVE,
            )
            students.append(student)
        submitted, opted_out, in_progress, first_eligible, extended = students

        QuizSettings.objects.update_or_create(
            singleton="default",
            defaults={
                "exam_reminders_enabled": True,
                "exam_reminder_offsets": "2, 1",
            },
        )

        quiz_a = make_quiz(
            "Quiz A",
            offering,
            now - timedelta(hours=3),
            now + timedelta(minutes=90),
        )
        Grade.objects.create(user=submitted, quiz=quiz_a, total_grade=8)
        User.objects.filter(pk=opted_out.pk).update(quiz_reminders_enabled=False)
        QuizAnswerSnapshot.objects.create(
            quiz=quiz_a,
            user=in_progress,
            answers={"1": "a"},
            deadline_at=now + timedelta(minutes=30),
        )
        QuizStudentOpening.objects.create(
            quiz=quiz_a,
            student=extended,
            opening_date=now - timedelta(hours=3),
            closing_date=now + timedelta(hours=4),
            granted_by=first_eligible,
        )

        created = schedule_quiz_reminders()
        check("Quiz A creates one reminder (2h offset due, 1h offset not)", created == 1)
        check("Quiz A reminder goes to the eligible student", reminder_rows(quiz_a, first_eligible).count() == 1)
        check("Submitted student never reminded", not reminder_rows(quiz_a, submitted).exists())
        check("Opted-out student never reminded", not reminder_rows(quiz_a, opted_out).exists())
        check("In-progress attempt never reminded", not reminder_rows(quiz_a, in_progress).exists())
        check("Extended closing defers that student's reminder", not reminder_rows(quiz_a, extended).exists())
        row = reminder_rows(quiz_a, first_eligible).get()
        check("Reminder is inbox-visible with the quiz route", row.navigation_type == "quiz" and row.inbox_visible)
        check("Reminder expires at the closing time", row.push_expires_at == quiz_a.closing_date)

        check("Re-running the scheduler is idempotent", schedule_quiz_reminders() == 0)

        quiz_b = make_quiz(
            "Quiz B",
            offering,
            now - timedelta(hours=3),
            now + timedelta(minutes=30),
        )
        first_tick = schedule_quiz_reminders()
        second_tick = schedule_quiz_reminders()
        third_tick = schedule_quiz_reminders()
        check("Both due offsets send one reminder per tick", first_tick > 0 and second_tick == first_tick)
        check("A third tick sends nothing (max count reached)", third_tick == 0)
        b_rows = reminder_rows(quiz_b)
        check("Each student has exactly two reminders", b_rows.values("student_id").distinct().count() == b_rows.count() // 2)
        check("Occurrence keys are capped at the configured offsets", set(
            key.rsplit(":", 1)[-1] for key in b_rows.values_list("idempotency_key", flat=True)
        ) == {"1", "2"})

        quiz_off = make_quiz("Quiz off", offering, now - timedelta(hours=3), now + timedelta(minutes=30), reminders=False)
        quiz_draft = make_quiz(
            "Quiz draft",
            offering,
            now - timedelta(hours=3),
            now + timedelta(minutes=30),
            status=PublicationStatus.DRAFT,
        )
        quiz_archived = make_quiz(
            "Quiz archived",
            offering,
            now - timedelta(hours=3),
            now + timedelta(minutes=30),
            status=PublicationStatus.ARCHIVED,
        )
        quiz_closed = make_quiz("Quiz closed", offering, now - timedelta(hours=5), now - timedelta(minutes=10))
        quiz_future = make_quiz("Quiz future", offering, now + timedelta(hours=1), now + timedelta(hours=3))
        quiz_short = make_quiz("Quiz short", offering, now - timedelta(minutes=15), now + timedelta(minutes=90))
        schedule_quiz_reminders()
        check("Per-quiz switch stops reminders", not reminder_rows(quiz_off).exists())
        check("Draft quiz never reminded", not reminder_rows(quiz_draft).exists())
        check("Archived quiz never reminded", not reminder_rows(quiz_archived).exists())
        check("Closed quiz never reminded", not reminder_rows(quiz_closed).exists())
        check("Quiz opening in the future is not reminded", not reminder_rows(quiz_future).exists())
        check("Offset earlier than the opening time is skipped", not reminder_rows(quiz_short).exists())

        endpoint = "https://push.example.invalid/reminder"
        subscription = WebPushSubscription.objects.create(
            user=first_eligible,
            endpoint=endpoint,
            endpoint_hash=hashlib.sha256(endpoint.encode()).hexdigest(),
            p256dh="key",
            auth="auth",
            enabled_at=now - timedelta(days=1),
        )
        web_push._materialize_due(100)
        check(
            "Web Push materializes the reminder",
            WebPushDelivery.objects.filter(notification__in=reminder_rows(quiz_a)).exists(),
        )

        account = TelegramAccount.objects.create(
            user=first_eligible,
            telegram_user_id=9001,
            telegram_chat_id=9001,
            is_active=True,
        )
        _materialize_due_deliveries(100)
        delivery = TelegramNotificationDelivery.objects.filter(
            student_notification__in=reminder_rows(quiz_a),
        ).first()
        check("Telegram materializes the reminder", delivery is not None)
        delivery = TelegramNotificationDelivery.objects.select_related(
            "user", "quiz", "student_notification",
        ).get(pk=delivery.pk)
        check(
            "Telegram authorizes the reminder inside the window",
            _authorized_delivery(delivery, {delivery.pk}, {}),
        )
        User.objects.filter(pk=first_eligible.pk).update(quiz_reminders_enabled=False)
        delivery.user.refresh_from_db()
        check(
            "Opting out blocks a pending Telegram reminder",
            not _authorized_delivery(delivery, {delivery.pk}, {}),
        )
        User.objects.filter(pk=first_eligible.pk).update(quiz_reminders_enabled=True)
        delivery.user.refresh_from_db()
        Quiz.objects.filter(pk=quiz_b.pk).update(reminders_enabled=False)
        delivery_quiz = TelegramNotificationDelivery.objects.select_related(
            "user", "quiz", "student_notification",
        ).filter(student_notification__in=reminder_rows(quiz_b)).first()
        check(
            "Disabling the quiz blocks its pending Telegram reminder",
            not _authorized_delivery(delivery_quiz, {delivery_quiz.pk}, {}),
        )
        Quiz.objects.filter(pk=quiz_b.pk).update(reminders_enabled=True)

        check(
            "Global switch blocks a pending Telegram reminder",
            not _authorized_delivery(delivery, {delivery.pk}, {}, reminders_enabled=False),
        )
        check(
            "Submission blocks a pending Telegram reminder",
            not _authorized_delivery(
                delivery,
                {delivery.pk},
                {},
                graded_reminder_pairs={(first_eligible.pk, quiz_a.pk)},
            ),
        )

        def queued_reminder_push():
            return (
                WebPushDelivery.objects.filter(
                    notification__in=reminder_rows(quiz_b),
                    subscription__user=first_eligible,
                )
                .exclude(status=WebPushDelivery.Status.SKIPPED)
                .first()
            )

        reminder_push = queued_reminder_push()
        QuizSettings.objects.filter(singleton="default").update(exam_reminders_enabled=False)
        claimed = {row.pk for row in web_push._claim_due(100)}
        check(
            "Web Push drops reminders when the global switch is off",
            reminder_push.pk not in claimed,
        )
        QuizSettings.objects.filter(singleton="default").update(exam_reminders_enabled=True)
        Grade.objects.create(user=first_eligible, quiz=quiz_b, total_grade=5)
        claimed = {row.pk for row in web_push._claim_due(100)}
        check("Web Push drops a reminder after submission", reminder_push.pk not in claimed)
        reminder_push = queued_reminder_push()
        reminder_push.status = WebPushDelivery.Status.SENDING
        reminder_push.save(update_fields=["status"])
        check(
            "Web Push drops a reminder submitted after claiming",
            web_push._send_one(reminder_push) is False
            and reminder_push.status == WebPushDelivery.Status.SKIPPED,
        )
        Grade.objects.filter(user=first_eligible, quiz=quiz_b).delete()
        reminder_push.status = WebPushDelivery.Status.QUEUED
        reminder_push.next_attempt_at = timezone.now()
        reminder_push.attempt_count = 0
        reminder_push.save(update_fields=["status", "next_attempt_at", "attempt_count"])
        claimed = {row.pk for row in web_push._claim_due(100)}
        check(
            "Web Push claims the reminder while the student still has not taken it",
            reminder_push.pk in claimed,
        )

        originals = (
            web_push._configured,
            web_push._expire_pending,
            web_push._recover_stale,
            web_push._materialize_due,
            web_push._claim_due,
            web_push._send_one,
        )
        fake_delivery = SimpleNamespace(status=WebPushDelivery.Status.SKIPPED)
        web_push._configured = lambda: True
        web_push._expire_pending = lambda: 0
        web_push._recover_stale = lambda: 0
        web_push._materialize_due = lambda limit: 0
        web_push._claim_due = lambda limit: [fake_delivery]
        web_push._send_one = lambda delivery: False
        try:
            totals = web_push.dispatch_due_web_push(limit=1)
        finally:
            (
                web_push._configured,
                web_push._expire_pending,
                web_push._recover_stale,
                web_push._materialize_due,
                web_push._claim_due,
                web_push._send_one,
            ) = originals
        check(
            "Skipped web push deliveries are counted, not retried",
            totals["skipped"] == 1 and totals["retried"] == 0,
        )

        ordinary = StudentNotification.objects.create(
            student=first_eligible,
            notification_type=StudentNotification.NotificationType.ANNOUNCEMENT,
            idempotency_key="smoke:ordinary:announcement",
            title_ar="Announcement",
            body_ar="Body",
            title_en="Announcement",
            body_en="Body",
            navigation_type=StudentNotification.NavigationType.NONE,
            offering_id=0,
            entity_id=0,
            scheduled_for=now,
            push_expires_at=now + timedelta(hours=1),
        )
        ordinary_delivery = WebPushDelivery.objects.create(
            notification=ordinary,
            subscription=subscription,
            next_attempt_at=now,
        )
        claimed = {row.pk for row in web_push._claim_due(100)}
        check(
            "Non-reminder web push deliveries still claim",
            ordinary_delivery.pk in claimed,
        )

        delivery.status = TelegramNotificationDelivery.Status.SENDING
        delivery.save(update_fields=["status"])
        bot = FakeBot()
        with translation.override("ar"):
            _send_delivery(bot, delivery, {})
        sent_text = bot.sent[0][1] if bot.sent else ""
        check("Telegram reminder carries the stored Arabic text", delivery.student_notification.title_ar in sent_text)
        markup = bot.sent[0][2] if bot.sent else None
        callback_data = None
        if markup is not None:
            for row_buttons in markup.keyboard:
                for button in row_buttons:
                    if button.callback_data:
                        callback_data = button.callback_data
        check(
            "Telegram reminder offers the stop control",
            callback_data is not None and parse_callback(callback_data) == ("reminderoff",),
        )

        toggle_url = reverse("student-quiz-reminder-preference")
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(first_eligible)
        check("Reminder switch rejects a missing CSRF token", csrf_client.post(toggle_url, {"enabled": "0"}).status_code == 403)

        client = Client()
        client.force_login(first_eligible)
        invalid = client.post(toggle_url, {"enabled": "maybe"})
        check("Reminder switch rejects an invalid value", invalid.status_code == 400)
        off = client.post(toggle_url, {"enabled": "0", "next": reverse("courses")})
        first_eligible.refresh_from_db()
        check("Student can turn reminders off", off.status_code == 302 and first_eligible.quiz_reminders_enabled is False)
        client.post(toggle_url, {"enabled": "1", "next": reverse("courses")})
        first_eligible.refresh_from_db()
        check("Student can turn reminders back on", first_eligible.quiz_reminders_enabled is True)

        check(
            "Reminders appear in the Quizzes inbox tab",
            filtered_student_notifications_queryset(first_eligible, kind="quizzes").filter(
                notification_type=REMINDER_TYPE
            ).exists(),
        )

        callback_bot = FakeBot()
        with translation.override("ar"):
            _handle_callback(
                callback_bot,
                {
                    "id": "cb-1",
                    "data": make_callback("reminderoff"),
                    "from": {"id": account.telegram_user_id},
                    "message": {
                        "message_id": 55,
                        "chat": {"id": account.telegram_chat_id},
                    },
                },
            )
        first_eligible.refresh_from_db()
        check("Telegram stop button disables reminders", first_eligible.quiz_reminders_enabled is False)
        check("Telegram stop answers the callback", bool(callback_bot.answered))
        check("Telegram stop removes the button", callback_bot.markup_edits and callback_bot.markup_edits[0][2] is None)

        User.objects.filter(pk=first_eligible.pk).update(
            student_experience_override=StudentExperienceOverride.NEW
        )
        new_page = client.get(reverse("courses"))
        check(
            "My learning page (new shell) renders the reminder switch",
            new_page.status_code == 200 and toggle_url in new_page.content.decode(),
        )
        User.objects.filter(pk=first_eligible.pk).update(
            student_experience_override=StudentExperienceOverride.LEGACY
        )
        legacy_page = client.get(reverse("courses"))
        check(
            "My learning page (legacy shell) renders the reminder switch",
            legacy_page.status_code == 200 and toggle_url in legacy_page.content.decode(),
        )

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
