"""Celery entry point for browser Web Push delivery."""

from celery import shared_task
from django.core.cache import cache

from .web_push import dispatch_due_web_push as dispatch_due_web_push_records

WEB_PUSH_DISPATCH_LOCK = "web-push:dispatch-lock"


@shared_task(ignore_result=True)
def dispatch_due_web_push(limit: int = 1000) -> None:
    # One dispatcher at a time: beat fires every 15 s while a slow provider run
    # can take minutes, and overlapping runs would scan and claim the same rows.
    if not cache.add(WEB_PUSH_DISPATCH_LOCK, "1", timeout=1800):
        return
    try:
        dispatch_due_web_push_records(limit=limit)
    finally:
        cache.delete(WEB_PUSH_DISPATCH_LOCK)
