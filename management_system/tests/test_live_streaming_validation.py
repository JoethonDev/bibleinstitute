"""Focused live-media and heartbeat validation tests without database access."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import skipUnless
from uuid import uuid4

from django.test import SimpleTestCase

from management_system.live_playback import _heartbeat_credit_ms, _normalize_heartbeat
from management_system.live_streaming import (
    LiveLectureError,
    _normalize_fragment_metadata,
    _validate_fragment_transport_stream,
)


FFMPEG_AVAILABLE = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


@skipUnless(FFMPEG_AVAILABLE, "ffmpeg and ffprobe are required for synthetic MPEG-TS fixtures")
class LiveStreamingValidationTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.media_dir = Path(cls.temp_dir.name)
        cls.valid_ts = cls.media_dir / "valid.ts"
        # Keep the .ts suffix to reproduce a container that is mislabeled by
        # the uploader; container validation must inspect the media itself.
        cls.mp4_named_ts = cls.media_dir / "mp4-named-as-ts.ts"
        cls.wrong_fps_ts = cls.media_dir / "wrong-fps.ts"
        cls.stereo_ts = cls.media_dir / "stereo.ts"
        cls.non_keyframe_ts = cls.media_dir / "non-keyframe.ts"
        cls.subsecond_tail_ts = cls.media_dir / "subsecond-tail.ts"

        cls._make_media(cls.valid_ts, fps=12, channels=1, container="mpegts")
        cls._make_media(cls.mp4_named_ts, fps=12, channels=1, container="mp4")
        cls._make_media(cls.wrong_fps_ts, fps=25, channels=1, container="mpegts")
        cls._make_media(cls.stereo_ts, fps=12, channels=2, container="mpegts")
        cls._make_media(cls.subsecond_tail_ts, fps=12, channels=1, container="mpegts", duration_seconds="0.996")
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", str(cls.valid_ts), "-ss", "1", "-t", "5",
                "-c", "copy", "-copyinkf", "-f", "mpegts", "-y", str(cls.non_keyframe_ts),
            ],
            check=True,
            capture_output=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.temp_dir.cleanup()
        super().tearDownClass()

    @staticmethod
    def _make_media(path: Path, *, fps: int, channels: int, container: str, duration_seconds: str = "6") -> None:
        subprocess.run(
            [
                "ffmpeg", "-v", "error",
                "-f", "lavfi", "-i", f"testsrc=size=1280x720:rate={fps}",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", duration_seconds, "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "1024k",
                "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
                "-force_key_frames", "expr:gte(t,n_forced*2)",
                "-c:a", "aac", "-b:a", "128k", "-ac", str(channels),
                "-f", container, "-y", str(path),
            ],
            check=True,
            capture_output=True,
        )

    def _assert_media_rejected(self, path: Path, *, duration_ms: int = 6000) -> None:
        with self.assertRaises(LiveLectureError):
            _validate_fragment_transport_stream(
                path,
                {"duration_ms": duration_ms, "audio_origin": "m-track"},
            )

    def test_accepts_valid_mpegts_and_rejects_mp4_container(self):
        _validate_fragment_transport_stream(
            self.valid_ts,
            {"duration_ms": 6000, "audio_origin": "m-track"},
        )
        self._assert_media_rejected(self.mp4_named_ts)

    def test_accepts_real_996ms_mpegts_tail_without_rounding(self):
        body = self.subsecond_tail_ts.read_bytes()
        metadata = {
            "version": 1,
            "session_id": str(uuid4()),
            "sequence": 1,
            "generation": 2,
            "start_ms": 6000,
            "end_ms": 6996,
            "duration_ms": 996,
            "size_bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "video_origin": "camera",
            "audio_origin": "m-track",
            "discontinuity": False,
        }
        normalized = _normalize_fragment_metadata(metadata["session_id"], 1, metadata, len(body))
        self.assertEqual(normalized["end_ms"] - normalized["start_ms"], 996)
        _validate_fragment_transport_stream(self.subsecond_tail_ts, normalized)

    def test_rejects_wrong_video_rate_and_audio_channel_count(self):
        self._assert_media_rejected(self.wrong_fps_ts)
        self._assert_media_rejected(self.stereo_ts)

    def test_rejects_non_keyframe_start(self):
        self._assert_media_rejected(self.non_keyframe_ts, duration_ms=5000)

    def test_rejects_arbitrary_bytes_and_truncated_transport_stream(self):
        arbitrary = self.media_dir / "arbitrary.ts"
        arbitrary.write_bytes(b"not an MPEG transport stream")
        self._assert_media_rejected(arbitrary)

        truncated = self.media_dir / "truncated.ts"
        truncated.write_bytes(self.valid_ts.read_bytes()[:-188])
        self._assert_media_rejected(truncated)

    def test_rejects_duration_metadata_mismatch(self):
        self._assert_media_rejected(self.valid_ts, duration_ms=9000)

    def test_normalizes_bounded_fragment_metadata(self):
        session_id = uuid4()
        body = b"fixture"
        metadata = {
            "version": 1,
            "session_id": str(session_id),
            "sequence": 7,
            "generation": 1,
            "start_ms": 6000,
            "end_ms": 12000,
            "duration_ms": 6000,
            "size_bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "video_origin": "camera",
            "audio_origin": "m-track",
            "discontinuity": False,
        }
        normalized = _normalize_fragment_metadata(session_id, 7, metadata, len(body))
        self.assertEqual(normalized["sha256"], metadata["sha256"])
        metadata["size_bytes"] += 1
        with self.assertRaises(LiveLectureError):
            _normalize_fragment_metadata(session_id, 7, metadata, len(body))

    def test_heartbeat_credit_is_capped_by_server_elapsed_time(self):
        payload = {
            "version": 1,
            "viewer_session_id": "viewer-session",
            "token": "t" * 32,
            "sequence": 1,
            "active_ms": 15_000,
            "watched_ranges_ms": [[0, 15_000]],
        }
        _viewer, _token, _sequence, active_ms, ranges, _digest = _normalize_heartbeat(payload)
        self.assertEqual(active_ms, 15_000)
        self.assertEqual(_heartbeat_credit_ms(active_ms, 4_000), 4_000)
        self.assertEqual(_heartbeat_credit_ms(active_ms, 60_000), 15_000)
        self.assertEqual(_heartbeat_credit_ms(active_ms, -1), 0)
        self.assertEqual(ranges, [[0, 15_000]])
