# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Generate a Sheets batch from a grid snapshot of known Rich rule layouts."""

import json
import sys

from bot.rich_rules import REF, REPO, REVISION_HEADER, SCHEMA, rules_url
from .bootstrap import cell, write_cells

LEGACY_REPO = "https://github.com/markmalina/tracker"
LEGACY_RULES = LEGACY_REPO + "/blob/main/tracking/event-rules.md"


def rule_rows(ref="main"):
    return [
        ["Репозиторий", REPO],
        ["Публичные правила", rules_url(ref)],
        ["Версия схемы", SCHEMA],
    ]


def rules_migration(snapshot, ref="main"):
    """Accept getSpreadsheet grid data for Rule!A3:B5 and Inbox!I1:I."""
    if not REF.fullmatch(ref):
        raise ValueError("invalid rules ref")
    sheets = {sheet["properties"]["title"]: sheet for sheet in snapshot["sheets"]}
    rule = sheets.get("Манифест") or sheets.get("Правило")
    if rule is None:
        raise ValueError("the manifest tab is missing")
    inbox = sheets["Входящие"]
    rule_id = rule["properties"]["sheetId"]
    inbox_id = inbox["properties"]["sheetId"]
    rule_data, = rule["data"]
    inbox_width = inbox["properties"]["gridProperties"]["columnCount"]
    if inbox_width < 8:
        raise ValueError("unsupported inbox width")
    if (rule_data.get("startRow"), rule_data.get("startColumn", 0)) != (2, 0):
        raise ValueError("snapshot must start at the manifest tab A3")

    def values(data, count, *, follow_links=False):
        result = []
        for row in data.get("rowData", []):
            cells = row.get("values", [])
            if len(cells) > count:
                raise ValueError("unexpected snapshot width")
            texts = []
            for entry in cells:
                value = entry.get("userEnteredValue")
                link = entry.get("hyperlink") if follow_links else None
                texts.append(link or (value.get("stringValue", False) if value else None))
            result.append(texts + [None] * (count - len(texts)))
        return result

    legacy = [["Общие правила", LEGACY_RULES], ["Репозиторий", LEGACY_REPO], [None, None]]
    current = values(rule_data, 2, follow_links=True)
    current += [[None, None]] * (3 - len(current))
    target = rule_rows(ref)
    if current not in (target, rule_rows(), legacy):
        raise ValueError("unknown rule layout")
    updates = []
    if current != target or values(rule_data, 2) != target:
        # Clear the two historical rich-text link presentations along with their values.
        rows = [{"values": [cell(text) for text in row]} for row in target]
        update = write_cells(rule_id, 2, 0, rows)
        update["updateCells"]["fields"] += ",textFormatRuns,userEnteredFormat.textFormat.link"
        updates.append(update)
    column = []
    if inbox_width == 8:
        updates.append({"appendDimension": {"sheetId": inbox_id, "dimension": "COLUMNS", "length": 1}})
    else:
        inbox_data, = inbox["data"]
        if (inbox_data.get("startRow", 0), inbox_data.get("startColumn")) != (0, 8):
            raise ValueError("snapshot must start at Входящие!I1")
        column = values(inbox_data, 1)
    if not column or all(row == [None] for row in column):
        updates.append(write_cells(inbox_id, 0, 8, [{"values": [cell(REVISION_HEADER)]}]))
    elif column[0] != [REVISION_HEADER]:
        raise ValueError("revision column is occupied")
    return {"requests": updates}


if __name__ == "__main__":
    json.dump(rules_migration(json.load(sys.stdin), sys.argv[1] if len(sys.argv) > 1 else "main"),
              sys.stdout, ensure_ascii=False, indent=2)
