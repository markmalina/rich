# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import unittest
from unittest.mock import Mock, patch

from .diary_query import read_diary_evidence, UNSUPPORTED
from .ledger import Clarification
from .providers import ProviderError, ScriptSheets, Sheets


def event(day, clock, source, key, action):
    return [day, clock, action, action, 1, "шт.", "", "", source, "", "", key]


class DiaryEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.book = Mock(spec=Sheets)

    def test_selects_arbitrary_period_after_revisions_and_distinguishes_message_time(self):
        self.book.read.return_value = [
            event("12.03.2023", "04:10", "tg-7-8", "tg-7-8-e1", "Подъём"),
            event("13.03.2023", .25, "tg-7-10", "tg-7-8-e1", "Подъём"),
            event("13.03.2023", "08:10", "tg-7-11", "tg-7-11-e1", "Будильник"),
            event("нет", "08:10", "tg-7-12", "tg-7-12-e1", "Разное"),
        ]
        self.book.owner_diary_rows.return_value = ("Входящие", [
            ["tg-7-8", "|tg-7-8-e1|"], ["tg-7-10"], ["tg-7-11"],
        ])
        evidence = read_diary_evidence(self.book, sources=["events"], start_date="2023-03-13", end_date="2023-03-13")
        section = evidence["sources"]["events"]
        self.assertEqual(section["matching_rows"], 2)
        self.assertEqual([r["ref"] for r in section["records"]], ["События!3", "События!4"])
        first, second = [r["values"] for r in section["records"]]
        self.assertEqual(first[1], "06:00:00")
        self.assertIn("время события неизвестно", first[-1])
        self.assertEqual(second[-1], "Время события")
        self.assertFalse(evidence["complete"])  # an undated row could fall in the requested period

    def test_corrected_event_cannot_reappear_on_old_date(self):
        self.book.read.return_value = [
            event("12.03.2023", "04:10", "tg-7-8", "tg-7-8-e1", "Подъём"),
            event("13.03.2023", "06:10", "tg-7-10", "tg-7-8-e1", "Подъём"),
        ]
        self.book.owner_diary_rows.return_value = ("Входящие", [["tg-7-8"]])
        evidence = read_diary_evidence(self.book, sources=["events"], end_date="2023-03-12")
        self.assertEqual(evidence["sources"]["events"]["records"], [])
        self.assertTrue(evidence["complete"])

    def test_skips_current_question_and_preserves_input_receipt_timezone(self):
        self.book.owner_diary_rows.return_value = ("Входящие", [
            ["self", "2026-03-12T23:10:00+00:00", "Telegram", "Когда я встал?"],
            ["other", "2026-03-12T23:00:00+00:00", "Telegram", "", "Завтра хочу встать в шесть"],
        ])
        evidence = read_diary_evidence(self.book, sources=["inbox"], start_date="2026-03-13",
                                       end_date="2026-03-13", exclude_origin="self")
        self.assertEqual([r["ref"] for r in evidence["sources"]["inbox"]["records"]], ["Входящие!3"])
        self.assertEqual(evidence["sources"]["inbox"]["records"][0]["values"][1], "2026-03-13T02:00:00+03:00")

    def test_unknown_sources_and_bad_period_cannot_issue_reads(self):
        for args in ({"sources": ["'Другая база'!A:Z"]},
                     {"sources": ["manifest"], "start_date": "2026-03-02", "end_date": "2026-03-01"}):
            with self.assertRaises(Clarification):
                read_diary_evidence(self.book, **args)
        self.assertEqual(read_diary_evidence(self.book, sources=[])["sources"], {})
        self.assertEqual(self.book.mock_calls, [])

    def test_rank_and_coverage_when_more_data_than_context(self):
        self.book.owner_diary_rows.return_value = ("Действия", [["ранняя редкая практика", "прочее"]] + [
            ["замер" + "x" * 1000, "замеры"] for _ in range(250)
        ])
        evidence = read_diary_evidence(self.book, sources=["actions"], focus_terms=["редкая"])
        data = evidence["sources"]["actions"]
        self.assertFalse(evidence["complete"])
        self.assertEqual(data["matching_rows"], 251)
        self.assertLess(len(data["records"]), 251)
        self.assertEqual(data["records"][0]["ref"], "Действия!2")

    def test_unavailable_source_is_not_presented_as_empty_verified_data(self):
        self.book.owner_diary_rows.side_effect = ProviderError("Google", "connection")
        data = read_diary_evidence(self.book, sources=["inbox", "manifest"])
        self.assertFalse(data["complete"])
        self.assertTrue(all(not s["complete"] and "matching_rows" not in s for s in data["sources"].values()))
        self.book.read.assert_not_called()

    def test_access_denial_stops_other_sources_including_after_time_provenance(self):
        for status in (401, 403, "operation rejected (access denied)"):
            for first in ("inbox", "events"):
                with self.subTest(status=status, first=first):
                    book = Mock(spec=Sheets)
                    book.read.return_value = [event("12.03.2023", "04:10", "tg-7-8", "tg-7-8-e1", "Подъём")]
                    book.owner_diary_rows.side_effect = ProviderError("Sheets", status)
                    with self.assertRaises(ProviderError):
                        read_diary_evidence(book, sources=[first, "manifest"])
                    self.assertEqual(book.owner_diary_rows.call_count, 1)

    def test_full_manifest_reads_all_points_including_freeform_first_rows_and_row_after_50(self):
        self.book.owner_diary_rows.return_value = ("Манифест", [["Плавать ежедневно"]])
        old = read_diary_evidence(self.book, sources=["manifest"])["sources"]["manifest"]
        self.assertEqual(old["records"][0], {"ref": "Манифест!1", "values": ["Плавать ежедневно"]})
        sheet = [[], [], [], [], ["Версия схемы", "v1"], ["user rules"], ["Пункт"]] + [[]]*55 + [["Ещё пункт"]]
        self.book.owner_diary_rows.return_value = ("Правило", sheet)
        new = read_diary_evidence(self.book, sources=["manifest"])["sources"]["manifest"]
        self.assertEqual([r["ref"] for r in new["records"]], ["Правило!7", "Правило!63"])
        self.assertTrue(new["complete"])

    def test_legacy_bridge_can_use_personal_rules_but_warns_about_bounded_coverage(self):
        bridge = Mock(spec=ScriptSheets)
        legacy = ProviderError("Apps Script", UNSUPPORTED)
        bridge.owner_diary_rows.side_effect = legacy
        bridge.call.side_effect = legacy
        bridge.read.return_value = [["Подъём до шести"]]
        data = read_diary_evidence(bridge, sources=["manifest"])
        self.assertFalse(data["complete"])
        self.assertEqual(data["sources"]["manifest"]["records"], [{"ref": "Правило!7", "values": ["Подъём до шести"]}])

    def test_direct_reader_projects_fields_without_file_urls_and_aligns_sparse_values(self):
        sheet = Sheets("private-test", session=Mock())
        with patch("bot.providers.request") as request:
            request.return_value.json.return_value = {"valueRanges": [
                {"values": [["one", 4, "Telegram", "fact"], ["two"]]}, {"values": [[], ["voice"]]},
            ]}
            self.assertEqual(sheet.owner_diary_rows("inbox"), ("Входящие", [
                ["one", 4, "Telegram", "fact"], ["two", "", "", "", "voice"],
            ]))
            self.assertEqual(request.call_args.kwargs["params"]["ranges"], ["'Входящие'!A2:D", "'Входящие'!F2:F"])
            self.assertIn("/private-test/", request.call_args.args[3])
