# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Private, stateless preview of a historical diary input."""

from contextlib import contextmanager
import datetime as dt
from decimal import Decimal
import logging
import re

from .diary_review import DIARY_REVIEW_ATTEMPTS
from .ledger import (EVENT_FIELDS, MOSCOW, PAYMENT_ACTION, PLAN_SCHEMA, PURCHASE_ACTION, action_catalog, packaged_food_plan,
                     single_rub_receipt_total, strict_object,
                     technical_purchase_events)
from .providers import ProviderError, RecipientUnavailable, TelegramAccessRevoked, TelegramFloodWait, TelegramPollConflict
from .receipt_table import RECEIPT_PLAN_SCHEMA, plain_receipt, table_for_receipt


COMMAND = re.compile(r"^/replay\b", re.IGNORECASE)
REQUEST = re.compile(r"/replay(?:@KatrinMalinBot)?\s+([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2})(?:\s+(.+))?",
                     re.IGNORECASE | re.DOTALL)
TITLE = "Учебный разбор · БАЗА без изменений"
HELP = "Пришли /replay ГГГГ-ММ-ДД ЧЧ:ММ и исходный текст. Для одного фото укажи команду и время в подписи. Время московское."

TEXT_REPLAY_SCHEMA = strict_object({
    **PLAN_SCHEMA["properties"],
    "events": {"type": "array", "items": strict_object({
        **PLAN_SCHEMA["properties"]["events"]["items"]["properties"],
        "time_source": {"type": ["string", "null"]},
    })},
})
RETRACTION = re.compile(r"(?:ой[,\s]+)?(?:[а-яё]+,\s*)?нет[.!]?", re.IGNORECASE)
RECALL = re.compile(r"\bэто\s+(?:я\s+)?уже\s+(?:говорил[аи]?|записал[аи]?|записано)\b", re.IGNORECASE)
WORKOUT_COUNT = re.compile(r"(?<![\d.,])(\d{1,5})\s+([а-яё]+)", re.IGNORECASE)
DURATION_WORD = re.compile(r"\b(?:мин(?:ут[а-яё]*)?|сек(?:унд[а-яё]*)?|час(?:а|ов)?)\b", re.IGNORECASE)
NUMERIC_CLOCK = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?![\d:])")
WORD_CLOCK = re.compile(
    r"\b(?:полдень|полночь|пол[а-яё]+ого|(?:в|к|около)\s+(?:\d{1,2}|[а-яё]+)\s+"
    r"(?:час(?:а|ов)?|утра|дня|вечера|ночи))\b", re.IGNORECASE,
)
REPETITION_PERIOD = re.compile(r"\b(раз|подход)\s+за\s+(день|тренировку)\b", re.IGNORECASE)
PERIOD_SOURCE = {
    "день": re.compile(r"\b(?:сегодня|за\s+(?:день|сутки)|с\s+(?:утра|начала\s+дня))\b", re.IGNORECASE),
    "тренировку": re.compile(r"\b(?:за|на|во\s+время)\s+(?:этой\s+)?тренировк[еуи]\b", re.IGNORECASE),
}
CONTAINER_UNITS = {
    "бутылку": "бутылка", "банку": "банка", "упаковку": "упаковка", "пачку": "пачка",
    "коробку": "коробка", "пакет": "пакет",
}
SINGLE_ITEM_PURCHASE = re.compile(
    rf"^(?:я\s+)?купил[аи]?\s+(?:одну|один|1)\s+({'|'.join(CONTAINER_UNITS)})\s+([^.!?;,\n]+)",
    re.IGNORECASE,
)
EXPLICIT_TEXT_RECEIPT = re.compile(
    rf"(?:я\s+)?купил[аи]?\s+(?:одну|один|1)\s+(?P<unit>{'|'.join(CONTAINER_UNITS)})\s+"
    r"«(?P<item>[^«»\n]{1,80})»\s+в\s+«(?P<seller>[^«»\n]{1,80})»\.\s+"
    r"по\s+(?:кассовому\s+)?чеку\s+от\s+(?P<date>\d{2}\.\d{2}\.\d{4})\s+"
    r"в\s+(?P<time>\d{1,2}:\d{2})\s+(?:итог(?:о)?|к оплате)\s*[:=—-]?\s*"
    r"\d{1,12}(?:[.,]\d{1,2})?\s*(?:₽|руб\.?|RUB)\s*[,.;]\s+"
    r"оплата\s+(?P<payment>безналичными|наличными|картой)\.?",
    re.IGNORECASE,
)


