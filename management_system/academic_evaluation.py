from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Exists, F, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext as _

from .academic_formula import save_promotion_formula
from .admin_operations import (
    AdminOperationError,
    create_admin_operation,
    assert_admin_operation_progress,
    require_admin_operation_actor,
)
from .models import (
    AdminOperationJob,
    AcademicYearLevel,
    AttendancePolicy,
    CourseOffering,
    Enrollment,
    EvaluationResult,
    Lesson,
    PromotionFormula,
    PromotionHistory,
    PromotionRule,
    PublicationStatus,
    Question,
    Submission,
    Quiz,
)
from .utils.attendance import attendance_scores_for_students
from .utils.decorators import is_admin
from .utils.timezones import application_timezone

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EvaluationPlan:
    formula: PromotionFormula
    rules: tuple[PromotionRule, ...]
    course_offering: CourseOffering
    published_lesson_count: int
    quiz_possible_points: dict[int, int]
    grading_errors: tuple[str, ...]
    attendance_policy: AttendancePolicy | None = None


def _quiz_scope(rule: PromotionRule, offering: CourseOffering, starts_on: date, ends_on: date) -> Q:
    local_start = timezone.make_aware(datetime.combine(starts_on, time.min), application_timezone())
    local_end = timezone.make_aware(datetime.combine(ends_on + timedelta(days=1), time.min), application_timezone())
    query = Q(
        course_offering=offering,
        status=PublicationStatus.PUBLISHED,
        closing_date__gte=local_start,
        closing_date__lt=local_end,
    )
    if rule.quiz_type_id:
        query &= Q(quiz_type_id=rule.quiz_type_id)
    return query


def _selected_quiz_query(rules, offering, starts_on, ends_on):
    query = Q(pk__in=[])
    has_quiz = False
    for rule in rules:
        if rule.metric == PromotionRule.Metric.QUIZ:
            query |= _quiz_scope(rule, offering, starts_on, ends_on)
            has_quiz = True
    return query if has_quiz else Q(pk__in=[])


def _possible_points(rule, offering, starts_on, ends_on) -> int:
    value = Question.objects.filter(
        removed_at__isnull=True,
        quiz__in=Quiz.objects.filter(_quiz_scope(rule, offering, starts_on, ends_on))
    ).aggregate(total=Sum("grade"))["total"]
    return int(value or 0)


def _quiz_mismatch_errors(rules, offering, starts_on, ends_on) -> tuple[str, ...]:
    mismatches = Quiz.objects.filter(
        _selected_quiz_query(rules, offering, starts_on, ends_on)
    ).annotate(
        question_total=Coalesce(
            Sum("questions__grade", filter=Q(questions__removed_at__isnull=True)),
            Value(0),
        )
    ).exclude(
        total_grade=F("question_total")
    ).values_list("name", "total_grade", "question_total")
    return tuple(
        _("Quiz %(name)s declares %(declared)s points but its questions total %(actual)s.") % {
            "name": name,
            "declared": declared,
            "actual": actual or 0,
        }
        for name, declared, actual in mismatches
    )


def build_evaluation_plan(
    formula: PromotionFormula,
    rules=None,
    course_offering: CourseOffering | None = None,
) -> EvaluationPlan:
    offering = course_offering or formula.course_offering
    if offering is None:
        raise ValidationError(_("A course offering is required to build a course evaluation plan."))
    rules = tuple(rules if rules is not None else formula.rules.select_related("quiz_type").all())
    starts_on = formula.evaluation_starts_on
    ends_on = formula.evaluation_ends_on
    quiz_possible_points = {
        rule.pk: _possible_points(rule, offering, starts_on, ends_on)
        for rule in rules
        if rule.metric == PromotionRule.Metric.QUIZ
    }
    attendance_policy = (
        AttendancePolicy.load()
        if any(rule.metric == PromotionRule.Metric.ATTENDANCE for rule in rules)
        else None
    )
    return EvaluationPlan(
        formula=formula,
        rules=rules,
        course_offering=offering,
        published_lesson_count=Lesson.objects.filter(
            course_offering=offering,
            status=PublicationStatus.PUBLISHED,
        ).count(),
        quiz_possible_points=quiz_possible_points,
        grading_errors=_quiz_mismatch_errors(rules, offering, starts_on, ends_on),
        attendance_policy=attendance_policy,
    )


