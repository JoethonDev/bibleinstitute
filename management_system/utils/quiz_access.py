from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ..academic_access import TARGETED_ENROLLMENT_TYPES
from ..models import (
    Enrollment,
    Grade,
    PublicationStatus,
    Quiz,
    QuizAnswerSnapshot,
    QuizAppeal,
    QuizAttemptHistory,
    QuizSettings,
    QuizStudentOpening,
    Submission,
    User,
)
from .timezones import ensure_aware


def eligible_quiz_students(quiz):
    normal_access = Enrollment.objects.filter(
        student_id=OuterRef("pk"),
        academic_year_level_id=quiz.course_offering.academic_year_level_id,
        enrollment_type=Enrollment.Type.NORMAL,
        status=Enrollment.Status.ACTIVE,
    )
    targeted_access = Enrollment.objects.filter(
        student_id=OuterRef("pk"),
        course_offering_id=quiz.course_offering_id,
        enrollment_type__in=(Enrollment.Type.REPEAT, Enrollment.Type.REMEDIAL, Enrollment.Type.MANUAL),
        status=Enrollment.Status.ACTIVE,
    )
    return User.objects.filter(
        role__role="student",
        is_active=True,
        application_status="active",
    ).filter(
        Exists(normal_access) | Exists(targeted_access)
    ).exclude(
        submitted_quizzes__quiz=quiz,
    ).order_by("last_name", "first_name", "username")


def quiz_window(quiz, user=None):
    if user is not None:
        opening = QuizStudentOpening.objects.filter(quiz=quiz, student=user).first()
        if opening:
            return opening.opening_date, opening.closing_date
    return quiz.opening_date, quiz.closing_date


def quiz_window_is_open(opening_date: datetime, closing_date: datetime, current_time: datetime) -> bool:
    current_time = ensure_aware(current_time)
    return ensure_aware(opening_date) <= current_time < ensure_aware(closing_date)


def quiz_status_from(quiz, grade, opening, current_time, can_write):
    """Canonical quiz-mode decision for one quiz with grade/opening pre-loaded.

    The single-quiz reader, the batched reader, and the mobile reader all call
    this function, so a page cannot drift from another page.
    """
    if grade is not None:
        return "view", grade

    opening_date = opening.opening_date if opening is not None else quiz.opening_date
    closing_date = opening.closing_date if opening is not None else quiz.closing_date
    if current_time < ensure_aware(opening_date):
        return "upcoming", None
    if not can_write:
        return "closed_unsolved", None
    if quiz_window_is_open(opening_date, closing_date, current_time):
        return "exam", None

    return "closed_unsolved", None


def quiz_attempt_status_from(quiz, grade, opening, current_time, can_write, snapshot=None):
    """Resolve one student-facing state, including the server-owned attempt."""
    if grade is None and snapshot is not None:
        # A later grant may replace the opening while this attempt is running.
        if can_write and ensure_aware(current_time) < ensure_aware(snapshot.deadline_at):
            return "exam", None
        return "closed_unsolved", None
    mode, grade = quiz_status_from(quiz, grade, opening, current_time, can_write)
    return ("ready" if mode == "exam" else mode), grade


def management_quiz_status(quiz: Quiz, current_time) -> str:
    """Canonical management preview state for one quiz."""
    if quiz.status != PublicationStatus.PUBLISHED:
        return "draft"
    if quiz.opening_date and quiz.opening_date > current_time:
        return "upcoming"
    if quiz.closing_date and quiz.closing_date <= current_time:
        return "closed_unsolved"
    return "ready"


