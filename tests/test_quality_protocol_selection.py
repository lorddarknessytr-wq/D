"""Regression tests for HTTPS + SABR per-resolution quality menus."""
from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import patch

# yt-dlp is installed in the GitHub Actions environment. The unit tests only
# need a small YoutubeDL stand-in so they run without network access.
yt_dlp_stub = types.ModuleType("yt_dlp")
class _UnusedYoutubeDL:
    def __init__(self, *args, **kwargs):
        raise AssertionError("Network access is forbidden in these tests")
yt_dlp_stub.YoutubeDL = _UnusedYoutubeDL
sys.modules.setdefault("yt_dlp", yt_dlp_stub)

import src.downloader as downloader


def _fmt(format_id, width, height, protocol, *, audio=False, vbr=1000, abr=128, ext="mp4"):
    if audio:
        return {
            "format_id": format_id, "width": None, "height": None,
            "protocol": protocol, "vcodec": "none", "acodec": "mp4a.40.2",
            "ext": "m4a", "abr": abr, "filesize": 500_000,
        }
    return {
        "format_id": format_id, "width": width, "height": height,
        "protocol": protocol, "vcodec": "avc1", "acodec": "none",
        "ext": ext, "vbr": vbr, "filesize": width * height,
    }


def _mixed_protocol_info():
    # Exactly the problematic shape from the log: HTTPS exists at 640p,
    # while all larger sizes are exposed only by YouTube's SABR transport.
    formats = [
        _fmt("v1920", 1920, 1080, "sabr", vbr=5000),
        _fmt("v1280", 1280, 720, "sabr", vbr=3200),
        _fmt("v1080", 1080, 608, "sabr", vbr=2500),
        _fmt("v854", 854, 480, "sabr", vbr=1800),
        _fmt("v640https", 640, 360, "https", vbr=1000),
        _fmt("v640sabr", 640, 360, "sabr", vbr=900),
        _fmt("v426", 426, 240, "sabr", vbr=500),
        _fmt("v256", 256, 144, "sabr", vbr=250),
        _fmt("a_https", 0, 0, "https", audio=True, abr=128),
        _fmt("a_sabr", 0, 0, "sabr", audio=True, abr=128),
    ]
    return {"id": "sample", "title": "sample", "duration": 40, "formats": formats}


class SabrQualityMenuTests(unittest.TestCase):
    def test_menu_keeps_every_sabr_only_resolution(self):
        info = _mixed_protocol_info()
        sizes = downloader.get_available_quality_sizes(info)
        self.assertEqual(set(sizes), {1920, 1280, 1080, 854, 640, 426, 256})

    def test_higher_quality_download_uses_exact_sabr_video_and_audio_ids(self):
        plan = downloader._select_video_format_plan(_mixed_protocol_info(), 1920)
        self.assertEqual(plan["resolution"], 1920)
        self.assertEqual(plan["selector"], "v1920[protocol=sabr]+a_sabr[protocol=sabr]")

    def test_https_is_preferred_only_when_it_exists_at_that_resolution(self):
        plan = downloader._select_video_format_plan(_mixed_protocol_info(), 640)
        self.assertEqual(plan["selector"], "v640https[protocol=https]+a_https[protocol=https]")

    def test_sabr_quality_without_matching_sabr_audio_can_use_available_audio(self):
        info = {
            "duration": 20,
            "formats": [
                _fmt("v1920", 1920, 1080, "sabr"),
                _fmt("a_https", 0, 0, "https", audio=True),
            ],
        }
        plan = downloader._select_video_format_plan(info, 1920)
        self.assertEqual(plan["selector"], "v1920[protocol=sabr]+a_https[protocol=https]")

    def test_https_duplicate_wins_at_same_resolution(self):
        info = {
            "duration": 20,
            "formats": [
                _fmt("v_sabr", 1920, 1080, "sabr", vbr=4000),
                _fmt("v_https", 1920, 1080, "https", vbr=1000),
                _fmt("a_https", 0, 0, "https", audio=True),
                _fmt("a_sabr", 0, 0, "sabr", audio=True),
            ],
        }
        plan = downloader._select_video_format_plan(info, 1920)
        self.assertEqual(plan["selector"], "v_https[protocol=https]+a_https[protocol=https]")

    def test_unavailable_and_drm_only_resolutions_are_not_displayed(self):
        info = {
            "duration": 20,
            "formats": [
                _fmt("v640", 640, 360, "https"),
                _fmt("audio", 0, 0, "https", audio=True),
                {"format_id": "drm", "width": 1920, "height": 1080,
                 "protocol": "https", "vcodec": "avc1", "acodec": "none", "has_drm": True},
            ],
        }
        self.assertEqual(set(downloader.get_available_quality_sizes(info)), {640})

    def test_download_selector_uses_same_extraction_and_reports_sabr_protocol(self):
        info = _mixed_protocol_info()
        calls = {"extract": 0, "selector": None}

        class FakeYoutubeDL:
            def __init__(self, params):
                self.params = dict(params)
                self.format_selector = None

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                calls["extract"] += 1
                return {**info, "formats": [dict(item) for item in info["formats"]]}

            def build_format_selector(self, selector):
                return selector

            def process_ie_result(self, extracted, download=True):
                calls["selector"] = self.params.get("format")
                return dict(extracted)

        with patch.object(downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL), \
             patch.object(downloader, "_run_with_youtube_gate", side_effect=lambda operation: operation()):
            result = downloader._run_ytdlp(
                "https://www.youtube.com/watch?v=sample",
                download=True,
                video_quality=1920,
            )

        self.assertEqual(calls["extract"], 1)
        self.assertEqual(calls["selector"], "v1920[protocol=sabr]+a_sabr[protocol=sabr]")
        self.assertEqual(result["_tlp_selected_resolution"], 1920)
        self.assertEqual(result["_tlp_download_protocol"], "sabr")


if __name__ == "__main__":
    unittest.main()

    def test_sabr_retry_keeps_video_when_only_https_audio_exists(self):
        info = {
            "duration": 20,
            "formats": [
                _fmt("v1920", 1920, 1080, "sabr"),
                _fmt("a_https", 0, 0, "https", audio=True),
            ],
        }
        plan = downloader._select_video_format_plan(info, 1920, preferred_protocol="sabr")
        self.assertEqual(plan["selector"], "v1920[protocol=sabr]+a_https[protocol=https]")
