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

    expected_file = tmp_path / "downloads" / "rubino" / "barbariio" / "abc123.mp4"
    index_file = tmp_path / "rubino" / "barbariio" / "data.json"
    assert expected_file.is_file()
    index = json.loads(index_file.read_text(encoding="utf-8"))
    assert index["videos"][0]["youtube_id"] == "abc123"
    assert index["videos"][0]["quality"] == 1080
    assert index["videos"][0]["publish_mode"] == "post"
    assert record["file"] == "downloads/rubino/barbariio/abc123.mp4"
    assert record["file_url"].endswith("/downloads/rubino/barbariio/abc123.mp4")
    assert "rubino/barbariio/data.json" in pushed["paths"]


def test_archive_record_reuses_downloads_video_and_rejects_hash_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    channel_dir = tmp_path / "rubino" / "demo"
    channel_dir.mkdir(parents=True)
    media = tmp_path / "downloads" / "rubino" / "demo" / "vid123.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"x" * 7000)
    from src.rubino_pipeline import _sha256
    record = {"youtube_id": "vid123", "file": "downloads/rubino/demo/vid123.mp4", "sha256": _sha256(media)}
    (channel_dir / "data.json").write_text(json.dumps({"videos": [record]}), encoding="utf-8")
    assert pipeline._archive_record("demo", "vid123")["file"] == record["file"]
    media.write_bytes(b"y" * 7000)
    assert pipeline._archive_record("demo", "vid123") is None


def test_prepare_checkpoint_is_persisted_inside_downloads_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    pipeline._save_prepare_checkpoint("job/one", {"video_id": "abc", "selected_quality": 1080})
    saved = tmp_path / "downloads" / ".rubino-work" / "job_one" / "checkpoint.json"
    assert json.loads(saved.read_text(encoding="utf-8"))["video_id"] == "abc"
    assert pipeline._read_prepare_checkpoint("job/one")["selected_quality"] == 1080


def test_legacy_archive_file_is_migrated_into_downloads(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_STORAGE_LOCK", threading.RLock())
    monkeypatch.setattr(pipeline, "commit_current_repo", lambda paths, message: (True, "ok"))
    monkeypatch.setattr(pipeline, "_ensure_archive_push", lambda branch: None)
    legacy_dir = tmp_path / "rubino" / "demo"
    legacy_dir.mkdir(parents=True)
    legacy_video = legacy_dir / "legacy123.mp4"
    legacy_video.write_bytes(b"legacy-video" * 1000)
    from src.rubino_pipeline import _sha256
    index = {
        "version": 1,
        "youtube_channel": "demo",
        "videos": [{
            "youtube_id": "legacy123", "file": "rubino/demo/legacy123.mp4",
            "sha256": _sha256(legacy_video), "title": "Legacy video",
        }],
    }
    (legacy_dir / "data.json").write_text(json.dumps(index), encoding="utf-8")
    record = pipeline._write_channel_archive(
        legacy_video, channel_slug="demo", info={"width": 1080, "height": 1920},
        video_id="legacy123", youtube_url="https://youtube.com/watch?v=legacy123",
        title="Legacy video", caption="", final_caption="Legacy video",
        requested_quality=1080, actual_quality=1080, publish_mode="post",
        post_format="Reels", job_id="job-migrate",
    )
    assert record["file"] == "downloads/rubino/demo/legacy123.mp4"
    assert (tmp_path / record["file"]).read_bytes() == legacy_video.read_bytes()
    assert legacy_video.is_file(), "legacy archive should remain as a rollback copy"
