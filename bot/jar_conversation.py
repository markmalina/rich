# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Public jar conversations on Katrin's existing Telegram poller."""

import logging
import re

from .providers import ProviderError, request


REGISTRY_URL = ("https://script.google.com/macros/s/"
                "AKfycbzk-FXV135o7RUx1KPcQxcoFLHzYNFZAv1BCwiqW_WjBoUjccvAE-sgh8ZBDWH-FB4/exec")
START = re.compile(r"/start(?:@KatrinMalinBot)? +(GR11[0-9]{4})")
JAR_HEADER = re.compile(r"Гранола Малиновская · (GR11[0-9]{4})\n")
ORDER = re.compile(r"заказать +([1-9][0-9]?)")
OWNER_ORDERS = re.compile(r"/granola_orders(?: +(GR11[0-9]{4}))?")
OWNER_HISTORY = re.compile(r"/granola_history +(GR11[0-9]{4})(?: +([1-9][0-9]{0,15})(?: +([1-9][0-9]{0,15}))?)?")
CHANNEL = re.compile(r"https://t\.me/[A-Za-z][A-Za-z0-9_]{3,31}")
USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}")

PACK_WEIGHT = 88
PACK_JARS = 21
PACK_PRICE = 4200
NUTRITION = f"В банке {PACK_WEIGHT} г: 404 ккал, белки 12,6 г, жиры 19,7 г, углеводы 45,3 г, из них сахара 13,8 г."
ORDER_HELP = (
    f"Набор на 3 недели — {PACK_JARS} банка по {PACK_WEIGHT} г. Для заказов в России — 4 200 ₽ за набор. "
    "Доставку согласуем отдельно. Чтобы оставить заявку, ответь на это сообщение «Заказать 1» "
    "или укажи другое количество наборов. Марк получит количество, код банки и твой контакт в Telegram, "
    "чтобы обсудить заказ."
)


