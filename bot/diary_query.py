# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Read evidence from a single, already bound personal workbook. No model-supplied ranges."""

import datetime as dt
import json
import math

from .ledger import Clarification, MOSCOW, SHEETS_EPOCH, as_date, current_events, value_at
from .providers import ProviderError


COLUMNS = {
    "events": ("Дата", "Время в строке, МСК", "Событие", "Действие", "Количество", "Ед.",
               "Длительность, мин", "MET", "ID входящего", "Вес, кг", "Описание для Face",
               "ID события", "Ресурс", "Склад / счёт", "Контрагент", "Основание времени"),
    "manifest": ("A", "B", "C", "D"),
    "actions": ("Действие", "Родитель", "Ед.", "MET", "Сек./повт.", "Метод и допущения", "Категория",
                "Параметр", "Значение"),
    "inbox": ("ID входящего", "Получено, МСК", "Источник", "Исходный текст", "Расшифровка"),
}
EVIDENCE_CHARS = 24000
UNSUPPORTED = "operation rejected (unsupported operation)"


def _source_denied(error):
    return error.status in {401, 403, "operation rejected (access denied)", "назначение изменилось"}


def _period_date(raw):
    if raw is None:
        return None
    try:
        return dt.date.fromisoformat(raw)
    except (TypeError, ValueError):
        raise Clarification("Уточни даты начала и конца периода.") from None


def _local_date(value):
    try:
        if isinstance(value, str):
            try:
                stamp = dt.datetime.fromisoformat(value)
                return (stamp.astimezone(MOSCOW) if stamp.tzinfo else stamp).date()
            except ValueError:
                return as_date(value.split(" ", 1)[0])
        if type(value) in (float, int) and math.isfinite(value):
            return as_date(value)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _timestamp(value):
    if type(value) in (int, float) and math.isfinite(value):
        try:
            stamp = dt.datetime.combine(SHEETS_EPOCH, dt.time()) + dt.timedelta(days=value)
            return stamp.isoformat(timespec="seconds")
        except OverflowError:
            pass
    if isinstance(value, str):
        try:
            stamp = dt.datetime.fromisoformat(value)
            if stamp.tzinfo:
                return stamp.astimezone(MOSCOW).isoformat(timespec="seconds")
        except ValueError:
            pass
    return value


def _clock(value):
    if type(value) in (int, float) and 0 <= value < 1:
        seconds = min(86399, round(value * 86400))
        return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"
    return value


def _manifest_entries(title, rows, issues):
    if len(rows) >= 5 and value_at(rows[4], 0) == "Версия схемы":
        return title, 7, rows[6:]
    if rows:
        issues.append("Манифест в свободной форме: проверь смысл пунктов по исходному тексту.")
    return title, 1, rows


def _manifest(sheets, issues):
    try:
        title, rows = sheets.owner_diary_rows("manifest")
        return _manifest_entries(title, rows, issues)
    except ProviderError as error:
        if error.status != UNSUPPORTED:
            raise

    # Old deployments expose only 44 user rows. Never infer absence beyond row 50.
    issues.append("Старый мост даёт только ограниченный диапазон Манифеста до строки 50.")
    # Before the physical rename some owners had a separate, optional «Манифест» tab.
    try:
        rows = sheets.call("manifest", "'Манифест'!A1:D50").get("values")
        if not isinstance(rows, list) or any(not isinstance(row, list) for row in rows):
            raise ProviderError("Apps Script", "invalid manifest response")
        if rows:
            return _manifest_entries("Манифест", rows, issues)
    except ProviderError as error:
        if error.status != UNSUPPORTED:
            raise
    return "Правило", 7, sheets.read("'Правило'!A7:D50")


def _event_clock_basis(row, stamps):
    source, event_id = str(value_at(row, 8)), str(value_at(row, 11))
    if value_at(row, 1) == "":
        return "Время не указано"
    original = event_id.rsplit("-e", 1)[0] if event_id.startswith(("tg-", "tgg-")) else source
    latest = stamps.get(source)
    info = latest if latest and value_at(latest, 2) == "Версия поправки Дневника" else stamps.get(original)
    if info is None:
        return "Основание времени не подтверждено"
    if event_id and f"|{event_id}|" in str(value_at(info, 1)):
        return "Время сообщения, время события неизвестно"
    if source.startswith("legacy-"):
        return value_at(info, 2) or "Основание времени не подтверждено"
    if event_id and original.startswith(("tg-", "tgg-")):
        return "Время события"
    return value_at(info, 2) or "Основание времени не подтверждено"


