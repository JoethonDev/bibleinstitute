"""Focused offline regressions for the pinned V2 timing and A/V path."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest.mock import patch

from management_system.live_timing import deterministic_timing, timing_energy_refinement
from management_system.live_timing.media import (
    concatenate_muxed_sources,
    encode_muxed_interval,
    ffmpeg_interval_args,
    remux_muxed_sources,
)
from management_system.live_timing.source import RECORDER_SOURCE_COMMIT, UPSTREAM_SOURCE_BLOBS
from management_system.live_timing.voice_activity import VoiceInterval


def _write_activity_window(destination: Path, seconds: int = 420, first_loud_second: int = 0) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    sample_rate = 16_000
    loud = array("h", (
        int(12_000 * __import__("math").sin(2 * __import__("math").pi * 440 * index / sample_rate))
        for index in range(sample_rate)
    )).tobytes()
    silence = bytes(sample_rate * 2)
    with wave.open(str(destination), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        for second in range(seconds):
            wav_file.writeframes(loud if second >= first_loud_second else silence)


class LiveTimingCoreTests(unittest.TestCase):
    def test_recorder_source_pin_is_explicit(self):
        self.assertEqual(RECORDER_SOURCE_COMMIT, "7301e3406377618e2d1664c26c0da3807bf8f1a6")
        self.assertEqual(UPSTREAM_SOURCE_BLOBS["deterministic_timing.py"], "8e251f598eaa4f3609eff18627e94fd471191b90")
        self.assertEqual(deterministic_timing.DETERMINISTIC_TIMING_VERSION, "deterministic-timing-v2")

    def test_golden_pair_keeps_reviewed_break_boundaries(self):
        pair = [VoiceInterval(60.0, 2000.0), VoiceInterval(2600.0, 5000.0)]
        with (
            patch.object(deterministic_timing, "find_voice_intervals", return_value=pair),
            patch.object(
                timing_energy_refinement,
                "decode_window_to_wav",
                side_effect=lambda _ffmpeg, _source, _start, _end, destination: _write_activity_window(destination),
            ),
        ):
            result = deterministic_timing.analyze_audio(
                "ffmpeg", Path("synthetic.ts"), 6000.0, Path(tempfile.gettempdir()), "golden_pair",
            )
        self.assertEqual(result.structure, "PAIR")
        self.assertEqual(result.break_start.value_seconds, 2000.0)
        self.assertEqual(result.end.value_seconds, 5000.0)
        self.assertEqual(result.start.status, deterministic_timing.STATUS_VERIFIED)
        self.assertEqual(result.break_end.status, deterministic_timing.STATUS_VERIFIED)
        self.assertEqual(result.break_start.status, deterministic_timing.STATUS_REVIEW_REQUIRED)
        self.assertEqual(result.end.status, deterministic_timing.STATUS_REVIEW_REQUIRED)
        self.assertFalse(deterministic_timing.validate_deterministic_timing(result).auto_process)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/ffprobe required")
class LocalMuxedMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary_directory = tempfile.TemporaryDirectory(prefix="live-v2-media-test-")
        cls.root = Path(cls.temporary_directory.name)
        cls.source = cls.root / "source.ts"
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=12",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                "-t", "8", "-c:v", "libx264", "-preset", "ultrafast", "-g", "12",
                "-keyint_min", "12", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ac", "1", "-f", "mpegts", str(cls.source),
            ],
            capture_output=True,
            timeout=60,
            check=True,
        )
        cls.reset_sources = []
        for index, frequency in enumerate((440, 660), start=1):
            source = cls.root / f"generation-{index}.ts"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=12",
                    "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000",
                    "-t", "3", "-c:v", "libx264", "-preset", "ultrafast", "-g", "12",
                    "-keyint_min", "12", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ac", "1", "-f", "mpegts", str(source),
                ],
                capture_output=True,
                timeout=60,
                check=True,
            )
            cls.reset_sources.append(source)

    @classmethod
    def tearDownClass(cls):
        cls.temporary_directory.cleanup()

    def test_byte_concatenation_preserves_source_and_transport_container(self):
        content = self.source.read_bytes()
        split = (len(content) // 2 // 188) * 188
        first, second = self.root / "first.ts", self.root / "second.ts"
        first.write_bytes(content[:split])
        second.write_bytes(content[split:])
        joined = self.root / "joined.ts"
        size, digest = concatenate_muxed_sources([first, second], joined)
        self.assertEqual(size, len(content))
        self.assertEqual(digest, hashlib.sha256(content).hexdigest())
        self.assertEqual(joined.read_bytes(), content)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=format_name", "-of", "json", str(joined)],
            capture_output=True, timeout=15, check=True, text=True,
        )
        self.assertIn("mpegts", json.loads(probe.stdout)["format"]["format_name"])

    def test_audio_video_cut_applies_one_exact_interval(self):
        cut = self.root / "part.ts"
        encode_muxed_interval("ffmpeg", self.source, cut, 2000, 6000, timeout_seconds=60)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(cut)],
            capture_output=True, timeout=15, check=True, text=True,
        )
        result = json.loads(probe.stdout)
        self.assertIn("mpegts", result["format"]["format_name"])
        self.assertTrue(any(stream["codec_type"] == "video" for stream in result["streams"]))
        self.assertTrue(any(stream["codec_type"] == "audio" for stream in result["streams"]))
        self.assertLessEqual(abs(float(result["format"]["duration"]) - 4.0), 0.75)

    def test_generation_reset_remux_restores_manifest_timeline_and_aligned_cut(self):
        raw_joined = self.root / "reset-byte-concat.ts"
        concatenate_muxed_sources(self.reset_sources, raw_joined)
        raw_probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(raw_joined)],
            capture_output=True, timeout=15, check=True, text=True,
        )
        self.assertLess(float(json.loads(raw_probe.stdout)["format"]["duration"]), 4.0)

        normalized = self.root / "reset-normalized.ts"
        size, digest = remux_muxed_sources(
            [(self.reset_sources[0], 3000), (self.reset_sources[1], 3000)], normalized,
        )
        self.assertGreater(size, 188)
        self.assertEqual(digest, hashlib.sha256(normalized.read_bytes()).hexdigest())
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(normalized)],
            capture_output=True, timeout=15, check=True, text=True,
        )
        result = json.loads(probe.stdout)
        self.assertIn("mpegts", result["format"]["format_name"])
        self.assertLessEqual(abs(float(result["format"]["duration"]) - 6.0), 0.25)
        for stream_selector in ("v:0", "a:0"):
            packets = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", stream_selector, "-show_packets",
                 "-show_entries", "packet=dts_time", "-of", "json", str(normalized)],
                capture_output=True, timeout=15, check=True, text=True,
            )
            timestamps = [float(packet["dts_time"]) for packet in json.loads(packets.stdout)["packets"]]
            self.assertTrue(timestamps)
            self.assertEqual(timestamps, sorted(timestamps))

        decoded = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(normalized),
             "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
            capture_output=True, timeout=30,
        )
        self.assertEqual(decoded.returncode, 0, decoded.stderr.decode("utf-8", "replace"))
        cut = self.root / "reset-cut.ts"
        encode_muxed_interval("ffmpeg", normalized, cut, 2000, 4000, timeout_seconds=60)
        cut_probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(cut)],
            capture_output=True, timeout=15, check=True, text=True,
        )
        cut_result = json.loads(cut_probe.stdout)
        self.assertLessEqual(abs(float(cut_result["format"]["duration"]) - 2.0), 0.75)
        self.assertTrue(any(stream["codec_type"] == "video" for stream in cut_result["streams"]))
        self.assertTrue(any(stream["codec_type"] == "audio" for stream in cut_result["streams"]))

    def test_core_runs_on_real_muxed_fixture_and_holds_short_sample_for_review(self):
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(self.source)],
            capture_output=True, timeout=15, check=True, text=True,
        )
        duration = float(json.loads(probe.stdout)["format"]["duration"])
        result = deterministic_timing.analyze_audio(
            "ffmpeg", self.source, duration, self.root, "synthetic_muxed",
        )
        self.assertGreater(result.media_duration_seconds, 0)
        self.assertFalse(deterministic_timing.validate_deterministic_timing(result).auto_process)

    def test_interval_arguments_reject_invalid_ranges(self):
        self.assertEqual(ffmpeg_interval_args(2000, 6000), ["-ss", "2.000", "-t", "4.000"])
        with self.assertRaises(ValueError):
            ffmpeg_interval_args(6000, 2000)
        with self.assertRaises(ValueError):
            ffmpeg_interval_args(True, 2000)


if __name__ == "__main__":
    unittest.main()
