# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Condition
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .live_progress import FINISHED, LiveProgress
from .main import Bot
from .providers import Telegram, TelegramAccessRevoked


class ProgressTransportTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(sys.modules, requests=SimpleNamespace(RequestException=OSError)))
        self.http = Mock()
        self.http.request.side_effect = self.request
        self.calls = []
        self.delivered = {}
        self.errors = defaultdict(deque)
        self.changed = Condition()
        self.telegram = Telegram(self.http, "fixture-token", state_dir=self.directory)

    def progress(self, interval=0.02):
        return LiveProgress(self.directory / "bot.sqlite", self.telegram,
                            session_factory=lambda: nullcontext(self.http), interval=interval)

    def request(self, method, url, *, json, **options):
        name = url.rsplit("/", 1)[-1]
        with self.changed:
            self.calls.append((name, dict(json), monotonic()))
            self.changed.notify_all()
            failure = self.errors[name].popleft() if self.errors[name] else None
            if type(failure) is int:
                payload = {"ok": False, "error_code": failure, "parameters": {"retry_after": 1}}
                return Mock(ok=False, status_code=failure, json=Mock(return_value=payload))
            if name == "sendMessage":
                message_id = 100 + len(self.delivered)
            elif name == "editMessageText":
                message_id = json["message_id"]
                self.assertIn(message_id, self.delivered)
                self.assertEqual(self.delivered[message_id]["chat"]["id"], json["chat_id"])
            else:
                raise AssertionError(name)
            receipt = {"message_id": message_id, "chat": {"id": json["chat_id"]}, "text": json["text"]}
            self.delivered[message_id] = receipt
            if failure == "lost_ack":
                raise OSError("fixture: response lost after server accepted the message")
            return Mock(ok=True, status_code=200, json=Mock(return_value={"ok": True, "result": receipt}))

    def hits(self, method):
        with self.changed:
            return [entry for entry in self.calls if entry[0] == method]

    def wait_for_hits(self, method, minimum, timeout=1):
        with self.changed:
            return self.changed.wait_for(lambda: len(self.hits(method)) >= minimum, timeout)

    def test_lost_ack_survives_restart_without_sending_a_second_card(self):
        self.errors["sendMessage"].append("lost_ack")
        self.progress().ack(41, 7)
        with self.progress().open(41, 7) as card:
            card.stage("Проверяю черновик")
            card.finish()
        self.assertEqual(len(self.hits("sendMessage")), 1)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.hits("editMessageText"), [])

    def test_existing_media_acknowledgement_has_no_editable_id_and_still_allows_final_reply(self):
        self.telegram.message(7, "Вложение получено.")
        with closing(sqlite3.connect(self.directory / "bot.sqlite")) as db, db:
            db.execute("CREATE TABLE intake_acknowledgements (update_id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO intake_acknowledgements VALUES (41)")
        self.progress().ack(41, 7)
        with self.progress().open(41, 7) as card:
            card.stage("Разбираю изображение")
            card.finish()
            self.telegram.message(7, "Готовый ответ")
        self.assertEqual([body["text"] for _, body, _ in self.hits("sendMessage")],
                         ["Вложение получено.", "Готовый ответ"])
        self.assertEqual(self.hits("editMessageText"), [])
        self.assertIsNone(self.progress().pending(7, 41))
        self.assertIsNotNone(self.progress().ack(42, 7))

    def test_reopened_confirmed_card_keeps_original_message_and_topic(self):
        self.progress().ack(41, 7, 9)
        with self.progress().open(41, 7, 9) as card:
            card.stage("Разбираю сообщение")
            card.finish()
        self.assertEqual(len(self.hits("sendMessage")), 1)
        self.assertEqual(self.hits("sendMessage")[0][1]["message_thread_id"], 9)
        edits = self.hits("editMessageText")
        self.assertTrue(edits)
        self.assertTrue(all(call[1]["message_id"] == 100 and call[1]["chat_id"] == 7 for call in edits))

    def test_revocation_holds_the_same_bot_even_with_a_new_client(self):
        self.errors["sendMessage"].append(401)
        with self.assertRaises(TelegramAccessRevoked):
            self.progress().ack(41, 7)
        fresh = Telegram(self.http, "fixture-token", state_dir=self.directory)
        with self.assertRaises(TelegramAccessRevoked):
            fresh.message(7, "Ответ")
        self.assertEqual(len(self.calls), 1)

    def test_ack_revocation_in_intake_reaches_worker_before_handler_runs(self):
        progress = self.progress()
        bot = Bot(self.telegram, None, None, self.directory, 7, live_progress=progress)
        self.addCleanup(bot.db.close)
        update = {"update_id": 41, "message": {"chat": {"type": "private", "id": 7}, "from": {"id": 7},
                                               "message_id": 9, "date": 101, "text": "Сообщение"}}

        def network(method, url, **options):
            if url.endswith("/getUpdates"):
                return Mock(ok=True, status_code=200, json=Mock(return_value={"ok": True, "result": [update]}))
            return self.request(method, url, **options)

        self.errors["sendMessage"].append(401)
        self.http.request.side_effect = network
        http = SimpleNamespace(RequestException=OSError, Session=lambda: nullcontext(self.http))
        with patch.dict(sys.modules, requests=http), patch.object(bot, "process_update") as handle:
            with self.assertRaises(TelegramAccessRevoked):
                bot.run(personal_since=100)
            handle.assert_not_called()
        with self.assertRaises(TelegramAccessRevoked):
            self.telegram.message(7, "Ответ")
        self.assertEqual(len(self.hits("sendMessage")), 1)

    def test_updates_in_a_burst_are_coalesced_and_terminal_text_is_delivered(self):
        progress = self.progress(interval=0.1)
        with progress.open(41, 7) as card:
            for index in range(12):
                card.stage("Черновик", f"Версия {index}")
            card.finish()
        self.assertEqual(len(self.hits("sendMessage")), 1)
        self.assertGreaterEqual(len(self.hits("editMessageText")), 1)
        self.assertLess(len(self.hits("editMessageText")), 12)
        self.assertEqual(FINISHED, self.delivered[100]["text"])

    def test_concurrent_acknowledgements_claim_one_message(self):
        barrier = Barrier(2)
        clients = [self.progress(), self.progress()]

        def accept(client):
            barrier.wait(timeout=2)
            client.ack(41, 7)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(accept, clients))
        self.assertEqual(len(self.hits("sendMessage")), 1)
        self.assertEqual(len(self.delivered), 1)

    def test_create_rate_limit_waits_and_retries_only_after_the_deadline(self):
        self.errors["sendMessage"].append(429)
        with patch("bot.live_progress.time.time", return_value=1000) as clock:
            self.progress().ack(41, 7)
            self.progress().ack(41, 7)
            self.assertEqual(len(self.hits("sendMessage")), 1)
            clock.return_value += 2
            self.progress().ack(41, 7)
            self.progress().ack(41, 7)
        self.assertEqual(len(self.hits("sendMessage")), 2)
        self.assertEqual(len(self.delivered), 1)

    def test_new_request_continues_during_prior_ack_flood_wait_and_gets_a_card_afterwards(self):
        progress = self.progress()
        self.errors["sendMessage"].append(429)
        with patch("bot.live_progress.time.time", return_value=1000) as clock:
            progress.ack(41, 7)
            with progress.open(42, 7, source_id=12) as card:
                card.stage("Проверяю черновик")
                self.assertEqual(len(self.hits("sendMessage")), 1)
                clock.return_value += 2
                self.assertTrue(self.wait_for_hits("editMessageText", 1))
                card.finish()
                self.telegram.message(7, "Готовый ответ")
        sends = self.hits("sendMessage")
        self.assertEqual(len(sends), 3)
        self.assertEqual(sends[1][1]["reply_parameters"]["message_id"], 12)
        self.assertEqual(sends[2][1]["text"], "Готовый ответ")

    def test_second_create_rate_limit_remains_stopped_after_restart(self):
        self.errors["sendMessage"].extend([429, 429])
        with patch("bot.live_progress.time.time", return_value=1000) as clock:
            for _ in range(3):
                self.progress().ack(41, 7)
                clock.return_value += 2
        self.assertEqual(len(self.hits("sendMessage")), 2)
        self.assertFalse(self.delivered)

    def test_second_edit_error_stops_optional_updates_without_duplicating_creation(self):
        self.errors["editMessageText"].extend([503, 503])
        with self.progress().open(41, 7) as card:
            card.stage("Проверяю черновик")
            self.assertTrue(self.wait_for_hits("editMessageText", 2, timeout=3))
            card.stage("Исправленный черновик")
            card.finish()
        self.assertEqual(len(self.hits("sendMessage")), 1)
        self.assertEqual(len(self.hits("editMessageText")), 2)

    def test_edit_flood_wait_does_not_hold_up_final_reply(self):
        progress = self.progress()
        self.errors["editMessageText"].append(429)
        with progress.open(41, 7) as card:
            card.stage("Проверяю черновик")
            self.assertTrue(self.wait_for_hits("editMessageText", 1))
            card.finish()
            self.telegram.message(7, "Готовый ответ")
        self.assertEqual(len(self.hits("editMessageText")), 1)
        final = self.hits("sendMessage")[-1]
        self.assertEqual(final[1]["text"], "Готовый ответ")
        self.assertLess(final[2] - self.hits("editMessageText")[0][2], 1)
