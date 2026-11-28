#!/usr/bin/env python3
"""Checks for canonical media keys and bounded HLS manifest reads."""

from __future__ import annotations

import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")

import django

django.setup()

from management_system.media_segment_keys import (
    MediaAccessError,
    normalize_segment_key,
    validate_media_storage_key,
)
from management_system.utils.hls_parser import MAX_HLS_MANIFEST_BYTES
from management_system.utils.storage_operations import download_from_bucket

CHECKS = []


def check(name, condition):
    ok = bool(condition)
    CHECKS.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name)


def rejected(function, value):
    try:
        function(value)
    except MediaAccessError:
        return True
    return False


class Body:
    def __init__(self, data):
        self.data = data
        self.reads = []
        self.closed = False

    def read(self, size=-1):
        self.reads.append(size)
        return self.data[:size] if size >= 0 else self.data

    def close(self):
        self.closed = True


class Client:
    def __init__(self, data, content_length=None):
        self.body = Body(data)
        self.content_length = len(data) if content_length is None else content_length

    def get_object(self, Bucket, Key):
        return {"Body": self.body, "ContentLength": self.content_length}


def main() -> int:
    if os.environ.get("MEDIA_KEY_BOUNDARY_SMOKE") != "1":
        print("Refusing to run: set MEDIA_KEY_BOUNDARY_SMOKE=1.")
        return 2

    check(
        "Relative segment key is accepted",
        normalize_segment_key("Course/Audio Segments/segment_1.ts") == "Course/Audio Segments/segment_1.ts",
    )
    check(
        "Leading slash segment key is rejected",
        rejected(normalize_segment_key, "/Course/Audio Segments/segment_1.ts"),
    )
    check(
        "Dot component segment key is rejected",
        rejected(normalize_segment_key, "Course/../Audio Segments/segment_1.ts"),
    )
    check(
        "Backslash segment key is rejected",
        rejected(normalize_segment_key, "Course\\Audio Segments/segment_1.ts"),
    )
    check(
        "Normal media key with spaces is accepted",
        validate_media_storage_key("Course/Lecture 1.mp4") == "Course/Lecture 1.mp4",
    )
    check(
        "Arabic media key is accepted",
        validate_media_storage_key("Course/المحاضرة 1.mp4") == "Course/المحاضرة 1.mp4",
    )
    for label, value in (
        ("absolute key", "/Course/x.mp4"),
        ("dot component", "Course/../x.mp4"),
        ("backslash", "Course\\x.mp4"),
        ("query marker", "Course/x.mp4?download=1"),
        ("fragment marker", "Course/x.mp4#part"),
        ("NUL", "Course/x\x00.mp4"),
        ("double slash", "Course//x.mp4"),
        ("URL", "https://example.com/x.mp4"),
    ):
        check(f"{label} media key is rejected", rejected(validate_media_storage_key, value))

    oversized = Client(b"x" * (MAX_HLS_MANIFEST_BYTES + 1), content_length=MAX_HLS_MANIFEST_BYTES + 1)
    result = download_from_bucket(oversized, "bucket", "manifest.m3u8", max_bytes=MAX_HLS_MANIFEST_BYTES)
    check(
        "Declared oversized manifest is refused before reading",
        result is None and oversized.body.reads == [],
    )
    chunked = Client(b"x" * (MAX_HLS_MANIFEST_BYTES + 1), content_length=1)
    result = download_from_bucket(chunked, "bucket", "manifest.m3u8", max_bytes=MAX_HLS_MANIFEST_BYTES)
    check(
        "Streamed oversized manifest is refused",
        result is None and chunked.body.reads == [MAX_HLS_MANIFEST_BYTES + 1],
    )
    normal = Client(b"#EXTM3U\n#EXTINF:6,\nseg1.ts\n")
    result = download_from_bucket(normal, "bucket", "manifest.m3u8", max_bytes=MAX_HLS_MANIFEST_BYTES)
    check(
        "Bounded manifest read returns the bytes",
        isinstance(result, io.BytesIO) and result.read() == b"#EXTM3U\n#EXTINF:6,\nseg1.ts\n",
    )

    failed = [name for name, ok in CHECKS if not ok]
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("Failed checks: " + ", ".join(failed))
        return 1
    print("ALL_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
