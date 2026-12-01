# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Private practice agreements shared by the Telegram client and the owner's AI."""

import hashlib
import json
import re

from .group_telegram import active_member
from .inbox_write import InboxPending
from .ledger import sheets_timestamp
from .providers import ProviderError

SOURCE = "Rich · практика v1"
PRACTICE_RECORDED = "Практика подтверждена в твоей БАЗЕ. Выполнений пока не добавлено."
PENDING = "Предложение ожидает согласия участника."
OWNER_START = re.compile(r"(?:моя практика\s*[:—-]\s*|(?:я )?хочу (?:отмечать|отслеживать)\s+)(.+)", re.I)
PERIOD = re.compile(r"\b(каждый день|ежедневно|каждое утро|каждый вечер|по будням|по выходным)\b", re.I)
ROUTINE = re.compile(r"(?:я )?хочу (читать|делать|бегать|гулять|медитировать|ходить|плавать)\b(.+)", re.I)
OFFER = re.compile(r"(?:предлагаю(?: тебе)? практику\s*[:—-]?\s+|давай\s+)(.+)", re.I)
CONDITION = re.compile(r"\b(перед тем как|перед тем, как|перед|после того как|после)\s+(.+)$", re.I)
NUMBERS = {"пять": 5, "пяти": 5, "два": 2, "две": 2, "три": 3, "четыре": 4,
           "один": 1, "одну": 1, "десять": 10}
MINIMUM = re.compile(r"(?<!\S)(\d{1,5}|" + "|".join(NUMBERS) + r")(?:[ \t]+)(минут\w*|страниц\w*|приседани\w*|повтор\w*|раз\w*|шаг\w*|км)\b", re.I)
PRIVATE_OFFER = re.compile(
    r"(?:/practice_offer|предлагаю практику) ([A-Za-z0-9_-]{1,32}) ([1-9][0-9]{0,17})\s*[|:]\s*(.{1,300})", re.I
)
DECISION = re.compile(r"(принимаю|отклоняю) практику ([0-9a-f]{12})", re.I)
ACCEPT = {"да", "да, согласен", "да, согласна", "согласен", "согласна", "принимаю", "подтверждаю практику"}
DECLINE = {"нет", "не согласен", "не согласна", "отклоняю практику"}
GRANT = "разрешаю трекеру назначать мне практики"
REVOKE = "отзываю право трекера назначать мне практики"


def terms(title):
    period = PERIOD.search(title)
    condition = CONDITION.search(title)
    amount = MINIMUM.search(title)
    return {
        "title": title, "period": period.group(0) if period else "",
        "condition": condition.group(0) if condition else "",
        "minimum": (int(amount[1]) if amount[1].isdigit() else NUMBERS[amount[1].casefold()]) if amount else None,
        "unit": amount[2] if amount else "",
    }


def key(prefix, *parts):
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    return prefix + hashlib.sha256(encoded).hexdigest()[:32]


def cell_row(index):
    return f"'Входящие'!A{index}:D{index}"