STAGE_LABELS = {
    "photo": "получение фото",
    "rules": "чтение правил и справочника",
    "plan": "разбор исходного сообщения",
    "rows": "подготовка строк",
    "review": "независимая сверка черновика",
}


class ReplayFailure(Exception):
    def __init__(self, stage, reason, message):
        super().__init__(message)
        self.stage = stage
        self.reason = reason


@contextmanager
def replay_step(stage):
    try:
        yield
    except (TelegramAccessRevoked, TelegramPollConflict, TelegramFloodWait, RecipientUnavailable):
        raise
    except ProviderError as error:
        if error.provider == "Telegram" and error.status == 429:
            raise
        if error.status in ("invalid response", "no plan"):
            reason, message = "no_result", "Модель не вернула пригодный ответ."
        elif error.status == 429:
            reason, message = "rate_limit", "Сервис ограничил частоту запросов."
        elif error.status in (401, 403):
            reason, message = "access", "Сервис отклонил доступ."
        else:
            reason, message = "provider_error", "Сервис не подтвердил результат."
        raise ReplayFailure(stage, reason, message) from None
    except (ValueError, OverflowError, TypeError, KeyError, OSError):
        raise ReplayFailure(stage, "invalid_data", "Не удалось обработать данные на этом этапе.") from None


def command(message):
    return COMMAND.match((message.get("text") or message.get("caption") or "").lstrip()) is not None


def transport_update(update):
    """Retain a routable marker, never the source, media identifiers or quoted private text."""
    message = update["message"]
    if command(message):
        return {"update_id": update["update_id"], "message": {
            "message_id": message["message_id"], "date": message["date"], "text": "/replay",
            "chat": {"id": message["chat"]["id"], "type": message["chat"]["type"]},
            "from": {"id": message["from"]["id"]}, "replay_interrupted": True, "replay_version": 2,
        }}
    reply = message.get("reply_to_message") or {}
    if command(reply) or (reply.get("from", {}).get("is_bot") and (reply.get("text") or "").startswith(TITLE)):
        # The quoted request and any selected Telegram quote are private too.
        return {**update, "message": {k: v for k, v in message.items() if k not in {"reply_to_message", "quote"}}}
    return update


def rows_preview(batch, events):
    technical_duration = technical_purchase_events(batch.origin, events)
    lines = []
    for row in batch.rows:
        date, clock, summary, action, quantity, unit, duration = row[:7]
        basis = " (время сообщения)" if f"|{row[11]}|" in batch.fallback else ""
        details = [f"{date} {clock}{basis}", str(action)]
        if summary != action and summary:
            details.append(str(summary))
        if quantity != "":
            details.append(f"{quantity} {unit}".strip())
        if row[11] in technical_duration:
            details.append("1 мин по схеме учёта")
        elif duration != "":
            details.append(f"{duration} мин")
        lines.append(" · ".join(details))
    return "\n".join(lines)


def replay_confirmation(rows):
    lines = []
    for row in rows:
        summary, action, quantity, unit = row[2:6]
        if action == PAYMENT_ACTION:
            amount = format(Decimal(str(-quantity)), "f").replace(".", ",")
            line = f"Оплата: {amount} {'₽' if unit == 'RUB' else unit}"
        else:
            if action == PURCHASE_ACTION:
                summary = summary.rsplit(" · итог ", 1)[0]
            detail = summary if summary != action else ""
            if not detail and quantity != "":
                detail = f"{quantity} {unit}".strip()
            line = f"{action} · {detail}" if detail else action
        lines.append(line.rstrip(". ") + ".")
    return "\n".join(["Записала в Дневник.", *lines])[:3500]


