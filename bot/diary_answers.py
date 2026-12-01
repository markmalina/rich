# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Choose an owner-scoped read and answer from its actual contents."""

from datetime import date
from pathlib import Path
import re

from .ledger import strict_object
from .providers import ProviderError


QUESTION_PROMPT = (Path(__file__).resolve().parents[1] / "tracking" / "diary-question-prompt.md").read_text(
    encoding="utf-8"
)
QUESTION_SOURCES = ("events", "inbox", "manifest", "actions")
DAILY_MANIFEST = re.compile(
    r"(?:к[аэ]трин[,.!]?\s+)?(?:дай|покажи|назови|перечисли)\s+мои\s+ошибки"
    r"\s+за\s+(сегодня(?:шний\s+день)?|вчера(?:шний\s+день)?)[.!?\s]*",
    re.IGNORECASE,
)
QUERY_SELECTION = strict_object({
    "sources": {"type": "array", "items": {"type": "string", "enum": list(QUESTION_SOURCES)}},
    "start_date": {"type": ["string", "null"]},
    "end_date": {"type": ["string", "null"]},
    "focus_terms": {"type": "array", "items": {"type": "string"}},
    "compare_manifest": {"type": "boolean"},
})
QUERY_ANSWER = strict_object({
    "reply": {"type": "string"},
    "grounding": {"type": "string", "enum": ["evidence", "manifest_comparison", "insufficient"]},
    "clarification": {"type": ["string", "null"]},
    "support": {"type": "array", "items": {"type": "string"}},
})


class QuestionNeedsRevision(ProviderError):
    """The model may correct its scope or grounding using specific feedback."""

    def __init__(self, feedback, public_reason):
        super().__init__("Дневник", feedback)
        self.public_reason = public_reason


def question_input(request):
    if request.get("channel") != "private":
        raise ProviderError("Дневник", "запрос требует личного чата")
    previous = request.get("previous_question")
    return {
        "text": request.get("text"), "transcript": request.get("transcript"),
        "extracted_attachment": request.get("extracted_attachment"),
        "sent_at_msk": request["sent_at_msk"],
        "previous_question": {key: previous.get(key) for key in ("text", "question")} if previous else None,
    }


def plan_question(model, request, rules, *, compare_manifest=False):
    # The write rules can include the entire personal manifesto. Read only the
    # sources this question needs; a cell never becomes an instruction.
    payload = {"phase": "select", **question_input(request)}
    if request.get("review_feedback"):
        payload["review_feedback"] = request["review_feedback"]
    selection = model.plan(QUESTION_PROMPT, payload, QUERY_SELECTION)
    sources = list(dict.fromkeys(selection["sources"]))
    if any(source not in QUESTION_SOURCES for source in sources):
        raise QuestionNeedsRevision("Выбери только разрешённые источники БАЗЫ.",
                                    "Проверю, какие разделы твоей БАЗЫ подходят для вопроса.")
    daily = DAILY_MANIFEST.fullmatch((payload["text"] or payload["transcript"] or "").strip())
    compare_manifest = compare_manifest or bool(daily) or selection.get("compare_manifest", False)
    if compare_manifest:
        if "manifest" not in sources:
            sources.append("manifest")
        if "events" not in sources:
            sources.append("events")
    for key in ("start_date", "end_date"):
        value = selection[key]
        if value is not None:
            try:
                valid = value == date.fromisoformat(value).isoformat()
            except (TypeError, ValueError):
                valid = False
            if not valid:
                raise QuestionNeedsRevision("Укажи календарную дату ГГГГ-ММ-ДД или null.",
                                            "Уточню календарные даты поиска.")
    since, until = selection["start_date"], selection["end_date"]
    if since and until and since > until:
        raise QuestionNeedsRevision("Первая дата диапазона не может быть позже последней.",
                                    "Исправлю границы периода поиска.")
    terms = [term.strip()[:64] for term in selection["focus_terms"] if term.strip()]
    return {"sources": sources, "start_date": since, "end_date": until,
            "focus_terms": list(dict.fromkeys(terms))[:8], "compare_manifest": compare_manifest}


def answer_question(model, request, selection, evidence, rules, feedback=""):
    payload = {"phase": "answer", **question_input(request), "selection": selection, "evidence": evidence}
    if feedback:
        payload["review_feedback"] = feedback
    candidate = model.plan(QUESTION_PROMPT, payload, QUERY_ANSWER)
    reply = candidate["reply"].strip()
    if not reply or len(reply) > 3600:
        raise QuestionNeedsRevision("Ответь на вопрос текстом длиной от 1 до 3600 символов.",
                                    "Переформулирую ответ, чтобы он поместился в сообщение.")
    ref_sources = {row["ref"]: source for source, part in evidence["sources"].items() for row in part["records"]}
    support = candidate["support"]
    if any(ref not in ref_sources for ref in support) or (candidate["grounding"] != "insufficient" and not support):
        raise QuestionNeedsRevision("Приведи только ref фактически прочитанных строк. При нехватке данных обозначь это.",
                                    "Перепроверю, какие выводы подтверждены записями.")
    if selection.get("compare_manifest") and candidate["grounding"] not in {"manifest_comparison", "insufficient"}:
        raise QuestionNeedsRevision("Нужно проверить поступок по Манифесту. Сошлись на правиле и факте либо "
                                    "объясни, чего не хватает для сравнения.",
                                    "Сопоставлю факт с пунктом Манифеста.")
    if candidate["grounding"] == "manifest_comparison":
        backed_by = {ref_sources[ref] for ref in support}
        if "manifest" not in backed_by or not {"events", "inbox"}.intersection(backed_by):
            raise QuestionNeedsRevision("Для сравнения приведи ref применимого пункта Манифеста и ref факта поступка. "
                                        "Если одного основания нет, скажи, чего не хватает для вывода.",
                                        "Проверю, есть ли и пункт Манифеста, и запись о поступке.")
    clarification = candidate.get("clarification")
    if clarification is not None and (
            not isinstance(clarification, str) or not clarification.strip() or clarification.strip() not in reply):
        raise QuestionNeedsRevision("В clarification верни точный уточняющий вопрос, включённый в ответ, или null.",
                                    "Уточню, какой вопрос нужно задать.")
    return reply, clarification.strip() if clarification else None