def evaluation_enrollments(plan: EvaluationPlan):
    """Return one lazy annotated queryset for normal students in one offering."""
    selected_quizzes = _selected_quiz_query(
        plan.rules,
        plan.course_offering,
        plan.formula.evaluation_starts_on,
        plan.formula.evaluation_ends_on,
    )
    annotations = {}

    unresolved = Submission.objects.filter(
        user=OuterRef("student_id"),
        question__quiz__in=Quiz.objects.filter(selected_quizzes),
        question__removed_at__isnull=True,
        is_graded=False,
    ).values("user").annotate(
        count=Count("question_id", distinct=True),
        points=Sum("question__grade"),
    )
    annotations["unresolved_question_count"] = Coalesce(
        Subquery(unresolved.values("count")[:1]), Value(0), output_field=IntegerField()
    )
    annotations["unresolved_question_points"] = Coalesce(
        Subquery(unresolved.values("points")[:1]), Value(0), output_field=IntegerField()
    )

    for rule in plan.rules:
        prefix = f"evaluation_rule_{rule.pk}"
        if rule.metric == PromotionRule.Metric.QUIZ:
            rule_quizzes = Quiz.objects.filter(_quiz_scope(
                rule,
                plan.course_offering,
                plan.formula.evaluation_starts_on,
                plan.formula.evaluation_ends_on,
            ))
            earned = Submission.objects.filter(
                user=OuterRef("student_id"),
                question__quiz__in=rule_quizzes,
                question__removed_at__isnull=True,
                is_graded=True,
            ).values("user").annotate(total=Sum("grade")).values("total")[:1]
            unresolved_rule = Submission.objects.filter(
                user=OuterRef("student_id"),
                question__quiz__in=rule_quizzes,
                question__removed_at__isnull=True,
                is_graded=False,
            ).values("user").annotate(points=Sum("question__grade")).values("points")[:1]
            annotations[f"{prefix}_earned"] = Coalesce(
                Subquery(earned), Value(0), output_field=IntegerField()
            )
            annotations[f"{prefix}_unresolved_points"] = Coalesce(
                Subquery(unresolved_rule), Value(0), output_field=IntegerField()
            )

    return Enrollment.objects.filter(
        academic_year_level=plan.formula.academic_year_level,
        enrollment_type=Enrollment.Type.NORMAL,
        course_offering__isnull=True,
        status__in=[Enrollment.Status.ACTIVE, Enrollment.Status.COMPLETED],
    ).select_related(
        "student", "academic_year_level__academic_year", "academic_year_level__level"
    ).annotate(**annotations)


def _json_number(value) -> int | float:
    value = Decimal(value)
    return int(value) if value == value.to_integral_value() else float(value)


def evaluate_enrollment_page(enrollments, plan: EvaluationPlan) -> list[dict]:
    """Evaluate one bounded enrollment page with a single graded-attendance query."""
    enrollments = list(enrollments)
    scores: dict[int, Decimal] = {}
    if plan.attendance_policy is not None:
        offline_student_ids = [
            enrollment.student_id
            for enrollment in enrollments
            if enrollment.student.study_mode != "online"
        ]
        if offline_student_ids:
            scores = attendance_scores_for_students(
                student_ids=offline_student_ids,
                course_offering=plan.course_offering,
                starts_on=plan.formula.evaluation_starts_on,
                ends_on=plan.formula.evaluation_ends_on,
                policy=plan.attendance_policy,
            )
    return [
        evaluate_enrollment(enrollment, plan, scores.get(enrollment.student_id))
        for enrollment in enrollments
    ]


