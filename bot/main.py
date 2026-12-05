# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import datetime as dt
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from threading import Event
import time

from . import diary_replay
from .ai_quota import AIQuota
from .coaching import Coaching
from .demo_checkout import DemoCheckout
from .diary_answers import QuestionNeedsRevision, answer_question, plan_question
from .diary_query import read_diary_evidence
from .diary_review import DIARY_REVIEW_ATTEMPTS, DiaryAudits, DiaryReviewer
from .event_write import EVENTS, INBOX, EventWrite, EventWrites, inbox_index, row_fingerprints, stored_events
from .group_face import GroupFace
from .group_telegram import UPDATE_TYPES, GroupTelegram
from .inbox_write import InboxPending, InboxWrites
from .live_progress import LiveProgress, PAUSE_REASONS
from .ledger import (
    Clarification, INBOX_HEADERS, MONEY_ACTIONS, MOSCOW, PLAN_SCHEMA, TELEGRAM_EVENT, action_catalog,
    ledger_rows, packaged_food_plan, revised_quantity, sheets_timestamp, summarize_query, value_at,
)
from .manual import HELP as MANUAL_HELP, RECORD_COMMAND, parse_manual
from .onboarding import FILE_ID, OAUTH_KEYS, PilotProvisioner, oauth_session, runtime_registry_id, verified_google_accounts
from .operations import Operations
from .pilot import Pilot
from .pilot_check import (
    KATRIN_USERNAMES,
    BOT_USERNAME, GOOGLE_EMAIL, PILOT_CONFIG_REQUIRED, SCRIPT_SETTINGS, legacy_google_settings, report_config,
    verify_telegram,
)
from .providers import (
    Model, ProviderError, RecipientUnavailable, ScriptSheets, Sheets, Telegram,
    TelegramAccessRevoked, TelegramFloodWait, TelegramPollConflict,
)
from .practices import PracticeBook, practice_private_group_message
from .quiet_groups import QuietGroups, configured_tracking_groups
from .receipt_table import RECEIPT_PLAN_SCHEMA, plain_receipt, read_rich_receipt, rich_blocks, table_for_receipt
from .rich_rules import LOCAL_RULES, TELEGRAM_PROMPT_FILES, RichRules, read_manifest_range
from .rx_acceptance import Acceptance, serve_operator
from .sales import Sales
from .voice_check import VoiceCheck

ROOT = Path(__file__).resolve().parents[1]
IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
REQUIRED = ("TELEGRAM_BOT_TOKEN", "TRACKER_DATA_DIR")
TELEGRAM_INCIDENT_PAUSED = False
LEDGER_REQUIRED = ("TRACKER_SPREADSHEET_ID",)
LEDGER_UNAVAILABLE = "Запись в «БАЗУ» пока недоступна. Пришли сообщение заново после её подключения."
EVENT_UNCONFIRMED = "Входящее сохранено. Запись в «События» ещё проверяю."
PRIVATE_INBOX_ATTEMPTS = 3
EVENT_EXISTS = "С этим входящим уже связаны записи в «БАЗЕ»."
MODEL_UNAVAILABLE = "Входящее сохранено. ИИ сейчас недоступен. Для ручной записи ответь на исходное сообщение командой /record."
MODEL_LIMIT = "Входящее сохранено. Дневной лимит ИИ исчерпан. Для ручной записи ответь на исходное сообщение командой /record."
INBOX_WAIT = "Сообщение ожидает сверки с Google. Бот продолжит с исходного сообщения."
MEDIA_RECEIVED = "Получила вложение. Проверю, что из него можно прочитать и записать."
OWNER_VOICE_PROBE_CAPTION = "Tracker #3 · контроль голоса"
ORIGINAL_REF = re.compile(r"tg-([0-9]+)-[0-9]+\.(ogg|jpg|png|webp)")
GROUP_ORIGINAL_REF = re.compile(r"tgg-[0-9]+-[0-9]+\.ogg")
OGG_MIMES = {"audio/ogg", "application/ogg"}
OGG_SUFFIXES = {".ogg", ".oga", ".opus"}
AMOUNT_INSTRUCTION = re.compile(r"^(?:/amount(?:\s|$)|(?:исправь|поправь|исправление)\b)", re.IGNORECASE)
AMOUNT_VALUE = re.compile(
    r"(?:/amount|(?:исправь|поправь|исправление)(?:\s+на)?)\s+"
    r"(?:(tg-[0-9]+-[0-9]+-e[0-9]+)\s+)?([0-9]{1,12}(?:[.,][0-9]{1,6})?)(?:\s+([\w.]{1,12}))?",
    re.IGNORECASE,
)


def accepts_personal_message(owner, message, since, test_text=None):
    chat = message.get("chat", {})
    author = message.get("from", {})
    sent = message.get("date")
    return (chat.get("type") == "private" and type(chat.get("id")) is int and chat["id"] == owner
            and type(author.get("id")) is int and author["id"] == owner and not author.get("is_bot")
            and type(sent) is int and sent >= since and personal_test_message(message, test_text, owner))


def personal_test_message(message, test_text, owner):
    if test_text is None:
        return True
    if isinstance(test_text, str):
        return message.get("text") == test_text
    if message.get("text") in test_text or message.get("caption") in test_text:
        return True
    reply = message.get("reply_to_message") or {}
    return bool(message.get("voice") and reply.get("from", {}).get("id") == owner
                and reply.get("text") in test_text)


def verify_ledger_schema(sheets):
    if sheets.read(f"'{INBOX}'!A1:H1") != [INBOX_HEADERS] or sheets.read(f"'{EVENTS}'!I1") != [["ID входящего"]]:
        raise ProviderError("Google Sheets", "unsupported ledger schema")


def bound_base_ids(raw, owner, owner_spreadsheet):
    profiles = json.loads(raw)
    if not isinstance(profiles, dict) or len(profiles) > 8:
        raise ValueError("expected Telegram to spreadsheet mapping")
    result = {}
    for user, file_id in profiles.items():
        if (not re.fullmatch(r"[1-9][0-9]{0,17}", user) or int(user) == owner
                or not isinstance(file_id, str) or not FILE_ID.fullmatch(file_id)
                or file_id == owner_spreadsheet or file_id in result.values()):
            raise ValueError("invalid or overlapping spreadsheet binding")
        result[int(user)] = file_id
    return result


def pilot_user_ids(raw):
    users = json.loads(raw)
    if not isinstance(users, list) or any(type(user) is not int or not 0 < user < 10**18 for user in users):
        raise ValueError("expected a list of Telegram user IDs")
    return frozenset(users)


def retryable(error):
    return error.status in {"connection", 408, 429} or (
        type(error.status) is int and 500 <= error.status < 600
    )


REVIEW_PHASES = {
    "ocr": "распознавание изображения",
    "plan": "подготовка черновика",
    "prepare": "подготовка записи",
    "review": "проверка плана",
    "receipt_review": "проверка позиций и итога по фото чека",
    "approval": "согласование черновика",
    "transcript_save": "сохранение распознанного текста во «Входящих»",
    "question": "подготовка ответа по БАЗЕ",
    "missing_reply": "проверка отсутствующего ответа",
}


@contextmanager
def review_step(phase):
    try:
        yield
    except ProviderError as error:
        error.review_phase = phase
        raise


def report_review_failure(update_id, phase, error):
    provider = error.provider if error.provider in {"OpenAI", "Apps Script", "Google Sheets", "Дневник"} else "other"
    kind = error.transport if error.transport in {
        "ConnectTimeout", "ReadTimeout", "Timeout", "ConnectionError", "SSLError", "ProxyError",
    } else "ProviderError"
    raw = error.status
    if type(raw) is int and 400 <= raw <= 599:
        status = raw
        if raw == 429:
            reason = "rate_limit"
        elif raw in {401, 403}:
            reason = "access"
        elif raw == 408 or raw >= 500:
            reason = "unavailable"
        else:
            reason = "review_failed"
    else:
        known = {
            "connection": "unavailable", "invalid review": "invalid_response", "invalid response": "invalid_response",
            "no plan": "no_plan", "review rejected": "review_rejected", "review unavailable": "unavailable",
        }
        status = raw if isinstance(raw, str) and raw in known else "other"
        reason = known.get(status, "review_failed")
    logging.warning("Diary review failure: update_id=%s stage=%s provider=%s type=%s status=%s category=%s",
                    update_id, phase, provider, kind, status, reason)
    return reason


def media_mime(media):
    return (media.get("mime_type") or "").partition(";")[0].strip().lower()


def generic_ogg_file(media):
    mime = media_mime(media)
    return mime in {"", "application/octet-stream"} and Path(media.get("file_name") or "").suffix.lower() in OGG_SUFFIXES


def ogg_audio_header(data):
    # The first packet on the beginning-of-stream page identifies the codec.
    if len(data) < 28 or not data.startswith(b"OggS\x00") or not data[5] & 2:
        return False
    packet_start = 27 + data[26]
    return data[26] > 0 and data.startswith((b"OpusHead", b"\x01vorbis"), packet_start)


def image_file_matches(data, suffix):
    match suffix:
        case ".jpg":
            return data.startswith(b"\xff\xd8\xff")
        case ".png":
            return data.startswith(b"\x89PNG\r\n\x1a\n")
        case ".webp":
            return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    return True


def attachment(message):
    for key in ("voice", "audio", "document"):
        if media := message.get(key):
            mime = media_mime(media)
            if mime in OGG_MIMES or (key == "voice" and not mime) or generic_ogg_file(media):
                return media, "audio/ogg", ".ogg"
    if photos := message.get("photo"):
        return photos[-1], "image/jpeg", ".jpg"
    if image := message.get("document"):
        mime = media_mime(image)
        if mime in {"", "application/octet-stream"}:
            suffix = Path(image.get("file_name") or "").suffix.casefold()
            mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                    ".png": "image/png", ".webp": "image/webp"}.get(suffix)
        if mime in IMAGE_TYPES:
            return image, mime, IMAGE_TYPES[mime]
    return None, None, None


