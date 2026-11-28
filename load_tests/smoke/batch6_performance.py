"""Batch 6 smoke: performance query shapes, indexes and durable matrix export."""
import os
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.db import connection

from management_system import progress_activity
from management_system.grade_matrix import grades_matrix_export_conflict_key

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


repo = Path(__file__).resolve().parents[2]


def source(path):
    return (repo / path).read_text(encoding="utf-8")


views = source("management_system/views.py")
monitor = source("management_system/job_monitor_views.py")
telegram = source("management_system/telegram_views.py")
progress = source("management_system/progress_activity.py")
matrix = source("management_system/grade_matrix.py")
tasks = source("management_system/admin_operation_tasks.py")
attendance = source("management_system/attendance_matrix.py")
attendance_template = source("management_system/templates/partials/attendance_management_content.html")
course_template = source("management_system/templates/course_view.html")
matrix_template = source("management_system/templates/partials/grade_matrix_content.html")

with connection.cursor() as cursor:
    cursor.execute(
        "SELECT indexname FROM pg_indexes WHERE indexname IN "
        "('submission_ungraded_idx','tg_conversation_last_msg_idx',"
        "'tg_message_text_trgm_idx')"
    )
    indexes = {row[0] for row in cursor.fetchall()}

check(
    "PERF-04/06/12 the partial, conversation and trigram indexes exist",
    indexes
    == {
        "submission_ungraded_idx",
        "tg_conversation_last_msg_idx",
        "tg_message_text_trgm_idx",
    },
    indexes,
)
check(
    "PERF-02 the quiz dashboard counts through two subqueries",
    "submissions_count=Coalesce(" in views
    and 'Count("grade", distinct=True)' not in views,
)
check(
    "PERF-11 the levels dashboard counts through subqueries",
    "year_count=Coalesce(" in views
    and 'Count("year_links__academic_year"' not in views,
)
check(
    "PERF-03 the grouped history page is cached for a minute",
    "notification-history-page:v1:" in monitor
    and "cache.set(cache_key, rows, 60)" in monitor,
)
check(
    "PERF-05 attendance defaults to 90 days and caps at 60 columns",
    "DEFAULT_WINDOW_DAYS = 90" in attendance
    and "MAX_MATRIX_COLUMNS = 60" in attendance
    and "meetings = meetings[-MAX_MATRIX_COLUMNS:]" in views
    and "meetings_capped" in attendance_template,
)
check(
    "PERF-06 the inbox orders by the indexed column without a message aggregate",
    'F("last_message_at").desc(nulls_last=True), "-pk"' in telegram
    and "message_counts = dict(" not in telegram
    and "\n        message_count=Count(" not in telegram
    and "conversation.last_message_at|date" in source(
        "management_system/templates/partials/telegram_conversation_items.html"
    ),
)
check(
    "PERF-07 background jobs defaults to a bounded date window",
    'params["since"] = (timezone.localdate() - timedelta(days=90)).isoformat()' in monitor
    and 'if "since" not in params and "until" not in params:' in monitor,
)
check(
    "PERF-05 the matrix keeps the newest meetings and a future year window",
    "meetings[-MAX_MATRIX_COLUMNS:]" in views
    and "if today < selected_year.starts_on:" in views,
)
check(
    "PERF-13 the section header keeps the full course count",
    "section_totals = dict(" in views and "{{ section.total }}" in course_template,
)
check(
    "PERF-03 the cached page key uses the clamped page",
    'str(groups_page.number)' in monitor,
)
check(
    "PERF-09 the export reports the rows it actually writes",
    "total = students.count()" in matrix,
)
check(
    "PERF-08 the report caches the part denominator and pairs in Python",
    "_online_attendance_required_parts" in progress
    and "lesson_id__in=required_parts.keys()" in progress
    and "required_progress |=" not in progress
    and "cache.set(" in progress,
)
lessons, parts = progress_activity._online_attendance_required_parts(
    [], date(2026, 1, 1), date(2026, 2, 1)
)
check(
    "PERF-08 the denominator helper runs and caches",
    lessons == {} and parts == {},
    (lessons, parts),
)
check(
    "PERF-09 the grades matrix export is a durable job",
    "GRADES_MATRIX_EXPORT" in matrix
    and "finalize_admin_operation_export" in matrix
    and "execute_grades_matrix_export" in tasks
    and "Start the grades export from the matrix page." in views
    and "enqueue_grades_matrix_export(" in views,
)
conflict_a = grades_matrix_export_conflict_key(SimpleNamespace(pk=7), 3, "  Name ")
conflict_b = grades_matrix_export_conflict_key(SimpleNamespace(pk=7), 3, "name")
check(
    "PERF-09 the matrix conflict key normalizes the search",
    conflict_a == conflict_b and conflict_a.startswith("grades-matrix:7:"),
    conflict_a,
)
check(
    "PERF-09 the matrix page submits the export and shows its artifact",
    "{% url 'export-grades-matrix-xlsx' %}" in matrix_template
    and "grade_export_status_url" in matrix_template,
)
check(
    "PERF-10 payment counts are cached for a minute",
    "payment-matrix-counts:v2:" in views and "cache.set(cache_key, payment_counts, 60)" in views,
)
check(
    "PERF-13 legacy courses paginate 20 offerings",
    "Paginator(offerings_queryset, 20)" in views
    and "page_obj" in views[views.index("def view_courses"):views.index("def view_courses") + 6000]
    and "page_obj.has_other_pages" in course_template,
)
check(
    "PERF-14 the redelivery attempt list is capped and documented",
    'redelivery_job=parent_job), 12)' in monitor and "shortcut:" in monitor,
)
check(
    "PERF-12 message text search uses the normalized trigram lookup",
    "__messages__text__normalized_contains=search" in telegram,
)

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)
