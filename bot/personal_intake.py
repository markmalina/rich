# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from collections import OrderedDict
from contextlib import closing
import datetime as dt
import json
import logging
import sqlite3
from threading import Condition, Event, Thread

from . import diary_replay
from .ledger import MOSCOW
from .providers import ProviderError, TelegramAccessRevoked, TelegramFloodWait, TelegramPollConflict


QUEUE_EDIT_INTERVAL = 1.0
STATUS_INTERVAL = 120


class PersonalHealth:
    def __init__(self):
        self.telegram_at = None
        self.google_at = None
        self.reported_at = None

    def google_success(self):
        self.google_at = dt.datetime.now(MOSCOW)

    def telegram_success(self, db):
        now = dt.datetime.now(MOSCOW)
        self.telegram_at = now
        if self.reported_at is None or (now - self.reported_at).total_seconds() >= STATUS_INTERVAL:
            self.reported_at = now
            logging.info("Катрин · %s", self.summary(db, now))

    def summary(self, db, now=None):
        now = now or dt.datetime.now(MOSCOW)
        pending, oldest = db.execute("""
            SELECT COUNT(*), MIN(receipts.received)
            FROM personal_intake LEFT JOIN receipts ON receipts.id = personal_intake.id
        """).fetchone()
        age = ""
        if oldest:
            seconds = max(0, int((now - dt.datetime.fromisoformat(oldest)).total_seconds()))
            age = f", старейшее {seconds // 60} мин"

        def display(stamp):
            return stamp.strftime("%d.%m %H:%M:%S") + " МСК" if stamp else "ожидаю проверку"

        return (f"Последний опрос Telegram — {display(self.telegram_at)}. "
                f"Последний ответ БАЗЫ — {display(self.google_at)}. В очереди — {pending}{age}.")