def verify_text_time(plan, text):
    """Keep clock time only when the planner can point to it in the historical text."""
    for event in plan["events"]:
        evidence = (event.pop("time_source", None) or "").strip()
        if not event["time"]:
            continue
        try:
            clock = dt.time.fromisoformat(event["time"])
        except ValueError:
            event["time"] = None
            continue
        numeric = NUMERIC_CLOCK.findall(evidence)
        if numeric:
            supported = any(clock == dt.time(int(hour), int(minute), int(second or 0))
                            for hour, minute, second in numeric)
        else:
            supported = WORD_CLOCK.search(evidence) is not None
        if not supported or evidence not in text:
            event["time"] = None


def preserve_stated_exercise_period(plan, text):
    for event in plan["events"]:
        if event["kind"] == "activity" and event["summary"]:
            event["summary"] = REPETITION_PERIOD.sub(
                lambda match: match[0] if PERIOD_SOURCE[match[2].casefold()].search(text) else match[1],
                event["summary"],
            )


def preserve_stated_purchase_unit(plan, text, total):
    match = SINGLE_ITEM_PURCHASE.match(text.lstrip())
    if not match or re.search(r"\b(?:и|плюс)\b", match[2], re.IGNORECASE):
        return
    candidates = [
        event for event in plan["events"]
        if event["kind"] == "purchase" and event["currency"] == "RUB"
        and event["amount"] is not None and Decimal(str(event["amount"])) == total
        and event["quantity"] in (None, 1)
    ]
    if len(candidates) == 1 and candidates[0]["unit"] in (None, "", "покупка", "шт."):
        candidates[0].update(quantity=1, unit=CONTAINER_UNITS[match[1].casefold()])


def explicit_text_receipt_plan(text, total):
    """Prepare a fully specified single receipt without a generative reparse."""
    match = EXPLICIT_TEXT_RECEIPT.fullmatch(text.strip())
    if not match or total is None or total <= 0:
        return None
    try:
        stamp = dt.datetime.strptime(f"{match['date']} {match['time']}", "%d.%m.%Y %H:%M")
    except ValueError:
        return None
    unit = CONTAINER_UNITS[match["unit"].casefold()]
    event = {
        **dict.fromkeys(EVENT_FIELDS), "kind": "purchase", "date": stamp.date().isoformat(),
        "time": stamp.strftime("%H:%M"), "quantity": 1, "unit": unit, "resource": match["item"],
        "party": match["seller"], "amount": float(total), "currency": "RUB",
        "summary": f"1 {unit} «{match['item']}» в «{match['seller']}», оплата {match['payment'].casefold()}",
    }
    return {"decision": "record", "continues": False, "extracted": None, "events": [event], "message": ""}


def remove_retracted_exercises(plan, text):
    """A standalone correction followed by a recap cannot create another set."""
    clauses = re.split(r"(?<=[.!?])\s+|\n+", text.strip())
    excluded = set()
    for index in range(1, len(clauses) - 1):
        if not RETRACTION.fullmatch(clauses[index]) or not RECALL.search(clauses[index + 1]):
            continue
        cancelled = WORKOUT_COUNT.findall(clauses[index - 1].casefold())
        recalled = WORKOUT_COUNT.findall(clauses[index + 1].casefold())
        if len(cancelled) == len(recalled) == 1 and cancelled[0][1] == recalled[0][1]:
            excluded.update((index - 1, index + 1))
    if not excluded:
        return

    def counts(selected):
        return {
            (int(quantity), name) for clause in selected for quantity, name in WORKOUT_COUNT.findall(clause.casefold())
        }

    ignored = counts(clause for index, clause in enumerate(clauses) if index in excluded)
    kept = counts(clause for index, clause in enumerate(clauses) if index not in excluded)
    events = []
    for event in plan["events"]:
        action = (event["action"] or "").casefold()
        if event["kind"] == "activity" and action.endswith("ние"):
            forms = {action, action[:-2] + "ия", action[:-2] + "ий"}
            stated = {(event["quantity"], name) for name in forms}
            if stated & ignored and not stated & kept:
                continue
        events.append(event)
    plan["events"] = events
    if not events and plan["decision"] == "record":
        plan["decision"] = "ignore"


