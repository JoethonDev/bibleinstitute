"""Redis cache backend that degrades instead of raising when Redis is down.

Django's built-in ``RedisCache`` propagates connection errors, so a Redis
outage turns any page that touches the cache into a 500. This backend returns a
cache miss (or a no-op) on a Redis error. Callers that require a value to exist
- one-use passkey challenges, signed media URLs - still fail closed because a
missing entry is their refusal condition.
"""

from __future__ import annotations

import time

from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.core.cache.backends.redis import RedisCache
from django.core.cache import cache
from redis.exceptions import RedisError


class SafeRedisCache(RedisCache):
    def ping(self) -> bool:
        """One real round-trip; bypasses the degrading wrappers on purpose."""
        try:
            self._cache.get_client().ping()
            return True
        except Exception:
            return False

    def get(self, key, default=None, version=None):
        try:
            return super().get(key, default=default, version=version)
        except RedisError:
            return default

    def set(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        try:
            return super().set(key, value, timeout=timeout, version=version)
        except RedisError:
            return False

    def add(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        try:
            return super().add(key, value, timeout=timeout, version=version)
        except RedisError:
            return False

    def touch(self, key, timeout=DEFAULT_TIMEOUT, version=None):
        try:
            return super().touch(key, timeout=timeout, version=version)
        except RedisError:
            return False

    def delete(self, key, version=None):
        try:
            return super().delete(key, version=version)
        except RedisError:
            return False

    def get_many(self, keys, version=None):
        try:
            return super().get_many(keys, version=version)
        except RedisError:
            return {}

    def set_many(self, data, timeout=DEFAULT_TIMEOUT, version=None):
        try:
            return super().set_many(data, timeout=timeout, version=version)
        except RedisError:
            return []

    def delete_many(self, keys, version=None):
        try:
            return super().delete_many(keys, version=version)
        except RedisError:
            return False

    def has_key(self, key, version=None):
        try:
            return super().has_key(key, version=version)
        except RedisError:
            return False

    def incr(self, key, delta=1, version=None):
        try:
            return super().incr(key, delta=delta, version=version)
        except RedisError:
            return None

    def decr(self, key, delta=1, version=None):
        try:
            return super().decr(key, delta=delta, version=version)
        except RedisError:
            return None

    def clear(self):
        try:
            return super().clear()
        except RedisError:
            return False

    def close(self, **kwargs):
        try:
            return super().close(**kwargs)
        except RedisError:
            return None


_AVAILABILITY_CHECK_SECONDS = 2.0
_availability_checked_at = 0.0
_availability_value = False


def cache_available() -> bool:
    """Return False when the cache backend cannot be reached.

    Authentication limiters must use this and fail closed: a swallowed cache
    read looks like a zero counter, which would remove the limit entirely
    during a Redis outage.
    """
    global _availability_checked_at, _availability_value
    now = time.monotonic()
    if now - _availability_checked_at < _AVAILABILITY_CHECK_SECONDS:
        return _availability_value
    try:
        available = bool(cache.ping())
    except Exception:
        available = False
    _availability_checked_at = now
    _availability_value = available
    return available