class PracticeBook:
    def __init__(self, db, inbox_writes):
        self.db = db
        self.inbox_writes = inbox_writes
        db.execute("""CREATE TABLE IF NOT EXISTS practice_offers (
            chat INTEGER NOT NULL, message INTEGER NOT NULL, origin TEXT NOT NULL,
            author INTEGER NOT NULL, subject INTEGER NOT NULL, title TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY(chat, message))""")
        db.execute("""CREATE TABLE IF NOT EXISTS practice_delegations (
            chat INTEGER NOT NULL, subject INTEGER NOT NULL, tracker INTEGER NOT NULL,
            since_update INTEGER NOT NULL, allowed INTEGER NOT NULL, PRIMARY KEY(chat, subject, tracker))""")

    def leave(self, chat, user):
        with self.db:
            self.db.execute("DELETE FROM practice_delegations WHERE chat=? AND (tracker=? OR subject=?)",
                            (chat, user, user))
            self.db.execute("""UPDATE practice_offers SET state='withdrawn'
                WHERE chat=? AND (author=? OR subject=?) AND state='pending'""", (chat, user, user))

    def decisions(self, sheet, owner):
        latest = {}
        for index, row in enumerate(sheet.read("'Входящие'!A2:A"), 2):
            if not row or not re.fullmatch(r"rich-practice-[a-f0-9]{32}", str(row[0])):
                continue
            values = sheet.read(cell_row(index))
            if len(values) != 1 or len(values[0]) != 4 or values[0][0] != row[0] or values[0][2] != SOURCE:
                raise ProviderError("Rich", "invalid practice entry")
            try:
                entry = json.loads(values[0][3])
                if (not isinstance(entry, dict) or entry["version"] != 1 or
                        not isinstance(entry["id"], str) or not re.fullmatch(r"practice-[0-9a-f]{32}", entry["id"]) or
                        entry["status"] not in {"active", "withdrawn"} or not isinstance(entry["title"], str)):
                    raise ValueError()
                if entry["subject"] == owner:
                    latest[entry["id"]] = entry
            except (TypeError, KeyError, ValueError):
                raise ProviderError("Rich", "invalid practice decision") from None
        return latest

    def context(self, sheet, *, chat, reply_to, owner):
        active = [p for p in self.decisions(sheet, owner).values() if p["status"] == "active"]
        if reply_to is None:
            return active
        return [p for p in active if (p.get("chat") == chat and reply_to == p.get("message")) or
                (p.get("proposal_chat", p.get("chat")) == chat and reply_to == p.get("proposal_message"))]

    def save(self, sheet, entry, received):
        decision_key = key("rich-practice-", entry["subject"], entry["source"])
        encoded = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        row = [decision_key, sheets_timestamp(received), SOURCE, encoded, "", "", "", ""]
        idx = self.inbox_writes.capture(sheet, row)
        actual = sheet.read(cell_row(idx))
        if (len(actual) != 1 or len(actual[0]) != 4 or
                (actual[0][0], actual[0][2], actual[0][3]) != (decision_key, SOURCE, encoded)):
            raise InboxPending()

    def handle(self, sheet, *, chat, message_id, source, actor, text, received, tracker=None,
               reply_to=None, reply_author=None, eligible=None, sheet_for=None, update_id=None):
        """For groups the caller has already checked actor binding, membership and consent."""
        if not text or len(text) > 400 or text.strip().endswith("?") or "\n" in text:
            return None
        raw = text.strip().rstrip(".!")
        normalized = raw.casefold()
        decision = DECISION.fullmatch(normalized)
        if decision and chat < 0:
            return self.named_decision(sheet, chat, source, actor, message_id, raw, received, decision, tracker, eligible)

        if chat < 0 and tracker and actor != tracker and normalized in (GRANT, REVOKE):
            if normalized == GRANT and (not eligible or not eligible(tracker)):
                return "Трекер недоступен."
            with self.db:
                if type(update_id) is not int:
                    return "Не удалось подтвердить изменение права."
                changed = self.db.execute("""INSERT INTO practice_delegations VALUES (?,?,?,?,?)
                    ON CONFLICT(chat,subject,tracker) DO UPDATE SET
                    since_update=excluded.since_update, allowed=excluded.allowed
                    WHERE since_update < excluded.since_update""",
                                          (chat, actor, tracker, update_id, int(normalized == GRANT))).rowcount
                if not changed:
                    return "Решение о полномочиях уже учтено."
                if normalized == GRANT:
                    return "Право трекера сохранено."
                self.db.execute("""UPDATE practice_offers SET state='withdrawn'
                    WHERE chat=? AND subject=? AND author=? AND state='pending'""", (chat, actor, tracker))
                return "Право трекера отозвано."

        own = OWNER_START.fullmatch(raw)
        if not own and PERIOD.search(raw) and " не " not in " " + raw.casefold() + " ":
            routine = ROUTINE.fullmatch(raw)
            if routine:
                own = routine
        title = own.group(1).strip() if own else None
        if own and own.re is ROUTINE:
            title = (own[1] + own[2]).strip()
        if title and chat > 0 and ("?" in title or re.search(
                r"[.!;]\s*(?:сколько|во сколько|когда|где|что|как|каки[ех]|покажи|скажи|дай|сравни)\b", title, re.I)):
            # An introductory description can name an existing practice in
            # a diary question, including an unpunctuated voice transcript.
            return None
        if title:
            entry = dict(terms(title), version=1, id=key("practice-", actor, source), subject=actor, initiator=actor,
                         basis="owner", status="active", source=source, source_text=raw,
                         chat=chat, message=message_id, proposal_message=None)
            self.save(sheet, entry, received)
            return PRACTICE_RECORDED

        if normalized in {"отменяю практику", "отзываю практику"}:
            previous = self.decisions(sheet, actor)
            if any(p.get("source") == source and p["status"] == "withdrawn" for p in previous.values()):
                return "Отзыв практики подтверждён в твоей БАЗЕ."
            choices = self.context(sheet, chat=chat, reply_to=reply_to, owner=actor)
            if len(choices) != 1:
                return "Ответь «отменяю практику» на сообщение конкретной практики."
            entry = dict(choices[0], status="withdrawn", basis="owner_revoked",
                         source=source, source_text=raw, message=message_id)
            self.save(sheet, entry, received)
            return "Отзыв практики подтверждён в твоей БАЗЕ."

        offer = OFFER.fullmatch(raw)
        if offer and chat < 0 and actor == tracker and reply_author and reply_author != actor:
            if not eligible or not eligible(reply_author):
                return "Предложение недоступно."
            with self.db:
                self.db.execute("""INSERT OR IGNORE INTO practice_offers
                    (chat,message,origin,author,subject,title) VALUES (?,?,?,?,?,?)""",
                                (chat, message_id, source, actor, reply_author, offer[1].strip()))
            delegated = self.db.execute("SELECT 1 FROM practice_delegations WHERE chat=? AND subject=? AND tracker=? AND allowed=1 AND since_update<?",
                                        (chat, reply_author, actor, update_id)).fetchone()
            if not delegated or not sheet_for:
                return PENDING
            target = sheet_for(reply_author)
            if target is None:
                return PENDING
            return self.accept(target, chat, message_id, source, actor, reply_author, message_id,
                               raw, received, "delegated")

        if chat < 0 and normalized in ACCEPT | DECLINE and reply_to and reply_author == tracker:
            if not eligible or not eligible(tracker):
                return None
            if normalized in DECLINE:
                with self.db:
                    updated = self.db.execute("""UPDATE practice_offers SET state='declined'
                        WHERE chat=? AND message=? AND subject=? AND author=? AND state='pending'""",
                                              (chat, reply_to, actor, tracker)).rowcount
                return "Предложение отклонено." if updated else None
            return self.accept(sheet, chat, message_id, source, tracker, actor, reply_to,
                               raw, received, "owner_confirmed")
        return None

    def offers(self, subject):
        rows = self.db.execute("""SELECT chat,message,origin,author,title,state FROM practice_offers
            WHERE subject=? AND (state='pending' OR state LIKE 'accepted:%')""", (subject,))
        return [(key("", origin, subject)[:12], chat, msg, author, title, state)
                for chat, msg, origin, author, title, state in rows]

    def named_decision(self, sheet, chat, source, subject, message, raw, received, decision, tracker, eligible,
                       *, private=False):
        for token, group, proposal, author, _, state in self.offers(subject):
            if token != decision[2] or group != chat or author != tracker or not eligible or not eligible(author):
                continue
            if decision[1] == "отклоняю":
                if state != "pending":
                    return "Предложение уже обработано."
                with self.db:
                    self.db.execute("UPDATE practice_offers SET state='declined' WHERE chat=? AND message=?",
                                    (group, proposal))
                return "Предложение отклонено."
            return self.accept(sheet, group, message, source, author, subject, proposal,
                               raw, received, "owner_confirmed", decision_chat=subject if private else group)
        return "Предложение недоступно."

    def accept(self, sheet, chat, message, source, author, owner, proposal, raw, received, basis, *, decision_chat=None):
        found = self.db.execute("""SELECT origin,title,state FROM practice_offers
            WHERE chat=? AND message=? AND author=? AND subject=?""", (chat, proposal, author, owner)).fetchone()
        if not found or found[2] in {"withdrawn", "declined"}:
            return None
        if found[2] == "accepted:" + source:
            return PRACTICE_RECORDED
        if found[2] != "pending":
            return "Практика уже подтверждена."
        origin, title, _ = found
        entry = dict(terms(title), version=1, id=key("practice-", owner, origin), initiator=author, subject=owner,
                     basis=basis, status="active", source=source, proposal_source=origin, source_text=raw,
                     chat=decision_chat if decision_chat is not None else chat, message=message,
                     proposal_chat=chat if proposal > 0 else author, proposal_message=abs(proposal))
        self.save(sheet, entry, received)
        with self.db:
            self.db.execute("UPDATE practice_offers SET state=? WHERE chat=? AND message=?", ("accepted:" + source, chat, proposal))
        return PRACTICE_RECORDED

