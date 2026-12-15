import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import src.downloader as downloader
from src.downloader import (
    _common_options,
    _display_resolution,
    _is_transient_network_error,
    _run_ytdlp,
    _select_video_format_plan,
    get_available_quality_sizes,
)


class FormatSelectionTests(unittest.TestCase):
    def setUp(self):
        self.info = {
            "id": "short123",
            "duration": 30,
            "formats": [
                {
                    "format_id": "401", "width": 1080, "height": 1920,
                    "vcodec": "av01.0.08M.08", "acodec": "none", "ext": "mp4",
                    "vbr": 2200, "filesize": 8_000_000,
                },
                {
                    "format_id": "247", "width": 720, "height": 1280,
                    "vcodec": "vp9", "acodec": "none", "ext": "webm",
                    "vbr": 1300, "filesize": 4_000_000,
                },
                {
                    "format_id": "18", "width": 640, "height": 360,
                    "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4",
                    "tbr": 600, "filesize": 2_000_000,
                },
                {
                    "format_id": "140", "width": None, "height": None,
                    "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a",
                    "abr": 128, "filesize": 500_000,
                },
                # Missing dimensions must never create a fake quality button.
                {
                    "format_id": "bad-dim", "width": None, "height": 144,
                    "vcodec": "avc1", "acodec": "none", "ext": "mp4",
                    "tbr": 100,
                },
                # DRM entries must never be displayed or selected.
                {
                    "format_id": "drm", "width": 1920, "height": 1080,
                    "vcodec": "avc1", "acodec": "none", "ext": "mp4",
                    "has_drm": True, "tbr": 5000,
                },
            ],
        }

    def test_sizes_include_only_selectable_resolutions(self):
        sizes = get_available_quality_sizes(self.info)
        self.assertEqual(set(sizes), {1920, 1280, 640})

    def test_portrait_quality_uses_format_ids(self):
        plan = _select_video_format_plan(self.info, 1920)
        self.assertEqual(plan["resolution"], 1920)
        self.assertEqual(plan["selector"], "401+140")

    def test_split_stream_quality_uses_video_plus_audio_ids(self):
        plan = _select_video_format_plan(self.info, 1280)
        self.assertEqual(plan["selector"], "247+140")

    def test_progressive_quality_uses_single_format_id(self):
        plan = _select_video_format_plan(self.info, 640)
        self.assertEqual(plan["selector"], "18")


    def test_quality_label_uses_longest_edge_for_landscape_and_portrait(self):
        self.assertEqual(_display_resolution({"width": 1920, "height": 1080}), 1920)
        self.assertEqual(_display_resolution({"width": 1080, "height": 1920}), 1920)
        self.assertEqual(_display_resolution({"width": 640, "height": 360}), 640)
        self.assertEqual(_display_resolution({"width": 360, "height": 640}), 640)

    def test_missing_exact_quality_is_rejected(self):
        with self.assertRaises(ValueError):
            _select_video_format_plan(self.info, 480, exact_quality=True)

    def test_channel_ceiling_chooses_best_lower_resolution(self):
        plan = _select_video_format_plan(self.info, 900, exact_quality=False)
        self.assertEqual(plan["resolution"], 640)
        self.assertEqual(plan["selector"], "18")