def evaluate_enrollment(enrollment, plan: EvaluationPlan, attendance_score: Decimal | None = None) -> dict:
    """Calculate one already-annotated course row; callers pass bounded pages."""
    metrics = []
    metric_errors = []
    online = enrollment.student.study_mode == "online"
    for rule in plan.rules:
        prefix = f"evaluation_rule_{rule.pk}"
        if rule.metric == PromotionRule.Metric.ATTENDANCE:
            if online:
                continue
            denominator = plan.published_lesson_count
            earned = attendance_score if attendance_score is not None else Decimal("0")
        else:
            denominator = plan.quiz_possible_points[rule.pk] - getattr(
                enrollment, f"{prefix}_unresolved_points", 0
            )
            earned = getattr(enrollment, f"{prefix}_earned", 0)
        denominator = max(int(denominator), 0)
        if denominator == 0 and rule.metric != PromotionRule.Metric.ATTENDANCE:
            # Zero graded points is missing evidence, never an earned 0 percent.
            # Use one neutral message for both "no questions" and "all points
            # still awaiting manual grading" so the saved error is not a lie.
            no_evidence = _("No graded questions were available for this quiz rule.")
            if no_evidence not in metric_errors:
                metric_errors.append(no_evidence)
        percent = (Decimal(earned) * Decimal("100") / Decimal(denominator)) if denominator else Decimal("0")
        display_percent = percent.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        metrics.append({
            "rule_id": rule.pk,
            "metric": rule.metric,
            "quiz_type_id": rule.quiz_type_id,
            "percent": display_percent,
            "minimum_percent": rule.minimum_percent,
            "passed": display_percent >= rule.minimum_percent,
            "denominator": denominator,
            "earned": _json_number(earned),
        })

    errors = list(plan.grading_errors) + metric_errors
    unresolved_count = int(getattr(enrollment, "unresolved_question_count", 0))
    unresolved_points = int(getattr(enrollment, "unresolved_question_points", 0))
    if unresolved_count:
        errors.append(_("%(count)d unresolved manual-grade question(s), excluding %(points)d point(s).") % {
            "count": unresolved_count,
            "points": unresolved_points,
        })
    if (
        plan.published_lesson_count == 0
        and not online
        and any(rule.metric == PromotionRule.Metric.ATTENDANCE for rule in plan.rules)
    ):
        errors.append(_("This course has no published lectures."))

    applicable = [metric for metric in metrics if metric["metric"] != PromotionRule.Metric.ATTENDANCE or not online]
    applicable_rule_ids = {metric["rule_id"] for metric in applicable}
    total_weight = sum(
        (rule.weight_percent for rule in plan.rules if rule.pk in applicable_rule_ids),
        Decimal("0"),
    )
    weighted_score = Decimal("0")
    if not applicable or total_weight <= Decimal("0"):
        # Never invent a zero/fail score: the configuration does not apply to
        # this student mode, so the result is explicitly unevaluable.
        errors.append(_("No applicable promotion rules for this student's study mode."))
    else:
        for metric in applicable:
            rule = next(rule for rule in plan.rules if rule.pk == metric["rule_id"])
            weighted_score += metric["percent"] * rule.weight_percent / total_weight

    if errors:
        status = EvaluationResult.Status.UNEVALUABLE
    else:
        overall_score = weighted_score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        passed = all(metric["passed"] for metric in applicable) and overall_score >= plan.formula.overall_pass_percent
        status = EvaluationResult.Status.PASS if passed else EvaluationResult.Status.FAIL
    return {
        "enrollment": enrollment,
        "student": enrollment.student,
        "course_offering": plan.course_offering,
        "computed_score": weighted_score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        "computed_status": status,
        "metrics": metrics,
        "grading_errors": errors,
        "unresolved_question_count": unresolved_count,
        "unresolved_question_points": unresolved_points,
        "published_lesson_count": plan.published_lesson_count,
    }


def _metric_snapshot(row: dict) -> dict:
    return {
        "course_offering_id": row["course_offering"].pk,
        "course_name": row["course_offering"].course.name,
        "metrics": [
            {
                **metric,
                "percent": str(metric["percent"]),
                "minimum_percent": str(metric["minimum_percent"]),
            }
            for metric in row["metrics"]
        ],
        "published_lesson_count": row["published_lesson_count"],
        "grading_errors": row["grading_errors"],
        "unresolved_question_count": row["unresolved_question_count"],
        "unresolved_question_points": row["unresolved_question_points"],
    }


