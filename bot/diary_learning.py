# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Apply owner feedback to a diary, its Manifest, or verified shared rules."""

import datetime as dt
from decimal import Decimal
from hashlib import sha256
import json
import math
import re
import sqlite3
from contextlib import closing

from .event_write import row_fingerprints
from .ledger import (FINANCIAL_LABELS, Clarification, current_events, strict_object, value_at)
from .providers import ProviderError


FEEDBACK = re.compile(
    r"^(?:к[аэ]трин[,!\s]+)?(?:исправь|поправь|исправление|поправка|на будущее|впредь|запомни|"
    r"запиши в (?:мой )?манифест|(?:ты\s+)?(?:неверно|неправильно|ошиблась))\b", re.IGNORECASE,
)
NUMBER = re.compile(r"(?<![\w.,:])[+−-]?[0-9]+(?:[.,][0-9]+)?(?![0-9]|[.,:][0-9])")
AFTER_NUMBER = re.compile(r"[^\S\r\n]*(°[^\W\d_]+|[^\W\d_]+|[%°₽$€£])")
NUMERIC_VALUE = re.compile(r"[+−-]?[0-9]+(?:[.,][0-9]+)?")
MEASURES = {
    ("масса", "0.001"): "г грамм грамма граммов g",
    ("масса", "1"): "кг килограмм килограмма килограммов kg",
    ("объём", "0.001"): "мл миллилитр миллилитра миллилитров ml",
    ("объём", "1"): "л литр литра литров l",
    ("расстояние", "1"): "м метр метра метров m",
    ("расстояние", "1000"): "км километр километра километров km",
    ("длительность", "1"): "сек с секунда секунды секунд s",
    ("длительность", "60"): "мин минута минуты минут min",
    ("длительность", "3600"): "ч час часа часов h",
    ("повторение", "1"): "повт повтор повторов повторение повторения повторений отжиманий подтягиваний приседаний",
    ("раз", "1"): "раз раза",
    ("подход", "1"): "подход подхода подходов",
    ("штука", "1"): "шт штука штуки штук",
    ("порция", "1"): "порция порции порций",
    ("бутылка", "1"): "бутылка бутылки бутылок",
}
MEASURE_UNITS = {alias: key for key, aliases in MEASURES.items() for alias in aliases.split()}
AFTER_VALUE = {"и", "а", "но", "это", "пожалуйста", "точнее", "вместо", "в", "на", "за"}
NUMBER_MARKS = str.maketrans(",−", ".-")
CLOCK = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?![\d:])")
FUTURE_RULE = re.compile(
    r"\b(?:на\s+будущее|впредь|всегда|запомни|манифест|отныне|когда\s+я\s+говорю)\b", re.IGNORECASE,
)
FOLLOW_UP = "Ответь на исходное сообщение или моё подтверждение и скажи, что именно изменить."

# Runtime promotion stores only a code. The rules and regression inputs are
# reviewed project assets, independent of the owner's wording or data.
SHARED_RULES = {
    "purchase_is_not_eating": (
        "Фиксируй употребление еды и напитков по прямо указанному употреблению. Покупка, рецепт и приготовление "
        "сами по себе не подтверждают употребление.",
        (("Купила хлеб и сыр.", "skip"), ("Съела ломтик хлеба.", "record"),
         ("Запекла яблоко и съела половину.", "record")),
    ),
    "quote_is_not_payment": (
        "Фиксируй списание по фактически оплаченной операции. Цена, предложение и намерение оплатить "
        "сами по себе не создают траты.",
        (("Предлагают кресло за 800 рублей.", "skip"), ("Заплатила за кресло 800 рублей.", "record"),
         ("Завтра оплачу 800 рублей.", "skip")),
    ),
    "intent_is_not_event": (
        "Отмечай завершённое действие как факт только при прямом указании, что оно произошло.",
        (("Завтра хочу пройти 3 км.", "skip"), ("Прошла 3 км.", "record"),
         ("Думала пройтись, но осталась дома.", "skip")),
    ),
    "confirmed_part_of_correction": (
        "При явной самопоправке замени исправленный факт и сохрани самостоятельные подтверждённые действия. "
        "Отменённое или уже учтённое действие не создаёт ещё одну строку.",
        (("Сделала 10 выпадов. Ой, нет, выпады не делала.", "skip"),
         ("Сделала 10 выпадов, точнее 12.", "record"),
         ("Выпады уже записала вчера.", "skip")),
    ),
}

