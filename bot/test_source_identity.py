# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from .ledger import current_events
from .main import Bot
from .providers import ProviderError
from .test_intake_guards import MediaGoogle
from .test_tracker import NOW


class SourceIdentityTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.sheets = MediaGoogle()
        self.telegram = Mock()

    def worker(self, directory, bot_id, mode=None):
        directory = self.root / directory
        directory.mkdir(exist_ok=True)
        worker = Bot(self.telegram, self.sheets, None, directory, 7)
        self.addCleanup(worker.db.close)
        worker.bind_telegram_sources(bot_id, mode)
        return worker

    @staticmethod
    def submit(worker, message_id, text, *, reply_to=None):
        message = {"chat": {"type": "private", "id": 7}, "from": {"id": 7}, "date": int(NOW.timestamp()),
                   "message_id": message_id, "text": text}
        if reply_to is not None:
            message["reply_to_message"] = {"from": {"id": 7}, "message_id": reply_to}
        worker.dispatch(message_id, message, NOW)

    def test_scoped_replay_and_correction_never_resolve_another_bots_matching_id(self):
        legacy = self.worker("rx", 111, "legacy")
        katrin = self.worker("katrin", 222, "bot")
        self.submit(legacy, 14, "/record Завтрак | Гранола | 80 г")
        self.submit(katrin, 14, "/record Завтрак | Гранола | 55 г")
        self.assertEqual(len(self.sheets.events), 2)
        restarted = self.worker("katrin", 222)
        self.submit(restarted, 14, "/record Завтрак | Гранола | 55 г")
        first = legacy.source_id(7, 14)
        second = katrin.source_id(7, 14)
        self.assertNotEqual(first, second)
        self.assertEqual([row[0] for row in self.sheets.inbox], [first, second])
        with patch.dict(os.environ, TRACKER_QUANTITY_CORRECTIONS="1"):
            self.submit(restarted, 15, f"/amount {second}-e1 60 г", reply_to=14)
        self.assertEqual([(row[11], row[4]) for row in current_events(self.sheets.events)],
                         [(first + "-e1", 80), (second + "-e1", 60)])

    def test_old_volume_preserves_cursor_and_refuses_a_second_identity(self):
        old = Bot(self.telegram, self.sheets, None, self.root, 7)
        old.put("offset", 28)
        old.db.close()
        worker = self.worker(".", 111)
        self.assertEqual(worker.source_id(7, 5), "tg-7-5")
        self.assertEqual(worker.source_id(-7, 5), "tgg-7-5")
        with self.assertRaises(ProviderError):
            self.worker(".", 222)
        self.assertEqual(worker.get("offset"), 28)
        with self.assertRaises(ProviderError):
            self.worker(".", 111, "bot")

    def test_fresh_workers_partition_group_personal_and_numeric_pairs(self):
        first = self.worker("k", 12)
        second = self.worker("s", 123)
        origins = {first.source_id(34, 1), second.source_id(4, 1), first.source_id(-34, 1),
                   second.source_id(-4, 1), "tg-34-1", "tgg-34-1"}
        self.assertEqual(len(origins), 6)

    def test_originals_and_legacy_archive_are_limited_to_the_sending_profile(self):
        worker = self.worker("k", 222)
        worker.original_archive = self.root / "archive"
        directory = worker.original_archive / "7"
        directory.mkdir(parents=True)
        (directory / "tg-7-14.ogg").write_bytes(b"old")
        (directory / "tg-8-14.ogg").write_bytes(b"foreign")
        (worker.original_archive / "8").mkdir()
        (worker.original_archive / "8/tgg-90-1.ogg").write_bytes(b"group-foreign")
        own_name = worker.source_id(7, 14) + ".ogg"
        (worker.directory / own_name).write_bytes(b"new")
        sent = []
        self.telegram.api.side_effect = lambda method, body, *, files: sent.append(files["document"][1].read())
        message = {"chat": {"id": 7}, "reply_to_message": {"from": {"id": 7}, "message_id": 14,
                                                            "voice": {"file_id": "sample"}}}
        worker.originals(message, "/originals")
        listing = self.telegram.message.call_args.args[1]
        self.assertIn("tg-7-14.ogg", listing)
        self.assertIn(own_name, listing)
        self.assertNotIn("tg-8-14.ogg", listing)
        worker.originals(message, "/original")
        for ref in ("tg-7-14.ogg", "tg-8-14.ogg", "tgg-90-1.ogg", "../8/tgg-90-1.ogg"):
            worker.originals(message, "/original " + ref)
        self.assertEqual(sent, [b"new", b"old"])

    def test_edited_group_revisions_keep_last_version_and_remove_superseded_facts(self):
        def row(source, event, action, quantity):
            return ["", "", "", action, quantity, "", "", "", source, "", "", event]
        a = "tgg-34-8"
        b = self.worker("k", 222).source_id(-34, 8)
        rows = [row(a, a+"-e1", "Яблоко", 4), row(b, b+"-e1", "Яблоко", 3),
                row(b, b+"-e2", "Яблоко", 1), row(b+"-r3", b+"-e2", "", ""),
                row(b+"-r3", b+"-e1", "Яблоко", 2), row(b+"-r2", b+"-e2", "Яблоко", 9)]
        self.assertEqual(current_events(rows), [rows[0], rows[4]])
