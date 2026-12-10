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
    def test_video_is_normalized_to_playable_h264_aac_mp4_and_size_is_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / "sample.webm"
            subprocess.run([
                shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=44100",
                "-t", "5", "-c:v", "libvpx-vp9", "-b:v", "2500k",
                "-c:a", "libopus", "-b:a", "128k", str(source),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            original_size = source.stat().st_size
            normalized = downloader._normalize_video_for_delivery(source, 720)
            self.assertEqual(normalized.suffix, ".mp4")
            self.assertTrue(normalized.is_file())
            probe = downloader._probe_media(normalized)
            video = next(s for s in probe["streams"] if s.get("codec_type") == "video")
            audio = next(s for s in probe["streams"] if s.get("codec_type") == "audio")
            self.assertEqual(video.get("codec_name"), "h264")
            self.assertEqual(video.get("pix_fmt"), "yuv420p")
            self.assertEqual(audio.get("codec_name"), "aac")
            self.assertIn("mp4", (probe.get("format") or {}).get("format_name", ""))
            self.assertFalse(source.exists())
            self.assertLess(normalized.stat().st_size, original_size)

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
        # A one-minute 720p delivery encode is around 10 MB, not 41 MB.
        self.assertIn(720, sizes)
        self.assertNotEqual(sizes[720], downloader._human_size(41_000_000))


if __name__ == "__main__":
    unittest.main()
