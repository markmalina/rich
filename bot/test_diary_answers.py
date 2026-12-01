# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import unittest
from unittest.mock import Mock

from .diary_answers import QuestionNeedsRevision, answer_question, plan_question
from .diary_review import DiaryReviewer
from .providers import ProviderError


class DiaryAnswersTest(unittest.TestCase):
    def setUp(self):
        self.model, self.critic = Mock(), Mock()
        self.reviewer = DiaryReviewer(self.critic, "Review actual diary evidence.")
        self.request = {
            "channel": "private", "assistant": "Катрин", "text": "Где мои поступки вчера расходились с Манифестом?",
            "sent_at_msk": "2026-03-01T00:15:00+03:00", "transcript": "",
            "actions": ["личный каталог из другой задачи"],
        }
        self.selection = {
            "sources": ["events", "inbox", "manifest"], "start_date": "2026-02-28", "end_date": "2026-02-28",
            "focus_terms": ["подъём"],
        }
        self.evidence = {"complete": False, "sources": {
            "events": {"records": [{"ref": "События!2", "values": ["2026-02-28", "07:30", "Подъём"]}]},
            "manifest": {"records": [{"ref": "Манифест!3", "values": ["Вставать до 7:00"]}]},
            "inbox": {"records": [], "complete": False, "issues": ["частичный охват"]},
        }}
        self.reply = "Вчера подъём был в 7:30, на полчаса позже твоего правила. По остальным записям данных недостаточно."

    def test_scoped_plan_gets_moscow_clock_and_feedback_without_loading_local_private_rules(self):
        self.model.plan.return_value = {**self.selection, "sources": ["manifest", "manifest", "events"]}
        selection = plan_question(self.model, {**self.request, "review_feedback": "Проверь также Манифест."}, "личная тайна")
        self.assertEqual(selection["sources"], ["manifest", "events"])
        instructions, payload, _ = self.model.plan.call_args.args
        self.assertEqual(payload["sent_at_msk"], "2026-03-01T00:15:00+03:00")
        self.assertEqual(payload["review_feedback"], "Проверь также Манифест.")
        self.assertNotIn("actions", payload)
        self.assertNotIn("личная тайна", instructions + repr(payload))

    def test_manifest_comparison_reads_rules_and_observations_and_requires_both_references(self):
        for initial in (["events"], ["manifest"], ["inbox"]):
            self.model.plan.return_value = {**self.selection, "sources": initial, "compare_manifest": True}
            selection = plan_question(self.model, self.request, "")
            self.assertIs(selection["compare_manifest"], True)
            self.assertIn("manifest", selection["sources"])
            self.assertTrue({"events", "inbox"}.intersection(selection["sources"]))
        for refs in (["События!2"], ["Манифест!3"]):
            self.model.plan.return_value = {"reply": self.reply, "grounding": "manifest_comparison", "support": refs}
            with self.assertRaises(QuestionNeedsRevision):
                answer_question(self.model, self.request, self.selection, self.evidence, "")
        self.model.plan.return_value = {"reply": self.reply, "grounding": "manifest_comparison",
                                        "support": ["Манифест!3", "События!2"]}
        self.assertEqual(answer_question(self.model, self.request, self.selection, self.evidence, "")[0], self.reply)

    def test_comparison_planner_prevents_relabelling_claim_as_a_general_observation(self):
        self.model.plan.return_value = {**self.selection, "compare_manifest": True}
        selection = plan_question(self.model, self.request, "")
        for refs in (["События!2"], ["Манифест!3", "События!2"]):
            self.model.plan.return_value = {"reply": self.reply, "grounding": "evidence", "support": refs}
            with self.subTest(refs=refs), self.assertRaises(QuestionNeedsRevision):
                answer_question(self.model, self.request, selection, self.evidence, "")
        self.model.plan.return_value = {"reply": "В Манифесте нет критерия для этой оценки.",
                                        "grounding": "insufficient", "support": []}
        self.assertIn("нет критерия", answer_question(self.model, self.request, selection, self.evidence, "")[0])

    def test_foreign_read_invalid_dates_and_nonprivate_invoke_no_sheet_operations(self):
        for change in ({"sources": ["чужая БАЗА"]}, {"start_date": "2026-02-30"}, {"end_date": "2026-02-27"}):
            self.model.plan.return_value = {**self.selection, **change}
            with self.subTest(change=change), self.assertRaises(QuestionNeedsRevision):
                plan_question(self.model, self.request, "")
        self.model.reset_mock()
        with self.assertRaises(ProviderError):
            plan_question(self.model, {**self.request, "channel": "group"}, "")
        self.model.plan.assert_not_called()

    def test_claim_requires_existing_source_reference_and_explicit_missing_data_can_stand_alone(self):
        for grounding, refs in (("evidence", []), ("evidence", ["События!9000"]), ("insufficient", ["Нет!3"])):
            self.model.plan.return_value = {"reply": self.reply, "grounding": grounding, "support": refs}
            with self.subTest(grounding=grounding, refs=refs), self.assertRaises(QuestionNeedsRevision):
                answer_question(self.model, self.request, self.selection, self.evidence, "")
        self.model.plan.return_value = {"reply": "Время подъёма неизвестно.", "grounding": "insufficient", "support": []}
        self.assertEqual(answer_question(self.model, self.request, self.selection, {"sources": {}}, "")[0],
                         "Время подъёма неизвестно.")
        self.model.plan.return_value = {"reply": self.reply, "grounding": "evidence",
                                        "support": ["Манифест!3", "События!2"]}
        self.assertEqual(answer_question(self.model, self.request, self.selection, self.evidence, "")[0], self.reply)

    def test_critic_checks_verified_reply_verbatim_then_independently_checks_received_text_and_fresh_data(self):
        self.critic.plan.return_value = {"verdict": "accept", "feedback": "", "reply": "Непроверенная подмена."}
        reply, _ = self.reviewer.review(self.request, {"continues": False}, "query", None, self.reply, {},
                                        "частные подробности вне выборки", query_evidence=self.evidence)
        self.assertEqual(reply, self.reply)
        instructions, payload, _ = self.critic.plan.call_args.args
        self.assertNotIn("частные подробности вне выборки", instructions + repr(payload))
        self.assertEqual(payload["query_evidence"], self.evidence)
        self.assertEqual(payload["phase"], "before_answer")
        fresh = {"sources": {"events": {"records": []}}, "complete": False}
        job = {"request": self.request, "continues": False, "batch": None, "extracted": None,
               "decision": "query", "query_evidence": fresh, "draft": self.reply}
        self.critic.plan.return_value = {"verdict": "revise", "feedback": "Подъём теперь не подтверждён.", "reply": ""}
        self.assertEqual(self.reviewer.delivery(job, [], {"text": "Текст фактической доставки."}),
                         "Подъём теперь не подтверждён.")
        _, payload, _ = self.critic.plan.call_args.args
        self.assertEqual(payload["phase"], "after_delivery")
        self.assertEqual(payload["query_evidence"], fresh)
        self.assertEqual(payload["telegram_text"], "Текст фактической доставки.")
        self.assertNotIn("approved_reply", payload)
