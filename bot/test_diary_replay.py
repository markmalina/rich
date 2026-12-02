# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from .diary_review import DiaryAudits, DiaryReviewer
from .main import ROOT, Bot
from .providers import ProviderError, TelegramFloodWait
from .test_intake_guards import plan
from .test_tracker import FakeGoogle, NOW, event


class DiaryReplayTest(unittest.TestCase):
    source = "Сделал 13 отжиманий.\nДлительность не засекал."
    previous_question = {"text": "Я оплатил", "question": "Сколько рублей?", "origin": "tg-7-10"}
    previous_reply = {"update": 10, "text": "Сколько рублей?", "sent": True}

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.sheets, self.telegram, self.model, self.critic = FakeGoogle(), Mock(), Mock(), Mock()
        self.open_bot()
        self.bot.put("question", self.previous_question)
        self.bot.put("response", self.previous_reply)
        self.model.plan.return_value = plan("record", events=[event("activity", action="Отжимание", quantity=13)])
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": "Записала 13 отжиманий."}
        self.telegram.message.side_effect = self.receipt

    @staticmethod
    def receipt(chat, text, *, reply_to_message_id):
        return {"chat": {"id": chat}, "text": text, "message_id": 700,
                "reply_to_message": {"message_id": reply_to_message_id}}

    def open_bot(self):
        self.bot = Bot(self.telegram, self.sheets, self.model, self.directory, 7)
        self.addCleanup(self.bot.db.close)
        self.bot.agent_name = "Катрин"
        self.bot.diary_replay_enabled = True
        self.bot.rules = Mock()
        self.bot.rules.read.return_value = ("fixture-rev", "Действующее правило Rich.", [["Моё правило."]])
        self.bot.diary_audits = DiaryAudits(self.bot.db)
        text_review = (ROOT / "tracking" / "diary-replay-review-prompt.md").read_text(encoding="utf-8")
        self.bot.diary_reviewer = DiaryReviewer(self.critic, "Review fixtures", text_replay_instructions=text_review)


    def submit(self, text=None, number=41, user=7, **fields):
        message = {"chat": {"id": user, "type": "private"}, "from": {"id": user},
                   "message_id": number, "date": int(NOW.timestamp()), **fields}
        if text is not None:
            message["text"] = text
        update = {"update_id": number, "message": message}
        self.bot.receive([update])
        self.bot.process_update(update)

    def tearDown(self):
        self.assertEqual(self.sheets.inbox, [])
        self.assertEqual(self.sheets.events, [])
        self.assertEqual(self.sheets.updates, [])
        self.assertEqual(self.bot.get("question"), self.previous_question)
        self.assertEqual(self.bot.get("response"), self.previous_reply)
        for table in ("deferred_inbox", "diary_audits", "event_writes", "inbox_claims"):
            self.assertEqual(self.bot.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)
        self.assertNotIn(self.source, "\n".join(self.bot.db.iterdump()))

    def test_owner_text_uses_historical_clock_rules_and_review_without_journaling(self):
        self.critic.plan.return_value = {"verdict": "accept", "feedback": ""}
        self.submit("/replay 2026-10-13 06:47\n" + self.source)
        self.model.plan.assert_called_once()
        rules, request = self.model.plan.call_args.args[:2]
        self.assertIn("Действующее правило Rich.", rules)
        self.assertIn("Моё правило.", rules)
        self.assertEqual(request["text"], self.source)
        self.assertIs(request["replay"], True)
        self.assertEqual(request["sent_at_msk"], "2026-10-13T06:47:00+03:00")
        self.assertEqual(request["received_at_msk"], request["sent_at_msk"])
        self.assertIsNone(request.get("previous_question"))
        self.assertTrue(any(action[0] == "Отжимание" for action in request["actions"]))
        self.assertIn("time_source", self.model.plan.call_args.args[2]["properties"]["events"]["items"]["properties"])
        self.critic.plan.assert_called_once()
        review_instructions = self.critic.plan.call_args.args[0]
        self.assertIn("Сверка текстового учебного разбора Катрин", review_instructions)
        self.assertNotIn("Review fixtures", review_instructions)
        self.assertIn("Моё правило.", review_instructions)
        self.assertNotIn("Действующее правило Rich.", review_instructions)
        candidate = self.critic.plan.call_args.args[1]
        self.assertEqual(candidate["text"], self.source)
        self.assertNotIn("proposed_reply", candidate)
        self.assertEqual(candidate["phase"], "replay_facts")
        self.assertIs(candidate["replay"], True)
        row = candidate["planned_rows"][0]
        self.assertEqual((row["quantity"], row["unit"]), (13, "повт."))
        self.assertEqual((row["date"], row["time"]), ("13.10.2026", None))
        self.assertTrue(row["time_defaulted"])
        review_fields = self.critic.plan.call_args.args[2]["properties"]
        self.assertIn("source_excerpt", review_fields)
        self.assertNotIn("reply", review_fields)
        self.assertNotIn("status", review_fields["issue"]["enum"])
        self.telegram.message.assert_called_once()
        chat, result = self.telegram.message.call_args.args[:2]
        self.assertEqual(chat, 7)
        self.assertIn("учеб", result.lower())
        self.assertIn("Проект ответа для обычной записи\n«Записала в Дневник.\nОтжимание · 13 повт.»", result)
        self.assertIn("Предложенные строки\n", result)
        self.assertIn("Отжимание", result.split("Предложенные строки", 1)[1])
        self.assertIn("06:47:00 (время сообщения)", result)

    def test_rejected_plan_has_bounded_review_and_labels_unapproved_rows(self):
        self.critic.plan.return_value = {"verdict": "revise", "feedback": "Внутренняя диагностическая подсказка.",
                                        "issue": "quantity", "reply": ""}
        self.submit("/replay 2026-10-13 06:47 " + self.source)
        self.assertEqual(self.model.plan.call_count, 3)
        self.assertEqual(self.critic.plan.call_count, 3)
        for call in self.model.plan.call_args_list[1:]:
            self.assertEqual(call.args[1]["review_feedback"], "Внутренняя диагностическая подсказка.")
            self.assertEqual(call.args[1]["previous_draft"], {
                "decision": "record", "events": self.model.plan.return_value["events"],
            })
        self.telegram.message.assert_called_once()
        text = self.telegram.message.call_args.args[1]
        self.assertIn("учеб", text.lower())
        self.assertIn("Отклонённый черновик строк", text)
        self.assertIn("Отжимание", text)
        self.assertIn("число и единицу", text)
        self.assertNotIn("диагностическая", text)
        self.assertNotIn("Проект ответа", text)

    def test_revision_corrects_a_self_correction_in_one_replay(self):
        discarded = event("activity", action="Отжимание", quantity=30)
        corrected = event("activity", action="Отжимание", quantity=12)
        self.model.plan.side_effect = [plan("record", events=[discarded]),
                                       plan("record", events=[corrected])]
        self.critic.plan.side_effect = [
            {"verdict": "revise", "feedback": "Подтверждены только 12 повторений.", "issue": "quantity", "reply": ""},
            {"verdict": "accept", "feedback": "", "reply": "Запишу 12 отжиманий."},
        ]
        self.submit("/replay 2026-10-13 06:47 Сделал 30 отжиманий, нет, двенадцать.")
        self.assertEqual(self.model.plan.call_count, 2)
        self.assertNotIn("previous_draft", self.model.plan.call_args_list[0].args[1])
        self.assertEqual(self.model.plan.call_args.args[1]["previous_draft"]["events"], [discarded])
        self.assertEqual(self.critic.plan.call_count, 2)
        self.assertEqual(self.critic.plan.call_args.args[1]["planned_rows"][0]["quantity"], 12)
        self.telegram.message.assert_called_once()
        answer = self.telegram.message.call_args.args[1]
        self.assertIn("12 повт.", answer)
        self.assertNotIn("30", answer)

    def test_self_correction_sends_each_new_exercise_to_the_independent_check(self):
        actions = [
            ["Отжимание", "Физические упражнения", "повт.", "", "", "", "Физические упражнения"],
            ["Приседание", "Физические упражнения", "повт.", "", "", "", "Физические упражнения"],
            ["Подтягивание", "Физические упражнения", "повт.", "", "", "", "Физические упражнения"],
        ]
        self.model.plan.return_value = plan("record", events=[
            event("activity", action="Отжимание", quantity=42),
            event("activity", action="Отжимание", quantity=23),
            event("activity", action="Приседание", quantity=26, time="06:47", time_source="06:47"),
            event("activity", action="Подтягивание", quantity=7, summary="Второй подход за день из 7 подтягиваний",
                  time="06:47", time_source="второй подход из 7 подтягиваний"),
        ])
        self.critic.plan.return_value["reply"] = "Записала 26 приседаний и второй подход из 7 подтягиваний."
        read = self.sheets.read
        with patch.object(self.sheets, "read", side_effect=lambda area:
                          actions if area == "'Действия'!A2:G" else read(area)):
            self.submit("/replay 2026-10-13 06:47 Сделала ещё 42 отжимания. Ой, нет. 23 отжимания, это я уже говорила. "
                        "Сделала 26 приседаний и второй подход из 7 подтягиваний.")
        candidate = self.critic.plan.call_args.args[1]
        self.assertEqual([(r["action"], r["quantity"]) for r in candidate["planned_rows"]],
                         [("Приседание", 26), ("Подтягивание", 7)])
        self.assertTrue(all(r["time_defaulted"] for r in candidate["planned_rows"]))
        self.assertEqual(candidate["planned_rows"][1]["summary"], "Второй подход из 7 подтягиваний")
        self.assertIn("Второй подход", self.telegram.message.call_args.args[1])

    def test_self_correction_preserves_a_separate_set_confirmed_later_in_the_text(self):
        self.model.plan.return_value = plan("record", events=[
            event("activity", action="Отжимание", quantity=42),
            event("activity", action="Отжимание", quantity=23),
        ])
        self.submit("/replay 2026-10-13 06:47 Сделала ещё 42 отжимания. Нет. 23 отжимания, это уже записано. "
                    "Вечером всё же сделала ещё 42 отжимания.")
        candidate = self.critic.plan.call_args.args[1]
        self.assertEqual([row["quantity"] for row in candidate["planned_rows"]], [42])

    def test_self_correction_with_only_recalled_and_cancelled_sets_has_no_rows(self):
        self.model.plan.return_value = plan("record", events=[
            event("activity", action="Отжимание", quantity=42),
            event("activity", action="Отжимание", quantity=23),
        ])
        self.critic.plan.return_value["reply"] = "Поняла, новых подходов нет."
        self.submit("/replay 2026-10-13 06:47 Сделала ещё 42 отжимания. Нет. 23 отжимания, это уже записано.")
        candidate = self.critic.plan.call_args.args[1]
        self.assertEqual((candidate["decision"], candidate["planned_rows"]), ("ignore", []))

    def test_explicit_clock_in_text_is_kept_distinct_from_replay_timestamp(self):
        self.model.plan.return_value = plan("record", events=[
            event("activity", action="Отжимание", quantity=13, time="06:12", time_source="в 6:12",
                  summary="13 отжиманий, второй подход за день"),
        ])
        self.submit("/replay 2026-10-13 06:47 Сделал 13 отжиманий в 6:12, это второй подход за день.")
        row = self.critic.plan.call_args.args[1]["planned_rows"][0]
        self.assertEqual(row["time"], "06:12:00")
        self.assertFalse(row["time_defaulted"])
        self.assertIn("за день", row["summary"])
        self.model.plan.return_value["events"] = [
            event("activity", action="Отжимание", quantity=13, time="06:47", time_source="в 6:12"),
        ]
        self.submit("/replay 2026-10-13 06:47 Сделал 13 отжиманий в 6:12.", number=42)
        row = self.critic.plan.call_args.args[1]["planned_rows"][0]
        self.assertIsNone(row["time"])
        self.assertTrue(row["time_defaulted"])

    def test_revision_displays_only_an_excerpt_present_in_the_original(self):
        response = {"verdict": "revise", "feedback": "Подробности проверки остаются внутренними.",
                    "issue": "missing_fact", "reply": "", "revised_field": "quantity",
                    "source_excerpt": "13 отжиманий"}
        self.critic.plan.return_value = response
        self.submit("/replay 2026-10-13 06:47 " + self.source)
        first = self.telegram.message.call_args.args[1]
        self.assertIn("Поле «количество». Фрагмент исходника «13 отжиманий».", first)
        self.assertNotIn(response["feedback"], first)
        response["source_excerpt"] = "Текст вне сообщения."
        self.submit("/replay 2026-10-13 06:47 " + self.source, number=42)
        second = self.telegram.message.call_args.args[1]
        self.assertIn("Поле «количество».", second)
        self.assertNotIn(response["source_excerpt"], second)

    def test_purchase_rows_and_safe_diagnostics_for_review_error(self):
        purchase = event("purchase", summary="Купила одну бутылку воды", resource="Вода",
                         quantity=1, unit="шт.", amount=63.70, currency="RUB")
        self.model.plan.return_value = plan("record", events=[purchase])
        self.critic.plan.side_effect = ProviderError("OpenAI", "private upstream detail")
        with self.assertLogs("root", level="WARNING") as logs:
            self.submit("/replay 2026-10-13 06:47 Купила бутылку воды за 63,70 ₽.")
        rows = self.critic.plan.call_args.args[1]["planned_rows"]
        self.assertEqual([(row["action"], row["quantity"]) for row in rows],
                         [("Приобретение", 1), ("Оплата", -63.70)])
        self.telegram.message.assert_called_once()
        self.assertIn("Этап: независимая сверка черновика.", self.telegram.message.call_args.args[1])
        self.assertIn("stage=review reason=provider_error", "\n".join(logs.output))
        self.assertNotIn("private upstream detail", "\n".join(logs.output))
        self.assertNotIn("private upstream detail", self.telegram.message.call_args.args[1])

    def test_known_acquisition_and_unknown_portion_reach_independent_review(self):
        self.model.plan.return_value = plan("record", events=[
            event("acquisition", summary="Купила орехи", quantity=300, unit="г", resource="Орехи"),
            event("fact", action="Завтрак", summary="Съела часть, масса пустого пакета неизвестна",
                  resource="Орехи"),
        ])
        self.submit("/replay 2026-10-13 06:47 Купила 300 г орехов, поела, остаток 225 г вместе с пакетом.")
        rows = self.critic.plan.call_args.args[1]["planned_rows"]
        self.assertEqual([(row["action"], row["quantity"], row["unit"]) for row in rows],
                         [("Приобретение", 300, "г"), ("Завтрак", None, "")])
        self.assertIn("масса пустого пакета неизвестна", self.telegram.message.call_args.args[1])

    def test_explicit_packaged_purchase_uses_independent_review_without_a_guessed_duration(self):
        read = self.sheets.read

        def with_meal_action(area):
            rows = read(area)
            if area == "'Действия'!A2:G":
                return rows + [["Приём еды", "Приём пищи", "приём"]]
            return rows

        with patch.object(self.sheets, "read", side_effect=with_meal_action):
            self.submit("/replay 2026-10-13 06:47 Купила орехи, 300 граммов, съела часть, осталась пачка 225 г вместе с упаковкой.")
        self.model.plan.assert_not_called()
        self.critic.plan.assert_called_once()
        rows = self.critic.plan.call_args.args[1]["planned_rows"]
        self.assertEqual([(row["action"], row["quantity"], row["unit"], row["duration_minutes"]) for row in rows],
                         [("Приобретение", 300, "г", ""), ("Приём еды", None, "", "")])
        self.assertIn("Сколько весит пустая упаковка?", self.telegram.message.call_args.args[1])

    def test_purchase_preview_distinguishes_technical_and_reported_minutes(self):
        purchase = event("purchase", summary="Купила воду", resource="Вода", amount=37, currency="RUB")
        self.model.plan.return_value = plan("record", events=[purchase, {**purchase, "duration": 1}])
        self.critic.plan.return_value["reply"] = "Записала две покупки."
        self.submit("/replay 2026-10-13 06:47 Купила воду дважды. Во второй раз покупка заняла одну минуту.")
        lines = self.telegram.message.call_args.args[1].split("Предложенные строки\n", 1)[1].splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(all(line.endswith("1 мин по схеме учёта") for line in lines[:2]))
        self.assertTrue(all(line.endswith("1.0 мин") for line in lines[2:]))

    def test_one_text_receipt_drops_duplicate_debit_before_independent_review(self):
        purchase = event("purchase", summary="Купила сок", resource="Сок", party="Магазин",
                         amount=49.20, currency="RUB", quantity=1, unit="покупка", duration=1)
        repeated_payment = {**purchase, "summary": "Оплата покупки сока", "quantity": -1}
        expense = event("expense", summary="Оплата чека", party="Магазин", amount=49.20, currency="RUB")
        self.model.plan.return_value = plan("record", events=[purchase, repeated_payment, expense])
        self.critic.plan.return_value["reply"] = "Записала бутылку сока и оплату 49,20 ₽."
        self.submit("/replay 2026-10-13 06:47 Купила одну бутылку сока. По кассовому чеку от 13.10 итог 49,20 ₽.")
        rows = self.critic.plan.call_args.args[1]["planned_rows"]
        self.assertEqual([(r["action"], r["quantity"]) for r in rows], [("Приобретение", 1), ("Оплата", -49.20)])
        self.assertEqual(rows[0]["unit"], "бутылка")
        self.assertEqual([r["duration_minutes"] for r in rows], ["", ""])
        self.assertNotIn("time_source", self.model.plan.call_args.args[2]["properties"]["events"]["items"]["properties"])
        self.assertEqual(self.telegram.message.call_args.args[1].count(" · Оплата · "), 1)
        self.assertEqual(self.telegram.message.call_args.args[1].count("1 мин по схеме учёта"), 2)

    def test_explicit_single_receipt_keeps_supplied_fields_without_replanning(self):
        self.critic.plan.return_value["reply"] = "Записала покупку. Одна бутылка сока, 48,70 ₽, оплата картой."
        self.submit("/replay 2026-10-13 06:47 Купила одну бутылку «Сок» в «Лавка». "
                    "По кассовому чеку от 12.10.2026 в 9:15 итого 48,70 ₽, оплата картой.")
        self.model.plan.assert_not_called()
        self.critic.plan.assert_called_once()
        purchase, payment = self.critic.plan.call_args.args[1]["planned_rows"]
        self.assertEqual((purchase["unit"], purchase["quantity"], purchase["resource"], purchase["party"]),
                         ("бутылка", 1, "Сок", "Лавка"))
        self.assertEqual((payment["quantity"], payment["unit"], payment["account"]), (-48.70, "RUB", ""))
        self.assertEqual((payment["date"], payment["time"], payment["time_defaulted"]),
                         ("12.10.2026", "09:15:00", False))
        self.assertEqual(payment["duration_minutes"], "")
        self.assertIn("оплата картой", purchase["summary"])
        self.assertIn("Предложенные строки", self.telegram.message.call_args.args[1])

    def test_receipt_with_another_reported_action_keeps_the_general_planner(self):
        self.submit("/replay 2026-10-13 06:47 Купила одну бутылку «Сок» в «Лавка». "
                    "По чеку от 12.10.2026 в 9:15 итог 48,70 ₽, оплата картой. Сделала 13 отжиманий.")
        self.model.plan.assert_called_once()
        self.assertIn("13 отжиманий", self.model.plan.call_args.args[1]["text"])

    def test_model_and_preparation_failures_have_distinct_stages(self):
        self.model.plan.side_effect = ProviderError("OpenAI", "invalid response")
        with self.assertLogs("root", level="WARNING"):
            self.submit("/replay 2026-10-13 06:47 " + self.source, number=42)
        self.assertIn("Этап: разбор исходного сообщения.", self.telegram.message.call_args.args[1])
        self.critic.plan.assert_not_called()
        self.model.plan.side_effect = None
        with patch.object(self.bot, "prepare_plan", side_effect=ValueError("private source")):
            with self.assertLogs("root", level="WARNING"):
                self.submit("/replay 2026-10-13 06:47 " + self.source, number=43)
        self.assertIn("Этап: подготовка строк.", self.telegram.message.call_args.args[1])
        self.assertNotIn("private source", self.telegram.message.call_args.args[1])
        self.critic.plan.assert_not_called()

    def test_ignore_shows_reviewer_approved_reply_and_classification(self):
        self.model.plan.return_value = plan("ignore", message="Исходный черновик планировщика.")
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "",
                                         "reply": "Поняла, это пожелание на будущее."}
        self.submit("/replay 2026-10-13 06:47 Интересная мысль.")
        result = self.telegram.message.call_args.args[1]
        self.assertIn("Проект ответа для обычной записи\n«Поняла, это пожелание на будущее.»", result)
        self.assertIn("без события", result)
        self.assertNotIn("Исходный черновик", result)

    def test_query_classification_cannot_start_a_real_diary_evidence_read(self):
        self.model.plan.return_value = plan("query", message="Назови последние события.")
        real_read = self.sheets.read

        def read(area):
            self.assertFalse(area.startswith(("'События'", "'Входящие'")), area)
            return real_read(area)

        self.sheets.read = read
        self.submit("/replay 2026-10-13 06:47 Какие упражнения были вчера?")
        self.model.plan.assert_called_once()
        self.assertLessEqual(self.critic.plan.call_count, 1)
        self.telegram.message.assert_called_once()
        self.assertIn("учеб", self.telegram.message.call_args.args[1].lower())

    def test_approved_clarification_does_not_replace_the_open_diary_question(self):
        question = "Сколько минут длилась прогулка?"
        self.model.plan.return_value = plan("clarify", message=question)
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": question}
        self.submit("/replay 2026-10-13 06:47 Гулял некоторое время.")
        self.critic.plan.assert_called_once()
        self.telegram.message.assert_called_once()
        text = self.telegram.message.call_args.args[1]
        self.assertIn("учеб", text.lower())
        self.assertIn(question, text)

    def test_captioned_photo_is_reviewed_in_memory_and_never_added_to_originals(self):
        image = b"\xff\xd8\xffsynthetic-photo-content"
        caption = "Учебное изображение."
        self.telegram.media.return_value = image
        self.submit(caption="/replay 2026-10-13 06:47 " + caption,
                    photo=[{"file_id": "thumb", "file_size": 5}, {"file_id": "large", "file_size": len(image)}])
        self.telegram.media.assert_called_once_with("large", len(image))
        self.model.plan.assert_called_once()
        self.critic.plan.assert_called_once()
        self.assertIn("Review fixtures", self.critic.plan.call_args.args[0])
        for model in (self.model, self.critic):
            self.assertEqual(model.plan.call_args.args[1]["text"], caption)
            self.assertEqual(model.plan.call_args.args[-1], (image, "image/jpeg"))
        self.assertIn("учеб", self.telegram.message.call_args.args[1].lower())
        self.assertFalse(any(self.directory.rglob("*.jpg")))
        for file in self.directory.iterdir():
            if file.is_file():
                self.assertNotIn(image, file.read_bytes())
        self.assertNotIn(caption, "\n".join(self.bot.db.iterdump()))

    def test_rejected_send_reuses_reviewed_text_without_another_model_call(self):
        for number, rejection in [(51, TelegramFloodWait(3)), (52, ProviderError("Telegram", 429))]:
            with self.subTest(error=type(rejection).__name__):
                self.telegram.message.reset_mock()
                self.model.plan.reset_mock()
                self.critic.plan.reset_mock()
                command = "/replay 2026-10-13 06:47 " + self.source
                self.telegram.message.side_effect = rejection
                with self.assertRaises(ProviderError):
                    self.submit(command, number=number, message_id=900 + number)
                self.model.plan.assert_called_once()
                self.critic.plan.assert_called_once()
                self.telegram.message.side_effect = self.receipt
                self.submit(command, number=number, message_id=900 + number)
                self.model.plan.assert_called_once()
                self.critic.plan.assert_called_once()
                self.assertEqual(self.telegram.message.call_count, 2)
                first, second = self.telegram.message.call_args_list
                self.assertEqual(first, second)
                self.assertEqual(second.kwargs["reply_to_message_id"], 900 + number)
                self.assertIn("Проект ответа для обычной записи", second.args[1])
                self.assertNotIn(second.args[1], "\n".join(self.bot.db.iterdump()))

    def test_two_update_envelopes_for_one_source_get_only_one_answer(self):
        command = "/replay 2026-10-13 06:47 " + self.source
        self.submit(command, number=81, message_id=120)
        self.submit(command, number=84, message_id=120)
        self.model.plan.assert_called_once()
        self.critic.plan.assert_called_once()
        self.telegram.message.assert_called_once()
        self.assertEqual(self.telegram.message.call_args.kwargs["reply_to_message_id"], 120)

    def test_uncertain_send_is_never_repeated_even_by_a_fresh_worker(self):
        for number, outcome in enumerate((ProviderError("Telegram", "connection"), ProviderError("Telegram", 503),
                                           {"chat": {"id": 8}, "message_id": 700, "text": "wrong recipient"}), 61):
            with self.subTest(outcome=outcome):
                self.telegram.message.reset_mock()
                self.model.plan.reset_mock()
                self.critic.plan.reset_mock()
                self.telegram.message.side_effect = [outcome]
                command = "/replay 2026-10-13 06:47 " + self.source
                self.submit(command, number=number)
                # Same worker, then new process with the persisted redacted update.
                self.submit(command, number=number)
                self.bot.db.close()
                self.open_bot()
                self.submit("/replay", number=number, replay_interrupted=True, replay_version=2)
                self.submit(command, number=number)
                self.telegram.message.assert_called_once()
                self.model.plan.assert_called_once()
                self.critic.plan.assert_called_once()
                draft = self.telegram.message.call_args.args[1]
                self.assertNotIn(draft, "\n".join(self.bot.db.iterdump()))

    def test_legacy_marker_without_delivery_information_does_not_send_a_second_notice(self):
        self.submit("/replay", replay_interrupted=True)
        self.model.plan.assert_not_called()
        self.critic.plan.assert_not_called()
        self.telegram.message.assert_not_called()

    def test_flood_wait_reading_photo_can_retry_before_review_or_send(self):
        fields = {"caption": "/replay 2026-10-13 06:47 Учебное фото.",
                  "photo": [{"file_id": "sample", "file_size": 15}]}
        self.telegram.media.side_effect = [TelegramFloodWait(2), b"\xff\xd8\xfftest-photo"]
        with self.assertRaises(TelegramFloodWait):
            self.submit(number=71, **fields)
        self.model.plan.assert_not_called()
        self.critic.plan.assert_not_called()
        self.telegram.message.assert_not_called()
        self.submit(number=71, **fields)
        self.assertEqual(self.telegram.media.call_count, 2)
        self.model.plan.assert_called_once()
        self.critic.plan.assert_called_once()
        self.telegram.message.assert_called_once()
        self.assertIn("Проект ответа для обычной записи", self.telegram.message.call_args.args[1])

    def test_document_and_invalid_photo_do_not_reach_plan_or_reviewer(self):
        caption = "/replay 2026-10-13 06:47"
        self.submit(caption=caption, document={"file_id": "document", "mime_type": "image/jpeg"})
        self.telegram.media.assert_not_called()
        self.telegram.media.return_value = b"not a JPEG"
        self.submit(number=42, caption=caption, photo=[{"file_id": "bad-photo", "file_size": 10}])
        self.model.plan.assert_not_called()
        self.critic.plan.assert_not_called()
        self.assertFalse(any(self.directory.rglob("*.jpg")))

    def test_invalid_date_missing_source_forward_and_other_sender_never_reach_models(self):
        self.submit("/replay 2026-02-31 06:47 " + self.source)
        self.submit("/replay 2026-10-13 06:47", number=42)
        self.submit("/replay 2026-10-13 06:47 " + self.source, number=43, forward_origin={"type": "user"})
        self.submit("/replay 2026-10-13 06:47 " + self.source, number=44, user=8)
        self.submit("/replay 2026-10-13 06:47 " + self.source, number=45, **{"from": {"id": 8}})
        self.submit("/replay 2026-10-13 06:47 " + self.source, number=46, chat={"id": -81, "type": "group"})
        self.model.plan.assert_not_called()
        self.critic.plan.assert_not_called()
        self.bot.rules.read.assert_not_called()

    def test_disabled_worker_does_not_treat_replay_as_a_regular_record(self):
        self.bot.diary_replay_enabled = False
        self.submit("/replay 2026-10-13 06:47 " + self.source)
        self.model.plan.assert_not_called()
        self.critic.plan.assert_not_called()
        self.bot.rules.read.assert_not_called()
