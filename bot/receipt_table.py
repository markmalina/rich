# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Prepare and read back a native Telegram table for a photographed receipt."""

from decimal import Decimal

from .ledger import PAYMENT_ACTION, PLAN_SCHEMA, strict_object


HEADERS = ("Позиция", "Кол-во", "Цена", "Сумма")
ITEM_FIELDS = ("name", "quantity", "unit_price", "amount")
RECEIPT_PLAN_SCHEMA = strict_object({
    **PLAN_SCHEMA["properties"],
    "receipt_items": {"type": ["array", "null"], "maxItems": 100, "items": strict_object({
        "name": {"type": "string", "maxLength": 120},
        **{field: {"type": ["string", "null"], "maxLength": 48} for field in ITEM_FIELDS[1:]},
    })},
})


def table_for_receipt(plan, decision, batch):
    items = plan.get("receipt_items")
    if items is None or decision not in {"record", "clarify"}:
        return None
    if decision == "record" and (len(plan["events"]) != 1 or plan["events"][0]["kind"] != "purchase"):
        return None
    rows = [list(HEADERS)]
    for item in items:
        rows.append([" ".join((item[field] or "").split()) or "—" for field in ITEM_FIELDS])
    payments = [row for row in batch.rows if row[3] == PAYMENT_ACTION] if batch else []
    if len(payments) == 1:
        payment = payments[0]
        amount = format(abs(Decimal(str(payment[4]))), "f").replace(".", ",")
        currency = "₽" if payment[5] == "RUB" else payment[5]
        rows.append(["Итого по чеку", "—", "—", f"{amount} {currency}"])
    return rows if len(rows) > 1 else None


def rich_blocks(text, rows):
    cells = []
    for index, row in enumerate(rows):
        cells.append([
            {"text": value, "align": "right" if column else "left", "valign": "top",
             **({"is_header": True} if index == 0 else {})}
            for column, value in enumerate(row)
        ])
    return [
        {"type": "paragraph", "text": text},
        {"type": "table", "cells": cells, "is_bordered": True, "is_compact": True},
    ]


def plain_receipt(text, rows):
    return text + "\n\n" + "\n".join(" │ ".join(row) for row in rows)


def visible_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(visible_text(fragment) for fragment in value)
    if isinstance(value, dict):
        return visible_text(value.get("text"))
    return ""


def read_rich_receipt(message):
    content = message.get("rich_message")
    blocks = content.get("blocks") if isinstance(content, dict) else None
    if not isinstance(blocks, list):
        return message.get("text", ""), []
    text = []
    table = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "paragraph":
            text.append(visible_text(block.get("text")))
        elif block.get("type") == "table" and isinstance(block.get("cells"), list):
            table.extend([
                [visible_text(cell.get("text")) if isinstance(cell, dict) else "" for cell in row]
                for row in block["cells"] if isinstance(row, list)
            ])
    return "\n".join(text), table
