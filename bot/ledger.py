# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import datetime as dt
from decimal import Decimal
import math
import re
from zoneinfo import ZoneInfo

TELEGRAM_SOURCE = re.compile(r"tg-([0-9]+)-([0-9]+)")
TELEGRAM_EVENT = re.compile(r"tg-([0-9]+)-[0-9]+-e[0-9]+")

GROUP_SOURCE = re.compile(r"(tgg-[0-9]+-[0-9]+)(?:-r([1-9][0-9]*))?")
GROUP_EVENT = re.compile(r"(tgg-[0-9]+-[0-9]+)-e[0-9]+")

MOSCOW = ZoneInfo("Europe/Moscow")
SHEETS_EPOCH = dt.date(1899, 12, 30)
INBOX_HEADERS = [
    "ID входящего", "Получено (МСК)", "Источник", "Исходный текст", "Оригинал",
    "Расшифровка / распознавание", "ID событий со временем сообщения", "Исходное основание времени",
]
QUERY_FIELDS = {"from_date": "string", "to_date": "string", "category": "string", "action": "string", "search": "string"}
FINANCE_ACTIONS = {
    "income": "Доход",
    "expense": "Расход",
    "internal_transfer": "Перевод между своими счетами",
    "transfer": "Перевод денег",
}
PURCHASE_ACTION = "Приобретение"
PAYMENT_ACTION = "Оплата"
FINANCIAL_LABELS = {"Финансы", PURCHASE_ACTION, PAYMENT_ACTION, *FINANCE_ACTIONS.values()}
OUTGOING_ACTIONS = {PAYMENT_ACTION, FINANCE_ACTIONS["expense"]}
MONEY_ACTIONS = {PAYMENT_ACTION, *FINANCE_ACTIONS.values()}
RECEIPT_WORD = re.compile(r"\bчек(?:у|е|а|ом)?\b", re.IGNORECASE)
RECEIPT_TOTAL_RUB = re.compile(
    r"\b(?:итог(?:о)?|к оплате)\s*[:=—-]?\s*(\d{1,12}(?:[.,]\d{1,2})?)\s*(?:₽|руб\b|RUB\b)",
    re.IGNORECASE,
)
AMOUNT_RUB = re.compile(r"(?<![\d.,])(\d{1,12}(?:[.,]\d{1,2})?)\s*(?:₽|руб\b|RUB\b)", re.IGNORECASE)
PAYMENT_DESCRIPTION = re.compile(r"^оплат[аиу]\s+(?:покупк[аиу]|чек[ау])\b", re.IGNORECASE)
FOOD_WEIGHT = r"([0-9]{1,6}(?:[.,][0-9]{1,3})?)\s*(грамм(?:а|ов)?|гр\.?|г|килограмм(?:а|ов)?|кг)"
PACKAGED_FOOD = re.compile(
    rf"(?:я\s+)?(купила?)\s+([^,.;?!\n]{{1,120}}?),?\s+{FOOD_WEIGHT}\s*,\s*"
    rf"(съела?)(?:\s+часть)?\s*,\s*(?:остал(?:ся|ось|ась)\s+(?:(?:пакет|пачка|контейнер)\s+)?|остаток\s+)"
    rf"{FOOD_WEIGHT}\s+(?:вместе\s+)?с\s+(?:упаковкой|пакетом|тарой|контейнером)[.!]?",
    re.IGNORECASE,
)
EVENT_FIELDS = {
    "date": "string", "time": "string", "action": "string", "summary": "string",
    "quantity": "number", "unit": "string", "duration": "number", "resource": "string",
    "account": "string", "payment_account": "string", "destination_account": "string",
    "party": "string", "amount": "number", "currency": "string",
    "face_text": "string", "met": "number", "body_weight_kg": "number", "gratitude": "boolean",
}


def strict_object(properties):
    return {
        "type": "object", "properties": properties, "required": list(properties),
        "additionalProperties": False,
    }


def optional_fields(fields):
    return {key: {"type": [kind, "null"]} for key, kind in fields.items()}


PLAN_SCHEMA = strict_object({
    "decision": {"type": "string", "enum": ["record", "query", "clarify", "ignore"]},
    "continues": {"type": "boolean"},
    "message": {"type": "string"},
    "extracted": {"type": ["string", "null"]},
    "events": {"type": "array", "items": strict_object({
        "kind": {"type": "string", "enum": ["activity", "purchase", "acquisition", "fact", *FINANCE_ACTIONS]},
        **optional_fields(EVENT_FIELDS),
    })},
    "query": strict_object(optional_fields(QUERY_FIELDS)),
})


class Clarification(ValueError):
    pass


