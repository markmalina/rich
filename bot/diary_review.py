# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Private diary review and the durable state of the delivery audit."""

from decimal import Decimal
import json
import re

from .ledger import strict_object, technical_purchase_events, value_at
from .providers import ProviderError


DIARY_REVIEW_ATTEMPTS = 3


PUBLIC_REVIEW_ISSUES = {
    "quantity": "Перепроверю число и единицу измерения по твоему сообщению.",
    "time": "Перепроверю дату и время события.",
    "action": "Уточню, какое действие нужно записать.",
    "missing_fact": "Сверю, все ли факты из сообщения попали в черновик.",
    "source": "Перепроверю, на каких записях основан ответ.",
    "manifest": "Сопоставлю пункт Манифеста с подтверждённым поступком.",
    "scope": "Уточню период и полноту выбранных записей.",
    "wording": "Уточню формулировку ответа.",
    "status": "Уточню, что уже сохранено и что ещё ожидает подтверждения.",
}

REVIEW_SCHEMA = strict_object({
    "verdict": {"type": "string", "enum": ["accept", "revise"]},
    "reply": {"type": "string"},
    "feedback": {"type": "string"},
    "issue": {"type": "string", "enum": ["none", *PUBLIC_REVIEW_ISSUES]},
    "draft_quantity": {"type": ["number", "null"]},
    "source_quantity": {"type": ["number", "null"]},
})

REPLAY_REVIEW_FIELDS = {
    "action": "действие", "quantity": "количество", "unit": "единица", "time": "дата и время",
    "summary": "описание", "party": "контрагент", "payment": "оплата", "manifest": "Манифест",
    "reply": "текст ответа",
}
REPLAY_REVIEW_SCHEMA = strict_object({
    **REVIEW_SCHEMA["properties"],
    "revised_field": {"type": "string", "enum": ["none", *REPLAY_REVIEW_FIELDS]},
    "source_excerpt": {"type": ["string", "null"]},
})
REPLAY_FACT_SCHEMA = strict_object({
    **{key: rule for key, rule in REPLAY_REVIEW_SCHEMA["properties"].items() if key != "reply"},
    "issue": {"type": "string", "enum": ["none", *(
        key for key in PUBLIC_REVIEW_ISSUES if key not in {"wording", "status"}
    )]},
    "revised_field": {"type": "string", "enum": ["none", *(key for key in REPLAY_REVIEW_FIELDS if key != "reply")]},
})


def replay_issue(candidate, request):
    field = REPLAY_REVIEW_FIELDS.get(candidate.get("revised_field"))
    excerpt = " ".join((candidate.get("source_excerpt") or "").split())
    source = " ".join(request.get("text", "").split())
    if field and 0 < len(excerpt) <= 120 and excerpt in source:
        return f"Поле «{field}». Фрагмент исходника «{excerpt}»."
    return f"Поле «{field}»." if field else ""

UNCONFIRMED_REVIEW = (
    "Проверь служебный статус Катрин. После нескольких проверок Катрин не получила подтверждённого "
    "ответа на вопрос владельца. Текст в proposed_reply или telegram_text должен честно сообщать именно об этом. "
    "Верни verdict=accept, если текст только сообщает, что Катрин пока не смогла подтвердить ответ или "
    "расхождения с Манифестом. В таком статусе слова о чтении записей допустимы. Утверждение об отсутствии "
    "расхождений, конкретном поступке или содержании Манифеста требует verdict=revise. "
    "Для статуса не нужны даты, примеры и ссылки на строки. Содержательный ответ не составляй. "
    "При accept верни issue=none, пустые reply и feedback и null для обеих величин."
)


MISSING_REPLY_SCHEMA = strict_object({
    "next_step": {"type": "string", "enum": ["resend_image", "describe_attachment", "contact_developer"]},
})

MISSING_REPLY_GUIDANCE = {
    "resend_image": "Если можешь, пришли чёткое фото JPG или PNG.",
    "describe_attachment": "Можешь написать, что в файле и что нужно учесть.",
    "contact_developer": "",
}


def public_quantity_issue(candidate, request, batch):
    if batch is None or len(batch.rows) != 1:
        return ""
    row = batch.rows[0]
    draft, source = candidate.get("draft_quantity"), candidate.get("source_quantity")
    if (type(draft) not in (int, float) or type(source) not in (int, float)
            or draft != row[4] or draft == source):
        return ""
    text = " ".join(filter(None, (request.get("text"), request.get("transcript"))))
    # A date, range, or multiple numbers may refer to other fields. Leave the
    # explanation at category level unless one literal and its unit identify it.
    numbers = list(re.finditer(r"[+−-]?[0-9]+(?:[.,][0-9]+)?", text))
    if len(numbers) != 1:
        return ""
    match = numbers[0]
    literal = match.group().replace("−", "-").replace(",", ".")
    if (len(literal) > 16 or Decimal(literal) != Decimal(str(source))
            or (match.start() and text[match.start() - 1].isalnum())):
        return ""
    following = re.match(r"\s*([^\W\d_]+)", text[match.end():].casefold())
    if not following:
        return ""
    unit = str(row[5]).casefold().rstrip(".")
    allowed = {unit}
    if unit in {"повт", "раз", "шт"}:
        action = row[3].casefold()
        allowed.add(action)
        if action.endswith("ние"):
            allowed.update((action[:-2] + "ия", action[:-2] + "ий"))
        if unit in {"раз", "повт"}:
            allowed.update(("раз", "раза", "повтор", "повтора", "повторов"))
    if following[1] not in allowed:
        return ""
    return f"В черновике число {row[4]}, в твоём сообщении — {match.group()}. Сверю количество."


