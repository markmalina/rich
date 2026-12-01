# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""One acknowledged progress message per private Telegram update."""

from collections import deque
from contextlib import closing, contextmanager
import logging
import sqlite3
from threading import Event, Lock, Thread
import time

from .providers import ProviderError, TelegramAccessRevoked, TelegramFloodWait, TelegramPollConflict


ACCEPTED = "Принято, разбираю твоё сообщение…"
FINISHED = "Всё, разобралась."
PAUSED = "Обработка приостановлена."
HTTP_TIMEOUT = 1.5


class LiveProgress:
    def __init__(self, db_path, telegram, *, session_factory=None, interval=1.0):
        self.db_path = db_path
        self.telegram = telegram
        self.session_factory = session_factory
        self.interval = interval
        self._lock = Lock()
        self._inflight = {}
        self._flood_until = 0.0
        try:
            self._create_table()
        except sqlite3.Error:
            logging.warning("Progress storage unavailable")

    def _create_table(self):
        with self._db() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS live_progress (
                    chat_id INTEGER NOT NULL, update_id INTEGER NOT NULL,
                    thread_id INTEGER, source_id INTEGER, message_id INTEGER, attempts INTEGER NOT NULL, retry_at REAL,
                    finished INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (chat_id, update_id)
                )
            """)

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            yield db

    def _session(self):
        if self.session_factory is not None:
            return self.session_factory()
        import requests
        return requests.Session()

    def _receipt(self, key):
        try:
            with self._db() as db:
                return db.execute("""
                    SELECT message_id, finished, retry_at FROM live_progress WHERE chat_id=? AND update_id=?
                """, key).fetchone()
        except sqlite3.Error:
            logging.warning("Progress receipt unavailable")
            return None

    def pending(self, chat_id, update_id):
        try:
            with self._db() as db:
                return db.execute("""
                    SELECT thread_id, source_id FROM live_progress WHERE chat_id=? AND update_id=? AND finished=0
                """, (chat_id, update_id)).fetchone()
        except sqlite3.Error:
            logging.warning("Progress receipt unavailable")
            return None

    def _call(self, session, method, body):
        return self.telegram.api(method, body, session=session, timeout=HTTP_TIMEOUT, progress_message=True)

    def ack(self, update_id, chat_id, thread_id=None, *, source_id=None):
        key = (chat_id, update_id)
        with self._lock:
            pending = self._inflight.get(key)
            if pending is None:
                self._inflight[key] = Event()
        if pending is not None:
            pending.wait()
            receipt = self._receipt(key)
            return receipt[0] if receipt else None
        try:
            with self._db() as db:
                created = db.execute("""
                    INSERT OR IGNORE INTO live_progress (chat_id, update_id, thread_id, source_id, attempts, retry_at)
                    VALUES (?, ?, ?, ?, 0, ?)
                """, (*key, thread_id, source_id, self._flood_until)).rowcount
                if created and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='intake_acknowledgements'"
                ).fetchone() and db.execute(
                    "SELECT 1 FROM intake_acknowledgements WHERE update_id=?", (update_id,)
                ).fetchone():
                    # The older acknowledgement recorded no editable Telegram message ID.
                    db.execute("UPDATE live_progress SET finished=1, retry_at=NULL WHERE chat_id=? AND update_id=?", key)
                    return None
                if self._flood_until <= time.time():
                    claimed = db.execute("""
                        UPDATE live_progress SET attempts=attempts+1, retry_at=NULL
                        WHERE chat_id=? AND update_id=? AND attempts<2 AND retry_at<=? AND finished=0
                    """, (*key, time.time())).rowcount
                else:
                    claimed = False
                if not claimed:
                    return db.execute("SELECT message_id FROM live_progress WHERE chat_id=? AND update_id=?",
                                      key).fetchone()[0]
                thread_id, source_id = db.execute(
                    "SELECT thread_id, source_id FROM live_progress WHERE chat_id=? AND update_id=?", key
                ).fetchone()
            # The claim is committed before the non-idempotent Telegram call.
            body = {"chat_id": chat_id, "text": ACCEPTED}
            if thread_id is not None:
                body["message_thread_id"] = thread_id
            if source_id is not None:
                body["reply_parameters"] = {"message_id": source_id, "allow_sending_without_reply": True}
            try:
                with self._session() as session:
                    session.max_redirects = 0
                    result = self._call(session, "sendMessage", body)
            except (TelegramAccessRevoked, TelegramPollConflict):
                raise
            except TelegramFloodWait as error:
                self._flood_until = max(self._flood_until, time.time() + error.retry_after)
                with self._db() as db:
                    db.execute("""
                        UPDATE live_progress SET retry_at=? WHERE chat_id=? AND update_id=? AND attempts=1
                    """, (self._flood_until, *key))
                return None
            except ProviderError as error:
                if error.status == 409:
                    raise TelegramPollConflict() from None
                logging.warning("Telegram progress acknowledgement: %s", error.status)
                return None
            if (not isinstance(result, dict) or not isinstance(result.get("chat"), dict)
                    or result["chat"].get("id") != chat_id
                    or type(result.get("message_id")) is not int or result["message_id"] <= 0
                    or result.get("message_thread_id", thread_id) != thread_id):
                return None
            with self._db() as db:
                db.execute("UPDATE live_progress SET message_id=? WHERE chat_id=? AND update_id=?",
                           (result["message_id"], *key))
            return result["message_id"]
        except sqlite3.Error:
            logging.warning("Progress acknowledgement storage unavailable")
            return None
        finally:
            with self._lock:
                self._inflight.pop(key).set()

    @contextmanager
    def open(self, update_id, chat_id, thread_id=None, *, source_id=None):
        message_id = self.ack(update_id, chat_id, thread_id, source_id=source_id)
        card = ProgressCard(self, update_id, chat_id, thread_id, source_id, message_id)
        try:
            receipt = self._receipt((chat_id, update_id))
            card.closed = not receipt or bool(receipt[1])
            if not card.closed and (message_id or receipt[2] is not None):
                card.retry_at = receipt[2]
                card.start()
            yield card
        finally:
            card.pause()


class ProgressCard:
    def __init__(self, progress, update_id, chat_id, thread_id, source_id, message_id):
        self.progress = progress
        self.update_id = update_id
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.source_id = source_id
        self.message_id = message_id
        self.closed = False
        self._stages = deque(maxlen=5)
        self._stage_since = time.monotonic()
        self.retry_at = None
        self._lock = Lock()
        self._stop = Event()
        self._worker = None
        self._last_text = ACCEPTED
        self._next_edit = 0.0
        self._failures = 0
        self._route_error = None

    def start(self):
        self._worker = Thread(target=self._refresh, name="telegram-progress", daemon=True)
        self._worker.start()

    def stage(self, label, detail=""):
        """Accept only user-facing text supplied by the processing stage."""
        if not label or self.closed:
            return
        label = label.strip()[:160]
        with self._lock:
            if self._stages and self._stages[-1][0] == label:
                self._stages.pop()
            else:
                self._stage_since = time.monotonic()
            self._stages.append((label, detail.strip()[:2400]))

    def _snapshot(self):
        with self._lock:
            stages = list(self._stages)
            elapsed = int(time.monotonic() - self._stage_since)
        if not stages:
            return f"{ACCEPTED} {elapsed} с" if elapsed else ACCEPTED
        # Reserve space for the newest detailed draft/remark even when a
        # subsequent check has only a label. All fragments are plain text.
        detailed = [i for i, (_, detail) in enumerate(stages) if detail]
        parts = []
        for i, (label, detail) in enumerate(stages):
            if i == len(stages) - 1 and elapsed:
                label = f"{label.rstrip('.…')}… {elapsed} с"
            if detail:
                limit = 2200 if i == detailed[-1] else 650 if i == detailed[-2] else 80
                label += "\n" + (detail[:limit - 1] + "…" if len(detail) > limit else detail)
            parts.append(label)
        return "\n\n".join(parts)

    def _edit(self, session, text, *, wait=False):
        if self._route_error is not None:
            raise self._route_error
        if not self.message_id or text == self._last_text or self._failures >= 2:
            return
        now = time.monotonic()
        remaining = max(self._next_edit - now, self.progress._flood_until - time.time())
        if remaining > 0:
            # Final delivery may wait for one edit interval. Long flood waits
            # belong to the optional status, never to the user's final reply.
            if not wait or remaining > self.progress.interval:
                return
            time.sleep(remaining)
        body = {"chat_id": self.chat_id, "message_id": self.message_id, "text": text}
        self._next_edit = time.monotonic() + self.progress.interval
        try:
            self.progress._call(session, "editMessageText", body)
        except (TelegramAccessRevoked, TelegramPollConflict) as error:
            self._route_error = error
            raise
        except ProviderError as error:
            if error.status == 409:
                self._route_error = TelegramPollConflict()
                raise self._route_error from None
            self._failures += 1
            if isinstance(error, TelegramFloodWait):
                self.progress._flood_until = max(self.progress._flood_until, time.time() + error.retry_after)
            elif not (error.status in {"connection", 408, 429} or
                      (type(error.status) is int and 500 <= error.status < 600)):
                self._failures = 2
            logging.warning("Telegram progress edit: %s", error.status)
        else:
            self._last_text = text
            self._failures = 0

    def _refresh(self):
        try:
            with self.progress._session() as session:
                session.max_redirects = 0
                while not self._stop.wait(self.progress.interval):
                    if not self.message_id and self.retry_at is not None and time.time() >= self.retry_at:
                        self.message_id = self.progress.ack(self.update_id, self.chat_id, self.thread_id,
                                                            source_id=self.source_id)
                        if not self.message_id:
                            receipt = self.progress._receipt((self.chat_id, self.update_id))
                            self.retry_at = receipt[2] if receipt else None
                            if self.retry_at is None:
                                return
                    self._edit(session, self._snapshot())
                    if self._failures >= 2:
                        return
        except (TelegramAccessRevoked, TelegramPollConflict) as error:
            self._route_error = error

    def _stop_refresh(self):
        self._stop.set()
        if self._worker is not None:
            self._worker.join()
        if self._route_error is not None:
            raise self._route_error

    def _mark_finished(self):
        try:
            with self.progress._db() as db:
                db.execute("UPDATE live_progress SET finished=1 WHERE chat_id=? AND update_id=?",
                           (self.chat_id, self.update_id))
        except sqlite3.Error:
            logging.warning("Progress completion storage unavailable")

    def finish_rich(self, rich_message):
        if self.closed or not self.message_id:
            return None
        self._stop_refresh()
        try:
            result = self.progress.telegram.api("editMessageText", {
                "chat_id": self.chat_id, "message_id": self.message_id, "rich_message": rich_message,
            }, progress_message=True)
        except (TelegramAccessRevoked, TelegramPollConflict, TelegramFloodWait):
            raise
        except ProviderError as error:
            if error.provider == "Telegram" and error.status in {400, 404}:
                return None
            # The edit may have applied before a lost response. Prevent later
            # status edits from overwriting the user's possibly delivered table.
            self.closed = True
            self._mark_finished()
            raise
        self.closed = True
        self._mark_finished()
        if not isinstance(result, dict) or result.get("message_id") != self.message_id:
            raise ProviderError("Telegram", "rich edit receipt not confirmed")
        return result

    def _close(self, text):
        if self.closed:
            return
        self.closed = True
        self._stop_refresh()
        if self.message_id:
            with self.progress._session() as session:
                session.max_redirects = 0
                if text == FINISHED:
                    # Even a fast review/revision has one visible snapshot
                    # before the card is replaced by its final sentence.
                    self._edit(session, self._snapshot(), wait=True)
                self._edit(session, text, wait=True)
                if self._failures == 1:
                    self._edit(session, text, wait=True)
        if text == FINISHED:
            self._mark_finished()

    def finish(self):
        self._close(FINISHED)

    def pause(self):
        self._close(PAUSED)