def packaged_food_plan(text, actions):
    match = PACKAGED_FOOD.fullmatch(text.strip())
    action = next((name for name in ("Приём еды", "Питание")
                   if value_at(actions.get(name, []), 1) == "Приём пищи"), None)
    if not match or not action:
        return None
    bought_verb, item, bought, bought_unit, ate_verb, left, left_unit = match.groups()
    if re.search(r"\bза\s+\d|₽|\b(?:рубл\w*|чек\w*)\b", item, re.IGNORECASE):
        return None
    quantity = float(bought.replace(",", "."))
    if quantity <= 0 or float(left.replace(",", ".")) <= 0:
        return None
    bought_unit = "кг" if bought_unit.casefold().startswith("к") else "г"
    left_unit = "кг" if left_unit.casefold().startswith("к") else "г"
    purchase = {**dict.fromkeys(EVENT_FIELDS), "kind": "acquisition", "resource": item,
                "summary": f"{bought_verb.capitalize()} {item}", "quantity": quantity, "unit": bought_unit}
    meal = {**dict.fromkeys(EVENT_FIELDS), "kind": "fact", "action": action, "resource": item,
            "summary": f"{ate_verb.capitalize()} часть. Остаток {left.replace('.', ',')} {left_unit} с упаковкой. Вес порции неизвестен"}
    return {"decision": "record", "continues": False, "extracted": None,
            "query": dict.fromkeys(QUERY_FIELDS), "events": [purchase, meal],
            "message": f"Записала, что ты {bought_verb.lower()} {item} ({bought.replace('.', ',')} {bought_unit}) "
                       f"и {ate_verb.lower()} часть. "
                       "Сколько весит пустая упаковка? Тогда можно посчитать порцию."}


def sheets_timestamp(value):
    elapsed = value.astimezone(MOSCOW).replace(tzinfo=None) - dt.datetime.combine(SHEETS_EPOCH, dt.time())
    return elapsed.total_seconds() / 86400


def as_date(value):
    if isinstance(value, (int, float)):
        return SHEETS_EPOCH + dt.timedelta(days=int(value))
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        try:
            return dt.datetime.strptime(value, "%d.%m.%Y").date()
        except ValueError:
            return None


def event_clock(event, received):
    if event["date"]:
        day = as_date(event["date"])
        if day is None:
            raise Clarification("Уточни дату события.")
    else:
        day = received.date()
    if event["time"]:
        try:
            clock = dt.time.fromisoformat(event["time"])
        except ValueError:
            raise Clarification("Уточни время события.") from None
        if clock.tzinfo:
            raise Clarification("Уточни время события по Москве.")
        return (day - SHEETS_EPOCH).days, (clock.hour * 3600 + clock.minute * 60 + clock.second) / 86400, False
    value = sheets_timestamp(received)
    return (day - SHEETS_EPOCH).days, value % 1, True


def value_at(row, index, default=""):
    return row[index] if len(row) > index else default


def current_events(rows):
    latest, revisions = {}, []
    for row in rows:
        key = value_at(row, 11)
        source = TELEGRAM_SOURCE.fullmatch(str(value_at(row, 8)))
        event = TELEGRAM_EVENT.fullmatch(str(key))
        revision = int(source[2]) if source and event and source[1] == event[1] else None
        if key and str(key).startswith("tgg-"):
            group_source = GROUP_SOURCE.fullmatch(str(value_at(row, 8)))
            group_event = GROUP_EVENT.fullmatch(str(key))
            if group_source and group_event and group_source[1] == group_event[1]:
                revision = int(group_source[2] or 0)
        if revision is not None:
            latest[key] = max(latest.get(key, 0), revision)
        revisions.append((key, revision))
    return [row for row, (key, revision) in zip(rows, revisions)
            if revision is None or (latest[key] == revision and (not key.startswith("tgg-") or value_at(row, 3)))]


def revised_quantity(rows, target, origin, amount, unit, selected):
    candidates = {row[11] for row in rows if value_at(row, 8) == target
                  and TELEGRAM_EVENT.fullmatch(str(value_at(row, 11)))}
    if selected and selected not in candidates:
        raise Clarification("Этот ID не относится к исходному сообщению.")
    if not candidates:
        raise Clarification("В ответе на это сообщение не нашёл подтверждённое событие в «БАЗЕ».")
    if not selected and len(candidates) != 1:
        options = sorted(candidates)
        raise Clarification("Выбери ID события и ответь на исходное сообщение командой /amount ID число: "
                            + ", ".join(options[:20]))
    key = selected or next(iter(candidates))
    active = [row for row in current_events(rows) if value_at(row, 11) == key]
    if len(active) != 1 or value_at(active[0], 3) in FINANCIAL_LABELS or type(value_at(active[0], 4)) not in (int, float):
        raise Clarification("Здесь можно изменить количество только у одной строки с числом. "
                            "Для связанного или денежного события нужна отдельная правка.")
    existing = active[0]
    if unit and unit.casefold() != str(value_at(existing, 5)).casefold():
        raise Clarification("Оставь прежнюю единицу или укажи только число.")
    new_source = TELEGRAM_SOURCE.fullmatch(origin)
    active_source = TELEGRAM_SOURCE.fullmatch(str(existing[8]))
    if not new_source or not active_source or new_source[1] != active_source[1] or int(new_source[2]) <= int(active_source[2]):
        raise Clarification("Эта правка уже обработана или старше действующей версии.")
    revised = [value_at(existing, i) for i in range(15)]
    revised[2] = revised[12] or revised[3]
    revised[4] = amount
    revised[8] = origin
    return revised


