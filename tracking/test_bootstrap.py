# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import hashlib
import unittest
from unittest.mock import patch

from bot.ledger import FINANCE_ACTIONS, INBOX_HEADERS
from bot.rich_rules import REVISION_HEADER

from .bootstrap import setup_requests, workbook
from .group_revision_migration import FORMULAS, group_revision_migration


class BootstrapTest(unittest.TestCase):
    def test_base_matches_bot_and_face_contract(self):
        base = workbook("БАЗА")
        sheets = {sheet["properties"]["title"]: sheet for sheet in base["sheets"]}
        self.assertEqual(list(sheets), ["Входящие", "События", "Действия", "Манифест", "Faces", "Экспорт Faces"])
        rows = sheets["Входящие"]["data"][0]["rowData"]
        self.assertEqual([cell["userEnteredValue"]["stringValue"] for cell in rows[0]["values"]],
                         [*INBOX_HEADERS, REVISION_HEADER])
        self.assertEqual(sheets["События"]["data"][0]["rowData"][0]["values"][8]["userEnteredValue"],
                         {"stringValue": "ID входящего"})
        self.assertGreaterEqual(sheets["Манифест"]["properties"]["gridProperties"]["columnCount"], 4)
        self.assertTrue(sheets["Экспорт Faces"]["properties"]["hidden"])
        self.assertEqual(sheets["Экспорт Faces"]["data"][0]["rowData"][0],
                         workbook("Витрина", face=True)["sheets"][0]["data"][0]["rowData"][0])
        actions = sheets["Действия"]["data"][0]["rowData"]
        labels = {item["values"][0].get("userEnteredValue", {}).get("stringValue") for item in actions}
        self.assertTrue(set(FINANCE_ACTIONS.values()) <= labels)

    def test_setup_reuses_blank_tab_and_preserves_formula_types(self):
        base = workbook("БАЗА", default_sheet_id=2)
        self.assertEqual(base["sheets"][0]["properties"]["sheetId"], 2)
        self.assertEqual(len({sheet["properties"]["sheetId"] for sheet in base["sheets"]}), 6)
        requests = setup_requests(base, existing_default=True)["requests"]
        self.assertEqual(requests[1]["updateSheetProperties"]["properties"]["title"], "Входящие")
        self.assertEqual(sum("addSheet" in request for request in requests), 5)
        self.assertTrue(all("addSheet" in request for request in requests[2:7]))
        formula = requests[-1]["updateCells"]["rows"][0]["values"][0]["userEnteredValue"]
        self.assertTrue(formula["formulaValue"].startswith("=ARRAYFORMULA("))

    def test_group_formula_migration_updates_only_the_two_known_cells(self):
        sheets = []
        fixture = {}
        for sheet_id, (title, (row, column, _)) in enumerate(FORMULAS.items(), 1):
            formula = f"=SUM({sheet_id})"
            fixture[title] = (row, column, hashlib.sha256(formula.encode()).hexdigest())
            sheets.append({"properties": {"title": title, "sheetId": sheet_id},
                           "data": [{"startRow": row, "startColumn": column,
                                     "rowData": [{"values": [{"userEnteredValue": {"formulaValue": formula}}]}]}]})
        snapshot = {"sheets": sheets}
        with patch.dict(FORMULAS, fixture):
            updates = group_revision_migration(snapshot)["requests"]
            self.assertEqual(len(updates), 2)
            for sheet, update in zip(sheets, updates):
                request = update["updateCells"]
                grid = sheet["data"][0]
                self.assertEqual(request["start"], {"sheetId": sheet["properties"]["sheetId"],
                                                      "rowIndex": grid["startRow"], "columnIndex": grid["startColumn"]})
                self.assertEqual(request["fields"], "userEnteredValue")
                grid["rowData"] = request["rows"]
            self.assertEqual(group_revision_migration(snapshot), {"requests": []})
            sheets[1]["data"][0]["rowData"][0]["values"][0]["userEnteredValue"] = {"formulaValue": "=A9"}
            with self.assertRaisesRegex(ValueError, "unrecognized formula"):
                group_revision_migration(snapshot)
