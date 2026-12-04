# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from .jar_conversation import JarConversation
from .main import Bot
from .providers import ProviderError


class JarConversationTest(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.telegram = Mock()
        self.worker = Bot(self.telegram, None, None, Path(work.name), 10)
        self.addCleanup(self.worker.db.close)
        self.jar = JarConversation(self.telegram, Mock(), 99)
        self.worker.jar_conversation = self.jar

    def update(self, text, *, user=20, chat_type="private", reply=None, stamp=1000):
        message = {"chat": {"type": chat_type, "id": user}, "from": {"id": user}, "date": stamp, "text": text}
        if reply is not None:
            message["reply_to_message"] = reply
        return {"update_id": 1, "message": message}

    @patch("bot.jar_conversation.request")
    def test_exact_starts_and_scoped_follow_up_use_jar_context(self, request):
        for code in ("GR110001", "GR110002"):
            request.return_value.json.return_value = {"ok": True, "code": code, "found": True}
            update = self.update(f"/start {code}")
            self.assertTrue(self.worker.accepts_personal_update(update, 999))
            self.assertIsNone(self.worker.feedback_chat(update))
            self.worker.process_update(update)
            self.assertEqual(request.call_args.kwargs["params"], {"lookup": code})
            reply = self.telegram.api.call_args.args[1]
            self.assertIn("Партия №1", reply["text"])
            self.assertNotRegex(reply["text"], "промышленн|Серге|Банка №")
            self.assertIn(code, reply["text"])
            self.assertTrue(reply["reply_markup"]["force_reply"])
            question = self.update("Какая это банка?", reply={"from": {"id": 99}, "text": reply["text"]})
            self.assertTrue(self.worker.accepts_personal_update(question, 999))
            self.worker.process_update(question)
            self.assertIn(f"https://product.rich/qr/{code}/", self.telegram.api.call_args.args[1]["text"])
            composition = self.update("Какой состав?", reply={"from": {"id": 99}, "text": reply["text"]})
            self.worker.process_update(composition)
            composition_reply = self.telegram.api.call_args.args[1]["text"]
            self.assertIn("Состав в процентах", composition_reply)
            self.assertIn(f"https://product.rich/qr/{code}/", composition_reply)

    @patch("bot.jar_conversation.request")
    def test_unknown_zero_and_mismatched_registry_result(self, request):
        request.return_value.json.return_value = {"ok": True, "code": "GR119999", "found": False}
        self.worker.process_update(self.update("/start GR119999"))
        self.telegram.message.assert_called_once()
        self.assertIn("не нашла", self.telegram.message.call_args.args[1])
        request.reset_mock()
        self.worker.process_update(self.update("/start GR110000"))
        request.assert_not_called()
        request.return_value.json.return_value = {"ok": True, "code": "GR110002", "found": True}
        self.worker.process_update(self.update("/start GR110001"))
        self.assertIn("недоступен", self.telegram.message.call_args.args[1])
        request.side_effect = ProviderError("Product.rich QR", 503)
        self.worker.process_update(self.update("/start GR110001"))
        self.assertIn("недоступен", self.telegram.message.call_args.args[1])
        self.telegram.api.assert_not_called()

    def test_existing_diary_and_closed_acceptance_remain_separate(self):
        start = self.update("/start GR110001")
        self.assertFalse(self.worker.accepts_personal_update(start, 999, "closed test"))
        self.assertFalse(self.worker.accepts_personal_update(start, 1001))
        old = self.update("/start GR020001")
        self.assertFalse(self.worker.accepts_personal_update(old, 999))
        self.assertFalse(self.worker.accepts_personal_update(self.update("/start GR110001", chat_type="group"), 999))
        spoof = self.update("Какая это банка?", reply={"from": {"id": 20}, "text": "Гранола Малиновская · GR110001\n"})
        self.assertFalse(self.worker.accepts_personal_update(spoof, 999))
        diary = self.update("Сегодня была йога", user=10)
        self.assertTrue(self.worker.accepts_personal_update(diary, 999))
        self.assertEqual(self.worker.feedback_chat(diary), 10)
