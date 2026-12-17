"""Server-owned timed exam attempts, snapshots, and bounded finalization."""
import json
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone
from django.utils.translation import gettext as _

from .models import (
    Grade, PublicationStatus, Question, Quiz, QuizAnswerSnapshot,
    QuizAttemptHistory, QuizStudentOpening, Submission, User,
)
from .utils.helpers import is_quiz_in_user_window

from .utils.quiz_access import quiz_window_is_open
from .utils.timezones import ensure_aware
from . import content_cache


def _quiz_question_ids(quiz_id: int) -> list[int]:
    """Shared question-id set; invalidated by every question write."""

    def load():
        return list(
            Question.objects.filter(
                quiz_id=quiz_id, removed_at__isnull=True
            ).values_list("pk", flat=True)[:501]
        )

    return content_cache.get_or_set("quiz-questions", quiz_id, 0, load, timeout=300)


def _lock_quiz_for_read(quiz_id: int) -> bool:
    """Take a shared transaction lock on the quiz schedule row.

    PostgreSQL ``FOR SHARE`` lets many students start/save/submit while an
    operator schedule update (``FOR UPDATE``) still waits for them. Django's
    ``select_for_update`` has no shared mode in this version, so the explicit
    statement is the canonical lock. SQLite has no row locks; the existence
    check preserves the same code path without pretending to lock.
    """
    if connection.vendor != "postgresql":
        return Quiz.objects.filter(pk=quiz_id).exists()
    table = Quiz._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM %s WHERE id = %%s FOR SHARE" % table, [quiz_id])
        return cursor.fetchone() is not None


def start_quiz_attempt(quiz_id: int, user) -> QuizAnswerSnapshot:
    """Create one server-owned timed attempt after rechecking access and window."""
    expired_snapshot = False
    with transaction.atomic():
        _lock_quiz_for_read(quiz_id)
        # Serialize two first starts even when no snapshot row exists yet.
        # Different students still acquire compatible quiz schedule locks.
        user = User.objects.select_for_update(of=("self",), no_key=True).select_related(
            "role"
        ).get(pk=user.pk)
        if not user.role or user.role.role != "student":
            raise PermissionDenied(_("Management users cannot start a student exam attempt."))
        quiz = Quiz.objects.select_related(
            "course_offering__academic_year_level__academic_year",
        ).filter(pk=quiz_id).first()
        if (
            quiz is None
            or quiz.status != PublicationStatus.PUBLISHED
            or not is_quiz_in_user_window(quiz, user)
        ):
            raise PermissionDenied(_("You do not have access to start this quiz."))
        snapshot = QuizAnswerSnapshot.objects.select_for_update().filter(quiz=quiz, user=user).first()
        if Grade.objects.filter(quiz_id=quiz.pk, user=user).exists():
            raise PermissionDenied(_("This quiz has already been submitted."))
        current = timezone.now()
        if snapshot is not None:
            if snapshot.deadline_at <= current:
                expired_snapshot = True
            else:
                return snapshot
        else:
            override = QuizStudentOpening.objects.filter(quiz=quiz, student=user).first()
            window = override or quiz
            closing = ensure_aware(window.closing_date)
            if current < ensure_aware(window.opening_date):
                raise PermissionDenied(_("This quiz is not open yet."))
            if not quiz_window_is_open(window.opening_date, closing, current):
                raise PermissionDenied(_("This quiz is closed."))
            # 0 minutes means "no time limit": the attempt is bounded only by the
            # quiz window, which is the closing date the operator set.
            if quiz.duration_minutes:
                deadline = min(current + timedelta(minutes=quiz.duration_minutes), closing)
            else:
                deadline = closing
            snapshot = QuizAnswerSnapshot.objects.create(
                quiz_id=quiz.pk,
                user=user,
                answers={},
                revision=1,
                deadline_at=deadline,
            )
            # Reconciliation discards blank attempts. Preserve their first start
            # and record the actual source on each permitted fresh attempt.
            QuizAttemptHistory.objects.update_or_create(
                quiz=quiz, user=user,
                defaults={"exceptional": override is not None},
                create_defaults={"first_started_at": current, "exceptional": override is not None},
            )

    if expired_snapshot:
        reconcile_snapshots(quiz.pk, user_id=user.pk)
        raise PermissionDenied(_("The time allowed for this quiz has expired."))
    return snapshot