def _normal_enrollment_ids(scope):
    return Enrollment.objects.filter(
        academic_year_level=scope,
        enrollment_type=Enrollment.Type.NORMAL,
        course_offering__isnull=True,
        status__in=[Enrollment.Status.ACTIVE, Enrollment.Status.COMPLETED],
    ).values("pk")


def _persist_course_result_batch(formula, plan, enrollments, *, preserve_overrides=False) -> tuple[int, int]:
    enrollment_ids = [enrollment.pk for enrollment in enrollments]
    consumed_enrollment_ids = set(EvaluationResult.objects.filter(
        formula=formula,
        course_offering__isnull=True,
        promotion_history__isnull=False,
        enrollment_id__in=enrollment_ids,
    ).values_list("enrollment_id", flat=True))
    existing = {
        result.enrollment_id: result
        for result in EvaluationResult.objects.filter(
            formula=formula,
            course_offering=plan.course_offering,
            enrollment_id__in=enrollment_ids,
        )
    }
    new_results = []
    changed_results = []
    rows = {row["enrollment"].pk: row for row in evaluate_enrollment_page(enrollments, plan)}
    for enrollment in enrollments:
        if enrollment.pk in consumed_enrollment_ids:
            continue
        row = rows[enrollment.pk]
        result = existing.get(enrollment.pk)
        if result:
            result.computed_score = row["computed_score"]
            result.computed_status = row["computed_status"]
            result.metric_snapshot = _metric_snapshot(row)
            if not (preserve_overrides and result.overridden_at is not None):
                result.final_status = row["computed_status"]
                result.override_note = ""
                result.overridden_by = None
                result.overridden_at = None
            changed_results.append(result)
        else:
            new_results.append(EvaluationResult(
                formula=formula,
                enrollment=enrollment,
                course_offering=plan.course_offering,
                computed_score=row["computed_score"],
                computed_status=row["computed_status"],
                final_status=row["computed_status"],
                metric_snapshot=_metric_snapshot(row),
            ))
    if new_results:
        EvaluationResult.objects.bulk_create(new_results, batch_size=500)
    if changed_results:
        EvaluationResult.objects.bulk_update(
            changed_results,
            [
                "computed_score", "computed_status", "final_status", "metric_snapshot",
                "override_note", "overridden_by", "overridden_at", "calculated_at",
            ],
            batch_size=500,
        )
    return len(new_results), len(changed_results)


def _persist_aggregate_batch(formula, results_by_enrollment, *, preserve_overrides=False):
    # Annotate the consumed flag in the same query so promotion-history
    # immutability does not trigger one reverse lookup per student.
    existing = {
        result.enrollment_id: result
        for result in EvaluationResult.objects.filter(
            formula=formula,
            course_offering__isnull=True,
            enrollment_id__in=list(results_by_enrollment),
        ).annotate(
            consumed_by_promotion=Exists(
                PromotionHistory.objects.filter(evaluation_result=OuterRef("pk"))
            )
        )
    }
    new_results = []
    changed_results = []
    for enrollment_id, course_results in results_by_enrollment.items():
        # Overrides change the course final status; the aggregate must reflect
        # the decision the operator actually saved, not the original computed
        # status.
        failed = sum(result.final_status == EvaluationResult.Status.FAIL for result in course_results)
        unevaluable = any(result.final_status == EvaluationResult.Status.UNEVALUABLE for result in course_results)
        evaluable = [
            result for result in course_results
            if result.computed_status != EvaluationResult.Status.UNEVALUABLE
        ]
        score = (
            sum((result.computed_score for result in evaluable), Decimal("0")) / len(evaluable)
            if evaluable else Decimal("0")
        )
        status = EvaluationResult.Status.UNEVALUABLE if unevaluable else (
            EvaluationResult.Status.PASS if failed == 0 else EvaluationResult.Status.FAIL
        )
        snapshot = {
            "failed_course_count": failed,
            "repeat_threshold": formula.failed_courses_repeat_threshold,
            "courses": [
                {
                    "result_id": result.pk,
                    "offering_id": result.course_offering_id,
                    "course_id": result.course_offering.course_id,
                    "course_name": result.course_offering.course.name,
                    "score": str(result.computed_score),
                    "computed_status": result.computed_status,
                    "final_status": result.final_status,
                    "metric_snapshot": result.metric_snapshot,
                }
                for result in course_results
            ],
        }
        result = existing.get(enrollment_id)
        if result:
            if result.consumed_by_promotion:
                continue
            result.computed_score = score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            result.computed_status = status
            result.metric_snapshot = snapshot
            if not (preserve_overrides and result.overridden_at is not None):
                result.final_status = status
                result.override_note = ""
                result.overridden_by = None
                result.overridden_at = None
            changed_results.append(result)
        else:
            new_results.append(EvaluationResult(
                formula=formula,
                enrollment_id=enrollment_id,
                computed_score=score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                computed_status=status,
                final_status=status,
                metric_snapshot=snapshot,
            ))
    if new_results:
        EvaluationResult.objects.bulk_create(new_results, batch_size=500)
    if changed_results:
        EvaluationResult.objects.bulk_update(
            changed_results,
            [
                "computed_score", "computed_status", "final_status", "metric_snapshot",
                "override_note", "overridden_by", "overridden_at", "calculated_at",
            ],
            batch_size=500,
        )


