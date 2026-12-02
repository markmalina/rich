# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from contextlib import nullcontext
import datetime as dt
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .ledger import MOSCOW
from .main import Bot, accepts_personal_message, retryable
from .personal_intake import PersonalHealth, PersonalIntake
from .providers import ProviderError, TelegramAccessRevoked, TelegramFloodWait, TelegramPollConflict


def update(number, *, owner=7, date=101, text="fixture", kind="private"):
    return {"update_id": number, "message": {"chat": {"id": owner, "type": kind}, "from": {"id": owner},
                                            "message_id": number, "date": date, "text": text}}


class PersonalIntakeTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.session = SimpleNamespace(max_redirects=12)
        self.enterContext(patch.dict(sys.modules, requests=SimpleNamespace(Session=lambda: nullcontext(self.session), RequestException=OSError)))
        self.telegram = Mock()
        self.bot = Bot(self.telegram, None, None, self.directory, 7, live_progress=Mock())
        self.addCleanup(self.bot.db.close)

    def test_replay_handoff_keeps_source_in_memory_and_survives_restart_as_marker(self):
        import json

        db = self.bot.db
        db.execute("CREATE TABLE personal_intake (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        intake = PersonalIntake(self.bot, 100, None, retryable)
        example = update(10, text="/replay 2026-10-13 06:47 private fixture")
        quoted = update(11, text="обычное рабочее сообщение")
        quoted["message"].update(reply_to_message=example["message"], quote={"text": "private fixture"})
        intake._store(db, [example, quoted])
        saved = db.execute("SELECT payload FROM personal_intake ORDER BY id").fetchall()
        self.assertNotIn("private fixture", repr(saved))
        self.assertTrue(json.loads(saved[0][0])["message"]["replay_interrupted"])
        self.assertEqual(intake.take(db), [example])
        self.assertEqual(intake.take(db), [example], "a retry in the same process needs its original input")
        # Even if the worker dies before acknowledging the update, the restarted process
        # can only ask for a new example. A second model run or diary write is impossible.
        reopened = PersonalIntake(self.bot, 100, None, retryable)
        reopened._restore(db)
        marker = reopened.take(db)[0]
        self.assertTrue(marker["message"]["replay_interrupted"])
        self.assertEqual(marker["message"]["text"], "/replay")
        self.bot.diary_replay_enabled = True
        self.bot.process_update(marker)
        self.assertIn("ещё раз", self.telegram.message.call_args.args[1])
        with db:
            reopened.complete(db, 10)
        with db:
            intake.complete(db, 10)
        self.assertNotIn(10, intake.replay_sources)
        ordinary = reopened.take(db)[0]
        self.assertEqual(ordinary["message"]["text"], "обычное рабочее сообщение")
        self.assertNotIn("reply_to_message", ordinary["message"])
        self.assertNotIn("quote", ordinary["message"])
        self.assertFalse(any(call.args[0] == 10 for call in self.bot.live_progress.ack.call_args_list))

    def test_closed_matrix_accepts_only_listed_examples_and_anchored_voice_from_owner(self):
        selected = ("check-01", "check-02")
        message = update(10, text="check-01")["message"]
        self.assertTrue(accepts_personal_message(7, message, 100, selected))
        self.assertFalse(accepts_personal_message(7, message, 102, selected))
        voice = update(13, text=None)["message"]
        voice.update(voice={"file_id": "sample"}, reply_to_message=message)
        self.assertTrue(accepts_personal_message(7, voice, 100, selected))
        self.assertFalse(accepts_personal_message(7, voice, 100, "check-01"))
        voice["reply_to_message"] = {**message, "from": {"id": 8}}
        self.assertFalse(accepts_personal_message(7, voice, 100, selected))

    def test_health_reports_provider_times_and_oldest_pending_receipt_without_payload(self):
        db = self.bot.db
        db.execute("CREATE TABLE personal_intake (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        now = dt.datetime(2026, 12, 2, 15, 55, tzinfo=MOSCOW)
        db.execute("INSERT INTO personal_intake VALUES (10, 'private fixture')")
        db.execute("INSERT INTO receipts VALUES (10, ?)", ((now - dt.timedelta(minutes=4)).isoformat(),))
        health = PersonalHealth()
        health.google_at = now - dt.timedelta(minutes=2)
        health.telegram_at = now - dt.timedelta(seconds=5)
        summary = health.summary(db, now)
        self.assertIn("Telegram — 02.12 15:54:55 МСК", summary)
        self.assertIn("БАЗЫ — 02.12 15:53:00 МСК", summary)
        self.assertIn("В очереди — 1, старейшее 4 мин", summary)
        self.assertNotIn("private fixture", summary)

    def test_uncertain_reply_does_not_add_a_notice_before_the_next_command(self):
        db = self.bot.db
        db.execute("CREATE TABLE personal_intake (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        intake = PersonalIntake(self.bot, 100, None, retryable)
        incoming = [update(30, text="/replay first"), update(31, text="/replay second")]
        intake._store(db, incoming)
        self.bot.diary_replay_enabled = True
        take = intake.take

        def next_update(connection):
            if not connection.execute("SELECT id FROM personal_intake LIMIT 1").fetchone():
                raise KeyboardInterrupt
            return take(connection)

        sent = []

        def send(chat, text, *, reply_to_message_id):
            sent.append((reply_to_message_id, text))
            if reply_to_message_id == 30:
                # The server may already have shown this message in the chat.
                raise ProviderError("Telegram", "connection")
            return {"chat": {"id": chat}, "message_id": 131, "text": text}

        self.telegram.message.side_effect = send
        with patch.object(intake, "take", side_effect=next_update), \
                patch("bot.diary_replay.preview", side_effect=["первый результат", "второй результат"]) as planner, \
                self.assertRaises(KeyboardInterrupt):
            self.bot._run_updates(100, None, intake)
        self.assertEqual(planner.call_count, 2)
        self.assertEqual([source for source, _ in sent], [30, 31])
        self.assertIn("первый результат", sent[0][1])
        self.assertIn("второй результат", sent[1][1])
        self.assertEqual(intake.replay_sources, {})
        self.assertEqual(self.bot.get("offset"), 32)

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

    def test_queued_ack_is_edited_while_first_is_busy_and_edit_finishes_before_handoff(self):
        from .live_progress import ACCEPTED, LiveProgress
        from .providers import Telegram

        first_running, first_done, second_started = Event(), Event(), Event()
        queued_edit_started, queued_edit_finished, final = Event(), Event(), Event()
        deliveries = []
        incoming = [update(101), update(102)]
        telegram = Telegram(self.session, "fixture")
        self.bot.telegram = telegram
        self.bot.live_progress = LiveProgress(self.directory / "bot.sqlite", telegram, interval=0.005)

        def request(_verb, url, *, json, **_kwargs):
            method = url.rsplit("/", 1)[-1]
            if method == "getUpdates":
                if json["offset"] == 0:
                    result = [incoming[0]]
                elif json["offset"] == 102:
                    self.assertTrue(first_running.wait(3))
                    result = [incoming[1]]
                else:
                    self.assertTrue(final.wait(3))
                    raise KeyboardInterrupt
            elif method == "sendMessage":
                deliveries.append(dict(json))
                source = json.get("reply_parameters", {}).get("message_id", 0)
                result = {"message_id": 500 + source, "chat": {"id": 7}, "text": json["text"]}
            else:
                self.assertEqual(method, "editMessageText")
                if json["message_id"] == 602 and "очеред" in json["text"].lower():
                    self.assertFalse(queued_edit_finished.is_set(), "late queue edit after handoff")
                    queued_edit_started.set()
                    self.assertTrue(first_done.wait(3))
                    self.assertFalse(second_started.wait(0.03), "active worker overtook in-flight queue edit")
                    queued_edit_finished.set()
                result = {"message_id": json["message_id"], "chat": {"id": 7}, "text": json["text"]}
            return Mock(ok=True, status_code=200, json=Mock(return_value={"ok": True, "result": result}))

        def handle(item):
            number = item["update_id"]
            if number == 101:
                first_running.set()
                self.assertTrue(queued_edit_started.wait(3), "second card stayed at acknowledgement")
            else:
                second_started.set()
                self.assertTrue(queued_edit_finished.is_set())
            self.bot.progress_stage(number, 7, "Готовлю ответ")
            telegram.message(7, f"Ответ {number}")
            (first_done if number == 101 else final).set()

        self.session.request = request
        with (patch("bot.personal_intake.QUEUE_EDIT_INTERVAL", 0.02),
              patch.object(self.bot, "route_update", side_effect=handle), self.assertRaises(KeyboardInterrupt)):
            self.bot.run(personal_since=100)
        self.assertEqual([x.get("reply_parameters", {}).get("message_id") for x in deliveries if x["text"] == ACCEPTED],
                         [101, 102])
        self.assertEqual([x["text"] for x in deliveries if x["text"].startswith("Ответ")],
                         ["Ответ 101", "Ответ 102"])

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
        waiting_edit = Event()
        restarted.live_progress.waiting_card.return_value.refresh_waiting.side_effect = lambda _: waiting_edit.set()
        with (patch.object(restarted, "process_update", side_effect=lambda _: processed.set()) as process,
              patch.object(restarted, "reconcile_inbox", side_effect=lambda _: self.assertTrue(waiting_edit.wait(2))),
              patch("bot.personal_intake.QUEUE_EDIT_INTERVAL", 0.02), self.assertRaises(KeyboardInterrupt)):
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

    def test_queue_editor_propagates_incidents_and_isolates_optional_failures(self):
        for error in (TelegramAccessRevoked(), TelegramPollConflict(), ValueError("fixture")):
            with self.subTest(error=error), patch("bot.personal_intake.QUEUE_EDIT_INTERVAL", 0.005):
                intake = PersonalIntake(self.bot, 100, None, retryable)
                card = Mock()
                card.refresh_waiting.side_effect = error
                intake.waiting[5] = card
                intake.editor.start()
                try:
                    with intake.condition:
                        self.assertTrue(intake.condition.wait_for(lambda: intake.failure or not intake.waiting, timeout=1))
                        if isinstance(error, ProviderError):
                            self.assertIs(intake.failure, error)
                            self.assertTrue(intake.stopping.is_set())
                        else:
                            self.assertIsNone(intake.failure)
                            self.assertFalse(intake.stopping.is_set())
                finally:
                    with intake.condition:
                        intake.stopping.set()
                        intake.condition.notify_all()
                    intake.editor.join()
                card.refresh_waiting.assert_called_once_with(self.session)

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
