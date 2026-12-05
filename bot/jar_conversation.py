# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Public jar conversations on Katrin's existing Telegram poller."""

import logging
import re
from time import monotonic

from .providers import ProviderError, request


REGISTRY_URL = ("https://script.google.com/macros/s/"
                "AKfycbzk-FXV135o7RUx1KPcQxcoFLHzYNFZAv1BCwiqW_WjBoUjccvAE-sgh8ZBDWH-FB4/exec")
REGISTRY_CACHE_SECONDS = 15 * 60
JAR_CODE = re.compile(r"GR11[0-9]{4}")
START = re.compile(r"/start(?:@KatrinMalinBot)? +(GR11[0-9]{4})")
JAR_HEADER = re.compile(r"Гранола Малиновская · (GR11[0-9]{4})\n")
PEOPLE = re.compile(
    r"(?:(?:на|для) +)?([1-9][0-9]?|себя|меня|одного|одну|двоих|троих|четверых|пятерых|шестерых|семерых)"
    r"(?: +(?:человек[а]?|людей|персон[уы]?|набор[а-я]*))?\.?"
)
PEOPLE_WORDS = {"себя": 1, "меня": 1, "одного": 1, "одну": 1, "двоих": 2, "троих": 3,
                "четверых": 4, "пятерых": 5, "шестерых": 6, "семерых": 7}
OWNER_ORDERS = re.compile(r"/granola_orders(?: +(GR11[0-9]{4}))?")
OWNER_HISTORY = re.compile(r"/granola_history +(GR11[0-9]{4})(?: +([1-9][0-9]{0,15})(?: +([1-9][0-9]{0,15}))?)?")
CHANNEL = re.compile(r"https://t\.me/[A-Za-z][A-Za-z0-9_]{3,31}")
USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}")
SBP_PHONE = re.compile(r"\+7[0-9]{10}")
READY = re.compile(
    r"(?:да(?:,? +(?:готов[аы]?|хочу)(?: +оплатить)?)?|(?:я +)?готов[аы]?(?: +оплатить)?|хочу +оплатить|"
    r"как +оплатить|можно +оплатить|(?:пришлите +)?реквизиты|оплачу)(?: +сейчас)?[.!?]?"
)
NOT_READY = re.compile(r"(?:нет(?:,? +пока +нет)?|(?:пока +)?не +готов[аы]?(?: +оплатить)?)[.!]?")
TRANSFERRED = re.compile(
    r"(?:(?:я|уже) +)*(?:(?:деньги +)?перев[её]л[аи]?|оплатил[аи]?|перевод +отправлен)"
    r"(?: +(?:деньги|[0-9][0-9 ]*(?:₽|руб(?:лей|ля|\.)?)?))?[.!]?"
)

PACK_WEIGHT = 88
PACK_JARS = 21
JAR_PRICE = 200
PACK_PRICE = PACK_JARS * JAR_PRICE


def rubles(amount):
    return f"{amount:,}".replace(",", " ") + " ₽"


NUTRITION = f"В банке {PACK_WEIGHT} г: 404 ккал, белки 12,6 г, жиры 19,7 г, углеводы 45,3 г, из них сахара 13,8 г."
ORDER_HELP = (
    f"Заказы принимаем наборами по {PACK_JARS} банке на человека. Одна банка стоит {JAR_PRICE} ₽. "
    f"Набор на три недели — {rubles(PACK_PRICE)}. Часто берут для себя, детей или всей семьи. "
    "На сколько человек вам нужен заказ?"
)
DELIVERY_QUESTION = (
    "Куда доставить? Напишите город и адрес через запятую. "
    "Марк получит адрес, количество наборов и ваш контакт в Telegram для доставки."
)
JAR_ONLY = "Здесь я отвечаю о вашей банке гранолы «Малиновская»: могу подсказать состав, КБЖУ и условия заказа."


