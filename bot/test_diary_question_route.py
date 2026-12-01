# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from .diary_review import DiaryAudits, DiaryReviewer, UNCONFIRMED_REVIEW
from .main import Bot
from .providers import ProviderError, TelegramFloodWait
from .test_tracker import FakeGoogle, NOW


class QuestionRouteTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.sheets = FakeGoogle()
        self.telegram, self.model, self.critic = Mock(), Mock(), Mock()
        self.bot = Bot(self.telegram, self.sheets, self.model, self.home, 7)
        self.addCleanup(self.bot.db.close)
        self.bot.agent_name = "Катрин"
        self.bot.diary_audits = DiaryAudits(self.bot.db)
        self.bot.question_reviewer = DiaryReviewer(self.critic, "Review fixtures")
        self.sent = []
        self.telegram.message.side_effect = self.deliver
        self.selection = {"sources": ["events", "manifest"], "start_date": "2026-12-01",
                          "end_date": "2026-12-01", "focus_terms": []}
        self.producer_phases = []
        self.model.plan.side_effect = self.produce
        self.critic_phases = []
        self.critic.plan.side_effect = self.check
        self.posts = 0

    def process(self, message):
        update = {"update_id": message["message_id"], "message": message}
        self.bot.receive([update])
        self.bot.process_update(update)

    def deliver(self, user, text):
        self.sent.append((user, text))
        return {"chat": {"id": user}, "message_id": len(self.sent), "text": text}

    def produce(self, instructions, payload, schema, image=None):
        phase = payload.get("phase", "classify")
        self.producer_phases.append(phase)
        if phase == "classify":
            return {"decision": "query", "continues": False, "extracted": None}
        if phase == "select":
            return self.selection
        self.assertEqual(phase, "answer")
        answer = "Встал в " + payload["evidence"]["sources"]["events"]["records"][0]["time"] + "."
        return {"reply": answer, "grounding": "evidence", "support": ["event:fixture"]}

    def check(self, rules, payload, schema):
        self.critic_phases.append(payload["phase"])
        if payload["phase"] == "after_delivery":
            self.posts += 1
        return {"verdict": "accept", "reply": payload.get("proposed_reply", ""), "feedback": ""}

    @staticmethod
    def evidence(clock):
        return {"sources": {"events": {"records": [{"ref": "event:fixture", "time": clock}],
                                      "coverage": "complete"}}}

    @staticmethod
    def message(user=7):
        return {"chat": {"type": "private", "id": user}, "from": {"id": user}, "message_id": 41,
                "date": int(NOW.timestamp()), "text": "Катрин, во сколько я сегодня встал?"}

    def test_sent_receipt_review_reads_again_and_corrects_without_recording(self):
        def critic(rules, payload, schema):
            self.check(rules, payload, schema)
            if payload["phase"] == "after_delivery" and self.posts == 1:
                return {"verdict": "revise", "feedback": "Уточни время из свежих записей.", "reply": ""}
            return {"verdict": "accept", "reply": payload.get("proposed_reply", ""), "feedback": ""}

        self.critic.plan.side_effect = critic
        evidence = [self.evidence(clock) for clock in ("06:10", "06:15", "06:15", "06:15")]
        with patch("bot.main.read_diary_evidence", side_effect=evidence) as reader:
            self.process(self.message())
            self.process(self.message())
        self.assertEqual(self.sent, [(7, "Встал в 06:10."), (7, "Уточняю предыдущий ответ.\nВстал в 06:15.")])
        self.assertEqual(self.producer_phases, ["classify", "select", "answer", "select", "answer"])
        self.assertEqual(self.critic_phases, ["before_answer", "after_delivery"] * 2)
        self.assertEqual(reader.call_count, 4)
        self.assertTrue(all(call.args == (self.sheets,) and call.kwargs["exclude_origin"] == "tg-7-41"
                            for call in reader.call_args_list))
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertEqual(self.sheets.events, [])
        self.assertIsNone(self.bot.event_writes.find(7, 41))

    def test_exhausted_manifest_review_delivers_an_independently_reviewed_status(self):
        question = self.message()
        question["text"] = "Дай мои ошибки за сегодня"
        self.selection["sources"] = ["events"]

        def produce(rules, payload, schema, image=None):
            if payload.get("phase") != "answer":
                return self.produce(rules, payload, schema, image)
            self.assertTrue(payload["selection"]["compare_manifest"])
            self.assertIn("manifest", payload["selection"]["sources"])
            return {"reply": "Прочитала записи за день.", "grounding": "insufficient", "support": []}

        def critic(rules, payload, schema):
            self.check(rules, payload, schema)
            if payload["unconfirmed_answer"]:
                self.assertEqual(rules, UNCONFIRMED_REVIEW)
                self.assertNotIn("query_evidence", payload)
                return {"verdict": "accept", "feedback": "", "reply": ""}
            return {"verdict": "revise", "feedback": "Подтверди критерий.", "reply": ""}

        self.model.plan.side_effect = produce
        self.critic.plan.side_effect = critic
        with patch("bot.main.read_diary_evidence", return_value=self.evidence("06:30")) as reader:
            self.process(question)
        self.assertEqual(self.critic_phases, ["before_answer"] * 4 + ["after_delivery"])
        self.assertEqual(reader.call_count, 4)
        user, reply = self.sent[0]
        self.assertEqual(user, 7)
        self.assertIn("не смогла надёжно подтвердить расхождения с Манифестом", reply)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sheets.events, [])

    def test_bound_voice_uses_own_base_across_deferred_delivery(self):
        other = FakeGoogle()
        other.spreadsheet_id = "private-second-fixture"
        original_read = other.read
        other.read = lambda area: [] if area == "'Входящие'!F2" else original_read(area)
        self.bot.install_bound_sheets({8: other}, Mock())
        self.bot.bound_rules.read.return_value = ("rev", "rules", [])
        self.telegram.media.return_value = b"fixture-voice"
        self.model.transcribe.return_value = "Во сколько я вчера встал?"
        message = self.message(8)
        del message["text"]
        message["voice"] = {"file_id": "fixture", "mime_type": "audio/ogg"}
        self.telegram.message.side_effect = TelegramFloodWait(3)
        with patch("bot.main.verify_ledger_schema"), patch("bot.main.read_diary_evidence",
                return_value=self.evidence("08:12")) as reader:
            with self.assertRaises(TelegramFloodWait):
                self.process(message)
            phase, job = self.bot.diary_audits.get(41)
            self.assertEqual(phase, "ready")
            self.assertEqual(job["request"]["transcript"], "Во сколько я вчера встал?")
            self.telegram.message.side_effect = self.deliver
            self.bot.resume_diary_audit(41, phase, job)
            self.assertTrue(all(call.args == (other,) for call in reader.call_args_list))
        self.assertEqual(self.sent, [(8, "Встал в 08:12.")])
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))
        self.assertEqual(self.sheets.inbox, [])
        self.assertEqual(len(other.inbox), 1)
        self.assertEqual(other.events, [])
        self.model.transcribe.assert_called_once()

    def test_clarification_is_scoped_to_the_answer_and_checked_before_and_after(self):
        original = "Сколько я гулял?"
        clarification = "За какой день?"
        legacy_pending = {"origin": "tg-7-10", "received": NOW.isoformat(), "sent": NOW.isoformat(),
                          "text": "Я оплатил", "question": "Сколько рублей?"}
        self.bot.put("question", legacy_pending)
        seen = []

        def produce(rules, payload, schema, image=None):
            phase = payload.get("phase", "classify")
            if phase == "classify":
                return {"decision": "query" if payload["text"] == original else "clarify",
                        "continues": payload["text"] == "за вчера", "extracted": None}
            if phase == "select":
                seen.append((payload["text"], phase, payload["previous_question"]))
                return dict(self.selection, compare_manifest=False)
            self.assertEqual(phase, "answer")
            seen.append((payload["text"], phase, payload["previous_question"]))
            if payload["text"] == original:
                return {"reply": clarification, "grounding": "insufficient", "support": [],
                        "clarification": clarification}
            return {"reply": "Гулял 15 минут.", "grounding": "evidence", "support": ["event:fixture"],
                    "clarification": None}

        def review(rules, payload, schema):
            seen.append((payload["text"], payload["phase"], payload["continuation"]))
            return {"verdict": "accept", "feedback": "", "reply": ""}

        self.model.plan.side_effect = produce
        self.critic.plan.side_effect = review
        with patch("bot.main.read_diary_evidence", return_value=self.evidence("08:12")):
            self.process(dict(self.message(), text=original))
            self.assertEqual(self.bot.get("question")["question"], clarification)
            self.process(dict(self.message(), message_id=42, text="за вчера"))
        prior = {"text": original, "question": clarification}
        for phrase, phase, previous in seen:
            self.assertEqual(previous, prior if phrase == "за вчера" else None, (phrase, phase))
        self.assertEqual(len(seen), 8)
        self.assertEqual(self.bot.get("question"), legacy_pending)
        self.assertEqual([text for _, text in self.sent], [clarification, "Гулял 15 минут."])
        self.assertEqual(self.sheets.events, [])

    def test_question_about_named_practice_creates_no_practice(self):
        for number, ending in enumerate(("?", "", "? Ответь, пожалуйста."), start=41):
            text = "Моя практика: прогулки. Сколько раз я гулял за неделю" + ending
            with patch("bot.main.read_diary_evidence", return_value=self.evidence("08:12")):
                self.process(dict(self.message(), message_id=number, text=text))
        self.assertEqual(self.posts, 3)
        self.assertEqual([row[2] for row in self.sheets.inbox], ["Telegram · текст"] * 3)
        self.assertEqual(self.sheets.events, [])

    def test_access_denial_after_delivery_stops_before_reusing_evidence(self):
        with patch("bot.main.read_diary_evidence", side_effect=[self.evidence("08:12"),
                   ProviderError("Google Sheets", 403)]) as read:
            self.process(self.message())
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.critic_phases, ["before_answer"])
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("08:12", self.sent[-1][1])
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))
        self.assertEqual(self.sheets.events, [])

    def test_expired_binding_never_delivers_pending_answer(self):
        self.bot.diary_audits.save(41, "ready", {"chat": 8, "question_base": "retired"})
        self.bot.resume_diary_audit(41, *self.bot.diary_audits.get(41))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.bot.diary_audits.get(41), ("done", {}))
