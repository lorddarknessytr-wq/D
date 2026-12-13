from __future__ import annotations

import sys
from types import SimpleNamespace

from src import rubino_pipeline as pipeline
from src import youtube_channels


def test_rubino_channel_uses_uploads_playlist_not_videos_tab(monkeypatch):
    seen = {}

    class FakeYoutubeDL:
        def __init__(self, options):
            seen["options"] = options
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            seen["url"] = url
            return {"entries": [{"id": "video-1"}, {"id": "video-2"}]}

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    channel_id = "UC5Mh7pyEugsGMEXvtz2cMCw"
    entries = pipeline._raw_channel_entries({"channel_id": channel_id, "handle": "@Barbariio"})

    assert seen["url"] == "https://www.youtube.com/playlist?list=UU5Mh7pyEugsGMEXvtz2cMCw"
    assert "/videos" not in seen["url"]
    assert seen["options"]["playlistend"] == 1000
    assert [entry["id"] for entry in entries] == ["video-1", "video-2"]


def test_rubino_channel_falls_back_to_rss_when_uploads_playlist_fails(monkeypatch):
    class FakeYoutubeDL:
        def __init__(self, options):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            raise RuntimeError("Uploads playlist temporarily unavailable")

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    monkeypatch.setattr(
        youtube_channels,
        "_rss_channel_entries",
        lambda channel_id, limit=10: [{"id": "rss-video", "title": "RSS title"}],
    )
    entries = pipeline._raw_channel_entries({"channel_id": "UC5Mh7pyEugsGMEXvtz2cMCw"})
    assert entries[0]["id"] == "rss-video"


def test_status_batch_is_one_compact_message():
    # Load only the helper through normal import on CI where aiogram is installed.
    from src import rubino_control
    events = [
        {"id": str(i), "type": "uploaded", "message": f"uploaded {i}", "title": f"title {i}",
         "github_url": "https://github.com/example/file", "youtube_url": "https://youtube.com/watch?v=x"}
        for i in range(30)
    ]
    rendered = rubino_control._format_status_batch(events, max_items=5)
    assert "30 رویداد جدید" in rendered
    assert "25 رویداد قدیمی‌تر" in rendered
    assert rendered.count("uploaded") <= 5
    assert len(rendered) < 4000
