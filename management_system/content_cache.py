"""One content-cache vocabulary shared by readers, writers and the admin page.

Only shared content is cached: model metadata and derived content that is the
same for every student. Per-user access, progress, grades, quiz answers and
attempts are never stored here. Keys are versioned and namespaced so the admin
page can list/delete them without touching sessions, rate limits, media or
security entries.
"""

from __future__ import annotations

from django.core.cache import cache
from django.utils.translation import gettext_lazy as _

CACHE_PREFIX = "lms:content:v1:"
DEFAULT_TIMEOUT = 300

TOPICS = {
    "courses": _("Courses"),
    "offerings": _("Course offerings"),
    "lessons": _("Lessons"),
    "quizzes": _("Quizzes"),
    "years": _("Academic years"),
    "levels": _("Levels"),
    "meetings": _("Meetings"),
    "offering-lessons": _("Offering lesson parts"),
    "quiz-questions": _("Quiz questions"),
    "exam-questions": _("Exam questions"),
    "attendance-holiday": _("Attendance holidays"),
}
TOPIC_ORDER = tuple(TOPICS)


def key(topic: str, pk, version=0) -> str:
    if topic not in TOPICS:
        raise ValueError("Unknown content cache topic.")
    return "%s%s:%s:v%s" % (CACHE_PREFIX, topic, pk, int(version or 0))


def get(topic: str, pk, version=0, default=None):
    return cache.get(key(topic, pk, version), default)


def set(topic: str, pk, version, value, timeout=DEFAULT_TIMEOUT):
    cache.set(key(topic, pk, version), value, timeout=timeout)


def get_or_set(topic: str, pk, version, loader, timeout=DEFAULT_TIMEOUT):
    cache_key = key(topic, pk, version)
    value = cache.get(cache_key)
    if value is not None:
        return value
    value = loader()
    if value is not None:
        cache.set(cache_key, value, timeout=timeout)
    return value


def invalidate(topic: str, pk) -> None:
    """Delete every version of one content key. Writes are not hot paths."""
    if topic not in TOPICS:
        return
    client = _client()
    if client is None:
        return
    pattern = _raw_pattern("%s%s:%s:v*" % (CACHE_PREFIX, topic, pk))
    for raw in client.scan_iter(match=pattern, count=200):
        _delete_raw(client, raw)


def offering_lesson_parts(offering_ids, loader, timeout=DEFAULT_TIMEOUT):
    """Batch cache for the published/available lesson parts of offerings.

    The loader receives only the missing offering ids and returns
    ``{offering_id: [{lesson_id, parts}, ...]}``. Per-user progress is not
    stored here.
    """
    ids = list(dict.fromkeys(int(offering_id) for offering_id in offering_ids))
    if not ids:
        return {}
    keys = {offering_id: key("offering-lessons", offering_id, 0) for offering_id in ids}
    cached = cache.get_many(list(keys.values())) or {}
    result = {}
    missing = []
    for offering_id, cache_key in keys.items():
        value = cached.get(cache_key)
        if value is None:
            missing.append(offering_id)
        else:
            result[offering_id] = value
    if missing:
        loaded = loader(missing) or {}
        to_set = {}
        for offering_id in missing:
            value = loaded.get(offering_id, [])
            result[offering_id] = value
            to_set[keys[offering_id]] = value
        cache.set_many(to_set, timeout=timeout)
    return result


def is_content_key(raw_key: str) -> bool:
    return bool(raw_key) and CACHE_PREFIX in raw_key


def _raw_pattern(pattern: str) -> str:
    """Prefix a scan pattern exactly as the cache backend names its keys."""
    return cache.make_key(pattern)


def topic_from_key(raw_key: str) -> str:
    parts = raw_key.split(CACHE_PREFIX, 1)[-1].split(":")
    return parts[0] if parts and parts[0] in TOPICS else ""


def label_from_key(raw_key: str) -> str:
    parts = raw_key.split(CACHE_PREFIX, 1)[-1].split(":")
    if len(parts) < 3:
        return raw_key
    topic = parts[0]
    pk = parts[1]
    version = parts[2]
    topic_label = str(TOPICS.get(topic, topic))
    return "%s / %s / %s" % (topic_label, pk, version)


def list_keys(topic: str = "", cursor: int = 0, count: int = 100):
    """Return (next_cursor, entries) using SCAN, never KEYS.

    Entries are dicts: raw key, readable label, topic, TTL seconds. The admin
    page is the only caller that needs the raw key.
    """
    client = _client()
    if client is None:
        return 0, []
    pattern = _raw_pattern(CACHE_PREFIX + ((topic + ":") if topic in TOPICS else "") + "*")
    next_cursor, raw_keys = client.scan(cursor=cursor, match=pattern, count=count)
    raw_keys = list(raw_keys)[:count]
    entries = []
    if raw_keys:
        pipeline = client.pipeline()
        for raw in raw_keys:
            pipeline.ttl(raw)
        ttls = pipeline.execute()
        for raw, ttl in zip(raw_keys, ttls):
            text = _text(raw)
            if not is_content_key(text):
                continue
            entries.append(
                {
                    "raw": text,
                    "label": label_from_key(text),
                    "topic": topic_from_key(text),
                    "ttl": ttl,
                }
            )
    return int(next_cursor), entries


def delete_keys(raw_keys: list[str]) -> int:
    client = _client()
    if client is None:
        return 0
    allowed = [raw for raw in raw_keys if is_content_key(raw)]
    if not allowed:
        return 0
    deleted = 0
    for start in range(0, len(allowed), 200):
        deleted += _delete_raw(client, allowed[start:start + 200])
    return deleted


def clear_all() -> int:
    client = _client()
    if client is None:
        return 0
    deleted = 0
    batch = []
    for raw in client.scan_iter(match=_raw_pattern(CACHE_PREFIX + "*"), count=500):
        batch.append(raw)
        if len(batch) >= 500:
            deleted += _delete_raw(client, batch)
            batch = []
    if batch:
        deleted += _delete_raw(client, batch)
    return deleted


def _client():
    try:
        backend = getattr(cache, "_cache", None)
        if backend is None:
            return None
        return backend.get_client()
    except Exception:
        return None


def _delete_raw(client, keys) -> int:
    if isinstance(keys, (str, bytes)):
        keys = [keys]
    keys = [key for key in keys if is_content_key(_text(key))]
    if not keys:
        return 0
    return int(client.delete(*keys) or 0)


def _text(value) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
