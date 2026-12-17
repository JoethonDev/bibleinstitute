"""
General helper functions for views and data processing.
Provides reusable utilities for common operations.
"""
import json
import re
from django.conf import settings
from django.contrib import messages as django_messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.timezone import now
from urllib.parse import unquote, urlsplit
from management_system.models import (
    AcademicYear,
    MANAGEMENT_ROLES,
    Grade,
    QuizAnswerSnapshot,
    QuizStudentOpening,
)
from management_system.academic_access import user_can_write_offering_activity
from management_system.admin_tables import TABLE_VIEWS, create_selection_token
from .timezones import ensure_aware
from .quiz_access import quiz_attempt_status_from


def hx_target_id(request):
    """Return the target element id from the HTMX HX-Target header.

    HTMX 4 serializes the header as ``tag#id`` (with an URI-encoded id);
    older bare-id values are accepted as-is so the comparison stays a
    single canonical point for every HTMX partial branch."""
    target = request.headers.get("HX-Target", "")
    if not target:
        return ""
    if "#" in target:
        return unquote(target.rsplit("#", 1)[1])
    return target


def build_scan_url(request, token: str) -> str:
    """Build the canonical absolute URL encoded by every attendance QR code."""
    scan_path = reverse("scan-preview", args=[token])
    configured_domain = (getattr(settings, "DJANGO_SITE_DOMAIN", "") or "").strip().rstrip("/")
    if configured_domain:
        parsed = urlsplit(configured_domain)
        if (
            parsed.scheme in {"http", "https"}
            and parsed.netloc
            and not parsed.username
            and not parsed.password
            and not parsed.path.strip("/")
            and not parsed.query
            and not parsed.fragment
        ):
            return f"{configured_domain}{scan_path}"
    return request.build_absolute_uri(scan_path)


def parse_json_value(value, default=None):
    """
    Safely parse a JSON string while preserving plain text values.
    """
    if value in (None, ""):
        return default

    if isinstance(value, (dict, list)):
        return value

    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return value


def iter_lesson_links(raw):
    """Yield ``(raw_index, mapping)`` for a lesson ``links`` payload.

    Media routes index the raw JSON array, so display callers must keep the
    original position even when an earlier entry is not a mapping.
    """
    value = parse_json_value(raw, default=[])
    if not isinstance(value, list):
        return
    for index, item in enumerate(value):
        if isinstance(item, dict):
            yield index, item


