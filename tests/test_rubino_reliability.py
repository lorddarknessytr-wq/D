from __future__ import annotations

from src import rubino_pipeline as pipeline
from src import youtube_channels


def test_rubino_channel_uses_guarded_uploads_playlist_not_videos_tab(monkeypatch):
    seen = {}

    def fake_run_ytdlp(url, *, download, extra_options=None, **kwargs):
        seen["url"] = url
        seen["download"] = download
        seen["options"] = dict(extra_options or {})
        return {"entries": [{"id": "video-1"}, {"id": "video-2"}]}

    monkeypatch.setattr(pipeline, "_run_ytdlp", fake_run_ytdlp)
    channel_id = "UC5Mh7pyEugsGMEXvtz2cMCw"
    entries = pipeline._raw_channel_entries({"channel_id": channel_id, "handle": "@Barbariio"})

    assert seen["url"] == "https://www.youtube.com/playlist?list=UU5Mh7pyEugsGMEXvtz2cMCw"
    assert "/videos" not in seen["url"]
    assert seen["download"] is False
    assert seen["options"]["playlistend"] == 5000
    assert seen["options"]["ignoreerrors"] is True
    assert seen["options"]["noplaylist"] is False
    assert [entry["id"] for entry in entries] == ["video-1", "video-2"]


def test_rubino_channel_falls_back_to_rss_when_uploads_playlist_fails(monkeypatch):
    def fail_run_ytdlp(url, *, download, extra_options=None, **kwargs):
        raise RuntimeError("Uploads playlist temporarily unavailable")

    monkeypatch.setattr(pipeline, "_run_ytdlp", fail_run_ytdlp)
    monkeypatch.setattr(
        youtube_channels,
        "_rss_channel_entries",
        lambda channel_id, limit=10: [{"id": "rss-video", "title": "RSS title"}],
    )
    entries = pipeline._raw_channel_entries({"channel_id": "UC5Mh7pyEugsGMEXvtz2cMCw"})
    assert entries[0]["id"] == "rss-video"


def test_ready_job_blocks_channel_scans_until_runflare_finishes():
    control = {"jobs": [{"id": "ready-job", "status": "ready"}]}
    assert pipeline._has_pending_runflare_upload(control, {}) is True
    assert pipeline._has_pending_runflare_upload(
        control, {"jobs": {"ready-job": {"status": "uploading"}}}
    ) is True
    assert pipeline._has_pending_runflare_upload(
        control, {"jobs": {"ready-job": {"status": "published"}}}
    ) is False
    assert pipeline._has_pending_runflare_upload(
        control, {"jobs": {"ready-job": {"status": "failed"}}}
    ) is False
    unknown_control = {"jobs": [{"id": "unknown-job", "status": "unknown"}]}
    assert pipeline._has_pending_runflare_upload(
        unknown_control, {"jobs": {"unknown-job": {"status": "unknown"}}}
    ) is True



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
