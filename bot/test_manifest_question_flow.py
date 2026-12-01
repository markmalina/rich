# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from .diary_review import DiaryAudits, DiaryReviewer
from .ledger import MOSCOW, sheets_timestamp
from .main import Bot
from .test_intake_guards import plan
from .test_tracker import FakeGoogle


class OwnerWorkbook(FakeGoogle):
    def __init__(self):
        super().__init__()
        self.manifest = [[], [], [], [], ["Версия схемы", "rich-google-base-v1"], [], ["Подъём до 06:00"]]
        self.owner_reads = []

    def owner_diary_rows(self, source):
        self.owner_reads.append(source)
        if source == "manifest":
            return "Манифест", self.manifest
        if source == "inbox":
            return "Входящие", [row[:4] + row[5:6] for row in self.inbox]
        if source == "time_basis":
            return "Входящие", [[row[0], row[6], row[7]] for row in self.inbox]
        raise AssertionError(source)


class ManifestQuestionFlowTest(unittest.TestCase):
    def check_daily_question(self, *, recorded_clock):
        now = datetime(2026, 12, 1, 21, 0, tzinfo=MOSCOW)
        question = "Катрин, дай мои ошибки за сегодня"
        origin = "tg-7-40"
        event_id = origin + "-e1"
        workbook = OwnerWorkbook()
        workbook.inbox.append([origin, sheets_timestamp(now.replace(hour=6, minute=25)), "Telegram · текст",
                               "Я встал в 06:25" if recorded_clock else "Я встал", "", "",
                               "" if recorded_clock else f"|{event_id}|", ""])
        workbook.events.append(["2026-12-01", 385 / 1440, "Подъём", "Подъём", 1, "раз",
                                "", "", origin, "", "", event_id])
        initial_events = deepcopy(workbook.events)
        telegram, model, critic = Mock(), Mock(), Mock()
        bot = Bot(telegram, workbook, model, Path(self.enterContext(TemporaryDirectory())), 7)
        self.addCleanup(bot.db.close)
        bot.agent_name = "Катрин"
        bot.question_reviewer = DiaryReviewer(critic, "Review the evidence.")
        bot.diary_audits = DiaryAudits(bot.db)

        answer = ("По Манифесту подъём до 06:00. Сегодня ты встал в 06:25, на 25 минут позже."
                  if recorded_clock else "Подъём отмечен, но его время неизвестно. Сверить с 06:00 не получается.")
        model.plan.side_effect = [
            plan("query"),
            {"sources": ["events", "inbox"], "compare_manifest": True, "start_date": "2026-12-01",
             "end_date": "2026-12-01", "focus_terms": ["подъём"]},
            {"reply": answer, "grounding": "manifest_comparison" if recorded_clock else "insufficient",
             "support": ["Манифест!7", "События!2"], "clarification": None},
        ]
        critic.plan.return_value = {"verdict": "accept", "reply": "", "feedback": ""}
        telegram.message.side_effect = lambda chat, text: {"chat": {"id": chat}, "message_id": 88, "text": text}
        update = {"update_id": 41, "message": {"chat": {"type": "private", "id": 7}, "from": {"id": 7},
                                              "message_id": 41, "date": int(now.timestamp()), "text": question}}
        with bot.db:
            bot.db.execute("INSERT INTO receipts (id, received) VALUES (?, ?)", (41, now.isoformat()))
        bot.process_update(update)

        telegram.message.assert_called_once_with(7, answer)
        draft = model.plan.call_args_list[-1].args[1]
        self.assertEqual(draft["phase"], "answer")
        before, after = [call.args[1] for call in critic.plan.call_args_list]
        self.assertEqual((before["phase"], before["proposed_reply"]), ("before_answer", answer))
        self.assertEqual((after["phase"], after["telegram_text"]), ("after_delivery", answer))
        for evidence in (draft["evidence"], before["query_evidence"], after["query_evidence"]):
            self.assertTrue(evidence["complete"])
            sources = evidence["sources"]
            self.assertEqual(sources["manifest"]["records"], [{"ref": "Манифест!7", "values": ["Подъём до 06:00"]}])
            event, = sources["events"]["records"]
            self.assertEqual((event["ref"], event["values"][1]), ("События!2", "06:25:00"))
            self.assertEqual(event["values"][-1], "Время события" if recorded_clock
                             else "Время сообщения, время события неизвестно")
            original, = sources["inbox"]["records"]
            self.assertEqual(original["values"][0], origin)
            self.assertEqual(original["values"][3], workbook.inbox[0][3])
        for source in ("manifest", "time_basis", "inbox"):
            self.assertEqual(workbook.owner_reads.count(source), 2)
        self.assertEqual([row[0] for row in workbook.inbox], [origin, "tg-7-41"])
        self.assertEqual(workbook.inbox[-1][3], question)
        self.assertEqual(workbook.events, initial_events)

    def test_manifest_and_fact_reach_both_reviews(self):
        self.check_daily_question(recorded_clock=True)

    def test_message_clock_cannot_establish_a_violation(self):
        self.check_daily_question(recorded_clock=False)