class JarConversation:
    def __init__(self, telegram, session, bot_id, *, db=None, owner=None, channel_url=None):
        self.telegram = telegram
        self.session = session
        self.bot_id = bot_id
        self.db = db
        self.owner = owner
        self.channel_url = channel_url if channel_url and CHANNEL.fullmatch(channel_url) else None
        if db is not None:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS granola_requests (
                    id INTEGER PRIMARY KEY,
                    buyer INTEGER NOT NULL,
                    username TEXT,
                    jar_code TEXT NOT NULL,
                    packs INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    submitted INTEGER NOT NULL,
                    UNIQUE (buyer, message_id)
                );
                CREATE TABLE IF NOT EXISTS granola_contacts (
                    buyer INTEGER NOT NULL,
                    jar_code TEXT NOT NULL,
                    username TEXT,
                    agreed_at INTEGER NOT NULL,
                    consent_message INTEGER NOT NULL,
                    PRIMARY KEY (buyer, jar_code)
                );
                CREATE TABLE IF NOT EXISTS granola_conversations (
                    buyer INTEGER NOT NULL,
                    jar_code TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    response TEXT NOT NULL,
                    PRIMARY KEY (buyer, jar_code, message_id)
                );
            """)
            db.commit()

    def code(self, message):
        chat = message.get("chat", {})
        author = message.get("from", {})
        chat_id = chat.get("id")
        if (chat.get("type") != "private" or type(chat_id) is not int or chat_id <= 0
                or author.get("id") != chat_id or author.get("is_bot")
                or any(message.get(field) for field in ("forward_origin", "forward_date", "via_bot", "sender_chat"))):
            return None
        text = (message.get("text") or "").strip()
        if self.db is not None and chat_id == self.owner:
            if OWNER_ORDERS.fullmatch(text):
                return "owner-orders"
            if OWNER_HISTORY.fullmatch(text):
                return "owner-history"
        if start := START.fullmatch(text):
            return start[1]
        if not text or text.startswith("/"):
            return None
        reply = message.get("reply_to_message") or {}
        if reply.get("from", {}).get("id") == self.bot_id:
            if header := JAR_HEADER.match(reply.get("text") or ""):
                return header[1]
        return None

    def registered(self, code):
        response = request(self.session, "Product.rich QR", "GET", REGISTRY_URL,
                           params={"lookup": code}, timeout=(3, 5))
        try:
            data = response.json()
        except ValueError:
            raise ProviderError("Product.rich QR", "invalid registry response") from None
        if (not isinstance(data, dict) or data.get("ok") is not True
                or data.get("code") != code or type(data.get("found")) is not bool):
            raise ProviderError("Product.rich QR", "invalid registry response")
        return data["found"]

    def handle(self, message, code):
        chat = message["chat"]["id"]
        if code == "owner-orders":
            if chat == self.owner:
                self.send_orders(chat, message["text"].strip())
            return
        if code == "owner-history":
            if chat == self.owner:
                self.send_history(chat, message["text"].strip())
            return
        try:
            registered = not code.endswith("0000") and self.registered(code)
        except ProviderError as error:
            logging.warning("%s", error)
            self.telegram.message(chat, "Реестр банок сейчас недоступен. Попробуй ещё раз открыть QR с этикетки.")
            return
        if not registered:
            self.telegram.message(chat, f"Банку {code} пока не нашла в реестре. Проверь код на этикетке.")
            return
        text = message["text"].strip().casefold()
        card = f"https://product.rich/qr/{code}/"
        header = f"Гранола Малиновская · {code}\nПартия №1\n\n"
        if text.startswith("/start"):
            answer = f"Привет, я Катрин. Это банка №{int(code[-4:])}. Что хочешь о ней узнать?"
            if self.db is not None:
                answer += (
                    ' Если нужен набор на три недели, ответь «Хочу заказать».'
                    '\nЕсли хочешь, чтобы Марк мог связаться с тобой и увидеть нашу переписку '
                    'об этой банке, ответь «Разрешаю связь».'
                )
            if self.channel_url:
                answer += f"\nКанал Марка Малиновского: {self.channel_url}"
        elif text == "разрешаю связь" and self.db is not None:
            answer = self.consent(message, code)
        elif text == "отзываю согласие" and self.db is not None:
            answer = self.withdraw_consent(message, code)
        elif (order := ORDER.fullmatch(text)) and self.db is not None:
            reply = message.get("reply_to_message") or {}
            if reply.get("from", {}).get("id") == self.bot_id and reply.get("text") == header + ORDER_HELP:
                answer = self.save_order(message, code, int(order[1]))
            else:
                answer = ORDER_HELP
        elif self.db is not None and any(word in text for word in ("заказ", "купить", "оплат", "доставк")):
            answer = ORDER_HELP
        elif any(word in text for word in ("кбжу", "калори", "белк", "жир", "сахар", "углев", "вес", "масса", "88")):
            answer = f"{NUTRITION} Значения расчётные.\n{card}"
        elif any(word in text for word in ("основател", "кто придумал", "кто создал")):
            answer = "Основатель — Марк Малиновский."
            if self.channel_url:
                answer += f"\nЕго канал: {self.channel_url}"
        elif any(word in text for word in ("состав", "ингредиент", "аллерг")):
            answer = f"Состав в процентах указан в карточке твоей банки:\n{card}"
        elif any(word in text for word in ("номер", "код", "какая", "партия", "партии", "ссылк")):
            answer = f"Карточка твоей банки:\n{card}"
        else:
            answer = "Могу подсказать состав и пищевую ценность или рассказать об основателе. Что тебя интересует?"
        self.telegram.api("sendMessage", {
            "chat_id": chat,
            "text": header + answer,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {"force_reply": True, "input_field_placeholder": "Вопрос о банке"},
        })
        if self.db is not None and not text.startswith("/start"):
            self.record_conversation(message, code, answer)

    @staticmethod
    def username(message):
        username = message["from"].get("username")
        return username if isinstance(username, str) and USERNAME.fullmatch(username) else None

    def consent(self, message, code):
        sent = message.get("date")
        message_id = message.get("message_id")
        if type(sent) is not int or sent <= 0 or type(message_id) is not int or message_id <= 0:
            return "Не удалось записать согласие. Пожалуйста, отправь его ещё раз."
        buyer = message["chat"]["id"]
        with self.db:
            self.db.execute("""
                INSERT INTO granola_contacts (buyer, jar_code, username, agreed_at, consent_message)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT (buyer, jar_code) DO NOTHING
            """, (buyer, code, self.username(message), sent, message_id))
        return (
            'Согласие сохранено. Марк сможет увидеть следующие сообщения об этой банке. '
            'Чтобы убрать доступ и удалить переписку из журнала банки, ответь «Отзываю согласие».'
        )

    def withdraw_consent(self, message, code):
        buyer = message["chat"]["id"]
        with self.db:
            self.db.execute("DELETE FROM granola_conversations WHERE buyer = ? AND jar_code = ?", (buyer, code))
            self.db.execute("DELETE FROM granola_contacts WHERE buyer = ? AND jar_code = ?", (buyer, code))
        return "Согласие отозвано, переписка об этой банке удалена из её журнала."

    def record_conversation(self, message, code, response):
        message_id, sent = message.get("message_id"), message.get("date")
        if type(message_id) is not int or message_id <= 0 or type(sent) is not int:
            return
        buyer = message["chat"]["id"]
        with self.db:
            self.db.execute("""
                INSERT INTO granola_conversations (buyer, jar_code, message_id, text, response)
                SELECT ?, ?, ?, ?, ? FROM granola_contacts
                WHERE buyer = ? AND jar_code = ? AND agreed_at <= ? AND consent_message < ?
                ON CONFLICT (buyer, jar_code, message_id) DO NOTHING
            """, (buyer, code, message_id, message["text"][:1500], response[:1500], buyer, code, sent, message_id))

    def save_order(self, message, code, packs):
        buyer = message["chat"]["id"]
        message_id, sent = message.get("message_id"), message.get("date")
        if type(message_id) is not int or message_id <= 0 or type(sent) is not int or sent <= 0:
            return "Не удалось записать заявку. Пожалуйста, отправь её ещё раз."
        username = self.username(message)
        with self.db:
            self.db.execute("""
                INSERT INTO granola_requests (buyer, username, jar_code, packs, message_id, submitted)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (buyer, message_id) DO NOTHING
            """, (buyer, username, code, packs, message_id, sent))
            order_id, saved_packs = self.db.execute(
                "SELECT id, packs FROM granola_requests WHERE buyer = ? AND message_id = ?",
                (buyer, message_id),
            ).fetchone()
        price = f"{saved_packs * PACK_PRICE:,}".replace(",", " ")
        return (
            f"Заявка №{order_id} принята. Наборов: {saved_packs}, банок: {saved_packs * PACK_JARS}. "
            f"В России стоимость наборов составит {price} ₽. Условия и способ оплаты сообщим при подтверждении. "
            "Оплата пока не проводилась."
        )

    def send_orders(self, chat, text):
        code = OWNER_ORDERS.fullmatch(text)[1]
        sql = "SELECT id, jar_code, username, buyer, packs FROM granola_requests"
        params = ()
        if code:
            sql += " WHERE jar_code = ?"
            params = (code,)
        rows = self.db.execute(sql + " ORDER BY id DESC LIMIT 10", params).fetchall()
        if not rows:
            self.telegram.message(chat, "Заявок пока нет.")
            return
        lines = []
        for order, jar, username, buyer, packs in rows:
            contact = f"@{username}" if username else f"Telegram ID {buyer}"
            lines.append(f"№{order} · {jar} · {contact} · наборов: {packs}")
        self.telegram.message(chat, "Последние заявки на гранолу:\n" + "\n".join(lines))

    def send_history(self, chat, text):
        code, buyer, before = OWNER_HISTORY.fullmatch(text).groups()
        if not buyer:
            rows = self.db.execute("""
                SELECT buyer, username FROM granola_contacts WHERE jar_code = ?
                ORDER BY agreed_at DESC LIMIT 20
            """, (code,)).fetchall()
            lines = [f"@{name} · {person_id}" if name else f"Telegram ID {person_id}" for person_id, name in rows]
            self.telegram.message(chat, "\n".join(lines) or "По этой банке пока нет контактов с согласием.")
            return
        sql = "SELECT message_id, text, response FROM granola_conversations WHERE jar_code = ? AND buyer = ?"
        params = (code, int(buyer))
        if before:
            sql += " AND message_id < ?"
            params += (int(before),)
        rows = self.db.execute(sql + " ORDER BY message_id DESC LIMIT 6", params).fetchall()
        if not rows:
            self.telegram.message(chat, "В журнале этой банки больше нет сообщений с этим человеком.")
            return
        if len(rows) > 5:
            self.telegram.message(chat, f"Более ранние сообщения: /granola_history {code} {buyer} {rows[4][0]}")
        for _, question, answer in reversed(rows[:5]):
            self.telegram.message(chat, f"Покупатель: {question}\nКатрин: {answer}")