class Bot:
    def __init__(self, telegram, sheets, model, directory, owner, provisioner=None, event_writes=None,
                 inbox_writes=None, *, source_bot_id=None, original_archive=None, typing=None, live_progress=None):
        self.telegram = telegram
        self.typing = typing
        self.live_progress = live_progress
        self._active_progress = None
        self.sheets = sheets
        self.model = model
        self.directory = directory
        self.owner = owner
        self.source_bot_id = source_bot_id
        self.original_archive = original_archive
        self.provisioner = provisioner
        self.agent_name = "eRex"
        self.diary_reviewer = None
        self.question_reviewer = None
        self.diary_audits = None
        self.diary_learning = None
        self.diary_replay_enabled = False
        self.replay_reply = None
        self.diary_recovery = False
        self.groups = None
        self.quiet_groups = None
        self.coaching = None
        self.pilot_orders = None
        self.demo_checkout = None
        self.voice_check = None
        self.operations = None
        self.personal_health = None
        self.personal_snapshot = None
        self.rx_acceptance = None
        self.jar_conversation = None
        self.ai_quota = None
        self.rules = None
        self.free_start = False
        self.pilot_users = None
        self.google_accounts = {}
        self.bound_sheets = {}
        self.bound_rules = None
        self.owner_voice_probe = None
        self.instructions = "\n\n".join(
            (ROOT / "tracking" / name).read_text(encoding="utf-8") for name in TELEGRAM_PROMPT_FILES
        )
        self.db = sqlite3.connect(directory / "bot.sqlite")
        self.db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS receipts (id INTEGER PRIMARY KEY, received TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS replay_sends (source_message_id INTEGER PRIMARY KEY)")
        self.db.execute("CREATE TABLE IF NOT EXISTS bound_bases (user INTEGER PRIMARY KEY, spreadsheet TEXT UNIQUE)")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS owner_voice_probes (
                digest TEXT PRIMARY KEY, origin TEXT NOT NULL UNIQUE, spreadsheet TEXT NOT NULL
            )
        """)
        self.db.commit()
        self.event_writes = event_writes if event_writes is not None else EventWrites(self.db)
        self.inbox_writes = inbox_writes if inbox_writes is not None else InboxWrites(self.db)

    def bind_telegram_sources(self, bot_id, mode=None):
        """Pin polling state to one bot. Existing workers keep their historical ID format."""
        if type(bot_id) is not int or not 0 < bot_id < 10**18 or mode not in {None, "bot", "legacy"}:
            raise ProviderError("Telegram", "invalid source namespace")
        saved = self.get("telegram_source_identity")
        if saved is not None:
            if saved["bot"] != bot_id or (mode is not None and mode != saved["mode"]):
                raise ProviderError("Telegram", "volume belongs to a different bot or source namespace")
            mode = saved["mode"]
        else:
            # An old poller can have an interrupted first update without an offset yet.
            old_poll = self.get("offset") is not None or self.db.execute("SELECT 1 FROM receipts LIMIT 1").fetchone()
            if old_poll and mode == "bot":
                raise ProviderError("Telegram", "use a fresh volume for a new source namespace")
            mode = mode or ("legacy" if old_poll else "bot")
            self.put("telegram_source_identity", {"bot": bot_id, "mode": mode})
        self.source_bot_id = bot_id if mode == "bot" else None

    def source_scope(self, chat):
        # The leading zero cannot occur in a decimal Telegram ID. A fixed-width
        # chat suffix keeps pairs unique and compatible with existing Sheets formulas.
        if type(chat) is not int or not 0 < abs(chat) < 10**18:
            raise ValueError("invalid Telegram chat ID")
        return str(abs(chat)) if self.source_bot_id is None else f"0{self.source_bot_id}{abs(chat):018d}"

    def source_id(self, chat, message_id):
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("invalid Telegram message ID")
        kind = "tg" if chat > 0 else "tgg"
        return f"{kind}-{self.source_scope(chat)}-{message_id}"

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, json.dumps(value)))

    def receive(self, updates):
        with self.db:
            stamp = dt.datetime.now(MOSCOW).isoformat()
            self.db.executemany("INSERT OR IGNORE INTO receipts VALUES (?, ?)",
                                [(update["update_id"], stamp) for update in updates])

    def run(self, *, personal_since=None, personal_test_text=None):
        if personal_since is not None and self.live_progress is not None:
            from .personal_intake import PersonalIntake

            with PersonalIntake(self, personal_since, personal_test_text, retryable) as intake:
                return self._run_updates(personal_since, personal_test_text, intake)
        return self._run_updates(personal_since, personal_test_text, None)

    def _run_updates(self, personal_since, personal_test_text, intake):
        first_poll = True
        retry_used = False
        update_types = ["message"] + (UPDATE_TYPES if self.groups is not None else [])
        if self.quiet_groups is not None:
            update_types.append("edited_message")
        if self.demo_checkout is not None or self.rx_acceptance is not None:
            update_types.append("callback_query")
        while True:
            try:
                if intake is not None and intake.failure is not None:
                    raise intake.failure
                if self.groups is not None:
                    self.groups.sync_group_faces()
                if self.coaching is not None:
                    self.coaching.send_due(dt.datetime.now(MOSCOW))
                if self.operations is not None:
                    try:
                        self.operations.run_daily(dt.datetime.now(MOSCOW))
                    except (OSError, sqlite3.Error, RuntimeError) as error:
                        logging.warning("Локальная резервная копия RX: %s", type(error).__name__)
                if self.personal_snapshot is not None:
                    self.personal_snapshot.run_daily(dt.datetime.now(MOSCOW))
                offset = self.get("offset", 0)
                self.reconcile_inbox(offset)
                self.reconcile_events(offset)
                if self.diary_audits is not None:
                    for update_id, phase, job in self.diary_audits.pending(offset):
                        context = (self.resume_progress(update_id, job.get("chat")) if phase in {"ready", "repair"}
                                   else nullcontext())
                        with context:
                            self.resume_diary_audit(update_id, phase, job)
                if self.quiet_groups is not None:
                    self.quiet_groups.process(offset)
                if self.operations is not None:
                    try:
                        self.operations.check_alerts(dt.datetime.now(MOSCOW))
                    except (OSError, sqlite3.Error) as error:
                        logging.warning("Проверка состояния RX: %s", type(error).__name__)
                updates = intake.take(self.db) if intake is not None else self.telegram.api("getUpdates", {
                    "offset": offset, "timeout": 25, "allowed_updates": update_types,
                })
                if self.operations is not None:
                    self.operations.last_poll = dt.datetime.now(MOSCOW)
                if first_poll and intake is None:
                    logging.info("Telegram API: опрос обновлений подтверждён")
                    first_poll = False
                if intake is None:
                    self.receive(updates)
                    if self.live_progress is not None and len(updates) > 1:
                        for update in updates:
                            if personal_since is None or self.accepts_personal_update(
                                    update, personal_since, personal_test_text):
                                self.begin_progress(update)
                for update in updates:
                    update_id = update["update_id"]
                    try:
                        if personal_since is None or self.accepts_personal_update(
                                update, personal_since, personal_test_text):
                            self.process_update(update)
                    except RecipientUnavailable as error:
                        callback = update.get("callback_query", {})
                        message = callback.get("message", update.get("message", {}))
                        chat = message.get("chat", {})
                        sender = callback.get("from", message.get("from", {}))
                        if chat.get("type") != "private" or chat.get("id") != error.chat_id or sender.get("id") != error.chat_id:
                            raise
                        logging.warning("Telegram: адресат больше не принимает личные ответы")
                    with self.db:
                        if intake is None:
                            self.db.execute("INSERT OR REPLACE INTO state VALUES ('offset', ?)", (str(update_id + 1),))
                        else:
                            intake.complete(self.db, update_id)
                        self.db.execute("DELETE FROM receipts WHERE id = ?", (update_id,))
                retry_used = False
            except (TelegramAccessRevoked, TelegramPollConflict):
                raise
            except ProviderError as error:
                if intake is not None and intake.failure is not None:
                    raise intake.failure
                logging.warning("%s", error)
                if personal_since is not None:
                    if retry_used or not retryable(error):
                        raise
                    retry_used = True
                time.sleep(max(20, error.retry_after) if isinstance(error, TelegramFloodWait) else 20)
            except Exception as error:
                if personal_since is not None:
                    raise
                logging.error("Обработка прервана: %s", type(error).__name__)
                time.sleep(30)

    def accepts_personal_update(self, update, since, test_text=None, *, connection=None):
        message = update.get("message", {})
        if (test_text is None and self.jar_conversation is not None
                and self.jar_conversation.code(message, connection=connection)):
            sent = message.get("date")
            return type(sent) is int and sent >= since
        return accepts_personal_message(self.owner, message, since, test_text)

    def feedback_chat(self, update, *, connection=None):
        message = update.get("message", {})
        if self.jar_conversation is not None and self.jar_conversation.code(message, connection=connection):
            return None
        if diary_replay.command(message):
            return None
        chat = message.get("chat", {})
        author = message.get("from", {})
        user = author.get("id")
        if (chat.get("type") == "private" and type(user) is int
                and user > 0 and chat.get("id") == user and not author.get("is_bot")
                and any(message.get(key) for key in ("text", "caption", "voice", "audio", "photo", "document",
                                                      "video", "video_note", "sticker", "animation"))
                and (user == self.owner or user in self.bound_sheets or self.pilot_allowed(user))):
            return user
        return None

    def begin_progress(self, update, *, connection=None):
        if self.live_progress is not None and (chat := self.feedback_chat(update, connection=connection)) is not None:
            message = update["message"]
            self.live_progress.ack(update["update_id"], chat, message.get("message_thread_id"),
                                   source_id=message.get("message_id"))
            return chat
        return None

    def process_update(self, update):
        message = update.get("message", {})
        if self.jar_conversation is not None and (code := self.jar_conversation.code(message)):
            return self.jar_conversation.handle(message, code)
        if diary_replay.command(message):
            return diary_replay.respond(self, update)
        if diary_replay.command(update.get("edited_message", {})):
            return
        chat = self.feedback_chat(update)
        if chat is None:
            return self.route_update(update)
        message = update["message"]
        thread = message.get("message_thread_id")
        with self.show_progress(update["update_id"], chat, thread, message.get("message_id")):
            with self.typing(chat, thread) if self.typing is not None else nullcontext():
                return self.route_update(update)

    @contextmanager
    def show_progress(self, update_id, chat, thread, source_id):
        if self.live_progress is None:
            yield
            return
        with self.live_progress.open(update_id, chat, thread, source_id=source_id) as card:
            self._active_progress = (update_id, chat, card)
            try:
                with self.telegram.before_reply(chat, card.finish, thread):
                    yield
            finally:
                self._active_progress = None

    def resume_progress(self, update_id, chat):
        if self.live_progress is not None:
            binding = self.live_progress.pending(chat, update_id)
            if binding is not None:
                return self.show_progress(update_id, chat, *binding)
        return nullcontext()

    def progress_stage(self, update_id, chat, label, detail=""):
        active = self._active_progress
        if active and active[:2] == (update_id, chat):
            active[2].stage(label, detail)

    def pause_progress(self, update_id, chat, *, reason=None, stage=None, final=False):
        active = self._active_progress
        if active and active[:2] == (update_id, chat):
            active[2].pause(reason, stage=stage, final=final)

    def route_update(self, update):
        update_id = update["update_id"]
        (saved_at,) = self.db.execute("SELECT received FROM receipts WHERE id = ?", (update_id,)).fetchone()
        received = dt.datetime.fromisoformat(saved_at)
        if "edited_message" in update:
            if self.quiet_groups is not None:
                self.quiet_groups.receive(update_id, update["edited_message"], received, edited=True)
            return
        message = update.get("message", {})
        if self.is_owner_voice_probe(message):
            self.process_private(update_id, message, received)
            return
        if self.rx_acceptance is not None and self.rx_acceptance.process(update):
            return
        if self.demo_checkout is not None and "callback_query" in update:
            if self.demo_checkout.callback(update["callback_query"], received):
                return
        if message.get("chat", {}).get("type") == "private":
            if practice_private_group_message(self.quiet_groups, update_id, message, received):
                return
            user = message.get("from", {}).get("id")
            if (self.quiet_groups is not None and type(user) is int and user > 0
                    and message["chat"].get("id") == user
                    and (self.quiet_groups.private_command(
                        update_id, user, message.get("text") or "", original=not any(message.get(field)
                        for field in ("forward_origin", "forward_date", "via_bot", "sender_chat")))
                         or self.quiet_groups.answer(update_id, user, message))):
                return
            if self.groups is None or not self.groups.private_history(message):
                self.process_private(update_id, message, received)
            return
        if self.quiet_groups is not None:
            self.quiet_groups.receive(update_id, message, received)
        if self.groups is not None:
            try:
                self.groups.handle(update)
            except ProviderError as error:
                if error.provider != "Telegram" or error.status != 400:
                    raise
                logging.warning("Отчёт RX: Telegram отклонил устаревший запрос или сообщение")

    def process_private(self, update_id, message, received):
        user = message.get("from", {}).get("id")
        if type(user) is not int or user <= 0 or message["chat"].get("id") != user:
            return
        tracked = self.diary_audits is not None and user == self.owner
        has_media = self.private_media_kind(message) != "text"
        if tracked and has_media:
            if self._active_progress is None:
                self.acknowledge_private(update_id, user, MEDIA_RECEIVED)
            else:
                self.progress_stage(update_id, user, "Получила вложение…")
        waiting = self.inbox_writes.waiting(user)
        if not waiting or message.get("text") in {"/status", "/pilot_health"}:
            try:
                self.dispatch(update_id, message, received)
            except InboxPending:
                pass
            except (TelegramAccessRevoked, TelegramPollConflict, TelegramFloodWait, RecipientUnavailable):
                raise
            except (OSError, ProviderError) as error:
                if not tracked:
                    raise
                if self.diary_audits.get(update_id) is not None:
                    # An audited delivery already has its own recovery state.
                    raise
                if not (isinstance(error, OSError) or retryable(error)):
                    self.inbox_writes.defer(update_id, user, message, received)
                    self.unanswered_private(update_id, message, self.private_failure_stage(error))
                    self.inbox_writes.park(update_id)
                    return
            else:
                if tracked:
                    self.check_private_outcome(update_id, message)
                return
        self.inbox_writes.defer(update_id, user, message, received)
        if self._active_progress is not None:
            self.pause_progress(update_id, user)
        elif tracked:
            self.acknowledge_private(update_id, user, INBOX_WAIT)
        elif not waiting:
            try:
                self.telegram.message(user, INBOX_WAIT)
            except ProviderError:
                logging.warning("Входящие RX: уведомление об ожидании не доставлено")

    @staticmethod
    def private_media_kind(message):
        return next((kind for kind in ("photo", "document", "voice", "audio", "video", "animation", "sticker")
                     if message.get(kind)), "text")

    def acknowledge_private(self, update_id, user, text):
        if not self.inbox_writes.claim_acknowledgement(update_id):
            return
        try:
            self.telegram.message(user, text)
        except (TelegramAccessRevoked, TelegramPollConflict, RecipientUnavailable):
            raise
        except TelegramFloodWait:
            # Telegram explicitly rejected the send, so its replay is safe.
            self.inbox_writes.forget_acknowledgement(update_id)
        except ProviderError as error:
            # Without a receipt the send may have happened. The final reply is
            # independent of this acknowledgement.
            logging.warning("Входящие Катрин: квитанция приёма не подтверждена, статус=%s", error.status)

    def check_private_outcome(self, update_id, message):
        text = message.get("text") or ""
        if (text in {"/status", "/start", "/originals", "/original"} or text.startswith("/original ")
                or text.strip().casefold() == "/record"):
            return  # These commands send their own operational responses.
        response = self.get("response") or {}
        confirmed = response.get("update") == update_id and response.get("sent")
        if self.diary_audits.get(update_id) is None and not confirmed:
            stage = "ответ на вложение" if self.private_media_kind(message) != "text" else "ответ на сообщение"
            self.unanswered_private(update_id, message, stage)

    @staticmethod
    def private_failure_stage(error):
        if isinstance(error, OSError) or error.provider == "Telegram media":
            return "получение вложения"
        if error.provider in {"Google Sheets", "Apps Script", "Входящие RX"}:
            return "чтение или запись БАЗЫ"
        return "подготовка ответа"

    def unanswered_private(self, update_id, message, stage):
        chat = message["chat"]["id"]
        origin = self.source_id(chat, message["message_id"])
        try:
            saved = inbox_index(self.sheets, origin) is not None
        except ProviderError:
            saved = False
        guidance = ""
        if self.diary_reviewer is not None:
            try:
                guidance = self.diary_reviewer.advise_missing_reply(self.private_media_kind(message), saved, stage)
            except ProviderError as error:
                report_review_failure(update_id, "missing_reply", error)
        if self.diary_audits.get(update_id) is None:
            self.fail_diary_audit(update_id, {"chat": chat, "origin": origin, "unanswered": True,
                                            "source_saved": saved}, stage, guidance)

    def reconcile_inbox(self, offset):
        now = int(time.time())
        for update_id, user, received, payload in self.inbox_writes.due(offset, now):
            self.inbox_writes.postpone(update_id, now + 120)
            message = json.loads(payload)
            tracked = self.diary_audits is not None and user == self.owner
            try:
                needs_pilot_setup = self.free_start and user != self.owner and self.pilot_allowed(user)
                if not needs_pilot_setup and self.registered_sheet(user) is None:
                    raise InboxPending()
                with self.resume_progress(update_id, user):
                    self.dispatch(update_id, message, dt.datetime.fromisoformat(received), recovering=True)
            except (TelegramAccessRevoked, TelegramPollConflict, TelegramFloodWait):
                raise
            except (OSError, ProviderError) as error:
                if isinstance(error, RecipientUnavailable) and error.chat_id == user:
                    self.inbox_writes.finish(update_id)
                elif isinstance(error, OSError) and not tracked:
                    raise
                elif tracked and self.inbox_writes.recovery_exhausted(update_id, PRIVATE_INBOX_ATTEMPTS):
                    self.unanswered_private(update_id, message, self.private_failure_stage(error))
                    self.inbox_writes.park(update_id)
                elif not isinstance(error, InboxPending):
                    logging.warning("Входящие RX: обработка отложена")
                continue
            if tracked:
                self.check_private_outcome(update_id, message)
            self.inbox_writes.finish(update_id)

    def pilot_allowed(self, user):
        return self.provisioner is not None and (self.pilot_users is None or user in self.pilot_users)

    def registered_sheet(self, user):
        if user == self.owner:
            return self.sheets
        if self.bound_profile(user):
            return self.bound_sheets.get(user)
        if not self.pilot_allowed(user):
            return None
        database = self.participant_directory(user) / "bot.sqlite"
        if not database.is_file():
            return None
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            saved = connection.execute("SELECT value FROM state WHERE key = 'files'").fetchone()
        finally:
            connection.close()
        state = json.loads(saved[0]) if saved else None
        if state and state.get("ready"):
            if state.get("external"):
                return self.external_sheet(user, state)
            return Sheets(state["base"], session=self.provisioner.session)
        return None

    def participant_directory(self, user):
        return self.directory if user == self.owner else self.directory / "participants" / str(user)

    def bound_profile(self, user):
        return self.db.execute("SELECT 1 FROM bound_bases WHERE user=?", (user,)).fetchone() is not None

    def install_bound_sheets(self, sheets, rules):
        with self.db:
            for user, sheet in sheets.items():
                current = self.db.execute("SELECT spreadsheet FROM bound_bases WHERE user=?", (user,)).fetchone()
                if current and current[0] != sheet.spreadsheet_id:
                    raise ProviderError("RX", "bound spreadsheet changed")
                if not current and (self.participant_directory(user) / "bot.sqlite").exists():
                    raise ProviderError("RX", "profile already has a journal")
                self.db.execute("INSERT INTO bound_bases VALUES (?,?) ON CONFLICT(user) DO NOTHING",
                                (user, sheet.spreadsheet_id))
        self.bound_sheets = sheets
        self.bound_rules = rules

    def configure_owner_voice_probe(self, raw):
        probe = json.loads(raw)
        if not isinstance(probe, dict) or set(probe) != {"profile", "sha256"}:
            raise ValueError("invalid owner voice probe settings")
        profile, digest = probe["profile"], probe["sha256"]
        if (type(profile) is not int or profile not in self.bound_sheets or
                not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("owner voice probe requires an existing private bound base and a SHA-256")
        self.owner_voice_probe = self.bound_sheets[profile], digest

    def is_owner_voice_probe(self, message):
        chat = message.get("chat", {})
        return (chat.get("type") == "private" and chat.get("id") == self.owner
                and message.get("from", {}).get("id") == self.owner
                and message.get("caption") == OWNER_VOICE_PROBE_CAPTION)

    def handle_owner_voice_probe(self, update_id, message, received):
        media, mime, suffix = attachment(message)
        if self.owner_voice_probe is None or "voice" not in message or mime != "audio/ogg":
            self.telegram.message(self.owner, "Контрольный маршрут недоступен для этого вложения.")
            return
        sheet, digest = self.owner_voice_probe
        origin = self.source_id(self.owner, message["message_id"])
        route = self.db.execute("SELECT origin, spreadsheet FROM owner_voice_probes WHERE digest=?", (digest,)).fetchone()
        if route is not None and route != (origin, sheet.spreadsheet_id):
            self.telegram.message(self.owner, "Этот контрольный файл уже получен. Используй подтверждение первого сообщения.")
            return
        directory = self.directory / "owner-voice-probe"
        directory.mkdir(exist_ok=True)
        try:
            verify_ledger_schema(sheet)
            self.save_receipt_file(origin, suffix, media, directory=directory, expected_digest=digest)
        except ProviderError as error:
            if error.status in {"digest mismatch", "invalid ogg", "size", 400, 404} and error.provider == "Telegram media":
                self.telegram.message(self.owner, "Байты контрольного голосового не подтверждены.")
                return
            raise InboxPending() from None
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO owner_voice_probes VALUES (?,?,?)",
                            (digest, origin, sheet.spreadsheet_id))
        participant = Bot(self.telegram, sheet, self.model, directory, self.owner,
                          event_writes=self.event_writes, inbox_writes=self.inbox_writes,
                          source_bot_id=self.source_bot_id, original_archive=self.original_archive)
        participant.rules = self.bound_rules
        participant.agent_name = self.agent_name
        participant.ai_quota = self.ai_quota
        participant._active_progress = self._active_progress
        try:
            participant.handle(update_id, {key: value for key, value in message.items() if key != "caption"}, received)
        finally:
            participant.db.close()

    def handle_bound(self, update_id, message, received, user):
        sheet = self.bound_sheets.get(user)
        text = (message.get("text") or "").strip()
        if sheet is None:
            if text == "/status":
                self.telegram.message(user, "Привязка контрольной «БАЗЫ» отключена.")
            return
        try:
            verify_ledger_schema(sheet)
            if text == "/status":
                revision, _, _ = self.bound_rules.read(sheet)
        except ProviderError:
            if text in {"/status", "/start"}:
                self.telegram.message(user, "Контрольную «БАЗУ» пока не удалось подтвердить.")
                return
            raise InboxPending() from None
        if text == "/status":
            fingerprint = sha256(sheet.spreadsheet_id.encode()).hexdigest()[:12]
            self.telegram.message(user, f"Контрольная «БАЗА» подключена. Код файла {fingerprint}, "
                                  f"правила {revision[:12]}.")
            return
        directory = self.participant_directory(user)
        directory.mkdir(parents=True, exist_ok=True)
        participant = Bot(self.telegram, sheet, self.model, directory, user,
                          event_writes=self.event_writes, inbox_writes=self.inbox_writes,
                          source_bot_id=self.source_bot_id, original_archive=self.original_archive)
        participant.agent_name = self.agent_name
        participant.ai_quota = self.ai_quota
        participant.rules = self.bound_rules
        self.configure_participant_questions(participant)
        try:
            participant.handle(update_id, message, received)
        finally:
            participant.db.close()

    def configure_participant_questions(self, participant):
        participant._active_progress = self._active_progress
        participant.question_reviewer = self.question_reviewer or self.diary_reviewer
        if participant.question_reviewer is not None:
            participant.diary_audits = self.diary_audits

    def resume_diary_audit(self, update_id, phase, job):
        # The poller's queue is shared. Only the original profile can reopen a
        # pending question, with the same verified workbook and private state.
        user = job.get("chat")
        if job.get("question_base") and user == self.owner and (
                self.sheets is None or self.sheets.spreadsheet_id != job["question_base"]):
            self.diary_audits.save(update_id, "done", {})
            return
        if not job.get("question_base") or user == self.owner:
            self.advance_diary_audit(update_id, phase, job)
            return
        try:
            sheets = self.registered_sheet(user)
        except ProviderError:
            logging.warning("Дневник: ожидается повторное подтверждение доступа к личной БАЗЕ")
            return
        if sheets is None or sheets.spreadsheet_id != job["question_base"]:
            self.diary_audits.save(update_id, "done", {})
            return
        participant = Bot(self.telegram, sheets, self.model, self.participant_directory(user), user,
                          event_writes=self.event_writes, inbox_writes=self.inbox_writes,
                          source_bot_id=self.source_bot_id)
        try:
            self.configure_participant_questions(participant)
            participant.ai_quota = self.ai_quota
            participant.advance_diary_audit(update_id, phase, job)
        finally:
            participant.db.close()

    def dispatch(self, update_id, message, received, *, recovering=False):
        user = message.get("from", {}).get("id")
        if type(user) is not int or user <= 0 or message["chat"].get("id") != user:
            return
        if self.is_owner_voice_probe(message):
            self.handle_owner_voice_probe(update_id, message, received)
            return
        if self.free_start and self.provisioner is not None and (user == self.owner or self.bound_profile(user)):
            sheet = self.sheets if user == self.owner else self.bound_sheets.get(user)
            files = {"base": sheet.spreadsheet_id, "ready": True, "external": True} if sheet is not None else None
            if self.base_command(user, message.get("text") or "", files):
                return
        if self.bound_profile(user):
            self.handle_bound(update_id, message, received, user)
            return
        if self.voice_check is not None and self.voice_check.handle(user, message):
            return
        if self.demo_checkout is not None and self.demo_checkout.message(user, message.get("text", ""), received):
            return
        if self.coaching is not None and self.coaching.handle(update_id, user, message, received):
            return
        if self.operations is not None and self.operations.handle(update_id, user, message, received):
            return
        if self.pilot_orders is not None and self.pilot_orders.handle(update_id, user, message, received):
            return
        if user == self.owner:
            self.handle(update_id, message, received)
        elif self.pilot_allowed(user):
            directory = self.participant_directory(user)
            directory.mkdir(parents=True, exist_ok=True)
            bot = Bot(self.telegram, None, self.model, directory, user,
                      event_writes=self.event_writes, inbox_writes=self.inbox_writes,
                      source_bot_id=self.source_bot_id, original_archive=self.original_archive)
            bot.ai_quota = self.ai_quota
            bot.agent_name = self.agent_name
            bot.rules = self.rules
            self.configure_participant_questions(bot)
            try:
                files = bot.get("files")
                existing = bool(files and files.get("ready"))
                text = (message.get("text") or "").strip()
                start = text.partition(" ")[0] == "/start"
                if self.free_start and self.base_command(user, text, files, participant=bot):
                    return
                if self.free_start and not existing:
                    if text == "/start bind" and not files:
                        self.telegram.message(user, "Для привязки своего дневника пришли /bind_base и ID БАЗЫ. "
                                              "Нужен подтверждённый Google-аккаунт владельца.")
                        return
                    if start and not bot.get("free_start"):
                        bot.put("free_start", True)
                    elif not bot.get("free_start"):
                        bot.telegram.message(user, f"Привет, я {self.agent_name}. Для нового частного дневника нажми "
                                             "/start. Если у тебя уже есть совместимая БАЗА, пришли /bind_base и её ID.")
                        return
                try:
                    if existing and files.get("external"):
                        bot.sheets = self.external_sheet(user, files)
                    else:
                        bot.sheets = self.provisioner.provision(files, lambda state: bot.put("files", state))
                    if self.free_start and start:
                        verify_ledger_schema(bot.sheets)
                except ProviderError as error:
                    if existing and files.get("external") and not retryable(error):
                        self.telegram.message(user, "Доступ к привязанной «БАЗЕ» не подтверждён.")
                        return
                    if self.free_start:
                        logging.warning("Бесплатное подключение RX: %s", error)
                        raise InboxPending() from None
                    if recovering:
                        raise
                    logging.warning("Подключение RX: %s", error)
                    bot.telegram.message(user, "Подготовка «БАЗЫ» пока не завершилась. Пришли сообщение ещё раз позже.")
                    return
                if self.free_start and start:
                    ready = "Твоя «БАЗА» подключена." if existing else "Твоя частная «БАЗА» готова."
                    link = " Доступ к дневнику — /base, к своему Face — /face."
                    practice = ' Например, напиши «Хочу отмечать прогулки каждый день».' if self.agent_name == "Катрин" else ""
                    bot.telegram.message(user, f"Привет, я {self.agent_name}. {ready} Что будем отмечать?" + practice + link)
                    return
                bot.handle(update_id, message, received)
            finally:
                bot.db.close()
        elif message.get("text") == "/status":
            self.telegram.message(user, f"Этот дневник {self.agent_name} привязан к другому Telegram-профилю.")
        elif any(message.get(kind) for kind in ("voice", "audio", "document", "photo")):
            reply = "У этого профиля пока нет подключённой личной «БАЗЫ». Вложение осталось в чате Telegram."
            if self.demo_checkout is not None:
                reply += " Проверить передачу учебного голосового можно через /voice_check."
            self.telegram.message(user, reply)

    def external_sheet(self, user, files):
        email = self.google_accounts.get(user)
        if email is None:
            raise ProviderError("RX pilot", "Google identity no longer verified")
        return self.provisioner.external_base(files["base"], email)

    def base_command(self, user, text, files, *, participant=None):
        command, _, argument = text.strip().partition(" ")
        if command not in {"/base", "/bind_base", "/face"}:
            return False
        email = self.google_accounts.get(user)
        ready = files and files.get("ready")
        links = []
        if email is None:
            response = ("Для доступа к файлам нужен подтверждённый Google-аккаунт. "
                        "Попроси ведущего пилота связать твой профиль Telegram с твоим Google-аккаунтом.")
        elif command == "/bind_base" and (files or participant is None):
            response = "В этом профиле уже начато подключение «БАЗЫ». Текущий файл доступен через /base."
        elif command == "/bind_base" and not FILE_ID.fullmatch(argument):
            response = "Укажи ID своей совместимой таблицы после /bind_base."
        elif command in {"/base", "/face"} and not ready:
            response = "Сначала подключи личную «БАЗУ» через /start или /bind_base."
        else:
            try:
                if command == "/bind_base":
                    sheet = self.provisioner.external_base(argument, email)
                    verify_ledger_schema(sheet)
                    if self.rules is not None:
                        self.rules.read(sheet)
                    files = {"ready": True, "base": sheet.spreadsheet_id, "external": True}
                    participant.put("files", files)
                elif command == "/face":
                    links = self.provisioner.personal_faces(files, email)
                elif files.get("external"):
                    self.external_sheet(user, files)
                else:
                    self.provisioner.share_managed_base(files, email)
            except ProviderError as error:
                if retryable(error):
                    raise InboxPending() from None
                response = "Доступ к файлу через Google не подтверждён. Проверь выбранный аккаунт и настройки доступа."
            else:
                if command == "/face":
                    response = ("Доступный Face пока не найден. Проверь назначение на вкладке Faces. Для файла "
                                "другого владельца нужны подтверждённая пара и адресный доступ в Google.")
                else:
                    response = f"Твоя «БАЗА» для своего ИИ — https://docs.google.com/spreadsheets/d/{files['base']}/edit"
                    if command == "/bind_base":
                        response += "\nЧто будем отмечать? Свой Face можно открыть через /face."
        if links:
            for link in links:
                self.telegram.message(user, "Твой Face — " + link)
        else:
            self.telegram.message(user, response)
        return True

    def capture(self, origin, received, source, text, file_ref):
        row = [origin, sheets_timestamp(received), source, text, file_ref, "", "", ""]
        return self.inbox_writes.capture(self.sheets, row)

    def save_receipt_file(self, origin, suffix, media, *, directory=None, expected_digest=None):
        directory = self.directory if directory is None else directory
        final = directory / f"{origin}{suffix}"
        if not final.exists():
            payload = self.telegram.media(media["file_id"], media.get("file_size"))
            if suffix == ".ogg" and generic_ogg_file(media) and not ogg_audio_header(payload):
                raise ProviderError("Telegram media", "invalid ogg")
            if (media.get("file_name") and media_mime(media) in {"", "application/octet-stream"}
                    and not image_file_matches(payload, suffix)):
                raise ProviderError("Telegram media", "invalid image")
            if expected_digest and sha256(payload).hexdigest() != expected_digest:
                raise ProviderError("Telegram media", "digest mismatch")
            fd, name = tempfile.mkstemp(dir=directory, prefix=".attachment-")
            temp = Path(name)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                temp.replace(final)
            finally:
                temp.unlink(missing_ok=True)
        elif expected_digest and sha256(final.read_bytes()).hexdigest() != expected_digest:
            raise ProviderError("Telegram media", "digest mismatch")
        return final

    def originals(self, message, text):
        chat = message["chat"]["id"]
        # Imported RX archives are grouped by their verified owner, including group voice.
        archive = self.original_archive / str(chat) if self.original_archive is not None else None
        directories = [self.directory] if archive is None else [self.directory, archive]
        scopes = {self.source_scope(chat), str(chat)}
        if text == "/originals":
            files = {}
            for directory in directories:
                for file in directory.glob("tg*-*"):
                    ref = ORIGINAL_REF.fullmatch(file.name)
                    if ((ref and ref[1] in scopes) or GROUP_ORIGINAL_REF.fullmatch(file.name)) and file.is_file():
                        files.setdefault(file.name, file.stat().st_mtime_ns)
            names = sorted(files, key=files.get, reverse=True)[:10]
            reply = ("Обращение за файлом: /original имя_файла\n" + "\n".join(names)
                     if names else "Сохранённых оригиналов пока нет.")
            self.telegram.message(chat, reply)
            return
        ref = text.removeprefix("/original").strip()
        if not ref:
            reply = message.get("reply_to_message") or {}
            origin = self.own_reply(chat, reply)
            _, _, suffix = attachment(reply)
            if origin and suffix:
                ref = f"{origin}{suffix}"
            else:
                self.telegram.message(chat, "Ответь /original на своё вложение или выбери имя в /originals.")
                return
        valid = ORIGINAL_REF.fullmatch(ref)
        if (valid and valid[1] in scopes) or GROUP_ORIGINAL_REF.fullmatch(ref):
            file = self.directory / ref
            if not file.is_file() and archive is not None:
                file = archive / ref
            if not file.is_file() and chat == self.owner and ref.endswith(".ogg"):
                known_probe = self.db.execute("SELECT 1 FROM owner_voice_probes WHERE origin=?",
                                              (file.stem,)).fetchone()
                if known_probe is not None:
                    file = self.directory / "owner-voice-probe" / ref
            if file.is_file():
                with file.open("rb") as stream:
                    self.telegram.api("sendDocument", {"chat_id": chat}, files={"document": (file.name, stream)})
                return
        self.telegram.message(chat, "Оригинал с таким именем не найден.")

    def own_reply(self, chat, reply):
        message_id = reply.get("message_id")
        if reply.get("from", {}).get("id") == chat and type(message_id) is int and message_id > 0:
            return self.source_id(chat, message_id)
        return None

    def manual_record(self, update_id, message, origin, received, text):
        chat = message["chat"]["id"]
        previous = self.get("question")
        try:
            reply = message.get("reply_to_message") or {}
            if reply:
                parent = self.own_reply(chat, reply)
                if not parent or inbox_index(self.sheets, parent) is None:
                    raise Clarification("Ответь на своё сохранённое исходное сообщение или отправь /record отдельно.")
                origin = parent
                if previous and previous["origin"] == parent:
                    received = dt.datetime.fromisoformat(previous["received"])
                    previous = None
                elif type(reply.get("date")) is int:
                    received = dt.datetime.fromtimestamp(reply["date"], MOSCOW)
            actions = action_catalog(self.sheets.read("'Действия'!A2:G"))
            event = parse_manual(text, actions)
            self.stage_records(update_id, chat, [event], origin, received, actions, previous)
        except Clarification as error:
            self.reply(update_id, chat, str(error), self.get("question"))

    def stage_records(self, update_id, chat, events, origin, received, actions, previous, *, rules_revision=None):
        batch = self.record_batch(update_id, chat, events, origin, received, actions, previous, rules_revision)
        self.stage_batch(batch)

    def record_batch(self, update_id, chat, events, origin, received, actions, previous, rules_revision, *, source_text=""):
        weights = self.sheets.read("'Действия'!I2")
        rows, fallback = ledger_rows(events, origin, received, actions, weights[0][0] if weights else None,
                                     source_text=source_text)
        if not rows:
            raise Clarification("Уточни, какой факт нужно учесть.")
        return EventWrite(chat, origin, update_id, self.sheets.spreadsheet_id, rows, fallback, previous,
                          rules_revision=rules_revision)

    def stage_batch(self, batch):
        if self.event_writes.stage(batch):
            self.answer_event(batch)
        else:
            self.reply(batch.update_id, batch.user, EVENT_UNCONFIRMED, batch.question)

    def allow_model(self):
        if self.model is None:
            return MODEL_UNAVAILABLE
        if self.ai_quota is not None and not self.ai_quota.take(dt.datetime.now(MOSCOW)):
            return MODEL_LIMIT
        return None

    def handle_diary_feedback(self, update_id, message, text):
        if (self.diary_learning is None or message["chat"]["id"] != self.owner
                or message.get("forward_origin")):
            return False
        response = self.diary_learning.handle(update_id, message, text)
        if response is None:
            return False
        receipt = self.reply(update_id, self.owner, response, self.get("question"))
        if (isinstance(receipt, dict) and receipt.get("chat", {}).get("id") == self.owner
                and type(receipt.get("message_id")) is int and receipt["message_id"] > 0
                and response.startswith(("Исправила запись", "Отменила поправку"))):
            self.diary_learning.remember_reply(receipt["message_id"], self.source_id(self.owner, message["message_id"]))
        return True

    def handle(self, update_id, message, received):
        chat = message["chat"]["id"]
        text = message.get("text") or message.get("caption") or ""
        if message.get("text") == "/status":
            status = "Telegram подключён. «БАЗА» пока не подключена."
            if self.sheets is not None:
                try:
                    verify_ledger_schema(self.sheets)
                except ProviderError:
                    status = "Telegram подключён. Проверить доступ к «БАЗЕ» или её схему сейчас не удалось."
                else:
                    status = "Telegram подключён. Читаю «БАЗУ», заголовки совпадают со схемой Rich."
            if self.personal_health is not None:
                status += "\n" + self.personal_health.summary(self.db)
            if self.personal_snapshot is not None:
                date = self.personal_snapshot.date
                backup = date.strftime("%d.%m.%Y") if date else "ожидаю проверку"
                status += f"\nЛокальный снимок на томе — {backup}."
            self.telegram.message(chat, status)
            return
        if self.sheets is None:
            self.pause_progress(update_id, chat)
            if text == "/start":
                self.telegram.message(chat, f"Привет, я {self.agent_name}. Telegram подключён. Запись в «БАЗУ» пока недоступна.")
            else:
                self.telegram.message(chat, LEDGER_UNAVAILABLE)
            return
        if text == "/start":
            help_text = "Присылай текст, голосовое или фото чека. Можешь спросить «Что я сегодня ел?». "
            if self.agent_name == "Катрин":
                help_text = ("Привет, я Катрин. " + help_text + "Для выбора практики напиши "
                             "«Хочу отмечать прогулки каждый день». Доступ к дневнику — /base, к своему Face — /face. ")
            self.telegram.message(chat, help_text + "Подключение к «БАЗЕ» можно проверить через /status.")
            return
        if text in {"/original", "/originals"} or text.startswith("/original "):
            self.originals(message, text)
            return
        if text.strip().casefold() == "/record":
            self.telegram.message(chat, MANUAL_HELP)
            return

        origin = self.source_id(chat, message["message_id"])
        media, mime, suffix = attachment(message)
        source = ("Telegram · голосовое" if mime == "audio/ogg" else "Telegram · фото" if mime else
                  "Telegram · вложение" if self.private_media_kind(message) != "text" else "Telegram · текст")
        file_ref = f"{origin}{suffix}" if media else ""
        if mime in IMAGE_TYPES:
            self.progress_stage(update_id, chat, "Сохраняю сообщение с фото во «Входящих»")
        idx = self.capture(origin, received, source, text, file_ref)
        if self.diary_audits is not None and (audit := self.diary_audits.get(update_id)):
            phase, job = audit
            if job and (job["chat"] != chat or job.get("question_base", self.sheets.spreadsheet_id)
                        != self.sheets.spreadsheet_id):
                return
            if phase == "awaiting":
                if pending := self.event_writes.find(chat, update_id):
                    self.answer_event(pending)
                else:
                    self.stage_diary_audit(update_id, job)
            else:
                self.advance_diary_audit(update_id, phase, job)
            return
        cached = self.get("response")
        if cached and cached["update"] == update_id:
            if confirmed := cached.get("settled_origin"):
                self.event_writes.finish(chat, confirmed)
            if not (self.diary_audits is not None and cached.get("sent")):
                self.telegram.message(chat, cached["text"])
                if self.diary_audits is not None:
                    self.put("response", {**cached, "sent": True})
            return
        if cached and cached["update"] != update_id:
            self.put("response", None)
        if pending := self.event_writes.find(chat, update_id):
            self.answer_event(pending)
            return
        if self.private_media_kind(message) == "text" and self.handle_diary_feedback(update_id, message, text):
            return
        if AMOUNT_INSTRUCTION.match(message.get("text", "")):
            self.correct_quantity(update_id, message, origin, text)
            return
        if RECORD_COMMAND.match(message.get("text", "")):
            self.manual_record(update_id, message, origin, received, text)
            return
        if message.get("document") and not media:
            self.pause_progress(update_id, chat)
            self.reply(update_id, chat, "Пришли голосовое OGG или изображение JPG, PNG, WebP.", self.get("question"))
            return
        if not media and not text:
            self.pause_progress(update_id, chat)
            self.reply(update_id, chat, "Поддерживаются текст, голосовые и фото или файлы JPG, PNG и WEBP.")
            return

        self.progress_stage(update_id, chat, "Разбираю сообщение")
        original = None
        extracted = ""
        if media:
            if mime in IMAGE_TYPES:
                self.progress_stage(update_id, chat, "Открываю изображение")
            try:
                original = self.save_receipt_file(origin, suffix, media)
            except ProviderError as error:
                if error.status not in {"invalid ogg", "invalid image", "file unavailable", "size", 400, 404}:
                    raise
                try:
                    self.sheets.update(f"'{INBOX}'!E{idx}", [[""]])
                except ProviderError as update_error:
                    if self.diary_audits is None:
                        raise
                    # Some bridge versions cannot clear E. A status about the
                    # unread file remains true and must still reach the sender.
                    logging.warning("Входящие Катрин: ссылка на недоступный файл осталась в БАЗЕ, статус=%s",
                                    update_error.status)
                reason = ("Пришли запись в формате OGG с аудио Opus или Vorbis." if error.status == "invalid ogg"
                          else "Получила вложение, но не смогла открыть файл. Пришли его ещё раз, размером до 18 МиБ.")
                self.pause_progress(update_id, chat)
                self.reply(update_id, chat, reason, self.get("question"))
                return
        if mime == "audio/ogg":
            existing = self.sheets.read(f"'{INBOX}'!F{idx}")
            extracted = value_at(existing[0], 0) if existing else ""
            try:
                if not extracted:
                    if problem := self.allow_model():
                        self.pause_progress(update_id, chat)
                        self.reply(update_id, chat, problem, self.get("question"))
                        return
                    self.progress_stage(update_id, chat, "Расшифровываю голосовое")
                    extracted = self.model.transcribe("voice.ogg", original.read_bytes(), mime)
            except ProviderError as error:
                if self.rules is not None and retryable(error):
                    raise InboxPending() from None
                self.pause_progress(update_id, chat)
                self.reply(update_id, chat, MODEL_UNAVAILABLE, self.get("question"))
                return
            self.sheets.update(f"'{INBOX}'!F{idx}", [[extracted]])
            self.progress_stage(update_id, chat, "Голосовое расшифровано")
            spoken_feedback = "\n".join(filter(None, (text, extracted)))
            if self.handle_diary_feedback(update_id, message, spoken_feedback):
                return

        previous = self.get("question")
        if mime in IMAGE_TYPES:
            self.progress_stage(update_id, chat, "Читаю правила и справочник Дневника")
        try:
            revision, instructions, manifest = self.diary_instructions()
        except ProviderError as error:
            if self.rules is None:
                raise
            logging.warning("Правила записи RX: %s", error)
            raise InboxPending() from None
        if getattr(self, "agent_name", "eRex") == "Катрин" and not message.get("forward_origin"):
            practice = PracticeBook(self.inbox_writes.db, self.inbox_writes)
            answer = practice.handle(self.sheets, chat=chat, message_id=message["message_id"],
                                     source=origin, actor=chat, text=text or extracted, received=received,
                                     reply_to=(message.get("reply_to_message") or {}).get("message_id"))
            if answer is not None:
                self.reply(update_id, chat, answer, previous)
                return
        if problem := self.allow_model():
            self.pause_progress(update_id, chat)
            self.reply(update_id, chat, problem, previous)
            return
        actions = action_catalog(self.sheets.read("'Действия'!A2:G"))
        sent = dt.datetime.fromtimestamp(message["date"], MOSCOW)
        image = (original.read_bytes(), mime) if mime in IMAGE_TYPES else None
        payload = {
            "channel": "private", "assistant": self.agent_name,
            "received_at_msk": received.isoformat(), "sent_at_msk": sent.isoformat(),
            "text": text, "transcript": extracted, "has_image": bool(image),
            "actions": [[key, *value[1:3]] for key, value in actions.items()],
            "previous_question": previous,
        }
        job = {
            "chat": chat, "origin": origin, "input_origin": origin, "rules": instructions, "request": payload,
            "review_rules": manifest,
            "received": received.isoformat(), "actions": actions, "revision": revision,
            "image": [suffix, mime] if image else None, "correction": False,
        }
        try:
            candidate = self.review_diary_plan(update_id, job, image, idx)
        except (TelegramAccessRevoked, TelegramPollConflict):
            raise
        except ProviderError as error:
            phase = getattr(error, "review_phase", "review")
            phase = phase if phase in REVIEW_PHASES else "review"
            stage = REVIEW_PHASES[phase]
            reason = report_review_failure(update_id, phase, error)
            needs_audit = self.diary_reviewer is not None or bool(job.get("question_base"))
            defer = not needs_audit and self.rules is not None and retryable(error)
            self.pause_progress(update_id, chat, reason=reason, stage=stage, final=not defer)
            if needs_audit:
                if not job.get("question_base") and self.diary_audits is not None:
                    self.unanswered_private(update_id, message, stage)
                else:
                    self.fail_diary_audit(update_id, job, stage, PAUSE_REASONS[reason])
                return
            if defer:
                raise InboxPending() from None
            response = ("Входящее сохранено. Уточни текстом, что нужно записать или найти."
                        if error.status == "no plan" else MODEL_UNAVAILABLE)
            self.reply(update_id, chat, response, previous)
            return
        batch = candidate["batch"]
        if self.diary_reviewer is not None or candidate.get("question_base"):
            if batch:
                self.diary_audits.save(update_id, "awaiting", candidate)
                self.stage_diary_audit(update_id, candidate)
            else:
                self.diary_audits.save(update_id, "ready", candidate)
                self.advance_diary_audit(update_id, "ready", candidate)
        elif batch:
            self.stage_batch(EventWrite(**batch))
        else:
            self.reply(update_id, chat, candidate["draft"], candidate["question"])

    def diary_instructions(self):
        if self.rules is None:
            revision, instructions = None, self.instructions
            local_rules = read_manifest_range(self.sheets, LOCAL_RULES)
        else:
            revision, instructions, local_rules = self.rules.read(self.sheets)
        local_text = self.diary_rule_text("Пункты Манифеста владельца", local_rules) if local_rules else ""
        shared = self.diary_learning.shared_instructions() if self.diary_learning else ""
        return revision, instructions + shared + local_text, shared + local_text

    @staticmethod
    def diary_rule_text(title, rows):
        return "\n\n" + title + " (применять в рамках поддерживаемой схемы):\n" + "\n".join(
            " ".join(str(value) for value in row if value != "" and not str(value).startswith("rich-feedback-"))
            for row in rows
        )

    @staticmethod
    def diary_record_preview(batch):
        # The model's plan and any assertion that the candidate is already saved
        # stay private. Action names have been resolved against the owner's catalog.
        lines = []
        for row in batch.rows[:6]:
            action, quantity, unit = row[3], row[4], str(row[5])
            unit = unit if re.fullmatch(r"[а-яА-ЯёЁa-zA-Z₽%./²³]{1,12}", unit) else ""
            amount = f"{quantity} {unit}".strip() if quantity != "" else ""
            duration = f"{row[6]} мин" if row[6] != "" and row[3] not in MONEY_ACTIONS else ""
            lines.append(" · ".join(filter(None, (action, amount, duration))))
        if len(batch.rows) > len(lines):
            lines.append(f"Ещё записей: {len(batch.rows) - len(lines)}.")
        return "\n".join(lines)

    def review_diary_plan(self, update_id, job, image=None, inbox_row=None, feedback=""):
        payload = job["request"]
        previous = payload.get("previous_question")
        received = dt.datetime.fromisoformat(job["received"])
        sent = dt.datetime.fromisoformat(payload["sent_at_msk"])
        packaged = None if image else packaged_food_plan(payload["transcript"] or payload["text"], job["actions"])
        attempts = DIARY_REVIEW_ATTEMPTS if self.diary_reviewer and packaged is None else 1
        schema = RECEIPT_PLAN_SCHEMA if image and self.diary_reviewer else PLAN_SCHEMA
        for attempt in range(attempts):
            if (attempt or feedback) and self.allow_model():
                break
            if image:
                self.progress_stage(update_id, job["chat"], "Повторно разбираю изображение" if feedback
                                    else "Распознаю изображение")
            with review_step("ocr" if image else "plan"):
                plan = packaged or self.model.plan(
                    job["rules"], {**payload, "review_feedback": feedback} if feedback else payload, schema, image)
            continues = bool(previous and plan.get("continues"))
            continues_query = continues and previous.get("kind") == "diary_query"
            if ((plan["decision"] == "query" or continues_query) and (self.question_reviewer or self.diary_reviewer)
                    and not job.get("decision")):
                job["continues"] = continues
                job["question_base"] = self.sheets.spreadsheet_id
                job["extracted"] = plan.get("extracted")
                with review_step("question"):
                    return self.review_diary_question(update_id, job, feedback)
            extracted = plan["extracted"] if image and plan["extracted"] else payload["transcript"]
            with review_step("prepare"):
                batch, result, question, decision = self.prepare_plan(
                    update_id, job["chat"], plan, job["input_origin"], received, sent, payload["text"],
                    extracted, job["actions"], previous, job["revision"],
                )
            query_result = result if decision == "query" else ""
            receipt_table = table_for_receipt(plan, decision, batch) if image else None
            label = "Исправленный черновик" if feedback else "Черновик"
            if batch:
                detail = self.diary_record_preview(batch)
            elif decision == "clarify":
                detail = "Нужно уточнение, прежде чем записать событие."
            else:
                detail = result
            self.progress_stage(update_id, job["chat"], label, detail)
            if self.diary_reviewer:
                if self.allow_model():
                    break
                self.progress_stage(update_id, job["chat"], "Проверяю позиции и итог по фото чека"
                                    if receipt_table else "Проверяю черновик")
                with review_step("receipt_review" if receipt_table else "review"):
                    result, feedback = self.diary_reviewer.review(
                        payload, plan, decision, batch, result, job["actions"], job.get("review_rules", job["rules"]),
                        image=image,
                        receipt_table=receipt_table, on_revision=lambda detail: self.progress_stage(
                            update_id, job["chat"], "Замечание к черновику", detail),
                    )
                if feedback:
                    continue
                if batch:
                    batch = replace(batch, confirmation=result)
            if image and extracted and inbox_row is not None:
                self.progress_stage(update_id, job["chat"], "Сохраняю распознанный текст во «Входящих»")
                with review_step("transcript_save"):
                    self.sheets.update(f"'{INBOX}'!F{inbox_row}", [[extracted]])
            return {**job, "origin": batch.origin if batch else job["origin"], "batch": asdict(batch) if batch else None,
                    "draft": result, "question": question, "decision": decision,
                    "continues": plan["continues"], "extracted": plan.get("extracted"), "query_result": query_result,
                    "receipt_table": receipt_table}
        with review_step("approval"):
            raise ProviderError("Дневник", "review rejected" if feedback else "review unavailable")

    def question_model_call(self):
        if self.allow_model():
            raise ProviderError("Дневник", "проверка вопроса сейчас недоступна")

    def read_question_evidence(self, job, selection):
        if self.sheets is None or self.sheets.spreadsheet_id != job["question_base"] or job["chat"] != self.owner:
            raise ProviderError("Дневник", "не подтверждена исходная личная БАЗА")
        return read_diary_evidence(
            self.sheets, sources=selection["sources"], start_date=selection.get("start_date"),
            end_date=selection.get("end_date"), focus_terms=selection.get("focus_terms", ()),
            exclude_origin=job["input_origin"])


    def review_diary_question(self, update_id, job, feedback=""):
        # Once classified, retries may change the scope or wording, never the
        # operation. The only Google operations on this branch read evidence.
        reviewer = self.question_reviewer or self.diary_reviewer
        previous = job["request"].get("previous_question")
        continues = bool(previous and job.get("continues"))
        request = dict(job["request"], extracted_attachment=job.get("extracted"),
                       previous_question=previous if continues else None)
        evidence, selection = None, None
        compare_manifest = bool(job.get("query_selection", {}).get("compare_manifest"))
        pending = previous.get("resume") if previous and previous.get("kind") == "diary_query" else previous
        plan = {"continues": continues, "extracted": job.get("extracted")}
        for _ in range(DIARY_REVIEW_ATTEMPTS):
            self.question_model_call()
            self.progress_stage(update_id, job["chat"], "Ищу записи в твоей БАЗЕ")
            scoped = {**request, "review_feedback": feedback} if feedback else request
            try:
                selection = plan_question(self.model, scoped, job["rules"], compare_manifest=compare_manifest)
                compare_manifest = selection["compare_manifest"]
                evidence = self.read_question_evidence(job, selection)
                if any(part["records"] for part in evidence["sources"].values()):
                    self.progress_stage(update_id, job["chat"], "Готовлю ответ по найденным записям")
                else:
                    self.progress_stage(update_id, job["chat"], "В выбранных данных нет записей")
                self.question_model_call()
                draft, clarification = answer_question(self.model, request, selection, evidence, job["rules"], feedback)
            except QuestionNeedsRevision as error:
                feedback = str(error.status)[:1000]
                self.progress_stage(update_id, job["chat"], "Замечание к черновику", error.public_reason)
                continue
            label = "Исправленный черновик" if feedback else "Черновик"
            self.progress_stage(update_id, job["chat"], label, draft)
            self.question_model_call()
            self.progress_stage(update_id, job["chat"], "Проверяю черновик")
            draft, feedback = reviewer.review(
                request, plan, "query", None, draft,
                job["actions"], job["rules"], query_evidence=evidence,
                on_revision=lambda detail: self.progress_stage(update_id, job["chat"], "Замечание к черновику", detail))
            if not feedback:
                if clarification:
                    source = [previous["text"], previous["question"]] if continues else []
                    source.extend([request["text"], request["transcript"], job.get("extracted")])
                    pending = {"kind": "diary_query", "origin": job["input_origin"], "received": job["received"],
                               "sent": request["sent_at_msk"], "text": "\n".join(filter(None, source))[-6000:],
                               "question": clarification, "resume": pending}
                return {**job, "draft": draft, "decision": "query", "batch": None, "continues": continues,
                        "question": pending, "query_selection": selection, "unconfirmed_answer": False}
        if evidence is not None:
            self.question_model_call()
            self.progress_stage(update_id, job["chat"], "Проверяю, какой результат могу подтвердить")
            status = ("Прочитала записи, но пока не смогла надёжно подтвердить расхождения с Манифестом "
                      "за этот период." if compare_manifest else
                      "Прочитала записи, но пока не смогла подтвердить ответ на твой вопрос.")
            draft, feedback = reviewer.review(
                request, {**plan, "unconfirmed_answer": True}, "query", None, status,
                job["actions"], job["rules"], query_evidence=evidence)
            if not feedback:
                return {**job, "draft": draft, "decision": "query", "batch": None, "continues": continues,
                        "question": pending, "query_selection": selection, "unconfirmed_answer": True}
        raise ProviderError("Дневник", "review rejected")

    def verify_question_reply(self, update_id, job):
        receipt = job["receipt"]
        evidence = self.read_question_evidence(job, job["query_selection"])
        self.question_model_call()
        reviewer = self.question_reviewer or self.diary_reviewer
        feedback = reviewer.delivery({**job, "query_evidence": evidence}, [], receipt)
        if receipt["text"] != job["expected"]:
            feedback += " Telegram вернул другой текст."
        if not feedback:
            self.finish_diary_audit(update_id, job)
        elif job["correction"]:
            self.fail_diary_audit(update_id, job, "повторная проверка ответа", feedback.strip())
        else:
            revised = self.review_diary_question(update_id, {**job, "correction": True}, feedback.strip())
            self.diary_audits.save(update_id, "ready", revised)
            self.deliver_diary_reply(update_id, revised)

    def stage_diary_audit(self, update_id, job):
        batch = EventWrite(**job["batch"])
        if self.event_writes.stage(batch):
            self.answer_event(batch)
        else:
            self.fail_diary_audit(update_id, job, "подготовка записи", "Этот исходник уже ожидает сверки.")

    def advance_diary_audit(self, update_id, phase, job):
        if phase in {"done", "awaiting", "alert_sending"}:
            return
        if phase == "sending":
            self.fail_diary_audit(update_id, job, "доставка", "Telegram не подтвердил отправку.")
            return
        if phase == "alert":
            self.deliver_diary_alert(update_id, job)
            return
        if phase == "ready":
            self.deliver_diary_reply(update_id, job)
            return
        stage = "проверка отправленного ответа" if phase == "sent" else "исправление записи"
        try:
            if job.get("question_base"):
                self.verify_question_reply(update_id, job)
                return
            actual = stored_events(self.sheets, job["origin"])
            if phase == "repair":
                self.apply_diary_repair(update_id, job, actual)
            else:
                self.audit_diary_reply(update_id, job, actual)
        except (TelegramAccessRevoked, TelegramFloodWait):
            raise
        except ProviderError as error:
            if self.diary_audits.get(update_id)[0] in {"alert_sending", "done"}:
                raise
            self.fail_diary_audit(update_id, job, stage, str(error))

    def deliver_diary_reply(self, update_id, job):
        prefix = ("Уточняю предыдущий ответ.\n" if job["correction"]
                  else "Проверила запись после сбоя.\n" if job.get("recovered") else "")
        expected = prefix + job["draft"]
        table = job.get("receipt_table")
        self.diary_audits.save(update_id, "sending", job)
        try:
            receipt, expected, rich = self.send_diary_reply(update_id, job["chat"], expected, table)
        except TelegramAccessRevoked:
            raise
        except TelegramFloodWait:
            self.diary_audits.save(update_id, "ready", job)
            raise
        except ProviderError as error:
            self.fail_diary_audit(update_id, job, "доставка", str(error))
            return
        chat = receipt.get("chat") if isinstance(receipt, dict) else None
        if (not isinstance(chat, dict) or chat.get("id") != job["chat"]
                or type(receipt.get("message_id")) is not int or receipt["message_id"] <= 0):
            self.fail_diary_audit(update_id, job, "доставка", "Telegram не вернул квитанцию личного сообщения.")
            return
        text, sent_table = read_rich_receipt(receipt) if rich else (receipt.get("text"), None)
        if not isinstance(text, str):
            self.fail_diary_audit(update_id, job, "доставка", "Telegram не вернул текст личного сообщения.")
            return
        job = {**job, "receipt": {"message_id": receipt["message_id"], "text": text, "table": sent_table},
               "expected": expected}
        self.diary_audits.save(update_id, "sent", job)
        if self.diary_learning and job["chat"] == self.owner and job.get("batch"):
            self.diary_learning.remember_reply(receipt["message_id"], job["origin"])
        if job.get("image"):
            logging.info("Telegram photo reply: update=%s, receipt confirmed, text_matches=%s, "
                         "native_table=%s, cells_match=%s",
                         update_id, text == expected, rich, sent_table == table if rich else None)
        self.put("question", job["question"])
        self.advance_diary_audit(update_id, "sent", job)

    def send_diary_reply(self, update_id, chat, text, table):
        if table:
            rich_message = {"blocks": rich_blocks(text, table), "skip_entity_detection": True}
            try:
                receipt = self.telegram.api("sendRichMessage", {"chat_id": chat, "rich_message": rich_message})
                return receipt, text, True
            except ProviderError as error:
                # A definite rejection allows a plain-text alternative. A
                # timeout or server error may already have delivered the table.
                if error.provider != "Telegram" or error.status not in {400, 404}:
                    raise
                text = plain_receipt(text, table)
                if len(text.encode("utf-16-le")) // 2 > 3900:
                    raise
        return self.telegram.message(chat, text), text, False

    def audit_diary_reply(self, update_id, job, actual):
        if self.allow_model():
            raise ProviderError("OpenAI", "delivery review unavailable")
        receipt = job["receipt"]
        image = None
        if job["image"]:
            suffix, mime = job["image"]
            try:
                image = ((self.directory / (job["input_origin"] + suffix)).read_bytes(), mime)
            except OSError:
                raise ProviderError("Дневник", "исходное вложение недоступно") from None
        feedback = self.diary_reviewer.delivery(job, actual, receipt, image=image)
        expected_rows = (job["batch"] or {}).get("rows", [])
        if row_fingerprints(actual) != row_fingerprints(expected_rows):
            feedback += " Прочитанные строки отличаются от одобренных."
        if receipt["text"] != job["expected"]:
            feedback += " Telegram вернул текст, отличный от отправленного."
        if receipt.get("table") is not None and receipt["table"] != job.get("receipt_table"):
            feedback += " Таблица в квитанции Telegram отличается от одобренных позиций чека."
        if not feedback:
            self.finish_diary_audit(update_id, job)
            return
        if job["correction"]:
            self.fail_diary_audit(update_id, job, "повторная проверка ответа", feedback.strip())
            return
        if job["decision"] == "query" and not job["batch"]:
            # An answer already sent by an older release can await criticism
            # after an upgrade. It must not be reclassified as a write.
            revised = self.review_diary_question(
                update_id, {**job, "correction": True, "question_base": self.sheets.spreadsheet_id}, feedback.strip())
            self.diary_audits.save(update_id, "ready", revised)
            self.deliver_diary_reply(update_id, revised)
            return
        candidate = self.review_diary_plan(update_id, job, image, feedback=feedback.strip())
        if candidate["origin"] != job["origin"]:
            raise ProviderError("Дневник", "изменилась привязка исходника")
        candidate = {**candidate, "correction": True, "before": actual}
        self.diary_audits.save(update_id, "repair", candidate)
        self.advance_diary_audit(update_id, "repair", candidate)

    def apply_diary_repair(self, update_id, job, actual):
        rows = (job["batch"] or {}).get("rows", [])
        if row_fingerprints(actual) != row_fingerprints(rows):
            if row_fingerprints(actual) != row_fingerprints(job["before"]):
                raise ProviderError("Дневник", "связанные строки изменились во время сверки")
            try:
                self.sheets.replace_diary_events(job["origin"], actual, rows, (job["batch"] or {}).get("fallback", ""))
            except ProviderError:
                if row_fingerprints(stored_events(self.sheets, job["origin"])) != row_fingerprints(rows):
                    raise
            if row_fingerprints(stored_events(self.sheets, job["origin"])) != row_fingerprints(rows):
                raise ProviderError("Дневник", "обратное чтение исправления не совпало")
        self.diary_audits.save(update_id, "ready", job)
        self.deliver_diary_reply(update_id, job)

    def finish_diary_audit(self, update_id, job):
        self.event_writes.finish_update(job["chat"], update_id)
        self.diary_audits.save(update_id, "done", {})

    def fail_diary_audit(self, update_id, job, stage, reason):
        logging.warning("Дневник: требуется разработчик, этап=%s, входящее=%s", stage, update_id)
        info = {"stage": stage, "reason": reason, "chat": job["chat"], "origin": job["origin"]}
        if job.get("question_base"):
            info["question_base"] = job["question_base"]
        if job.get("unanswered"):
            info.update(unanswered=True, source_saved=job["source_saved"])
        self.diary_audits.save(update_id, "alert", info)
        self.deliver_diary_alert(update_id, info)

    def deliver_diary_alert(self, update_id, job):
        self.pause_progress(update_id, job["chat"])
        self.diary_audits.save(update_id, "alert_sending", job)
        text = ("Марк, нужна проверка разработчика. Не смогла подтвердить обработку сообщения.\n"
                f"Этап: {job['stage']}.\n"
                f"Исходник в БАЗЕ: {job['origin']}. Проверка: {update_id}.")
        if job.get("question_base"):
            text = (f"Не смогла подтвердить ответ по твоей БАЗЕ. Этап: {job['stage']}. "
                    f"Нужна проверка разработчика. Номер обращения: {update_id}.")
        if job.get("unanswered"):
            source = "Исходник есть в БАЗЕ." if job["source_saved"] else "Сохранение исходника в БАЗЕ пока не подтверждено."
            text = (f"Получила сообщение. Не смогла подтвердить обработку. {source} {job['reason']}\n"
                    f"Марк, нужна проверка разработчика. Этап: {job['stage']}. "
                    f"Исходник: {job['origin']}. Номер обращения: {update_id}.")
        try:
            self.telegram.message(self.owner, text)
        except TelegramFloodWait:
            self.diary_audits.save(update_id, "alert", job)
            raise
        self.finish_diary_audit(update_id, job)

    def prepare_plan(self, update_id, chat, plan, origin, received, sent, text, extracted, actions, previous, revision):
        parent = previous if previous and plan["continues"] else None
        event_source = parent["origin"] if parent else origin
        event_received = dt.datetime.fromisoformat(parent["received"]) if parent else received
        context = {
            "origin": event_source, "received": event_received.isoformat(),
            "sent": parent["sent"] if parent else sent.isoformat(),
            "text": "\n".join(filter(None, [parent["text"] if parent else "", text, extracted]))[-6000:],
            "question": plan["message"],
        }
        keep_question = previous if not parent else None
        decision = plan["decision"]
        batch = None
        try:
            match decision:
                case "record":
                    batch = self.record_batch(update_id, chat, plan["events"], event_source, event_received,
                                              actions, keep_question, revision, source_text=context["text"])
                    if self.diary_reviewer:
                        result = plan["message"] or self.diary_confirmation(batch.rows)
                    else:
                        result = ""
                case "query":
                    result = summarize_query(self.sheets.read(f"'{EVENTS}'!A2:O"), actions, plan["query"], sent.date())
                case "clarify":
                    raise Clarification(plan["message"] or "Уточни, что произошло.")
                case _:
                    result = "Входящее сохранено. Для записи в «События» опиши, что уже произошло."
        except Clarification as error:
            context["question"] = str(error)
            return None, str(error), context, "clarify"
        return batch, result, keep_question, decision

    @staticmethod
    def event_confirmation(rows):
        if len(rows) == 1 and TELEGRAM_EVENT.fullmatch(str(rows[0][11])) and not rows[0][11].startswith(rows[0][8] + "-e"):
            row = rows[0]
            return f"Исправил в «БАЗЕ». {row[2]} · {row[4]} {row[5]}".rstrip()
        details = [f"{row[2]} · {row[4]} {row[5]}" if row[3] in MONEY_ACTIONS else row[2] for row in rows]
        return "\n".join(["Записал в «БАЗУ».", *dict.fromkeys(details)])[:3800]

    @staticmethod
    def diary_confirmation(rows, *, recovered=False):
        header = "Проверила запись после сбоя. " if recovered else ""
        details = []
        for date, clock, summary, action, quantity, unit, duration, intensity, _, weight, _, _, resource, account, party in rows:
            description = dict.fromkeys(filter(None, (summary, action, resource)))
            metrics = [f"{quantity} {unit}".strip() if quantity != "" else "", f"{duration} мин" if duration else "",
                       f"интенсивность {intensity}" if intensity else "", f"вес {weight}" if weight else ""]
            details.append(" · ".join(filter(None, (f"{date} {clock[:5]}", *description, *metrics, account, party))))
        return "\n".join([header + "Записала в Дневник.", *details])[:3800]

    def correct_quantity(self, update_id, message, origin, text):
        chat = message["chat"]["id"]
        question = self.get("question")
        try:
            if os.environ.get("TRACKER_QUANTITY_CORRECTIONS") != "1":
                raise Clarification("Правка количества пока недоступна для этой установки.")
            parsed = AMOUNT_VALUE.fullmatch(text.strip().rstrip("!?"))
            target = message.get("reply_to_message") or {}
            target_id = target.get("message_id")
            if not parsed or target.get("from", {}).get("id") != chat or type(target_id) is not int:
                raise Clarification("Ответь на своё исходное сообщение. Например, «исправь на 60 г» или /amount 60.")
            selected, amount, unit = parsed.groups()
            value = float(amount.replace(",", ".")) if "," in amount or "." in amount else int(amount)
            row = revised_quantity(self.sheets.read(f"'{EVENTS}'!A2:O"), self.source_id(chat, target_id), origin,
                                   value, unit, selected)
            if self.event_writes.pending_event(chat, self.sheets.spreadsheet_id, row[11]):
                raise Clarification("Предыдущая версия ещё сверяется. Дождись подтверждения и отправь правку снова.")
            batch = EventWrite(chat, origin, update_id, self.sheets.spreadsheet_id, [row], "", question)
            if self.event_writes.stage(batch):
                self.answer_event(batch)
            else:
                self.reply(update_id, chat, EVENT_UNCONFIRMED, question)
        except Clarification as error:
            self.reply(update_id, chat, str(error), question)

    def verify_event(self, batch, sheets):
        error = None
        try:
            if self.diary_recovery:
                result = self.event_writes.advance(batch, sheets, verify_existing=True)
            else:
                result = self.event_writes.advance(batch, sheets)
        except ProviderError as failure:
            logging.warning("Проверка записи RX: %s", failure)
            error = failure
            result = None
        if self.diary_recovery and result is None:
            cause = str(error) if error else "event rows unconfirmed"
            state = self.event_writes.record_failure(batch, cause, int(time.time()),
                                                     can_retry=error is None or retryable(error))
            logging.warning("Дневник: запись ожидает проверки, статус=%s, причина=%s", state, cause)
        return result

    def answer_event(self, batch):
        audit = self.diary_audits.get(batch.update_id) if self.diary_audits is not None else None
        incident = self.event_writes.incident(batch) if self.diary_recovery else None
        if incident and incident[1] == "needs_review":
            if audit:
                self.fail_diary_audit(batch.update_id, audit[1], "запись в БАЗУ", "Связанные строки не подтверждены.")
                return
            self.pause_progress(batch.update_id, batch.user)
            self.reply(batch.update_id, batch.user, "Сохранила сообщение. Запись в Дневник пока не подтверждена. "
                       "Зафиксировала сбой для проверки.", batch.question)
            return
        self.progress_stage(batch.update_id, batch.user, "Записываю и сверяю покупку в Дневнике"
                            if audit and audit[1].get("receipt_table") else "Сверяю запись с БАЗОЙ")
        result = self.verify_event(batch, self.sheets)
        text = EVENT_UNCONFIRMED
        if result == "verified":
            if audit:
                self.deliver_verified_diary(batch, audit[1], recovered=bool(incident))
                return
            if self.diary_recovery:
                self.event_writes.record_verified(batch, int(time.time()))
                text = self.verified_diary_reply(batch, recovered=bool(incident))
            else:
                text = self.event_confirmation(batch.rows)
        elif result == "existing":
            text = EVENT_EXISTS
        elif self.diary_recovery:
            cause, state, _ = self.event_writes.incident(batch)
            if audit and state == "needs_review":
                self.fail_diary_audit(batch.update_id, audit[1], "запись в БАЗУ", cause)
                return
            context = " Связь с Google-таблицей прервалась." if cause.startswith("Apps Script:") else ""
            status = " Повторю проверку автоматически." if state == "queued" else " Зафиксировала сбой для проверки."
            text = "Сохранила сообщение. Запись в Дневник пока не подтверждена." + context + status
        if not result:
            self.pause_progress(batch.update_id, batch.user)
        self.reply(batch.update_id, batch.user, text, batch.question, settled_origin=batch.origin if result else None)

    def deliver_verified_diary(self, batch, job, *, recovered):
        self.event_writes.record_verified(batch, int(time.time()))
        job = {**job, "recovered": recovered}
        self.diary_audits.save(batch.update_id, "ready", job)
        self.advance_diary_audit(batch.update_id, "ready", job)

    def verified_diary_reply(self, batch, *, recovered):
        if batch.confirmation:
            return ("Проверила запись после сбоя.\n" if recovered else "") + batch.confirmation
        return self.diary_confirmation(batch.rows, recovered=recovered)

    def reconcile_events(self, offset):
        now = int(time.time())
        for batch in self.event_writes.due(offset, now):
            self.event_writes.postpone(batch, now + 120)
            try:
                probe = self.db.execute("SELECT spreadsheet FROM owner_voice_probes WHERE origin=?",
                                        (batch.origin,)).fetchone() if batch.user == self.owner else None
                if probe is not None:
                    sheets = next((sheet for sheet in self.bound_sheets.values()
                                   if sheet.spreadsheet_id == probe[0]), None)
                else:
                    sheets = self.registered_sheet(batch.user)
            except ProviderError as error:
                logging.warning("Проверка доступа к БАЗЕ: %s", error)
                continue
            if sheets is None:
                continue
            audit = self.diary_audits.get(batch.update_id) if self.diary_audits is not None else None
            if audit and audit[0] != "awaiting":
                continue
            incident = self.event_writes.incident(batch) if self.diary_recovery else None
            if incident and incident[1] == "queued" and not self.event_writes.claim_recovery(batch, now):
                continue
            result = "verified" if incident and incident[1] == "verified" else self.verify_event(batch, sheets)
            if audit:
                _, job = audit
                if result == "verified":
                    with self.resume_progress(batch.update_id, batch.user):
                        self.deliver_verified_diary(batch, job, recovered=True)
                elif (failure := self.event_writes.incident(batch)) and failure[1] == "needs_review":
                    self.fail_diary_audit(batch.update_id, job, "запись в БАЗУ", failure[0])
                continue
            if not result:
                continue
            text = self.event_confirmation(batch.rows) if result == "verified" else EVENT_EXISTS
            if self.diary_recovery and result == "verified":
                self.event_writes.record_verified(batch, now)
                text = self.verified_diary_reply(batch, recovered=True)
            try:
                with self.resume_progress(batch.update_id, batch.user):
                    self.telegram.message(batch.user, text)
            except TelegramAccessRevoked:
                if self.diary_recovery:
                    raise
                logging.warning("Подтверждение записи RX: Telegram отклонил авторизацию")
                continue
            except ProviderError as error:
                if not isinstance(error, RecipientUnavailable) or error.chat_id != batch.user:
                    logging.warning("Подтверждение записи RX: %s", error)
                    continue
                logging.warning("Подтверждение записи RX: адресат больше не принимает личные ответы")
            self.event_writes.finish(batch.user, batch.origin)

    def reply(self, update, chat, text, question=None, *, settled_origin=None):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO state VALUES (?, ?)", [
                ("question", json.dumps(question)),
                ("response", json.dumps({"update": update, "text": text, "settled_origin": settled_origin})),
            ])
        if settled_origin is not None:
            self.event_writes.finish(chat, settled_origin)
        receipt = self.telegram.message(chat, text)
        if self.diary_audits is not None and chat == self.owner:
            self.put("response", {"update": update, "text": text, "settled_origin": settled_origin, "sent": True})
        return receipt


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if TELEGRAM_INCIDENT_PAUSED:
        logging.warning("Telegram: polling paused by incident hold")
        Event().wait()
        return
    try:
        run_worker()
    except TelegramAccessRevoked:
        logging.warning("Telegram: polling paused after authorization was rejected")
        Event().wait()
    except TelegramPollConflict:
        logging.warning("Telegram: polling paused after a competing receiver was detected")
        Event().wait()


def run_worker():
    import fcntl

    telegram_only = os.environ.get("TRACKER_TELEGRAM_ONLY") == "1"
    ai_disabled = os.environ.get("TRACKER_AI_DISABLED") == "1"
    pilot = os.environ.get("TRACKER_PILOT") == "1"
    owner = os.environ.get("TRACKER_OWNER_ID")
    if telegram_only and pilot:
        raise ProviderError("RX pilot", "incompatible worker modes")
    groups, face_tokens = report_config(os.environ)
    google_settings = legacy_google_settings(os.environ)
    required = list(REQUIRED)
    if pilot:
        required.extend(PILOT_CONFIG_REQUIRED)
    else:
        required.append("TRACKER_OWNER_ID")
    if not telegram_only and (owner or not pilot):
        required.extend((*LEDGER_REQUIRED, *google_settings))
    if not telegram_only and not ai_disabled:
        required.append("OPENAI_API_KEY")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        logging.info("Ожидание настройки: %s", ", ".join(missing))
        while True:
            time.sleep(3600)
    import requests

    data = Path(os.environ["TRACKER_DATA_DIR"])
    data.mkdir(parents=True, exist_ok=True)
    with (data / "bot.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        session = requests.Session()
        telegram = Telegram(session, os.environ["TELEGRAM_BOT_TOKEN"], state_dir=data)
        if pilot:
            account = verify_telegram(telegram, os.environ[BOT_USERNAME])
        sheets = None
        model = None
        provisioner = None
        if not telegram_only and not ai_disabled:
            model = Model(session, os.environ["OPENAI_API_KEY"], os.environ.get("TRACKER_MODEL", "gpt-5.4-mini"),
                          os.environ.get("TRACKER_TRANSCRIBE_MODEL", "gpt-transcribe"),
                          os.environ.get("TRACKER_TRANSCRIBE_LANGUAGE"))
        if pilot:
            provisioner = PilotProvisioner(oauth_session(*(os.environ[name] for name in OAUTH_KEYS)),
                                           runtime_registry_id(os.environ, account["id"]),
                                           label="Катрин" if account["username"].casefold() in KATRIN_USERNAMES else "RX")
            provisioner.verify_registry(os.environ[GOOGLE_EMAIL])
        if owner and not telegram_only:
            spreadsheet = os.environ["TRACKER_SPREADSHEET_ID"]
            if google_settings == SCRIPT_SETTINGS:
                sheets = ScriptSheets(session, *(os.environ[name] for name in SCRIPT_SETTINGS), spreadsheet)
            else:
                sheets = Sheets(spreadsheet, json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]))
            verify_ledger_schema(sheets)
            logging.info("Rich: проверены заголовки подключённой БАЗЫ")
        if not pilot:
            account = telegram.api("getMe", {})
        logging.info("Telegram @%s: %s", account["username"],
                     "режим без БАЗЫ" if telegram_only else "готов принимать личные сообщения")
        bot = Bot(telegram, sheets, model, data, int(owner) if owner else None, provisioner, typing=telegram.typing,
                  live_progress=LiveProgress(data / "bot.sqlite", telegram))
        bot.bind_telegram_sources(account["id"], os.environ.get("TRACKER_SOURCE_NAMESPACE"))
        if archive := os.environ.get("TRACKER_LEGACY_ORIGINALS_DIR"):
            bot.original_archive = Path(archive)
        if account["username"].casefold() in KATRIN_USERNAMES:
            bot.agent_name = "Катрин"
            if model is not None:
                critic = Model(session, os.environ["OPENAI_API_KEY"], "gpt-5.4-nano", "gpt-transcribe", "ru")
                instructions = (ROOT / "tracking" / "diary-review-prompt.md").read_text(encoding="utf-8")
                bot.question_reviewer = DiaryReviewer(critic, instructions)
                bot.diary_audits = DiaryAudits(bot.db)
        if "TRACKER_RICH_RULES_REF" in os.environ:
            bot.rules = RichRules(session, os.environ["TRACKER_RICH_RULES_REF"])
        if raw_bindings := os.environ.get("TRACKER_BOUND_BASES"):
            if not isinstance(sheets, ScriptSheets) or model is None:
                raise ProviderError("RX", "bound bases require the Sheets bridge and a model")
            bindings = bound_base_ids(raw_bindings, bot.owner, sheets.spreadsheet_id)
            bound_sheets = {user: ScriptSheets(session, sheets.url, sheets.token, file_id)
                            for user, file_id in bindings.items()}
            bot.install_bound_sheets(bound_sheets, RichRules(session, os.environ.get("TRACKER_BOUND_RULES_REF", "main")))
        if owner_probe := os.environ.get("TRACKER_OWNER_VOICE_PROBE"):
            bot.configure_owner_voice_probe(owner_probe)
        bot.free_start = pilot and os.environ.get("TRACKER_FREE_START") == "1"
        if pilot and "TRACKER_PILOT_USERS" in os.environ:
            bot.pilot_users = pilot_user_ids(os.environ["TRACKER_PILOT_USERS"])
        if raw_accounts := os.environ.get("TRACKER_PILOT_GOOGLE_ACCOUNTS"):
            bot.google_accounts = verified_google_accounts(raw_accounts)
        if raw_groups := os.environ.get("TRACKER_QUIET_GROUPS"):
            if bot.rules is None or model is None:
                raise ProviderError("RX", "quiet groups require live Rich rules and a model")
            bot.quiet_groups = QuietGroups(bot, account["id"], configured_tracking_groups(raw_groups))
        if "TRACKER_AI_DAILY_CALLS" in os.environ:
            raw_limit = os.environ["TRACKER_AI_DAILY_CALLS"]
            limit = int(raw_limit) if re.fullmatch(r"[0-9]{1,7}", raw_limit) else 0
            bot.ai_quota = AIQuota(bot.db, limit)
        demo_checkout = os.environ.get("TRACKER_DEMO_CHECKOUT") == "1"
        if os.environ.get("TRACKER_COACHING") == "1":
            bot.coaching = Coaching(bot.db, telegram, bot.owner, demo_only=demo_checkout)
        if os.environ.get("TRACKER_SCHOOL") == "1":
            seller = (os.environ.get("TRACKER_PILOT_SELLER", "").strip()
                      if not demo_checkout and os.environ.get("TRACKER_COMMERCIAL_OPEN") == "1" else None)
            pilot_class = Sales if os.environ.get("TRACKER_FULFILLMENT") == "1" else Pilot
            bot.pilot_orders = pilot_class(bot.db, telegram, bot.owner, live_seller=seller)
            if demo_checkout:
                bot.voice_check = VoiceCheck(telegram)
                bot.demo_checkout = DemoCheckout(bot.db, telegram, bot.pilot_orders, bot.coaching)
        if os.environ.get("TRACKER_OPERATIONS") == "1":
            try:
                bot.operations = Operations(bot.db, telegram, bot.owner, data,
                                            ai_quota=bot.ai_quota, ai_disabled=model is None,
                                            alerts=os.environ.get("TRACKER_OPERATIONS_ALERTS") == "1")
            except (OSError, sqlite3.Error) as error:
                logging.warning("Эксплуатационные команды недоступны: %s", type(error).__name__)
        if groups:
            try:
                if not account.get("supports_inline_queries"):
                    raise ProviderError("RX", "для групповых отчётов требуется inline")
                if face_tokens and not all(os.environ.get(name) for name in OAUTH_KEYS[:2]):
                    raise ProviderError("RX", "не настроен OAuth группового Face")
                faces = {
                    chat: GroupFace(oauth_session(os.environ[OAUTH_KEYS[0]], os.environ[OAUTH_KEYS[1]],
                                                  face_tokens[str(chat)]), chat, group.face)
                    for chat, group in groups.items() if group.face
                }
                grouped = GroupTelegram(telegram, account, bot.db, groups, bot.registered_sheet, faces)
                grouped.verify_groups()
                bot.groups = grouped
            except ProviderError as error:
                logging.warning("Групповые отчёты недоступны: %s", error)
        operator = None
        if os.environ.get("TRACKER_RX_ACCEPTANCE") == "1":
            operator_token = os.environ.get("TRACKER_RX_OPERATOR_TOKEN", "")
            if (not bot.owner or account["username"].casefold() != "erexobot"
                    or not re.fullmatch(r"[A-Za-z0-9_-]{43}", operator_token)):
                raise ProviderError("RX", "acceptance identity or operator authorization is invalid")
            bot.rx_acceptance = Acceptance(data / "rx-acceptance.sqlite", bot.owner, telegram)
            operator = serve_operator(
                bot.rx_acceptance, account["id"], operator_token, int(os.environ.get("PORT", "8080")),
                lambda: Telegram(requests.Session(), os.environ["TELEGRAM_BOT_TOKEN"], state_dir=data),
            )
        try:
            bot.run()
        finally:
            if operator is not None:
                operator.shutdown()
                operator.server_close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        logging.error("Запуск невозможен: %s", error if isinstance(error, ProviderError) else type(error).__name__)
        raise SystemExit(1) from None