def safe_download_filename(value, fallback: str = "download") -> str:
    """ASCII-safe filename segment for Content-Disposition headers and artifacts."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "")).strip("._")
    return (cleaned or fallback)[:120]


def parse_lesson_links(raw) -> list[dict]:
    """Return only the mapping entries of a lesson ``links`` payload.

    Display and read paths use this so an empty or malformed row renders as a
    lesson without parts; cleanup and reference-rewrite paths must keep their
    own fail-closed parsing, because silently reading a bad row as "no links"
    there could delete or rewrite media that is still referenced.
    """
    value = parse_json_value(raw, default=[])
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def is_quiz_in_user_window(quiz, user) -> bool:
    if user.role and user.role.role in MANAGEMENT_ROLES:
        return True

    return bool(
        user.is_active and user.application_status == "active"
        and quiz.course_offering_id
        and user_can_write_offering_activity(user, quiz.course_offering)
    )


def user_has_management_role(user) -> bool:
    return bool(user.role and user.role.role in MANAGEMENT_ROLES)


def get_student_quiz_status(quiz, user, current_time=None, *, opening=None, opening_loaded=False):
    """
    Return the student's current quiz mode using the same rule set everywhere.
    """
    current_time = ensure_aware(current_time or now())
    grade = Grade.objects.filter(user=user, quiz=quiz).first()
    if not opening_loaded and opening is None:
        opening = QuizStudentOpening.objects.filter(quiz=quiz, student=user).first()
    snapshot = QuizAnswerSnapshot.objects.filter(quiz=quiz, user=user).first()
    mode, grade = quiz_attempt_status_from(
        quiz,
        grade,
        opening,
        current_time,
        None if grade is not None else is_quiz_in_user_window(quiz, user),
        snapshot,
    )
    return mode, grade, snapshot


def get_student_quiz_status_map(quizzes, user, current_time=None) -> dict:
    """Return ``{quiz_id: (mode, grade)}`` for many quizzes.

    Replaces per-quiz Grade, QuizStudentOpening and attempt-snapshot queries
    with bounded offering-wide reads while applying the same mode rule.
    """
    quizzes = list(quizzes)
    if not quizzes:
        return {}

    quiz_ids = [quiz.pk for quiz in quizzes]
    current_time = ensure_aware(current_time or now())
    grades = {
        row.quiz_id: row for row in Grade.objects.filter(user=user, quiz_id__in=quiz_ids)
    }
    openings = {
        row.quiz_id: row
        for row in QuizStudentOpening.objects.filter(student=user, quiz_id__in=quiz_ids)
    }
    snapshots = {
        row.quiz_id: row
        for row in QuizAnswerSnapshot.objects.filter(user=user, quiz_id__in=quiz_ids)
    }
    can_write_by_offering: dict = {}
    statuses = {}
    for quiz in quizzes:
        offering_id = quiz.course_offering_id
        if offering_id not in can_write_by_offering:
            can_write_by_offering[offering_id] = bool(
                offering_id and is_quiz_in_user_window(quiz, user)
            )
        statuses[quiz.pk] = quiz_attempt_status_from(
            quiz,
            grades.get(quiz.pk),
            openings.get(quiz.pk),
            current_time,
            can_write_by_offering[offering_id],
            snapshots.get(quiz.pk),
        )
    return statuses


def pagination_query_string(request, exclude=("page",)):
    """
    Build the URL-encoded filter query preserved by canonical pagination links.
    The named page parameters are excluded so links can append their own page value.
    """
    params = request.GET.copy()
    for key in exclude:
        params.pop(key, None)
    return params.urlencode()


def apply_table_sorting(
    queryset,
    request,
    sort_fields,
    default_sort,
    default_order="asc",
    default_ordering=None,
):
    """Apply a whitelisted, deterministic ordering to an admin table queryset."""
    if not request.GET.get("sort") and default_ordering:
        return (
            queryset.order_by(*default_ordering),
            default_sort,
            "desc" if str(default_ordering[0]).startswith("-") else "asc",
        )

    if not sort_fields or default_sort not in sort_fields:
        return queryset, "", "asc"

    sort_key = request.GET.get("sort", "")
    requested_order = request.GET.get("order")
    if sort_key not in sort_fields:
        # Unknown keys fall back to the locked default list, including its
        # direction, so a hand-crafted ?sort= can never flip a date-DESC
        # list to oldest-first.
        sort_key = default_sort
        if requested_order == "desc":
            direction = "desc"
        elif requested_order == "asc":
            direction = "asc"
        elif default_ordering:
            direction = "desc" if str(default_ordering[0]).startswith("-") else "asc"
        else:
            direction = default_order
    else:
        direction = "desc" if requested_order == "desc" else "asc"
    fields = sort_fields[sort_key]
    if isinstance(fields, str):
        fields = (fields,)
    prefix = "-" if direction == "desc" else ""
    ordering = [f"{prefix}{field}" for field in fields]
    if "pk" not in fields and "-pk" not in fields:
        ordering.append("pk")
    return queryset.order_by(*ordering), sort_key, direction


def paginate_obj(request, obj, page_size=15):
    """
    Paginate a queryset or list of objects.
    
    Args:
        request: Django request object
        obj: Queryset or list to paginate
        page_size: Number of items per page (default: 15)
    
    Returns:
        Page object with serialized items
    """
    paginator = Paginator(obj, page_size)
    page_number = request.GET.get("page", 1)
    page = paginator.get_page(page_number)
    
    # Serialize items if they have the method
    if hasattr(page.object_list[0] if page.object_list else None, 'serialize_pagination'):
        page.object_list = [obj.serialize_pagination() for obj in page.object_list]
    
    return page


def render_dashboard(request, obj, view, context, parameters=None):
    """
    Render dashboard with pagination and filters.
    Handles both full page and HTMX partial rendering.

    Args:
        request: Django request object
        obj: Queryset or list of objects to display
        view: View name/identifier
        context: Additional context dictionary
        parameters: URL parameters for the dashboard

    Returns:
        Rendered template response
    """
    parameters = list(parameters or ())
    sort_fields = context.get("sort_fields", {})
    if sort_fields:
        obj, sort_key, sort_order = apply_table_sorting(
            obj,
            request,
            sort_fields,
            context.get("default_sort", next(iter(sort_fields), "")),
            default_order=context.get("default_order", "asc"),
            default_ordering=context.get("default_ordering"),
        )
        context["sort_key"] = sort_key
        context["sort_order"] = sort_order

    # Paginate objects
    page_obj = paginate_obj(request, obj, context.get("page_size", 15))

    # Sign the dashboard filter scope so the table can offer "select all
    # matching records" without trusting browser-supplied filters.
    table_scope = context.get("table_scope")
    if table_scope and view in TABLE_VIEWS:
        context["bulk_selection_token"] = create_selection_token(
            view=view,
            scope=table_scope,
            actor_id=request.user.pk,
        )

    
    # Prepare filters
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    context["pagination_query"] = pagination_params.urlencode()
    sort_params = request.GET.copy()
    sort_params.pop("page", None)
    sort_params.pop("sort", None)
    sort_params.pop("order", None)
    context["sort_query"] = sort_params.urlencode()
    
    render_context = {
        "page_obj": page_obj,
        "header": _(view.capitalize()),
        "view": view,
        "url": reverse(f"{view}-dashboard", args=parameters),
        "parameters": parameters,
        **context,
    }

    # Handle HTMX partial rendering
    if hx_target_id(request) == "table-container":
        return render(
            request,
            "partials/table_and_pagination.html",
            render_context,
        )

    # Page-level responses. Converted dashboards render their #content partial
    # through render_page(), which keeps the #page-region contract for HTMX page
    # navigation and the full shell for direct URLs. Dashboards that still own
    # their whole template keep the existing full-page response until their
    # phase converts them.
    content_template = context.get("content_template_name")
    if content_template is None and context.get("template_name", "dashboard.html") == "dashboard.html":
        content_template = "partials/dashboard_content.html"
    if content_template:
        return render_page(
            request,
            context.get("template_name", "dashboard.html"),
            content_template,
            render_context,
        )
    return render(request, context.get("template_name", "dashboard.html"), render_context)


def select_content_academic_year(request):
    """Resolve the requested management content year, defaulting to active."""
    active_year = (
        AcademicYear.objects.filter(is_active=True).order_by("ordering", "pk").first()
    )
    if active_year is None:
        raise ValidationError(_("No active academic year is configured."))
    requested_id = request.GET.get("academic_year")
    if not requested_id:
        selected_year = active_year
    elif not str(requested_id).isdigit():
        raise ValidationError(_("Invalid academic year."))
    else:
        selected_year = AcademicYear.objects.filter(pk=int(requested_id)).first()
        if selected_year is None:
            raise ValidationError(_("Invalid academic year."))

    academic_years = AcademicYear.objects.order_by("-is_active", "-ordering")
    return selected_year, academic_years


def unpack_quiz_form(form_dict):
    """
    Unpack quiz form data into questions and quiz data dictionaries.
    
    Args:
        form_dict: Form data dictionary (typically request.POST)
    
    Returns:
        Tuple of (questions dict, quiz_data dict)
    """
    questions = dict()
    quiz_data = dict()
    
    for key in form_dict.keys():
        values = form_dict.getlist(key)
        val = values if len(values) > 1 else values[0]

        # Handle nested question data
        if key.startswith("questions"):
            parts = re.findall(r"\[([^\]]*)\]", key)
            if len(parts) < 2:
                continue

            index = parts[0]
            key_value = parts[1]
            
            # Calculate total grade from individual question grades
            if key_value == "grade":
                quiz_data['total_grade'] = quiz_data.get("total_grade", 0) + int(val)
            
            # Handle multiple choices (getlist for multi-select)
            if key_value == "choices":
                val = form_dict.getlist(key)
            elif key_value == "config":
                val = parse_json_value(val, {})
            
            # Add to questions dictionary
            if index in questions:
                questions[index][key_value] = val
            else:
                questions[index] = {key_value: val}
        
        # Handle top-level quiz fields; a posted total is never trusted.
        else:
            if key == "total_grade":
                continue
            quiz_data[key] = val[-1] if isinstance(val, list) and len(val) == 1 else val

    if questions:
        total_grade = 0
        for question in questions.values():
            try:
                total_grade += int(question.get("grade", 0) or 0)
            except (TypeError, ValueError):
                continue
        quiz_data["total_grade"] = total_grade

    return questions, quiz_data




def generate_breadcrumb(items):
    """
    Generate breadcrumb navigation items.
    
    Args:
        items: List of tuples [(title, url), ...]
    
    Returns:
        List of dictionaries for template rendering
    """
    breadcrumb_items = []
    for title, url in items:
        breadcrumb_items.append({
            'title': title,
            'url': url
        })
    return breadcrumb_items


def is_htmx(request):
    """
    Check if request is an HTMX request.
    
    Args:
        request: Django request object
    
    Returns:
        Boolean indicating if request is HTMX
    """
    return request.headers.get('HX-Request') == 'true'


def append_message_toasts(request, response):
    """Append pending Django messages to an HTMX fragment as OOB toasts.

    Fragment responses cannot render the shell toast stack, so each pending
    message is appended exactly like the full-page include would render it.
    """
    storage = django_messages.get_messages(request)
    if not storage:
        return response
    toast_html = render_to_string("partials/toast_oob.html", request=request)
    if toast_html:
        encoding = response.charset or "utf-8"
        response.content += toast_html.encode(encoding)
    return response


def render_page(request, full_template, partial_template, context, status=200):
    """
    Render the content partial for HTMX requests, the full shell otherwise.
    The partial must render the page's root #content element so the client
    fragment swap is identical in both modes.

    HTMX page navigation swaps #display-page with the response's #page-region,
    so the partial is wrapped in partials/page_region.html together with the
    page breadcrumbs. HTMX partial responses cannot render the shell toast
    stack, so any pending Django messages are appended as an out-of-band swap
    of the shell's #toast-stack element. ``status`` lets validation failures
    keep their HTTP status in both render modes.
    """
    if is_htmx(request):
        wrapped_context = {
            **context,
            "page_region_partial": partial_template,
            # Page navigation targets #display-page; its response must also
            # carry the persistent rail/sidebar/mobile/crumb regions so the
            # capability-filtered active state follows the new route. Local
            # #content/table/drawer swaps stay single-region responses.
            "shell_nav_oob": hx_target_id(request) == "display-page",
        }
        return append_message_toasts(
            request,
            render(request, "partials/page_region.html", wrapped_context, status=status),
        )
    return render(request, full_template, context, status=status)
