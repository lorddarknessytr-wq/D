from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("fix_unavailable_channel_videos.py")
spec = importlib.util.spec_from_file_location("channel_skip_patcher", SCRIPT)
module = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(module)


class UnavailableVideoClassifierTests(unittest.TestCase):
    def test_specific_unavailable_error_is_skipped(self):
        self.assertTrue(module._is_permanently_unavailable_video_error(
            "ERROR: [youtube] SAAhucI4pbk: Video unavailable. This content isn’t available."
        ))

    def test_private_and_removed_errors_are_skipped(self):
        self.assertTrue(module._is_permanently_unavailable_video_error("This is a private video"))
        self.assertTrue(module._is_permanently_unavailable_video_error("This video has been removed"))

    def test_transient_errors_are_not_skipped(self):
        for error in (
            "HTTP Error 403: Forbidden",
            "HTTP Error 429: Too Many Requests",
            "Server disconnected",
            "The read operation timed out",
        ):
            with self.subTest(error=error):
                self.assertFalse(module._is_permanently_unavailable_video_error(error))

    def test_patcher_is_idempotent_and_syntax_safe(self):
        original = '''from __future__ import annotations\nfrom aiogram import Bot\nimport asyncio, logging, os, tempfile\nfrom datetime import datetime\nfrom zoneinfo import ZoneInfo\nfrom aiogram import html\n\ndef _notify_owner(bot, text):\n    pass\n\nasync def _poll_channels_once_unlocked(bot: Bot) -> None:\n    raise RuntimeError("old")\n\nasync def poll_channels_once(bot: Bot) -> None:\n    pass\n'''
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "youtube_channels.py"
            path.write_text(original, encoding="utf-8")
            self.assertTrue(module.patch_source(path))
            patched = path.read_text(encoding="utf-8")
            compile(patched, str(path), "exec")
            self.assertIn("_is_permanently_unavailable_video_error", patched)
            self.assertFalse(module.patch_source(path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
