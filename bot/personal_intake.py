# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from contextlib import closing
import datetime as dt
import json
import logging
import sqlite3
from threading import Condition, Event, Thread

from .ledger import MOSCOW
from .providers import ProviderError, TelegramAccessRevoked, TelegramFloodWait, TelegramPollConflict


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
        self.thread = Thread(target=self._run, name="personal-telegram-intake", daemon=True)

    def __enter__(self):
        with self.bot.db:
            self.bot.db.execute("CREATE TABLE IF NOT EXISTS personal_intake (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        self.thread.join()
        # A concurrent worker error must not hide a Telegram incident on shutdown.
        if isinstance(self.failure, (TelegramAccessRevoked, TelegramPollConflict)):
            raise self.failure

    def accepts(self, update):
        return self.bot.accepts_personal_update(update, self.since, self.test_text)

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
        db.execute("DELETE FROM personal_intake WHERE id=?", (update_id,))
        self._sync_worker_offset(db)

    def _release(self, update):
        self.bot.begin_progress(update)
        with self.condition:
            self.ready_through = update["update_id"]
            self.condition.notify()

    def _restore(self, db):
        for update_id, payload in db.execute("SELECT id, payload FROM personal_intake ORDER BY id").fetchall():
            if self.stopping.is_set():
                return
            update = json.loads(payload)
            if self.accepts(update):
                self._release(update)
            else:
                with db:
                    db.execute("DELETE FROM receipts WHERE id=?", (update_id,))
                    self.complete(db, update_id)

    def _store(self, db, updates):
        stamp = dt.datetime.now(MOSCOW).isoformat()
        accepted = [item for item in updates if self.accepts(item)]
        cursor = max(item["update_id"] for item in updates) + 1
        with db:
            for item in accepted:
                db.execute("INSERT OR IGNORE INTO personal_intake VALUES (?, ?)",
                           (item["update_id"], json.dumps(item, ensure_ascii=False)))
                db.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?)", (item["update_id"], stamp))
            db.execute("INSERT OR REPLACE INTO state VALUES ('personal_intake_offset', ?)", (str(cursor),))
            self._sync_worker_offset(db)
        for item in accepted:
            if self.stopping.is_set():
                break
            self._release(item)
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
                    retry_used = False
                    if updates and not self.stopping.is_set():
                        cursor = self._store(db, updates)
        except BaseException as error:
            with self.condition:
                self.failure = error
                self.condition.notify()

    def take(self, db):
        with self.condition:
            def pending():
                return db.execute("SELECT payload FROM personal_intake WHERE id<=? ORDER BY id LIMIT 1",
                                  (self.ready_through,)).fetchone()

            self.condition.wait_for(lambda: self.failure is not None or pending(), timeout=25)
            if self.failure is not None:
                raise self.failure
            row = pending()
            return [json.loads(row[0])] if row else []
