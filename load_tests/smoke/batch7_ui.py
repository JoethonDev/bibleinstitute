"""Batch 7 smoke: UI labels, RTL/i18n and accessibility contracts."""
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


display_quiz = source("management_system/templates/display_quiz.html")
student_quiz = source("management_system/templates/student_next/quiz.html")
table = source("management_system/templates/partials/table_and_pagination.html")
shell_js = source("management_system/static/js/admin_shell.js")
questions = source("management_system/templates/questions_rendering.html")
import_result = source("management_system/templates/partials/quiz_import_result.html")
overview = source("management_system/templates/partials/student_overview_content.html")
offline = source("management_system/static/pwa/offline-library.js")
lesson_editor = source("management_system/templates/partials/lesson_editor_content.html")
promotion = source("management_system/templates/partials/promotion_evaluation_content.html")
page_region = source("management_system/templates/partials/page_region.html")
admin_panel = source("management_system/templates/admin_panel.html")

check(
    "UI-01 a zero quiz duration renders the no-limit copy",
    "{% if quiz_duration_minutes %}" in display_quiz
    and "There is no time limit after starting." in display_quiz
    and student_quiz.count("{% if quiz.duration_minutes %}") == 2
    and "Your attempt ends when the quiz closes at" in student_quiz,
)
check(
    "UI-02 sortable headers are real buttons with aria-sort",
    table.count("aria-sort=") == 2
    and table.count('class="aw-th-sort"') == 2
    and 'role="button"' not in table
    and "th.sortable-column[role=\"button\"]" not in shell_js,
)
check(
    "UI-03 the drawer focus trap includes the close button",
    "var trapScope = drawer || drawerBody;" in shell_js
    and "trapScope.querySelectorAll(" in shell_js,
)
check(
    "UI-04 the import preview prefixes its question ids",
    "preview=True" in import_result
    and "{% with idp=preview|yesno:" in questions
    and 'id="{{ idp }}question-{{ counter }}-name"' in questions
    and 'id="{{ idp }}answer_{{ counter }}"' in questions,
)
check(
    "UI-05 the legacy matching select has an accessible name",
    'aria-label="{{ pair.left }} - {% translate \'Select match\' %}"' in questions,
)
check(
    "UI-06 matching review tables carry header cells",
    questions.count('class="visually-hidden">{% translate "Left item" %}') == 2
    and questions.count('class="visually-hidden">{% translate "Matched item" %}') == 2,
)
check(
    "UI-07 the column picker is a labelled group with a checkbox focus",
    'role="group" aria-label="{% translate \'Columns\' %}"' in table
    and 'role="menu"' not in table
    and "input[type=\"checkbox\"], button, a[href]" in shell_js
    and "if (trigger) trigger.focus();" in shell_js,
)
check(
    "UI-08 Student 360 uses the display label and the page language title",
    "get_notification_type_display" in overview
    and "request.LANGUAGE_CODE == 'ar'" in overview
    and "n.title_ar|default:n.title_en" in overview,
)
check(
    "UI-09 the 404 heading is translated",
    "msgid \"Page not found.\"" in source("locale/ar/LC_MESSAGES/django.po"),
)
check(
    "UI-10 offline save errors use the translated table",
    offline.count("saveFailed:") == 2
    and offline.count("saveDisabled:") == 2
    and "let message = T.saveFailed;" in offline
    and "T.saveDisabled" in offline,
)
check(
    "UI-11 the media-type select and scope field are named",
    "aria-label=\"{% translate 'Media type' %}\"" in lesson_editor
    and 'for="promotion-scope-display"' in promotion
    and 'id="promotion-scope-display"' in promotion,
)
check(
    "UI-12 page swaps move focus into the page region",
    'tabindex="-1"' in page_region
    and 'tabindex="-1"' in admin_panel
    and "region.focus({ preventScroll: true });" in shell_js
    and "sourceType !== 'input'" in shell_js
    and "sourceType !== 'change'" in shell_js,
)
check(
    "UI-01 the import preview uses the no-limit duration copy",
    "{% if import_summary.duration_minutes %}" in import_result,
)

with override("ar"):
    check(
        "UI the new Arabic labels resolve",
        all(
            gettext(label) != label
            for label in (
                "No time limit",
                "Page not found.",
                "Matched item",
                "Media type",
                "There is no time limit after starting. Your attempt ends when the exam closes at %(close)s.",
            )
        ),
    )

for name in (
    "display_quiz.html",
    "student_next/quiz.html",
    "partials/table_and_pagination.html",
    "partials/quiz_import_result.html",
    "questions_rendering.html",
    "partials/student_overview_content.html",
    "partials/lesson_editor_content.html",
    "partials/promotion_evaluation_content.html",
    "partials/page_region.html",
    "admin_panel.html",
):
    try:
        get_template(name)
        loaded = True
    except Exception as exc:
        loaded = False
        print("template error", name, exc)
    check(f"template compiles: {name}", loaded)

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)
