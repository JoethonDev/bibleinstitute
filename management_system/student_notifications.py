"""Canonical student academic notification events and channel fan-out."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta

from celery import current_app
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from .academic_access import TARGETED_ENROLLMENT_TYPES
from .models import (
    CourseOffering,
    Enrollment,
    Lesson,
    PublicationStatus,
    Quiz,
    QuizAppeal,
    QuizStudentOpening,
    PushDelivery,
    StudentNotification,
    TelegramMessage,
    TelegramNotificationDelivery,
    User,
    WebPushDelivery,
    student_notification_group_key,
)
from .telegram.recipients import eligible_student_queryset
from .utils.decorators import can_manage_academic_setup, has_active_role
from .utils.timezones import ensure_aware, format_human_datetime, timezone_name

logger = logging.getLogger(__name__)


NOTIFICATION_BATCH_SIZE = 500
TELEGRAM_NOTIFICATION_TASK = "management_system.telegram_tasks.process_due_telegram_notifications"


def is_active_published_lesson(lesson: Lesson) -> Lesson | None:
    """Return a lesson eligible for a current publication event, or ``None``."""
    offering = lesson.course_offering
    if lesson.status != PublicationStatus.PUBLISHED or not is_active_published_offering(offering):
        return None
    return lesson


def is_active_published_offering(offering: CourseOffering) -> bool:
    """Return whether an offering is currently eligible for publication."""
    return bool(
        offering.status == PublicationStatus.PUBLISHED
        and offering.academic_year_level.academic_year.is_active
    )


def is_active_published_quiz(quiz: Quiz) -> Quiz | None:
    """Return a quiz eligible for a current opening event, or ``None``."""
    offering = quiz.course_offering
    if (
        quiz.status != PublicationStatus.PUBLISHED
        or offering.status != PublicationStatus.PUBLISHED
        or not offering.academic_year_level.academic_year.is_active
    ):
        return None
    return quiz


def _eligible_students_for_offering(offering) -> QuerySet[User]:
    """Return all active students with current access to one offering.

    This is the mobile-inclusive form of the existing Telegram recipient rule:
    normal enrollment grants the exact year-level scope, while targeted
    enrollment grants only the exact offering. Telegram-linked recipients are
    resolved separately through ``eligible_student_queryset`` below.
    """
    normal_access = Enrollment.objects.filter(
        student_id=OuterRef("pk"),
        status=Enrollment.Status.ACTIVE,
        enrollment_type=Enrollment.Type.NORMAL,
        academic_year_level_id=offering.academic_year_level_id,
    )
    targeted_access = Enrollment.objects.filter(
        student_id=OuterRef("pk"),
        status=Enrollment.Status.ACTIVE,
        enrollment_type__in=TARGETED_ENROLLMENT_TYPES,
        course_offering_id=offering.pk,
    )
    return (
        User.objects.filter(
            role__role="student",
            is_active=True,
            application_status="active",
        )
        .filter(Exists(normal_access) | Exists(targeted_access))
        .order_by("pk")
    )


def eligible_student_offering_pairs(
    candidates: Iterable[tuple[int, int, int]],
) -> set[tuple[int, int]]:
    """Resolve current access for bounded (student, offering, scope) candidates."""

    pairs = set(candidates)
    if not pairs:
        return set()
    student_ids = {student_id for student_id, _offering_id, _scope_id in pairs}
    offering_ids = {offering_id for _student_id, offering_id, _scope_id in pairs}
    scope_ids = {scope_id for _student_id, _offering_id, scope_id in pairs}
    active_enrollments = Enrollment.objects.filter(
        student_id__in=student_ids,
        status=Enrollment.Status.ACTIVE,
        student__role__role="student",
        student__is_active=True,
        student__application_status="active",
    )
    normal_access = set(active_enrollments.filter(
        enrollment_type=Enrollment.Type.NORMAL,
        academic_year_level_id__in=scope_ids,
    ).values_list("student_id", "academic_year_level_id"))
    targeted_access = set(active_enrollments.filter(
        enrollment_type__in=TARGETED_ENROLLMENT_TYPES,
        course_offering_id__in=offering_ids,
    ).values_list("student_id", "course_offering_id"))
    return {
        (student_id, offering_id)
        for student_id, offering_id, scope_id in pairs
        if (student_id, scope_id) in normal_access
        or (student_id, offering_id) in targeted_access
    }


def _telegram_account_ids_for_offering(offering) -> dict[int, tuple[int, int]]:
    """Return each linked account ID and chat ID for the authorized offering scope."""
    return {
        student_id: (account_id, chat_id)
        for student_id, account_id, chat_id in eligible_student_queryset(
            academic_year_id=offering.academic_year_level.academic_year_id,
            academic_year_level_id=offering.academic_year_level_id,
            course_offering_id=offering.pk,
        ).values_list("pk", "telegram_account__pk", "telegram_account__telegram_chat_id")
        if account_id is not None and chat_id is not None
    }


def _datetime_key(value: datetime) -> str:
    return ensure_aware(value).isoformat()


def _push_expiry(event_type: str, scheduled_for: datetime, closing: datetime | None) -> datetime:
    if event_type == StudentNotification.NotificationType.QUIZ_OPENING and closing is not None:
        return ensure_aware(closing)
    return scheduled_for + timedelta(seconds=settings.MOBILE_PUSH_LESSON_TTL_SECONDS)


def _quiz_snapshot_body(quiz: Quiz, user: User, opening: datetime, closing: datetime, language: str) -> str:
    quiz_type_name = ""
    if quiz.quiz_type:
        quiz_type_name = quiz.quiz_type.name_ar if language == "ar" else quiz.quiz_type.name_en
    lines = [
        _("Opens: %(date)s") % {"date": format_human_datetime(opening, user)},
        _("Closes: %(date)s") % {"date": format_human_datetime(closing, user)},
        _("Time zone: %(name)s") % {"name": timezone_name(user)},
    ]
    # 0 minutes means no time limit: the attempt runs until the quiz closes.
    if quiz.duration_minutes:
        lines.append(
            _("Allowed time: up to %(minutes)s minutes after starting.")
            % {"minutes": quiz.duration_minutes}
        )
        lines.append(_("Your attempt ends at closing if that comes first."))
    else:
        lines.append(_("No time limit: your attempt ends when the quiz closes."))
    lines.extend([
        _("Open the exam to view instructions and start."),
        _("Type: %(type)s") % {"type": quiz_type_name or _("Unassigned")},
        _("Total grade: %(grade)s") % {"grade": quiz.total_grade},
    ])
    return "\n".join(lines)


def _lesson_snapshot_body(lesson: Lesson, user: User) -> str:
    """Build concise lesson timing and action text for in-app and push use."""
    lines = []
    if lesson.opening_date is not None:
        lines.append(_("Available from: %(date)s") % {
            "date": format_human_datetime(lesson.opening_date, user),
        })
        lines.append(_("Time zone: %(name)s") % {"name": timezone_name(user)})
    else:
        lines.append(_("This lesson is available now."))
    lines.append(_("Open the lesson to view its content."))
    return "\n".join(lines)


def _snapshot(event_type: str, source, user: User, opening: datetime | None, closing: datetime | None) -> tuple[str, str, str, str]:
    if event_type == StudentNotification.NotificationType.LESSON_PUBLISHED:
        with translation.override("ar"):
            title_ar = _("Lesson available: %(course)s - %(name)s") % {
                "course": source.course_offering.course.name,
                "name": source.name,
            }
            body_ar = _lesson_snapshot_body(source, user)
        with translation.override("en"):
            title_en = _("Lesson available: %(course)s - %(name)s") % {
                "course": source.course_offering.course.name,
                "name": source.name,
            }
            body_en = _lesson_snapshot_body(source, user)
        title_ar = title_ar[:255]
        title_en = title_en[:255]
        return title_ar, body_ar, title_en, body_en

    with translation.override("ar"):
        title_ar = _("Exam available: %(course)s - %(name)s") % {
            "course": source.course_offering.course.name,
            "name": source.name,
        }
        body_ar = _quiz_snapshot_body(source, user, opening, closing, "ar")
    with translation.override("en"):
        title_en = _("Exam available: %(course)s - %(name)s") % {
            "course": source.course_offering.course.name,
            "name": source.name,
        }
        body_en = _quiz_snapshot_body(source, user, opening, closing, "en")
    title_ar = title_ar[:255]
    title_en = title_en[:255]
    return title_ar, body_ar, title_en, body_en


def _persist_event_batch(
    *,
    source,
    event_type: str,
    specs: list[tuple[User, str, datetime | None, datetime | None]],
    telegram_account_ids: dict[int, tuple[int, int]],
) -> tuple[int, bool]:
    if not specs:
        return 0, False

    is_lesson = event_type == StudentNotification.NotificationType.LESSON_PUBLISHED
    navigation_type = (
        StudentNotification.NavigationType.LESSON
        if is_lesson
        else StudentNotification.NavigationType.QUIZ
    )
    event_keys = [spec[1] for spec in specs]
    existing_keys = set(
        StudentNotification.objects.filter(idempotency_key__in=event_keys)
        .values_list("idempotency_key", flat=True)
    )
    rows = []
    for user, event_key, opening, closing in specs:
        title_ar, body_ar, title_en, body_en = _snapshot(event_type, source, user, opening, closing)
        scheduled_for = timezone.now() if opening is None else ensure_aware(opening)
        notice = StudentNotification(
            student_id=user.pk,
            notification_type=event_type,
            lesson_id=source.pk if is_lesson else None,
            quiz_id=None if is_lesson else source.pk,
            effective_opening_at=None if is_lesson else ensure_aware(opening),
            effective_closing_at=None if is_lesson else ensure_aware(closing),
            idempotency_key=event_key,
            title_ar=title_ar,
            body_ar=body_ar,
            title_en=title_en,
            body_en=body_en,
            navigation_type=navigation_type,
            offering_id=source.course_offering_id,
            entity_id=source.pk,
            scheduled_for=scheduled_for,
            push_expires_at=_push_expiry(event_type, scheduled_for, closing),
        )
        notice.group_key = student_notification_group_key(notice)
        rows.append(notice)
    StudentNotification.objects.bulk_create(rows, ignore_conflicts=True)
    persisted = {
        row.idempotency_key: row
        for row in StudentNotification.objects.filter(idempotency_key__in=event_keys)
    }

    telegram_rows = []
    for user, event_key, opening, _closing in specs:
        account = telegram_account_ids.get(user.pk)
        notification = persisted.get(event_key)
        if account is None or notification is None:
            continue
        account_id, chat_id = account
        telegram_rows.append(
            TelegramNotificationDelivery(
                idempotency_key=event_key,
                notification_type=event_type,
                user_id=user.pk,
                telegram_account_id=account_id,
                telegram_chat_id=chat_id,
                student_notification_id=notification.pk,
                lesson_id=source.pk if is_lesson else None,
                quiz_id=None if is_lesson else source.pk,
                scheduled_for=timezone.now() if opening is None else ensure_aware(opening),
            )
        )
    if telegram_rows:
        TelegramNotificationDelivery.objects.bulk_create(telegram_rows, ignore_conflicts=True)
        existing_deliveries = list(
            TelegramNotificationDelivery.objects.filter(
                idempotency_key__in=[row.idempotency_key for row in telegram_rows]
            )
        )
        for delivery in existing_deliveries:
            notification = persisted.get(delivery.idempotency_key)
            if notification is not None and delivery.student_notification_id != notification.pk:
                delivery.student_notification_id = notification.pk
        TelegramNotificationDelivery.objects.bulk_update(existing_deliveries, ["student_notification"])

    return len(set(event_keys) - existing_keys), bool(telegram_rows)


def _persist_event_specs(
    *,
    source,
    event_type: str,
    specs: Iterable[tuple[User, str, datetime | None, datetime | None]],
    telegram_account_ids: dict[int, tuple[int, int]],
) -> int:
    created = 0
    has_telegram_rows = False
    batch = []
    for spec in specs:
        batch.append(spec)
        if len(batch) >= NOTIFICATION_BATCH_SIZE:
            count, batch_has_telegram = _persist_event_batch(
                source=source,
                event_type=event_type,
                specs=batch,
                telegram_account_ids=telegram_account_ids,
            )
            created += count
            has_telegram_rows = has_telegram_rows or batch_has_telegram
            batch = []
    if batch:
        count, batch_has_telegram = _persist_event_batch(
            source=source,
            event_type=event_type,
            specs=batch,
            telegram_account_ids=telegram_account_ids,
        )
        created += count
        has_telegram_rows = has_telegram_rows or batch_has_telegram
    if has_telegram_rows:
        transaction.on_commit(
            lambda: current_app.send_task(TELEGRAM_NOTIFICATION_TASK)
        )
    return created


def create_lesson_publication_event(lesson: Lesson) -> int:
    """Create one idempotent lesson event per currently eligible student."""
    lesson = Lesson.objects.select_related(
        "course_offering__course",
        "course_offering__academic_year_level__level",
        "course_offering__academic_year_level__academic_year",
    ).get(pk=lesson.pk)
    if is_active_published_lesson(lesson) is None:
        return 0

    offering = lesson.course_offering
    telegram_account_ids = _telegram_account_ids_for_offering(offering)
    specs = (
        (
            user,
            f"lesson:{lesson.pk}:user:{user.pk}:publication:{lesson.publication_event_version or lesson.updated_date.isoformat()}",
            lesson.opening_date,
            None,
        )
        for user in _eligible_students_for_offering(offering).iterator(
            chunk_size=NOTIFICATION_BATCH_SIZE
        )
    )
    with transaction.atomic():
        created = _persist_event_specs(
            source=lesson,
            event_type=StudentNotification.NotificationType.LESSON_PUBLISHED,
            specs=specs,
            telegram_account_ids=telegram_account_ids,
        )
    if created:
        logger.info(
            "lesson publication events created",
            extra={
                "event": "lesson_publication_event_created",
                "lesson_id": lesson.pk,
                "offering_id": lesson.course_offering_id,
                "student_count": created,
            },
        )
    return created


def _cancel_pending_deliveries(*, scope, reason, log_event, log_context, replaced_window=None) -> int:
    """Cancel future events or superseded windows and every queued channel copy once."""
    cancellation_time = timezone.now()
    stale_notifications = StudentNotification.objects.filter(
        **scope,
        cancelled_at__isnull=True,
    )
    if replaced_window is None:
        stale_notifications = stale_notifications.filter(scheduled_for__gt=cancellation_time)
    else:
        stale_notifications = stale_notifications.exclude(
            effective_opening_at=replaced_window[0], effective_closing_at=replaced_window[1],
        )
    stale_ids = Subquery(stale_notifications.values("pk"))
    TelegramNotificationDelivery.objects.filter(
        student_notification_id__in=stale_ids,
        status=TelegramNotificationDelivery.Status.QUEUED,
    ).update(
        status=TelegramNotificationDelivery.Status.SKIPPED,
        last_error=reason,
        updated_at=cancellation_time,
    )
    PushDelivery.objects.filter(
        notification_id__in=stale_ids,
        status=PushDelivery.Status.QUEUED,
    ).update(
        status=PushDelivery.Status.SKIPPED,
        error_code="notification_cancelled",
        error_message="The academic notification was cancelled.",
        next_attempt_at=cancellation_time,
        updated_at=cancellation_time,
    )
    WebPushDelivery.objects.filter(
        notification_id__in=stale_ids,
        status=WebPushDelivery.Status.QUEUED,
    ).update(
        status=WebPushDelivery.Status.SKIPPED,
        error_code="notification_cancelled",
        error_message="The academic notification was cancelled.",
        next_attempt_at=cancellation_time,
        updated_at=cancellation_time,
    )
    cancelled = stale_notifications.update(
        cancelled_at=cancellation_time,
        updated_at=cancellation_time,
    )
    if cancelled:
        logger.info(
            log_event,
            extra={"event": log_event, "count": cancelled, **log_context},
        )
    return cancelled


def cancel_future_lesson_publication_events(lesson: Lesson) -> int:
    """Cancel not-yet-delivered lesson events when a published schedule changes."""
    return _cancel_pending_deliveries(
        scope={"lesson_id": lesson.pk},
        reason=_("Superseded by a newer lesson availability time."),
        log_event="lesson_events_cancelled",
        log_context={"lesson_id": lesson.pk},
    )


def cancel_future_quiz_opening_events(quiz: Quiz) -> int:
    """Cancel future inbox and channel deliveries when a quiz is unpublished."""
    return _cancel_pending_deliveries(
        scope={"quiz_id": quiz.pk},
        reason=_("Superseded by a newer exam opening window."),
        log_event="quiz_events_cancelled",
        log_context={"quiz_id": quiz.pk},
    )


def _minute_key(value: datetime) -> datetime:
    """Compare announced windows at the minute precision the form submits."""
    return ensure_aware(value).replace(second=0, microsecond=0)


def classify_quiz_announcement_change(
    *,
    previous_offering_id: int,
    previous_opening: datetime,
    previous_closing: datetime,
    offering_id: int,
    opening: datetime,
    closing: datetime,
) -> str:
    """Classify one quiz edit for the students' opening announcements.

    Only a different offering or an extended closing date is worth announcing
    again; a shorter or moved window is withdrawn quietly, and any other edit
    (name, type, total grade, duration) only refreshes the queued text.
    Publication status transitions are handled by the caller.
    """
    if previous_offering_id != offering_id:
        return "reannounce"
    previous_open = _minute_key(previous_opening)
    previous_close = _minute_key(previous_closing)
    if _minute_key(closing) > previous_close:
        return "reannounce"
    if _minute_key(opening) != previous_open or _minute_key(closing) < previous_close:
        return "withdraw"
    return "refresh"


def refresh_pending_quiz_event_snapshots(quiz: Quiz) -> int:
    """Refresh queued opening-event text without announcing the exam again.

    An edit that only changes display facts (name, type, total grade, duration)
    must not create a new notification or push. The queued rows keep their
    window, idempotency key and delivery state; only the copied text is
    rewritten so the later delivery stays accurate.
    """
    quiz = Quiz.objects.select_related(
        "course_offering__course",
        "quiz_type",
    ).get(pk=quiz.pk)
    pending = (
        StudentNotification.objects.filter(
            quiz_id=quiz.pk,
            notification_type=StudentNotification.NotificationType.QUIZ_OPENING,
            scheduled_for__gt=timezone.now(),
            cancelled_at__isnull=True,
        )
        .select_related("student")
        .only(
            "pk",
            "student_id",
            "notification_type",
            "entity_id",
            "offering_id",
            "announcement_id",
            "effective_opening_at",
            "effective_closing_at",
            "title_ar",
            "body_ar",
            "title_en",
            "body_en",
            "student__id",
            "student__time_zone",
        )
    )
    refreshed = []
    for notification in pending.iterator(chunk_size=NOTIFICATION_BATCH_SIZE):
        opening = notification.effective_opening_at or quiz.opening_date
        closing = notification.effective_closing_at or quiz.closing_date
        title_ar, body_ar, title_en, body_en = _snapshot(
            StudentNotification.NotificationType.QUIZ_OPENING,
            quiz,
            notification.student,
            opening,
            closing,
        )
        if (
            notification.title_ar == title_ar
            and notification.body_ar == body_ar
            and notification.title_en == title_en
            and notification.body_en == body_en
        ):
            continue
        notification.title_ar = title_ar
        notification.body_ar = body_ar
        notification.title_en = title_en
        notification.body_en = body_en
        notification.group_key = student_notification_group_key(notification)
        refreshed.append(notification)
    if refreshed:
        StudentNotification.objects.bulk_update(
            refreshed,
            ["title_ar", "body_ar", "title_en", "body_en", "group_key"],
            batch_size=NOTIFICATION_BATCH_SIZE,
        )
        logger.info(
            "quiz event text refreshed",
            extra={"event": "quiz_events_refreshed", "quiz_id": quiz.pk, "count": len(refreshed)},
        )
    return len(refreshed)


def schedule_quiz_opening_events(quiz: Quiz, *, locked: bool = False) -> int:
    """Create one idempotent opening event per student/window."""
    if not locked:
        quiz = Quiz.objects.select_related(
            "course_offering__course",
            "course_offering__academic_year_level__level",
            "course_offering__academic_year_level__academic_year",
            "quiz_type",
        ).get(pk=quiz.pk)
    if is_active_published_quiz(quiz) is None:
        return 0

    offering = quiz.course_offering
    telegram_account_ids = _telegram_account_ids_for_offering(offering)

    def batch_specs(users):
        from .quiz_reminders import with_appeal_origin

        exceptional_windows = {
            opening.student_id: opening
            for opening in with_appeal_origin(QuizStudentOpening.objects.filter(
                quiz_id=quiz.pk, student_id__in=[user.pk for user in users],
            ))
        }
        for user in users:
            window = exceptional_windows.get(user.pk)
            if window and window.is_appeal_grant:
                # The targeted approval notice already announced this window.
                continue
            opening = window.opening_date if window else quiz.opening_date
            closing = window.closing_date if window else quiz.closing_date
            opening = ensure_aware(opening)
            closing = ensure_aware(closing)
            if closing <= opening:
                continue
            window_key = f"{_datetime_key(opening)}:{_datetime_key(closing)}"
            yield (
                user,
                f"quiz:{quiz.pk}:user:{user.pk}:publication:{quiz.publication_event_version}:window:{window_key}",
                opening,
                closing,
            )

    def specs():
        users = []
        for user in _eligible_students_for_offering(offering).iterator(
            chunk_size=NOTIFICATION_BATCH_SIZE
        ):
            users.append(user)
            if len(users) >= NOTIFICATION_BATCH_SIZE:
                yield from batch_specs(users)
                users = []
        if users:
            yield from batch_specs(users)

    with transaction.atomic():
        cancellation_time = timezone.now()
        exceptional_openings = QuizStudentOpening.objects.filter(quiz_id=quiz.pk)
        has_exception = Exists(
            exceptional_openings.filter(student_id=OuterRef("student_id"))
        )
        current_exception = Exists(
            exceptional_openings.filter(
                student_id=OuterRef("student_id"),
                opening_date=OuterRef("effective_opening_at"),
                closing_date=OuterRef("effective_closing_at"),
            )
        )
        stale_notifications = StudentNotification.objects.filter(
            quiz_id=quiz.pk,
            scheduled_for__gt=cancellation_time,
            cancelled_at__isnull=True,
        ).filter(~current_exception).filter(
            has_exception
            | ~Q(
                effective_opening_at=ensure_aware(quiz.opening_date),
                effective_closing_at=ensure_aware(quiz.closing_date),
            )
        )
        stale_ids = Subquery(stale_notifications.values("pk"))
        TelegramNotificationDelivery.objects.filter(
            student_notification_id__in=stale_ids,
            status=TelegramNotificationDelivery.Status.QUEUED,
        ).update(
            status=TelegramNotificationDelivery.Status.SKIPPED,
            last_error=_("Superseded by a newer exam opening window."),
            updated_at=cancellation_time,
        )
        PushDelivery.objects.filter(
            notification_id__in=stale_ids,
            status=PushDelivery.Status.QUEUED,
        ).update(
            status=PushDelivery.Status.SKIPPED,
            error_code="notification_superseded",
            error_message="The academic notification was superseded.",
            next_attempt_at=cancellation_time,
            updated_at=cancellation_time,
        )
        superseded = stale_notifications.update(cancelled_at=cancellation_time, updated_at=cancellation_time)
        created = _persist_event_specs(
            source=quiz,
            event_type=StudentNotification.NotificationType.QUIZ_OPENING,
            specs=specs(),
            telegram_account_ids=telegram_account_ids,
        )
    if superseded:
        logger.info(
            "superseded quiz events cancelled",
            extra={"event": "quiz_events_cancelled", "quiz_id": quiz.pk, "count": superseded},
        )
    if created:
        logger.info(
            "quiz opening events scheduled",
            extra={"event": "quiz_opening_events_scheduled", "quiz_id": quiz.pk, "student_count": created},
        )
    return created


SUPPORT_REPLY_PUSH_TTL = timedelta(hours=24)
SUPPORT_REPLY_TITLES = {
    "ar": "رسالة جديدة من فريق المعهد",
    "en": "New message from the Bible Institute team",
}
SUPPORT_REPLY_BODIES = {
    "ar": "افتح محادثة الدعم لقراءة الرد.",
    "en": "Open the support chat to read the reply.",
}


def create_support_reply_notification(outbound) -> bool:
    """Publish one inbox and push notification for a delivered support reply.

    The push payload stays generic on purpose: a lock screen must not show the
    support conversation itself. Web Push and mobile push both materialize from
    this one row, so no second delivery path is introduced.
    """
    if not isinstance(outbound, TelegramMessage):
        return False
    if (
        outbound.direction != TelegramMessage.Direction.OUTBOUND
        or outbound.content_type == TelegramMessage.ContentType.DIGEST
        or outbound.delivery_status != TelegramMessage.DeliveryStatus.SENT
    ):
        return False
    student = outbound.conversation.user
    if (
        not student.is_active
        or getattr(getattr(student, "role", None), "role", None) != "student"
    ):
        return False
    now = timezone.now()
    try:
        with transaction.atomic():
            StudentNotification.objects.create(
                student=student,
                notification_type=StudentNotification.NotificationType.SUPPORT_MESSAGE,
                navigation_type=StudentNotification.NavigationType.SUPPORT,
                offering_id=0,
                entity_id=0,
                title_ar=SUPPORT_REPLY_TITLES["ar"],
                title_en=SUPPORT_REPLY_TITLES["en"],
                body_ar=SUPPORT_REPLY_BODIES["ar"],
                body_en=SUPPORT_REPLY_BODIES["en"],
                idempotency_key=f"support_chat:{outbound.pk}",
                scheduled_for=now,
                push_expires_at=now + SUPPORT_REPLY_PUSH_TTL,
            )
    except IntegrityError:
        # The same reply was already announced (retry or duplicate finalize).
        return False
    except Exception:
        logger.exception(
            "support reply notification failed",
            extra={"event": "support_reply_notification_failed", "message_id": outbound.pk},
        )
        return False
    return True


def _appeal_snapshot(appeal: QuizAppeal, language: str) -> tuple[str, str]:
    with translation.override(language):
        quiz = appeal.quiz
        if appeal.status == QuizAppeal.Status.PENDING:
            return _("New quiz appeal"), _("%(student)s - %(level)s - %(quiz)s") % {
                "student": appeal.student.get_full_name() or appeal.student.username,
                "level": quiz.course_offering.academic_year_level.level.display_name,
                "quiz": quiz.name,
            }
        if appeal.status == QuizAppeal.Status.APPROVED:
            duration = appeal.approved_closing_at - appeal.reviewed_at
            return _("Quiz appeal approved"), _(
                "%(quiz)s is available for %(hours)s hours. Deadline: %(deadline)s (%(zone)s)."
            ) % {
                "quiz": quiz.name,
                "hours": int(duration.total_seconds() // 3600),
                "deadline": format_human_datetime(appeal.approved_closing_at, appeal.student),
                "zone": timezone_name(appeal.student),
            }
        return _("Quiz appeal declined"), "\n".join(filter(None, (quiz.name, appeal.review_note)))


def notify_quiz_appeal(appeal: QuizAppeal) -> None:
    """Persist within the appeal transition. Channel workers see committed rows only."""
    if appeal.status not in {QuizAppeal.Status.PENDING, QuizAppeal.Status.APPROVED, QuizAppeal.Status.DECLINED}:
        return
    now = timezone.now()
    expires = appeal.approved_closing_at or (now + timedelta(days=7))
    title_ar, body_ar = _appeal_snapshot(appeal, "ar")
    title_en, body_en = _appeal_snapshot(appeal, "en")
    if appeal.status == QuizAppeal.Status.PENDING:
        admins = User.objects.filter(is_active=True, role__role="admin").select_related("role")
        recipients = (
            user.pk for user in admins.iterator(chunk_size=NOTIFICATION_BATCH_SIZE)
            if can_manage_academic_setup(user)
        )
    else:
        recipients = [appeal.student_id]

    def rows():
        for recipient_id in recipients:
            notice = StudentNotification(
                student_id=recipient_id, appeal_id=appeal.pk, quiz_id=appeal.quiz_id,
                notification_type=StudentNotification.NotificationType.QUIZ_APPEAL,
                navigation_type=StudentNotification.NavigationType.APPEAL,
                offering_id=appeal.quiz.course_offering_id, entity_id=appeal.pk,
                title_ar=title_ar, body_ar=body_ar, title_en=title_en, body_en=body_en,
                idempotency_key=f"appeal:{appeal.status}:{appeal.pk}:user:{recipient_id}",
                scheduled_for=now, push_expires_at=expires,
            )
            notice.group_key = student_notification_group_key(notice)
            yield notice

    batch = []
    for notice in rows():
        batch.append(notice)
        if len(batch) == NOTIFICATION_BATCH_SIZE:
            StudentNotification.objects.bulk_create(batch, ignore_conflicts=True)
            batch = []
    if batch:
        StudentNotification.objects.bulk_create(batch, ignore_conflicts=True)
    transaction.on_commit(lambda: current_app.send_task(TELEGRAM_NOTIFICATION_TASK), robust=True)


def appeal_notification_destination(notice: StudentNotification) -> tuple[str, list[int], str, str]:
    """Target the original event even after subsequent review or manual replacement."""
    if notice.idempotency_key.startswith("appeal:PENDING:"):
        return "admin-quiz-appeals", [], f"?appeal={notice.appeal_id}", _("Review appeal")
    if notice.idempotency_key.startswith("appeal:APPROVED:"):
        return "quiz-details", [notice.offering_id, notice.quiz_id], "", _("Open exam")
    return "student-quiz-appeals", [], f"?appeal={notice.appeal_id}", _("View appeal")


def appeal_delivery_allowed(notice: StudentNotification) -> bool:
    """Validate current role, event ownership, and pending status at dispatch."""
    appeal = notice.appeal
    user = notice.student
    if notice.is_manual_redelivery:
        job = notice.redelivery_job
        if not job or job.status not in {"running", "waiting"} or not can_manage_academic_setup(job.actor):
            return False
    if not appeal or not user.is_active or appeal.quiz_id != notice.quiz_id:
        return False
    if notice.idempotency_key.startswith("appeal:PENDING:"):
        return can_manage_academic_setup(user) and appeal.status == QuizAppeal.Status.PENDING
    return (
        notice.student_id == appeal.student_id
        and user.application_status == "active"
        and has_active_role(user, ("student",))
        and appeal.status in {QuizAppeal.Status.APPROVED, QuizAppeal.Status.DECLINED}
        and notice.idempotency_key.startswith(f"appeal:{appeal.status}:")
    )
