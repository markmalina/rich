# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Review the private diary plan before allowing it to write or reply."""

from .ledger import strict_object, value_at


REVIEW_SCHEMA = strict_object({
    "verdict": {"type": "string", "enum": ["accept", "revise"]},
    "reply": {"type": "string"},
    "feedback": {"type": "string"},
})


class DiaryReviewer:
    def __init__(self, model, instructions):
        self.model = model
        self.instructions = instructions

    def review(self, request, plan, decision, batch, draft, actions):
        rows = []
        if batch is not None:
            for row in batch.rows:
                date, clock, summary, action, quantity, unit, duration, met, _, weight, _, event_id, resource, account, party = row
                rows.append({
                    "date": date, "time": clock, "time_defaulted": f"|{event_id}|" in batch.fallback,
                    "summary": summary, "action": action, "category": value_at(actions.get(action, []), 1),
                    "quantity": quantity, "unit": unit, "duration_minutes": duration, "met": met,
                    "body_weight_kg": weight, "resource": resource, "account": account, "party": party,
                })
        previous = request.get("previous_question")
        continuation = ({"text": previous["text"], "question": previous["question"]}
                        if previous and plan["continues"] else None)
        candidate = self.model.plan(self.instructions, {
            "assistant": request["assistant"], "text": request["text"], "transcript": request["transcript"],
            "sent_at_msk": request["sent_at_msk"], "extracted_attachment": plan.get("extracted"),
            "continuation": continuation, "decision": decision, "proposed_reply": draft, "planned_rows": rows,
        }, REVIEW_SCHEMA)
        reply = candidate["reply"].strip()
        if candidate["verdict"] == "accept" and 0 < len(reply) <= 3600:
            return reply, ""
        return "", candidate["feedback"][:1000] or "Сверь все факты с исходным сообщением и уточни черновик."
