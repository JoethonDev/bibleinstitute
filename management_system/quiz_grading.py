"""Reconcile saved quiz scores with the current question grading rules."""

from collections.abc import Iterable

from django.db import transaction
from django.db.models import IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from .models import Grade, Question, Submission

QUESTION_BATCH_SIZE = 100
SUBMISSION_BATCH_SIZE = 500


def _regrade_question_batch(
    quiz_id: int,
    question_ids: list[int],
    reset_ids: set[int],
    clamp_ids: set[int],
) -> int:
    """Regrade one bounded question batch and commit before the next one."""
    evaluated = 0
    with transaction.atomic():
        # Lock only this batch's definition rows; the quiz row stays free for
        # student saves and the next batch starts from a fresh snapshot.
        questions = {
            question.pk: question
            for question in Question.objects.select_for_update()
            .filter(pk__in=question_ids, quiz_id=quiz_id, removed_at__isnull=True)
            .filter(Q(auto_grade=True) | Q(pk__in=reset_ids | clamp_ids))
        }
        if not questions:
            return 0
        last_pk = 0
        while True:
            batch = list(
                Submission.objects.filter(
                    question_id__in=questions.keys(),
                    pk__gt=last_pk,
                )
                .only("pk", "question_id", "submitted_answer", "grade", "is_graded")
                .order_by("pk")[:SUBMISSION_BATCH_SIZE]
            )
            if not batch:
                break
            last_pk = batch[-1].pk
            changed = []
            for submission in batch:
                question = questions[submission.question_id]
                evaluated += 1
                old_state = (submission.is_graded, submission.grade)
                if question.auto_grade:
                    submission.is_graded = True
                    submission.grade = question.get_auto_grade(submission.submitted_answer)
                elif question.pk in reset_ids:
                    submission.is_graded = False
                    submission.grade = 0
                elif submission.is_graded:
                    submission.grade = min(submission.grade, question.grade)
                if old_state != (submission.is_graded, submission.grade):
                    changed.append(submission)
            if changed:
                Submission.objects.bulk_update(
                    changed, ["is_graded", "grade"], batch_size=SUBMISSION_BATCH_SIZE
                )
    return evaluated


def regrade_submission(
    grade: Grade,
    corrections: Iterable[tuple[Submission, int]],
) -> int:
    """Save validated manual corrections and recompute one student's total.

    The total is the sum of that student's non-removed submission grades. The
    caller owns the Quiz/Grade/Submission locks; this function only writes.
    """
    corrections = list(corrections)
    for submission, manual_grade in corrections:
        submission.assign_grade(True, manual_grade)
    if corrections:
        Submission.objects.bulk_update(
            [submission for submission, _manual_grade in corrections],
            ["is_graded", "grade"],
        )
    grade.total_grade = (
        Submission.objects.filter(
            user_id=grade.user_id,
            question__quiz_id=grade.quiz_id,
            question__removed_at__isnull=True,
        ).aggregate(total=Sum("grade"))["total"]
        or 0
    )
    grade.save(update_fields=["total_grade"])
    return grade.total_grade


def regrade_quiz_submissions(
    quiz_id: int,
    question_ids: Iterable[int] | None = (),
    *,
    reset_manual_ids: Iterable[int] = (),
    clamp_manual_ids: Iterable[int] = (),
) -> int:
    """Regrade selected questions (None means all automatic questions) and totals."""
    selected_ids = set(question_ids) if question_ids is not None else None
    reset_ids = set(reset_manual_ids)
    clamp_ids = set(clamp_manual_ids)
    evaluated = 0

    question_queryset = Question.objects.filter(
        quiz_id=quiz_id,
        removed_at__isnull=True,
    )
    if selected_ids is not None:
        question_queryset = question_queryset.filter(pk__in=selected_ids)
    question_queryset = question_queryset.filter(
        Q(auto_grade=True) | Q(pk__in=reset_ids | clamp_ids)
    )
    last_question_pk = 0
    while True:
        question_batch = list(
            question_queryset.filter(pk__gt=last_question_pk)
            .order_by("pk")
            .values_list("pk", flat=True)[:QUESTION_BATCH_SIZE]
        )
        if not question_batch:
            break
        last_question_pk = question_batch[-1]
        evaluated += _regrade_question_batch(
            quiz_id, question_batch, reset_ids, clamp_ids
        )

    totals = (
        Submission.objects.filter(
            user_id=OuterRef("user_id"),
            question__quiz_id=quiz_id,
            question__removed_at__isnull=True,
        )
        .order_by()
        .values("user_id")
        .annotate(total=Sum("grade"))
        .values("total")[:1]
    )
    Grade.objects.filter(quiz_id=quiz_id).update(
        total_grade=Coalesce(Subquery(totals, output_field=IntegerField()), Value(0))
    )

    return evaluated
