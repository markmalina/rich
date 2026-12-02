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
from .ledger import (FINANCIAL_LABELS, PAYMENT_ACTION, PURCHASE_ACTION, TELEGRAM_SOURCE,
                     Clarification, current_events, strict_object, value_at)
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
    ("RUB", "1"): "rub руб рубль рубля рублей ₽",
    ("BYN", "1"): "byn",
    ("USD", "1"): "usd доллар доллара долларов $",
    ("EUR", "1"): "eur евро €",
}
MEASURE_UNITS = {alias: key for key, aliases in MEASURES.items() for alias in aliases.split()}
AFTER_VALUE = {"и", "а", "но", "это", "пожалуйста", "точнее", "вместо", "в", "на", "за"}
NUMBER_MARKS = str.maketrans(",−", ".-")
CLOCK = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?![\d:])")
FUTURE_RULE = re.compile(
    r"\b(?:на\s+будущее|впредь|всегда|запомни|манифест|отныне|когда\s+я\s+говорю)\b", re.IGNORECASE,
)
FOLLOW_UP = "Ответь на исходное сообщение или моё подтверждение и скажи, что именно изменить."
UNDO = re.compile(r"(?:/undo|отмени(?: последнюю)? поправку)[.!]?", re.IGNORECASE)
RECENT_CORRECTION = re.compile(
    r"^(?:исправь\b|поправь\b|нет[,\s]+(?:я\s+)?(?:был[оаи]?|сделал[аи]?|"
    r"пробежал[аи]?|прош[ёе]л|съел[аи]?|выпил[аи]?)\b)", re.IGNORECASE,
)
REVISION_MARKER = "Версия поправки Дневника"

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

PATCH_TYPES = {"quantity", "duration", "date", "time", "description", "action", "amount"}
RECORD_ROUTES = {"record", "record_and_personal", "record_and_shared"}

