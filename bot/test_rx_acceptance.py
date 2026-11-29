# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from .main import Bot
from .providers import ProviderError
from .rx_acceptance import Acceptance, CATALOG, CATALOG_ITEMS, START, STOP


class Telegram:
    def __init__(self):
        self.calls = []

    def api(self, method, body):
        self.calls.append((method, body))
        return {"chat": {"id": body.get("chat_id")}, "message_id": 100 + len(self.calls)}


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name)
        self.telegram = Telegram()
        self.sheets = Mock()
        self.model = Mock()
        self.bot = Bot(self.telegram, self.sheets, self.model, self.data, 42)
        self.addCleanup(self.bot.db.close)
        self.acceptance = self.bot.rx_acceptance = Acceptance(
            self.data / "rx-acceptance.sqlite", 42, self.telegram,
        )

    def incoming(self, update_id, text=None, *, owner=42, chat_type="private", **extra):
        message = {"message_id": update_id + 50, "chat": {"id": owner, "type": chat_type},
                   "from": {"id": owner}, **extra}
        if text is not None:
            message["text"] = text
        return {"update_id": update_id, "message": message}

    def test_control_messages_bypass_sheets_and_model_and_select_catalog(self):
        start = self.incoming(1, START)
        photo = self.incoming(2, photo=[{"file_id": "example"}])
        callback = {"update_id": 3, "callback_query": {
            "id": "test-callback", "data": CATALOG, "from": {"id": 42},
            "message": {"message_id": 101, "chat": {"id": 42, "type": "private"}},
        }}
        self.bot.receive([start, photo, callback])
        for update in [start, start, photo, callback]:
            self.bot.process_update(update)
        self.assertEqual([m for m, _ in self.telegram.calls], [
            "sendMessage", "sendMessage", "answerCallbackQuery", "sendMessage",
        ])
        self.assertEqual(self.telegram.calls[-1][1]["text"].splitlines(), list(CATALOG_ITEMS))
        self.assertEqual(self.sheets.mock_calls, [])
        self.assertEqual(self.model.mock_calls, [])
        self.assertFalse(self.acceptance.process(self.incoming(4, START, owner=77)))
        self.assertFalse(self.acceptance.process(self.incoming(5, START, chat_type="group")))
        self.assertTrue(self.acceptance.process(self.incoming(6, STOP)))
        self.assertFalse(self.acceptance.process(self.incoming(7, "Normal tracking")))

    def test_independent_operator_has_durable_no_duplicate_and_unknown_stop(self):
        self.acceptance.process(self.incoming(1, START))
        send = Mock(return_value={"chat": {"id": 42}, "message_id": 234})
        operation = "rx_" + "a" * 32
        receipt = self.acceptance.deliver(operation, "digest", "text", 1, send)
        self.assertEqual(receipt["telegram_message_ids"], [234])
        self.assertEqual(self.acceptance.deliver(operation, "digest", "text", 1, send), receipt)
        send.assert_called_once()
        self.assertEqual(self.acceptance.deliver(operation, "changed", "text", 1, send),
                         {"error": "rx_operation_conflict"})
        failed = Mock(side_effect=ProviderError("Telegram", "connection"))
        attempt = "rx_" + "b" * 32
        self.assertEqual(self.acceptance.deliver(attempt, "b", "text", 1, failed)["state"], "unknown")
        self.assertEqual(self.acceptance.deliver(attempt, "b", "text", 1, failed)["state"], "unknown")
        self.assertEqual(self.acceptance.deliver("rx_" + "c" * 32, "c", "text", 1, send),
                         {"error": "rx_delivery_reconciliation_required"})
        failed.assert_called_once()