def normalize_answers(
    quiz: Quiz, answers: dict, valid_ids: set[int] | None = None
) -> dict[str, str]:
    if not isinstance(answers, dict) or len(answers) > 500:
        raise ValidationError(_("Invalid quiz answers."))
    valid = (
        set(valid_ids)
        if valid_ids is not None
        else set(_quiz_question_ids(quiz.pk))
    )
    if len(valid) > 500:
        raise ValidationError(_("Invalid quiz answers."))
    result = {}
    for key, value in answers.items():
        if not str(key).isdigit():
            raise ValidationError(_("Invalid quiz question."))
        # A live editor can remove questions after the student loaded the exam.
        # Only current quiz IDs may be stored or graded; discard obsolete IDs.
        if int(key) not in valid:
            continue
        value = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
        if not isinstance(value, str) or len(value) > 50000:
            raise ValidationError(_("Invalid quiz answers."))
        result[str(int(key))] = value
    if len(json.dumps(result)) > 1000000:
        raise ValidationError(_("Invalid quiz answers."))
    return result


def _answer_is_present(value) -> bool:
    """True for a real response; empty and structured-empty values are blank."""
    if isinstance(value, str):
        value = value.strip()
        if not value or value == "-":
            return False
        if value[:1] in "[{":
            try:
                value = json.loads(value)
            except (TypeError, json.JSONDecodeError):
                return True
        else:
            return True
    return value not in (None, "", [], {})


def _has_answered_question(answers: dict) -> bool:
    """True when at least one stored answer is a real response."""
    return any(_answer_is_present(value) for value in answers.values())


def _submission_rows(quiz: Quiz, user_id: int, answers: dict, questions: list[Question]) -> tuple[list[Submission], Grade]:
    submissions = []
    for question in questions:
        submission = Submission(user_id=user_id, question=question,
                                submitted_answer=answers.get(str(question.pk), "-"))
        submission.assign_grade()
        submissions.append(submission)
    return submissions, Grade(quiz=quiz, user_id=user_id, total_grade=sum(row.grade for row in submissions))


@transaction.atomic
def submit_answers(
    quiz_id: int,
    user,
    answers: dict,
    *,
    require_complete: bool = False,
) -> Grade:
    _lock_quiz_for_read(quiz_id)
    quiz = Quiz.objects.select_related(
        "course_offering__academic_year_level__academic_year"
    ).get(pk=quiz_id)
    grade = Grade.objects.filter(quiz=quiz, user=user).first()
    if grade:
        QuizAnswerSnapshot.objects.filter(quiz=quiz, user=user).delete()
        return grade
    snapshot = QuizAnswerSnapshot.objects.select_for_update().filter(quiz=quiz, user=user).first()
    if snapshot is None:
        grade = Grade.objects.filter(quiz=quiz, user=user).first()
        if grade:
            return grade
        raise PermissionDenied(_("Start the quiz before submitting answers."))
    current_time = timezone.now()
    if snapshot.deadline_at <= current_time:
        # We already own the shared schedule lock and this snapshot. Upgrading
        # to an exclusive quiz lock can deadlock two concurrent late submits.
        _finalize_due_snapshots(quiz, user_id=user.pk, batch_size=1)
        grade = Grade.objects.filter(quiz=quiz, user=user).first()
        if grade:
            return grade
        raise PermissionDenied(_("The time allowed for this quiz has expired."))
    if quiz.status != PublicationStatus.PUBLISHED or not is_quiz_in_user_window(quiz, user):
        raise PermissionDenied(_("Invalid Request, submission is closed!"))
    questions = list(
        Question.objects.filter(quiz=quiz, removed_at__isnull=True).order_by("pk")[:501]
    )
    answers = normalize_answers(
        quiz, answers, valid_ids={question.pk for question in questions}
    )
    if not _has_answered_question(answers):
        raise ValidationError(_("Answer at least one question before submitting this quiz."))
    if require_complete and any(
        not _answer_is_present(answers.get(str(question.pk), ""))
        for question in questions
    ):
        # Every current question must be answered. A question added by a live
        # editor after the page loaded blocks an early submit; the deadline
        # path still finalizes the saved answers.
        raise ValidationError(_("Answer every question before submitting this quiz."))
    submissions, grade = _submission_rows(quiz, user.pk, answers, questions)
    Submission.objects.bulk_create(submissions, batch_size=500)
    grade.save()
    QuizAnswerSnapshot.objects.filter(quiz=quiz, user=user).delete()
    return grade