def answers_releasable(
    grade: Grade | None,
    *,
    mode: str | None = None,
    window_closed: bool = False,
    policy: QuizSettings | None = None,
    quiz: Quiz | None = None,
    user: User | None = None,
) -> bool:
    """Canonical answer-release rule for solved and closed-unsolved students.

    A submitted student always sees the correct answers, even while the quiz is
    still open for peers. An unsolved student needs a past attempt, a closed
    window, and an enabled ``release_answers_to_unsolved`` setting.
    Expiring an attempt before the window closes does not release the key.
    Management preview/correction callers bypass this rule and must gate
    separately.
    """
    if grade is not None:
        return True
    if mode != "closed_unsolved" or not window_closed:
        return False
    policy = policy or QuizSettings.load()
    return bool(
        policy.release_answers_to_unsolved and quiz and user
        and QuizAttemptHistory.objects.filter(quiz=quiz, user=user).exclude(
            Exists(QuizAnswerSnapshot.objects.filter(quiz=quiz, user=user))
        ).exists()
    )


def grades_with_attempt_source() -> QuerySet[Grade]:
    """Report the source at start, even after an opening has been replaced."""
    history = QuizAttemptHistory.objects.filter(
        quiz_id=OuterRef("quiz_id"), user_id=OuterRef("user_id")
    )
    return Grade.objects.annotate(exceptional=Subquery(history.values("exceptional")[:1]))


@transaction.atomic
def grant_quiz_openings(quiz, students, opening_date, closing_date, granted_by) -> int:
    # Attempt creation locks this same row before reading per-student windows.
    quiz = Quiz.objects.select_for_update(of=("self",)).select_related(
        "course_offering",
    ).get(pk=quiz.pk)
    if closing_date <= opening_date:
        raise ValidationError({"closing_date": _("Closing date must be after opening date.")})

    student_ids = list(students.values_list("pk", flat=True))
    eligible_ids = set(eligible_quiz_students(quiz).filter(pk__in=student_ids).values_list("pk", flat=True))
    if eligible_ids != set(student_ids):
        raise ValidationError(_("Every selected student must be actively enrolled in this quiz's course scope."))

    existing = {
        opening.student_id: opening
        for opening in QuizStudentOpening.objects.filter(quiz=quiz, student_id__in=student_ids)
    }
    to_create = []
    to_update = []
    for student_id in student_ids:
        opening = existing.get(student_id)
        if opening is None:
            to_create.append(QuizStudentOpening(
                quiz=quiz,
                student_id=student_id,
                opening_date=opening_date,
                closing_date=closing_date,
                granted_by=granted_by,
            ))
        else:
            opening.opening_date = opening_date
            opening.closing_date = closing_date
            opening.granted_by = granted_by
            to_update.append(opening)
    if to_create:
        QuizStudentOpening.objects.bulk_create(to_create)
    if to_update:
        QuizStudentOpening.objects.bulk_update(to_update, ["opening_date", "closing_date", "granted_by"])
    from ..quiz_reminders import cancel_replaced_quiz_notifications
    cancel_replaced_quiz_notifications(quiz, student_ids, opening_date, closing_date)
    return len(student_ids)


def _has_quiz_start(student_id: int | OuterRef, quiz_id: int | OuterRef) -> Q:
    evidence = Q()
    for model in (QuizAttemptHistory, Grade, QuizAnswerSnapshot):
        evidence |= Q(Exists(model.objects.filter(user_id=student_id, quiz_id=quiz_id)))
    # Only a retained question can identify the quiz for a historical answer.
    return evidence | Q(Exists(Submission.objects.filter(
        user_id=student_id, question__quiz_id=quiz_id,
    )))


def appealable_quizzes(user: User, *, reviewing=False, current=None) -> QuerySet[Quiz]:
    """For review, user may be an outer student id. The filing cutoff no longer applies."""
    current = current or timezone.now()
    student_id = user if reviewing else user.pk
    active = Enrollment.objects.filter(
        student_id=student_id, status=Enrollment.Status.ACTIVE,
        student__is_active=True, student__role__role="student", student__application_status="active",
    ).filter(
        Q(enrollment_type=Enrollment.Type.NORMAL,
          academic_year_level_id=OuterRef("course_offering__academic_year_level_id"))
        | Q(enrollment_type__in=TARGETED_ENROLLMENT_TYPES, course_offering_id=OuterRef("course_offering_id"))
    )
    quizzes = Quiz.objects.filter(
        Exists(active),
        status=PublicationStatus.PUBLISHED, closing_date__lte=current,
        course_offering__status=PublicationStatus.PUBLISHED,
        course_offering__academic_year_level__academic_year__is_active=True,
    )
    quizzes = quizzes.exclude(_has_quiz_start(student_id, OuterRef("pk")))
    if reviewing:
        return quizzes
    cairo = ZoneInfo("Africa/Cairo")
    earliest = datetime.combine(current.astimezone(cairo).date() - timedelta(days=10), time.min, cairo)
    return quizzes.filter(closing_date__gte=earliest).exclude(appeals__student=user)


