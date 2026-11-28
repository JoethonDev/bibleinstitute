"""Shared validation for HLS segment storage keys."""

import posixpath

from django.utils.translation import gettext as _

from .storage_ownership import is_private_storage_key
from .utils.hls_parser import get_segment_number


class MediaAccessError(Exception):
    """Expected media rejection; adapters choose the HTTP status and body."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def validate_media_storage_key(value: str) -> str:
    """Canonicalize one media object key at the authorization boundary.

    Spaces and Arabic text are valid in stored keys; absolute paths, backslashes,
    NUL/control characters, query/fragment markers and dot components are not.
    """
    if not isinstance(value, str):
        raise MediaAccessError("invalid_media", _("Invalid media file."))
    if (
        not value
        or len(value) > 1024
        or value.startswith(("/", "\\"))
        or "\\" in value
        or "\x00" in value
        or "?" in value
        or "#" in value
        or any(ord(character) < 32 for character in value)
        or value.startswith(("http://", "https://"))
    ):
        raise MediaAccessError("invalid_media", _("Invalid media file."))
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise MediaAccessError("invalid_media", _("Invalid media file."))
    if posixpath.normpath(value) != value:
        raise MediaAccessError("invalid_media", _("Invalid media file."))
    return value


def normalize_segment_key(segment_key: str) -> str:
    """Validate and normalize one relative HLS segment storage key."""
    if not isinstance(segment_key, str) or segment_key.startswith("/"):
        raise MediaAccessError("forbidden", _("Invalid viewing session token."))
    cleaned = segment_key
    if (
        not cleaned
        or "\x00" in cleaned
        or "\\" in cleaned
        or "?" in cleaned
        or "#" in cleaned
        or cleaned.startswith(("http://", "https://"))
    ):
        raise MediaAccessError("forbidden", _("Invalid viewing session token."))
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise MediaAccessError("forbidden", _("Invalid viewing session token."))
    normalized = posixpath.normpath(cleaned)
    if (
        normalized != cleaned
        or not normalized.lower().endswith(".ts")
        or is_private_storage_key(normalized)
        or get_segment_number(normalized) is None
    ):
        raise MediaAccessError("forbidden", _("Invalid viewing session token."))
    return normalized
