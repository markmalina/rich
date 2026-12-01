# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .diary_review import DiaryAudits, DiaryReviewer, public_quantity_issue
from .main import Bot, MEDIA_RECEIVED
from .providers import ProviderError
from .receipt_table import HEADERS, RECEIPT_PLAN_SCHEMA
from .test_tracker import FakeGoogle, NOW, event


class DiaryReviewTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.sheets, self.telegram, self.model, self.critic = FakeGoogle(), Mock(), Mock(), Mock()
        self.bot = Bot(self.telegram, self.sheets, self.model, self.directory, 7)
        self.addCleanup(self.bot.db.close)
        self.bot.diary_recovery = True
        self.bot.diary_reviewer = DiaryReviewer(self.critic, "Review fixtures")
        self.bot.diary_audits = DiaryAudits(self.bot.db)
        read = self.sheets.read
        self.sheets.read = lambda area: ([["Прогулки записывать в километрах"]]
                                         if area == "'Манифест'!A7:D50" else read(area))
        self.telegram.message.side_effect = lambda chat, text: {
            "chat": {"id": chat}, "text": text, "message_id": self.telegram.message.call_count,
        }
        self.bot.agent_name = "Катрин"
        self.message = {"chat": {"id": 7}, "from": {"id": 7}, "message_id": 41,
                        "text": "Сделал 15 отжиманий", "date": int(NOW.timestamp())}

    @staticmethod
    def plan(quantity):
        return {"decision": "record", "continues": False, "extracted": None, "message": "",
                "events": [event("activity", action="Отжимание", quantity=quantity)]}

    def test_rejected_plan_gets_one_correction_and_reuses_confirmed_reply(self):
        self.model.plan.side_effect = [self.plan(10), self.plan(15)]
        reply = "Записала 15 отжиманий. Длительность оставила пустой."

        def verify_candidate(instructions, payload, schema):
            self.assertEqual(len(self.sheets.inbox), 1)
            self.assertEqual(payload["text"], self.message["text"])
            self.assertEqual(instructions.count("Прогулки записывать в километрах"), 1)
            if payload["phase"] == "after_delivery":
                self.assertEqual(payload["telegram_text"], reply)
                self.assertEqual(payload["stored_rows"][0]["quantity"], 15)
                return {"verdict": "accept", "feedback": "", "reply": ""}
            self.assertFalse(self.sheets.events)
            self.assertEqual(payload["planned_rows"][0]["duration_minutes"], "")
            if payload["planned_rows"][0]["quantity"] == 10:
                return {"verdict": "revise", "feedback": "В исходнике 15 отжиманий.", "reply": ""}
            return {"verdict": "accept", "feedback": "", "reply": reply}

        self.critic.plan.side_effect = verify_candidate
        self.bot.dispatch(41, self.message, NOW)
        self.bot.dispatch(41, self.message, NOW)

        self.assertEqual(self.model.plan.call_count, 2)
        self.assertEqual(self.critic.plan.call_count, 3)
        self.assertEqual(self.telegram.message.call_count, 1)
        self.assertEqual(self.model.plan.call_args.args[1]["review_feedback"], "В исходнике 15 отжиманий.")
        self.assertEqual([row[4] for row in self.sheets.events], [15])
        self.assertEqual(self.telegram.message.call_args.args, (7, reply))

    def test_quantity_note_requires_matching_visible_and_source_numbers_for_one_quantity(self):
        batch = SimpleNamespace(rows=[["", "", "", "Отжимание", 10, "повт."]])
        issue = {"draft_quantity": 10, "source_quantity": 15}
        self.assertIn("число 10, в твоём сообщении — 15.", public_quantity_issue(
            issue, {"transcript": "Сделал 15 отжиманий."}, batch))
        for text, candidate in [
                ("Сделал 15 отжиманий.", {**issue, "draft_quantity": 13}),
                ("Сделал 15 отжиманий.", {**issue, "source_quantity": 14}),
                ("Сделал 15 отжиманий.", {**issue, "source_quantity": "текст проверки"}),
                ("Сделал 15 отжиманий в 3 подхода.", issue),
                ("Делал отжимания 15 минут.", issue),
                ("Делал отжимания.", issue)]:
            with self.subTest(text=text, candidate=candidate):
                self.assertEqual(public_quantity_issue(candidate, {"text": text}, batch), "")

    def test_repeated_rejections_preserve_only_source_and_notify_developer(self):
        self.model.plan.return_value = self.plan(10)
        rejected = {"verdict": "revise", "feedback": "Число отличается.", "reply": ""}
        self.critic.plan.side_effect = [rejected, rejected, rejected, {"next_step": "contact_developer"}]
        self.bot.dispatch(41, self.message, NOW)
        self.assertEqual(self.critic.plan.call_count, 4)
        self.assertEqual(self.critic.plan.call_args.args[1]["phase"], "missing_reply")
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertFalse(self.sheets.events)
        self.assertIn("нужна проверка разработчика", self.telegram.message.call_args.args[1])
        self.assertEqual(self.telegram.message.call_args.args[0], 7)
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))

    def test_unavailable_critic_stops_before_writing_events(self):
        self.model.plan.return_value = self.plan(15)
        self.critic.plan.side_effect = ProviderError("OpenAI", 503)
        self.bot.dispatch(41, self.message, NOW)
        self.assertEqual(self.critic.plan.call_count, 2)
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertFalse(self.sheets.events)
        self.assertIn("проверка плана", self.telegram.message.call_args.args[1])

    def test_recovery_keeps_reviewed_reply_but_sends_it_only_after_readback(self):
        self.model.plan.return_value = self.plan(15)
        reply = "Записала 15 отжиманий в Дневник."
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": reply}
        original_read = self.sheets.read

        def drop_event_read(area):
            if area == "'События'!A2:O":
                raise ProviderError("Apps Script", "connection")
            return original_read(area)

        self.sheets.read = drop_event_read
        self.bot.dispatch(41, self.message, NOW)
        pending = self.bot.event_writes.find(7, 41)
        self.assertEqual(pending.confirmation, reply)
        self.assertNotIn(reply, self.telegram.message.call_args.args[1])
        self.sheets.read = original_read
        self.bot.event_writes.postpone(pending, 0)
        self.bot.reconcile_events(42)
        self.assertEqual(self.telegram.message.call_args.args[1], "Проверила запись после сбоя.\n" + reply)
        self.assertEqual(len(self.sheets.events), 1)
        self.assertEqual(self.critic.plan.call_count, 2)
        self.assertEqual(self.critic.plan.call_args.args[1]["phase"], "after_delivery")


    def test_post_delivery_rejection_repairs_exact_source_and_verifies_correction(self):
        self.model.plan.side_effect = [self.plan(10), self.plan(15)]
        first_reply = "Записала 10 отжиманий."
        correction = "Записала 15 отжиманий."

        def critic(instructions, payload, schema):
            if payload["phase"] == "before_write":
                amount = payload["planned_rows"][0]["quantity"]
                self.assertEqual([row[4] for row in self.sheets.events], [] if amount == 10 else [10])
                return {"verdict": "accept", "feedback": "", "reply": first_reply if amount == 10 else correction}
            if payload["stored_rows"][0]["quantity"] == 10:
                self.assertEqual(payload["telegram_text"], first_reply)
                return {"verdict": "revise", "feedback": "В исходнике 15 отжиманий.", "reply": ""}
            self.assertEqual(payload["telegram_text"], "Уточняю предыдущий ответ.\n" + correction)
            return {"verdict": "accept", "feedback": "", "reply": ""}

        self.critic.plan.side_effect = critic

        def replace(origin, before, after, fallback):
            self.assertEqual(origin, "tg-7-41")
            self.assertEqual(before, self.sheets.events)
            self.assertEqual(len(after), 1)
            self.sheets.events[:] = after
            # The bridge applied the change, then its HTTP response was lost.
            raise ProviderError("Apps Script", "connection")

        self.sheets.replace_diary_events = Mock(side_effect=replace)
        self.bot.dispatch(41, self.message, NOW)
        self.assertEqual([row[4] for row in self.sheets.events], [15])
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertEqual(self.telegram.message.call_count, 2)
        self.assertEqual(self.critic.plan.call_count, 4)
        self.sheets.replace_diary_events.assert_called_once()
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))

    def test_telegram_receipt_mismatch_repairs_reply_with_same_rows(self):
        self.model.plan.return_value = self.plan(15)
        good = "Записала 15 отжиманий."
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": good}
        self.telegram.message.side_effect = [
            {"chat": {"id": 7}, "text": "Записала 10 отжиманий.", "message_id": 1},
            {"chat": {"id": 7}, "text": "Уточняю предыдущий ответ.\n" + good, "message_id": 2},
        ]
        self.sheets.replace_diary_events = Mock()
        self.bot.dispatch(41, self.message, NOW)
        self.sheets.replace_diary_events.assert_not_called()
        self.assertEqual(self.model.plan.call_count, 2)
        self.assertEqual([row[4] for row in self.sheets.events], [15])
        self.assertEqual(self.telegram.message.call_count, 2)
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))

    def test_exhausted_post_delivery_repair_notifies_developer_without_false_confirmation(self):
        self.model.plan.side_effect = [self.plan(10), self.plan(15)]
        self.critic.plan.side_effect = [
            {"verdict": "accept", "feedback": "", "reply": "Записала 10 отжиманий."},
            {"verdict": "revise", "feedback": "Должно быть 15.", "reply": ""},
            {"verdict": "accept", "feedback": "", "reply": "Записала 15 отжиманий."},
        ]
        self.sheets.replace_diary_events = Mock(side_effect=ProviderError("Apps Script", "unsupported operation"))
        self.bot.dispatch(41, self.message, NOW)
        self.bot.dispatch(41, self.message, NOW)
        self.assertEqual([row[4] for row in self.sheets.events], [10])
        self.assertEqual(self.telegram.message.call_count, 2)
        self.assertIn("исправление записи", self.telegram.message.call_args.args[1])
        self.assertNotIn("Записала 15", self.telegram.message.call_args.args[1])
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))

    def test_restart_after_receipt_resumes_audit_without_resending(self):
        self.model.plan.return_value = self.plan(15)
        accepted = {"verdict": "accept", "feedback": "", "reply": "Записала 15 отжиманий."}
        self.critic.plan.side_effect = [accepted, SystemExit()]
        with self.assertRaises(SystemExit):
            self.bot.dispatch(41, self.message, NOW)
        self.assertEqual(self.bot.diary_audits.get(41)[0], "sent")
        self.critic.plan.side_effect = None
        self.critic.plan.return_value = accepted
        recovered = Bot(self.telegram, self.sheets, self.model, self.directory, 7)
        self.addCleanup(recovered.db.close)
        recovered.diary_recovery = True
        recovered.diary_reviewer = self.bot.diary_reviewer
        recovered.diary_audits = DiaryAudits(recovered.db)
        recovered.dispatch(41, self.message, NOW)
        self.assertEqual(self.telegram.message.call_count, 1)
        self.assertEqual([row[4] for row in self.sheets.events], [15])
        self.assertEqual(recovered.diary_audits.get(41), ("done", {}))


    def send_photo(self, update_id):
        message = {**self.message, "chat": {"id": 7, "type": "private"}, "message_id": update_id,
                   "photo": [{"file_id": "photo", "file_size": 1024}]}
        message.pop("text")
        update = {"update_id": update_id, "message": message}
        self.bot.receive([update])
        self.bot.process_update(update)
        return update

    def test_receipt_without_caption_is_acknowledged_and_checked_with_original_twice(self):
        image = b"\xff\xd8\xfftest jpeg"
        self.telegram.media.return_value = image
        self.model.plan.return_value = {"decision": "record", "continues": False,
                                        "extracted": "Итого 420 RUB", "message": "",
                                        "events": [event("purchase", amount=420, currency="RUB", resource="Продукты")]}
        def review(instructions, payload, schema, attachment):
            self.assertEqual(attachment, (image, "image/jpeg"))
            self.assertTrue(payload["has_image"])
            if payload["phase"] == "before_write":
                self.assertEqual(self.telegram.message.call_args.args[1], MEDIA_RECEIVED)
                self.assertFalse(self.sheets.events)
                return {"verdict": "accept", "feedback": "", "reply": "Записала покупку на 420 ₽."}
            self.assertEqual(payload["phase"], "after_delivery")
            self.assertEqual(payload["telegram_text"], "Записала покупку на 420 ₽.")
            self.assertTrue(payload["stored_rows"])
            return {"verdict": "accept", "feedback": "", "reply": ""}

        self.critic.plan.side_effect = review
        update = self.send_photo(41)
        self.bot.process_update(update)
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertIn(("'Входящие'!F2", [["Итого 420 RUB"]]), self.sheets.updates)
        self.assertEqual(self.telegram.message.call_count, 2)
        self.assertEqual(self.critic.plan.call_count, 2)

    def test_silent_handler_gets_reviewed_status_and_developer_alert_once(self):
        self.bot.dispatch = Mock(return_value=None)
        self.critic.plan.return_value = {"next_step": "resend_image"}
        update = self.send_photo(41)
        self.bot.process_update(update)
        self.assertEqual(self.telegram.message.call_count, 2)
        text = self.telegram.message.call_args.args[1]
        self.assertIn("пришли чёткое фото", text)
        self.assertIn("Сохранение исходника в БАЗЕ пока не подтверждено", text)
        self.assertIn("нужна проверка разработчика", text)
        self.assertEqual(self.critic.plan.call_args.args[1]["phase"], "missing_reply")

    def test_missing_telegram_file_still_gets_reply_if_bridge_cannot_clear_link(self):
        self.telegram.media.side_effect = ProviderError("Telegram media", "file unavailable")
        self.sheets.update = Mock(side_effect=ProviderError("Apps Script", "operation rejected (unsupported operation)"))
        update = self.send_photo(41)
        self.bot.process_update(update)
        self.assertEqual(self.telegram.message.call_count, 2)
        self.assertIn("не смогла открыть файл", self.telegram.message.call_args.args[1])
        self.assertFalse(self.sheets.events)
        self.model.plan.assert_not_called()

    def test_stalled_update_is_reported_without_holding_following_attachment(self):
        append = self.sheets.append
        self.sheets.append = Mock(side_effect=ProviderError("Apps Script", "connection"))
        self.critic.plan.return_value = {"next_step": "contact_developer"}
        self.send_photo(41)
        self.send_photo(42)
        self.assertEqual([x.args[1] for x in self.telegram.message.call_args_list], [MEDIA_RECEIVED, MEDIA_RECEIVED])
        for now in (100, 220, 340):
            with patch("bot.main.time.time", return_value=now):
                self.bot.reconcile_inbox(43)
        self.assertIn("нужна проверка разработчика", self.telegram.message.call_args.args[1])
        stored = self.bot.db.execute("SELECT needs_review, payload FROM deferred_inbox WHERE update_id=41").fetchone()
        self.assertEqual(stored[0], 1)
        self.assertIn('"file_id": "photo"', stored[1])

        self.sheets.append = append
        self.telegram.media.side_effect = ProviderError("Telegram media", "file unavailable")
        with patch("bot.main.time.time", return_value=341):
            self.bot.reconcile_inbox(43)
        self.assertEqual([row[0] for row in self.sheets.inbox], ["tg-7-42"])
        self.assertIn("не смогла открыть файл", self.telegram.message.call_args.args[1])
        self.assertFalse(self.bot.inbox_writes.waiting(7))


    def test_silent_text_also_reaches_the_checker(self):
        message = {**self.message, "chat": {"id": 7, "type": "private"}}
        update = {"update_id": 41, "message": message}
        self.bot.dispatch = Mock(return_value=None)
        self.critic.plan.return_value = {"next_step": "contact_developer"}
        self.bot.receive([update])
        self.bot.process_update(update)
        self.assertEqual(self.telegram.message.call_count, 1)
        self.assertEqual(self.critic.plan.call_args.args[1]["attachment"], "text")
        self.assertIn("ответ на сообщение", self.telegram.message.call_args.args[1])


    def receipt_items_plan(self):
        return {"decision": "record", "continues": False, "extracted": "Хлеб, молоко, итого 420 RUB", "message": "",
                "events": [event("purchase", amount=420, currency="RUB", resource="Продукты")],
                "receipt_items": [{"name": "Хлеб <цельный>", "quantity": "2 шт.", "unit_price": "95", "amount": "190"},
                                  {"name": "Молоко", "quantity": None, "unit_price": None, "amount": "230"}]}

    def test_native_receipt_table_contains_checked_lines_and_positive_total(self):
        self.telegram.media.return_value = b"receipt image"
        self.model.plan.return_value = self.receipt_items_plan()
        reply = "Записала покупку."
        expected = [list(HEADERS), ["Хлеб <цельный>", "2 шт.", "95", "190"],
                    ["Молоко", "—", "—", "230"], ["Итого по чеку", "—", "—", "420 ₽"]]

        def send(method, payload):
            self.assertEqual(method, "sendRichMessage")
            self.assertTrue(self.sheets.events)
            self.assertEqual(payload["chat_id"], 7)
            message = payload["rich_message"]
            self.assertTrue(message["skip_entity_detection"])
            blocks = message["blocks"]
            self.assertEqual(blocks[0], {"type": "paragraph", "text": reply})
            self.assertEqual([[cell["text"] for cell in row] for row in blocks[1]["cells"]], expected)
            self.assertTrue(all(cell["is_header"] for cell in blocks[1]["cells"][0]))
            # Telegram can express a literal RichText value as fragments.
            blocks[1]["cells"][1][0]["text"] = ["Хлеб ", "<цельный>"]
            return {"chat": {"id": 7}, "message_id": 99, "rich_message": message}

        def review(instructions, payload, schema, attachment):
            if payload["phase"] == "before_write":
                self.assertEqual(payload["proposed_receipt_table"], expected)
                self.assertFalse(self.sheets.events)
            else:
                self.assertEqual(payload["telegram_receipt_table"], expected)
                self.assertEqual(payload["telegram_text"], reply)
            return {"verdict": "accept", "feedback": "", "reply": reply}

        self.telegram.api.side_effect = send
        self.critic.plan.side_effect = review
        update = self.send_photo(41)
        self.bot.process_update(update)
        self.assertEqual(self.model.plan.call_args.args[2], RECEIPT_PLAN_SCHEMA)
        self.telegram.api.assert_called_once()
        self.assertEqual(self.telegram.message.call_count, 1)
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))

    def test_partial_receipt_has_readable_items_and_no_unconfirmed_total(self):
        plan = self.receipt_items_plan()
        plan.update(decision="clarify", events=[], message="Какая итоговая сумма?")
        self.telegram.media.return_value = b"receipt image"
        self.model.plan.return_value = plan
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": plan["message"]}
        self.telegram.api.side_effect = lambda method, data: {
            "chat": {"id": 7}, "message_id": 99, "rich_message": data["rich_message"],
        }

        self.send_photo(41)
        self.assertFalse(self.sheets.events)
        table = self.telegram.api.call_args.args[1]["rich_message"]["blocks"][1]["cells"]
        self.assertEqual(len(table), 3)
        self.assertEqual(table[-1][0]["text"], "Молоко")
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))

    def test_rejected_rich_method_falls_back_to_the_same_table_as_text(self):
        self.telegram.media.return_value = b"receipt image"
        self.model.plan.return_value = self.receipt_items_plan()
        self.telegram.api.side_effect = ProviderError("Telegram", 404)
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": "Записала покупку."}

        self.send_photo(41)
        fallback = self.telegram.message.call_args.args[1]
        self.assertIn("Хлеб <цельный> │ 2 шт. │ 95 │ 190", fallback)
        self.assertIn("Итого по чеку │ — │ — │ 420 ₽", fallback)
        self.assertEqual(self.critic.plan.call_args.args[1]["telegram_text"], fallback)
        self.assertEqual(self.telegram.message.call_count, 2)

    def test_uncertain_rich_delivery_is_not_repeated_as_plain_table(self):
        self.telegram.media.return_value = b"receipt image"
        self.model.plan.return_value = self.receipt_items_plan()
        self.telegram.api.side_effect = ProviderError("Telegram", "connection")
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": "Записала покупку."}

        self.send_photo(41)
        self.telegram.api.assert_called_once()
        self.assertEqual(self.telegram.message.call_count, 2)
        self.assertIn("доставка", self.telegram.message.call_args.args[1])
        self.assertNotIn("Кол-во", self.telegram.message.call_args.args[1])
