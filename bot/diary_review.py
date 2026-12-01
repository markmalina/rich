# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Private diary review and the durable state of the delivery audit."""

import json

from .ledger import strict_object, value_at
from .providers import ProviderError


REVIEW_SCHEMA = strict_object({
    "verdict": {"type": "string", "enum": ["accept", "revise"]},
    "reply": {"type": "string"},
    "feedback": {"type": "string"},
})


MISSING_REPLY_SCHEMA = strict_object({
    "next_step": {"type": "string", "enum": ["resend_image", "describe_attachment", "contact_developer"]},
})

MISSING_REPLY_GUIDANCE = {
    "resend_image": "Если можешь, пришли чёткое фото JPG или PNG.",
    "describe_attachment": "Можешь написать, что в файле и что нужно учесть.",
    "contact_developer": "",
}


class DiaryReviewer:
    def __init__(self, model, instructions):
        self.model = model
        self.instructions = instructions

    @staticmethod
    def describe(rows, actions, fallback):
        details = []
        for row in rows:
            date, clock, summary, action, quantity, unit, duration, met, _, weight, _, event_id, resource, account, party = (
                value_at(row, index) for index in range(15)
            )
            details.append({
                "date": date, "time": clock, "time_defaulted": f"|{event_id}|" in fallback,
                "summary": summary, "action": action, "category": value_at(actions.get(action, []), 1),
                "quantity": quantity, "unit": unit, "duration_minutes": duration, "met": met,
                "body_weight_kg": weight, "resource": resource, "account": account, "party": party,
            })
        return details

    def review(self, request, plan, decision, batch, draft, actions, rules="", *, query_evidence=None, image=None):
        previous = request.get("previous_question")
        continuation = ({"text": previous["text"], "question": previous["question"]}
                        if previous and plan["continues"] else None)
        source = {
            "assistant": request["assistant"], "text": request["text"], "transcript": request["transcript"],
            "sent_at_msk": request["sent_at_msk"], "extracted_attachment": plan.get("extracted"),
            "continuation": continuation, "has_image": bool(image),
        }
        if decision == "query" and query_evidence is not None:
            checked = self.check("", {
                **source, "phase": "before_answer", "decision": decision,
                "proposed_reply": draft, "query_evidence": query_evidence,
                "unconfirmed_answer": plan.get("unconfirmed_answer", False),
            })
            if checked["verdict"] == "accept":
                return draft, ""
            return "", self.feedback(checked)
        candidate = self.check(rules, {
            **source, "phase": "before_write", "decision": decision, "proposed_reply": draft,
            "planned_rows": self.describe(batch.rows, actions, batch.fallback) if batch else [],
        }, image=image)
        reply = candidate["reply"].strip()
        if candidate["verdict"] == "accept" and 0 < len(reply) <= 3600:
            return reply, ""
        return "", self.feedback(candidate)

    def delivery(self, job, actual, receipt, *, image=None):
        request = job["request"]
        previous = request.get("previous_question")
        continuation = ({"text": previous["text"], "question": previous["question"]}
                        if previous and job["continues"] else None)
        batch = job["batch"] or {}
        fallback = batch.get("fallback", "")
        if job["decision"] == "query" and job.get("query_evidence") is not None:
            checked = self.check("", {
                "phase": "after_delivery", "decision": "query", "assistant": request["assistant"],
                "text": request["text"], "transcript": request["transcript"], "sent_at_msk": request["sent_at_msk"],
                "extracted_attachment": job["extracted"], "continuation": continuation,
                "telegram_text": receipt["text"], "query_evidence": job["query_evidence"],
                "unconfirmed_answer": job.get("unconfirmed_answer", False),
            })
            return "" if checked["verdict"] == "accept" else self.feedback(checked)
        verdict = self.check(job["rules"], {
            "phase": "after_delivery", "assistant": request["assistant"], "text": request["text"],
            "transcript": request["transcript"], "sent_at_msk": request["sent_at_msk"],
            "extracted_attachment": job["extracted"], "continuation": continuation,
            "decision": job["decision"], "approved_reply": job["draft"], "query_result": job.get("query_result", ""),
            "telegram_text": receipt["text"],
            "planned_rows": self.describe(batch.get("rows", []), job["actions"], fallback),
            "stored_rows": self.describe(actual, job["actions"], fallback), "has_image": bool(image),
        }, image=image)
        if verdict["verdict"] == "accept":
            return ""
        return self.feedback(verdict)

    def advise_missing_reply(self, attachment, source_saved, stage):
        plan = self.model.plan(self.instructions, {
            "phase": "missing_reply", "attachment": attachment, "source_saved": source_saved,
            "stage": stage, "delivery": "no substantive reply confirmed",
        }, MISSING_REPLY_SCHEMA)
        if not isinstance(plan, dict) or plan.get("next_step") not in MISSING_REPLY_GUIDANCE:
            raise ProviderError("OpenAI", "invalid missing reply review")
        return MISSING_REPLY_GUIDANCE[plan["next_step"]]

    def check(self, rules, payload, *, image=None):
        instructions = self.instructions + "\n\n## Действующие правила\n\n" + rules
        answer = self.model.plan(instructions, payload, REVIEW_SCHEMA, image) if image else self.model.plan(
            instructions, payload, REVIEW_SCHEMA
        )
        if (answer.get("verdict") not in {"accept", "revise"} or not isinstance(answer.get("reply"), str)
                or not isinstance(answer.get("feedback"), str)):
            raise ProviderError("OpenAI", "invalid review")
        return answer

    @staticmethod
    def feedback(candidate):
        return candidate["feedback"][:1000] or "Сверь все факты с исходным сообщением и уточни черновик."


class DiaryAudits:
    def __init__(self, db):
        self.db = db
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS diary_audits (
                    update_id INTEGER PRIMARY KEY, phase TEXT NOT NULL, data TEXT NOT NULL
                )
            """)

    def get(self, update_id):
        row = self.db.execute("SELECT phase, data FROM diary_audits WHERE update_id = ?", (update_id,)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def save(self, update_id, phase, job):
        with self.db:
            self.db.execute("""
                INSERT INTO diary_audits VALUES (?, ?, ?)
                ON CONFLICT(update_id) DO UPDATE SET phase = excluded.phase, data = excluded.data
            """, (update_id, phase, json.dumps(job)))

    def pending(self, offset):
        return [(update_id, phase, json.loads(data)) for update_id, phase, data in self.db.execute("""
            SELECT update_id, phase, data FROM diary_audits
            WHERE update_id < ? AND phase IN ('ready', 'sent', 'repair', 'sending', 'alert') ORDER BY update_id LIMIT 2
        """, (offset,)).fetchall()]
