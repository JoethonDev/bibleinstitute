"""Canonical key helpers for downloadable gallery audio.

Upload validation lives with each owning flow (gallery magic bytes, APK
package structure, direct-upload limits); this module only derives and checks
the MP3 sibling key under the canonical "Downloadable Files" folder.
"""
import posixpath

from django.utils.translation import gettext as _


DOWNLOADABLE_AUDIO_FOLDER = "Downloadable Files"


def downloadable_audio_key(manifest_key: str) -> str | None:
    """Return the canonical MP3 sibling key for an HLS audio manifest."""
    if not isinstance(manifest_key, str) or not manifest_key.lower().endswith(".m3u8"):
        return None
    folder = posixpath.dirname(manifest_key)
    basename = posixpath.basename(manifest_key)[:-5]
    if not basename or any(part in {"", ".", ".."} for part in manifest_key.split("/")):
        return None
    if basename.casefold().endswith("_audio"):
        basename = basename[:-6]
    if not basename:
        return None
    return posixpath.join(folder, DOWNLOADABLE_AUDIO_FOLDER, f"{basename}.mp3")


def validate_downloadable_audio_key(key: str) -> tuple[bool, list[str]]:
    """Validate an MP3 key in the canonical Downloadable Files folder."""
    errors: list[str] = []
    if not isinstance(key, str) or not key:
        return False, [_('Downloadable audio key cannot be empty.')]
    if len(key) > 1024 or key.startswith("/") or "\\" in key or "?" in key or "#" in key:
        return False, [_('Downloadable audio key is invalid.')]
    parts = key.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        return False, [_('Downloadable audio key is invalid.')]
    if len(parts) < 2 or parts[-2] != DOWNLOADABLE_AUDIO_FOLDER or not parts[-1].lower().endswith(".mp3"):
        errors.append(_('Downloadable audio must be an MP3 inside "Downloadable Files".'))
    return not errors, errors
