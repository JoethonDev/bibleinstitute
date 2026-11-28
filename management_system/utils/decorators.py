"""
Custom decorators for permission checking and access control.
Extends Django's @login_required with permission checking.
"""
from functools import wraps
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.urls import reverse_lazy
from logging import getLogger

logger = getLogger(__name__)


def is_admin(user) -> bool:
    """One active-admin predicate for web gates and durable job executors."""
    if not user:
        return False
    if not getattr(user, "is_authenticated", True):
        return False
    if not getattr(user, "is_active", True):
        return False
    return bool(user.role and user.role.role == "admin")


def has_active_role(user, roles) -> bool:
    if not user:
        return False
    if not getattr(user, "is_authenticated", True):
        return False
    if not getattr(user, "is_active", True):
        return False
    return bool(user.role and user.role.role in roles)


def is_superuser(user) -> bool:
    """The Part 1 Super Admin: active, authenticated Django superuser."""
    if not has_active_role(user, ("admin",)):
        return False
    return bool(getattr(user, "is_superuser", False))


# --- Part 1 capability map -------------------------------------------------
# One place for every area and its enforced read/write level. Views, forms,
# navigation, APIs and durable jobs must call these functions, never compare
# a role string.


def can_view_today(user) -> bool:
    return has_active_role(user, ("admin", "staff"))


def can_view_students(user) -> bool:
    return has_active_role(user, ("admin", "staff"))


def can_manage_users(user) -> bool:
    """Users, roles and account security stay Admin-only."""
    return is_admin(user)


def can_manage_applications(user) -> bool:
    """Applications: Admin and Staff read/write."""
    return has_active_role(user, ("admin", "staff"))


def can_view_academic_setup(user) -> bool:
    """Academic setup: Admin writes; Staff and Moderator read."""
    return has_active_role(user, ("admin", "staff", "moderator"))


def can_manage_academic_setup(user) -> bool:
    return is_admin(user)


def can_view_content(user) -> bool:
    """Courses and lessons lists: Admin/Staff write, Moderator reads."""
    return has_active_role(user, ("admin", "staff", "moderator"))


def can_manage_content(user) -> bool:
    """Courses, lessons, quizzes and content tools: Admin and Staff."""
    return has_active_role(user, ("admin", "staff"))


def can_delete_content(user) -> bool:
    return is_admin(user)


def can_grade(user) -> bool:
    """Submissions and grading stay Admin-only in the Part 1 matrix."""
    return is_admin(user)


def can_scan_attendance(user) -> bool:
    return has_active_role(user, ("admin", "staff", "moderator"))


def can_correct_attendance(user) -> bool:
    """Attendance write: Admin and Staff; Moderator scans only."""
    return has_active_role(user, ("admin", "staff"))


def can_view_calendar(user) -> bool:
    """Calendar: Admin/Staff write, Moderator reads."""
    return has_active_role(user, ("admin", "staff", "moderator"))


def can_manage_calendar(user) -> bool:
    return has_active_role(user, ("admin", "staff"))


def can_view_reports(user) -> bool:
    """Reports, exports and promotion stay Admin-only."""
    return is_admin(user)


def can_manage_media(user) -> bool:
    """Media/R2 is Super Admin only; Admin lost it in the Part 1 matrix."""
    return is_superuser(user)


def can_manage_announcements(user) -> bool:
    """Announcements, banners and Telegram: Admin and Staff."""
    return has_active_role(user, ("admin", "staff"))


def can_view_jobs(user) -> bool:
    return is_superuser(user)


def can_manage_releases(user) -> bool:
    return is_superuser(user)







def is_api_path(path: str) -> bool:
    """Return True for the unprefixed and language-prefixed JSON API paths."""
    return path.startswith("/api/") or "/api/" in path


def api_login_required(view_func):
    """Login gate that answers JSON API paths with a 401 instead of a redirect."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if request.user.is_authenticated:
            return view_func(request, *args, **kwargs)
        if is_api_path(request.path_info):
            return JsonResponse(
                {
                    "error": {
                        "code": "authentication_required",
                        "message": _("Authentication required."),
                    }
                },
                status=401,
            )
        return redirect_to_login(request.get_full_path(), reverse_lazy("user_login"))
    return wrapper


def capability_required(cap_check):
    def decorator(view_func):
        @wraps(view_func)
        @api_login_required
        def wrapper(request, *args, **kwargs):
            if not cap_check(request.user):
                logger.warning(f"User {request.user} denied by {cap_check.__name__}")
                raise PermissionDenied
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorator


def ajax_login_required(view_func):
    """
    Decorator for AJAX views that require authentication.
    Returns JSON response instead of redirect.
    
    Usage:
        @ajax_login_required
        def ajax_view(request):
            # AJAX logic...
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({
                'error': _('Authentication required'),
                'redirect': str(reverse_lazy('user_login'))
            }, status=401)
        
        return view_func(request, *args, **kwargs)
    
    return wrapper