def preview(bot, message, update_id):
    raw = (message.get("text") or message.get("caption") or "").strip()
    if message.get("replay_interrupted"):
        return "Обработка была прервана. Отправь учебную команду ещё раз."
    if any(field in message for field in ("forward_origin", "forward_date", "via_bot", "sender_chat",
                                          "media_group_id", "external_reply", "quote", "reply_to_message")):
        return "Отправь пример отдельным сообщением от своего имени."
    match = REQUEST.fullmatch(raw)
    if not match:
        return HELP
    try:
        stamp = dt.datetime.strptime(match[1], "%Y-%m-%d %H:%M").replace(tzinfo=MOSCOW)
    except ValueError:
        return HELP
    if stamp.year < 1900 or stamp > dt.datetime.fromtimestamp(message["date"], MOSCOW):
        return "Укажи историческое время сообщения по Москве."
    text = match[2] or ""
    if not message.get("photo") and (not text or not message.get("text")):
        return HELP
    if not bot.sheets or not bot.diary_reviewer or not bot.model:
        return "Модели или личная БАЗА сейчас недоступны."
    image = None
    if photos := message.get("photo"):
        photo = photos[-1]
        with replay_step("photo"):
            data = bot.telegram.media(photo["file_id"], photo.get("file_size"))
        if not data.startswith(b"\xff\xd8\xff"):
            return "Формат фотографии не подтверждён."
        image = (data, "image/jpeg")

    with replay_step("rules"):
        revision, instructions, manifest = bot.diary_instructions()
        actions = action_catalog(bot.sheets.read("'Действия'!A2:G"))
    payload = {
        "channel": "private", "replay": True, "assistant": bot.agent_name, "text": text, "transcript": "",
        "has_image": bool(image), "sent_at_msk": stamp.isoformat(), "received_at_msk": stamp.isoformat(),
        "previous_question": None, "actions": [[key, *row[1:3]] for key, row in actions.items()],
    }
    revision_context = {}
    plain_receipt_total = single_rub_receipt_total(text) if not image else None
    explicit_receipt = explicit_text_receipt_plan(text, plain_receipt_total) if plain_receipt_total is not None else None
    packaged = None if image else packaged_food_plan(text, actions)
    explicit = explicit_receipt or packaged
    needs_time_evidence = not image and plain_receipt_total is None
    schema = RECEIPT_PLAN_SCHEMA if image else TEXT_REPLAY_SCHEMA if needs_time_evidence else PLAN_SCHEMA
    attempts = 1 if explicit else DIARY_REVIEW_ATTEMPTS
    for attempt in range(1, attempts + 1):
        if explicit:
            plan = explicit
        else:
            if bot.allow_model():
                return "Этап: разбор исходного сообщения. Планировщик сейчас недоступен."
            with replay_step("plan"):
                request = {**payload, **revision_context}
                plan = bot.model.plan(instructions, request, schema, image)
                if needs_time_evidence:
                    verify_text_time(plan, text)
                if not image:
                    remove_retracted_exercises(plan, text)
                    preserve_stated_exercise_period(plan, text)
                if plain_receipt_total is not None:
                    preserve_stated_purchase_unit(plan, text, plain_receipt_total)
                if plain_receipt_total is not None and not DURATION_WORD.search(text):
                    for event in plan["events"]:
                        if event["kind"] == "purchase" and event["duration"] == 1:
                            event["duration"] = None
                if plan["decision"] == "query":
                    return "Распознан вопрос к БАЗЕ. Поиск по рабочим записям в учебном режиме отключён."
                if plan["decision"] not in {"record", "clarify", "ignore"}:
                    return "Этап: разбор исходного сообщения. Решение планировщика не распознано."
        with replay_step("rows"):
            # Preparation constructs rows in memory and does not stage a write.
            batch, draft, _, decision = bot.prepare_plan(
                update_id, bot.owner, plan, "replay", stamp, stamp, text, plan.get("extracted") or "",
                actions, None, revision)
            table = table_for_receipt(plan, decision, batch) if image else None
            if batch and not image and packaged is None:
                draft = replay_confirmation(batch.rows)
        if bot.allow_model():
            return "Этап: независимая сверка черновика. Проверяющая модель сейчас недоступна."
        public_issues = []
        with replay_step("review"):
            reply, feedback = bot.diary_reviewer.review(
                payload, plan, decision, batch, draft, actions, manifest,
                image=image, receipt_table=table, on_revision=public_issues.append, replay=True)
        if not feedback:
            break
        revision_context = {
            "review_feedback": feedback,
            "previous_draft": {"decision": plan["decision"], "events": plan["events"]},
        }
    else:
        attempts_text = "первой попытки" if attempt == 1 else f"{attempt} попыток"
        body = f"Этап: независимая сверка черновика. Разбор не согласован после {attempts_text}."
        if public_issues:
            body += "\nЗамечание к черновику\n«" + public_issues[0] + "»"
        if batch:
            body += "\n\nОтклонённый черновик строк\n" + rows_preview(batch, plan["events"])
        return body
    if batch:
        details = "Предложенные строки\n" + rows_preview(batch, plan["events"])
    elif decision == "clarify":
        details = "Решение · запросить уточнение."
    else:
        details = "Решение · сообщение без события."
    if table:
        details = plain_receipt(details, table)
    heading = "Проект ответа для обычной записи"
    if len(reply) + len(details) + len(heading) > 3600:
        # Keep both the draft and the inspected rows visible within a single Telegram message.
        room = max(1800, 3400 - len(details))
        if len(reply) > room:
            reply = reply[:room] + "… [показана часть ответа]"
    return f"{heading}\n«{reply}»\n\n{details}"


