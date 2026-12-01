# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Condition
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from . import providers
from .diary_review import DiaryAudits, DiaryReviewer
from .main import Bot
from .providers import Telegram, TelegramAccessRevoked
from .test_tracker import FakeGoogle, NOW, event


class TelegramTypingTest(unittest.TestCase):
    interval = 0.015

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.condition = Condition()
        self.calls = []
        self.action_errors = []
        session = Mock()
        session.request.side_effect = self.request
        action_session = MagicMock()
        action_session.__enter__.return_value = action_session
        action_session.request.side_effect = self.request
        http = SimpleNamespace(Session=lambda: action_session, RequestException=OSError)
        self.enterContext(patch.dict(sys.modules, requests=http))
        self.assertGreater(providers.TYPING_INTERVAL, 0)
        self.assertLess(providers.TYPING_INTERVAL, 5)
        self.enterContext(patch.object(providers, "TYPING_INTERVAL", self.interval))
        self.telegram = Telegram(session, "synthetic-token", state_dir=self.directory)

    def request(self, method, url, **options):
        name = url.rsplit("/", 1)[-1]
        body = options.get("json", options.get("data", {}))
        self.assertEqual(method, "POST")
        with self.condition:
            self.calls.append((name, body))
            self.condition.notify_all()
            if name == "sendChatAction" and self.action_errors:
                status = self.action_errors.pop(0)
                data = {"ok": False, "error_code": status, "parameters": {"retry_after": 15}}
                return Mock(ok=False, status_code=status, json=Mock(return_value=data))
        result = True if name == "sendChatAction" else {
            "chat": {"id": body["chat_id"]}, "message_id": 1, "text": body.get("text", ""),
        }
        return Mock(ok=True, status_code=200, json=Mock(return_value={"ok": True, "result": result}))

    def wait_for_calls(self, count, timeout=1):
        with self.condition:
            return self.condition.wait_for(lambda: len(self.calls) >= count, timeout)

    def process(self, bot, **update):
        update["update_id"] = 41
        bot.receive([update])
        bot.process_update(update)

    def bot(self, sheets=None, model=None):
        bot = Bot(self.telegram, sheets, model, self.directory, 7, typing=self.telegram.typing)
        self.addCleanup(bot.db.close)
        return bot

    def test_diary_refreshes_while_reviewing_and_stops_before_post_delivery_audit(self):
        model, critic = Mock(), Mock()
        bot = self.bot(FakeGoogle(), model)
        bot.diary_recovery = True
        bot.diary_reviewer = DiaryReviewer(critic, "Review fixtures")
        bot.diary_audits = DiaryAudits(bot.db)
        request = {"chat_id": 7, "message_thread_id": 9, "action": "typing"}
        reply = "Записала 15 отжиманий."

        def prepare(*args):
            self.assertEqual(self.calls[0], ("sendChatAction", request))
            return {"decision": "record", "continues": False, "extracted": None, "message": "",
                    "events": [event("activity", action="Отжимание", quantity=15)]}

        def review(instructions, payload, schema):
            if payload["phase"] == "after_delivery":
                self.assertEqual(self.calls[-1][0], "sendMessage")
                self.assertFalse(self.wait_for_calls(len(self.calls) + 1, 4 * self.interval))
            else:
                self.assertTrue(self.wait_for_calls(len(self.calls) + 1))
                self.assertTrue(all(call == ("sendChatAction", request) for call in self.calls))
            return {"verdict": "accept", "feedback": "", "reply": reply}

        model.plan.side_effect = prepare
        critic.plan.side_effect = review
        self.process(bot, message={"chat": {"type": "private", "id": 7}, "from": {"id": 7}, "message_id": 41,
                                   "message_thread_id": 9, "date": int(NOW.timestamp()), "text": "Сделал 15 отжиманий"})
        self.assertEqual(bot.diary_audits.get(41), ("done", {}))
        self.assertEqual(critic.plan.call_count, 2)
        self.assertEqual(self.calls[-1][1]["text"], reply)

    def test_no_typing_for_group_edits_callbacks_or_mismatched_sender(self):
        bot = self.bot()
        bot.quiet_groups = Mock()
        group = {"from": {"id": 7}, "chat": {"id": -4, "type": "group"}, "text": "Сообщение"}
        private = {"from": {"id": 8}, "chat": {"id": 7, "type": "private"}, "text": "Сообщение"}
        unbound = {**private, "chat": {"id": 8, "type": "private"}}
        bot_sender = {**private, "from": {"id": 7, "is_bot": True}}
        service = {"from": {"id": 7}, "chat": {"id": 7, "type": "private"}, "pinned_message": {}}
        for update in ({"message": group}, {"edited_message": group}, {"callback_query": {"message": private}},
                       {"message": private}, {"message": unbound}, {"message": bot_sender}, {"message": service}):
            with self.subTest(update=update):
                self.process(bot, **update)
                self.assertEqual(self.calls, [])

    def test_unrelated_delivery_does_not_stop_refresh_until_matching_media_reply(self):
        with self.telegram.typing(7):
            self.telegram.message(8, "Другое сообщение")
            count = len(self.calls)
            self.assertTrue(self.wait_for_calls(count + 1))
            self.assertEqual(self.calls[-1], ("sendChatAction", {"chat_id": 7, "action": "typing"}))
            self.telegram.api("sendDocument", {"chat_id": 7}, files={"document": b"test"})
            self.assertFalse(self.wait_for_calls(len(self.calls) + 1, 4 * self.interval))
            self.assertEqual(self.calls[-1][0], "sendDocument")

    def test_handler_exception_stops_refresh(self):
        with self.assertRaisesRegex(ValueError, "synthetic"):
            with self.telegram.typing(7):
                self.assertTrue(self.wait_for_calls(2))
                raise ValueError("synthetic")
        self.assertFalse(self.wait_for_calls(len(self.calls) + 1, 4 * self.interval))

    def test_temporary_failure_retries_once_and_does_not_block_reply(self):
        self.action_errors = [503, 503]
        with self.telegram.typing(7):
            self.assertTrue(self.wait_for_calls(2))
            self.assertFalse(self.wait_for_calls(3, 4 * self.interval))
            self.telegram.message(7, "Ответ")
        self.assertEqual([method for method, _ in self.calls], ["sendChatAction", "sendChatAction", "sendMessage"])

    def test_refresh_resumes_after_one_temporary_failure(self):
        self.action_errors = [503]
        with self.telegram.typing(7):
            self.assertTrue(self.wait_for_calls(3))
            self.telegram.message(7, "Ответ")
        self.assertEqual(self.calls[-1][0], "sendMessage")

    def test_flood_wait_applies_to_typing_across_updates(self):
        self.action_errors = [429]
        for _ in range(2):
            with self.telegram.typing(7):
                self.telegram.message(7, "Ответ")
        self.assertEqual([method for method, _ in self.calls], ["sendChatAction", "sendMessage", "sendMessage"])

    def test_revoked_typing_access_holds_delivery_and_further_updates(self):
        self.action_errors = [401]
        with self.assertRaises(TelegramAccessRevoked):
            with self.telegram.typing(7):
                self.telegram.message(7, "Ответ")
        with self.assertRaises(TelegramAccessRevoked):
            self.telegram.message(7, "Второй ответ")
        self.assertEqual([method for method, _ in self.calls], ["sendChatAction"])