def _scope_batch_total(scope, offerings, global_formula, specific_formulas) -> int:
    """Bounded progress total: normal enrollments x offerings that will run."""

    enrollment_total = _normal_enrollment_ids(scope).count()
    offering_total = sum(
        1 for offering in offerings
        if specific_formulas.get(offering.pk) or global_formula is not None
    )
    total = enrollment_total * offering_total
    if global_formula is not None:
        total += enrollment_total
    return total


def _recalculate_scope_batches(scope, *, progress=None, preserve_overrides=False, guard=None) -> tuple[int, int]:
    """Recalculate course and aggregate results, committing one student batch at a time.

    Each batch mutation and the caller's progress update share one transaction,
    so a killed worker never advances progress past committed results. Failed
    runs keep earlier committed batches; a retry recalculates the whole scope.
    """

    formulas = list(
        PromotionFormula.objects.filter(academic_year_level=scope).prefetch_related(
            "rules", "course_offering"
        )
    )
    global_formula = next((formula for formula in formulas if formula.course_offering_id is None), None)
    specific_formulas = {
        formula.course_offering_id: formula
        for formula in formulas
        if formula.course_offering_id is not None
    }
    offerings = list(
        CourseOffering.objects.filter(
            academic_year_level=scope,
            status=PublicationStatus.PUBLISHED,
        )
        .select_related("course", "academic_year_level__academic_year", "academic_year_level__level")
        .order_by("course__name", "pk")
    )
    if not offerings:
        raise ValidationError(_("No published course offerings are available for this formula."))
    if global_formula is None and not specific_formulas:
        return 0, 0

    active_formula_ids = [formula.pk for formula in formulas]
    with transaction.atomic():
        if guard:
            guard()
        current_enrollments = _normal_enrollment_ids(scope)
        EvaluationResult.objects.filter(
            formula_id__in=active_formula_ids,
            course_offering__isnull=False,
            promotion_history__isnull=True,
        ).exclude(enrollment_id__in=current_enrollments).delete()
        if global_formula is not None and specific_formulas:
            EvaluationResult.objects.filter(
                formula=global_formula,
                course_offering_id__in=list(specific_formulas),
                promotion_history__isnull=True,
            ).delete()

    total_units = _scope_batch_total(scope, offerings, global_formula, specific_formulas)
    processed = 0
    total_created = total_updated = 0

    def commit_course_batch(formula, plan, batch):
        nonlocal processed, total_created, total_updated
        with transaction.atomic():
            created, updated = _persist_course_result_batch(
                formula, plan, batch, preserve_overrides=preserve_overrides
            )
            processed += len(batch)
            total_created += created
            total_updated += updated
            if progress:
                progress(
                    processed=processed,
                    total=total_units,
                    succeeded=total_created + total_updated,
                )

    for offering in offerings:
        effective_formula = specific_formulas.get(offering.pk) or global_formula
        if effective_formula is None:
            continue
        plan = build_evaluation_plan(effective_formula, course_offering=offering)
        batch = []
        for enrollment in evaluation_enrollments(plan).order_by("pk").iterator(chunk_size=500):
            batch.append(enrollment)
            if len(batch) >= 500:
                commit_course_batch(effective_formula, plan, batch)
                batch = []
        if batch:
            commit_course_batch(effective_formula, plan, batch)

    if global_formula is not None:
        def commit_aggregate_batch(batch_enrollment_ids):
            nonlocal processed
            with transaction.atomic():
                course_results = EvaluationResult.objects.filter(
                    formula_id__in=active_formula_ids,
                    enrollment_id__in=batch_enrollment_ids,
                    course_offering__isnull=False,
                ).select_related("course_offering__course")
                grouped = {enrollment_id: [] for enrollment_id in batch_enrollment_ids}
                for course_result in course_results:
                    grouped[course_result.enrollment_id].append(course_result)
                _persist_aggregate_batch(
                    global_formula, grouped, preserve_overrides=preserve_overrides
                )
                processed += len(batch_enrollment_ids)
                if progress:
                    progress(
                        processed=processed,
                        total=total_units,
                        succeeded=total_created + total_updated,
                    )

        enrollment_ids = []
        for enrollment_row in _normal_enrollment_ids(scope).order_by("pk").iterator(chunk_size=500):
            enrollment_ids.append(enrollment_row["pk"])
            if len(enrollment_ids) >= 500:
                commit_aggregate_batch(enrollment_ids)
                enrollment_ids = []
        if enrollment_ids:
            commit_aggregate_batch(enrollment_ids)
    else:
        with transaction.atomic():
            if guard:
                guard()
            EvaluationResult.objects.filter(
                formula_id__in=active_formula_ids,
                course_offering__isnull=True,
                promotion_history__isnull=True,
            ).delete()
    return total_created, total_updated


