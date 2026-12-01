# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from contextlib import nullcontext
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .main import Bot, retryable
from .personal_intake import PersonalIntake
from .providers import ProviderError, TelegramAccessRevoked, TelegramFloodWait, TelegramPollConflict


def update(number, *, owner=7, date=101, text="fixture", kind="private"):
    return {"update_id": number, "message": {"chat": {"id": owner, "type": kind}, "from": {"id": owner},
                                            "message_id": number, "date": date, "text": text}}


class PersonalIntakeTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.session = SimpleNamespace(max_redirects=12)
        self.enterContext(patch.dict(sys.modules, requests=SimpleNamespace(Session=lambda: nullcontext(self.session))))
        self.telegram = Mock()
        self.bot = Bot(self.telegram, None, None, self.directory, 7, live_progress=Mock())
        self.addCleanup(self.bot.db.close)

    def test_second_message_is_acknowledged_while_first_is_still_being_handled(self):
        handling, second_ack, both_done = Event(), Event(), Event()
        processed, acked, offsets = [], [], []
        main_thread = get_ident()

        def poll(method, body, *, session):
            self.assertEqual(method, "getUpdates")
            self.assertIs(session, self.session)
            self.assertNotEqual(get_ident(), main_thread)
            offsets.append(body["offset"])
            if len(offsets) == 1:
                return [update(8, owner=9), update(9, date=99), update(10)]
            if len(offsets) == 2:
                self.assertTrue(handling.wait(2))
                return [update(11, kind="supergroup"), update(12, text="another"), update(13)]
            self.assertTrue(both_done.wait(2))
            raise KeyboardInterrupt

        def ack(update_id, *_args, **_kwargs):
            acked.append(update_id)
            if update_id == 13:
                self.assertFalse(both_done.is_set())
                second_ack.set()

        def process(item):
            self.assertEqual(get_ident(), main_thread)
            processed.append(item["update_id"])
            if len(processed) == 1:
                handling.set()
                self.assertTrue(second_ack.wait(2), "second private acknowledgment waited for the first model call")
            else:
                both_done.set()

        self.telegram.api.side_effect = poll
        self.bot.live_progress.ack.side_effect = ack
        with patch.object(self.bot, "process_update", side_effect=process), self.assertRaises(KeyboardInterrupt):
            self.bot.run(personal_since=100, personal_test_text="fixture")
        self.assertEqual(offsets, [0, 11, 14])
        self.assertEqual(acked, [10, 13])
        self.assertEqual(processed, [10, 13])
        self.assertEqual(self.bot.db.execute("SELECT id FROM personal_intake").fetchall(), [])
        self.assertEqual(self.bot.db.execute("SELECT id FROM receipts").fetchall(), [])
        self.assertEqual(self.bot.get("offset"), 14)
        self.assertEqual(self.bot.get("personal_intake_offset"), 14)

    def test_shared_poller_acknowledges_whole_eligible_batch_before_first_handler(self):
        items = [update(5), update(6, kind="supergroup"), update(7, owner=99), update(8)]
        self.telegram.api.side_effect = [items, KeyboardInterrupt()]
        callbacks = []
        self.bot.live_progress.ack.side_effect = lambda n, *_a, **_kw: callbacks.append(("ack", n))
        with patch.object(self.bot, "process_update", side_effect=lambda u: callbacks.append(("run", u["update_id"]))):
            with self.assertRaises(KeyboardInterrupt):
                self.bot.run()
        self.assertEqual(callbacks, [("ack", 5), ("ack", 8), ("run", 5), ("run", 6), ("run", 7), ("run", 8)])

    def test_crash_after_persistence_replays_an_owner_update_before_acknowledged_cursor(self):
        self.telegram.api.return_value = [update(11, owner=99), update(12)]
        self.bot.live_progress.ack.side_effect = RuntimeError("interrupted before status")
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.bot.run(personal_since=100)
        self.assertEqual(self.bot.get("personal_intake_offset"), 13)
        self.assertEqual(self.bot.get("offset"), 12)
        expected = [(12,)]
        self.assertEqual(self.bot.db.execute("SELECT id FROM personal_intake").fetchall(), expected)
        self.assertEqual(self.bot.db.execute("SELECT id FROM receipts").fetchall(), expected)
        processed = Event()

        def after_restart(method, body, *, session):
            self.assertEqual(body["offset"], 13)
            self.assertTrue(processed.wait(2))
            raise KeyboardInterrupt

        self.telegram.api.side_effect = after_restart
        restarted = Bot(self.telegram, None, None, self.directory, 7, live_progress=Mock())
        self.addCleanup(restarted.db.close)
        with patch.object(restarted, "process_update", side_effect=lambda _: processed.set()) as process:
            with self.assertRaises(KeyboardInterrupt):
                restarted.run(personal_since=100)
        process.assert_called_once_with(update(12))
        restarted.live_progress.ack.assert_called_once_with(12, 7, None, source_id=12)
        self.assertEqual(restarted.get("offset"), 13)

    def test_revocation_and_conflict_stop_at_first_refusal(self):
        for error in [TelegramAccessRevoked(), TelegramPollConflict()]:
            with self.subTest(error=error):
                self.telegram.api.reset_mock()
                self.telegram.api.side_effect = error
                with self.assertRaises(type(error)):
                    self.bot.run(personal_since=100)
                self.assertEqual(self.telegram.api.call_count, 1)
                self.bot.live_progress.ack.assert_not_called()

    def test_poll_retry_after_and_second_refusal(self):
        self.telegram.api.side_effect = [TelegramFloodWait(37), ProviderError("Telegram", 503)]
        intake = PersonalIntake(self.bot, 100, None, retryable)
        with (patch("bot.personal_intake.PersonalIntake", return_value=intake),
              patch.object(intake.stopping, "wait", return_value=False) as wait,
              patch("bot.main.time.sleep") as worker_sleep):
            with self.assertRaises(ProviderError) as failed:
                self.bot.run(personal_since=100)
        self.assertEqual(failed.exception.status, 503)
        self.assertEqual(self.telegram.api.call_count, 2)
        wait.assert_called_once_with(37)
        worker_sleep.assert_not_called()
