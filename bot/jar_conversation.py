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


class JarConversation:
    def __init__(self, telegram, session, bot_id):
        self.telegram = telegram
        self.session = session
        self.bot_id = bot_id

    def code(self, message):
        chat = message.get("chat", {})
        author = message.get("from", {})
        chat_id = chat.get("id")
        if (chat.get("type") != "private" or type(chat_id) is not int or chat_id <= 0
                or author.get("id") != chat_id or author.get("is_bot")
                or any(message.get(field) for field in ("forward_origin", "forward_date", "via_bot", "sender_chat"))):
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
        if text.startswith("/start"):
            answer = "Привет, я Катрин. Что хочешь узнать про свою банку?"
        elif any(word in text for word in ("состав", "ингредиент", "аллерг")):
            answer = "Состав и аллергены проверь на этикетке этой банки."
        elif any(word in text for word in ("где", "кто", "партия", "партии", "серге")):
            answer = "Эту гранолу приготовили у Сергея в первой промышленной партии."
        elif any(word in text for word in ("номер", "код", "какая", "ссылк")):
            answer = f"Карточка твоей банки: https://product.rich/qr/{code}/"
        else:
            answer = "Могу подсказать номер банки, рассказать о партии или открыть карточку. Что тебя интересует?"
        self.telegram.api("sendMessage", {
            "chat_id": chat,
            "text": f"Гранола Малиновская · {code}\nПервая промышленная партия у Сергея\n"
                    f"Банка №{int(code[4:])}\n\n{answer}",
            "reply_markup": {"force_reply": True, "input_field_placeholder": "Вопрос о банке"},
        })
