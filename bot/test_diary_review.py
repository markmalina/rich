# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from .diary_review import DiaryReviewer
from .main import Bot
from .providers import ProviderError
from .test_tracker import FakeGoogle, NOW, event


class DiaryReviewTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.sheets, self.telegram, self.model, self.critic = FakeGoogle(), Mock(), Mock(), Mock()
        self.bot = Bot(self.telegram, self.sheets, self.model, self.directory, 7)
        self.addCleanup(self.bot.db.close)
        self.bot.diary_recovery = True
        self.bot.diary_reviewer = DiaryReviewer(self.critic, "Review fixtures")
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
            self.assertFalse(self.sheets.events)
            self.assertEqual(payload["text"], self.message["text"])
            self.assertEqual(payload["planned_rows"][0]["duration_minutes"], "")
            if payload["planned_rows"][0]["quantity"] == 10:
                return {"verdict": "revise", "feedback": "В исходнике 15 отжиманий.", "reply": ""}
            return {"verdict": "accept", "feedback": "", "reply": reply}

        self.critic.plan.side_effect = verify_candidate
        self.bot.dispatch(41, self.message, NOW)
        self.bot.dispatch(41, self.message, NOW)

        self.assertEqual(self.model.plan.call_count, 2)
        self.assertEqual(self.critic.plan.call_count, 2)
        self.assertEqual(self.model.plan.call_args.args[1]["review_feedback"], "В исходнике 15 отжиманий.")
        self.assertEqual([row[4] for row in self.sheets.events], [15])
        self.assertEqual(self.telegram.message.call_args.args, (7, reply))

    def test_two_rejections_preserve_only_source(self):
        self.model.plan.return_value = self.plan(10)
        self.critic.plan.return_value = {"verdict": "revise", "feedback": "Число отличается.", "reply": ""}
        self.bot.dispatch(41, self.message, NOW)
        self.assertEqual(self.critic.plan.call_count, 2)
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertFalse(self.sheets.events)
        self.assertIn("пока не подтверждена", self.telegram.message.call_args.args[1])

    def test_unavailable_critic_stops_before_writing_events(self):
        self.model.plan.return_value = self.plan(15)
        self.critic.plan.side_effect = ProviderError("OpenAI", 503)
        self.bot.dispatch(41, self.message, NOW)
        self.assertEqual(self.critic.plan.call_count, 1)
        self.assertEqual(len(self.sheets.inbox), 1)
        self.assertFalse(self.sheets.events)
        self.assertIn("сверка не завершилась", self.telegram.message.call_args.args[1])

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
        self.critic.plan.assert_called_once()