class DynamicDownloadSelectorTests(unittest.TestCase):
    def test_download_uses_ids_from_the_same_extraction(self):
        formats = [
            {"format_id": "401", "width": 1080, "height": 1920, "vcodec": "av01", "acodec": "none", "ext": "mp4", "vbr": 2000},
            {"format_id": "140", "width": None, "height": None, "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128},
        ]
        calls = {"extract": 0, "selector": None}

        class FakeYoutubeDL:
            def __init__(self, params):
                self.params = dict(params)
                self.format_selector = None

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, url, download=False):
                calls["extract"] += 1
                self.extracted_url = url
                self.extracted_info = {
                    "id": "short123", "title": "test", "duration": 30,
                    "formats": [dict(item) for item in formats],
                }
                return self.extracted_info

            def build_format_selector(self, selector):
                return selector

            def process_ie_result(self, info, download=True):
                calls["selector"] = self.params.get("format")
                self.assert_download = download
                output_template = self.params["outtmpl"]
                output_path = Path(output_template.replace("%(id)s", "short123").replace("%(ext)s", "mp4"))
                output_path.write_bytes(b"0" * 10_000)
                return {**info, "format_id": calls["selector"]}

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL), \
                 patch.object(downloader, "_run_with_youtube_gate", side_effect=lambda fn: fn()), \
                 patch.object(downloader, "_normalize_video_for_delivery", side_effect=lambda path, quality: path), \
                 patch.object(downloader, "_validate_media", return_value=None):
                output = downloader.download_video(
                    "https://www.youtube.com/watch?v=short123", 1920, temp_dir
                )
                self.assertTrue(output.is_file())

        self.assertEqual(calls["extract"], 1, "metadata and download must share one extraction")
        self.assertEqual(calls["selector"], "401+140")


class YouTubeNetworkFallbackTests(unittest.TestCase):
    def test_common_options_force_ipv4_and_request_sabr_duplicate_formats(self):
        with patch.dict("os.environ", {"YOUTUBE_FORCE_IPV4": "1"}, clear=False):
            options = _common_options()
        self.assertEqual(options.get("source_address"), "0.0.0.0")
        self.assertIn("duplicate", options["extractor_args"]["youtube"]["formats"])
        self.assertIn("mweb", options["extractor_args"]["youtube"]["player_client"])
        self.assertEqual(options["retries"], 1)

    def test_network_unreachable_is_detected(self):
        error = OSError(101, "Network is unreachable")
        self.assertTrue(_is_transient_network_error(error, []))

    def test_network_error_retries_same_resolution_with_sabr(self):
        info = {
            "id": "sabr123",
            "title": "SABR fallback test",
            "formats": [
                {"format_id": "401", "protocol": "https", "width": 720, "height": 1280,
                 "vcodec": "av01", "acodec": "none", "ext": "mp4", "vbr": 1500},
                {"format_id": "401", "protocol": "sabr", "width": 720, "height": 1280,
                 "vcodec": "av01", "acodec": "none", "ext": "mp4", "vbr": 1500},
                {"format_id": "140", "protocol": "https", "width": None, "height": None,
                 "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128},
                {"format_id": "140", "protocol": "sabr", "width": None, "height": None,
                 "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128},
            ],
        }
        selectors = []

        class FakeYoutubeDL:
            def __init__(self, params):
                self.params = dict(params)
                self.format_selector = None

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, url, download=False):
                return {**info, "formats": [dict(item) for item in info["formats"]]}

            def build_format_selector(self, selector):
                return selector

            def process_ie_result(self, extracted_info, download=True):
                selector = self.params.get("format")
                selectors.append(selector)
                if "[protocol=sabr]" not in str(selector):
                    raise OSError(101, "Network is unreachable")
                return {**extracted_info, "format_id": selector}

        with patch.object(downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL), \
             patch.object(downloader, "_run_with_youtube_gate", side_effect=lambda operation: operation()), \
             patch.object(downloader, "_extend_youtube_cooldown"), \
             patch.dict("os.environ", {"YOUTUBE_NETWORK_RETRIES": "0"}, clear=False):
            result = _run_ytdlp(
                "https://www.youtube.com/watch?v=sabr123",
                download=True,
                extra_options={"format": "bestvideo*"},
                video_quality=1280,
            )

        self.assertEqual(len(selectors), 2)
        self.assertEqual(selectors[0], "401[protocol=https]+140[protocol=https]")
        self.assertEqual(selectors[1], "401[protocol=sabr]+140[protocol=sabr]")
        self.assertEqual(result["_tlp_download_protocol"], "sabr")


if __name__ == "__main__":
    unittest.main()
