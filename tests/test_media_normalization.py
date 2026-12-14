"""Regression tests for the user-facing YouTube video delivery format."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import src.downloader as downloader

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe unavailable")
class MediaNormalizationTests(unittest.TestCase):
    def _make_source(self, folder: Path, *, extension: str = ".webm", codec: str = "libvpx-vp9") -> Path:
        source = folder / f"sample{extension}"
        command = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=44100",
            "-t", "5",
        ]
        if codec == "libvpx-vp9":
            command += ["-c:v", codec, "-deadline", "realtime", "-cpu-used", "8", "-b:v", "2500k", "-c:a", "libopus", "-b:a", "128k"]
        else:
            command += ["-c:v", "libx264", "-preset", "ultrafast", "-b:v", "500k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-f", "mp4"]
        command.append(str(source))
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return source

    def test_webm_vp9_opus_becomes_playable_h264_aac_mp4(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = self._make_source(folder)
            original_size = source.stat().st_size

            delivered = downloader._normalize_video_for_delivery(source, 720)

            self.assertEqual(delivered.suffix, ".mp4")
            self.assertTrue(delivered.is_file())
            self.assertFalse(source.exists(), "the unnormalized source must not be archived or returned")
            probe = downloader._probe_media(delivered)
            video = next(item for item in probe["streams"] if item.get("codec_type") == "video")
            audio = next(item for item in probe["streams"] if item.get("codec_type") == "audio")
            self.assertEqual(video.get("codec_name"), "h264")
            self.assertEqual(video.get("pix_fmt"), "yuv420p")
            self.assertEqual(audio.get("codec_name"), "aac")
            self.assertIn("mp4", (probe.get("format") or {}).get("format_name", ""))
            self.assertAlmostEqual(float(probe["format"]["duration"]), 5.0, delta=0.5)
            downloader._validate_media(delivered, "video")
            self.assertLess(delivered.stat().st_size, original_size)

    def test_mp4_container_with_wrong_extension_is_remuxed_to_mp4(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = self._make_source(folder, extension=".mkv", codec="libx264")
            original_probe = downloader._probe_media(source)
            self.assertIn("mp4", (original_probe.get("format") or {}).get("format_name", ""))

            delivered = downloader._normalize_video_for_delivery(source, 720)

            self.assertEqual(delivered.suffix, ".mp4")
            self.assertTrue(delivered.is_file())
            self.assertFalse(source.exists())
            probe = downloader._probe_media(delivered)
            self.assertIn("mp4", (probe.get("format") or {}).get("format_name", ""))
            self.assertEqual(next(s for s in probe["streams"] if s.get("codec_type") == "video").get("codec_name"), "h264")
            self.assertEqual(next(s for s in probe["streams"] if s.get("codec_type") == "audio").get("codec_name"), "aac")

    def test_corrupt_source_is_rejected_and_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "broken.webm"
            source.write_bytes(b"not-a-real-video" * 1000)
            with self.assertRaises(RuntimeError):
                downloader._normalize_video_for_delivery(source, 720)
            self.assertTrue(source.exists(), "failed normalization must not delete the original")

    def test_output_selector_never_returns_format_fragments(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "short123.f137.mp4").write_bytes(b"x" * 9000)
            with self.assertRaises(FileNotFoundError):
                downloader._find_output(folder, downloader.VIDEO_EXTENSIONS, "short123")
            final = folder / "short123.webm"
            final.write_bytes(b"x" * 10000)
            self.assertEqual(downloader._find_output(folder, downloader.VIDEO_EXTENSIONS, "short123"), final)


    def test_video_validation_rejects_non_mp4_extension(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = self._make_source(folder, extension=".mp4", codec="libx264")
            wrong_name = folder / "renamed.mkv"
            source.rename(wrong_name)
            with self.assertRaises(RuntimeError):
                downloader._validate_media(wrong_name, "video")

    def test_audio_only_mp3_remains_valid(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            audio = folder / "tone.mp3"
            subprocess.run([
                FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", "3", "-c:a", "libmp3lame", "-b:a", "128k", str(audio),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            downloader._validate_media(audio, "audio")


class DeliverySizeEstimateTests(unittest.TestCase):
    def test_estimate_uses_final_delivery_bitrate_not_source_stream_size(self):
        info = {
            "duration": 60,
            "formats": [
                {"format_id": "v720", "width": 720, "height": 1280, "vcodec": "vp9", "acodec": "none", "ext": "webm", "protocol": "https", "filesize": 40_000_000, "vbr": 8000},
                {"format_id": "a128", "width": None, "height": None, "vcodec": "none", "acodec": "opus", "ext": "webm", "protocol": "https", "abr": 128, "filesize": 1_000_000},
            ],
        }
        sizes = downloader.get_available_quality_sizes(info)
        self.assertIn(720, sizes)
        self.assertNotEqual(sizes[720], downloader._human_size(41_000_000))
        self.assertLessEqual(int(sizes[720].split()[0].replace(",", "")), 15)


if __name__ == "__main__":
    unittest.main()