def formula_rules_hash(formula) -> str:
    """Stable fingerprint of the immutable rule set for one calculation run."""

    payload = [
        {
            "metric": rule.metric,
            "quiz_type_id": rule.quiz_type_id,
            "weight": str(rule.weight_percent),
            "minimum": str(rule.minimum_percent),
            "ordering": rule.ordering,
        }
        for rule in formula.rules.order_by("ordering")
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def formula_calculation_active(scope) -> bool:
    return AdminOperationJob.objects.filter(
        kind=AdminOperationJob.Kind.FORMULA_RECALCULATION,
        academic_year_level=scope,
        status__in=[AdminOperationJob.Status.QUEUED, AdminOperationJob.Status.RUNNING],
    ).exists()


def save_formula_and_enqueue(
    *,
    scope,
    course_offering,
    overall_pass_percent,
    evaluation_starts_on,
    evaluation_ends_on,
    failed_courses_repeat_threshold,
    rules,
    actor,
    language: str = "ar",
):
    """Save the validated formula and queue one scope-wide recalculation job."""

    with transaction.atomic():
        # Serialize submissions for one scope so two admins cannot replace the
        # rules while a calculation is running.
        AcademicYearLevel.objects.select_for_update().get(pk=scope.pk)
        if formula_calculation_active(scope):
            raise ValidationError(_("A formula calculation is already in progress for this academic scope."))
        formula = save_promotion_formula(
            scope=scope,
            course_offering=course_offering,
            overall_pass_percent=overall_pass_percent,
            evaluation_starts_on=evaluation_starts_on,
            evaluation_ends_on=evaluation_ends_on,
            failed_courses_repeat_threshold=failed_courses_repeat_threshold,
            rules=rules,
            actor=actor,
        )
        job = create_admin_operation(
            actor=actor,
            kind=AdminOperationJob.Kind.FORMULA_RECALCULATION,
            input={"formula_id": formula.pk, "rules_hash": formula_rules_hash(formula)},
            conflict_key=f"formula:{scope.pk}",
            scope=scope,
            offering=formula.course_offering,
            language=language,
        )
    logger.info(
        "promotion formula queued",
        extra={
            "event": "formula_queued",
            "formula_id": formula.pk,
            "scope_id": scope.pk,
            "job_id": str(job.pk),
        },
    )
    return formula, job


def execute_formula_recalculation(job, token) -> dict:
    """J01 executor: recalculate the frozen formula generation in bounded batches."""

    require_admin_operation_actor(job)
    scope = AcademicYearLevel.objects.filter(pk=job.academic_year_level_id).first()
    if scope is None:
        raise AdminOperationError("scope_missing", _("The academic scope no longer exists."))
    formula = PromotionFormula.objects.filter(
        pk=(job.input or {}).get("formula_id"),
        academic_year_level=scope,
    ).first()
    if formula is None:
        raise AdminOperationError("formula_missing", _("The promotion formula no longer exists."))
    expected_hash = (job.input or {}).get("rules_hash")
    if expected_hash and formula_rules_hash(formula) != expected_hash:
        raise AdminOperationError(
            "formula_changed",
            _("The formula changed after this calculation was queued. Review the formula and try again."),
        )

    def progress(*, processed, total, succeeded):
        assert_admin_operation_progress(
            job.pk,
            token,
            processed=processed,
            succeeded=succeeded,
            failed=0,
            skipped=0,
            total=total,
            cursor={"processed": processed},
        )
        job.processed = processed
        job.succeeded = succeeded
        job.cursor = {"processed": processed}

    def guard():
        assert_admin_operation_progress(
            job.pk, token, processed=job.processed, succeeded=job.succeeded,
            failed=job.failed, skipped=job.skipped, cursor=job.cursor or {},
        )

    guard()
    retry = bool(int((job.cursor or {}).get("processed", 0) or 0) or int(job.processed or 0))
    created, updated = _recalculate_scope_batches(
        scope, progress=progress, preserve_overrides=retry, guard=guard
    )
    return {
        "status": AdminOperationJob.Status.COMPLETED,
        "result": {"created": created, "updated": updated, "formula_id": formula.pk},
    }


@transaction.atomic
def override_evaluation_result(*, result_id: int, final_status: str, note: str, actor):
    if not is_admin(actor):
        raise PermissionError(_("Only administrators can override evaluation results."))
    if final_status not in EvaluationResult.Status.values:
        raise ValueError(_("Invalid evaluation status."))
    scope_id = EvaluationResult.objects.values_list(
        "formula__academic_year_level_id", flat=True,
    ).get(pk=result_id)
    AcademicYearLevel.objects.select_for_update().get(pk=scope_id)
    if formula_calculation_active(scope_id):
        raise ValidationError(_("A formula calculation is already in progress for this academic scope."))
    result = EvaluationResult.objects.select_for_update(of=("self",)).select_related("formula").get(pk=result_id)
    if hasattr(result, "promotion_history"):
        raise ValidationError(_("A promoted result is immutable and cannot be overridden."))
    result.final_status = final_status
    result.override_note = note.strip()
    result.overridden_by = actor
    result.overridden_at = timezone.now()
    result.save(update_fields=["final_status", "override_note", "overridden_by", "overridden_at"])
    if result.course_offering_id:
        global_formula = PromotionFormula.objects.filter(
            academic_year_level_id=result.formula.academic_year_level_id,
            course_offering__isnull=True,
        ).first()
        if global_formula:
            formula_ids = PromotionFormula.objects.filter(
                academic_year_level_id=result.formula.academic_year_level_id,
            ).values_list("pk", flat=True)
            course_results = list(EvaluationResult.objects.filter(
                formula_id__in=formula_ids,
                enrollment_id=result.enrollment_id,
                course_offering__isnull=False,
            ).select_related("course_offering__course"))
            _persist_aggregate_batch(
                global_formula,
                {result.enrollment_id: course_results},
                preserve_overrides=True,
            )
    logger.info(
        "evaluation override saved",
        extra={
            "event": "evaluation_override_saved",
            "result_id": result_id,
            "student_id": result.enrollment.student_id,
            "final_status": final_status,
            "offering_id": result.course_offering_id,
        },
    )
    return result
