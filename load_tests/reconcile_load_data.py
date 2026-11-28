"""Independent persisted-data checks after a load-test scenario run.

    python load_tests/reconcile_load_data.py --confirm-disposable \
        --report load_tests/reports/reconcile.json

Read-only. Refuses any database not named lms_load_*. Exit code 1 lists every
violation, so a load run cannot report success while finalized answers, grades
or progress were lost, duplicated or credited to the wrong account.
"""

import argparse
import json
import os
import sys
from collections import OrderedDict
from pathlib import Path

import django

LOAD_DB_PREFIX = "lms_load_"


def _setup():
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
    django.setup()


def _violations():
    from django.db.models import Count, Exists, F, OuterRef, Subquery, Sum
    from django.db.models.functions import Coalesce

    from management_system.models import (
        Enrollment,
        Grade,
        LectureProgress,
        QuizAnswerSnapshot,
        Quiz,
        Submission,
        User,
    )

    failures = OrderedDict()

    over_total = Grade.objects.filter(total_grade__gt=F("quiz__total_grade"))
    failures["grade_above_quiz_total"] = over_total.count()

    saved = (
        Submission.objects.filter(
            user=OuterRef("user"),
            question__quiz=OuterRef("quiz"),
            question__removed_at__isnull=True,
        )
        .order_by()
        .values("user")
        .annotate(total=Sum("grade"))
        .values("total")
    )
    mismatched = (
        Grade.objects.annotate(saved_total=Coalesce(Subquery(saved), 0))
        .exclude(total_grade=F("saved_total"))
        .count()
    )
    failures["grade_total_not_sum_of_answers"] = mismatched

    ungraded = (
        Submission.objects.filter(question__isnull=False)
        .exclude(
            Exists(
                Grade.objects.filter(
                    user=OuterRef("user"), quiz=OuterRef("question__quiz")
                )
            )
        )
        .count()
    )
    failures["answer_without_grade"] = ungraded

    failures["duplicate_answer"] = (
        Submission.objects.filter(question__isnull=False)
        .values("user", "question")
        .annotate(rows=Count("id"))
        .filter(rows__gt=1)
        .count()
    )

    failures["student_with_two_active_years"] = (
        Enrollment.objects.filter(
            status=Enrollment.Status.ACTIVE,
            enrollment_type=Enrollment.Type.NORMAL,
        )
        .values("student", "academic_year_level__academic_year")
        .annotate(rows=Count("id"))
        .filter(rows__gt=1)
        .count()
    )

    failures["progress_percent_out_of_range"] = LectureProgress.objects.filter(
        percent__gt=100
    ).count()

    failures["duplicate_quiz_snapshot"] = (
        QuizAnswerSnapshot.objects.values("user", "quiz")
        .annotate(rows=Count("id"))
        .filter(rows__gt=1)
        .count()
    )

    answered = Submission.objects.filter(
        user=OuterRef("user"),
        question__quiz=OuterRef("quiz"),
        question__isnull=False,
    )
    failures["grade_without_answers"] = (
        Grade.objects.annotate(has_answer=Exists(answered)).filter(has_answer=False).count()
    )

    counts = {
        "users": User.objects.count(),
        "quizzes": Quiz.objects.count(),
        "enrollments": Enrollment.objects.count(),
        "grades": Grade.objects.count(),
        "answers": Submission.objects.count(),
        "progress": LectureProgress.objects.count(),
        "snapshots": QuizAnswerSnapshot.objects.count(),
    }
    return counts, failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-disposable", action="store_true")
    parser.add_argument("--report", default="")
    args = parser.parse_args(argv)

    if not args.confirm_disposable:
        raise SystemExit("Refusing to continue without --confirm-disposable.")

    _setup()
    from django.db import connection

    name = str(connection.settings_dict.get("NAME") or "")
    if not name.startswith(LOAD_DB_PREFIX):
        raise SystemExit(
            "Refusing reconciliation on %r; expected a %s* database."
            % (name, LOAD_DB_PREFIX)
        )

    counts, failures = _violations()
    bad = {key: value for key, value in failures.items() if value}
    report = {"database": name, "counts": counts, "violations": failures}

    print("database: %s" % name)
    for key, value in counts.items():
        print("  %-12s %d" % (key, value))
    if bad:
        print("VIOLATIONS")
        for key, value in bad.items():
            print("  %-32s %d" % (key, value))
    else:
        print("reconcile ok: no persisted-data violations")

    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")

    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
