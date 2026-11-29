# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Isolated RX acceptance session and one-chat operator delivery."""

import base64
import hashlib
import hmac
import json
import re
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from .providers import ProviderError, TelegramFloodWait

START = "/rx_acceptance"
STOP = "/rx_acceptance_stop"
CATALOG = "rx:catalog"
CATALOG_ITEMS = ("Открыть дневник", "Записать событие")
DAY = 24 * 60 * 60
MAX_SENDS = 80
MAX_FILE = 18 * 1024 * 1024
MEDIA = {
    "photo": "sendPhoto", "video": "sendVideo", "video_note": "sendVideoNote",
    "voice": "sendVoice", "audio": "sendAudio", "document": "sendDocument",
    "animation": "sendAnimation", "sticker": "sendSticker",
}
KINDS = tuple(MEDIA) + ("live_photo", "poll", "dice", "location", "venue", "contact", "text")
SAFE_ID = re.compile(r"rx_[a-f0-9]{32}")


class Acceptance:
    def __init__(self, database, owner, telegram):
        self.database = database
        self.owner = owner
        self.telegram = telegram
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS rx_acceptance_window (
                    id INTEGER PRIMARY KEY CHECK(id = 1), expires INTEGER NOT NULL, closed INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rx_acceptance_events (
                    operation TEXT PRIMARY KEY, kind TEXT NOT NULL, created INTEGER NOT NULL,
                    status TEXT NOT NULL, message_ids TEXT NOT NULL DEFAULT '[]',
                    outbound INTEGER NOT NULL, digest TEXT NOT NULL DEFAULT '', retry_at INTEGER
                );
            """)

    def connect(self):
        return sqlite3.connect(self.database, timeout=3)

    def active(self, db, now):
        row = db.execute("SELECT expires, closed FROM rx_acceptance_window WHERE id = 1").fetchone()
        return bool(row and not row[1] and now < row[0])

    def receipt(self, db, operation):
        row = db.execute(
            "SELECT kind, status, message_ids, retry_at FROM rx_acceptance_events WHERE operation = ?",
            (operation,),
        ).fetchone()
        if not row:
            return None
        status = "unknown" if row[1] == "sending" else row[1]
        return {"operation_id": operation, "kind": row[0], "state": status,
                "telegram_message_ids": json.loads(row[2]), "retry_at": row[3]}

    def deliver(self, operation, digest, kind, count, send):
        now = int(time.time())
        with closing(self.connect()) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                previous = self.receipt(db, operation)
                if previous:
                    old_digest = db.execute(
                        "SELECT digest FROM rx_acceptance_events WHERE operation = ?", (operation,)
                    ).fetchone()[0]
                    if old_digest != digest:
                        return {"error": "rx_operation_conflict"}
                    if previous["state"] != "rate_limited" or now < previous["retry_at"]:
                        return previous
                if not self.active(db, now):
                    return {"error": "rx_acceptance_session_closed"}
                if db.execute(
                    "SELECT 1 FROM rx_acceptance_events WHERE status IN ('sending', 'unknown')"
                ).fetchone():
                    return {"error": "rx_delivery_reconciliation_required"}
                used = db.execute(
                    "SELECT COALESCE(SUM(outbound), 0) FROM rx_acceptance_events WHERE status != 'rate_limited'"
                ).fetchone()[0]
                if used + count > MAX_SENDS:
                    return {"error": "rx_acceptance_limit"}
                db.execute(
                    "INSERT INTO rx_acceptance_events(operation, kind, created, status, outbound, digest) "
                    "VALUES (?, ?, ?, 'sending', ?, ?) "
                    "ON CONFLICT(operation) DO UPDATE SET status = 'sending', retry_at = NULL",
                    (operation, kind, now, count, digest),
                )
            ids, retry_at, status = [], None, "unknown"
            try:
                result = send()
                if isinstance(result, dict):
                    result = [result]
                ids = [x["message_id"] for x in result if x.get("chat", {}).get("id") == self.owner]
                if len(ids) == count and all(type(i) is int and i > 0 for i in ids):
                    status = "succeeded"
                else:
                    ids = []
            except TelegramFloodWait as error:
                status, retry_at = "rate_limited", int(time.time()) + error.retry_after
            except ProviderError as error:
                if error.status in {400, 401, 403, 404, 413, 415}:
                    status = "rejected"
            except (KeyError, TypeError, AttributeError):
                pass
            with db:
                db.execute(
                    "UPDATE rx_acceptance_events SET status = ?, message_ids = ?, retry_at = ? WHERE operation = ?",
                    (status, json.dumps(ids), retry_at, operation),
                )
            return self.receipt(db, operation)

    def process(self, update):
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        chat = message.get("chat", {})
        sender = callback.get("from", {}) if callback else message.get("from", {})
        if chat.get("type") != "private" or chat.get("id") != self.owner or sender.get("id") != self.owner:
            return False
        now = int(time.time())
        text = message.get("text")
        update_id = update["update_id"]
        with closing(self.connect()) as db, db:
            if callback:
                if callback.get("data") != CATALOG:
                    return False
                if not self.active(db, now):
                    return True
                menu = db.execute(
                    "SELECT message_ids FROM rx_acceptance_events WHERE kind = 'menu' AND status = 'succeeded'"
                ).fetchall()
                if not any(message.get("message_id") in json.loads(row[0]) for row in menu):
                    return True
            elif text == START:
                db.execute(
                    "INSERT OR IGNORE INTO rx_acceptance_window VALUES (1, ?, 0)", (now + DAY,)
                )
                if not self.active(db, now):
                    return True
            elif text == STOP:
                db.execute("UPDATE rx_acceptance_window SET closed = 1 WHERE id = 1")
                return True
            elif not self.active(db, now):
                return False
            else:
                kind = next((name for name in KINDS if name in message), "unsupported_type")
                db.execute(
                    "INSERT OR IGNORE INTO rx_acceptance_events"
                    "(operation, kind, created, status, message_ids, outbound) VALUES (?, ?, ?, 'received', ?, 0)",
                    (f"in:{update_id}", kind, now, json.dumps([message["message_id"]])),
                )
        operation = f"test:{update_id}"
        if callback:
            try:
                self.telegram.api("answerCallbackQuery", {"callback_query_id": callback["id"]})
            except ProviderError:
                pass
            body = {"text": "\n".join(CATALOG_ITEMS)}
            kind = "catalog"
        elif text == START:
            kind = "menu"
            body = {
                "text": "RX принял контрольное сообщение Gate M. Выбери «Каталог».",
                "reply_markup": {"inline_keyboard": [
                    [{"text": "Каталог", "callback_data": CATALOG}],
                    [{"text": "Документация", "url": "https://core.telegram.org/bots"}],
                ]},
            }
        elif text == "/rx_keyboard":
            kind = "keyboard"
            body = {"text": "Тестовая клавиатура", "reply_markup": {
                "keyboard": [[{"text": "Контрольная кнопка"}]], "one_time_keyboard": True,
            }}
        else:
            kind = "ack"
            body = {"text": f"RX принял: {kind_label(message)}"}
            if text == "Контрольная кнопка":
                body["reply_markup"] = {"remove_keyboard": True}
        body["chat_id"] = self.owner
        body["reply_parameters"] = {"message_id": message["message_id"]}
        self.deliver(operation, operation, kind, 1, lambda: self.telegram.api("sendMessage", body))
        return True


def kind_label(message):
    return next((name for name in KINDS if name in message), "unsupported_type")


def operator_message(telegram, owner, payload, uploads):
    kind = payload["kind"]
    text, entities = payload["text"], payload["entities"]
    entities = [{key: value for key, value in entity.items() if value is not None}
                for entity in entities]
    body = {"chat_id": owner}
    files = {}
    if payload["reply_to"]:
        body["reply_parameters"] = {"message_id": payload["reply_to"]}
    if kind == "text":
        method = "sendMessage"
        body.update(text=text, entities=entities, link_preview_options={"is_disabled": not payload["preview"]})
    elif kind == "live_photo":
        method = "sendLivePhoto"
        files = {"photo": telegram_file(uploads[0]), "video": telegram_file(uploads[1])}
        body.update(photo="attach://photo", live_photo="attach://video",
                    caption=text, caption_entities=entities)
    elif kind in MEDIA:
        method = MEDIA[kind]
        files[kind] = telegram_file(uploads[0])
        body[kind] = f"attach://{kind}"
        if kind not in {"sticker", "video_note"}:
            body.update(caption=text, caption_entities=entities)
        if kind in {"video", "video_note", "animation", "voice", "audio"}:
            body["duration"] = payload["duration"]
        if kind in {"video", "animation"}:
            for field in ("width", "height"):
                if payload[field]:
                    body[field] = payload[field]
        if kind == "video_note" and payload["width"]:
            body["length"] = payload["width"]
        if kind == "video":
            body["supports_streaming"] = True
    elif kind == "album":
        method = "sendMediaGroup"
        body["media"] = [
            {"type": part["kind"], "media": f"attach://file{i}", "caption": part["caption"]}
            for i, part in enumerate(payload["items"])
        ]
        files = {f"file{i}": telegram_file(upload) for i, upload in enumerate(uploads)}
    elif kind in {"location", "live_location", "venue"}:
        method = "sendVenue" if kind == "venue" else "sendLocation"
        body.update(latitude=payload["latitude"], longitude=payload["longitude"])
        if kind == "venue":
            body.update(title=payload["title"], address=payload["address"])
        elif kind == "live_location":
            body["live_period"] = payload["live_period"]
    elif kind == "contact":
        method = "sendContact"
        body.update(phone_number=payload["phone"], first_name=payload["first_name"], last_name=payload["last_name"])
    elif kind in {"poll", "quiz"}:
        method = "sendPoll"
        body.update(question=text, options=[{"text": option} for option in payload["options"]],
                    type="quiz" if kind == "quiz" else "regular")
        if kind == "quiz":
            body["correct_option_ids"] = [payload["correct_option"]]
    elif kind == "dice":
        method = "sendDice"
        body["emoji"] = payload["emoji"]
    else:
        raise ProviderError("Telegram", 400)
    if files:
        multipart = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list, bool)) else value
                     for key, value in body.items()}
        return telegram.api(method, multipart, files=files)
    return telegram.api(method, body)


def telegram_file(upload):
    filename, mime, encoded = upload["filename"], upload["mime_type"], upload["data"]
    if not re.fullmatch(r"[^/\\\r\n\x00]{1,180}", filename) or not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mime):
        raise ValueError("Invalid upload metadata")
    data = base64.b64decode(encoded, validate=True)
    if not data or len(data) > MAX_FILE or not hmac.compare_digest(
        hashlib.sha256(data).hexdigest(), upload["sha256"],
    ):
        raise ValueError("Invalid upload")
    return filename, data, mime


def serve_operator(acceptance, bot_id, token, port, telegram_factory):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            authorization = self.headers.get("Authorization", "")
            if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
                self.respond(403, {"error": "rx_operator_denied"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= (4 * MAX_FILE // 3) + 65536:
                    self.respond(413, {"error": "rx_upload_limit"})
                    return
                request = json.loads(self.rfile.read(length))
                if self.path == "/rx/operator/identity" and request == {}:
                    self.respond(200, {"username": "ErexoBot", "bot_id": bot_id})
                    return
                if request.get("bot_id") != bot_id or request.get("owner_id") != acceptance.owner:
                    self.respond(403, {"error": "rx_operator_peer_mismatch"})
                    return
                operation = request["operation_id"]
                if not SAFE_ID.fullmatch(operation):
                    raise ValueError("Invalid operation")
                if self.path == "/rx/operator/result":
                    with closing(acceptance.connect()) as db:
                        result = acceptance.receipt(db, operation) or {"error": "rx_operation_not_found"}
                elif self.path == "/rx/operator/deliver":
                    payload, uploads = request["payload"], request["uploads"]
                    kind = payload["kind"]
                    count = len(payload["items"]) if kind == "album" else 1
                    files_required = {"album": count, "live_photo": 2}.get(kind, int(kind in MEDIA))
                    if not 1 <= count <= 10 or len(uploads) != files_required:
                        raise ValueError("Invalid send count")
                    digest = hashlib.sha256(json.dumps(
                        [payload, [x["sha256"] for x in uploads]], sort_keys=True
                    ).encode()).hexdigest()
                    # Validate bytes before consuming a delivery attempt.
                    if sum(len(telegram_file(upload)[1]) for upload in uploads) > MAX_FILE:
                        raise ValueError("Upload limit")
                    result = acceptance.deliver(
                        operation, digest, payload["kind"], count,
                        lambda: operator_message(telegram_factory(), acceptance.owner, payload, uploads),
                    )
                else:
                    self.respond(404, {"error": "rx_operator_not_found"})
                    return
            except (ValueError, KeyError, TypeError, AttributeError, TimeoutError):
                self.respond(422, {"error": "rx_operator_input_invalid"})
                return
            self.respond(200, result)

        def respond(self, code, value):
            data = json.dumps(value).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    Thread(target=server.serve_forever, name="rx-operator", daemon=True).start()
    return server
