"""Attendance reconciliation and off-peak session cleanup tasks."""

import time
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .session_cleanup import cleanup_expired_viewing_sessions
from .utils.attendance import reconcile_missing_exits


@shared_task(name="management_system.attendance_tasks.reconcile_daily_attendance")
def reconcile_daily_attendance() -> int:
    """Record missing exits for today and yesterday.

    A late entrance after the 22:00 run, or a missed worker run, would otherwise
    never be paired. The operation is idempotent, so re-scanning yesterday is
    safe and bounded.
    """

    today = timezone.localdate()
    created_total = 0
    for target_date in (today - timedelta(days=1), today):
        created, _cursor = reconcile_missing_exits(target_date)
        created_total += created
    return created_total


@shared_task(
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=27,
    time_limit=30,
    max_retries=5,
    name="management_system.attendance_tasks.cleanup_viewing_sessions",
)
def cleanup_viewing_sessions(self, chain: int = 0) -> dict[str, object]:
    """Run one bounded cleanup slice on the dedicated admin queue."""
    result = cleanup_expired_viewing_sessions(
        dry_run=False,
        deadline=time.monotonic() + 25,
    )
    if result["lease_acquired"] and result["has_backlog"] and chain < 20:
        # Bound the self-rearming chain so a large backlog cannot occupy the
        # single admin slot indefinitely; the daily beat starts a new chain.
        try:
            self.apply_async(queue="admin", countdown=2, kwargs={"chain": chain + 1})
        except Exception as exc:
            raise self.retry(exc=exc, countdown=60)
    return result
