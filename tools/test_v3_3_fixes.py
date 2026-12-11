#!/usr/bin/env python3
"""Offline smoke test for the v3.3 source patcher. No external packages/network needed."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import py_compile
import ast
import asyncio
import inspect
import logging
import os
import re
import types

PATCHER_PATH = Path(__file__).with_name("apply_v3_3_fixes.py")
spec = importlib.util.spec_from_file_location("tlp_v33_patcher", PATCHER_PATH)
patcher = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(patcher)


def build_fixture(root: Path) -> None:
    files = {
        "src/rubika.py": '''import asyncio, os\n\n_TRANSIENT_RUBIKA_UPLOAD_MARKERS = (\n    "server_error",\n)\n\ndef _is_transient_rubika_upload_error(exc):\n    return "server_error" in str(exc).lower()\n\nasync def _upload_rubika_file_id(bot, file_path, file_type, request):\n    pass\n\nasync def _send_uploaded_rubika_media(bot, chat_id, file_id, file_type, file_name, caption):\n    pass\n\nasync def _download_choice(bot, event):\n    if media_type == "video" and not bool(request.get("is_owner", False)):\n        allowed = True\n    try:\n        pass\n    except Exception as exc:\n        logger.exception("send failed")\n        request["processing"] = False\n        if _is_transient_rubika_upload_error(exc):\n            error_text = "temporary"\n        else:\n            error_text = friendly_download_error(exc)\n        await _send_text(bot, chat_id, error_text)\n\ndef _broadcast_confirmation_keypad(key):\n    return []\n''',
        "src/moderation.py": '''import logging, os
from pathlib import Path
logger = logging.getLogger(__name__)
def moderate_video_file(path):
    video = Path(path)
    try:
        if not video.is_file() or video.stat().st_size <= 0:
            return False, "bad video"
        max_bytes = int(os.getenv("OPENMODERATE_MAX_VIDEO_BYTES", str(100 * 1024 * 1024)))
        if video.stat().st_size > max_bytes:
            return False, "too large"
        result = _moderator().analyze_video(str(video), fps=1.0, min_frames=1, max_duration=10, stop_on_violation=True)
        truncated = result.get("truncated", False) if isinstance(result, dict) else getattr(result, "truncated", False)
        if bool(truncated): return False, "truncated"
        safe = result.get("is_safe") if isinstance(result, dict) else getattr(result, "is_safe", None)
        if safe is not None and bool(safe): return True, "safe"
        if safe is not None and not bool(safe):
            segments = result.get("segments", []) if isinstance(result, dict) else (getattr(result, "segments", None) or [])
            labels = [str(x.get("name", "explicit")) for x in segments if isinstance(x, dict)]
            return False, "explicit: " + (", ".join(labels) or "explicit")
        return False, "unknown result"
    except Exception as exc:
        logger.exception("OpenModerate video screening failed")
        return False, f"سامانه بررسی محتوا در دسترس نبود؛ برای ایمنی ارسال نشد ({type(exc).__name__})."
''',
        "src/youtube_channels.py": '''import re\nfrom datetime import datetime\nfrom zoneinfo import ZoneInfo\nimport yt_dlp\nfrom src.downloader import _common_options\ndef _channel_url(reference: str) -> str:\n    value = reference.strip()\n    return value\ndef _extract_channel(reference: str, limit: int = 10) -> dict:\n    return {}\ndef resolve_channel(reference: str) -> dict:\n    return {}\nasync def _notify_owner(bot, text):\n    return None\n''',
        "requirements.txt": "aiogram==3.34.0\nyt-dlp[default]==2026.12.06\nmaxrubika==1.22.1\n",
        "requirements-rubika.txt": "openmoderate[video]==1.1.7\n",
        ".gitignore": "__pycache__/\n*.pyc\n",
        "README.md": "# Fixture\n",
        ".github/workflows/telegram-bot.yml": "name: old\n",
        ".github/workflows/youtube-download.yml": "name: old\n",
    }
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def run() -> None:
    # Regression for sparse repositories: .gitignore/README and the generated
    # workflow files are optional inputs and must be bootstrapped by the patcher.
    with tempfile.TemporaryDirectory(prefix="tlp-v331-sparse-") as directory:
        sparse_root = Path(directory)
        build_fixture(sparse_root)
        (sparse_root / ".gitignore").unlink()
        (sparse_root / "README.md").unlink()
        (sparse_root / ".github/workflows/telegram-bot.yml").unlink()
        (sparse_root / ".github/workflows/youtube-download.yml").unlink()
        original_root = patcher.ROOT
        patcher.ROOT = sparse_root
        try:
            patcher.main()
        finally:
            patcher.ROOT = original_root
        generated_ignore = (sparse_root / ".gitignore").read_text(encoding="utf-8")
        generated_readme = (sparse_root / "README.md").read_text(encoding="utf-8")
        assert "library/*" in generated_ignore and ".env" in generated_ignore
        assert "نسخه ۳.۳" in generated_readme
        assert (sparse_root / ".github/workflows/telegram-bot.yml").is_file()
        assert (sparse_root / ".github/workflows/youtube-download.yml").is_file()

    with tempfile.TemporaryDirectory(prefix="tlp-v33-test-") as directory:
        root = Path(directory)
        build_fixture(root)
        original_root = patcher.ROOT
        patcher.ROOT = root
        try:
            patcher.main()
            # The updater must be idempotent.
            patcher.main()
        finally:
            patcher.ROOT = original_root

        rubika = (root / "src/rubika.py").read_text(encoding="utf-8")
        assert "url=upload_url" not in rubika
        assert "file_type=file_type" in rubika
        assert "bot.upload_file" in rubika
        assert "bot.send_file" in rubika and "file_id=file_id" in rubika
        assert 'if media_type == "video":' in rubika
        assert 'and not bool(request.get("is_owner", False))' not in rubika
        assert "_rubika_error_for_user(exc)" in rubika

        moderation = (root / "src/moderation.py").read_text(encoding="utf-8")
        assert "OpenModerate failure detail:" in moderation
        assert "جزئیات:" in moderation

        # Exercise moderation policy: safe passes, explicit content blocks, and errors fail closed with details.
        moderation_tree = ast.parse(moderation)
        moderation_func = next(node for node in moderation_tree.body if isinstance(node, ast.FunctionDef) and node.name == "moderate_video_file")
        moderation_ns = {"Path": Path, "os": os, "logger": logging.getLogger("moderation-test"), "_moderator": lambda: None}
        exec(compile(ast.Module(body=[moderation_func], type_ignores=[]), "moderation_helper", "exec"), moderation_ns)
        class SafeResult:
            is_safe = True
            truncated = False
            segments = []
        class UnsafeResult:
            is_safe = False
            truncated = False
            segments = [{"name": "nudity"}]
        class FakeModerator:
            def __init__(self, result=None, error=None): self.result, self.error = result, error
            def analyze_video(self, *args, **kwargs):
                if self.error: raise self.error
                return self.result
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "sample.mp4"
            video.write_bytes(b"video")
            moderation_ns["_moderator"] = lambda: FakeModerator(SafeResult())
            assert moderation_ns["moderate_video_file"](video)[0] is True
            moderation_ns["_moderator"] = lambda: FakeModerator(UnsafeResult())
            allowed, explanation = moderation_ns["moderate_video_file"](video)
            assert allowed is False and "nudity" in explanation
            moderation_ns["_moderator"] = lambda: FakeModerator(error=RuntimeError("missing model weight shard"))
            old_disable = logging.root.manager.disable
            logging.disable(logging.CRITICAL)
            try:
                allowed, explanation = moderation_ns["moderate_video_file"](video)
            finally:
                logging.disable(old_disable)
            assert allowed is False and "missing model weight shard" in explanation

        channels = (root / "src/youtube_channels.py").read_text(encoding="utf-8")
        assert '"barbariio": "UC5Mh7pyEugsGMEXvtz2cMCw"' in channels
        assert "_rss_channel_entries" in channels
        assert '"watch_baseline_version": 3' in channels

        for source in (root / "src").glob("*.py"):
            py_compile.compile(str(source), doraise=True)

        # Exercise the upload helper against the documented MAXRubika signature.
        rubika_tree = ast.parse(rubika)
        wanted = {
            "_is_transient_rubika_upload_error",
            "_safe_rubika_exception_detail",
            "_rubika_error_for_user",
            "_upload_rubika_file_id",
            "_send_uploaded_rubika_media",
        }
        nodes = [node for node in rubika_tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted]
        async def call_api(target, *args, **kwargs):
            value = target(*args, **kwargs)
            return await value if inspect.isawaitable(value) else value
        namespace = {
            "asyncio": asyncio, "os": os, "Path": Path, "logger": logging.getLogger("rubika-test"),
            "friendly_download_error": lambda exc: str(exc), "_call_api": call_api,
            "_TRANSIENT_RUBIKA_UPLOAD_MARKERS": ("server_error", "timeout", "badgateway"),
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "rubika_helpers", "exec"), namespace)
        class FakeRubikaBot:
            def __init__(self): self.upload_args = None; self.send_args = None; self.upload_attempts = 0
            async def upload_file(self, file=None, base64=None, file_name=None, file_type=None):
                self.upload_attempts += 1
                self.upload_args = {"file": file, "file_name": file_name, "file_type": file_type}
                if self.upload_attempts == 1:
                    raise RuntimeError('{"status":"SERVER_ERROR"}')
                return "uploaded-file-id"
            async def send_file(self, chat_id, file=None, file_type="File", text=None, file_id=None, file_name=None):
                self.send_args = {"chat_id": chat_id, "file": file, "file_id": file_id, "file_type": file_type, "text": text, "file_name": file_name}
                return {"status": "OK"}
        async def exercise_upload():
            bot = FakeRubikaBot()
            with tempfile.TemporaryDirectory() as temporary:
                video = Path(temporary) / "sample.mp4"
                video.write_bytes(b"non-empty test video")
                pending = {}
                original_sleep = asyncio.sleep
                async def no_sleep(_seconds): return None
                asyncio.sleep = no_sleep
                try:
                    file_id = await namespace["_upload_rubika_file_id"](bot, video, "Video", pending)
                finally:
                    asyncio.sleep = original_sleep
                await namespace["_send_uploaded_rubika_media"](bot, "b0testchat", file_id, "Video", video.name, "caption")
                assert file_id == "uploaded-file-id"
                assert bot.upload_args == {"file": str(video), "file_name": "sample.mp4", "file_type": "Video"}
                assert bot.upload_attempts == 2
                assert bot.send_args["file_id"] == file_id and bot.send_args["file"] is None
                assert "rubika_uploaded_file_id" in pending
        asyncio.run(exercise_upload())

        # Confirm @barbariio resolves through its stable UC ID and RSS fallback.
        channels = (root / "src/youtube_channels.py").read_text(encoding="utf-8")
        channel_tree = ast.parse(channels)
        channel_names = {"_parse_channel_reference", "_channel_url", "_extract_channel"}
        channel_nodes = [node for node in channel_tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in channel_names]
        channel_ns = {"re": re, "yt_dlp": types.SimpleNamespace(), "_common_options": lambda: {},
                      "datetime": __import__("datetime").datetime, "ZoneInfo": __import__("zoneinfo").ZoneInfo,
                      "_KNOWN_HANDLE_CHANNEL_IDS": {"barbariio": "UC5Mh7pyEugsGMEXvtz2cMCw"},
                      "_rss_channel_entries": lambda channel_id, limit: [{"id": "new-video", "title": "Latest", "channel_id": channel_id}],
                      "logger": logging.getLogger("channels-test")}
        exec(compile(ast.Module(body=channel_nodes, type_ignores=[]), "channel_helpers", "exec"), channel_ns)
        assert channel_ns["_parse_channel_reference"]("@barbariio") == (None, "barbariio")
        assert channel_ns["_channel_url"]("https://www.youtube.com/@barbariio") == "https://www.youtube.com/@barbariio/videos"
        snapshot = channel_ns["_extract_channel"]("@barbariio", 10)
        assert snapshot["channel_id"] == "UC5Mh7pyEugsGMEXvtz2cMCw"
        assert snapshot["entries"][0]["id"] == "new-video"

        telegram_workflow = (root / ".github/workflows/telegram-bot.yml").read_text(encoding="utf-8")
        download_workflow = (root / ".github/workflows/youtube-download.yml").read_text(encoding="utf-8")
        assert "library/venv-bot" in telegram_workflow
        assert "library/venv-download" in download_workflow
        assert "cache/save@v4" in telegram_workflow
        assert "ذخیره فوری کتابخانه‌های پایه در library" in telegram_workflow
        assert "ذخیره فوری OpenModerate و کتابخانه‌های روبیکا در library" in telegram_workflow
        assert telegram_workflow.index("- name: ذخیره فوری کتابخانه‌های پایه در library") > telegram_workflow.index("- name: بررسی نسخه‌های اصلی و نصب فقط در صورت نیاز")
        assert telegram_workflow.index("- name: ذخیره فوری OpenModerate و کتابخانه‌های روبیکا در library") > telegram_workflow.index("- name: نصب OpenModerate و وابستگی‌های روبیکا فقط در صورت نیاز")
        assert 'if [ "$READY" = true ]' in telegram_workflow
        assert "Moderator" in telegram_workflow and "analyze_video" in telegram_workflow
        assert "library/bin/ffmpeg" in telegram_workflow
        assert "library/bin/deno" in download_workflow
        assert "FFmpeg روی Runner موجود است" in download_workflow
        assert "FFmpeg روی Runner موجود است" in telegram_workflow
        assert "data/users.db" in telegram_workflow
        assert "library/bin/.ffmpeg-version" in telegram_workflow and "library/bin/.ffprobe-version" in telegram_workflow
        assert "library/bin/.deno-version" in telegram_workflow
        ignore = (root / ".gitignore").read_text(encoding="utf-8")
        assert "library/*" in ignore and "!library/README.md" in ignore

    print("v3.3 updater smoke tests passed")


if __name__ == "__main__":
    run()