class DiaryReviewer:
    def __init__(self, model, instructions, *, text_replay_instructions=None):
        self.model = model
        self.instructions = instructions
        self.text_replay_instructions = text_replay_instructions

    @staticmethod
    def describe(rows, actions, fallback, technical_duration=(), *, text_replay=False):
        details = []
        for row in rows:
            date, clock, summary, action, quantity, unit, duration, met, _, weight, _, event_id, resource, account, party = (
                value_at(row, index) for index in range(15)
            )
            defaulted = f"|{event_id}|" in fallback
            details.append({
                "date": date, "time": None if text_replay and defaulted else clock, "time_defaulted": defaulted,
                "summary": summary, "action": action, "category": value_at(actions.get(action, []), 1),
                "quantity": None if quantity == "" else quantity, "unit": unit,
                "duration_minutes": "" if event_id in technical_duration else duration, "met": met,
                "body_weight_kg": weight, "resource": resource, "account": account, "party": party,
            })
        return details

    def review(self, request, plan, decision, batch, draft, actions, rules="", *, query_evidence=None, image=None,
               receipt_table=None, on_revision=None, replay=False):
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
            return "", self.feedback(checked, on_revision, "source")
        technical_duration = technical_purchase_events(batch.origin, plan["events"]) if replay and batch else ()
        text_replay = replay and not image
        rows = self.describe(batch.rows, actions, batch.fallback, technical_duration, text_replay=text_replay) if batch else []
        facts_only = text_replay and bool(rows)
        candidate = self.check(rules, {
            **source, "phase": "replay_facts" if facts_only else "before_write", "decision": decision,
            "planned_rows": rows,
            "proposed_receipt_table": receipt_table,
            **({} if facts_only else {"proposed_reply": draft}),
            **({"replay": True} if replay else {}),
        }, image=image)
        reply = draft if facts_only else candidate["reply"].strip()
        if candidate["verdict"] == "accept" and 0 < len(reply) <= 3600:
            return reply, ""
        return "", self.feedback(candidate, on_revision, "action" if decision == "record" else "wording",
                                 request=request, batch=batch, replay=replay)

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
        verdict = self.check(job.get("review_rules", job["rules"]), {
            "phase": "after_delivery", "assistant": request["assistant"], "text": request["text"],
            "transcript": request["transcript"], "sent_at_msk": request["sent_at_msk"],
            "extracted_attachment": job["extracted"], "continuation": continuation,
            "decision": job["decision"], "approved_reply": job["draft"], "query_result": job.get("query_result", ""),
            "telegram_text": receipt["text"],
            "approved_receipt_table": job.get("receipt_table"), "telegram_receipt_table": receipt.get("table"),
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
        instructions = self.text_replay_instructions if payload.get("replay") and not image else None
        instructions = (instructions or self.instructions) + "\n\n## Действующие правила\n\n" + rules
        if payload.get("unconfirmed_answer"):
            instructions = UNCONFIRMED_REVIEW
            payload = {key: value for key, value in payload.items()
                       if key in {"phase", "unconfirmed_answer", "proposed_reply", "telegram_text"}}
        schema = REVIEW_SCHEMA
        if payload.get("replay"):
            schema = REPLAY_FACT_SCHEMA if payload.get("phase") == "replay_facts" else REPLAY_REVIEW_SCHEMA
        answer = self.model.plan(instructions, payload, schema, image) if image else self.model.plan(
            instructions, payload, schema
        )
        if (answer.get("verdict") not in {"accept", "revise"}
                or (schema is not REPLAY_FACT_SCHEMA and not isinstance(answer.get("reply"), str))
                or not isinstance(answer.get("feedback"), str)):
            raise ProviderError("OpenAI", "invalid review")
        return answer

    @staticmethod
    def feedback(candidate, on_revision=None, fallback="wording", *, request=None, batch=None, replay=False):
        if on_revision is not None:
            code = candidate.get("issue", fallback)
            quantity = public_quantity_issue(candidate, request, batch) if code == "quantity" and request else ""
            detail = quantity or PUBLIC_REVIEW_ISSUES.get(code, PUBLIC_REVIEW_ISSUES[fallback])
            replay_detail = replay_issue(candidate, request) if replay and request else ""
            on_revision(f"{detail} {replay_detail}" if replay_detail else detail)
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
