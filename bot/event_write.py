# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from collections import Counter
from dataclasses import dataclass
import json
import logging

from .ledger import value_at
from .providers import ProviderError

INBOX = "Входящие"
EVENTS = "События"
EVENT_WIDTH = 15


def inbox_index(sheets, origin):
    return next((i for i, row in enumerate(sheets.read(f"'{INBOX}'!A2:A"), start=2)
                 if row and row[0] == origin), None)


def stored_events(sheets, origin):
    return [row for row in sheets.read(f"'{EVENTS}'!A2:O") if value_at(row, 8) == origin]


def row_fingerprints(rows):
    def typed(value):
        return (type(value) is bool, "" if value is None else value)
    return Counter(tuple(typed(value_at(row, column)) for column in range(EVENT_WIDTH)) for row in rows)


@dataclass(frozen=True)
class EventWrite:
    user: int
    origin: str
    update_id: int
    spreadsheet: str
    rows: list
    fallback: str
    question: dict | None
    sent: bool = False
    rules_revision: str | None = None
    confirmation: str | None = None


class EventWrites:
    """Track sent requests before touching Sheets so an uncertain append cannot be repeated."""

    def __init__(self, db):
        self.db = db
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS event_writes (
                user INTEGER NOT NULL, origin TEXT NOT NULL, update_id INTEGER NOT NULL,
                spreadsheet TEXT NOT NULL, rows TEXT NOT NULL, fallback TEXT NOT NULL, question TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0, next_check INTEGER NOT NULL DEFAULT 0, queued_at INTEGER,
                PRIMARY KEY (user, origin), UNIQUE (user, update_id)
            )
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(event_writes)")}
        if "queued_at" not in columns:
            self.db.execute("ALTER TABLE event_writes ADD COLUMN queued_at INTEGER")
        if "rules_revision" not in columns:
            self.db.execute("ALTER TABLE event_writes ADD COLUMN rules_revision TEXT")
        if "confirmation" not in columns:
            self.db.execute("ALTER TABLE event_writes ADD COLUMN confirmation TEXT")
        self.db.execute("UPDATE event_writes SET queued_at=CAST(strftime('%s','now') AS INTEGER) WHERE queued_at IS NULL")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS diary_write_incidents (
                user INTEGER NOT NULL, origin TEXT NOT NULL, update_id INTEGER NOT NULL,
                cause TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                opened_at INTEGER NOT NULL, changed_at INTEGER NOT NULL,
                PRIMARY KEY (user, update_id)
            )
        """)
        self.db.commit()

    @staticmethod
    def decode(row):
        user, origin, update_id, spreadsheet, rows, fallback, question, sent, revision, confirmation = row
        return EventWrite(user, origin, update_id, spreadsheet, json.loads(rows), fallback, json.loads(question),
                          bool(sent), revision, confirmation)

    def find(self, user, update_id):
        row = self.db.execute("""
            SELECT user, origin, update_id, spreadsheet, rows, fallback, question, sent, rules_revision, confirmation
            FROM event_writes WHERE user = ? AND update_id = ?
        """, (user, update_id)).fetchone()
        return self.decode(row) if row else None

    def pending_event(self, user, spreadsheet, key):
        batches = self.db.execute("SELECT rows FROM event_writes WHERE user = ? AND spreadsheet = ?",
                                  (user, spreadsheet))
        return any(value_at(event, 11) == key for (rows,) in batches for event in json.loads(rows))

    def stage(self, batch):
        with self.db:
            saved = self.db.execute("""
                INSERT INTO event_writes (user, origin, update_id, spreadsheet, rows, fallback, question,
                                          rules_revision, confirmation, queued_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CAST(strftime('%s','now') AS INTEGER))
                ON CONFLICT(user, origin) DO NOTHING
            """, (batch.user, batch.origin, batch.update_id, batch.spreadsheet, json.dumps(batch.rows),
                  batch.fallback, json.dumps(batch.question), batch.rules_revision, batch.confirmation))
        return bool(saved.rowcount)

    def due(self, offset, now):
        return [self.decode(row) for row in self.db.execute("""
            SELECT user, origin, update_id, spreadsheet, rows, fallback, question, sent, rules_revision, confirmation
            FROM event_writes AS pending WHERE update_id < ? AND next_check <= ? AND origin NOT GLOB 'tgg-*'
              AND NOT EXISTS (SELECT 1 FROM diary_write_incidents AS incident
                              WHERE incident.user = pending.user AND incident.update_id = pending.update_id
                                AND incident.state = 'needs_review')
            ORDER BY next_check, update_id LIMIT 2
        """, (offset, now)).fetchall()]

    def incident(self, batch):
        return self.db.execute("""
            SELECT cause, state, attempts FROM diary_write_incidents WHERE user = ? AND update_id = ?
        """, (batch.user, batch.update_id)).fetchone()

    def record_failure(self, batch, cause, now, *, can_retry):
        state = "queued" if can_retry else "needs_review"
        with self.db:
            self.db.execute("""
                INSERT INTO diary_write_incidents (user, origin, update_id, cause, state, opened_at, changed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (user, update_id) DO UPDATE SET cause = excluded.cause,
                    state = CASE WHEN attempts > 0 THEN 'needs_review' ELSE excluded.state END,
                    changed_at = excluded.changed_at
            """, (batch.user, batch.origin, batch.update_id, cause, state, now, now))
            self.db.execute("UPDATE event_writes SET next_check = ? WHERE user = ? AND origin = ?",
                            (now + 120, batch.user, batch.origin))
        return self.incident(batch)[1]

    def claim_recovery(self, batch, now):
        with self.db:
            return self.db.execute("""
                UPDATE diary_write_incidents SET attempts = 1, state = 'needs_review', changed_at = ?
                WHERE user = ? AND update_id = ? AND state = 'queued' AND attempts = 0
            """, (now, batch.user, batch.update_id)).rowcount == 1

    def record_verified(self, batch, now):
        with self.db:
            self.db.execute("""
                UPDATE diary_write_incidents SET state = 'verified', changed_at = ?
                WHERE user = ? AND update_id = ?
            """, (now, batch.user, batch.update_id))

    def postpone(self, batch, next_check):
        with self.db:
            self.db.execute("UPDATE event_writes SET next_check = ? WHERE user = ? AND origin = ?",
                            (next_check, batch.user, batch.origin))

    def finish(self, user, origin):
        with self.db:
            self.db.execute("DELETE FROM event_writes WHERE user = ? AND origin = ?", (user, origin))

    def finish_update(self, user, update_id):
        with self.db:
            self.db.execute("DELETE FROM event_writes WHERE user = ? AND update_id = ?", (user, update_id))

    def advance(self, batch, sheets, *, verify_existing=False):
        if sheets.spreadsheet_id != batch.spreadsheet:
            raise ProviderError("Запись RX", "назначение изменилось")
        lookup = inbox_index(sheets, batch.origin)
        if lookup is None:
            raise ProviderError("Google Sheets", "source missing")
        if batch.sent:
            return self.verify(batch, sheets)
        if any(row and row[0] == batch.origin for row in sheets.read(f"'{EVENTS}'!I2:L")):
            return self.verify(batch, sheets) if verify_existing else "existing"
        if batch.rules_revision:
            area = f"'{INBOX}'!I{lookup}"
            stamp = [[batch.rules_revision]]
            prior = sheets.read(area)
            if not prior or prior == [[""]]:
                sheets.update(area, stamp)
            if sheets.read(area) != stamp:
                raise ProviderError("Rich", "rules revision not confirmed")
        sheets.update(f"'{INBOX}'!G{lookup}", [[batch.fallback]])
        with self.db:
            claimed = self.db.execute(
                "UPDATE event_writes SET sent = 1 WHERE user = ? AND origin = ? AND sent = 0",
                (batch.user, batch.origin),
            )
        if claimed.rowcount != 1:
            return None
        append_error = None
        try:
            sheets.append(f"'{EVENTS}'!A:O", batch.rows)
        except ProviderError as error:
            append_error = error
            logging.warning("Ответ на запись RX: %s", error)
            if verify_existing and error.status in {401, 403, "operation rejected (access denied)"}:
                raise
            if error.provider == "Google Sheets" and error.status == 429:
                with self.db:
                    self.db.execute("UPDATE event_writes SET sent = 0 WHERE user = ? AND origin = ?",
                                    (batch.user, batch.origin))
                return None
        result = self.verify(batch, sheets)
        if verify_existing and not result and append_error is not None:
            raise append_error
        return result

    @staticmethod
    def verify(batch, sheets):
        actual = stored_events(sheets, batch.origin)
        return "verified" if row_fingerprints(actual) == row_fingerprints(batch.rows) else None
