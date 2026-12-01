# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from copy import deepcopy
import unittest

from bot.rich_rules import REVISION_HEADER
from .bootstrap import cell
from .rules_migration import LEGACY_REPO, LEGACY_RULES, rule_rows, rules_migration


def legacy_snapshot(width=9, revision_rows=()):
    rules = {
        "properties": {"title": "Правило", "sheetId": 15},
        "data": [{"startRow": 2, "rowData": [
            {"values": [cell("Общие правила"), {**cell("Tracker"), "hyperlink": LEGACY_RULES}]},
            {"values": [cell("Репозиторий"), {**cell("Tracker"), "hyperlink": LEGACY_REPO}]},
        ]}],
    }
    inbox = {
        "properties": {"title": "Входящие", "sheetId": 20, "gridProperties": {"columnCount": width}},
    }
    if width > 8:
        inbox["data"] = [{
            "startColumn": 8,
            "rowData": [{"values": [cell(value)]} for value in revision_rows],
        }]
    return {"sheets": [inbox, rules]}


class LegacyRulesMigrationTest(unittest.TestCase):
    def test_existing_blank_revision_column_changes_only_the_two_target_ranges(self):
        snapshot = legacy_snapshot()
        original = deepcopy(snapshot)

        updates = rules_migration(snapshot)["requests"]

        self.assertEqual(snapshot, original)
        self.assertEqual(len(updates), 2)
        rule_update, header_update = (item["updateCells"] for item in updates)
        self.assertEqual(rule_update["start"], {"sheetId": 15, "rowIndex": 2, "columnIndex": 0})
        self.assertEqual(rule_update["rows"], [{"values": [cell(value) for value in row]} for row in rule_rows()])
        self.assertIn("textFormatRuns", rule_update["fields"])
        self.assertEqual(header_update["start"], {"sheetId": 20, "rowIndex": 0, "columnIndex": 8})
        self.assertEqual(header_update["rows"], [{"values": [cell(REVISION_HEADER)]}])
        self.assertEqual(header_update["fields"], "userEnteredValue")

    def test_missing_column_is_appended_and_the_migration_can_run_twice(self):
        snapshot = legacy_snapshot(width=8)

        rule, dimension, header = rules_migration(snapshot)["requests"]

        self.assertEqual(dimension, {"appendDimension": {"sheetId": 20, "dimension": "COLUMNS", "length": 1}})
        inbox, rules = snapshot["sheets"]
        inbox["properties"]["gridProperties"]["columnCount"] += 1
        inbox["data"] = [{"startColumn": 8, "rowData": header["updateCells"]["rows"]}]
        rules["data"][0]["rowData"] = rule["updateCells"]["rows"]
        self.assertEqual(rules_migration(snapshot), {"requests": []})

    def test_existing_revision_values_are_preserved(self):
        snapshot = legacy_snapshot(revision_rows=[REVISION_HEADER, "0" * 40])
        original_inbox = deepcopy(snapshot["sheets"][0])
        updates = rules_migration(snapshot)["requests"]

        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["updateCells"]["start"]["sheetId"], 15)
        self.assertEqual(snapshot["sheets"][0], original_inbox)

    def test_unrecognized_rules_or_occupied_column_block_the_change(self):
        snapshot = legacy_snapshot()
        snapshot["sheets"][1]["data"][0]["rowData"][0]["values"][1] = cell("Локальная инструкция")
        with self.assertRaisesRegex(ValueError, "unknown rule layout"):
            rules_migration(snapshot)
        for occupied in (["Комментарий"], [None, "личная запись"]):
            with self.subTest(occupied=occupied), self.assertRaisesRegex(ValueError, "revision column is occupied"):
                rules_migration(legacy_snapshot(revision_rows=occupied))
