# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from contextlib import closing
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from .jar_conversation import JarConversation
from .main import Bot
from .personal_intake import PersonalIntake
from .providers import ProviderError


class JarConversationTest(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.telegram = Mock()
        self.worker = Bot(self.telegram, None, None, Path(work.name), 10)
        self.addCleanup(self.worker.db.close)
        self.jar = JarConversation(self.telegram, Mock(), 99, db=self.worker.db, owner=10)
        self.worker.jar_conversation = self.jar

    def update(self, text, *, user=20, chat_type="private", reply=None, stamp=1000, message_id=1):
        message = {"chat": {"type": chat_type, "id": user}, "from": {"id": user}, "date": stamp, "text": text,
                   "message_id": message_id}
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
            self.assertNotRegex(reply["text"], "промышленн|Серге")
            self.assertIn(f"банка №{int(code[-4:])}", reply["text"])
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

    @patch("bot.jar_conversation.request", side_effect=ProviderError("Product.rich QR", 503))
    def test_verified_jar_starts_for_a_new_buyer_without_waiting_for_registry(self, request):
        self.worker.jar_conversation = JarConversation(
            self.telegram, Mock(), 99, db=self.worker.db, verified_codes="GR110001, GR110002, GR110000, typo",
        )
        for buyer, code in ((20, "GR110001"), (30, "GR110002")):
            self.worker.process_update(self.update(f"/start {code}", user=buyer))
            self.assertIn(f"Это банка №{int(code[-4:])}", self.telegram.api.call_args.args[1]["text"])
        self.worker.process_update(self.update("/start GR110000", user=40))
        self.assertIn("не нашла", self.telegram.message.call_args.args[1])
        request.assert_not_called()

    @patch("bot.jar_conversation.monotonic", return_value=100)
    @patch("bot.jar_conversation.request")
    def test_registry_only_caches_successful_matches_up_to_expiry(self, request, clock):
        code = "GR110003"
        data = {"ok": True, "code": code, "found": False}
        request.return_value.json.return_value = data
        self.assertFalse(self.jar.registered(code))
        data["found"] = True
        self.assertTrue(self.jar.registered(code))
        self.assertTrue(self.jar.registered(code))
        self.assertEqual(request.call_count, 2)
        clock.return_value += 15 * 60
        data["found"] = False
        self.assertFalse(self.jar.registered(code))
        self.assertEqual(request.call_count, 3)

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

    @patch("bot.jar_conversation.request")
    def test_family_order_collects_delivery_and_reports_sbp_without_confirming_receipt(self, request):
        code = "GR110001"
        phone = "+70000000000"
        self.jar.sbp_phone = phone
        request.return_value.json.return_value = {"ok": True, "code": code, "found": True}
        self.worker.process_update(self.update(f"/start {code}"))
        self.worker.process_update(self.update("Готов оплатить", message_id=2))
        self.assertNotIn(phone, self.telegram.api.call_args.args[1]["text"])
        self.worker.process_update(self.update("Как купить?", message_id=3))
        guidance = self.telegram.api.call_args.args[1]["text"]
        for value in ("21 банке", "200 ₽", "4 200 ₽", "детей", "На сколько человек"):
            self.assertIn(value, guidance)
        self.worker.process_update(self.update("На двоих", message_id=4))
        prompt = self.telegram.api.call_args.args[1]["text"]
        self.assertIn("Куда доставить?", prompt)
        self.assertIn("Марк получит", prompt)
        self.worker.process_update(self.update("Готов оплатить", message_id=5))
        self.assertEqual(self.telegram.api.call_args.args[1]["text"], prompt)
        self.worker.process_update(self.update("Москва", message_id=6))
        self.assertEqual(self.telegram.api.call_args.args[1]["text"], prompt)
        self.assertFalse(self.worker.db.execute("SELECT id FROM granola_requests").fetchall())
        order = self.update("Москва, Тестовая улица, 100", message_id=7)
        order["message"]["from"]["username"] = "ExampleCustomer"
        self.worker.process_update(order)
        confirmation = self.telegram.api.call_args.args[1]["text"]
        self.worker.process_update(order)
        self.assertEqual(self.telegram.api.call_args.args[1]["text"], confirmation)
        self.assertIn("банок: 42", confirmation)
        self.assertIn("8 400 ₽", confirmation)
        self.assertIn("Готовы оплатить?", confirmation)
        self.assertNotIn(phone, confirmation)
        saved = self.worker.db.execute("SELECT buyer, packs, jar_code FROM granola_requests").fetchall()
        self.assertEqual(saved, [(20, 2, code)])
        self.worker.process_update(self.update("Да, готов оплатить", message_id=8))
        instructions = self.telegram.api.call_args.args[1]["text"]
        for value in (phone, "8 400 ₽", "Марку Малиновскому", "СБП"):
            self.assertIn(value, instructions)
        self.assertIsNone(self.worker.db.execute("SELECT payment_reported FROM granola_delivery").fetchone()[0])
        self.worker.process_update(self.update("Перевёл 8 400 ₽", message_id=9, stamp=1008))
        self.assertIn("Марк проверит поступление", self.telegram.api.call_args.args[1]["text"])
        self.assertEqual(self.worker.db.execute("SELECT payment_reported FROM granola_delivery").fetchone(), (1008,))

        self.worker.process_update(self.update("/granola_orders", message_id=10))
        self.assertNotIn("ExampleCustomer", self.telegram.api.call_args.args[1]["text"])
        admin = self.update("/granola_orders " + code, user=10)
        self.assertTrue(self.worker.accepts_personal_update(admin, 999))
        self.worker.process_update(admin)
        self.assertIn("@ExampleCustomer", self.telegram.message.call_args.args[1])
        self.assertIn(code, self.telegram.message.call_args.args[1])
        self.assertIn("Москва, Тестовая улица, 100", self.telegram.message.call_args.args[1])
        self.assertIn("клиент сообщил о переводе", self.telegram.message.call_args.args[1])

    @patch("bot.jar_conversation.request")
    def test_qr_context_survives_restart_and_accepts_unthreaded_updates_in_queue(self, request):
        code = "GR110001"
        request.return_value.json.return_value = {"ok": True, "code": code, "found": True}
        start = self.update(f"/start {code}", message_id=1)
        cart = self.update("Как заказать?", message_id=2)
        cart["update_id"] = 2
        unrelated = self.update("Что я ел на завтрак?", message_id=3)
        unrelated["update_id"] = 3
        intake = PersonalIntake(self.worker, 999, None, lambda error: False)
        with closing(sqlite3.connect(self.worker.directory / "bot.sqlite")) as other:
            other.execute("CREATE TABLE personal_intake (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            intake._store(other, [start, cart])
            intake._store(other, [unrelated])
            self.assertEqual(other.execute("SELECT id FROM personal_intake ORDER BY id").fetchall(), [(1,), (2,), (3,)])
            self.worker.process_update(start)
            replacement = JarConversation(self.telegram, Mock(), 99, db=other, owner=10)
            self.assertEqual(replacement.code(cart["message"]), code)
            self.worker.process_update(cart)
            self.assertIn("На сколько человек", self.telegram.api.call_args.args[1]["text"])
            self.assertIsNone(self.worker.feedback_chat(unrelated))
            self.worker.process_update(unrelated)
            self.assertIn("Напишите, на сколько человек", self.telegram.api.call_args.args[1]["text"])
            self.assertEqual(request.call_count, 1)

    @patch("bot.jar_conversation.request")
    def test_owner_view_includes_existing_orders_without_delivery(self, request):
        with self.worker.db:
            self.worker.db.execute("""
                INSERT INTO granola_requests (buyer, jar_code, packs, message_id, submitted)
                VALUES (20, 'GR110001', 1, 5, 1000)
            """)
        self.worker.process_update(self.update("/granola_orders", user=10))
        self.assertIn("GR110001 · Telegram ID 20 · наборов: 1 · 4 200 ₽", self.telegram.message.call_args.args[1])
        request.assert_not_called()

    @patch("bot.jar_conversation.request")
    def test_nutrition_founder_and_configured_subscription(self, request):
        code = "GR110002"
        self.jar.channel_url = "https://t.me/ExampleChannel"
        request.return_value.json.return_value = {"ok": True, "code": code, "found": True}
        self.worker.process_update(self.update(f"/start {code}"))
        start = self.telegram.api.call_args.args[1]["text"]
        self.assertIn("https://t.me/ExampleChannel", start)
        self.assertIn("В благодарность основателю бренда Марку Малиновскому", start)
        reply = {"from": {"id": 99}, "text": start}
        self.worker.process_update(self.update("Сколько сахара?", reply=reply))
        self.assertIn("13,8 г", self.telegram.api.call_args.args[1]["text"])
        self.worker.process_update(self.update("Кто основатель?", reply=reply))
        self.assertIn("Марк Малиновский", self.telegram.api.call_args.args[1]["text"])

    @patch("bot.jar_conversation.request")
    def test_explicit_contact_consent_limits_history_to_the_jar_and_owner(self, request):
        code = "GR110001"
        request.return_value.json.return_value = {"ok": True, "code": code, "found": True}
        self.worker.process_update(self.update(f"/start {code}"))
        reply = {"from": {"id": 99}, "text": self.telegram.api.call_args.args[1]["text"]}
        self.worker.process_update(self.update("Кто основатель?", reply=reply, stamp=1000, message_id=2))
        self.worker.process_update(self.update("Разрешаю связь", reply=reply, stamp=1001, message_id=3))
        question = self.update("Сколько сахара?", reply=reply, stamp=1002, message_id=4)
        self.worker.process_update(question)
        self.worker.process_update(question)
        command = f"/granola_history {code} 20"
        self.worker.process_update(self.update(command, user=20))
        self.assertIn("Здесь я отвечаю о вашей банке", self.telegram.api.call_args.args[1]["text"])
        self.worker.process_update(self.update(command, user=10))
        history = self.telegram.message.call_args_list
        self.assertEqual(len(history), 1)
        self.assertIn("Сколько сахара?", history[-1].args[1])
        self.assertNotIn("основатель", "\n".join(call.args[1] for call in history))
        revoke = self.update("Отзываю согласие", reply=reply, stamp=1003, message_id=5)
        self.worker.process_update(revoke)
        self.assertFalse(self.worker.db.execute("SELECT buyer FROM granola_contacts").fetchall())
        self.assertFalse(self.worker.db.execute("SELECT buyer FROM granola_conversations").fetchall())
