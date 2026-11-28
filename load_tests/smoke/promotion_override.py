#!/usr/bin/env python3
"""Checks that an aggregate override controls promotion."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from django.core.exceptions import ValidationError

from management_system.academic_enrollment import _promotion_decision
from management_system.models import EvaluationResult

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def result(final_status, *, overridden=False):
    return SimpleNamespace(
        formula=SimpleNamespace(failed_courses_repeat_threshold=2),
        final_status=final_status,
        computed_status=final_status,
        overridden_at=object() if overridden else None,
    )


def courses(*statuses):
    return [SimpleNamespace(final_status=status) for status in statuses]


def main() -> int:
    if os.environ.get("PROMOTION_OVERRIDE_SMOKE") != "1":
        print("Refusing to run: set PROMOTION_OVERRIDE_SMOKE=1.")
        return 2

    passed, partial, failed = _promotion_decision(
        result(EvaluationResult.Status.PASS),
        courses(EvaluationResult.Status.PASS),
    )
    check("No override: all courses pass", passed and not partial and not failed)

    passed, partial, failed = _promotion_decision(
        result(EvaluationResult.Status.FAIL),
        courses(EvaluationResult.Status.PASS, EvaluationResult.Status.FAIL),
    )
    check("No override: one failed course below threshold is partial", not passed and partial and len(failed) == 1)

    passed, partial, failed = _promotion_decision(
        result(EvaluationResult.Status.PASS, overridden=True),
        courses(EvaluationResult.Status.FAIL),
    )
    check("Aggregate PASS override promotes despite a failed course", passed and not partial and not failed)

    passed, partial, failed = _promotion_decision(
        result(EvaluationResult.Status.FAIL, overridden=True),
        courses(EvaluationResult.Status.PASS),
    )
    check("Aggregate FAIL override repeats despite all courses passing", not passed and not partial and not failed)

    passed, partial, _failed = _promotion_decision(
        result(EvaluationResult.Status.FAIL, overridden=True),
        courses(EvaluationResult.Status.FAIL),
    )
    check("Aggregate FAIL override keeps the failed-course detail", not passed and partial)

    try:
        _promotion_decision(
            result(EvaluationResult.Status.UNEVALUABLE, overridden=True),
            courses(EvaluationResult.Status.PASS),
        )
    except ValidationError:
        rejected = True
    else:
        rejected = False
    check("An UNEVALUABLE aggregate override is rejected", rejected)

    try:
        _promotion_decision(
            result(EvaluationResult.Status.PASS),
            courses(EvaluationResult.Status.UNEVALUABLE),
        )
    except ValidationError:
        rejected = True
    else:
        rejected = False
    check("An unevaluable course blocks promotion without an override", rejected)

    try:
        _promotion_decision(result(EvaluationResult.Status.PASS), [])
    except ValidationError:
        rejected = True
    else:
        rejected = False
    check("No course results block promotion without an override", rejected)

    failed_checks = [name for name, ok in CHECKS if not ok]
    print(f"{len(CHECKS) - len(failed_checks)}/{len(CHECKS)} checks passed")
    if failed_checks:
        print("Failed checks: " + ", ".join(failed_checks))
        return 1
    print("ALL_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