class PersonalIntake:
    """One Telegram poller, with a durable handoff to the sequential diary worker."""

    def __init__(self, bot, since, test_text, retryable):
        self.bot = bot
        self.since = since
        self.test_text = test_text
        self.retryable = retryable
        self.condition = Condition()
        self.stopping = Event()
        self.ready_through = -1
        self.failure = None
        self.waiting = OrderedDict()
        # A replay source lives until completion, including safe in-process retries. SQLite contains only the restart marker.
        self.replay_sources = {}
        self.editing = None
        self.editor = Thread(target=self._refresh_waiting, name="personal-queue-progress", daemon=True)
        self.thread = Thread(target=self._run, name="personal-telegram-intake", daemon=True)

    def __enter__(self):
        with self.bot.db:
            self.bot.db.execute("CREATE TABLE IF NOT EXISTS personal_intake (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        self.editor.start()
        self.thread.start()
        return self

    def __exit__(self, *exc):
        with self.condition:
            self.stopping.set()
            self.condition.notify_all()
        self.thread.join()
        self.editor.join()
        # A concurrent worker error must not hide a Telegram incident on shutdown.
        if isinstance(self.failure, (TelegramAccessRevoked, TelegramPollConflict)):
            raise self.failure

    def admissions(self, db, updates, pending_jars):
        jar = self.bot.jar_conversation if self.test_text is None else None
        for update in updates:
            message = update.get("message", {})
            buyer = jar.buyer(message) if jar is not None else None
            sent = message.get("date")
            pending = buyer in pending_jars and type(sent) is int and sent >= self.since
            accepted = pending or self.bot.accepts_personal_update(
                update, self.since, self.test_text, connection=db)
            if accepted and jar is not None and jar.entry_code(message):
                pending_jars.add(buyer)
            yield update, accepted, pending

    @staticmethod
    def _sync_worker_offset(db):
        # Recovery scans use the processed offset; polling may already be much further ahead.
        db.execute("""
            INSERT OR REPLACE INTO state(key, value)
            SELECT 'offset', COALESCE((SELECT CAST(MIN(id) AS TEXT) FROM personal_intake), value)
            FROM state WHERE key='personal_intake_offset'
        """)

    def complete(self, db, update_id):
        # Called inside the same transaction that removes the processing receipt.
        with self.condition:
            self.replay_sources.pop(update_id, None)
        db.execute("DELETE FROM personal_intake WHERE id=?", (update_id,))
        self._sync_worker_offset(db)

    def _release(self, db, update, pending_jar):
        update_id = update["update_id"]
        chat = None if pending_jar else self.bot.begin_progress(update, connection=db)
        waiting_card = None
        if chat is not None:
            message = update["message"]
            waiting_card = self.bot.live_progress.waiting_card(
                update_id, chat, message.get("message_thread_id"), source_id=message.get("message_id"))
        with self.condition:
            if waiting_card is not None:
                self.waiting[update_id] = waiting_card
            self.ready_through = update_id
            self.condition.notify_all()

    def _refresh_waiting(self):
        try:
            from requests import Session

            with Session() as session:
                session.max_redirects = 0
                while True:
                    # One queue edit per tick across this personal chat, including long queues.
                    with self.condition:
                        self.condition.wait_for(lambda: self.waiting or self.stopping.is_set())
                        if self.condition.wait_for(self.stopping.is_set, timeout=QUEUE_EDIT_INTERVAL):
                            return
                        if not self.waiting:
                            continue
                        update_id, card = next(iter(self.waiting.items()))
                        self.waiting.move_to_end(update_id)
                        self.editing = update_id
                    try:
                        card.refresh_waiting(session)
                    except (TelegramAccessRevoked, TelegramPollConflict) as error:
                        self._fail(error)
                        return
                    except Exception as error:
                        logging.warning("Telegram queue progress unavailable: %s", type(error).__name__)
                        with self.condition:
                            self.waiting.pop(update_id, None)
                    finally:
                        with self.condition:
                            self.editing = None
                            self.condition.notify_all()
        except Exception as error:
            logging.warning("Telegram queue editor unavailable: %s", type(error).__name__)

    def _fail(self, error):
        with self.condition:
            if self.failure is None or isinstance(error, (TelegramAccessRevoked, TelegramPollConflict)):
                self.failure = error
            self.stopping.set()
            self.condition.notify_all()

    def _restore(self, db):
        pending = [json.loads(payload) for payload, in db.execute("SELECT payload FROM personal_intake ORDER BY id")]
        for update, accepted, pending_jar in self.admissions(db, pending, set()):
            if self.stopping.is_set():
                return
            if accepted:
                self._release(db, update, pending_jar)
            else:
                update_id = update["update_id"]
                with db:
                    db.execute("DELETE FROM receipts WHERE id=?", (update_id,))
                    self.complete(db, update_id)

    def _store(self, db, updates):
        stamp = dt.datetime.now(MOSCOW).isoformat()
        # A buyer can reply while their QR start is still in the worker queue. The worker
        # rechecks admission after processing that start and validating the jar.
        pending_jars = set()
        if self.bot.jar_conversation is not None and self.test_text is None:
            jar = self.bot.jar_conversation
            for payload, in db.execute("SELECT payload FROM personal_intake"):
                message = json.loads(payload).get("message", {})
                if jar.entry_code(message):
                    pending_jars.add(jar.buyer(message))
        accepted = [(item, pending) for item, allowed, pending in self.admissions(db, updates, pending_jars) if allowed]
        cursor = max(item["update_id"] for item in updates) + 1
        with db:
            for item, _ in accepted:
                stored = diary_replay.transport_update(item)
                inserted = db.execute("INSERT OR IGNORE INTO personal_intake VALUES (?, ?)",
                                      (item["update_id"], json.dumps(stored, ensure_ascii=False)))
                if inserted.rowcount and stored["message"].get("replay_interrupted"):
                    with self.condition:
                        self.replay_sources[item["update_id"]] = item
                db.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?)", (item["update_id"], stamp))
            db.execute("INSERT OR REPLACE INTO state VALUES ('personal_intake_offset', ?)", (str(cursor),))
            self._sync_worker_offset(db)
        for item, pending in accepted:
            if self.stopping.is_set():
                break
            self._release(db, item, pending)
        return cursor

    def _run(self):
        try:
            from requests import Session

            with closing(sqlite3.connect(self.bot.directory / "bot.sqlite")) as db, Session() as session:
                session.max_redirects = 0
                self._restore(db)
                row = db.execute("""
                    SELECT value FROM state WHERE key IN ('personal_intake_offset', 'offset')
                    ORDER BY CAST(value AS INTEGER) DESC LIMIT 1
                """).fetchone()
                cursor = int(row[0]) if row else 0
                retry_used = False
                first_poll = True
                while not self.stopping.is_set():
                    try:
                        updates = self.bot.telegram.api("getUpdates", {
                            "offset": cursor, "timeout": 25, "allowed_updates": ["message"]
                        }, session=session)
                    except (TelegramAccessRevoked, TelegramPollConflict):
                        raise
                    except ProviderError as error:
                        if retry_used or not self.retryable(error):
                            raise
                        retry_used = True
                        logging.warning("Telegram intake: %s", error)
                        self.stopping.wait(max(20, error.retry_after) if isinstance(error, TelegramFloodWait) else 20)
                        continue
                    if first_poll:
                        logging.info("Telegram API: опрос обновлений подтверждён")
                        first_poll = False
                    if self.bot.personal_health is not None:
                        self.bot.personal_health.telegram_success(db)
                    retry_used = False
                    if updates and not self.stopping.is_set():
                        cursor = self._store(db, updates)
        except BaseException as error:
            self._fail(error)

    def take(self, db):
        with self.condition:
            def pending():
                return db.execute("SELECT payload FROM personal_intake WHERE id<=? ORDER BY id LIMIT 1",
                                  (self.ready_through,)).fetchone()

            self.condition.wait_for(lambda: self.failure is not None or pending(), timeout=25)
            if self.failure is not None:
                raise self.failure
            row = pending()
            if row is None:
                return []
            update = json.loads(row[0])
            update_id = update["update_id"]
            self.waiting.pop(update_id, None)
            # Finish an edit already on the wire before the active card can edit or finish.
            self.condition.wait_for(lambda: self.editing != update_id)
            if self.failure is not None:
                raise self.failure
            return [self.replay_sources.get(update_id, update)]
