# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from .diary_learning import DiaryLearning, FEEDBACK_SCHEMA, REVISION_MARKER
from .diary_query import _event_clock_basis
from .ledger import current_events, ledger_rows
from .main import Bot
from .providers import ProviderError
from .test_tracker import ACTIONS, FakeGoogle, NOW, event


def decision(route, **fields):
    return {**dict.fromkeys(FEEDBACK_SCHEMA["properties"]), "route": route,
            "field": "none", "shared_code": "none", **fields}


class LearningSheet(FakeGoogle):
    def __init__(self):
        super().__init__()
        self.manifest = [["Ручное правило", "Учитывай только выполненное."]]
        self.basis = {}
        self.revisions = set()
        self.replacements = 0

    def read(self, area):
        if area == "'Манифест'!A7:D50":
            return self.manifest
        if area.startswith("'Входящие'!F"):
            return []
        return super().read(area)

    def owner_diary_rows(self, source):
        if source == "manifest":
            return "Манифест", [*([[]] * 6), *self.manifest]
        if source == "time_basis":
            return "Входящие", [[row[0], self.basis.get(row[0], ""),
                                 REVISION_MARKER if row[0] in self.revisions else ""] for row in self.inbox]
        if source == "inbox":
            return "Входящие", [[*row[:4], row[5]] for row in self.inbox]
        raise AssertionError(source)

    def append_manifest_rule(self, title, rule, operation_id):
        for index, row in enumerate(self.manifest, 7):
            if row[1] == rule:
                return index
        self.manifest.append([title, rule, operation_id])
        return len(self.manifest) + 6

    def revise_diary_event(self, before, after, *, message_time):
        active = [row for row in current_events(self.events) if row[11] == before[0][11]]
        if active == list(after):
            return
        if active != list(before):
            raise ProviderError("Apps Script", "operation rejected (diary conflict)")
        self.events.extend(after)
        self.revisions.add(after[0][8])
        self.basis[after[0][8]] = f"|{after[0][11]}|" if message_time else ""
        self.replacements += 1


class DiaryLearningTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.sheets, self.telegram, self.model, self.critic = LearningSheet(), Mock(), Mock(), Mock()
        self.bot = Bot(self.telegram, self.sheets, self.model, directory, 7)
        self.addCleanup(self.bot.db.close)
        self.bot.agent_name = "Катрин"
        self.bot.diary_learning = DiaryLearning(self.bot, self.critic, "Feedback instructions", directory / "shared.db")
        self.sheets.inbox.append(["tg-7-10", 0, "Telegram", "Сделала 16 отжиманий", "", "", "", ""])
        self.sheets.events, self.sheets.basis["tg-7-10"] = ledger_rows([
            event("activity", action="Отжимание", quantity=16, summary="16 отжиманий"),
            event("fact", action="Яблоко", quantity=1),
        ], "tg-7-10", NOW, ACTIONS, None)

    def send(self, text, number=11, reply=None):
        message = {"chat": {"id": 7, "type": "private"}, "from": {"id": 7},
                   "message_id": number, "date": int(NOW.timestamp()), "text": text}
        if reply is not None:
            message["reply_to_message"] = reply
        self.bot.handle(number, message, NOW)
        return self.telegram.message.call_args.args[1]

    @staticmethod
    def original():
        return {"message_id": 10, "from": {"id": 7}, "text": "Сделала 16 отжиманий"}

    def active_event(self, number=1):
        return next(row for row in current_events(self.sheets.events) if row[11] == f"tg-7-10-e{number}")

    def set_purchase(self):
        self.sheets.inbox[0][3] = "Купила две кружки за 60 рублей"
        self.sheets.events, self.sheets.basis["tg-7-10"] = ledger_rows([
            event("purchase", summary="Кружки", quantity=2, unit="шт.", amount=60, currency="RUB",
                  account="Дом", payment_account="Карта", party="Магазин"),
        ], "tg-7-10", NOW, ACTIONS, None)
        return {"message_id": 10, "from": {"id": 7}, "text": self.sheets.inbox[0][3]}

    def test_purchase_amount_creates_one_paired_revision_and_can_be_undone(self):
        target = self.set_purchase()
        self.critic.plan.return_value = decision("record", row=2, field="amount", value="125,50", evidence="125,50")
        text = "Исправь сумму на 125,50 ₽"
        self.assertIn("Стало — 125.5 RUB", self.send(text, reply=target))
        pair = current_events(self.sheets.events)
        self.assertTrue(pair[0][2].endswith(" · итог 125.5 RUB"))
        self.assertEqual([row[4] for row in pair], [2, -125.5])
        self.assertEqual([row[13] for row in pair], ["Дом", "Карта"])
        self.bot.put("response", None)
        self.bot.db.execute("UPDATE diary_feedback SET response=NULL WHERE update_id=11")
        self.assertIn("Стало — 125.5 RUB", self.send(text, reply=target))
        self.assertEqual(len(self.sheets.events), 4)
        correction = {"message_id": 11, "from": {"id": 7}, "text": text}
        self.assertIn("Отменила поправку", self.send("/undo", number=12, reply=correction))
        self.assertEqual([row[4] for row in current_events(self.sheets.events)], [2, -60])
        self.assertEqual(len(self.sheets.events), 6)

    def test_purchase_rejects_wrong_currency_implicit_amount_and_extra_precision(self):
        target = self.set_purchase()
        for update_id, (text, value) in enumerate((
            ("Исправь сумму на 125 EUR", "125"),
            ("Исправь на 125", "125"),
            ("Исправь сумму на 125,501 ₽", "125,501"),
            ("Исправь сумму на 0 ₽", "0"),
        ), 11):
            with self.subTest(text=text):
                self.critic.plan.return_value = decision("record", row=2, field="amount", value=value, evidence=value)
                self.assertIn("Валюта записи — RUB", self.send(text, number=update_id, reply=target))
        self.assertEqual(len(self.sheets.events), 2)

    def test_purchase_time_changes_both_active_rows(self):
        target = self.set_purchase()
        self.critic.plan.return_value = decision("record", row=1, field="time", value="09:30", evidence="09:30")
        self.assertIn("Стало — 09:30:00", self.send("Исправь время на 09:30", reply=target))
        self.assertEqual([row[1] for row in current_events(self.sheets.events)], ["09:30:00", "09:30:00"])
        self.assertEqual(self.sheets.basis["tg-7-11"], "")

    def test_explicit_correction_and_rule_are_reported_separately_and_retry_once(self):
        self.critic.plan.return_value = decision("record_and_personal", row=1, field="quantity", value="12",
                                                evidence="12 повторений", title="Отжимания",
                                                rule="При нескольких подходах записывать каждый отдельно.")
        text = "Исправь на 12 повторений. Впредь записывай каждый подход отдельно."
        confirmation = self.send(text, reply=self.original())
        self.assertIn("Стало — 12 повт.", confirmation)
        self.assertIn("Сохранила в твоём Манифесте", confirmation)
        self.bot.put("response", None)
        self.bot.db.execute("UPDATE diary_feedback SET response=NULL WHERE update_id=11")
        self.assertEqual(confirmation, self.send(text, reply=self.original()))
        self.assertEqual(self.sheets.replacements, 1)
        self.assertEqual(len(self.sheets.manifest), 2)

    def test_ambiguous_record_does_not_apply_the_attached_rule(self):
        self.critic.plan.return_value = decision("record_and_personal", row=17, field="quantity", value="12",
                                                evidence="12 повторений", title="Отжимания", rule="Сохранять подходы.")
        text = "Исправь на 12 повторений. Впредь сохраняй подходы."
        self.assertIn("Не нашла подтверждённую строку", self.send(text, reply=self.original()))
        self.assertEqual(len(self.sheets.manifest), 1)

    def test_patch_selects_one_linked_row_and_repeats_safely(self):
        self.critic.plan.return_value = decision("record", row=1, field="quantity", value="12", evidence="12 повторений")
        original_neighbor = list(self.sheets.events[1])
        self.bot.diary_learning.remember_reply(22, "tg-7-10")
        reply = {"message_id": 22, "from": {"is_bot": True}, "text": "Записала 16"}
        self.assertIn("Исправила запись", self.send("Исправь на 12 повторений", reply=reply))
        self.bot.put("response", None)
        self.bot.db.execute("UPDATE diary_feedback SET response=NULL WHERE update_id=11")
        self.assertIn("Исправила запись", self.send("Исправь на 12 повторений", reply=reply))
        self.assertEqual(self.sheets.events[0][4], 16)
        self.assertEqual(self.active_event()[2:5], ["12 отжиманий", "Отжимание", 12])
        self.assertEqual(self.sheets.events[1], original_neighbor)
        self.assertEqual(self.sheets.replacements, 1)
        self.critic.plan.assert_called_once()

    def test_personal_rule_is_read_on_the_next_message_and_other_rules_are_unchanged(self):
        self.critic.plan.return_value = decision("personal", title="Моя зарядка", rule="Слово разминка означает зарядку.",
                                                evidence="разминка означает зарядку")
        self.assertIn("Сохранила в твоём Манифесте", self.send("Впредь разминка означает зарядку."))
        self.assertEqual(self.sheets.manifest[0][0], "Ручное правило")
        self.assertEqual(len(self.sheets.manifest), 2)
        self.assertIn("Слово разминка означает зарядку.", self.bot.diary_instructions()[1])
        self.assertNotIn("rich-feedback", self.bot.diary_instructions()[1])
        self.assertEqual(self.sheets.replacements, 0)

    def test_numeric_patch_rejects_wrong_unit_even_when_the_model_omits_it(self):
        self.critic.plan.return_value = decision("record", row=1, field="quantity", value="2", evidence="2")
        examples = ("Исправь на 2 кг", "Исправь на 2кг", "Исправь на 12 кг", "Исправь на 2%", "Исправь на −2")
        for update_id, text in enumerate(examples, 11):
            with self.subTest(text=text):
                reply = self.send(text, number=update_id, reply=self.original())
                self.assertIn("одним числом в «повт.»", reply)
        self.assertEqual(self.sheets.events[0][4], 16)
        self.assertEqual(self.sheets.replacements, 0)

    def test_numeric_patch_converts_compatible_units_and_confirms_stored_value(self):
        self.sheets.events[1][5] = "г"
        self.critic.plan.return_value = decision("record", row=2, field="quantity", value="0,25", evidence="0,25 кг")
        reply = self.send("Исправь на 0,25 кг.", reply=self.original())
        self.assertIn("250 г", reply)
        self.assertEqual(self.active_event(2)[4:6], [250, "г"])

    def test_duration_rejects_weight_and_handles_a_single_explicit_hour(self):
        self.critic.plan.return_value = decision("record", row=1, field="duration", value="2", evidence="2")
        self.assertIn("одним числом в «мин»", self.send("Исправь на 2 кг", reply=self.original()))
        self.assertIn("120 мин", self.send("Исправь на 2 часа", number=12, reply=self.original()))
        self.assertEqual(self.active_event()[6], 120)

    def test_numeric_patch_asks_about_alternatives_and_accepts_a_bare_number_with_punctuation(self):
        self.critic.plan.return_value = decision("record", row=1, field="quantity", value="11", evidence="11")
        reply = self.send("Исправь на 11 или 12", reply=self.original())
        self.assertIn("Укажи новое значение", reply)
        self.assertIn("11 повт.", self.send("Исправь на 11.", number=12, reply=self.original()))
        self.assertEqual(self.active_event()[4], 11)

    def test_undo_restores_the_prior_value_as_a_new_revision_once(self):
        self.critic.plan.return_value = decision("record", row=1, field="quantity", value="12", evidence="12")
        self.assertIn("Было — 16 повт.\nСтало — 12 повт.", self.send("Исправь на 12", reply=self.original()))
        correction = {"message_id": 11, "from": {"id": 7}, "text": "Исправь на 12"}
        self.assertIn("Отменила поправку", self.send("Отмени поправку", number=12, reply=correction))
        self.bot.put("response", None)
        self.bot.db.execute("UPDATE diary_feedback SET response=NULL WHERE update_id=12")
        self.assertIn("Отменила поправку", self.send("Отмени поправку", number=12, reply=correction))
        self.assertEqual(self.active_event()[4], 16)
        self.assertEqual([row[4] for row in self.sheets.events if row[11] == "tg-7-10-e1"], [16, 12, 16])
        self.assertIn("на сообщение с последней поправкой", self.send("Отмени поправку", number=13, reply=correction))
        self.assertEqual(self.sheets.replacements, 2)

    def test_exact_time_and_undo_preserve_time_provenance(self):
        key = self.active_event()[11]
        self.sheets.basis["tg-7-10"] = f"|{key}|"
        self.critic.plan.return_value = decision("record", row=1, field="time", value="06:45", evidence="06:45")
        self.send("Исправь время на 06:45", reply=self.original())
        _, rows = self.sheets.owner_diary_rows("time_basis")
        self.assertEqual(_event_clock_basis(self.active_event(), {row[0]: row for row in rows}), "Время события")
        self.assertEqual(self.sheets.basis["tg-7-10"], f"|{key}|")
        correction = {"message_id": 11, "from": {"id": 7}, "text": "Исправь время на 06:45"}
        self.assertIn("Отменила поправку", self.send("/undo", number=12, reply=correction))
        _, rows = self.sheets.owner_diary_rows("time_basis")
        self.assertEqual(_event_clock_basis(self.active_event(), {row[0]: row for row in rows}),
                         "Время сообщения, время события неизвестно")

    def test_adjacent_plain_feedback_uses_one_confirmed_recent_event_only(self):
        self.bot.diary_learning.remember_reply(11, "tg-7-10")
        self.critic.plan.return_value = decision("record", row=1, field="quantity", value="12", evidence="12")
        self.assertIn("Ответь на исходное сообщение", self.send("Исправь на 12", number=12))
        self.assertEqual(self.active_event()[4], 16)
        self.sheets.events.pop(1)
        self.assertIn("Стало — 12 повт.", self.send("Нет, было 12", number=13))
        self.assertEqual(self.active_event()[4], 12)

    def test_shared_activation_uses_only_synthetic_rules_and_examples(self):
        self.critic.plan.return_value = decision("shared", shared_code="intent_is_not_event",
                                                evidence="план отдельный", rule="Закрытая фраза")
        self.model.plan.return_value = {"cases": ["skip", "record", "skip"]}
        self.assertIn("Общее правило проверила и добавила",
                      self.send("Поправка: план отдельный от факта.", reply=self.original()))
        payload = self.model.plan.call_args.args[1]
        self.assertNotIn("Закрытая фраза", str(payload))
        self.assertNotIn("Сделала 16 отжиманий", str(payload))
        self.assertIn("при прямом указании", self.bot.diary_instructions()[1])
        self.assertEqual(len(self.sheets.manifest), 1)
        self.assertEqual(self.sheets.replacements, 0)

    def test_bad_evidence_and_failed_shared_check_leave_working_state_alone(self):
        self.critic.plan.return_value = decision("record", row=1, field="quantity", value="13", evidence="12 повторений")
        self.assertIn("Укажи новое значение", self.send("Исправь на 12 повторений", reply=self.original()))
        self.critic.plan.return_value = decision("shared", shared_code="intent_is_not_event", evidence="это был план")
        self.model.plan.return_value = {"cases": ["record", "record", "record"]}
        self.assertIn("не пройдена", self.send("Поправка: это был план.", number=12, reply=self.original()))
        self.assertEqual(self.sheets.events[0][4], 16)
        self.assertEqual(self.bot.diary_learning.shared_instructions(), "")

    def test_preexisting_clarification_is_not_reclassified_as_learning(self):
        self.bot.put("question", {"origin": "tg-7-10"})
        update = {"chat": {"id": 7}, "reply_to_message": self.original()}
        self.assertIsNone(self.bot.diary_learning.handle(11, update, "12 повторений"))
        self.critic.plan.assert_not_called()

    def test_spoken_feedback_uses_transcript_instead_of_creating_a_second_event(self):
        audio = self.bot.directory / "fixture.ogg"
        audio.write_bytes(b"synthetic audio")
        self.model.transcribe.return_value = "Исправь на 12 повторений"
        self.critic.plan.return_value = decision("record", row=1, field="quantity", value="12", evidence="12 повторений")
        message = {"chat": {"id": 7, "type": "private"}, "from": {"id": 7}, "message_id": 11,
                   "date": int(NOW.timestamp()), "voice": {"file_id": "fixture"}, "reply_to_message": self.original()}
        with patch.object(self.bot, "save_receipt_file", return_value=audio):
            self.bot.handle(11, message, NOW)
        self.assertIn("Исправила запись", self.telegram.message.call_args.args[1])
        self.assertEqual(len(current_events(self.sheets.events)), 2)
        self.assertEqual(self.active_event()[4], 12)
        self.model.plan.assert_not_called()
