import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import src.downloader as downloader


class MediaNormalizationTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe unavailable")
    def test_source_webm_container_and_codecs_are_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / "sample.webm"
            subprocess.run([
                shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=32000",
                "-t", "2", "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
                "-b:v", "300k", "-c:a", "libopus", "-b:a", "64k", str(source),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            original_size = source.stat().st_size
            original_bytes = source.read_bytes()
            delivered = downloader._normalize_video_for_delivery(source, 240)
            self.assertEqual(delivered, source.resolve())
            self.assertTrue(source.is_file())
            self.assertEqual(source.stat().st_size, original_size)
            self.assertEqual(source.read_bytes(), original_bytes)
            probe = downloader._probe_media(delivered)
            video = next(s for s in probe["streams"] if s.get("codec_type") == "video")
            audio = next(s for s in probe["streams"] if s.get("codec_type") == "audio")
            self.assertEqual(video.get("codec_name"), "vp9")
            self.assertEqual(audio.get("codec_name"), "opus")
            self.assertIn("webm", (probe.get("format") or {}).get("format_name", ""))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe unavailable")
    def test_audio_only_mp3_remains_valid(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            audio = folder / "tone.mp3"
            subprocess.run([
                shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", "3", "-c:a", "libmp3lame", "-b:a", "128k", str(audio),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            downloader._validate_media(audio, "audio")

    def test_bitrate_estimates_are_based_on_delivery_encoding(self):
        info = {
            "duration": 60,
            "formats": [
                {"format_id": "v720", "width": 720, "height": 1280, "vcodec": "vp9", "acodec": "none", "ext": "webm", "protocol": "https", "filesize": 40_000_000, "vbr": 8000},
                {"format_id": "a128", "width": None, "height": None, "vcodec": "none", "acodec": "opus", "ext": "webm", "protocol": "https", "abr": 128, "filesize": 1_000_000},
            ],
        }
        sizes = downloader.get_available_quality_sizes(info)
        # The chooser now estimates the original video and audio stream sizes.
        self.assertIn(720, sizes)
        self.assertEqual(sizes[720], downloader._human_size(41_000_000))


if __name__ == "__main__":
    unittest.main()
