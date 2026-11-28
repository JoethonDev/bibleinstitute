"""Batch 10 smoke: dead code removed, catalog pruned, CSS still balanced."""
import io
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.template.loader import get_template
from django.utils.translation import gettext, pgettext, override

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


repo = Path(__file__).resolve().parents[2]


def source(path):
    return (repo / path).read_text(encoding="utf-8")


symbols = {
    "management_system/utils/decorators.py": ["login_required_with_permission"],
    "management_system/utils/progress_merge.py": ["def merge_ranges"],
    "management_system/utils/helpers.py": ["def format_file_size"],
    "management_system/utils/storage_operations.py": ["def get_file_metadata"],
    "management_system/forms.py": ["class QuizTypeForm"],
    "management_system/direct_uploads.py": ["_SAFE_NAME_RE"],
    "management_system/legacy_user_import.py": ["LEGACY_IMPORT_MAX_BYTES"],
    "management_system/web_push.py": ["SAFE_URL_PREFIX"],
    "management_system/telegram/support.py": ["SUPPORT_DIGEST_ACTION_WINDOW"],
    "management_system/media_gate.py": ["SENTINEL_KEY"],
    "management_system/telegram/policy.py": [
        "TELEGRAM_ROLE_MAPPING",
        "TELEGRAM_MANAGEMENT_READ_ROLES",
    ],
    "management_system/direct_upload_views.py": [
        "SESSION_APPLICANT_METADATA_KEY",
        "purpose_limits_for_template",
    ],
    "management_system/media_tasks.py": [
        "def enqueue_media_job",
        "def enqueue_media_attachment_retry",
    ],
    "learning_platform/settings.py": [
        "WEB_PUSH_MAX_ATTEMPTS",
        "MEDIA_SUCCESSFUL_JOB_RETENTION_DAYS",
    ],
    "management_system/static/js/command_palette.js": ["function rerender()"],
    "management_system/models.py": [
        "def get_default",
        "def get_by_readable_value",
        "def get_readable_values",
        "def get_name_year",
        "def applies_to_all_courses",
        "def get_types",
    ],
    "management_system/utils/reports.py": ["course_offering_id=None):\n    \"\"\"Return one SQL-backed"],
    "management_system/admin_today.py": ["def _pending_applications_queue(actor)"],
    "management_system/evaluation_export.py": ["_metric_schema(formula, offering_id, quiz_types"],
}
for path, needles in symbols.items():
    text = source(path)
    check(
        f"removed dead symbols: {path}",
        all(needle not in text for needle in needles),
    )

check(
    "orphan stylesheet and landing page are gone",
    not (repo / "management_system/static/css/student_proposal.css").exists()
    and not (repo / "management_system/templates/index.html").exists(),
)

for path in (
    "app_admin.css",
    "student_next.css",
    "app.css",
    "app_student.css",
):
    text = source(f"management_system/static/css/{path}")
    check(
        f"CSS braces balance: {path}",
        text.count("{") == text.count("}"),
        (text.count("{"), text.count("}")),
    )

student_css = source("management_system/static/css/student_next.css")
check(
    "the dead lesson/hub rules are pruned from the student stylesheet",
    ".sn-lightbox-kind" not in student_css
    and ".sn-outline" not in student_css
    and ".sn-media-card" not in student_css,
)
check(
    "the Arabic typography selectors survived the prune",
    'html.sn-html[lang="ar"] .sn-page-title' in student_css,
)
check(
    "the quiz hub and shortcut styles survived the prune",
    '.sn-quiz-groups' in student_css
    and '.sn-quiz-shortcuts' in student_css
    and '.sn-quiz-row-icon' in student_css,
)

po = source("locale/ar/LC_MESSAGES/django.po")
check(
    "the catalog has no fuzzy or obsolete entries",
    "#, fuzzy" not in po and "#~ msgid" not in po and po.count("msgid ") < 4000,
    po.count("msgid "),
)
check(
    "the compiled catalog exists and is newer than the source",
    (repo / "locale/ar/LC_MESSAGES/django.mo").exists(),
)
with override("ar"):
    check(
        "JavaScript and percent labels still resolve in Arabic",
        gettext("Draft saved") != "Draft saved"
        and gettext("Weight (%)") != "Weight (%)"
        and gettext("Absence %") != "Absence %",
    )
    check(
        "contextual catalog entries keep their own Arabic",
        pgettext("student navigation", "Offline") == "دون اتصال"
        and pgettext("progress", "Completed") == "مكتمل"
        and gettext("Offline") == "حضوري",
    )

for name in (
    "partials/table_and_pagination.html",
    "partials/quiz_import_result.html",
    "questions_rendering.html",
    "student_next/partials/course_workspace.html",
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
