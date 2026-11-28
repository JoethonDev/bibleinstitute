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

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from .models import (
    PublicationStatus,
    Quiz,
    QuizAnswerSnapshot,
    QuizSettings,
    QuizStudentOpening,
    StudentNotification,
    parse_exam_reminder_offsets,
    student_notification_group_key,
)
from .student_notifications import is_active_published_quiz
from .utils.quiz_access import eligible_quiz_students
from .utils.timezones import ensure_aware, format_human_datetime, timezone_name

logger = logging.getLogger(__name__)

REMINDER_TYPE = StudentNotification.NotificationType.QUIZ_REMINDER
REMINDER_BATCH_SIZE = 500
REMINDER_QUIZ_LIMIT = 50
# One tick must not occupy the shared worker; the idempotency key makes a
# re-run continue where the elapsed budget stopped.
REMINDER_BUDGET_SECONDS = 20


def _reminder_key(quiz_id: int, student_id: int, hours: int) -> str:
    return f"quiz:{quiz_id}:user:{student_id}:reminder:{hours}"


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


def _next_due_index(offsets, opening, closing, sent, now) -> int | None:
    """Return the first configured offset (in hours) that is due and unsent.

    Offsets earlier than the student's own opening time never fire, so a short
    exam window cannot produce a reminder before the exam exists. The key is the
    hour value, not the list position, so editing the configured list cannot
    make an unrelated reminder count as already sent.
    """
    for hours in offsets:
        if hours in sent:
            continue
        due_at = closing - timedelta(hours=hours)
        if due_at > now:
            return None
        if due_at < opening:
            continue
        return hours
    return None


def _schedule_for_quiz(quiz, offsets, now, deadline: float) -> int:
    openings = {
        opening.student_id: (
            ensure_aware(opening.opening_date),
            ensure_aware(opening.closing_date),
        )
        for opening in QuizStudentOpening.objects.filter(quiz_id=quiz.pk).only(
            "student_id",
            "opening_date",
            "closing_date",
        )
    }
    sent: dict[int, set[int]] = {}
    for student_id, key in StudentNotification.objects.filter(
        quiz_id=quiz.pk,
        notification_type=REMINDER_TYPE,
    ).values_list("student_id", "idempotency_key"):
        try:
            hours = int(key.rsplit(":", 1)[-1])
        except (TypeError, ValueError):
            continue
        sent.setdefault(student_id, set()).add(hours)

    in_progress = QuizAnswerSnapshot.objects.filter(
        quiz_id=quiz.pk,
        user_id=OuterRef("pk"),
    )
    audience = (
        eligible_quiz_students(quiz)
        .filter(quiz_reminders_enabled=True)
        .exclude(Exists(in_progress))
        .only("pk", "time_zone")
    )
    created = 0
    rows: list[StudentNotification] = []
    for student in audience.iterator(chunk_size=REMINDER_BATCH_SIZE):
        if time.monotonic() >= deadline:
            break
        opening, closing = openings.get(
            student.pk,
            (quiz.opening_date, quiz.closing_date),
        )
        opening, closing = ensure_aware(opening), ensure_aware(closing)
        if now < opening or now >= closing:
            continue
        hours = _next_due_index(
            offsets,
            opening,
            closing,
            sent.get(student.pk, set()),
            now,
        )
        if hours is None:
            continue
        title_ar, body_ar, title_en, body_en = _snapshot(quiz, student, closing)
        reminder = StudentNotification(
            student_id=student.pk,
            notification_type=REMINDER_TYPE,
            quiz_id=quiz.pk,
            effective_opening_at=opening,
            effective_closing_at=closing,
            idempotency_key=_reminder_key(quiz.pk, student.pk, hours),
            title_ar=title_ar,
            body_ar=body_ar,
            title_en=title_en,
            body_en=body_en,
            navigation_type=StudentNotification.NavigationType.QUIZ,
            offering_id=quiz.course_offering_id,
            entity_id=quiz.pk,
            scheduled_for=now,
            push_expires_at=closing,
        )
        reminder.group_key = student_notification_group_key(reminder)
        rows.append(reminder)
        if len(rows) >= REMINDER_BATCH_SIZE:
            StudentNotification.objects.bulk_create(rows, ignore_conflicts=True)
            created += len(rows)
            rows = []
    if rows:
        StudentNotification.objects.bulk_create(rows, ignore_conflicts=True)
        created += len(rows)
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
    horizon = now + timedelta(hours=offsets[0])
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
            Q(closing_date__gt=now, closing_date__lte=horizon)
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
