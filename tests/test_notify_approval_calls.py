"""The Telegram calls bin/deploy's approval uses (TKT-232, ADR-0016): sendMessage with buttons, getMe, getUpdates,
answerCallbackQuery and editMessageText in lesto/notify/telegram.py, against tests/fake_telegram.py on 127.0.0.1.
The real Telegram API is never called and the token is an obviously fake one.
"""
import contextlib
import socket
import sys
import unittest

from fake_telegram import FakeTelegram
from harness import ROOT

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lesto.notify import telegram  # noqa: E402

TOKEN = "123456:TEST-fake-token_not-a-real-one"
KEYBOARD = {"inline_keyboard": [[{"text": "Approve", "callback_data": "ok:abc"},
                                 {"text": "Reject", "callback_data": "no:abc"}]]}


def closed_port():
    with contextlib.closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ApprovalCalls(unittest.TestCase):
    def fake(self, **kw):
        fake = FakeTelegram(**kw).start()
        self.addCleanup(fake.stop)
        return fake

    def test_send_with_buttons_returns_the_message_id(self):
        fake = self.fake()
        prompts = []
        fake.on_prompt = prompts.append
        first = telegram.send(TOKEN, "100", "plain", api_base=fake.url)
        r = telegram.send(TOKEN, "100", "Deploy?", api_base=fake.url, reply_markup=KEYBOARD)
        self.assertEqual((first.ok, first.message_id, r.ok, r.message_id), (True, 1, True, 2))
        self.assertEqual(fake.requests[0]["body"], {"chat_id": "100", "text": "plain"}, "no reply_markup unless given")
        self.assertEqual(fake.requests[1]["body"], {"chat_id": "100", "text": "Deploy?", "reply_markup": KEYBOARD})
        self.assertEqual(prompts, [{"chat_id": "100", "message_id": 2, "text": "Deploy?",
                                    "buttons": {"Approve": "ok:abc", "Reject": "no:abc"}}])
        failed = telegram.send(TOKEN, "100", "x", api_base=f"http://127.0.0.1:{closed_port()}")
        self.assertEqual((failed.ok, failed.message_id), (False, None))

    def test_get_me(self):
        fake = self.fake()
        r = telegram.get_me(TOKEN, api_base=fake.url)
        self.assertEqual((r.ok, r.status, r.result["username"]), (True, 200, "fake_lesto_bot"))
        self.assertEqual(fake.requests[0]["path"], f"/bot{TOKEN}/getMe")
        fake.fail("getMe", 401, 404)
        for _ in range(2):
            r = telegram.get_me(TOKEN, api_base=fake.url)
            self.assertEqual((r.ok, r.token_rejected, r.conflict), (False, True, False))

    def test_get_updates_long_polls_for_callbacks_and_confirms_by_offset(self):
        fake = self.fake()
        r = telegram.get_updates(TOKEN, api_base=fake.url, poll=3)
        self.assertEqual((r.ok, r.result), (True, []))
        self.assertEqual(fake.polls, [{"offset": None, "timeout": 3, "allowed_updates": ["callback_query"]}])
        first = fake.tap("100", "ok:abc", message_id=7)
        second = fake.push({"message": {"text": "hello"}})
        later = fake.tap("100", "no:abc", message_id=7, from_id=555, after=1)
        r = telegram.get_updates(TOKEN, api_base=fake.url, poll=0)
        self.assertEqual([u["update_id"] for u in r.result], [first, second])
        query = r.result[0]["callback_query"]
        self.assertEqual((query["from"]["id"], query["message"]["chat"]["id"], query["message"]["message_id"],
                          query["data"]), (100, 100, 7, "ok:abc"))
        r = telegram.get_updates(TOKEN, second + 1, api_base=fake.url, poll=0)   # confirms both, `later` is due now
        self.assertEqual([u["update_id"] for u in r.result], [later])
        self.assertEqual(r.result[0]["callback_query"]["from"]["id"], 555)
        self.assertEqual(fake.polls[-1]["offset"], second + 1)
        r = telegram.get_updates(TOKEN, later + 1, api_base=fake.url, poll=0)
        self.assertEqual(r.result, [])

    def test_get_updates_failures(self):
        fake = self.fake()
        fake.fail("getUpdates", 409, 401, (429, 7), 502, "drop")
        r = telegram.get_updates(TOKEN, api_base=fake.url, poll=0)
        self.assertEqual((r.ok, r.conflict, r.status), (False, True, 409))
        self.assertIn("webhook is active", r.detail)
        r = telegram.get_updates(TOKEN, api_base=fake.url, poll=0)
        self.assertEqual((r.ok, r.token_rejected), (False, True))
        r = telegram.get_updates(TOKEN, api_base=fake.url, poll=0)
        self.assertEqual((r.ok, r.retry_after, r.status), (False, 7.0, 429))
        r = telegram.get_updates(TOKEN, api_base=fake.url, poll=0)
        self.assertEqual((r.ok, r.status, r.retry_after, r.conflict, r.token_rejected),
                         (False, 502, None, False, False))
        r = telegram.get_updates(TOKEN, api_base=fake.url, poll=0)   # the connection closed without an answer
        self.assertEqual((r.ok, r.status, r.result), (False, None, None))
        r = telegram.get_updates(TOKEN, api_base=f"http://127.0.0.1:{closed_port()}", poll=0)
        self.assertEqual((r.ok, r.status, r.detail), (False, None, "URLError"))
        r = telegram.get_updates(TOKEN, api_base="https://api.telegram.org.evil.example", poll=0)
        self.assertEqual((r.ok, r.detail), (False, "refused: not the Telegram API"))

    def test_answer_callback_and_edit_message(self):
        fake = self.fake()
        self.assertTrue(telegram.answer_callback(TOKEN, "cq1", "Approved", api_base=fake.url).ok)
        self.assertTrue(telegram.answer_callback(TOKEN, "cq2", api_base=fake.url).ok)
        self.assertEqual(fake.answers, [{"callback_query_id": "cq1", "text": "Approved"},
                                        {"callback_query_id": "cq2", "text": None}])
        self.assertTrue(telegram.edit_message(TOKEN, "100", 7, "Approved 14:21 UTC", api_base=fake.url).ok)
        self.assertEqual(fake.edits, [{"chat_id": "100", "message_id": 7, "text": "Approved 14:21 UTC",
                                       "reply_markup": {"inline_keyboard": []}}], "the buttons are removed")
        fake.fail("editMessageText", 400)
        r = telegram.edit_message(TOKEN, "100", 7, "x", api_base=fake.url)
        self.assertEqual((r.ok, r.status), (False, 400))

    def test_the_token_never_leaves_in_a_detail(self):
        """A worst-case receiver quotes the request URL in every error; no result's detail may hold the token."""
        fake = self.fake(echo_path=True)
        for method in ("getMe", "getUpdates", "answerCallbackQuery", "editMessageText"):
            fake.fail(method, 400)
        results = [telegram.get_me(TOKEN, api_base=fake.url), telegram.get_updates(TOKEN, api_base=fake.url, poll=0),
                   telegram.answer_callback(TOKEN, "cq1", api_base=fake.url),
                   telegram.edit_message(TOKEN, "100", 7, "x", api_base=fake.url),
                   telegram.get_me(TOKEN, api_base=f"http://127.0.0.1:{closed_port()}")]
        for r in results:
            self.assertFalse(r.ok)
            self.assertNotIn(TOKEN, r.detail)
            self.assertNotIn("TEST-fake-token", repr(r))
        self.assertIn("[token]", results[0].detail)


if __name__ == "__main__":
    unittest.main()
