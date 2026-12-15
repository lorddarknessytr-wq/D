from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


def _load_pipeline_module():
    # Avoid importing the full Telegram/GitHub stack in this focused unit test.
    src_pkg = types.ModuleType("src")
    src_pkg.__path__ = []
    sys.modules.setdefault("src", src_pkg)
    downloader = types.ModuleType("src.downloader")
    downloader._run_ytdlp = lambda *a, **k: {}
    downloader.download_video = lambda *a, **k: None
    downloader.extract_video_info = lambda *a, **k: {}
    downloader.get_available_quality_sizes = lambda *a, **k: {}
    downloader.normalize_youtube_url = lambda value: value
    downloader._probe_media = lambda path: {"streams": [{"codec_type": "video", "width": 1920, "height": 1080}], "format": {"duration": "12"}}
    sys.modules["src.downloader"] = downloader
    owner = types.ModuleType("src.owner")
    owner.get_owner_chat_id = lambda: None
    sys.modules["src.owner"] = owner
    repository = types.ModuleType("src.repository")
    repository.MAX_GITHUB_FILE_BYTES = 100 * 1024 * 1024
    repository.ROOT = Path(tempfile.gettempdir())
    repository._STORAGE_LOCK = __import__("threading").RLock()
    repository.commit_current_repo = lambda *a, **k: (True, "ok")
    sys.modules["src.repository"] = repository
    control = types.ModuleType("src.rubino_control")
    control._CONTROL_LOCK = asyncio.Lock()
    control._format_title = lambda s: s.strip()
    control._safe_slug = lambda s, default="rubino": s.strip().lower().replace(" ", "-") or default
    control.load_control = lambda: {}
    control.save_control = lambda *a, **k: (True, "ok")
    sys.modules["src.rubino_control"] = control

    path = Path(__file__).resolve().parents[1] / "src" / "rubino_pipeline.py"
    spec = importlib.util.spec_from_file_location("manual_pipeline_test_module", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module, control


class ManualTelegramEnqueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_video_creates_hash_verified_ready_job(self):
        module, control = _load_pipeline_module()
        control_state = {
            "global": {"publish_mode": "post", "post_format": "Reels"},
            "accounts": [{"id": "account-1", "name": "@page", "enabled": True, "settings": {"publish_mode": "post", "format": "Reels"}}],
            "jobs": [],
        }
        module.load_control = lambda: control_state
        saved = []
        def save(value, message):
            saved.clear(); saved.extend(value["jobs"]); return (True, "committed")
        module.save_control = save
        def fake_write(*args, **kwargs):
            path = args[0]
            return {"file": "downloads/rubino/telegram-manual/tg.mp4", "file_url": "https://raw.githubusercontent.com/o/r/main/downloads/rubino/telegram-manual/tg.mp4", "github_url": "https://github.com/o/r/blob/main/downloads/rubino/telegram-manual/tg.mp4", "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size_bytes": path.stat().st_size}
        module._write_channel_archive = fake_write
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "test.mp4"
            source.write_bytes(b"x" * 7000)
            result = await module.enqueue_manual_telegram_video(source, file_unique_id="telegram-file-1", title="Test video", caption="Test video\ncaption", width=1920, height=1080, duration=12)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["quality"], 1920)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["status"], "ready")
        self.assertTrue(saved[0]["file_url"].endswith("tg.mp4"))
        self.assertEqual(saved[0]["final_caption"], "Test video\ncaption")

    async def test_same_manual_video_is_not_added_twice(self):
        module, control = _load_pipeline_module()
        control_state = {
            "global": {},
            "accounts": [{"id": "account-1", "name": "@page", "enabled": True, "settings": {}}],
            "jobs": [],
        }
        module.load_control = lambda: control_state
        saved = []
        def save(value, message):
            saved.clear(); saved.extend(value["jobs"]); return (True, "committed")
        module.save_control = save
        calls = {"archive": 0}
        def fake_write(*args, **kwargs):
            calls["archive"] += 1
            path = args[0]
            return {"file": "downloads/rubino/telegram-manual/tg.mp4", "file_url": "https://raw.githubusercontent.com/o/r/main/downloads/rubino/telegram-manual/tg.mp4", "github_url": "https://github.com/o/r/blob/main/downloads/rubino/telegram-manual/tg.mp4", "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size_bytes": path.stat().st_size}
        module._write_channel_archive = fake_write
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "test.mp4"
            source.write_bytes(b"x" * 7000)
            first = await module.enqueue_manual_telegram_video(source, file_unique_id="telegram-file-2", title="Test", width=640, height=360, duration=5)
            second = await module.enqueue_manual_telegram_video(source, file_unique_id="telegram-file-2", title="Test", width=640, height=360, duration=5)
        self.assertEqual(first["status"], "ready")
        self.assertEqual(second["status"], "already_queued")
        self.assertEqual(len(saved), 1)
        self.assertEqual(calls["archive"], 1)

    async def test_manual_enqueue_requires_enabled_rubino_account(self):
        module, control = _load_pipeline_module()
        module.load_control = lambda: {"accounts": [{"id": "disabled", "enabled": False}], "jobs": []}
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "test.mp4"
            source.write_bytes(b"x" * 7000)
            with self.assertRaisesRegex(RuntimeError, "هیچ حساب فعال"):
                await module.enqueue_manual_telegram_video(source, file_unique_id="telegram-file-3", title="Test", width=640, height=360, duration=5)


if __name__ == "__main__":
    unittest.main()
