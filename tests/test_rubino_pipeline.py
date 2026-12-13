import json
import threading
from pathlib import Path

from src import rubino_pipeline as pipeline


def test_title_has_space_before_hashtag():
    assert pipeline._final_caption("ماینکرفت😂❤️#shorts", "کپشن#گیم") == (
        "ماینکرفت😂❤️ #shorts\n\nکپشن #گیم"
    )


def test_quality_prefers_requested_then_best_lower(monkeypatch):
    monkeypatch.setattr(pipeline, "get_available_quality_sizes", lambda info: {"480": "", "720": "", "1080": ""})
    assert pipeline._choose_quality({}, 1080) == 1080
    assert pipeline._choose_quality({}, 900) == 720
    assert pipeline._choose_quality({}, 360) == 480


def test_archive_is_created_under_rubino_channel_and_indexed(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_STORAGE_LOCK", threading.RLock())
    pushed = {}

    def fake_commit(paths, message):
        pushed["paths"] = paths
        return True, "ok"

    monkeypatch.setattr(pipeline, "commit_current_repo", fake_commit)
    monkeypatch.setattr(pipeline, "_ensure_archive_push", lambda branch: None)

    source = tmp_path / "prepared.mp4"
    source.write_bytes(b"video-bytes" * 1000)
    record = pipeline._write_channel_archive(
        source,
        channel_slug="barbariio",
        info={"upload_date": "20261213", "width": 1920, "height": 1080, "duration": 13, "channel": "Barbariio", "uploader_id": "@barbariio"},
        video_id="abc123",
        youtube_url="https://www.youtube.com/watch?v=abc123",
        title="Video #shorts",
        caption="caption",
        final_caption="Video #shorts",
        requested_quality=1080,
        actual_quality=1080,
        publish_mode="post",
        post_format="Reels",
        job_id="job-1",
    )

    expected_file = tmp_path / "rubino" / "barbariio" / "abc123.mp4"
    index_file = tmp_path / "rubino" / "barbariio" / "data.json"
    assert expected_file.is_file()
    index = json.loads(index_file.read_text(encoding="utf-8"))
    assert index["videos"][0]["youtube_id"] == "abc123"
    assert index["videos"][0]["quality"] == 1080
    assert index["videos"][0]["publish_mode"] == "post"
    assert record["file"] == "rubino/barbariio/abc123.mp4"
    assert record["file_url"].endswith("/rubino/barbariio/abc123.mp4")
    assert "rubino/barbariio/data.json" in pushed["paths"]