def action_catalog(rows):
    actions = {row[0]: row for row in rows if row and row[0]}
    for action in FINANCE_ACTIONS.values():
        actions.setdefault(action, [action, "Финансы", "", "", "", "", "Финансы"])
    return actions


def met_number(value):
    try:
        result = float(str(value).replace(",", "."))
    except ValueError:
        return None
    return result if math.isfinite(result) and result > 0 else None


def single_rub_receipt_total(text):
    totals = RECEIPT_TOTAL_RUB.findall(text)
    if len(totals) != 1 or len(RECEIPT_WORD.findall(text)) != 1:
        return None
    total = Decimal(totals[0].replace(",", "."))
    if sum(Decimal(value.replace(",", ".")) == total for value in AMOUNT_RUB.findall(text)) == 1:
        return total
    return None


def technical_purchase_events(origin, events):
    return {
        f"{origin}-e{index}"
        for index, event in enumerate(events, 1)
        if event["kind"] == "purchase" and met_number(event["duration"]) is None
    }


def duplicate_receipt_payments(events, text):
    """Identify a second representation of the one explicitly reported receipt."""
    total = single_rub_receipt_total(text)
    if total is None:
        return set()

    matching = [
        (index, event) for index, event in enumerate(events, 1)
        if event["kind"] in {"purchase", "expense"} and event["currency"] == "RUB"
        and type(event["amount"]) in (int, float) and Decimal(str(event["amount"])) == total
    ]
    purchases = [
        event for _, event in matching if event["kind"] == "purchase"
        and not PAYMENT_DESCRIPTION.match((event["summary"] or "").strip())
        and (event["quantity"] is None or event["quantity"] > 0)
    ]
    if len(purchases) != 1:
        return set()
    purchase = purchases[0]
    return {
        index for index, event in matching
        if PAYMENT_DESCRIPTION.match((event["summary"] or "").strip())
        and all(not (purchase[field] and event[field])
                or purchase[field].strip().casefold() == event[field].strip().casefold()
                for field in ("party", "date", "time"))
        and not event["gratitude"]
    }