PATCH_TYPES = {"quantity", "duration", "date", "time", "description", "action"}

FEEDBACK_SCHEMA = strict_object({
    "route": {"type": "string", "enum": ["record", "personal", "shared", "clarify", "ignore"]},
    "row": {"type": ["number", "null"]},
    "field": {"type": "string", "enum": ["none", *sorted(PATCH_TYPES)]},
    "value": {"type": ["string", "null"]},
    "evidence": {"type": ["string", "null"]},
    "rule": {"type": ["string", "null"]},
    "title": {"type": ["string", "null"]},
    "shared_code": {"type": "string", "enum": ["none", *SHARED_RULES]},
    "question": {"type": ["string", "null"]},
})

REGRESSION_SCHEMA = strict_object({
    "cases": {"type": "array", "items": {"type": "string", "enum": ["record", "skip"]}},
})

REGRESSION_PROMPT = (
    "Проверь общее правило на синтетических примерах. В каждом примере выбери, создавать ли строку "
    "проверяемого факта: для покупки и еды проверяется употребление, для цены — списание, "
    "для планов и упражнений — состоявшееся или новое действие. Верни record или skip в исходном порядке."
)


def compact(value, limit):
    return " ".join((value or "").split())[:limit]


def rule_text(value, limit):
    cleaned = " ".join((value or "").split())
    return cleaned if 0 < len(cleaned) <= limit else ""


def numeric_patch(value, evidence, text, unit):
    if not NUMERIC_VALUE.fullmatch(value):
        raise ValueError("unconfirmed number")
    numeric = Decimal(value.translate(NUMBER_MARKS))
    starts = [match.start() for match in re.finditer(re.escape(evidence), text)]
    if numeric < 0 or len(starts) != 1:
        raise ValueError("unconfirmed number")
    start = starts[0]
    numbers = tuple(NUMBER.finditer(text))
    matches = [match for match in numbers
               if start <= match.start() and match.end() <= start + len(evidence)]
    if len(matches) != 1 or Decimal(matches[0][0].translate(NUMBER_MARKS)) != numeric:
        raise ValueError("unconfirmed number")
    if len(numbers) > 1 and re.search(r"\bили\b", text, re.IGNORECASE):
        raise ValueError("ambiguous number")
    match = matches[0]
    before, after = text[:match.start()], text[match.end():]
    if (re.match(r"\s*[-–—]\s*[0-9]", after)
            or re.search(r"[0-9]\s*[-–—]\s*$", before)):
        raise ValueError("ambiguous number")
    suffix = AFTER_NUMBER.match(after)
    if suffix:
        spoken = suffix[1].casefold()
        if spoken not in AFTER_VALUE:
            target = str(unit).strip().rstrip(".").casefold()
            source_measure, target_measure = MEASURE_UNITS.get(spoken), MEASURE_UNITS.get(target)
            if source_measure and target_measure and source_measure[0] == target_measure[0]:
                if re.match(r"\s*[0-9]", after[suffix.end():]):
                    raise ValueError("compound measure")
                numeric *= Decimal(source_measure[1]) / Decimal(target_measure[1])
            elif spoken != target:
                raise ValueError("incompatible unit")
    result = float(numeric)
    if not math.isfinite(result):
        raise ValueError("unconfirmed number")
    return result


