"""Batch 9 smoke: page contracts (PAGE-01..11)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.template.loader import get_template
from django.utils.translation import gettext, override

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


repo = Path(__file__).resolve().parents[2]


def source(path):
    return (repo / path).read_text(encoding="utf-8")


views = source("management_system/views.py")
filter_bar = source("management_system/templates/partials/components/aw_filter_bar.html")
promotion = source("management_system/templates/partials/promotion_evaluation_content.html")
student_data = source("management_system/utils/student_data.py")
course_py = source("management_system/student_experience/course.py")
course_workspace = source("management_system/templates/student_next/partials/course_workspace.html")
legacy_calendar = source("management_system/templates/student_calendar.html")
new_calendar = source("management_system/templates/student_next/calendar.html")
app_release = source("management_system/portal_views.py")
app_release_fields = source("management_system/templates/partials/app_release_form_fields.html")

check(
    "PAGE-01 the filter search carries the active status tab",
    "{% if filter_tabs and request.GET.status %}" in filter_bar
    and 'name="status"' in filter_bar
    and 'class="filters-fields"' in filter_bar,
)
check(
    "PAGE-02 academic setup ignores non-numeric scope/year values",
    "selected_scope_id.isascii() and selected_scope_id.isdigit()" in views
    and "selected_year_id.isascii() and selected_year_id.isdigit()" in views
    and 'if target and target.isascii() and target.isdigit():' in views,
)
check(
    "PAGE-03 the promotion chip counts the normal full-year roster",
    "enrollment_type=Enrollment.Type.NORMAL" in views[
        views.index("scope_student_count = 0"):
        views.index("scope_student_count = 0") + 900
    ]
    and "course_offering__isnull=True" in views[
        views.index("scope_student_count = 0"):
        views.index("scope_student_count = 0") + 900
    ],
)
check(
    "PAGE-04 the Scanned KPI uses the meeting pairs and filters",
    "_meeting_record_queryset(meetings).filter(" in views
    and "scanned_records = scanned_records.filter(source=source)" in views
    and "scanned_records = scanned_records.filter(action=action)" in views,
)
check(
    "PAGE-05 Continue orders by the latest watch activity",
    "LectureWatchSession.objects.filter(" in student_data
    and 'order_by(F("last_activity").desc(nulls_last=True), "-id")' in student_data,
)
check(
    "PAGE-06 the course outline pages lessons and quizzes",
    "lesson_page: int = 1" in course_py
    and "quiz_page: int = 1" in course_py
    and "lesson_page_count" in course_workspace
    and "quiz_page_count" in course_workspace
    and "More lessons or quizzes are available on another page." in course_workspace,
)
lesson_nav = source("management_system/student_experience/lesson.py")
check(
    "PAGE-06 lesson neighbours come from the full outline, not the page",
    'course_navigation(' in lesson_nav
    and "created_date__lt=lesson.created_date" in lesson_nav
    and "created_date__gt=lesson.created_date" in lesson_nav
    and '"lesson_position": preceding_lessons + 1' in lesson_nav
    and 'course_context["quiz_total"]' in lesson_nav,
)
check(
    "PAGE-07 the legacy calendar uses a distinct enrollment scope parameter",
    'request.GET.get("enrollment_scope")' in views
    and 'name="enrollment_scope"' in legacy_calendar
    and 'name="month" value="{{ cur_year }}-{{ cur_month }}"' in legacy_calendar
    and '"cur_year": cur_year' in views
    and 'name="scope" class="sn-scope-select"' in new_calendar,
)
check(
    "PAGE-08 the new calendar falls back to the level display name",
    '"level": item.level.display_name' in student_data
    and 'scope.level.name_ar or scope.level.name_en or str(scope.level.ordering)' in student_data,
)
check(
    "PAGE-09 the calendar description no longer promises deadlines",
    "Meetings and holidays for your current academic scope." in new_calendar
    and "Meetings, deadlines and holidays" not in new_calendar,
)
check(
    "PAGE-10 failed admin forms keep the submitted values",
    'request.session["app_release_draft"]' in app_release
    and "release_draft.version_name" in app_release_fields
    and 'request.session["academic_year_create_draft"]' in views
    and 'request.session["academic_year_edit_draft"]' in views
    and 'request.session["attendance_policy_draft"]' in views,
)
check(
    "PAGE-10 a failed year form round-trips multi-select values once",
    "def _academic_year_draft_form_data(draft):" in views
    and "data.setlist(key, values if isinstance(values, list) else [values])" in views
    and "key: request.POST.getlist(key) for key in form.fields" in views
    and 'edit_draft = request.session.pop("academic_year_edit_draft", None)' in views
    and "requested_page = preceding_years // 10 + 1" in views,
    "session drafts carry every selected level",
)
check(
    "PAGE-11 the HTMX course filter keeps the management-view flag",
    'context["is_management_student_view"] = is_management_student_view(user)' in views,
)

for name in (
    "partials/components/aw_filter_bar.html",
    "partials/promotion_evaluation_content.html",
    "student_next/partials/course_workspace.html",
    "student_calendar.html",
    "student_next/calendar.html",
    "partials/app_release_form_fields.html",
    "partials/attendance_management_content.html",
):
    try:
        get_template(name)
        loaded = True
    except Exception as exc:
        loaded = False
        print("template error", name, exc)
    check(f"template compiles: {name}", loaded)

with override("ar"):
    check(
        "the new Batch 9 labels are translated",
        all(
            gettext(label) != label
            for label in (
                "Meetings and holidays for your current academic scope.",
                "Lesson pages",
                "Quiz pages",
                "More lessons or quizzes are available on another page.",
            )
        ),
    )

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)
