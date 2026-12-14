import asyncio
import unittest

from src.callbacks import answer_callback_once, callback_ack_middleware


class FakeMessage:
    def __init__(self):
        self.sent = []

    async def answer(self, text):
        self.sent.append(text)


class FakeCallback:
    def __init__(self, callback_id="test-callback"):
        self.id = callback_id
        self.message = FakeMessage()
        self.answers = []
        self.fail = None

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))
        if self.fail:
            raise self.fail


class CallbackAckTests(unittest.TestCase):
    def test_middleware_acknowledges_before_handler(self):
        callback = FakeCallback("middleware-first")
        observed = []

        async def handler(event, data):
            observed.append(list(event.answers))
            return "done"

        result = asyncio.run(callback_ack_middleware(handler, callback, {}))
        self.assertEqual(result, "done")
        self.assertEqual(observed, [[("در حال انجام…", False)]])

    def test_late_success_is_not_sent_twice(self):
        callback = FakeCallback("once-only")

        async def run():
            await answer_callback_once(callback, "در حال انجام…")
            await answer_callback_once(callback, "ذخیره شد")

        asyncio.run(run())
        self.assertEqual(callback.answers, [("در حال انجام…", False)])
        self.assertEqual(callback.message.sent, [])

    def test_late_alert_becomes_chat_message(self):
        callback = FakeCallback("late-alert")

        async def run():
            await answer_callback_once(callback, "در حال انجام…")
            await answer_callback_once(callback, "حساب پیدا نشد", show_alert=True)

        asyncio.run(run())
        self.assertEqual(len(callback.answers), 1)
        self.assertEqual(callback.message.sent, ["⚠️ حساب پیدا نشد"])

    def test_expired_query_does_not_crash_handler(self):
        callback = FakeCallback("expired-query")
        callback.fail = RuntimeError("query is too old and response timeout expired")

        async def run():
            ok = await answer_callback_once(callback, "خطا", show_alert=True)
            return ok

        result = asyncio.run(run())
        self.assertFalse(result)
        self.assertEqual(callback.message.sent, ["⚠️ خطا"])


if __name__ == "__main__":
    unittest.main()
