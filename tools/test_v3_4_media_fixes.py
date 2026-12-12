#!/usr/bin/env python3
"""Offline structural smoke tests for the TLP Downloader v3.4 patch."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    required = [
        "src/downloader.py", "src/telegram.py", "src/rubika.py", "src/thumbnail.py",
        "tests/test_thumbnail_retrieval.py", "requirements.txt", ".github/workflows/telegram-bot.yml",
        ".github/workflows/youtube-download.yml", "tests/test_media_normalization.py",
    ]
    for rel in required:
        path = ROOT / rel
        assert path.is_file(), f"Missing expected file: {rel}"
        if path.suffix == ".py":
            ast.parse(path.read_text(encoding="utf-8"), filename=rel)

    downloader = (ROOT / "src/downloader.py").read_text(encoding="utf-8")
    assert '".webm"' in downloader and '".mkv"' in downloader and '".avi"' in downloader
    normalize = downloader.split("def _normalize_video_for_delivery", 1)[1].split("\ndef ", 1)[0]
    assert "libx264" not in normalize and "return source" in normalize
    assert "YouTubeAccessRestrictedError" in downloader
    assert downloader.count("diagnostic_text =") == 1, "403 diagnostic insertion must be idempotent"
    assert '"player_client": ["mweb", "tv", "web_safari"]' in downloader
    friendly = downloader.split("def friendly_download_error", 1)[1].split("\ndef ", 1)[0]
    assert friendly.index("isinstance(error, YouTubeAccessRestrictedError)") < friendly.index("isinstance(error, YouTubeRateLimitError)")

    thumbnail = (ROOT / "src/thumbnail.py").read_text(encoding="utf-8")
    assert "Image.open" in thumbnail and "probe.verify()" in thumbnail
    assert "maxresdefault.jpg" in thumbnail and "hqdefault.jpg" in thumbnail
    assert "def _extract_video_id" in thumbnail and "parse_qs(parsed.query)" in thumbnail
    thumb_tests = (ROOT / "tests/test_thumbnail_retrieval.py").read_text(encoding="utf-8")
    assert "test_thumbnail_urls_accepts_shorts_links_without_metadata" in thumb_tests
    assert "test_bad_first_candidate_falls_back_to_next_valid_image" in thumb_tests

    telegram = (ROOT / "src/telegram.py").read_text(encoding="utf-8")
    rubika = (ROOT / "src/rubika.py").read_text(encoding="utf-8")
    assert "asyncio.to_thread(download_youtube_thumbnail, info, thumb_path)" in telegram
    assert "asyncio.to_thread(download_youtube_thumbnail, info, thumb_path)" in rubika
    assert "download_youtube_thumbnail, url, thumb_path" in telegram
    assert "download_youtube_thumbnail, url, thumb_path" in rubika
    assert 'saved_path.suffix.casefold() == ".mp4"' in telegram
    assert "answer_document(document=upload_file" in telegram

    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "bgutil-ytdlp-pot-provider==2.0.2" in requirements
    for workflow in (".github/workflows/telegram-bot.yml", ".github/workflows/youtube-download.yml"):
        content = (ROOT / workflow).read_text(encoding="utf-8")
        assert "tlp-bgutil-pot-2.0.2" in content
        assert "راه‌اندازی سرویس محلی PO Token" in content
        assert "127.0.0.1" in content
        assert "assert m.version('bgutil-ytdlp-pot-provider') == '2.0.2'" in content

    media_test = (ROOT / "tests/test_media_normalization.py").read_text(encoding="utf-8")
    assert "test_source_webm_container_and_codecs_are_preserved" in media_test
    assert 'self.assertEqual(video.get("codec_name"), "vp9")' in media_test
    assert 'self.assertEqual(sizes[720], downloader._human_size(41_000_000))' in media_test
    print("TLP Downloader v3.4 offline smoke tests passed.")


if __name__ == "__main__":
    main()