def appeal_queue() -> QuerySet[QuizAppeal]:
    # The student id belongs to the outer appeal, two levels above enrollment.
    eligible = appealable_quizzes(OuterRef(OuterRef("student_id")), reviewing=True)
    return QuizAppeal.objects.select_related(
        "student", "reviewed_by", "quiz__course_offering__academic_year_level__level",
        "quiz__course_offering__course",
    ).annotate(
        can_approve=Exists(eligible.filter(pk=OuterRef("quiz_id"))),
        has_started=_has_quiz_start(OuterRef("student_id"), OuterRef("quiz_id")),
    )


@transaction.atomic
def change_quiz_appeal(actor: User, data: dict) -> QuizAppeal:
    """Serialize against quiz starts, schedule changes, manual openings and other reviews."""
    from ..student_notifications import notify_quiz_appeal
    from .decorators import can_manage_academic_setup

    action = data["action"]
    review = action in ("approve", "decline")
    if review:
        if not can_manage_academic_setup(actor):
            raise PermissionDenied
    elif action not in ("submit", "edit", "withdraw") or not actor.is_active or actor.role.role != "student":
        raise PermissionDenied
    scope = QuizAppeal.objects.all() if review else QuizAppeal.objects.filter(student=actor)
    quiz_id = data.get("quiz")
    if action != "submit":
        quiz_id = scope.filter(pk=data["appeal"]).values_list("quiz_id", flat=True).first()
    quiz = Quiz.objects.select_for_update(of=("self",)).filter(pk=quiz_id).first()
    if not quiz:
        raise PermissionDenied
    if action == "submit":
        existing = scope.filter(quiz=quiz).first()
        if existing:
            return existing
        if not appealable_quizzes(actor).filter(pk=quiz_id).exists():
            raise ValidationError(_("This quiz is not eligible for an appeal."))
        appeal = QuizAppeal.objects.create(
            quiz=quiz, student=actor, reason=data["reason"], quiz_closed_at=quiz.closing_date,
        )
        notify_quiz_appeal(appeal)
        return appeal

    appeal = scope.select_for_update().get(pk=data["appeal"], quiz=quiz)
    status = QuizAppeal.Status
    if appeal.status != status.PENDING or appeal.version != data["version"]:
        raise ValidationError(_("This appeal has changed. Refresh and review it again."))
    current = timezone.now()
    if action == "edit":
        appeal.reason = data["reason"]
    elif action == "withdraw":
        appeal.status = status.WITHDRAWN
        appeal.withdrawn_at = current
    else:
        appeal.reviewed_at = current
        appeal.reviewed_by = actor
        appeal.review_note = data["review_note"]
        appeal.status = status.DECLINED
        if action == "approve":
            if not appealable_quizzes(appeal.student_id, reviewing=True, current=current).filter(pk=quiz_id).exists():
                raise ValidationError(_("This appeal cannot currently be approved."))
            appeal.status = status.APPROVED
            appeal.approved_closing_at = current + timedelta(hours=data["hours"])
            grant_quiz_openings(quiz, User.objects.filter(pk=appeal.student_id),
                                current, appeal.approved_closing_at, actor)
    appeal.version += 1
    appeal.save()
    if review:
        notify_quiz_appeal(appeal)
    return appeal
