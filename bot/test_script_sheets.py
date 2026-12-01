# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import sqlite3
import unittest
from unittest.mock import Mock, patch

from .inbox_write import InboxPending, InboxWrites
from .providers import ProviderError, ScriptSheets


class ScriptSheetsTest(unittest.TestCase):
    def setUp(self):
        self.url = "https://script.google.com/macros/s/test-deployment/exec"
        self.token = "a" * 64
        self.sheets = ScriptSheets(Mock(), self.url, self.token, "test-sheet")

    @patch("bot.providers.request")
    def test_reads_from_the_supported_google_redirect_without_resending_secret(self, request):
        redirect = "https://script.googleusercontent.com/macros/echo?user_content_key=test"
        request.side_effect = [
            Mock(status_code=302, headers={"Location": redirect}),
            Mock(status_code=200, json=Mock(return_value={"values": [["test"]]})),
        ]
        self.assertEqual(self.sheets.read("'Входящие'!A1:H1"), [["test"]])
        first, second = request.call_args_list
        self.assertEqual(first.args[2:], ("POST", self.url))
        self.assertEqual(first.kwargs["json"]["token"], self.token)
        self.assertEqual(first.kwargs["json"]["spreadsheet_id"], "test-sheet")
        self.assertEqual(second.args[2:], ("GET", redirect))
        self.assertEqual(second.kwargs, {"timeout": 30, "allow_redirects": False})

    @patch("bot.providers.request")
    def test_rejects_an_unrelated_redirect(self, request):
        request.return_value = Mock(status_code=302, headers={"Location": "https://other.example/macros/echo"})
        with self.assertRaisesRegex(ProviderError, "unexpected redirect"):
            self.sheets.read("'Входящие'!A1:H1")
        request.assert_called_once()

    @patch("bot.providers.request")
    def test_does_not_treat_a_failed_write_as_success(self, request):
        request.return_value = Mock(status_code=200, json=Mock(return_value={"error": "denied"}))
        with self.assertRaisesRegex(ProviderError, "operation rejected"):
            self.sheets.append("'События'!A:O", [[]])

    @patch("bot.providers.request")
    def test_reports_the_redirect_failure_phase_without_its_url(self, request):
        redirect = "https://script.googleusercontent.com/macros/echo?user_content_key=test"
        request.side_effect = [Mock(status_code=302, headers={"Location": redirect}),
                               ProviderError("Apps Script", "connection", transport="ReadTimeout")]
        with self.assertRaises(ProviderError) as failure:
            self.sheets.read("'Входящие'!A1:H1")
        self.assertEqual(failure.exception.status, "connection")
        self.assertEqual(str(failure.exception), "Apps Script: read/redirect: ReadTimeout")

    def test_deferred_claim_reuses_atomic_capture_after_lost_response(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        writes = InboxWrites(db)
        row = ["tg-7-8", 46700, "Telegram", "fixture", "", "", "", ""]
        with db:
            db.execute("INSERT INTO inbox_claims VALUES (?,?)", (row[0], self.sheets.spreadsheet_id))
        with patch.object(self.sheets, "call", side_effect=[ProviderError("Apps Script", "connection"), {"row": 9}]) as call:
            with self.assertRaises(InboxPending):
                writes.capture(self.sheets, row)
            self.assertEqual(writes.capture(self.sheets, row), 9)
        self.assertEqual(call.call_args_list[0], call.call_args_list[1])
        self.assertEqual(call.call_args.args, ("capture_inbox", "'Входящие'!A:H", [row]))
        self.assertIsNone(db.execute("SELECT origin FROM inbox_claims").fetchone())

    def test_old_bridge_cannot_duplicate_an_uncertain_inbox_write(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        writes = InboxWrites(db)
        row = ["tg-7-8", 46700, "Telegram", "fixture", "", "", "", ""]
        with db:
            db.execute("INSERT INTO inbox_claims VALUES (?,?)", (row[0], self.sheets.spreadsheet_id))
        unsupported = ProviderError("Apps Script", "operation rejected (unsupported operation)")
        with patch.object(self.sheets, "call", side_effect=[unsupported, {"values": []}]) as call:
            with self.assertRaises(InboxPending):
                writes.capture(self.sheets, row)
        self.assertEqual([invocation.args[0] for invocation in call.call_args_list], ["capture_inbox", "read"])