def normalized_patch(field, value, evidence, text, unit):
    if field in {"description", "action"}:
        if not rule_text(value, 500) or value.casefold() not in evidence.casefold():
            raise ValueError("unconfirmed wording")
        return value, 2 if field == "description" else 3
    if field in {"quantity", "duration"}:
        return numeric_patch(value, evidence, text, unit), 4 if field == "quantity" else 6
    if field == "date":
        date = dt.date.fromisoformat(value)
        if not any(rendering in evidence for rendering in (value, date.strftime("%d.%m.%Y"))):
            raise ValueError("unconfirmed date")
        return date.strftime("%d.%m.%Y"), 0
    time = dt.time.fromisoformat(value)
    if not any(time == dt.time(int(hour), int(minute), int(second or 0))
               for hour, minute, second in CLOCK.findall(evidence)):
        raise ValueError("unconfirmed clock")
    return time.strftime("%H:%M:%S"), 1


class DiaryLearning:
    def __init__(self, bot, reviewer, instructions, shared_store):
        self.bot = bot
        self.reviewer = reviewer
        self.instructions = instructions
        self.shared_store = shared_store
        bot.db.execute("""CREATE TABLE IF NOT EXISTS diary_feedback (
            update_id INTEGER PRIMARY KEY, source TEXT, plan TEXT, response TEXT
        )""")
        bot.db.execute("""CREATE TABLE IF NOT EXISTS diary_feedback_replies (
            message_id INTEGER PRIMARY KEY, origin TEXT NOT NULL
        )""")
        with closing(sqlite3.connect(shared_store)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS shared_diary_rules (code TEXT PRIMARY KEY)")

    def shared_instructions(self):
        with closing(sqlite3.connect(self.shared_store)) as db:
            rules = [SHARED_RULES[code][0] for (code,) in db.execute("SELECT code FROM shared_diary_rules ORDER BY code")
                     if code in SHARED_RULES]
        return "\n\n## Проверенные общие правила\n\n" + "\n".join(rules) if rules else ""

    def remember_reply(self, message_id, origin):
        with self.bot.db:
            self.bot.db.execute("INSERT OR IGNORE INTO diary_feedback_replies VALUES (?, ?)", (message_id, origin))

    def source_for(self, message):
        reply = message.get("reply_to_message") or {}
        chat = message["chat"]["id"]
        if original := self.bot.own_reply(chat, reply):
            return original
        message_id = reply.get("message_id")
        if reply.get("from", {}).get("is_bot") and type(message_id) is int:
            row = self.bot.db.execute("SELECT origin FROM diary_feedback_replies WHERE message_id=?",
                                      (message_id,)).fetchone()
            return row[0] if row else None
        return None

    def handle(self, update_id, message, text):
        signature = text.lstrip()
        if not signature or signature.startswith("/"):
            return None
        marked = FEEDBACK.match(signature)
        source = self.source_for(message)
        if not marked and not source:
            return None
        previous = self.bot.get("question")
        if not marked and previous and previous.get("origin") == source:
            return None
        saved = self.bot.db.execute("SELECT source, plan, response FROM diary_feedback WHERE update_id=?",
                                    (update_id,)).fetchone()
        if saved and saved[2] is not None:
            return saved[2]
        if saved:
            source, plan = saved[0], json.loads(saved[1])
        else:
            if self.bot.allow_model():
                return "Пока не смогла проверить поправку. Исходное сообщение сохранено."
            rows, original, snapshot = self.read_source(source)
            reply = message.get("reply_to_message") or {}
            plan = self.reviewer.plan(self.instructions, {
                "feedback": text, "original": original, "linked_rows": rows,
                "previous_reply": compact(reply.get("text"), 2400) if source and reply.get("from", {}).get("is_bot") else "",
                "manifest": self.bot.diary_instructions()[2], "shared_codes": list(SHARED_RULES),
            }, FEEDBACK_SCHEMA)
            if plan["route"] == "ignore" and not marked:
                return None
            if plan["route"] == "record":
                plan["snapshot"] = snapshot
            with self.bot.db:
                self.bot.db.execute("INSERT INTO diary_feedback VALUES (?, ?, ?, NULL)",
                                    (update_id, source, json.dumps(plan, ensure_ascii=False)))
        response = self.apply(update_id, source, plan, text)
        with self.bot.db:
            self.bot.db.execute("UPDATE diary_feedback SET response=? WHERE update_id=?", (response, update_id))
        return response

    def read_source(self, source):
        if not source:
            return [], "", []
        _, inbox = self.bot.sheets.owner_diary_rows("inbox")
        matches = [row for row in inbox if value_at(row, 0) == source]
        if len(matches) != 1:
            return [], "", []
        original = matches[0]
        rows = [row for row in self.bot.sheets.read("'События'!A2:O") if value_at(row, 8) == source]
        compact_rows = [
            {"row": i, "date": value_at(row, 0), "time": value_at(row, 1),
             "description": value_at(row, 2), "action": value_at(row, 3),
             "quantity": value_at(row, 4), "unit": value_at(row, 5), "duration": value_at(row, 6)}
            for i, row in enumerate(rows, 1)
        ]
        return compact_rows, "\n".join(str(value_at(original, i)) for i in (3, 4)).strip()[:6000], rows

    def apply(self, update_id, source, plan, text):
        route = plan["route"]
        evidence = (plan.get("evidence") or "").strip()
        if route in {"clarify", "ignore"} or not evidence or evidence not in text:
            return compact(plan.get("question"), 240) or FOLLOW_UP
        if route == "record":
            return self.correct(source, plan, evidence, text)
        if route == "personal":
            if not FUTURE_RULE.search(text):
                return "Это правило для будущих сообщений или поправка к одной записи?"
            return self.save_personal(update_id, plan)
        if route == "shared":
            return self.learn_shared(source, plan)
        return FOLLOW_UP

    def save_personal(self, update_id, plan):
        title, rule = rule_text(plan.get("title"), 100), rule_text(plan.get("rule"), 500)
        if not title or not rule:
            return "Как именно сформулировать правило для будущих записей?"
        key = sha256(f"{self.bot.owner}:{update_id}".encode()).hexdigest()[:32]
        row = self.bot.sheets.append_manifest_rule(title, rule, "rich-feedback-" + key)
        _, values = self.bot.sheets.owner_diary_rows("manifest")
        actual = values[row - 1] if row <= len(values) else []
        if len(actual) < 2 or actual[1] != rule:
            raise ProviderError("Дневник", "manifest rule unconfirmed")
        return f"Сохранила в твоём Манифесте, строка {row}. {rule}"

    def learn_shared(self, source, plan):
        if not source or not self.read_source(source)[1]:
            return "Ответь на исходный пример, чтобы я могла проверить общее правило."
        code = plan.get("shared_code")
        if code not in SHARED_RULES:
            draft = rule_text(plan.get("rule"), 500)
            return (f"Зафиксировала предложение общего правила для проверки. {draft}" if draft
                    else "Как сформулировать общее правило, которое следует из этой ошибки?")
        with closing(sqlite3.connect(self.shared_store)) as db, db:
            if db.execute("SELECT 1 FROM shared_diary_rules WHERE code=?", (code,)).fetchone():
                return f"Общее правило уже действует. {SHARED_RULES[code][0]}"
            if self.bot.allow_model():
                return "Зафиксировала предложение. Проверка общего правила пока недоступна."
            rule, cases = SHARED_RULES[code]
            verified = self.bot.model.plan(REGRESSION_PROMPT, {
                "rule": rule, "cases": [sample for sample, _ in cases],
            }, REGRESSION_SCHEMA)
            if verified["cases"] != [expected for _, expected in cases]:
                return "Зафиксировала предложение. Проверка на контрольных примерах не пройдена."
            db.execute("INSERT OR IGNORE INTO shared_diary_rules VALUES (?)", (code,))
        if rule not in self.shared_instructions():
            raise ProviderError("Дневник", "shared rule unconfirmed")
        return f"Общее правило проверила и добавила. {rule}"

    def correct(self, source, plan, evidence, text):
        if not source:
            return FOLLOW_UP
        field, value, index = plan["field"], plan["value"], plan["row"]
        if field not in PATCH_TYPES or not value or type(index) not in {int, float} or index != int(index) or index < 1:
            return "Какое событие и какое значение нужно исправить?"
        before = plan.get("snapshot") or []
        if index > len(before):
            return "Не нашла подтверждённую строку для этой поправки. " + FOLLOW_UP
        target = before[int(index) - 1]
        unit = "мин" if field == "duration" else value_at(target, 5)
        try:
            updated, column = normalized_patch(field, value, evidence, text, unit)
        except ValueError:
            if field in {"quantity", "duration"} and unit:
                return f"Укажи новое значение для этой записи одним числом в «{unit}»."
            return "Укажи новое значение явно, чтобы я могла его сверить."
        event_id = value_at(target, 11)
        all_rows = self.bot.sheets.read("'События'!A2:O")
        active = [row for row in current_events(all_rows) if value_at(row, 11) == event_id]
        if (not event_id or len(active) != 1 or value_at(active[0], 8) != source
                or value_at(target, 3) in FINANCIAL_LABELS
                or self.bot.event_writes.pending_event(self.bot.owner, self.bot.sheets.spreadsheet_id, event_id)):
            return "Эта строка относится к связанной записи или уже изменена. Укажи конкретную действующую запись."
        if any(value_at(row, 11) == event_id and row is not target for row in before):
            return "Эта правка затрагивает несколько связанных строк. Уточни, какую запись изменить."
        _, timing = self.bot.sheets.owner_diary_rows("time_basis")
        notes = next((value_at(row, 1) for row in timing if value_at(row, 0) == source), "")
        after = [[value_at(row, i) for i in range(15)] for row in before]
        chosen = after[int(index) - 1]
        chosen[column] = updated
        if field == "action":
            catalog = {row[0]: row for row in self.bot.sheets.read("'Действия'!A2:G") if row and row[0]}
            old_action = catalog.get(value_at(target, 3), [])
            new_action = catalog.get(updated, [])
            unit = value_at(target, 5)
            if (not new_action or updated in FINANCIAL_LABELS or value_at(old_action, 1) != value_at(new_action, 1)
                    or (unit and value_at(new_action, 2) and value_at(new_action, 2) != unit)):
                return "Для этого действия нужна отдельная запись или выбор действия из той же категории."
        if field in {"quantity", "duration"}:
            old = value_at(target, column)
            if type(old) in (int, float):
                pattern = re.compile(rf"(?<![\d.,]){re.escape(format(old, 'g'))}(?![\d.,])")
                if len(list(pattern.finditer(chosen[2]))) == 1:
                    chosen[2] = pattern.sub(format(updated, "g"), chosen[2])
                elif old != updated:
                    label = "количества" if field == "quantity" else "длительности в минутах"
                    chosen[2] = f"{chosen[2]} · уточнение {label}: {format(updated, 'g')}"
        if field == "time":
            remaining = [mark for mark in str(notes).split("|") if mark and mark != event_id]
            notes = "|" + "|".join(remaining) + "|" if remaining else ""
        actual = [row for row in all_rows if value_at(row, 8) == source]
        if row_fingerprints(actual) != row_fingerprints(after):
            if row_fingerprints(actual) != row_fingerprints(before):
                return "Запись изменилась во время проверки. Ответь на её последнее подтверждение."
            self.bot.sheets.replace_diary_events(source, before, after, notes)
        verified = [row for row in self.bot.sheets.read("'События'!A2:O") if value_at(row, 8) == source]
        if row_fingerprints(verified) != row_fingerprints(after):
            raise ProviderError("Дневник", "feedback correction unconfirmed")
        if field == "time":
            _, confirmed_times = self.bot.sheets.owner_diary_rows("time_basis")
            if not any(value_at(row, 0) == source and value_at(row, 1) == notes for row in confirmed_times):
                raise ProviderError("Дневник", "feedback time basis unconfirmed")
        shown = (f"{format(updated, '.15g')} {unit}".rstrip()
                 if field in {"quantity", "duration"} else value)
        return f"Исправила запись «{value_at(target, 3)}». Новое значение — {shown}."
