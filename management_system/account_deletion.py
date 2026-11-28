"""Canonical account lifecycle: history is preserved, accounts are deactivated.

An account with academic history is never hard-deleted by the ordinary admin
flows. Deactivation keeps every grade, attendance, progress, payment and
conversation row readable, which is what the audit trail needs. The rare
"created wrongly" account can only be erased by a superuser through
``student_erase``, which first makes the operator download an archive.
"""

from __future__ import annotations

from django.apps import apps

#: Models that prove an account owns academic or operational history, with the
#: field that points at the account. Keep this list next to the delete rules so
#: a future model with a user foreign key is added in one place.
HISTORY_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("Enrollment", "student", "enrollments"),
    ("Grade", "user", "grades"),
    ("Submission", "user", "submissions"),
    ("AttendanceRecord", "student", "attendance"),
    ("LectureProgress", "student", "progress"),
    ("LectureProgressEvent", "student", "progress_events"),
    ("LectureWatchSession", "student", "watch_sessions"),
    ("ViewingSession", "student", "viewing_sessions"),
    ("QuizStudentOpening", "student", "quiz_openings"),
    ("QuizAnswerSnapshot", "user", "quiz_snapshots"),
    ("StudentNotification", "student", "notifications"),
    ("AcademicPayment", "student", "payments"),
    ("TelegramConversation", "user", "conversations"),
)
# Deliberately not history: login/session credentials, push devices, passkeys,
# mobile tokens and support banners. They are revoked or recomputed, not
# academic facts.


def account_history_counts(user_id: int) -> dict[str, int]:
    """Return how many history rows the account owns, by plain-language key."""
    counts: dict[str, int] = {}
    for model_name, field, label in HISTORY_SOURCES:
        model = apps.get_model("management_system", model_name)
        count = model.objects.filter(**{field: user_id}).count()
        if count:
            counts[label] = count
    return counts


def account_has_history(user_id: int) -> bool:
    return bool(account_history_counts(user_id))


def deactivate_account(user) -> bool:
    """Deactivate an account without touching its history."""
    if not user.is_active:
        return False
    user.is_active = False
    user.save(update_fields=["is_active"])
    # The same rule the edit form applies when an account becomes inactive.
    from .mobile_auth import revoke_user_mobile_access

    revoke_user_mobile_access(user)
    return True