def respond(bot, update):
    message = update["message"]
    chat = message.get("chat", {})
    author = message.get("from", {})
    if not (bot.diary_replay_enabled and chat.get("type") == "private"
            and type(chat.get("id")) is int and chat["id"] == bot.owner
            and type(author.get("id")) is int and author["id"] == bot.owner and not author.get("is_bot")):
        return
    update_id = update["update_id"]
    source_id = message["message_id"]
    # Pre-upgrade markers have no record of an earlier send attempt.
    if message.get("replay_interrupted") and message.get("replay_version") != 2:
        logging.warning("Diary replay: update=%s delivery=legacy_unknown", update_id)
        return
    if bot.db.execute("SELECT 1 FROM replay_sends WHERE source_message_id=?", (source_id,)).fetchone():
        return
    if bot.replay_reply is None or bot.replay_reply[0] != source_id:
        try:
            body = preview(bot, message, update_id)
        except (TelegramAccessRevoked, TelegramPollConflict, TelegramFloodWait, RecipientUnavailable):
            raise
        except ReplayFailure as error:
            logging.warning("Diary replay: update=%s stage=%s reason=%s", update_id, error.stage, error.reason)
            body = f"Этап: {STAGE_LABELS[error.stage]}. {error}"
        if len(body) > 3700:
            body = body[:3600] + "\n… Показана часть результата."
        bot.replay_reply = source_id, TITLE + "\n" + body
    _, text = bot.replay_reply
    # Commit the attempt first. A timeout or process death can follow successful delivery.
    # This integer also fences two workers sharing the same private SQLite volume.
    with bot.db:
        claimed = bot.db.execute("INSERT OR IGNORE INTO replay_sends VALUES (?)", (source_id,)).rowcount
    if not claimed:
        bot.replay_reply = None
        return
    try:
        receipt = bot.telegram.message(bot.owner, text, reply_to_message_id=source_id)
    except (ProviderError, OSError) as error:
        if isinstance(error, (TelegramAccessRevoked, TelegramPollConflict)) or (
                isinstance(error, ProviderError) and error.status == 429):
            # No delivery: respect the access hold or backoff. Only a 429 retains the cached reply.
            with bot.db:
                bot.db.execute("DELETE FROM replay_sends WHERE source_message_id=?", (source_id,))
            if error.status != 429:
                bot.replay_reply = None
            raise
        bot.replay_reply = None
        if isinstance(error, RecipientUnavailable):
            raise
        outcome = ("rejected" if isinstance(error, ProviderError) and error.status in (400, 403, 404)
                   else "unknown")
        logging.warning("Diary replay: update=%s delivery=%s", update_id, outcome)
        return
    bot.replay_reply = None
    chat = receipt.get("chat") if isinstance(receipt, dict) else None
    confirmed = (isinstance(chat, dict) and chat.get("id") == bot.owner
                 and type(receipt.get("message_id")) is int and receipt["message_id"] > 0
                 and receipt.get("text") == text)
    if confirmed:
        logging.info("Diary replay: update=%s delivery=confirmed", update_id)
    else:
        logging.warning("Diary replay: update=%s delivery=unknown", update_id)
