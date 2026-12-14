import sys
import types
import unittest

# The patch is copied into an existing D repository where src.owner exists.
# Stub just the owner resolver so these pure local tests also run standalone.
_owner_module = types.ModuleType("src.owner")
_owner_module.get_owner_chat_id = lambda: None
sys.modules.setdefault("src.owner", _owner_module)

from src.rubino_progress import render_progress


def test_progress_marks_completed_steps_and_current_percentage():
    rendered = render_progress(
        title="Sample #shorts",
        stages={"youtube_info": {"percent": 100}, "quality": {"percent": 100}},
        current_stage="download",
        percent=90,
        detail="درآوردن ویدیو از یوتیوب: 90%",
    )
    assert "✅ استخراج اطلاعات ویدیو از یوتیوب" in rendered
    assert "✅ انتخاب کیفیت ویدیو" in rendered
    assert "دانلود ویدیو از یوتیوب: 90%" in rendered
    assert "90%" in rendered


def test_queued_stage_is_visible_before_preparation_starts():
    rendered = render_progress(
        title="Queued video",
        stages={"queued": {"percent": 0}},
        current_stage="queued",
        percent=0,
        detail="در انتظار شروع GitHub Actions",
    )
    assert "در صف آماده‌سازی GitHub: 0%" in rendered
    assert "استخراج اطلاعات ویدیو از یوتیوب" in rendered


def test_final_progress_shows_all_completed_stages_and_links():
    rendered = render_progress(
        title="Published video",
        stages={
            "youtube_info": {"percent": 100},
            "quality": {"percent": 100},
            "download": {"percent": 100},
            "archive": {"percent": 100},
            "github_ready": {"percent": 100},
            "runflare_download": {"percent": 100},
            "rubino_preflight": {"percent": 100},
            "rubino_upload": {"percent": 95},
        },
        current_stage="complete",
        percent=100,
        detail="✅ Done",
        final={
            "github_url": "https://github.com/example/repo/blob/main/rubino/x.mp4",
            "rubino_url": "https://rubino.example/post/1",
            "youtube_url": "https://youtube.com/watch?v=abc",
            "quality": 1080,
            "publish_mode": "post",
            "date": "2026-12-13",
        },
    )
    assert "✅ انتشار و ثبت گزارش نهایی" in rendered
    assert "https://github.com/example/repo/blob/main/rubino/x.mp4" in rendered
    assert "https://rubino.example/post/1" in rendered


class SeedCursorTests(unittest.TestCase):
    def test_changed_seed_resets_last_video_cursor(self):
        from src.rubino_runtime import _reset_changed_seed_cursors
        state = {"channels": {"page1:UC123": {"seed_video_id": "old", "last_video_id": "already-newer", "last_scan": 999, "warned_seed_missing": True, "needs_manual_recovery": True}}}
        control = {"accounts": [{"id": "page1", "enabled": True, "channels": [{"channel_id": "UC123", "enabled": True, "seed_video_id": "new"}]}]}
        changed = _reset_changed_seed_cursors(state, control)
        self.assertTrue(changed)
        cursor = state["channels"]["page1:UC123"]
        self.assertEqual(cursor["seed_video_id"], "new")
        self.assertIsNone(cursor["last_video_id"])
        self.assertEqual(cursor["last_scan"], 0)
        self.assertFalse(cursor["warned_seed_missing"])
        self.assertFalse(cursor["needs_manual_recovery"])

    def test_same_seed_keeps_cursor(self):
        from src.rubino_runtime import _reset_changed_seed_cursors
        state = {"channels": {"page1:UC123": {"seed_video_id": "same", "last_video_id": "processed", "last_scan": 123}}}
        control = {"accounts": [{"id": "page1", "enabled": True, "channels": [{"channel_id": "UC123", "enabled": True, "seed_video_id": "same"}]}]}
        changed = _reset_changed_seed_cursors(state, control)
        self.assertFalse(changed)
        self.assertEqual(state["channels"]["page1:UC123"]["last_video_id"], "processed")


