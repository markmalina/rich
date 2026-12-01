# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from contextlib import closing, nullcontext
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from .live_progress import FINISHED, LiveProgress
from .providers import ProviderError


class ProgressReceiptTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "bot.sqlite"
        self.telegram = Mock()
        self.session = Mock()
        self.progress = self.client()
        self.edits = []
        self.after_send = None
        self.failures = []
        self.sends = 0
        self.telegram.api.side_effect = self.api

    def client(self):
        return LiveProgress(self.path, self.telegram, session_factory=lambda: nullcontext(self.session), interval=0.01)

    def api(self, method, body, **kwargs):
        if method == "sendMessage":
            self.sends += 1
            if self.after_send:
                self.after_send()
            message = 90 + self.sends
        else:
            self.assertEqual(method, "editMessageText")
            message = body["message_id"]
            self.edits.append((message, body["text"]))
            if self.failures:
                error = self.failures.pop(0)
                if isinstance(error, Exception):
                    raise error
                return error
        return {"chat": {"id": body["chat_id"]}, "message_id": message, "text": body["text"]}

    def test_existing_receipt_starts_edits_during_concurrent_sqlite_write(self):
        self.assertEqual(self.progress.ack(20, 7), 91)
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with self.progress.open(20, 7) as card:
                self.assertEqual(card.message_id, 91)
                writer.rollback()
                card.stage("Проверяю")
                card.finish()
        self.assertEqual(self.sends, 1)
        self.assertEqual(self.edits[-1], (91, FINISHED))

    def test_confirmed_telegram_receipt_survives_temporary_storage_contention(self):
        with closing(sqlite3.connect(self.path)) as writer:
            self.after_send = lambda: writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.progress.ack(20, 7), 91)
            self.assertEqual(self.progress.waiting_card(20, 7).message_id, 91)
            writer.rollback()
        self.after_send = None
        self.assertEqual(self.progress.ack(20, 7), 91)
        self.assertEqual(self.client().ack(20, 7), 91)
        self.assertEqual(self.sends, 1)

    def test_timeout_retry_is_idempotent_and_recovers_only_after_verified_route(self):
        self.progress.ack(20, 7)
        self.progress.ack(21, 7)
        with patch("bot.live_progress.time.monotonic", return_value=1000) as clock:
            first = self.progress.waiting_card(20, 7)
            second = self.progress.waiting_card(21, 7)
            self.failures = [ProviderError("Telegram", "connection", transport="ReadTimeout"),
                             ProviderError("Telegram", 503)]
            first.refresh_waiting(self.session)
            first.stage("Проверяю")
            clock.return_value += 2
            first.refresh_waiting(self.session)
            self.assertEqual(self.edits[0], self.edits[1])
            clock.return_value += 2
            first.refresh_waiting(self.session)
            self.assertEqual(len(self.edits), 2)
            second.refresh_waiting(self.session)
            clock.return_value += 2
            with self.assertLogs(level="INFO") as logs:
                first.refresh_waiting(self.session)
            self.assertIn("Проверяю", self.edits[-1][1])
            self.assertTrue(any("edit confirmed" in line for line in logs.output))
            self.assertFalse(any("Проверяю" in line for line in logs.output))

    def test_wrong_edit_receipt_does_not_confirm_update_or_emit_success(self):
        self.progress.ack(20, 7)
        card = self.progress.waiting_card(20, 7)
        self.failures = [{"chat": {"id": 8}, "message_id": 91, "text": "PRIVATE"}]
        with self.assertLogs(level="INFO") as logs:
            card.refresh_waiting(self.session)
        self.assertTrue(any("unconfirmed edit receipt" in line for line in logs.output))
        self.assertFalse(any("edit confirmed" in line or "PRIVATE" in line for line in logs.output))
