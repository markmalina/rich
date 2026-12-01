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
REVIEW_NOTE = "Замечание к черновику"
PAUSE_REASONS = {
    "review_rejected": "Проверяющая модель не подтвердила черновик.",
    "invalid_response": "Ответ модели не прошёл проверку формата.",
    "unavailable": "Сервис временно недоступен.",
    "rate_limit": "Сервис временно ограничил число запросов.",
    "access": "Сервис не подтвердил доступ.",
    "no_plan": "Модель не смогла составить план по сообщению.",
    "review_failed": "Не удалось подтвердить результат проверки.",
}
# Telegram can already have displayed the ACK while its response body is in
# transit. Give that non-idempotent receipt more time than a periodic edit.
ACK_TIMEOUT = (2.5, 10)
EDIT_TIMEOUT = (2.5, 5)


class LiveProgress:
    def __init__(self, db_path, telegram, *, session_factory=None, interval=1.0):
        self.db_path = db_path
        self.telegram = telegram
        self.session_factory = session_factory
        self.interval = interval
        self._lock = Lock()
        self._inflight = {}
        self._unwritten = {}
        self._flood_until = 0.0
        self._last_verified_edit = 0.0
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
        with self._lock:
            confirmed = self._unwritten.get(key)
        try:
            with self._db() as db:
                row = db.execute("""
                    SELECT message_id, finished, retry_at FROM live_progress WHERE chat_id=? AND update_id=?
                """, key).fetchone()
                if row and confirmed:
                    return row[0] or confirmed, row[1], row[2]
                return row
        except sqlite3.Error:
            logging.warning("Progress receipt unavailable")
            return (confirmed, False, None) if confirmed else None

    def _save_ack(self, key, message_id):
        try:
            with self._db() as db:
                # The consumer can use the confirmed ID immediately while another
                # connection holds the write lock; retry persistence at handoff.
                db.execute("PRAGMA busy_timeout=100")
                db.execute("UPDATE live_progress SET message_id=? WHERE chat_id=? AND update_id=?", (message_id, *key))
        except sqlite3.Error:
            with self._lock:
                self._unwritten[key] = message_id
            logging.warning("Telegram progress: confirmed ACK receipt awaiting local storage")
        else:
            with self._lock:
                self._unwritten.pop(key, None)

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
        timeout = ACK_TIMEOUT if method == "sendMessage" else EDIT_TIMEOUT
        return self.telegram.api(method, body, session=session, timeout=timeout, progress_message=True)

    def _flood_wait(self, retry_after):
        with self._lock:
            self._flood_until = max(self._flood_until, time.time() + retry_after)
            return self._flood_until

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
            receipt = self._receipt(key)
            if receipt and (receipt[0] or receipt[1] or receipt[2] is None or receipt[2] > time.time()):
                with self._lock:
                    unsaved = self._unwritten.get(key)
                if unsaved:
                    self._save_ack(key, unsaved)
                return receipt[0]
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
                resume_at = self._flood_wait(error.retry_after)
                with self._db() as db:
                    db.execute("""
                        UPDATE live_progress SET retry_at=? WHERE chat_id=? AND update_id=? AND attempts=1
                    """, (resume_at, *key))
                return None
            except ProviderError as error:
                if error.status == 409:
                    raise TelegramPollConflict() from None
                logging.warning("Telegram progress acknowledgement: %s", error.status)
                return None
            if (not isinstance(result, dict) or not isinstance(result.get("chat"), dict)
                    or result["chat"].get("id") != chat_id
                    or type(result.get("message_id")) is not int or result["message_id"] <= 0
                    or (thread_id is not None and result.get("message_thread_id", thread_id) != thread_id)):
                logging.warning("Telegram progress: ACK receipt unconfirmed")
                return None
            self._save_ack(key, result["message_id"])
            logging.info("Telegram progress: ACK confirmed")
            return result["message_id"]
        except sqlite3.Error:
            logging.warning("Progress acknowledgement storage unavailable")
            return None
        finally:
            with self._lock:
                self._inflight.pop(key).set()

    def _card(self, update_id, chat_id, thread_id, source_id, message_id=None):
        receipt = self._receipt((chat_id, update_id))
        if receipt and receipt[0]:
            message_id = receipt[0]
        card = ProgressCard(self, update_id, chat_id, thread_id, source_id, message_id)
        card.closed = bool(receipt[1]) if receipt else not message_id
        card.retry_at = receipt[2] if receipt else None
        return card

    def waiting_card(self, update_id, chat_id, thread_id=None, *, source_id=None):
        card = self._card(update_id, chat_id, thread_id, source_id)
        if card.closed or (not card.message_id and card.retry_at is None):
            return None
        card.stage("Сообщение в очереди. Жду начала обработки…")
        return card

    @contextmanager
    def open(self, update_id, chat_id, thread_id=None, *, source_id=None):
        message_id = self.ack(update_id, chat_id, thread_id, source_id=source_id)
        card = self._card(update_id, chat_id, thread_id, source_id, message_id)
        try:
            if not card.closed and (card.message_id or card.retry_at is not None):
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
        self._last_review_note = ""
        self._stage_since = time.monotonic()
        self.retry_at = None
        self._lock = Lock()
        self._stop = Event()
        self._worker = None
        self._last_text = ACCEPTED
        self._next_edit = 0.0
        self._failures = 0
        self._held_since = None
        self._retry_text = None
        self._verified_edits = 0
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
            if label == REVIEW_NOTE and detail:
                # This callback receives the public issue text, never raw model feedback.
                self._last_review_note = detail.strip()[:500]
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

    def _edit(self, session, text, *, wait=False, terminal=False):
        if self._route_error is not None:
            raise self._route_error
        if self._failures >= 2:
            # Resume a temporary outage only after a different edit confirms
            # that the route is operational. A permanent rejection stays held.
            if self._held_since is None or self.progress._last_verified_edit <= self._held_since:
                return
            self._failures = 0
            self._held_since = None
            self._retry_text = None
            logging.info("Telegram progress: edit route recovered")
        if self._retry_text is not None and not terminal:
            text = self._retry_text
        if not self.message_id or text == self._last_text:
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
            result = self.progress._call(session, "editMessageText", body)
            # The transport also accepts Telegram's idempotent 'not modified'
            # acknowledgement. Chat edits normally return the resulting Message.
            if result is not True and not (
                isinstance(result, dict) and isinstance(result.get("chat"), dict)
                and result["chat"].get("id") == self.chat_id and result.get("message_id") == self.message_id
                and result.get("text") == text
            ):
                raise ProviderError("Telegram", "unconfirmed edit receipt")
        except (TelegramAccessRevoked, TelegramPollConflict) as error:
            self._route_error = error
            raise
        except ProviderError as error:
            if error.status == 409:
                self._route_error = TelegramPollConflict()
                raise self._route_error from None
            self._failures += 1
            attempts = self._failures
            self._next_edit = time.monotonic() + self.progress.interval
            self._retry_text = text
            if isinstance(error, TelegramFloodWait):
                self.progress._flood_wait(error.retry_after)
            transient = error.status in {"connection", 408, 429} or (
                type(error.status) is int and 500 <= error.status < 600)
            if not transient:
                self._failures = 2
            elif self._failures >= 2:
                self._held_since = time.monotonic()
            logging.warning("Telegram progress edit: status=%s, transport=%s, attempts=%s",
                            error.status, error.transport or "-", attempts)
        else:
            self._last_text = text
            self._retry_text = None
            self.progress._last_verified_edit = time.monotonic()
            self._verified_edits += 1
            if self._verified_edits == 1 or self._failures or terminal:
                logging.info("Telegram progress: edit confirmed, receipt=%s, edits=%s, terminal=%s",
                             "unchanged" if result is True else "message_match", self._verified_edits,
                             terminal)
            self._failures = 0

    def edit_startup_notice(self, session, text):
        # A newer startup state supersedes an unconfirmed edit. Never recreate
        # an acknowledgement or start a polling/refresh worker in preflight.
        self._retry_text = None
        self._edit(session, text, wait=True)
        # One transport outage must not delay the required preflight by a
        # network timeout for every item in a large backlog.
        return self._failures != 1 and self._held_since is None

    def refresh_waiting(self, session):
        if self.closed:
            return
        if not self.message_id and self.retry_at is not None and time.time() >= self.retry_at:
            self.message_id = self.progress.ack(self.update_id, self.chat_id, self.thread_id, source_id=self.source_id)
            receipt = self.progress._receipt((self.chat_id, self.update_id))
            self.retry_at = receipt[2] if receipt else None
        self._edit(session, self._snapshot())

    def _refresh(self):
        try:
            with self.progress._session() as session:
                session.max_redirects = 0
                while not self._stop.wait(self.progress.interval):
                    self.refresh_waiting(session)
                    if not self.message_id and self.retry_at is None:
                        return
                    if self._failures >= 2 and self._held_since is None:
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
        key = (self.chat_id, self.update_id)
        try:
            with self.progress._db() as db:
                db.execute("UPDATE live_progress SET finished=1, message_id=COALESCE(message_id, ?) "
                           "WHERE chat_id=? AND update_id=?", (self.message_id, *key))
            with self.progress._lock:
                self.progress._unwritten.pop(key, None)
        except sqlite3.Error:
            logging.warning("Progress completion storage unavailable")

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
                self._edit(session, text, wait=True, terminal=True)
                if self._failures == 1:
                    self._edit(session, text, wait=True, terminal=True)
        if text == FINISHED:
            self._mark_finished()

    def finish(self):
        self._close(FINISHED)

    def pause(self, reason=None, *, stage=None, final=False):
        if self.closed:
            return
        with self._lock:
            stage = stage or next((label for label, _ in reversed(self._stages) if label != REVIEW_NOTE), "")
            note = self._last_review_note
        lines = [PAUSED]
        if stage:
            lines.append(f"Этап — {stage.rstrip('.…')}.")
        if reason in PAUSE_REASONS:
            lines.append(PAUSE_REASONS[reason])
        if note:
            lines.append(f"Последнее замечание. {note}")
        self._close("\n".join(lines))
        if final:
            # A replay of this update must keep its final failure explanation.
            self._mark_finished()
