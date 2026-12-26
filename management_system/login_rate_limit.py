"""Web login throttling with a database fallback when Redis is unavailable.

Redis is the hot path. A cache outage must not block every login; the small
``LoginRateWindow`` table carries the same fixed-window counters. The existing
account lockout (five failed passwords) remains the security control for a
targeted account.
"""

from __future__ import annotations

import hashlib
import time
from datetime import timedelta

from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

from .cache import cache_available
from .models import LoginRateWindow

IP_LIMIT = 120
USERNAME_LIMIT = 10
WINDOW_SECONDS = 60
CACHE_PREFIX = "login-rate:v1:"
_PRUNE_SECONDS = 60
_last_prune = 0.0


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _cache_key(scope: str, value: str) -> str:
    return "%s%s:%s" % (CACHE_PREFIX, scope, _digest(value))


def _normalized_username(value: str) -> tuple[str, str] | None:
    account = (value or "").strip().lower()[:150]
    if not account:
        return None
    return account, _digest(account)


def _cache_limited(scope: str, value: str, limit: int):
    key = _cache_key(scope, value)
    if cache.add(key, 1, timeout=WINDOW_SECONDS):
        count = 1
    else:
        try:
            count = cache.incr(key)
        except ValueError:
            count = None
        if count is None:
            return None
    return count > limit


def _db_limited(scope: str, value: str, limit: int) -> bool:
    global _last_prune
    now = timezone.now()
    window = now.replace(second=0, microsecond=0)
    digest = _digest(value)
    LoginRateWindow.objects.bulk_create(
        [
            LoginRateWindow(
                scope=scope,
                key=digest,
                window_start=window,
                count=0,
            )
        ],
        ignore_conflicts=True,
    )
    LoginRateWindow.objects.filter(
        scope=scope, key=digest, window_start=window
    ).update(count=F("count") + 1)
    count = (
        LoginRateWindow.objects.filter(
            scope=scope, key=digest, window_start=window
        )
        .values_list("count", flat=True)
        .first()
        or 0
    )
    # Pruning is housekeeping, not part of the decision: do it at most once a
    # minute per process instead of on every fallback request.
    monotonic_now = time.monotonic()
    if monotonic_now - _last_prune >= _PRUNE_SECONDS:
        _last_prune = monotonic_now
        LoginRateWindow.objects.filter(
            window_start__lt=now - timedelta(days=1)
        ).delete()
    return count > limit


def login_rate_limited(remote_addr: str, username: str) -> bool:
    address = (remote_addr or "").strip() or "unknown"
    account = (username or "").strip().lower()[:150]
    if cache_available():
        ip_result = _cache_limited("ip", address, IP_LIMIT)
        account_result = (
            _cache_limited("username", account, USERNAME_LIMIT) if account else False
        )
        if ip_result is not None and account_result is not None:
            return bool(ip_result or account_result)
        # Fall through to the database when Redis fails mid-request.
    if _db_limited("ip", address, IP_LIMIT):
        return True
    return bool(account and _db_limited("username", account, USERNAME_LIMIT))


def username_rate_limited(username: str) -> bool:
    """Return whether the username's current window is exhausted."""
    normalized = _normalized_username(username)
    if normalized is None:
        return False
    _account, digest = normalized
    if cache_available():
        try:
            return (cache.get(_cache_key("username", _account), 0) or 0) > USERNAME_LIMIT
        except Exception:
            pass
    window = timezone.now().replace(second=0, microsecond=0)
    return LoginRateWindow.objects.filter(
        scope=LoginRateWindow.Scope.USERNAME,
        key=digest,
        window_start=window,
        count__gt=USERNAME_LIMIT,
    ).exists()


def clear_username_rate_limit(username: str) -> None:
    """Clear cached and database throttling windows for one username."""
    normalized = _normalized_username(username)
    if normalized is None:
        return
    account, digest = normalized
    try:
        cache.delete(_cache_key("username", account))
    except Exception:
        pass
    LoginRateWindow.objects.filter(
        scope=LoginRateWindow.Scope.USERNAME,
        key=digest,
    ).delete()
