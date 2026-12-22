"""Isolated checks for the verified academic-media backup path."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from django.test import SimpleTestCase, override_settings

from management_system.live_processing import _backup_output_objects


class _MemoryR2:
    def __init__(self):
        self.objects = {"primary": {"lecture/part.ts": b"muxed-ts-fixture"}, "academic-backup": {}}

    def head_object(self, *, Bucket, Key):
        try:
            body = self.objects[Bucket][Key]
        except KeyError as exc:
            raise _MissingKey from exc
        return {
            "ContentLength": len(body),
            "ContentType": "application/json" if Key.endswith(".json") else "video/mp2t",
            "ETag": '"' + hashlib.md5(body).hexdigest() + '"',
        }

    def copy_object(self, *, Bucket, Key, CopySource, **_kwargs):
        self.objects[Bucket][Key] = self.objects[CopySource["Bucket"]][CopySource["Key"]]

    def put_object(self, *, Bucket, Key, Body, **_kwargs):
        self.objects[Bucket][Key] = Body.read()

    def get_object(self, *, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Bucket][Key])}


class _MissingKey(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class LiveAcademicBackupTests(SimpleTestCase):
    @override_settings(R2_BUCKET_NAME="primary", BACKUP_R2_BUCKET="database-backup")
    def test_backup_manifest_maps_and_hashes_every_object_and_retry_is_exact(self):
        client = _MemoryR2()
        source_keys = ["lecture/part.ts"]
        parent = SimpleNamespace(
            session_id=UUID("00000000-0000-0000-0000-000000000007"),
            revision=3,
            lesson_id=41,
            part_ids=["part-a"],
            r2_verified_receipt={
                "output_keys_sha256": hashlib.sha256("\n".join(source_keys).encode()).hexdigest(),
            },
        )
        with tempfile.TemporaryDirectory() as work_dir, override_settings(MEDIA_WORK_DIR=work_dir):
            with patch("management_system.live_processing.get_r2_client", return_value=client):
                first = _backup_output_objects(parent, source_keys, "academic-backup")
                second = _backup_output_objects(parent, source_keys, "academic-backup")

        self.assertEqual(first["output_objects_sha256"], second["output_objects_sha256"])
        self.assertEqual(first["output_keys_sha256"], parent.r2_verified_receipt["output_keys_sha256"])
        self.assertEqual(first["output_object_count"], 1)
        self.assertEqual(first["manifest_key"], second["manifest_key"])
        manifest_bytes = client.objects["academic-backup"][first["manifest_key"]]
        self.assertEqual(hashlib.sha256(manifest_bytes).hexdigest(), first["manifest_sha256"])
        manifest = json.loads(manifest_bytes)
        self.assertEqual(manifest["objects"][0]["source_key"], "lecture/part.ts")
        backup_key = manifest["objects"][0]["backup_key"]
        self.assertEqual(client.objects["academic-backup"][backup_key], b"muxed-ts-fixture")
        self.assertEqual(manifest["objects"][0]["sha256"], hashlib.sha256(b"muxed-ts-fixture").hexdigest())


if __name__ == "__main__":
    import unittest

    unittest.main()