class HybridRubinoGuidTests(unittest.TestCase):
    def test_u0_guid_resolver_supports_sync_and_async_callers(self):
        import asyncio
        from src.rubino_runtime import _make_u0_compatible_method

        calls = []
        def original(self, username):
            calls.append(username)
            value = f"resolved:{username}"
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return value
            async def _value():
                return value
            return _value()

        class Dummy:
            pass

        Dummy.get_profile_id = _make_u0_compatible_method(original)
        instance = Dummy()
        guid = "u0HX1Sz07901499df6ccec8c8a2017e6"

        # Direct/synchronous call returns a normal string.
        self.assertEqual(instance.get_profile_id(guid), guid)

        # The same method called from an async MAXRubika method is awaitable.
        async def check_async():
            self.assertEqual(await instance.get_profile_id(guid), guid)
            self.assertEqual(await instance.get_profile_id("@page_name"), "resolved:@page_name")

        asyncio.run(check_async())
        self.assertEqual(calls, ["@page_name"])


class MaxRubikaPollingRecoveryTests(unittest.TestCase):
    def test_timeout_retries_instead_of_ending_poll_loop(self):
        import asyncio
        from unittest.mock import patch
        from src.rubino_runtime import _resilient_maxrubika_poll_loop

        class InvalidToken(Exception):
            pass

        maxrubika_mod = types.ModuleType("maxrubika")
        maxrubika_mod.__path__ = []
        bot_mod = types.ModuleType("maxrubika.bot")
        bot_mod.__path__ = []
        exceptions_mod = types.ModuleType("maxrubika.bot.exceptions")
        exceptions_mod.InvalidToken = InvalidToken
        calls = {"get_updates": 0, "sleep": []}

        class Registry:
            async def feed(self, event):
                return None

        class FakeBot:
            _registry = Registry()

            async def _clear_old_updates(self):
                return "start-offset"

            async def get_updates(self, offset_id, limit):
                calls["get_updates"] += 1
                if calls["get_updates"] == 1:
                    raise TimeoutError("network timeout")
                raise asyncio.CancelledError()

            def _parse_raw_update(self, raw):
                return raw

        async def fake_sleep(delay):
            calls["sleep"].append(delay)

        modules = {
            "maxrubika": maxrubika_mod,
            "maxrubika.bot": bot_mod,
            "maxrubika.bot.exceptions": exceptions_mod,
        }
        with patch.dict(sys.modules, modules), patch("asyncio.sleep", side_effect=fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(_resilient_maxrubika_poll_loop(FakeBot(), interval=0))

        self.assertEqual(calls["get_updates"], 2)
        self.assertEqual(calls["sleep"], [1])


def test_final_progress_includes_rubino_verification_stage():
    rendered = render_progress(
        title="Verified post",
        stages={
            "runflare_download": {"percent": 100},
            "rubino_preflight": {"percent": 100},
            "rubino_upload": {"percent": 100},
            "rubino_verify": {"percent": 100},
        },
        current_stage="complete",
        percent=100,
    )
    assert "✅ بررسی نهایی انتشار و جلوگیری از ارسال تکراری" in rendered


def test_retry_from_preflight_preserves_runflare_download_checkpoint():
    import asyncio
    from unittest.mock import AsyncMock
    from src import rubino_progress as progress

    class FakeBot:
        def __init__(self):
            self.edits = []
            self.sent = []
        async def send_message(self, chat_id, text, **kwargs):
            self.sent.append(text)
            return type("Sent", (), {"message_id": 10})()
        async def edit_message_text(self, **kwargs):
            self.edits.append(kwargs["text"])

    async def run():
        progress._MESSAGES.clear()
        progress._owner_id = lambda: 12345
        bot = FakeBot()
        await progress.update_job_progress(bot, "retry-job", "Retry", "runflare_download", 100, attempt=1, force=True)
        await progress.update_job_progress(bot, "retry-job", "Retry", "rubino_preflight", 40, attempt=1, force=True)
        await progress.update_job_progress(bot, "retry-job", "Retry", "rubino_preflight", 0, attempt=2, retry_from="rubino_preflight", force=True)
        assert bot.edits
        text = bot.edits[-1]
        assert "✅ دریافت فایل آماده از GitHub در Runflare" in text
        assert "🔄 بررسی صفحه روبینو قبل از انتشار: 0%" in text

    asyncio.run(run())
