# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Local recovery copy of the personal Katrin worker's state."""

import argparse
from contextlib import closing
import datetime as dt
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import zipfile

from .ledger import MOSCOW
from .operations import copy_database


DATABASES = ("personal/bot.sqlite", "shared-diary-rules.sqlite")
ATTACHMENT = re.compile(r"personal/tg-[0-9]+-[0-9]+\.(?:ogg|jpg|png|webp)")
ARCHIVE = "personal-state.zip"
HOLD = ".katrin-telegram-hold"
DISK_RESERVE = 32 * 1024 * 1024


def fsync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_database(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def verify_archive(path):
    with zipfile.ZipFile(path) as package:
        if not set(DATABASES).issubset(package.namelist()) or package.testzip() is not None:
            raise zipfile.BadZipFile("snapshot verification failed")


def create_snapshot(root, destination):
    files = [path for path in (root / "personal").iterdir()
             if ATTACHMENT.fullmatch(path.relative_to(root).as_posix())]
    databases = [root / name for name in DATABASES]
    if any(not path.is_file() or path.is_symlink() for path in [*databases, *files]):
        raise RuntimeError("unexpected state file")
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staging = Path(temp)
        total = sum(path.stat().st_size for path in [*databases, *files])
        journal = [path.with_name(path.name + "-wal") for path in databases]
        total += sum(path.stat().st_size for path in journal if path.exists())
        if shutil.disk_usage(staging).free < total * 2 + DISK_RESERVE:
            raise RuntimeError("insufficient free space")
        for path, name in zip(databases, DATABASES):
            with read_database(path) as source:
                copy_database(source, staging / name)
        archive = staging / ARCHIVE
        fd = os.open(archive, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w+b") as output:
            with zipfile.ZipFile(output, "w") as package:
                for name in DATABASES:
                    package.write(staging / name, name)
                for path in files:
                    package.write(path, path.relative_to(root).as_posix())
            output.flush()
            os.fsync(output.fileno())
        verify_archive(archive)
        os.replace(archive, destination)
        fsync_directory(destination.parent)
    return len(files)


def restore_snapshot(archive, destination):
    """Unpack only state files into a newly created, stopped directory."""
    with zipfile.ZipFile(archive) as package:
        entries = package.infolist()
        names = {entry.filename for entry in entries}
        if (len(names) != len(entries) or not set(DATABASES).issubset(names)
                or any(name not in DATABASES and not ATTACHMENT.fullmatch(name) for name in names)
                or any(entry.compress_type != zipfile.ZIP_STORED for entry in entries)):
            raise ValueError("unexpected snapshot contents")
        destination.mkdir(mode=0o700)
        try:
            (destination / HOLD).touch(mode=0o600, exist_ok=False)
            (destination / "personal").mkdir(mode=0o700)
            for entry in entries:
                path = destination / entry.filename
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as target, package.open(entry) as source:
                    shutil.copyfileobj(source, target)
                    target.flush()
                    os.fsync(target.fileno())
            for name in DATABASES:
                with read_database(destination / name) as db:
                    if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                        raise RuntimeError("restored SQLite verification failed")
            fsync_directory(destination / "personal")
            fsync_directory(destination)
            fsync_directory(destination.parent)
        except BaseException:
            shutil.rmtree(destination)
            raise


class PersonalSnapshot:
    def __init__(self, root):
        self.root = root
        self.path = root / "personal-recovery" / ARCHIVE
        self.date = None
        self.next_attempt = None

    def run_daily(self, now):
        today = now.astimezone(MOSCOW).date()
        if self.date == today or (self.next_attempt and now < self.next_attempt):
            return
        try:
            if self.date is None and self.path.is_file():
                try:
                    verify_archive(self.path)
                except zipfile.BadZipFile:
                    logging.warning("Катрин · предыдущий локальный снимок повреждён.")
                else:
                    self.date = dt.datetime.fromtimestamp(self.path.stat().st_mtime, MOSCOW).date()
                    if self.date == today:
                        return
            attachments = create_snapshot(self.root, self.path)
        except (OSError, sqlite3.Error, RuntimeError, zipfile.BadZipFile) as error:
            self.next_attempt = now + dt.timedelta(hours=1)
            logging.warning("Катрин · локальный снимок не подтверждён: %s", type(error).__name__)
            return
        self.date = today
        self.next_attempt = None
        logging.info("Катрин · локальный снимок SQLite и оригиналов подтверждён, файлов: %d.", attachments)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        restore_snapshot(args.archive, args.destination)
    except (OSError, sqlite3.Error, ValueError, RuntimeError, zipfile.BadZipFile) as error:
        parser.exit(1, f"Катрин · восстановление не подтверждено: {type(error).__name__}.\n")
    print("Катрин · SQLite и оригиналы восстановлены. Опрос Telegram приостановлен.")


if __name__ == "__main__":
    main()
