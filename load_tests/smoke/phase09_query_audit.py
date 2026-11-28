"""Read-only EXPLAIN and query-count audit for the critical LMS paths.

Run against the seeded disposable load database only:

    POSTGRES_DB=lms_load_test ... python load_tests/smoke/phase09_query_audit.py

The guard refuses any database not named lms_load_*. It executes SELECTs and
authenticated GETs only. --counts also renders the student pages once and fails
when any normalized SQL statement repeats four or more times (the N+1 rule used
by the project reviews). --full prints complete JSON plans.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import django

REPO = Path(__file__).resolve().parents[2]
REPEAT_LIMIT = 4


def _setup():
    sys.path.insert(0, str(REPO))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
    django.setup()


def _student():
    from management_system.models import User

    return (
        User.objects.filter(role__role="student", is_active=True)
        .order_by("pk")
        .first()
    )


def _scoped_ids(student):
    from management_system.models import CourseOffering, Enrollment

    enrollment = (
        Enrollment.objects.filter(student=student)
        .select_related("academic_year_level", "academic_year_level__academic_year")
        .order_by("-academic_year_level__academic_year__starts_on")
        .first()
    )
    level = enrollment.academic_year_level.level if enrollment else None
    offering = (
        CourseOffering.objects.filter(
            academic_year_level__academic_year__is_active=True,
            academic_year_level__level=level,
        )
        .select_related("course")
        .order_by("pk")
        .first()
    )
    if offering is None:
        offering = (
            CourseOffering.objects.select_related("course").order_by("pk").first()
        )
    return student, offering


def _queries(student, offering):
    from django.db.models import Count, Q

    from management_system.models import (
        CourseOffering,
        Enrollment,
        LectureProgress,
        Lesson,
        PublicationStatus,
        Quiz,
    )

    level = offering.academic_year_level.level
    return [
        (
            "enrollment_scope",
            Enrollment.objects.filter(student=student).select_related(
                "academic_year_level__academic_year",
                "academic_year_level__level",
            ),
        ),
        (
            "student_course_list",
            CourseOffering.objects.filter(
                academic_year_level__academic_year__is_active=True,
                academic_year_level__level=level,
            ).select_related("course", "academic_year_level__level"),
        ),
        (
            "lesson_workspace",
            Lesson.objects.filter(
                course_offering=offering,
                status=PublicationStatus.PUBLISHED,
            ).order_by("created_date", "pk"),
        ),
        (
            "quiz_dashboard_count",
            Quiz.objects.filter(course_offering=offering).annotate(
                question_total=Count(
                    "questions",
                    filter=Q(questions__removed_at__isnull=True),
                )
            ),
        ),
        (
            "progress_heartbeat_facts",
            LectureProgress.objects.filter(
                student=student,
                lesson__course_offering=offering,
            ),
        ),
        (
            "online_attendance_batch",
            LectureProgress.objects.filter(
                student__study_mode="online",
                lesson__course_offering__academic_year_level__academic_year__is_active=True,
            )
            .values("student_id", "lesson_id")
            .annotate(parts=Count("part_id"))
            .filter(parts__gte=1),
        ),
    ]


def _summary(plan_text):
    plan = json.loads(plan_text)
    entry = plan[0] if isinstance(plan, list) and plan else {}
    root = entry.get("Plan", {})
    return {
        "execution_ms": entry.get("Execution Time"),
        "planning_ms": entry.get("Planning Time"),
        "total_cost": root.get("Total Cost"),
        "actual_rows": root.get("Actual Rows"),
        "shared_hit_blocks": root.get("Shared Hit Blocks"),
        "shared_read_blocks": root.get("Shared Read Blocks"),
        "plan": entry,
    }


def _normalize(sql):
    sql = re.sub(r"'[^']*'", "'?'", sql)
    return re.sub(r"\b\d+\b", "?", sql)


def _page_counts(student, offering):
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext

    from management_system.models import Lesson, Quiz

    lesson = (
        Lesson.objects.filter(course_offering=offering).order_by("pk").first()
    )
    quiz = Quiz.objects.filter(course_offering=offering).order_by("pk").first()
    client = Client()
    client.force_login(student)

    pages = [
        ("courses", "/en/courses/"),
        ("course", "/en/offerings/%s/" % offering.pk),
    ]
    if lesson is not None:
        pages.append(
            ("lesson", "/en/offerings/%s/lesson/%s/" % (offering.pk, lesson.pk))
        )
    if quiz is not None:
        pages.append(("quiz", "/en/offerings/%s/quiz/%s/" % (offering.pk, quiz.pk)))

    results = {}
    for label, path in pages:
        with CaptureQueriesContext(connection) as captured:
            response = client.get(path)
        normalized = {}
        for item in captured.captured_queries:
            key = _normalize(item["sql"])
            normalized[key] = normalized.get(key, 0) + 1
        repeated = {key: count for key, count in normalized.items() if count >= REPEAT_LIMIT}
        results[label] = {
            "path": path,
            "status": response.status_code,
            "statements": len(captured.captured_queries),
            "repeated": repeated,
        }
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="Print complete JSON plans.")
    parser.add_argument("--json", action="store_true", help="Print one JSON document.")
    parser.add_argument(
        "--counts",
        action="store_true",
        help="Render the student pages once and flag repeated SQL.",
    )
    args = parser.parse_args()

    _setup()
    from django.db import connection

    name = str(connection.settings_dict.get("NAME") or "")
    if not name.startswith("lms_load_"):
        raise SystemExit(
            "Refusing EXPLAIN on %r; run against a seeded lms_load_* database." % name
        )

    student, offering = _scoped_ids(_student())
    if student is None or offering is None:
        raise SystemExit("No seeded student/offering was found in %s." % name)

    report = {
        "database": name,
        "student_id": student.pk,
        "offering_id": offering.pk,
        "paths": {},
    }
    for label, queryset in _queries(student, offering):
        summary = _summary(queryset.explain(analyze=True, buffers=True, format="json"))
        report["paths"][label] = summary
        if not args.json:
            print(
                "%-28s %8s ms  cost=%-10s rows=%-8s hit=%-8s read=%s"
                % (
                    label,
                    summary["execution_ms"],
                    summary["total_cost"],
                    summary["actual_rows"],
                    summary["shared_hit_blocks"],
                    summary["shared_read_blocks"],
                )
            )
            if args.full:
                print(json.dumps(summary["plan"], indent=2, sort_keys=True))

    failed = False
    if args.counts:
        report["pages"] = _page_counts(student, offering)
        if not args.json:
            print("page query counts (repeat rule: >=%d)" % REPEAT_LIMIT)
        for label, page in report["pages"].items():
            if page["repeated"]:
                failed = True
            if not args.json:
                print(
                    "%-10s %3d statements  status=%s  repeated=%d"
                    % (
                        label,
                        page["statements"],
                        page["status"],
                        len(page["repeated"]),
                    )
                )
                for sql, count in sorted(page["repeated"].items(), key=lambda item: -item[1]):
                    print("    %dx %s" % (count, sql[:160]))

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
