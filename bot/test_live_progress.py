# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Condition
from types import SimpleNamespace
import unittest
from unittest.mock import DEFAULT, MagicMock, Mock, patch

from .diary_review import DiaryAudits, DiaryReviewer
from .live_progress import FINISHED, LiveProgress
from .main import Bot
from .providers import ProviderError, Telegram
from .test_intake_guards import MediaGoogle, plan
from .test_manifest_question_flow import OwnerWorkbook
from .test_tracker import NOW, event


class LiveDiaryTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.updates = Condition()
        self.calls = []
        self.messages = {}
        self.lose_rich_receipt = False
        next_id = 100

        def request(method, url, *, json, **options):
            nonlocal next_id
            name = url.rsplit("/", 1)[-1]
            self.assertEqual(method, "POST")
            with self.updates:
                self.calls.append((name, dict(json)))
                self.updates.notify_all()
            if name == "sendChatAction":
                result = True
            elif name in {"sendMessage", "sendRichMessage"}:
                next_id += 1
                field = "rich_message" if name == "sendRichMessage" else "text"
                result = {"message_id": next_id, "chat": {"id": json["chat_id"]}, field: json[field]}
                self.messages[next_id] = result.copy()
                if name == "sendRichMessage" and self.lose_rich_receipt:
                    raise OSError("the table reached Telegram before the connection dropped")
            else:
                self.assertEqual(name, "editMessageText")
                result = self.messages[json["message_id"]]
                self.assertEqual(result["chat"]["id"], json["chat_id"])
                result["text"] = json["text"]
            return Mock(ok=True, status_code=200, json=Mock(return_value={"ok": True, "result": result}))

        def session():
            http = MagicMock()
            http.__enter__.return_value = http
            http.request.side_effect = request
            return http

        self.enterContext(patch.dict(sys.modules, requests=SimpleNamespace(Session=session, RequestException=OSError)))
        self.telegram = Telegram(session(), "synthetic-token", state_dir=directory)
        progress = LiveProgress(directory / "bot.sqlite", self.telegram, session_factory=session, interval=0.005)
        self.sheets, self.model, self.critic = MediaGoogle(), Mock(), Mock()
        self.bot = Bot(self.telegram, self.sheets, self.model, directory, 7,
                       typing=self.telegram.typing, live_progress=progress)
        self.addCleanup(self.bot.db.close)
        self.bot.agent_name = "Катрин"
        self.bot.diary_recovery = True
        self.bot.diary_reviewer = DiaryReviewer(self.critic, "internal reviewer instructions")
        self.bot.diary_audits = DiaryAudits(self.bot.db)

    def update(self, **content):
        return {"update_id": 41, "message": {
            "message_id": 32, "date": int(NOW.timestamp()), "from": {"id": 7},
            "chat": {"id": 7, "type": "private"}, "message_thread_id": 9, **content,
        }}

    def process(self, update):
        self.bot.receive([update])
        self.bot.process_update(update)

    def visible(self):
        return [(method, payload) for method, payload in self.calls if method != "sendChatAction"]

    def wait_for_edit(self, *terms):
        def shown():
            return any(method == "editMessageText" and all(term in body["text"].lower() for term in terms)
                       for method, body in self.calls)

        with self.updates:
            self.assertTrue(self.updates.wait_for(shown, timeout=3), terms)

    def test_voice_review_shows_actual_revisions_on_one_card_before_separate_reply(self):
        voice = self.update(voice={"file_id": "test-voice", "mime_type": "audio/ogg"})
        self.bot.begin_progress(voice)
        self.assertEqual([method for method, body in self.visible()], ["sendMessage"])
        self.assertEqual(self.visible()[0][1]["message_thread_id"], 9)
        self.assertFalse(self.sheets.inbox)
        self.model.transcribe.assert_not_called()
        def transcribe(*args):
            self.wait_for_edit("расшифров")
            return "Сделал 15 отжиманий."

        self.model.transcribe.side_effect = transcribe
        self.model.plan.side_effect = [
            plan("record", events=[event("activity", action="Отжимание", quantity=quantity)])
            for quantity in (10, 15)
        ]
        final = "Записала 15 отжиманий в Дневник."

        def review(instructions, payload, schema):
            if payload["phase"] == "after_delivery":
                self.assertEqual(self.visible()[-1][1]["text"], final)
            else:
                self.wait_for_edit("черновик", str(payload["planned_rows"][0]["quantity"]))
            if payload["phase"] == "before_write" and payload["planned_rows"][0]["quantity"] == 10:
                return {"verdict": "revise", "issue": "quantity", "draft_quantity": 10, "source_quantity": 15,
                        "feedback": "Техническое замечание о ячейке. В исходнике 15 отжиманий.", "reply": ""}
            return {"verdict": "accept", "feedback": "", "reply": final}

        self.critic.plan.side_effect = review
        with patch.object(self.telegram, "media", return_value=b"Synthetic voice sample"):
            self.process(voice)
        visible = self.visible()
        self.assertEqual([method for method, _ in visible].count("sendMessage"), 2)
        card, answer = self.messages.values()
        method, payload = visible[-1]
        self.assertEqual((method, payload["chat_id"], payload["message_thread_id"], payload["text"]),
                         ("sendMessage", 7, 9, final))
        self.assertNotEqual(card["message_id"], answer["message_id"])
        self.assertEqual(answer["text"], final)
        self.assertIn(FINISHED, card["text"])
        edits = [body for method, body in visible if method == "editMessageText"]
        self.assertTrue(all(b["message_id"] == card["message_id"] and b["chat_id"] == 7 for b in edits))
        rendered = [b["text"].lower() for b in edits]
        self.assertTrue(any("расшифров" in text for text in rendered))
        self.assertTrue(any("черновик" in text and "10" in text for text in rendered))
        self.assertTrue(any("замечание" in text and "в черновике число 10, в твоём сообщении — 15." in text
                            for text in rendered))
        self.assertTrue(any("черновик" in text and "15" in text for text in rendered))
        self.assertNotIn("internal reviewer instructions", "\n".join(rendered))
        self.assertNotIn("техническое замечание о ячейке", "\n".join(rendered))
        self.assertEqual([row[4] for row in self.sheets.events], [15])
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))
        self.assertEqual([call.args[1]["phase"] for call in self.critic.plan.call_args_list],
                         ["before_write", "before_write", "after_delivery"])
        delivered = list(self.visible())
        self.process(voice)
        self.assertEqual(self.visible(), delivered)

    def process_receipt_table_twice(self):
        image = b"\xff\xd8\xffsynthetic receipt"
        update = self.update(photo=[{"file_id": "test-photo", "file_size": len(image)}])
        final = "Записала покупку."
        self.model.plan.return_value = {
            **plan("record", extracted="Хлеб 420 RUB", events=[
                event("purchase", amount=420, currency="RUB", resource="Продукты"),
            ]),
            "receipt_items": [{"name": "Хлеб", "quantity": "1 шт.", "unit_price": "420", "amount": "420"}],
        }
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": final}
        with patch.object(self.telegram, "media", return_value=image):
            self.process(update)
            self.process(update)

    def test_native_receipt_table_is_sent_after_finishing_the_progress_card(self):
        self.process_receipt_table_twice()
        card, answer = self.messages.values()
        self.assertNotEqual(card["message_id"], answer["message_id"])
        self.assertEqual((card["chat"]["id"], answer["chat"]["id"]), (7, 7))
        self.assertEqual(card["text"], FINISHED)
        self.assertEqual(answer["rich_message"]["blocks"][1]["cells"][1][0]["text"], "Хлеб")
        edits, delivery = self.visible()[-2:]
        self.assertEqual(edits, ("editMessageText", {"chat_id": 7, "message_id": card["message_id"], "text": FINISHED}))
        self.assertEqual((delivery[0], delivery[1]["message_thread_id"]), ("sendRichMessage", 9))
        self.assertEqual(self.critic.plan.call_args.args[1]["telegram_receipt_table"][1][0], "Хлеб")
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))
        self.assertIsNone(self.bot.live_progress.pending(7, 41))

    def failed_photo(self, expected_phase, public_stage):
        with self.assertLogs(level="WARNING") as logs:
            self.process_receipt_table_twice()
        card, alert = self.messages.values()
        self.assertIn("Обработка приостановлена.", card["text"])
        self.assertIn(f"Этап — {public_stage}.", card["text"])
        self.assertNotIn(FINISHED, card["text"])
        self.assertIn(public_stage, alert["text"])
        self.assertFalse(self.sheets.events)
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertTrue(any(f"update_id=41 stage={expected_phase} " in line for line in logs.output))
        combined = "\n".join([card["text"], alert["text"], *logs.output])
        self.assertNotIn("PRIVATE", combined)
        return card["text"], logs.output

    def test_receipt_pause_distinguishes_image_model_failure(self):
        self.model.plan.side_effect = ProviderError("OpenAI", 503, transport="PRIVATE transport")
        card, logs = self.failed_photo("ocr", "распознавание изображения")
        self.assertIn("Сервис временно недоступен.", card)
        self.assertTrue(any("provider=OpenAI type=ProviderError status=503" in line for line in logs))

    def test_receipt_pause_distinguishes_unavailable_reviewer(self):
        self.critic.plan.side_effect = ProviderError("OpenAI", 429)
        card, _ = self.failed_photo("receipt_review", "проверка позиций и итога по фото чека")
        self.assertIn("Сервис временно ограничил число запросов.", card)

    def test_receipt_pause_keeps_public_review_issue_after_repeated_rejections(self):
        def reject(instructions, payload, *args):
            if payload["phase"] == "missing_reply":
                return {"next_step": "contact_developer"}
            return {"verdict": "revise", "feedback": "PRIVATE reviewer instructions", "issue": "missing_fact", "reply": ""}

        self.critic.plan.side_effect = reject
        card, _ = self.failed_photo("approval", "согласование черновика")
        self.assertIn("Проверяющая модель не подтвердила черновик.", card)
        self.assertIn("Сверю, все ли факты из сообщения попали в черновик.", card)
        self.assertEqual(self.model.plan.call_count, 3)

    def test_receipt_pause_distinguishes_transcript_storage_after_approval(self):
        original = self.sheets.update

        def update(area, values):
            if area.startswith("'Входящие'!F"):
                raise ProviderError("Apps Script", "PRIVATE storage body")
            return original(area, values)

        with patch.object(self.sheets, "update", side_effect=update):
            _, logs = self.failed_photo("transcript_save", "сохранение распознанного текста во «Входящих»")
        self.assertTrue(any("provider=Apps Script type=ProviderError status=other" in line for line in logs))

    def test_receipt_shows_current_stage_while_each_external_operation_is_pending(self):
        capture = self.bot.capture
        verify_event = self.bot.verify_event

        def capture_photo(*args, **kwargs):
            self.wait_for_edit("сохраняю сообщение с фото во «входящих»")
            return capture(*args, **kwargs)

        def recognize(*args, **kwargs):
            self.wait_for_edit("распознаю изображение")
            return DEFAULT

        def review(instructions, payload, *args):
            if payload["phase"] == "before_write":
                self.wait_for_edit("проверяю позиции и итог по фото чека")
            return DEFAULT

        def verify_purchase(*args, **kwargs):
            self.wait_for_edit("записываю и сверяю покупку в дневнике")
            return verify_event(*args, **kwargs)

        self.model.plan.side_effect = recognize
        self.critic.plan.side_effect = review
        with patch.object(self.bot, "capture", side_effect=capture_photo), \
                patch.object(self.bot, "verify_event", side_effect=verify_purchase) as verify:
            self.process_receipt_table_twice()
        verify.assert_called_once()

    def test_lost_native_table_receipt_keeps_one_final_table_and_one_status(self):
        self.lose_rich_receipt = True
        self.process_receipt_table_twice()
        self.assertEqual([name for name, _ in self.visible() if name.startswith("send")],
                         ["sendMessage", "sendRichMessage", "sendMessage"])
        card, answer, alert = self.messages.values()
        self.assertEqual(card["text"], FINISHED)
        self.assertNotEqual(card["message_id"], answer["message_id"])
        self.assertEqual([item["chat"]["id"] for item in (card, answer, alert)], [7, 7, 7])
        self.assertIn("rich_message", answer)
        self.assertIn("доставка", alert["text"])
        self.assertNotIn("Хлеб", alert["text"])
        self.assertEqual(self.critic.plan.call_count, 1)
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertEqual([row[4] for row in self.sheets.events if row[3] == "Оплата"], [-420])

    def test_receipt_photo_uses_one_card_and_original_in_both_reviews(self):
        image = b"\xff\xd8\xffsynthetic receipt"
        update = self.update(photo=[{"file_id": "test-photo", "file_size": len(image)}])
        final = "Записала покупку на 420 ₽."
        self.model.plan.return_value = plan("record", extracted="Итого 420 RUB", events=[
            event("purchase", amount=420, currency="RUB", resource="Продукты"),
        ])

        def review(instructions, payload, schema, attachment):
            self.assertEqual(attachment, (image, "image/jpeg"))
            self.assertTrue(payload["has_image"])
            if payload["phase"] == "before_write":
                self.assertEqual(len([m for m, _ in self.visible() if m == "sendMessage"]), 1)
                self.assertFalse(self.sheets.events)
            else:
                self.assertEqual(payload["phase"], "after_delivery")
                self.assertEqual(payload["telegram_text"], final)
                self.assertEqual(self.visible()[-1][1]["text"], final)
            return {"verdict": "accept", "feedback": "", "reply": final}

        self.critic.plan.side_effect = review
        with patch.object(self.telegram, "media", return_value=image) as download:
            self.process(update)
            self.process(update)
        download.assert_called_once()
        self.assertEqual(self.model.plan.call_count, 1)
        self.assertEqual([call.args[1]["phase"] for call in self.critic.plan.call_args_list],
                         ["before_write", "after_delivery"])
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertEqual(self.sheets.inbox[0][5], "Итого 420 RUB")
        self.assertEqual([row[4] for row in self.sheets.events if row[3] == "Оплата"], [-420])
        card, answer = self.messages.values()
        self.assertEqual(card["text"], FINISHED)
        self.assertEqual(answer["text"], final)
        self.assertEqual(self.visible()[-1][0], "sendMessage")

    def test_manifest_question_shows_answer_from_own_workbook_and_no_post_delivery_edits(self):
        workbook = self.bot.sheets = OwnerWorkbook()
        answer = "В Манифесте указан подъём до 06:00."
        self.model.plan.side_effect = [
            plan("query"),
            {"sources": ["manifest"], "compare_manifest": False, "start_date": None, "end_date": None,
             "focus_terms": ["подъём"]},
            {"reply": answer, "grounding": "evidence", "support": ["Манифест!7"], "clarification": None},
        ]
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": ""}
        self.process(self.update(text="Какое у меня правило по подъёму?"))
        sent = self.visible()
        self.assertEqual([body["text"] for method, body in sent if method == "sendMessage"][1:], [answer])
        self.assertEqual(sent[-1][0], "sendMessage")
        self.assertTrue(any("Черновик" in body["text"] and "06:00" in body["text"]
                            for method, body in sent if method == "editMessageText"))
        self.assertEqual([call.args[1]["phase"] for call in self.critic.plan.call_args_list],
                         ["before_answer", "after_delivery"])
        self.assertEqual(workbook.events, [])
        self.assertEqual(workbook.owner_reads, ["manifest", "manifest"])

    def test_quiet_group_foreign_user_and_callback_have_no_card(self):
        self.bot.quiet_groups = Mock()
        group = self.update(chat={"type": "group", "id": -4}, text="Групповая отметка")
        stranger = self.update(chat={"type": "private", "id": 8}, **{"from": {"id": 8}}, text="Чужой дневник")
        mismatch = self.update(**{"from": {"id": 8}}, text="Чужой профиль")
        callback = {"update_id": 41, "callback_query": {"message": self.update(text="Кнопка")["message"]}}
        for update in (group, stranger, mismatch, callback):
            with self.subTest(update=update):
                self.bot.begin_progress(update)
                self.process(update)
                self.assertEqual(self.visible(), [])
                self.assertEqual(self.sheets.inbox, [])