def ledger_rows(events, origin, received, actions, default_weight, *, source_text=""):
    if not events or len(events) > 20:
        raise Clarification("Перечисли до 20 событий в одном сообщении.")
    duplicate_payments = duplicate_receipt_payments(events, source_text) if len(events) > 1 and source_text else set()
    result, by_message_time = [], []
    for index, event in enumerate(events, start=1):
        if index in duplicate_payments:
            continue
        event_id = f"{origin}-e{index}"
        day, clock, used_receipt_time = event_clock(event, received)
        if used_receipt_time:
            by_message_time.append(event_id)
        units = event["unit"] or value_at(actions.get(event["action"], []), 2)
        duration = met_number(event["duration"])
        summary = event["summary"] or event["action"] or "Событие"

        def row(action, quantity, unit, resource, account="", party="", minutes=None, intensity=None,
                body_weight=None, face="", description=summary):
            if action not in actions and action not in FINANCE_ACTIONS.values():
                raise Clarification(f"Какое действие из справочника использовать для записи «{description}»?")
            return [
                (SHEETS_EPOCH + dt.timedelta(days=day)).strftime("%d.%m.%Y"),
                str(dt.timedelta(seconds=min(86399, int(round(clock * 86400))))).zfill(8),
                description, action, quantity if quantity is not None else "", unit or "",
                minutes or "", intensity or "", origin, body_weight or "", face, event_id,
                resource or "", account or "", party or "",
            ]

        kind = event["kind"]
        if kind == "acquisition":
            if event["amount"] is not None or event["currency"]:
                raise Clarification("Уточни итог покупки и валюту.")
            if event["quantity"] is not None and event["quantity"] <= 0:
                raise Clarification("Какое количество было куплено?")
            quantity, unit = (1, "покупка") if event["quantity"] is None else (event["quantity"], event["unit"])
            result.append(row(PURCHASE_ACTION, quantity, unit, event["resource"] or "Покупка",
                              event["account"], event["party"], duration, face=event["face_text"] or ""))
            continue
        if kind == "purchase" or kind in FINANCE_ACTIONS:
            amount = event["amount"]
            currency = event["currency"] or ""
            if type(amount) not in (int, float) or met_number(amount) is None:
                raise Clarification("Какая была итоговая сумма?")
            if len(currency) != 3 or not currency.isascii() or not currency.isalpha() or currency != currency.upper():
                raise Clarification("В какой валюте была сумма?")
            if kind == "purchase":
                if event["quantity"] is not None and event["quantity"] < 0:
                    raise Clarification("Какое количество было куплено?")
                resource = event["resource"] or "Покупка"
                total = format(Decimal(str(amount)), "f")
                purchase_label = f"{summary} · итог {total} {currency}"
                result.append(row(PURCHASE_ACTION, event["quantity"] or 1, event["unit"] or "шт.",
                                  resource, event["account"] or "", event["party"], duration or 1,
                                  description=purchase_label))
                result.append(row(PAYMENT_ACTION, -amount, currency, "Деньги", event["payment_account"],
                                  event["party"], duration or 1, description="Оплата покупки"))
            elif kind == "internal_transfer":
                sender = (event["account"] or "").strip()
                recipient = (event.get("destination_account") or "").strip()
                if not sender or not recipient or sender.casefold() == recipient.casefold():
                    raise Clarification("С какого своего счёта и на какой свой счёт переведены деньги?")
                action = FINANCE_ACTIONS[kind]
                result.extend([
                    row(action, -amount, currency, "Деньги", sender, minutes=duration,
                        description=f"{action} · списание с {sender}"),
                    row(action, amount, currency, "Деньги", recipient,
                        description=f"{action} · поступление на {recipient}"),
                ])
            else:
                action = FINANCE_ACTIONS[kind]
                description = summary if summary != "Событие" else action
                signed = amount if kind == "income" else -amount
                result.append(row(action, signed, currency, "Деньги", event["account"], event["party"], duration,
                                  description=description))
                if event["gratitude"] and kind in {"expense", "transfer"}:
                    result.append(row("Благодарность", 1, "ед.", "Благодарность", party=event["party"],
                                      description="Получена благодарность"))
            continue

        action = event["action"]
        if not action:
            raise Clarification("Какое действие записать?")
        if action in FINANCIAL_LABELS or action == "Расход калорий":
            raise Clarification("Уточни, что произошло и какую сумму или действие нужно учесть.")
        if event["quantity"] is None and value_at(actions.get(action, []), 1) == "Приём пищи":
            units = ""
        exercise = value_at(actions.get(action, []), 6) == "Физические упражнения"
        met = met_number(event["met"]) if exercise else None
        weight = met_number(event["body_weight_kg"]) if exercise else None
        result.append(row(action, event["quantity"], units, event["resource"], event["account"],
                          event["party"], duration, met, weight, event["face_text"] or ""))
        if exercise and duration is not None:
            intensity = met or met_number(value_at(actions[action], 3))
            estimate_weight = weight or met_number(default_weight)
            calories = None
            if intensity and estimate_weight:
                calories = -round(max(0, intensity - 1) * 3.5 * estimate_weight / 200 * duration, 1)
            result.append(row("Расход калорий", calories, "ккал", "Калории", "Тело",
                              description="Оценка активного расхода энергии"))
    return result, "|" + "|".join(by_message_time) + "|" if by_message_time else ""


def summarize_query(rows, actions, query, today):
    since = as_date(query["from_date"]) or today
    until = as_date(query["to_date"]) or since
    if since > until or (until - since).days > 366:
        raise Clarification("Уточни период до одного года.")
    matches = []
    for row in current_events(rows):
        date = as_date(value_at(row, 0))
        action = value_at(row, 3)
        if not date or not since <= date <= until or not action:
            continue
        if query["action"] and action != query["action"]:
            continue
        if query["category"] and query["category"] not in actions.get(action, [])[1:2] + actions.get(action, [])[6:7]:
            continue
        description = value_at(row, 2) or action
        part = " ".join(str(x) for x in [description, value_at(row, 12), value_at(row, 14)])
        if query["search"] and query["search"].casefold() not in part.casefold():
            continue
        time = value_at(row, 1)
        if isinstance(time, (int, float)):
            minute = round(time * 1440) % 1440
            time = f"{minute // 60:02d}:{minute % 60:02d}"
        date_label = date.strftime("%d.%m")
        quantity = value_at(row, 4)
        unit = value_at(row, 5)
        amount = f" · {quantity} {unit}".rstrip() if quantity != "" else ""
        matches.append((date, str(time), f"{date_label} {time} · {description}{amount}"))
    if not matches:
        return "За этот период подходящих записей в «БАЗЕ» нет."
    matches.sort()
    lines = [item[2] for item in matches[-15:]]
    return "\n".join([f"В «БАЗЕ» найдено строк: {len(matches)}.", *lines])[:3900]
