#!/usr/bin/env python3
"""Offline smoke tests for TLP v3.6 Rubika keypad/delivery fixes."""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import logging
import re
from pathlib import Path
from types import SimpleNamespace

ROOT = Path.cwd()
SOURCE = ROOT / "src/rubika.py"
PATCHER = ROOT / "tools/apply_v3_6_rubika_delivery_fix.py"


def fail(message: str) -> None:
    raise AssertionError(message)


def load_patcher():
    spec = importlib.util.spec_from_file_location("tlp_v36_patcher", PATCHER)
    if spec is None or spec.loader is None:
        fail("could not load patcher")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def extract_nodes(source: str, names: set[str]):
    tree = ast.parse(source)
    nodes = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names:
            nodes.append(node)
    found = {node.name for node in nodes}
    if found != names:
        fail(f"missing AST nodes: {sorted(names - found)}")
    return nodes


def main() -> None:
    if not SOURCE.is_file():
        fail("run this test from repository root; src/rubika.py is missing")
    source = SOURCE.read_text(encoding="utf-8")
    compile(source, str(SOURCE), "exec")

    patcher = load_patcher()
    if patcher.patch_source(source) != source:
        fail("patcher is not idempotent after first application")

    # The caption must only contain title and duration; sizes remain on buttons.
    preview_start = source.index("async def _send_preview(")
    preview_end = source.index("def _rubika_join_settings(", preview_start)
    preview = source[preview_start:preview_end]
    if "کیفیت‌های واقعاً قابل دانلود" in preview or "MP3 {rate} kbps" in preview:
        fail("long quality list still appears in thumbnail caption")
    if 'lines = [f"**{title[:350]}**"]' not in preview or 'lines.append(f"مدت: {minutes}:{seconds:02d}")' not in preview:
        fail("compact preview title/duration caption is missing")

    namespace = {
        "re": re,
        "SUPPORTED_AUDIO_QUALITIES": (128, 320),
        "_PENDING": {},
        "logger": logging.getLogger("v36-smoke"),
        "_field": lambda event, name, default=None: event.get(name, default) if isinstance(event, dict) else getattr(event, name, default),
        "_find_plain_field": lambda node, name: (node.get(name), True) if isinstance(node, dict) and name in node else (None, False),
        "_event_user_id": lambda event: str(getattr(event, "author_id", "") or ""),
        "_download_choice": None,
        "_send_text": None,
    }
    calls: list[str] = []

    async def fake_download_choice(bot, event):
        calls.append(event.button_id)

    async def fake_send_text(bot, chat_id, text):
        calls.append("NOTICE:" + str(text))

    namespace["_download_choice"] = fake_download_choice
    namespace["_send_text"] = fake_send_text
    nodes = extract_nodes(source, {"_size_keyboard", "_handle_text_quality_fallback", "_EventButton", "_callback_button_id"})
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "rubika_helpers.py", "exec"), namespace)

    keyboard = namespace["_size_keyboard"](
        "abc123",
        {1080: "52 MB", 720: "32 MB", 240: "4 MB"},
        {128: "2 MB", 320: "4 MB"},
    )
    if not isinstance(keyboard, list) or keyboard != [
        [("1080p | 52 MB", "rbdl:v:abc123:1080", "Simple"), ("720p | 32 MB", "rbdl:v:abc123:720", "Simple")],
        [("240p | 4 MB", "rbdl:v:abc123:240", "Simple"), ("MP3 128 kbps | 2 MB", "rbdl:a:abc123:128", "Simple")],
        [("MP3 320 kbps | 4 MB", "rbdl:a:abc123:320", "Simple")],
    ]:
        fail(f"unexpected documented chat keypad: {keyboard!r}")

    namespace["_PENDING"]["abc123"] = {
        "chat_id": "b0-test-chat",
        "author_id": "u0-test-user",
        "sizes": {240: "4 MB", 360: "6 MB"},
        "audio_sizes": {128: "2 MB", 320: "4 MB"},
        "created": 100,
    }
    parser = namespace["_handle_text_quality_fallback"]

    async def check_parser():
        event = SimpleNamespace(chat_id="b0-test-chat", author_id="u0-test-user")
        assert await parser(None, event, "240p | 4 MB") is True
        assert calls[-1] == "rbdl:v:abc123:240"
        assert await parser(None, event, "MP3 128 kbps | 2 MB") is True
        assert calls[-1] == "rbdl:a:abc123:128"
        # Localized digits and absent author ID still resolve inside the same private chat.
        event_without_author = SimpleNamespace(chat_id="b0-test-chat", author_id=None)
        assert await parser(None, event_without_author, "۳۶۰p | ۶ MB") is True
        assert calls[-1] == "rbdl:v:abc123:360"

    asyncio.run(check_parser())

    callback_reader = namespace["_callback_button_id"]
    assert callback_reader({"update_type": "EventData", "event_data": {"button_id": "rbdl:v:abc123:720"}}) == "rbdl:v:abc123:720"
    assert callback_reader(SimpleNamespace(button_id="rbdl:a:abc123:128")) == "rbdl:a:abc123:128"

    # The update handler must not silently drop inline events or delay text selection.
    handler_start = source.index("    @bot.on_message()\n    async def message_handler")
    handler_end = source.index("\n\n    return bot", handler_start)
    handler = source[handler_start:handler_end]
    required = (
        'if inbound_button_id.startswith("rbdl:")',
        'if update_type in {"inlinemessage", "eventdata"}',
        'inbound_button_id = _callback_button_id(event)',
        'if text and await _handle_text_quality_fallback(bot, event, text):',
        'Rubika quality button received through on_message',
    )
    for item in required:
        if item not in handler:
            fail(f"message handler routing is missing: {item}")

    # Preserve the strict video moderation gate for every Rubika video, including owner jobs.
    choice_start = source.index("async def _download_choice(")
    choice_end = source.index("def _broadcast_confirmation_keypad(", choice_start)
    choice = source[choice_start:choice_end]
    if 'if media_type == "video":' not in choice or "moderate_video_file" not in choice:
        fail("video moderation gate missing")
    if 'media_type == "video" and not bool(request.get("is_owner"' in choice:
        fail("owner moderation bypass still exists")

    # Correct MAXRubika upload signature and send by file_id.
    upload_start = source.index("async def _upload_rubika_file_id(")
    upload_end = source.index("async def _download_choice(", upload_start)
    upload = source[upload_start:upload_end]
    if "bot.upload_file" not in upload or "file=str(file_path)" not in upload or "url=upload_url" in upload:
        fail("MAXRubika upload_file signature is not correct")
    if "file_id=file_id" not in upload or '"send_video"' not in upload or '"send_music"' not in upload:
        fail("media-specific send-by-file_id helpers missing")
    if '"server disconnected"' not in source:
        fail("transient server disconnect retry marker missing")
    start_rubika = source.index("def start_rubika_bot()")
    serve_start = source.index("        async def serve():", start_rubika)
    serve_end = source.index("\n\n        try:\n            asyncio.run(serve())", serve_start)
    serve = source[serve_start:serve_end]
    if "while True:" not in serve or "reconnecting in" not in serve or "asyncio.sleep(retry_delay)" not in serve:
        fail("Rubika polling auto-reconnect loop missing")
    if 'f"rbdl:v:{key}:{height}"' not in source or 'f"rbdl:a:{key}:{rate}"' not in source:
        fail("stable callback IDs missing from quality keypad")
    if '"event_data")' not in source or 'event_type=%s button_id=%s' not in source:
        fail("EventData callback routing diagnostics missing")

    print("TLP v3.6 Rubika delivery smoke tests passed")


if __name__ == "__main__":
    main()
