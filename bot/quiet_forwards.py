# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Let a participant confirm a tracker-forwarded report or link its existing record."""

import logging
import re
from .providers import ProviderError


LINK = re.compile(r"(?:это уже учтено|уже учтено)\s+(https://t\.me/c/([1-9][0-9]*)/([1-9][0-9]*))", re.I)
NEW = "подтверждаю новую отметку"


class ForwardedReports:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS quiet_forwarded_reports(
            chat INTEGER NOT NULL, msg INTEGER NOT NULL, actor INTEGER NOT NULL, subject INTEGER NOT NULL,
            start_update INTEGER NOT NULL, sent INTEGER NOT NULL, text TEXT NOT NULL, answer INTEGER,
            PRIMARY KEY(chat,msg))""")

    def forget(self, chat, user):
        self.db.execute("""DELETE FROM quiet_forwarded_reports WHERE chat=? AND (actor=? OR subject=?)""",
                        (chat, user, user))

    def remember(self, quiet, chat, actor, msg, update_id, message, text):
        origin = message.get("forward_origin") or {}
        sender = origin.get("sender_user") or {}
        subject = sender.get("id")
        if (actor != quiet.groups[chat]["tracker"] or origin.get("type") != "user"
                or type(subject) is not int or subject == actor or sender.get("is_bot")
                or type(origin.get("date")) is not int or not text or message.get("voice")
                or not all(quiet.eligible(chat, member, update_id) for member in (actor, subject))):
            return
        with self.db:
            added = self.db.execute("""
                INSERT OR IGNORE INTO quiet_forwarded_reports(chat,msg,actor,subject,start_update,sent,text)
                VALUES(?,?,?,?,?,?,?)
            """, (chat, msg, actor, subject, update_id, origin["date"], text))
        if not added.rowcount:
            return
        try:
            quiet.telegram.message(subject, "Трекер переслал в группе твою отметку. Если хочешь учесть её, "
                                   "ответь на пересылку в группе «Подтверждаю новую отметку». "
                                   "Для уже учтённой напиши «Уже учтено» и ссылку на исходное сообщение.")
        except ProviderError:
            logging.info("Тихий учёт RX: приватное уведомление о пересылке недоступно")

    def confirmation(self, chat, subject, target, text, update_id, payload):
        """Called inside the same transaction that stores the confirmed input."""
        if type(target) is not int:
            return False
        normalized = text.casefold().strip().rstrip(".!")
        link = LINK.fullmatch(normalized)
        if normalized != NEW and not link:
            return False
        row = self.db.execute("""
            SELECT actor, start_update, sent, text, answer FROM quiet_forwarded_reports
            WHERE chat=? AND msg=? AND subject=?
        """, (chat, target, subject)).fetchone()
        if row is None or row[4] is not None or not row[3]:
            return False
        if link and ("-100" + link[2] != str(chat) or int(link[3]) == target):
            return False
        payload.update(forwarded_by=row[0], forwarded_update=row[1], report_message=target,
                       text=row[3], date=row[2], confirmation_text=text)
        if link:
            payload["existing_message"] = int(link[3])
        self.db.execute("UPDATE quiet_forwarded_reports SET answer=? WHERE chat=? AND msg=?",
                        (update_id, chat, target))
        return True

    def finish(self, chat, msg, accepted):
        with self.db:
            if accepted:
                self.db.execute("UPDATE quiet_forwarded_reports SET text='' WHERE chat=? AND msg=?", (chat, msg))
            else:
                self.db.execute("UPDATE quiet_forwarded_reports SET answer=NULL WHERE chat=? AND msg=?", (chat, msg))
