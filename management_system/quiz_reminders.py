"""Bounded exam reminders for students who have not taken a published quiz.

One scheduler pass creates at most one reminder per student per due offset.
Web Push and Telegram materialize their own deliveries from these rows, so this
module never talks to a provider. Eligibility is the canonical quiz rule:
actively enrolled and authorized students without a submitted ``Grade``, who
have not started an attempt and have reminders enabled on their account.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from .models import (
    PublicationStatus,
    Quiz,
    QuizAnswerSnapshot,
    QuizAppeal,
    QuizSettings,
    QuizStudentOpening,
    StudentNotification,
    parse_exam_reminder_offsets,
    student_notification_group_key,
)
from .quiz_attempts import _lock_quiz_for_read
from .student_notifications import _cancel_pending_deliveries, is_active_published_quiz
from .utils.quiz_access import eligible_quiz_students
from .utils.timezones import ensure_aware, format_human_datetime, timezone_name

logger = logging.getLogger(__name__)

REMINDER_TYPE = StudentNotification.NotificationType.QUIZ_REMINDER
REMINDER_BATCH_SIZE = 500
REMINDER_QUIZ_LIMIT = 50
# One tick must not occupy the shared worker; the idempotency key makes a
# re-run continue where the elapsed budget stopped.
REMINDER_BUDGET_SECONDS = 20
APPEAL_OFFSETS = (24, 1)


def with_appeal_origin(openings: QuerySet) -> QuerySet:
    """Match both live dates so a later manual grant uses normal policies."""
    approved = QuizAppeal.objects.filter(
        quiz_id=OuterRef("quiz_id"), student_id=OuterRef("student_id"),
        status=QuizAppeal.Status.APPROVED, reviewed_at=OuterRef("opening_date"),
        approved_closing_at=OuterRef("closing_date"),
    )
    return openings.annotate(is_appeal_grant=Exists(approved))


def cancel_replaced_quiz_notifications(quiz, student_ids, opening_date, closing_date) -> int:
    """Run under the quiz write lock, including already due channel copies."""
    return _cancel_pending_deliveries(
        scope={
            "quiz_id": quiz.pk,
            "student_id__in": student_ids,
            "notification_type__in": (StudentNotification.NotificationType.QUIZ_OPENING, REMINDER_TYPE),
        },
        replaced_window=(opening_date, closing_date),
        reason=_("Superseded by a newer exam opening window."),
        log_event="quiz_windows_replaced",
        log_context={"quiz_id": quiz.pk},
    )


def _snapshot(quiz, student, closing) -> tuple[str, str, str, str]:
    """Copy the reminder text for both inbox languages at creation time."""

    def build(language: str) -> tuple[str, str]:
        with translation.override(language):
            title = _("Exam reminder: %(course)s - %(name)s") % {
                "course": quiz.course_offering.course.name,
                "name": quiz.name,
            }
            body = "\n".join([
                _("Closes: %(date)s") % {"date": format_human_datetime(closing, student)},
                _("Time zone: %(name)s") % {"name": timezone_name(student)},
                _("You have not submitted this exam yet. Open it before it closes."),
            ])
        return title[:255], body

    title_ar, body_ar = build("ar")
    title_en, body_en = build("en")
    return title_ar, body_ar, title_en, body_en


def _latest_due_offset(offsets, opening, closing, now, *, appeal: bool) -> int | None:
    """The newest due offset supersedes every older one, even after downtime."""
    if not opening <= now < closing:
        return None
    for hours in reversed(offsets):
        due_at = closing - timedelta(hours=hours)
        if due_at <= now:
            if due_at < opening or (appeal and due_at == opening):
                return None
            return hours
    return None


def _schedule_batch(quiz, students, offsets, now) -> int:
    openings = {
        row.student_id: row
        for row in with_appeal_origin(
            QuizStudentOpening.objects.filter(quiz_id=quiz.pk, student_id__in=[s.pk for s in students])
        ).only("student_id", "opening_date", "closing_date")
    }
    due = {}
    keys = []
    for student in students:
        override = openings.get(student.pk)
        window = override or quiz
        opening = ensure_aware(window.opening_date)
        closing = ensure_aware(window.closing_date)
        appeal = bool(override and override.is_appeal_grant)
        schedule = APPEAL_OFFSETS if appeal else offsets
        hours = _latest_due_offset(schedule, opening, closing, now, appeal=appeal)
        if hours is None:
            continue
        prefix = f"quiz:{quiz.pk}:user:{student.pk}"
        key = f"{prefix}:window:{opening.isoformat()}:{closing.isoformat()}:reminder:{hours}"
        # Rows created before window-specific keys still count for their
        # recorded interval only. Both probes use the unique key index.
        keys.extend((key, f"{prefix}:reminder:{hours}"))
        next_hours = max((h for h in schedule if h < hours), default=0)
        expires = closing - timedelta(hours=next_hours)
        due[student.pk] = (student, opening, closing, key, expires)

    sent = StudentNotification.objects.filter(
        idempotency_key__in=keys, notification_type=REMINDER_TYPE,
    ).order_by().values_list("student_id", "effective_opening_at", "effective_closing_at")
    for student_id, opening, closing in sent:
        if student_id in due and due[student_id][1:3] == (opening, closing):
            del due[student_id]

    rows = []
    for student, opening, closing, key, expires in due.values():
        title_ar, body_ar, title_en, body_en = _snapshot(quiz, student, closing)
        reminder = StudentNotification(
            student_id=student.pk,
            notification_type=REMINDER_TYPE,
            quiz_id=quiz.pk,
            effective_opening_at=opening,
            effective_closing_at=closing,
            idempotency_key=key,
            title_ar=title_ar,
            body_ar=body_ar,
            title_en=title_en,
            body_en=body_en,
            navigation_type=StudentNotification.NavigationType.QUIZ,
            offering_id=quiz.course_offering_id,
            entity_id=quiz.pk,
            scheduled_for=now,
            push_expires_at=expires,
        )
        reminder.group_key = student_notification_group_key(reminder)
        rows.append(reminder)
    if rows:
        StudentNotification.objects.bulk_create(rows, ignore_conflicts=True)
    return len(rows)


def _schedule_for_quiz(quiz, offsets, now, deadline: float) -> int:
    in_progress = QuizAnswerSnapshot.objects.filter(quiz_id=quiz.pk, user_id=OuterRef("pk"))
    audience = (
        eligible_quiz_students(quiz)
        .filter(quiz_reminders_enabled=True)
        .exclude(Exists(in_progress))
        .order_by("pk")
        .only("pk", "time_zone")
    )
    # After the global deadline, a single appeal must not cause a scan of
    # every student on the course. Only individual windows can be due.
    if _latest_due_offset(offsets, quiz.opening_date, quiz.closing_date, now, appeal=False) is None:
        audience = audience.filter(Exists(QuizStudentOpening.objects.filter(
            quiz_id=quiz.pk, student_id=OuterRef("pk"), opening_date__lte=now,
            closing_date__gt=now,
            closing_date__lte=now + timedelta(hours=max(offsets[0], APPEAL_OFFSETS[0])),
        )))
    created = 0
    last_pk = 0
    while time.monotonic() < deadline:
        with transaction.atomic():
            # Serialize with grant replacement for one bounded batch. Concurrent
            # students can still start/submit under their own shared lock.
            if not _lock_quiz_for_read(quiz.pk):
                break
            if not Quiz.objects.filter(
                pk=quiz.pk, status=PublicationStatus.PUBLISHED, reminders_enabled=True,
                opening_date=quiz.opening_date, closing_date=quiz.closing_date,
                course_offering_id=quiz.course_offering_id,
                course_offering__status=PublicationStatus.PUBLISHED,
                course_offering__academic_year_level__academic_year__is_active=True,
            ).exists():
                break
            students = list(audience.filter(pk__gt=last_pk)[:REMINDER_BATCH_SIZE])
            if not students:
                break
            created += _schedule_batch(quiz, students, offsets, now)
            if len(students) < REMINDER_BATCH_SIZE:
                break
            last_pk = students[-1].pk
    return created


def schedule_quiz_reminders(*, limit: int = REMINDER_QUIZ_LIMIT) -> int:
    """Create one due reminder per student for each approaching published exam."""
    policy = QuizSettings.load()
    if not policy.exam_reminders_enabled:
        return 0
    try:
        offsets = parse_exam_reminder_offsets(policy.exam_reminder_offsets)
    except ValueError:
        logger.warning(
            "exam reminders misconfigured",
            extra={"event": "exam_reminder_config_invalid"},
        )
        return 0
    now = timezone.now()
    horizon = now + timedelta(hours=max(offsets[0], APPEAL_OFFSETS[0]))
    candidates = (
        Quiz.objects.select_related(
            "course_offering__course",
            "course_offering__academic_year_level__academic_year",
        )
        .filter(
            status=PublicationStatus.PUBLISHED,
            reminders_enabled=True,
            course_offering__status=PublicationStatus.PUBLISHED,
            course_offering__academic_year_level__academic_year__is_active=True,
        )
        .filter(
            Q(closing_date__gt=now, closing_date__lte=now + timedelta(hours=offsets[0]))
            | Q(
                student_openings__closing_date__gt=now,
                student_openings__closing_date__lte=horizon,
            )
        )
        .distinct()
        .order_by("closing_date", "pk")[: max(1, min(limit, REMINDER_QUIZ_LIMIT))]
    )
    created = 0
    deadline = time.monotonic() + REMINDER_BUDGET_SECONDS
    for quiz in candidates:
        if time.monotonic() >= deadline:
            break
        if is_active_published_quiz(quiz) is None:
            continue
        created += _schedule_for_quiz(quiz, offsets, now, deadline)
    if created:
        logger.info(
            "exam reminders created",
            extra={"event": "exam_reminders_created", "count": created},
        )
    return created