class JarConversation:
    def __init__(self, telegram, session, bot_id, *, db=None, owner=None, channel_url=None, sbp_phone=None,
                 verified_codes=""):
        self.telegram = telegram
        self.session = session
        self.bot_id = bot_id
        self.db = db
        self.owner = owner
        self.channel_url = channel_url if channel_url and CHANNEL.fullmatch(channel_url) else None
        self.sbp_phone = sbp_phone if sbp_phone and SBP_PHONE.fullmatch(sbp_phone) else None
        self.verified_codes = frozenset(code for code in re.split(r"[,\s]+", verified_codes)
                                        if JAR_CODE.fullmatch(code) and not code.endswith("0000"))
        self.registry_cache = {}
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
                CREATE TABLE IF NOT EXISTS granola_chats (
                    buyer INTEGER PRIMARY KEY,
                    jar_code TEXT NOT NULL,
                    message_id INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS granola_checkout (
                    buyer INTEGER NOT NULL,
                    jar_code TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    packs INTEGER,
                    order_id INTEGER,
                    message_id INTEGER NOT NULL,
                    PRIMARY KEY (buyer, jar_code)
                );
                CREATE TABLE IF NOT EXISTS granola_delivery (
                    order_id INTEGER PRIMARY KEY REFERENCES granola_requests(id),
                    destination TEXT NOT NULL,
                    payment_reported INTEGER
                );
            """)
            db.commit()

    @staticmethod
    def buyer(message):
        chat = message.get("chat", {})
        author = message.get("from", {})
        chat_id = chat.get("id")
        if (chat.get("type") != "private" or type(chat_id) is not int or chat_id <= 0
                or author.get("id") != chat_id or author.get("is_bot")):
            return None
        return chat_id

    @staticmethod
    def original(message):
        return not any(message.get(field) for field in ("forward_origin", "forward_date", "via_bot", "sender_chat"))

    def entry_code(self, message):
        if self.buyer(message) is None or not self.original(message):
            return None
        text = (message.get("text") or "").strip()
        if start := START.fullmatch(text):
            return start[1]
        if not text or text.startswith("/"):
            return None
        reply = message.get("reply_to_message") or {}
        if reply.get("from", {}).get("id") == self.bot_id:
            if header := JAR_HEADER.match(reply.get("text") or ""):
                return header[1]
        return None

    def active_jar(self, buyer, connection=None):
        db = self.db if connection is None else connection
        if db is not None:
            return db.execute("SELECT jar_code, message_id FROM granola_chats WHERE buyer = ?", (buyer,)).fetchone()
        return None

    def code(self, message, *, connection=None):
        buyer = self.buyer(message)
        if buyer is None:
            return None
        text = (message.get("text") or "").strip()
        original = self.original(message)
        if self.db is not None and buyer == self.owner and original:
            if OWNER_ORDERS.fullmatch(text):
                return "owner-orders"
            if OWNER_HISTORY.fullmatch(text):
                return "owner-history"
        active = self.active_jar(buyer, connection)
        if original and (start := START.fullmatch(text)):
            message_id = message.get("message_id")
            if active is None or (type(message_id) is int and message_id >= active[1]):
                return start[1]
        return active[0] if active else self.entry_code(message)

    def registered(self, code):
        if code in self.verified_codes:
            return True
        if self.registry_cache.get(code, 0) > monotonic():
            return True
        self.registry_cache.pop(code, None)
        response = request(self.session, "Product.rich QR", "GET", REGISTRY_URL,
                           params={"lookup": code}, timeout=(3, 5))
        try:
            data = response.json()
        except ValueError:
            raise ProviderError("Product.rich QR", "invalid registry response") from None
        if (not isinstance(data, dict) or data.get("ok") is not True
                or data.get("code") != code or type(data.get("found")) is not bool):
            raise ProviderError("Product.rich QR", "invalid registry response")
        if data["found"]:
            self.registry_cache[code] = monotonic() + REGISTRY_CACHE_SECONDS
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
        raw = (message.get("text") or "").strip() if self.original(message) else ""
        active = self.active_jar(chat)
        message_id = message.get("message_id")
        if active and type(message_id) is int and message_id < active[1]:
            raw = ""
        start = START.fullmatch(raw)
        is_start = start is not None and start[1] == code
        if active is None or active[0] != code:
            try:
                registered = not code.endswith("0000") and self.registered(code)
            except ProviderError as error:
                logging.warning("%s", error)
                self.telegram.message(chat, "Реестр банок сейчас недоступен. Попробуй ещё раз открыть QR с этикетки.")
                return
            if not registered:
                self.telegram.message(chat, f"Банку {code} пока не нашла в реестре. Проверь код на этикетке.")
                return
        if self.db is not None and type(message_id) is int and (active is None or is_start):
            with self.db:
                self.db.execute("""
                    INSERT INTO granola_chats VALUES (?, ?, ?)
                    ON CONFLICT (buyer) DO UPDATE SET jar_code = excluded.jar_code, message_id = excluded.message_id
                    WHERE excluded.message_id >= granola_chats.message_id
                """, (chat, code, message_id))
        text = raw.casefold()
        card = f"https://product.rich/qr/{code}/"
        header = f"Гранола Малиновская · {code}\nПартия №1\n\n"
        journal = False
        if is_start:
            answer = f"Привет, я Катрин. Это банка №{int(code[-4:])}. Что хочешь о ней узнать?"
            if self.db is not None:
                answer += (
                    ' Если нужен набор на три недели, ответь «Хочу заказать».'
                    '\nЕсли хочешь, чтобы Марк мог связаться с тобой и увидеть нашу переписку '
                    'об этой банке, ответь «Разрешаю связь».'
                )
            if self.channel_url:
                answer += f"\nВ благодарность основателю бренда Марку Малиновскому можно подписаться на его канал: {self.channel_url}"
        elif text == "разрешаю связь" and self.db is not None:
            answer = self.consent(message, code)
        elif text == "отзываю согласие" and self.db is not None:
            answer = self.withdraw_consent(message, code)
        elif self.db is not None and raw and not text.startswith("/") and (checkout := self.checkout(message, code, raw)):
            answer = checkout
        elif any(word in text for word in ("кбжу", "калори", "белк", "жир", "сахар", "углев", "вес", "масса", "88")):
            answer = f"{NUTRITION} Значения расчётные.\n{card}"
            journal = True
        elif any(word in text for word in ("основател", "кто придумал", "кто создал")):
            answer = "Основатель — Марк Малиновский."
            if self.channel_url:
                answer += f"\nВ благодарность за гранолу можно подписаться на его канал: {self.channel_url}"
            journal = True
        elif any(word in text for word in ("состав", "ингредиент", "аллерг")):
            answer = f"Состав в процентах указан в карточке твоей банки:\n{card}"
            journal = True
        elif any(word in text for word in ("номер", "код", "какая", "партия", "партии", "ссылк")):
            answer = f"Карточка твоей банки:\n{card}"
            journal = True
        else:
            prompt = self.checkout_prompt(chat, code) if raw and not text.startswith("/") else None
            answer = prompt or JAR_ONLY
            journal = prompt is None and bool(raw) and not text.startswith("/")
        self.telegram.api("sendMessage", {
            "chat_id": chat,
            "text": header + answer,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {"force_reply": True, "input_field_placeholder": "Вопрос о банке"},
        })
        if self.db is not None and journal:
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

    def checkout(self, message, code, raw):
        text = raw.casefold()
        buyer = message["chat"]["id"]
        message_id, sent = message.get("message_id"), message.get("date")
        if type(message_id) is not int or message_id <= 0 or type(sent) is not int or sent <= 0:
            return None
        stage, packs, order_id, previous = self.db.execute("""
            SELECT stage, packs, order_id, message_id FROM granola_checkout WHERE buyer = ? AND jar_code = ?
        """, (buyer, code)).fetchone() or (None, None, None, 0)
        wants_order = any(fragment in text for fragment in ("заказ", "купить", "сколько стоит", "цена"))
        ready = READY.fullmatch(text)
        transferred = TRANSFERRED.fullmatch(text)
        if message_id == previous:
            return self.checkout_answer(stage, packs, order_id)
        if message_id < previous:
            return None
        if (stage is None or stage == "reported") and wants_order:
            stage, packs, order_id = "people", None, None
        elif stage == "people" and (people := PEOPLE.fullmatch(text)):
            count = people[1]
            stage, packs = "delivery", int(count) if count.isdecimal() else PEOPLE_WORDS[count]
        elif stage == "delivery" and not (wants_order or ready) and (destination := self.delivery_address(raw)):
            with self.db:
                order_id = self.save_order(message, code, packs, destination)
                self.save_checkout(buyer, code, "ready", packs, order_id, message_id)
            return self.checkout_answer("ready", packs, order_id)
        elif stage == "ready" and ready:
            if not self.sbp_phone:
                return "Реквизиты для перевода пока недоступны. Марк сможет связаться с вами по заявке."
            stage = "instructions"
        elif stage == "instructions" and transferred:
            with self.db:
                self.db.execute("UPDATE granola_delivery SET payment_reported = ? WHERE order_id = ?",
                                (sent, order_id))
                self.save_checkout(buyer, code, "reported", packs, order_id, message_id)
            return self.checkout_answer("reported", packs, order_id)
        elif stage in ("ready", "instructions") and NOT_READY.fullmatch(text):
            return "Хорошо. Когда будете готовы, напишите «Готов оплатить» или «Готова оплатить»."
        elif (stage and (wants_order or ready or transferred or PEOPLE.fullmatch(text))) or (stage == "delivery" and "," in raw):
            return self.checkout_answer(stage, packs, order_id)
        elif stage is None and (ready or transferred):
            return "Сначала оформим заявку. Напишите «Хочу заказать», и я помогу посчитать сумму."
        else:
            return None
        with self.db:
            self.save_checkout(buyer, code, stage, packs, order_id, message_id)
        return self.checkout_answer(stage, packs, order_id)

    @staticmethod
    def delivery_address(raw):
        city, separator, address = raw.partition(",")
        address_hint = re.search(r"[0-9]|\b(?:ул|улица|проспект|просп|переулок|пер|проезд|набережная|наб|самовывоз)\b",
                                 address, re.IGNORECASE)
        if separator and city.strip() and address_hint and "?" not in raw and len(raw) <= 240:
            return " ".join(raw.split())
        return None

    def save_checkout(self, buyer, code, stage, packs, order_id, message_id):
        self.db.execute("""
            INSERT INTO granola_checkout VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (buyer, jar_code) DO UPDATE SET stage = excluded.stage, packs = excluded.packs,
                order_id = excluded.order_id, message_id = excluded.message_id
        """, (buyer, code, stage, packs, order_id, message_id))

    def checkout_prompt(self, buyer, code):
        if self.db is None:
            return None
        row = self.db.execute("""
            SELECT stage FROM granola_checkout WHERE buyer = ? AND jar_code = ? AND stage IN ('people', 'delivery')
        """, (buyer, code)).fetchone()
        return {"people": "Напишите, на сколько человек нужен заказ. Например, «на троих» или «3».",
                "delivery": DELIVERY_QUESTION}[row[0]] if row else None

    def checkout_answer(self, stage, packs, order_id):
        if stage == "people":
            return ORDER_HELP
        if stage == "delivery":
            return DELIVERY_QUESTION
        if stage == "reported":
            return f"Спасибо! Я отметила в заявке №{order_id}, что вы сообщили о переводе. Марк проверит поступление."
        price = rubles(packs * PACK_PRICE)
        if stage == "instructions":
            if not self.sbp_phone:
                return "Реквизиты для перевода пока недоступны. Марк сможет связаться с вами по заявке."
            return (
                f"Переведите {price} основателю бренда Марку Малиновскому по СБП на номер {self.sbp_phone}. "
                "После перевода напишите сюда «Перевёл» или «Перевела»."
            )
        return (
            f"Заявка №{order_id} принята. Наборов: {packs}, банок: {packs * PACK_JARS}. "
            f"Стоимость гранолы — {price}. Готовы оплатить?"
        )

    def save_order(self, message, code, packs, destination):
        buyer = message["chat"]["id"]
        message_id, sent = message["message_id"], message["date"]
        self.db.execute("""
            INSERT INTO granola_requests (buyer, username, jar_code, packs, message_id, submitted)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (buyer, message_id) DO NOTHING
        """, (buyer, self.username(message), code, packs, message_id, sent))
        order_id, = self.db.execute(
            "SELECT id FROM granola_requests WHERE buyer = ? AND message_id = ?", (buyer, message_id)
        ).fetchone()
        self.db.execute("INSERT OR IGNORE INTO granola_delivery (order_id, destination) VALUES (?, ?)",
                        (order_id, destination))
        return order_id

    def send_orders(self, chat, text):
        code = OWNER_ORDERS.fullmatch(text)[1]
        sql = """
            SELECT id, jar_code, username, buyer, packs, destination, payment_reported
            FROM granola_requests LEFT JOIN granola_delivery ON id = order_id
        """
        params = ()
        if code:
            sql += " WHERE jar_code = ?"
            params = (code,)
        rows = self.db.execute(sql + " ORDER BY id DESC LIMIT 10", params).fetchall()
        if not rows:
            self.telegram.message(chat, "Заявок пока нет.")
            return
        lines = []
        for order, jar, username, buyer, packs, destination, reported in rows:
            contact = f"@{username}" if username else f"Telegram ID {buyer}"
            line = f"№{order} · {jar} · {contact} · наборов: {packs} · {rubles(packs * PACK_PRICE)}"
            if destination:
                status = "клиент сообщил о переводе" if reported else "перевод не отмечен"
                line += f"\n{destination} · {status}"
            lines.append(line)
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