def _source_rows(sheets, source, issues):
    if source == "manifest":
        title, first, rows = _manifest(sheets, issues)
        return title, enumerate(rows, first)
    if source == "actions":
        try:
            title, rows = sheets.owner_diary_rows("actions")
        except ProviderError as error:
            if error.status != UNSUPPORTED:
                raise
            issues.append("Старый мост возвращает столбцы A–G справочника без его параметров H–I.")
            title, rows = "Действия", sheets.read("'Действия'!A2:G")
        return title, enumerate(rows, 2)
    if source == "inbox":
        title, rows = sheets.owner_diary_rows("inbox")
        return title, enumerate(rows, 2)

    rows = sheets.read("'События'!A2:O")
    stamps = {}
    if rows:
        try:
            _, time_rows = sheets.owner_diary_rows("time_basis")
            for row in time_rows:
                key = str(value_at(row, 0))
                # Duplicate source IDs leave the provenance ambiguous.
                stamps[key] = None if key in stamps else row
        except ProviderError as error:
            if _source_denied(error):
                raise
            issues.append("Основание времени недоступно. Время в строке может быть временем сообщения.")
    positions = {id(row): i for i, row in enumerate(rows, 2)}
    events = []
    for row in current_events(rows):
        if not any(value != "" and value is not None for value in row):
            continue
        data = [value_at(row, i) for i in range(15)]
        data[1] = _clock(data[1])
        data.append(_event_clock_basis(row, stamps))
        events.append((positions[id(row)], data))
    return "События", events


def _evidence(sheets, source, start, end, focus, exclude_origin, budget):
    issues, records = [], []
    section = {"columns": COLUMNS[source], "records": [], "complete": False, "issues": issues}
    try:
        title, rows = _source_rows(sheets, source, issues)
    except ProviderError as error:
        if _source_denied(error):
            raise
        issues.append("Источник не удалось прочитать в личной БАЗЕ.")
        return section

    undated = 0
    for index, row in rows:
        if not any(value is not None and value != "" for value in row):
            continue
        values = list(row[:len(COLUMNS[source])])
        if source in {"inbox", "events"}:
            if exclude_origin and value_at(row, 0 if source == "inbox" else 8) == exclude_origin:
                continue
            date_index = 1 if source == "inbox" else 0
            raw_date = value_at(row, date_index)
            day = _local_date(raw_date)
            if (start or end) and day is None:
                undated += 1
                continue
            if (start and day < start) or (end and day > end):
                continue
            if source == "events" and day:
                values[0] = day.isoformat()
            if source == "inbox" and len(values) > 1:
                values[1] = _timestamp(raw_date)
        match_text = " ".join(str(value) for value in values).casefold()
        rank = sum(word in match_text for word in focus)
        records.append((rank, index, values))
    if undated:
        issues.append(f"Строк с неопределимой датой вне отбора: {undated}.")
    section["matching_rows"] = len(records)
    selected, clipped, used = [], False, 0
    for _, index, values in sorted(records, key=lambda item: (-item[0], -item[1])):
        # An unusually large cell or record should not consume the whole evidence budget.
        cell_limit = min(1800, max(120, budget // (len(values) + 1) // 2))
        compact = [v[:cell_limit] + "…" if isinstance(v, str) and len(v) > cell_limit else v for v in values]
        record = {"ref": f"{title}!{index}", "values": compact}
        cost = len(json.dumps(record, ensure_ascii=False))
        if used + cost <= budget:
            selected.append((index, record))
            used += cost
            clipped |= values != compact
    section["records"] = [record for _, record in sorted(selected)]
    if len(selected) != len(records):
        issues.append(f"В ответ помещено строк: {len(selected)} из {len(records)} за выбранный период.")
    if clipped:
        issues.append("Длинные значения в показанных строках сокращены.")
    section["complete"] = not issues
    return section


def read_diary_evidence(sheets, *, sources, start_date=None, end_date=None, focus_terms=(), exclude_origin=None):
    """Only the bound sheet object and an allowlist determine where data can be read."""
    start, end = _period_date(start_date), _period_date(end_date)
    if start and end and start > end:
        raise Clarification("Начало периода позже его окончания. Уточни даты.")
    if not isinstance(sources, (list, tuple)) or any(not isinstance(s, str) or s not in COLUMNS for s in sources):
        raise Clarification("Уточни, какой раздел личной БАЗЫ посмотреть.")
    if not isinstance(focus_terms, (list, tuple)) or any(not isinstance(s, str) for s in focus_terms):
        raise Clarification("Уточни, какие записи искать.")
    focus = [s.strip().casefold()[:80] for s in focus_terms[:8] if s.strip()]
    names = list(dict.fromkeys(sources))
    sections = {name: _evidence(sheets, name, start, end, focus, exclude_origin, EVIDENCE_CHARS // len(names))
                for name in names}
    return {"start_date": start_date, "end_date": end_date, "sources": sections,
            "complete": all(section["complete"] for section in sections.values())}