FEEDBACK_SCHEMA = strict_object({
    "route": {"type": "string", "enum": [*sorted(RECORD_ROUTES), "personal", "shared", "clarify", "ignore"]},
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


def numeric_patch(value, evidence, text, unit, *, require_unit=False):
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
    if require_unit and (not suffix or suffix[1].casefold() in AFTER_VALUE):
        raise ValueError("unconfirmed unit")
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


def purchase_pair(rows):
    if len(rows) != 2 or {value_at(row, 3) for row in rows} != {PURCHASE_ACTION, PAYMENT_ACTION}:
        return None
    purchase, payment = sorted(rows, key=lambda row: row[3] != PURCHASE_ACTION)
    if (any(value_at(purchase, column) != value_at(payment, column) for column in (0, 1, 8, 11))
            or type(value_at(purchase, 4)) not in (int, float) or not math.isfinite(purchase[4]) or purchase[4] <= 0
            or type(value_at(payment, 4)) not in (int, float) or not math.isfinite(payment[4])
            or payment[4] >= 0 or not re.fullmatch(r"[A-Z]{3}", str(value_at(payment, 5)))
            or value_at(payment, 12) != "Деньги"):
        return None
    return purchase, payment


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

    def recent_source(self, message):
        message_id = message.get("message_id")
        if type(message_id) is not int:
            return None
        recent = self.bot.db.execute("""
            SELECT origin FROM diary_feedback_replies WHERE message_id BETWEEN ? AND ?
            GROUP BY origin ORDER BY MAX(message_id) DESC
        """, (message_id - 6, message_id - 1)).fetchall()
        if not recent:
            return None
        sources = [source for (source,) in recent]
        history = self.bot.sheets.read("'События'!A2:O")
        observed = {value_at(row, 8): set() for row in history if value_at(row, 8) in sources}
        for row in history:
            if value_at(row, 8) in observed and value_at(row, 11):
                observed[value_at(row, 8)].add(value_at(row, 11))
        seen_ids = set().union(*observed.values())
        active = [row for row in current_events(history) if value_at(row, 11) in seen_ids]
        if len(active) != 1:
            return None
        return next((source for source in sources if value_at(active[0], 11) in observed.get(source, ())), None)

    def handle(self, update_id, message, text):
        signature = text.strip()
        undo = bool(UNDO.fullmatch(signature))
        if not signature or signature.startswith("/") and not undo:
            return None
        marked = undo or FEEDBACK.match(signature)
        source = self.source_for(message)
        previous = self.bot.get("question")
        recent = RECENT_CORRECTION.match(signature)
        if recent and not source and not message.get("reply_to_message") and not previous:
            source = self.recent_source(message)
            marked = True
        if not marked and not source:
            return None
        if not marked and previous and previous.get("origin") == source:
            return None
        saved = self.bot.db.execute("SELECT source, plan, response FROM diary_feedback WHERE update_id=?",
                                    (update_id,)).fetchone()
        if saved and saved[2] is not None:
            return saved[2]
        if saved:
            source, plan = saved[0], json.loads(saved[1])
        else:
            if undo:
                plan = {"route": "undo"}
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
                if plan["route"] in RECORD_ROUTES:
                    plan["snapshot"] = snapshot
            with self.bot.db:
                self.bot.db.execute("INSERT INTO diary_feedback VALUES (?, ?, ?, NULL)",
                                    (update_id, source, json.dumps(plan, ensure_ascii=False)))
        origin = self.bot.source_id(message["chat"]["id"], message["message_id"])
        response = self.apply(update_id, origin, source, plan, text)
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
        history = self.bot.sheets.read("'События'!A2:O")
        event_ids = {value_at(row, 11) for row in history if value_at(row, 8) == source and value_at(row, 11)}
        rows = [row for row in current_events(history) if value_at(row, 11) in event_ids]
        compact_rows = [
            {"row": i, "date": value_at(row, 0), "time": value_at(row, 1),
             "description": value_at(row, 2), "action": value_at(row, 3),
             "quantity": value_at(row, 4), "unit": value_at(row, 5), "duration": value_at(row, 6)}
            for i, row in enumerate(rows, 1)
        ]
        return compact_rows, "\n".join(str(value_at(original, i)) for i in (3, 4)).strip()[:6000], rows

    def apply(self, update_id, origin, source, plan, text):
        route = plan["route"]
        if route == "undo":
            return self.undo(source, origin)
        evidence = (plan.get("evidence") or "").strip()
        if route in {"clarify", "ignore"} or not evidence or evidence not in text:
            return compact(plan.get("question"), 240) or FOLLOW_UP
        if route in RECORD_ROUTES:
            if route != "record" and not FUTURE_RULE.search(text):
                return "Уточни, это поправка к одной записи или также правило на будущее?"
            response = self.correct(source, origin, plan, evidence, text)
            if route == "record" or not response.startswith(("Исправила запись", "Это значение уже в Дневнике")):
                return response
            rule_result = (self.save_personal(update_id, plan) if route == "record_and_personal"
                           else self.learn_shared(source, plan))
            return f"{response}\n\n{rule_result}"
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

    def correct(self, source, origin, plan, evidence, text):
        if not source:
            return FOLLOW_UP
        field, value, index = plan["field"], plan["value"], plan["row"]
        if field not in PATCH_TYPES or not value or type(index) not in {int, float} or index != int(index) or index < 1:
            return "Какое событие и какое значение нужно исправить?"
        before = plan.get("snapshot") or []
        if index > len(before):
            return "Не нашла подтверждённую строку для этой поправки. " + FOLLOW_UP
        target = before[int(index) - 1]
        event_id = value_at(target, 11)
        if (not event_id
                or self.bot.event_writes.pending_event(self.bot.owner, self.bot.sheets.spreadsheet_id, event_id)):
            return "Предыдущая версия ещё сверяется. Дождись подтверждения и отправь поправку снова."
        linked = [row for row in before if value_at(row, 11) == event_id]
        if pair := purchase_pair(linked):
            return self.correct_purchase(origin, pair, field, value, evidence, text, target[3])
        if len(linked) != 1 or target[3] in FINANCIAL_LABELS or field == "amount":
            return "Эта правка требует однозначной записи или подтверждённой пары покупки и оплаты."
        unit = "мин" if field == "duration" else value_at(target, 5)
        try:
            updated, column = normalized_patch(field, value, evidence, text, unit)
        except ValueError:
            if field in {"quantity", "duration"} and unit:
                return f"Укажи новое значение для этой записи одним числом в «{unit}»."
            return "Укажи новое значение явно, чтобы я могла его сверить."
        chosen = [value_at(target, i) for i in range(15)]
        if chosen[column] == updated:
            return f"Это значение уже в Дневнике: {value}."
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
        chosen[8] = origin
        message_time = field != "time" and self.approximate_time(target)
        if not self.commit_revision([target], [chosen], message_time):
            return "Запись изменилась во время проверки. Ответь на её последнее подтверждение."
        shown = (f"{format(updated, '.15g')} {unit}".rstrip()
                 if field in {"quantity", "duration"} else value)
        previous = value_at(target, column)
        if previous != "" and field in {"quantity", "duration"}:
            previous = f"{previous} {unit}".rstrip()
        return (f"Исправила запись «{value_at(target, 3)}».\nБыло — {previous or 'пусто'}\nСтало — {shown}\n"
                "Чтобы отменить, ответь «Отмени поправку» на сообщение с поправкой.")

    def correct_purchase(self, origin, pair, field, value, evidence, text, target_action):
        purchase, payment = pair
        chosen = [[value_at(row, i) for i in range(15)] for row in pair]
        currency = payment[5]
        shown_unit = ""
        try:
            if field == "amount" and target_action == PAYMENT_ACTION:
                previous = -payment[4]
                named_amount = re.search(r"\b(?:сумм|итог|оплат|списан)\w*\b", text, re.IGNORECASE)
                updated = numeric_patch(value, evidence, text, currency, require_unit=not named_amount)
                money = Decimal(str(updated))
                precision = Decimal("0.01") if currency in {"BYN", "EUR", "RUB", "USD"} else Decimal("0.001")
                supplied = Decimal(value.translate(NUMBER_MARKS))
                if money <= 0 or money >= 10**12 or supplied != money.quantize(precision):
                    raise ValueError("invalid amount")
                summary, sep, old_total = str(purchase[2]).rpartition(" · итог ")
                if not sep or not old_total.endswith(f" {currency}"):
                    raise ValueError("unrecognized total")
                stated_amount = old_total.removesuffix(f" {currency}").translate(NUMBER_MARKS)
                if (not NUMERIC_VALUE.fullmatch(stated_amount)
                        or Decimal(stated_amount) != Decimal(str(previous))):
                    raise ValueError("inconsistent old total")
                chosen[0][2] = f"{summary} · итог {format(money, 'f')} {currency}"
                chosen[1][4] = -updated
                shown_unit = currency
            elif field in {"date", "time"}:
                updated, column = normalized_patch(field, value, evidence, text, "")
                previous = purchase[column]
                for row in chosen:
                    row[column] = updated
            elif field == "quantity" and target_action == PURCHASE_ACTION:
                shown_unit = purchase[5]
                previous = purchase[4]
                updated = numeric_patch(value, evidence, text, shown_unit)
                if updated <= 0:
                    raise ValueError("invalid quantity")
                chosen[0][4] = updated
            else:
                return "Для покупки можно уточнить сумму оплаты, количество покупки, дату или время."
        except ValueError:
            return f"Уточни значение для покупки и оплаты. Валюта записи — {currency}."
        if previous == updated:
            return "Это значение уже в Дневнике."
        for row in chosen:
            row[8] = origin
        if not self.commit_revision(pair, chosen, field != "time" and self.approximate_time(purchase)):
            return "Покупка изменилась во время проверки. Ответь на её последнее подтверждение."

        def display(item):
            number = format(item, ".15g") if type(item) in (int, float) else item
            return f"{number} {shown_unit}".rstrip()

        return (f"Исправила запись покупки и оплаты.\nБыло — {display(previous)}\nСтало — {display(updated)}\n"
                "Чтобы отменить, ответь «Отмени поправку» на сообщение с поправкой.")

    def undo(self, source, origin):
        instruction = "Ответь «Отмени поправку» на сообщение с последней поправкой к этой записи."
        if not source:
            return instruction
        history = self.bot.sheets.read("'События'!A2:O")
        active = current_events([row for row in history if value_at(row, 8) != origin])
        target = [row for row in active if value_at(row, 8) == source]
        if not target or not self.revision_time(source):
            return instruction
        event_id = value_at(target[0], 11)
        prior = current_events([row for row in history if value_at(row, 11) == event_id
                                and value_at(row, 8) not in {source, origin}])
        pair = purchase_pair(target)
        restorable = purchase_pair(prior) if pair else tuple(prior) if len(target) == len(prior) == 1 else None
        if (not restorable or (not pair and value_at(target[0], 3) in FINANCIAL_LABELS)
                or self.bot.event_writes.pending_event(self.bot.owner, self.bot.sheets.spreadsheet_id, event_id)):
            return instruction
        restored = [[value_at(row, i) for i in range(15)] for row in restorable]
        for row in restored:
            row[8] = origin
        if not self.commit_revision(pair or target, restored, self.approximate_time(restorable[0])):
            return "Запись уже изменилась. Отмена этой поправки не применена."
        return f"Отменила поправку к записи «{value_at(target[0], 3)}». Восстановила «{value_at(restored[0], 2)}»."

    def revision_time(self, source):
        _, rows = self.bot.sheets.owner_diary_rows("time_basis")
        return next((row for row in rows if value_at(row, 0) == source and value_at(row, 2) == REVISION_MARKER), None)

    def approximate_time(self, row):
        source, key = value_at(row, 8), value_at(row, 11)
        _, rows = self.bot.sheets.owner_diary_rows("time_basis")
        revision = next((entry for entry in rows if value_at(entry, 0) == source and
                         value_at(entry, 2) == REVISION_MARKER), None)
        original = str(key).rsplit("-e", 1)[0]
        entry = revision or next((entry for entry in rows if value_at(entry, 0) == original), [])
        return f"|{key}|" in str(value_at(entry, 1))

    def commit_revision(self, target, revised, message_time):
        before = [[value_at(row, i) for i in range(15)] for row in target]
        left, right = (TELEGRAM_SOURCE.fullmatch(str(rows[0][8])) for rows in (before, revised))
        if not left or not right or left[1] != right[1] or int(left[2]) >= int(right[2]):
            return False
        try:
            self.bot.sheets.revise_diary_event(before, revised, message_time=message_time)
        except ProviderError as error:
            if error.status == "operation rejected (diary conflict)":
                return False
            raise
        history = self.bot.sheets.read("'События'!A2:O")
        key, origin = revised[0][11], revised[0][8]
        confirmed = [row for row in current_events(history) if value_at(row, 11) == key]
        expected_flags = f"|{key}|" if message_time else ""
        if (row_fingerprints(confirmed) != row_fingerprints(revised) or
                value_at(self.revision_time(origin) or [], 1, None) != expected_flags):
            raise ProviderError("Дневник", "feedback correction unconfirmed")
        return True
