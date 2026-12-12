#!/usr/bin/env python3
"""Offline regression checks for TLP Downloader v3.5 patches (stdlib only)."""
from __future__ import annotations

import ast
import importlib
import sys
import types
from pathlib import Path

ROOT = Path.cwd()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def function_block(source: str, name: str, next_marker: str) -> str:
    start = source.find(f"def {name}(")
    if start < 0:
        raise AssertionError(f"{name} not found")
    end = source.find(next_marker, start)
    if end < 0:
        raise AssertionError(f"end marker for {name} not found")
    return source[start:end]


def test_dynamic_ytdlp_clients_and_real_format_choices() -> None:
    # yt-dlp is intentionally stubbed: these tests exercise only metadata logic,
    # not YouTube or any external service.
    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = object
    sys.modules.setdefault("yt_dlp", fake)
    downloader = importlib.import_module("src.downloader")

    options = downloader._common_options()
    youtube_args = options.get("extractor_args", {}).get("youtube", {})
    assert "player_client" not in youtube_args, youtube_args
    assert "duplicate" in youtube_args.get("formats", []), youtube_args
    assert 'YouTube formats discovered:' in read("src/downloader.py")

    info = {
        "id": "short-fixture",
        "duration": 32,
        "formats": [
            {"format_id": "401", "width": 1080, "height": 1920,
             "vcodec": "av01", "acodec": "none", "ext": "mp4",
             "vbr": 2200, "filesize": 8_000_000, "protocol": "https"},
            {"format_id": "247", "width": 720, "height": 1280,
             "vcodec": "vp9", "acodec": "none", "ext": "webm",
             "vbr": 1300, "filesize": 4_000_000, "protocol": "https"},
            {"format_id": "18", "width": 640, "height": 360,
             "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4",
             "tbr": 600, "filesize": 2_000_000, "protocol": "https"},
            {"format_id": "140", "width": None, "height": None,
             "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a",
             "abr": 128, "filesize": 500_000, "protocol": "https"},
        ],
    }
    sizes = downloader.get_available_quality_sizes(info)
    assert set(sizes) == {1080, 720, 360}, sizes
    assert sizes == {1080: "8 MB", 720: "4 MB", 360: "2 MB"}, sizes
    assert downloader._select_video_format_plan(info, 1080)["selector"] == "401[protocol=https]+140[protocol=https]"
    assert downloader._select_video_format_plan(info, 720)["selector"] == "247[protocol=https]+140[protocol=https]"
    assert downloader._select_video_format_plan(info, 360)["selector"] == "18[protocol=https]"


def test_channel_resolver_uses_shared_ytdlp_gate() -> None:
    source = read("src/youtube_channels.py")
    block = function_block(source, "_extract_channel", "\ndef resolve_channel")
    assert "_run_ytdlp(" in block
    assert "_common_options()" not in block
    assert "yt_dlp.YoutubeDL" not in block
    assert '"noplaylist": False' in block
    assert "playlistend" in block


def test_rubika_upload_signature_and_moderation_are_safe() -> None:
    source = read("src/rubika.py")
    start = source.find("async def _upload_rubika_file_id(")
    end = source.find("async def _download_choice(", start)
    assert start >= 0 and end > start
    uploader = source[start:end]
    assert "bot.upload_file" in uploader
    assert "file=str(file_path)" in uploader
    assert "file_name=file_path.name" in uploader
    assert "file_type=file_type" in uploader
    assert "url=upload_url" not in uploader
    assert "url=upload_url" not in uploader
    assert "file_id=file_id" in uploader

    choice = function_block(source, "_download_choice", "\ndef _broadcast_confirmation_keypad")
    assert 'if media_type == "video":' in choice
    assert "moderate_video_file" in choice
    assert "request.get(\"is_owner\"" not in choice
    assert "Rubika media upload starting:" in choice
    assert "Rubika OpenModerate screening started:" in choice


def test_moderation_keeps_explicit_categories_and_fail_closed() -> None:
    source = read("src/moderation.py")
    assert 'categories=["nudity", "sexual_activity"]' in source
    assert "if not allowed" in read("src/rubika.py") or "if not safe" in source
    assert "return False," in source
    assert "stop_on_violation=True" in source
    assert "OpenModerate model loading started:" in source
    assert "OpenModerate frame analysis returned in" in source


def test_native_video_containers_are_supported() -> None:
    source = read("src/downloader.py")
    for extension in (".mp4", ".mkv", ".webm", ".mov", ".m4v"):
        assert extension in source, extension
    normalizer = function_block(source, "_normalize_video_for_delivery", "\ndef download_video")
    assert "return source" in normalizer
    assert "libx264" not in normalizer
    assert '"-f", "mp4"' not in normalizer

    # Exercise the normalizer without FFmpeg/network: it must return the same
    # bytes and preserve the source extension when FFprobe validates the file.
    import tempfile
    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = object
    sys.modules.setdefault("yt_dlp", fake)
    downloader = importlib.import_module("src.downloader")
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "sample.webm"
        original = b"WEBM-NATIVE-FIXTURE" * 500
        path.write_bytes(original)
        real_probe = downloader._probe_media
        downloader._probe_media = lambda _path: {
            "format": {"format_name": "matroska,webm", "duration": "1.0"},
            "streams": [
                {"codec_type": "video", "codec_name": "vp9"},
                {"codec_type": "audio", "codec_name": "opus"},
            ],
        }
        try:
            delivered = downloader._normalize_video_for_delivery(path, 720)
            assert delivered == path.resolve()
            assert delivered.suffix == ".webm"
            assert delivered.read_bytes() == original
        finally:
            downloader._probe_media = real_probe


def main() -> None:
    tests = [
        test_dynamic_ytdlp_clients_and_real_format_choices,
        test_channel_resolver_uses_shared_ytdlp_gate,
        test_rubika_upload_signature_and_moderation_are_safe,
        test_moderation_keeps_explicit_categories_and_fail_closed,
        test_native_video_containers_are_supported,
    ]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"TLP v3.5 offline checks passed ({len(tests)} tests).")


if __name__ == "__main__":
    main()