@transaction.atomic
def save_snapshot(quiz_id: int, user, answers: dict, revision: int) -> QuizAnswerSnapshot | None:
    _lock_quiz_for_read(quiz_id)
    quiz = Quiz.objects.select_related("course_offering").get(pk=quiz_id)
    if Grade.objects.filter(quiz=quiz, user=user).exists():
        QuizAnswerSnapshot.objects.filter(quiz=quiz, user=user).delete()
        return None
    snapshot = QuizAnswerSnapshot.objects.select_for_update().filter(quiz=quiz, user=user).first()
    current_time = timezone.now()
    if (
        snapshot is None
        or snapshot.deadline_at <= current_time
        or quiz.status != PublicationStatus.PUBLISHED
        or not is_quiz_in_user_window(quiz, user)
    ):
        raise PermissionDenied(_("Invalid Request, submission is closed!"))
    answers = normalize_answers(quiz, answers)
    # Retrying an acknowledged-equivalent payload after a lost response is safe.
    if snapshot and (snapshot.answers == answers or (
        revision != snapshot.revision and normalize_answers(quiz, snapshot.answers) == answers
    )):
        return snapshot
    if revision != (snapshot.revision if snapshot else 0):
        raise ValidationError(_("Answers changed in another window. Reload before saving."), code="snapshot_conflict")
    if snapshot:
        snapshot.answers = answers
        snapshot.revision += 1
        snapshot.save(update_fields=["answers", "revision", "updated_at"])
    else:
        raise PermissionDenied(_("Start the quiz before saving answers."))
    return snapshot


def due_snapshots() -> QuerySet[QuizAnswerSnapshot]:
    cutoff = timezone.now()
    return QuizAnswerSnapshot.objects.annotate(
        has_grade=Exists(Grade.objects.filter(quiz_id=OuterRef("quiz_id"), user_id=OuterRef("user_id"))),
    ).filter(deadline_at__lte=cutoff)


@transaction.atomic
def reconcile_snapshots(quiz_id: int, *, user_id: int | None = None, batch_size: int = 100) -> tuple[int, bool]:
    """Finalize only saved answers whose server-owned attempt deadline has passed.

    Accepted drafts retain their authority after enrollment/year archival. Current
    student input is never consulted by this recovery path.
    """
    quiz = Quiz.objects.select_for_update().only("pk").get(pk=quiz_id)
    return _finalize_due_snapshots(quiz, user_id=user_id, batch_size=batch_size)


def _finalize_due_snapshots(quiz: Quiz, *, user_id: int | None, batch_size: int) -> tuple[int, bool]:
    """Caller owns the quiz schedule lock until all snapshots are consumed."""
    rows = due_snapshots().filter(quiz=quiz)
    if user_id is not None:
        rows = rows.filter(user_id=user_id)
    snapshots = list(rows.select_for_update(of=("self",)).order_by("pk")[:batch_size])
    if not snapshots:
        return 0, False
    questions = list(Question.objects.filter(quiz=quiz, removed_at__isnull=True).order_by("pk")[:501])
    if len(questions) > 500:
        raise ValidationError(_("Invalid quiz answers."))
    # Bulk write a bounded student batch; no queries inside the student loop.
    submissions, grades = [], []
    for snapshot in snapshots:
        if snapshot.has_grade or not _has_answered_question(snapshot.answers):
            # An opened-but-untouched attempt is not a submission. Drop it so
            # the student can start again while the quiz window is still open.
            continue
        answers, grade = _submission_rows(quiz, snapshot.user_id, snapshot.answers, questions)
        submissions.extend(answers)
        grades.append(grade)
    Submission.objects.bulk_create(submissions, batch_size=500)
    Grade.objects.bulk_create(grades, batch_size=100)
    QuizAnswerSnapshot.objects.filter(pk__in=[row.pk for row in snapshots]).delete()
    return len(grades), len(snapshots) == batch_size


def quiz_snapshot_result(*, quiz: Quiz, user, payload: object) -> dict[str, int | bool]:
    """Apply a validated web or mobile snapshot command and return its result."""
    if not isinstance(payload, dict):
        raise ValueError("Invalid quiz answers.")
    if payload.get("reconcile") is True:
        reconcile_snapshots(quiz.pk, user_id=user.pk)
        submitted = Grade.objects.filter(quiz=quiz, user=user).exists()
        return {"submitted": submitted}

    revision = payload.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("Invalid quiz answers.")
    snapshot = save_snapshot(quiz.pk, user, payload.get("answers"), revision)
    return {
        "submitted": snapshot is None,
        "revision": snapshot.revision if snapshot else 0,
    }