def practice_private_group_message(quiet, update_id, message, received):
    """Private tracker proposals use an explicit configured group and a verified participant."""
    user = message.get("from", {}).get("id")
    text = (message.get("text") or "").strip()
    if (quiet is None or type(user) is not int or user <= 0 or message.get("chat", {}).get("id") != user
            or message.get("forward_origin") or message.get("forward_date") or message.get("sender_chat")
            or message.get("via_bot") or message.get("from", {}).get("is_bot") or len(text) > 400):
        return False
    offer = PRIVATE_OFFER.fullmatch(text)
    decision = DECISION.fullmatch(text.casefold())
    if not offer and not decision and text != "/practice_offers":
        return False
    book = PracticeBook(quiet.db, quiet.bot.inbox_writes)
    offers = book.offers(user) if not offer else []
    lines = []
    response = "Предложение недоступно."
    for chat, group in quiet.groups.items():
        tracker = group.get("tracker")
        if not tracker:
            continue
        def eligible(member):
            since = quiet.consent(chat, member)
            if since is None or since >= update_id:
                return False
            return active_member(quiet.telegram.api("getChatMember", {"chat_id": chat, "user_id": member}))

        if offer and (user != tracker or offer[1] != group["code"]):
            continue
        if not offer and not any(g == chat and (not decision or token == decision[2])
                                 for token, g, *_ in offers):
            continue
        if not eligible(user):
            continue
        msg_id = message["message_id"]
        source = quiet.bot.source_id(user, msg_id)
        if offer:
            subject = int(offer[2])
            if subject == user or not eligible(subject):
                break
            # Negative keys distinguish a tracker DM from any message in the group.
            with quiet.db:
                quiet.db.execute("""INSERT OR IGNORE INTO practice_offers
                    (chat,message,origin,author,subject,title) VALUES (?,?,?,?,?,?)""",
                                 (chat, -msg_id, source, user, subject, offer[3].strip()))
            token = key("", source, subject)[:12]
            response = f"Предложение сохранено. Участник найдёт его в личке по /practice_offers. Код {token}."
            delegated = quiet.db.execute("""SELECT 1 FROM practice_delegations
                WHERE chat=? AND subject=? AND tracker=? AND allowed=1 AND since_update<?""", (chat, subject, user, update_id)).fetchone()
            if delegated:
                target = quiet.bot.registered_sheet(subject)
                if target is not None:
                    accepted = book.accept(target, chat, msg_id, source, user, subject, -msg_id, text, received,
                                           "delegated", decision_chat=user)
                    if accepted:
                        response = "Практика подтверждена в БАЗЕ участника по его делегированию."
            break
        if decision and eligible(tracker):
            sheet = quiet.bot.registered_sheet(user)
            if sheet is not None:
                response = book.named_decision(sheet, chat, source, user, msg_id, text, received, decision,
                                               tracker, eligible, private=True)
            break
        if text == "/practice_offers" and eligible(tracker):
            lines.extend(f"{title} · {token}" for token, g, _, a, title, state in offers
                         if g == chat and a == tracker and state == "pending")
    if text == "/practice_offers":
        response = ("Предложения трекера:\n" + "\n".join(lines[:10]) +
                    "\nОтветь «принимаю практику КОД» или «отклоняю практику КОД».") if lines else "Ожидающих предложений нет."
    quiet.telegram.message(user, response)
    return True
