# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from contextlib import closing
import datetime as dt
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from .katrin_snapshot import HOLD, PersonalSnapshot, restore_snapshot
from .ledger import MOSCOW


class PersonalSnapshotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "volume"
        self.personal = self.root / "personal"
        self.personal.mkdir(parents=True)
        self.db = sqlite3.connect(self.personal / "bot.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        with self.db:
            self.db.execute("CREATE TABLE personal_intake (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            self.db.execute("INSERT INTO personal_intake VALUES (8, 'pending fixture')")
        with closing(sqlite3.connect(self.root / "shared-diary-rules.sqlite")) as db, db:
            db.execute("CREATE TABLE shared_diary_rules (code TEXT PRIMARY KEY)")
            db.execute("INSERT INTO shared_diary_rules VALUES ('synthetic rule')")
        (self.personal / "tg-123-45.ogg").write_bytes(b"synthetic attachment")
        (self.personal / ".attachment-uncommitted").write_bytes(b"uncommitted attachment")
        (self.root / ".env").write_text("FIXTURE_ONLY=1")
        self.snapshot = PersonalSnapshot(self.root)
        self.now = dt.datetime.now(MOSCOW)
        self.target = self.root.parent / "restored"

    def test_restores_wal_queue_rule_and_original_into_a_stopped_copy(self):
        self.snapshot.run_daily(self.now)
        self.assertEqual(self.snapshot.date, self.now.date())
        self.assertEqual(self.snapshot.path.stat().st_mode & 0o777, 0o600)
        restore_snapshot(self.snapshot.path, self.target)
        self.assertTrue((self.target / HOLD).is_file())
        self.assertEqual((self.target / "personal/tg-123-45.ogg").read_bytes(), b"synthetic attachment")
        self.assertFalse((self.target / "personal/.attachment-uncommitted").exists())
        self.assertFalse((self.target / ".env").exists())
        with closing(sqlite3.connect(self.target / "personal/bot.sqlite")) as db:
            self.assertEqual(db.execute("SELECT * FROM personal_intake").fetchall(), [(8, "pending fixture")])
        with closing(sqlite3.connect(self.target / "shared-diary-rules.sqlite")) as db:
            self.assertEqual(db.execute("SELECT * FROM shared_diary_rules").fetchall(), [("synthetic rule",)])
        with self.assertRaises(FileExistsError):
            restore_snapshot(self.snapshot.path, self.target)

    def test_failed_daily_replacement_preserves_the_previous_archive(self):
        self.snapshot.run_daily(self.now)
        saved = self.snapshot.path.read_bytes()
        tomorrow = self.now + dt.timedelta(days=1)
        with patch("bot.katrin_snapshot.shutil.disk_usage") as disk:
            disk.return_value.free = 0
            with self.assertLogs(level="WARNING"):
                self.snapshot.run_daily(tomorrow)
                self.snapshot.run_daily(tomorrow + dt.timedelta(minutes=1))
            disk.assert_called_once()
        self.assertEqual(self.snapshot.path.read_bytes(), saved)
        self.assertEqual(self.snapshot.date, self.now.date())
        self.snapshot.run_daily(tomorrow + dt.timedelta(hours=1))
        self.assertEqual(self.snapshot.date, tomorrow.date())

    def test_bad_archive_and_unsafe_names_are_rejected(self):
        archive = self.root / "fixture.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("personal/bot.sqlite", "invalid db")
            package.writestr("shared-diary-rules.sqlite", "invalid db")
            package.writestr("personal/../unexpected", "unexpected")
        with self.assertRaises(ValueError):
            restore_snapshot(archive, self.target)
        self.assertFalse(self.target.exists())
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("personal/bot.sqlite", "invalid db")
            package.writestr("shared-diary-rules.sqlite", "invalid db")
        with self.assertRaises(sqlite3.Error):
            restore_snapshot(archive, self.target)
        self.assertFalse(self.target.exists())

    def test_restart_reuses_verified_today_copy_and_replaces_a_broken_copy(self):
        self.snapshot.run_daily(self.now)
        os.utime(self.snapshot.path, (self.now.timestamp(), self.now.timestamp()))
        fresh = PersonalSnapshot(self.root)
        with patch("bot.katrin_snapshot.create_snapshot") as create:
            fresh.run_daily(self.now)
            create.assert_not_called()
        self.assertEqual(fresh.date, self.now.date())
        self.snapshot.path.write_bytes(b"bad snapshot")
        fresh = PersonalSnapshot(self.root)
        with self.assertLogs(level="WARNING"):
            fresh.run_daily(self.now)
        restore_snapshot(fresh.path, self.target)
