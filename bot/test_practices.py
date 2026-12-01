# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from .inbox_write import InboxPending, InboxWrites
from .main import Bot
from .practices import PRACTICE_RECORDED, PENDING, PracticeBook, practice_private_group_message
from .test_tracker import FakeGoogle, NOW


class PracticeSheets(FakeGoogle):
    def __init__(self, file_id):
        super().__init__()
        self.spreadsheet_id = file_id

    def read(self, area):
        match = re.fullmatch(r"'Входящие'!A(\d+):D\1", area)
        if match:
            idx = int(match[1]) - 2
            return [self.inbox[idx][:4]] if 0 <= idx < len(self.inbox) else []
        return super().read(area)


class PracticeTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.book = PracticeBook(self.db, InboxWrites(self.db))
        self.files = {2: PracticeSheets("base-b"), 3: PracticeSheets("base-c"), 7: PracticeSheets("base-a")}
        self.users = {2, 3, 7}

    def send(self, actor, number, text, reply=None, reply_author=None, chat=-100):
        return self.book.handle(self.files[actor], chat=chat, message_id=number,
                                source=f"test-{chat}-{number}", actor=actor, text=text,
                                received=NOW, tracker=7, reply_to=reply, reply_author=reply_author,
                                eligible=self.users.__contains__, sheet_for=self.files.get, update_id=number)

    def test_owner_private_normal_handler_and_ai_record_compatible_with_old_base(self):
        sheet = self.files[2]
        sheet.inbox.append(["legacy", 45601, "Telegram", "Историческая запись", "sample.ogg", "", "", ""])
        with tempfile.TemporaryDirectory() as directory:
            bot = Bot(Mock(), sheet, None, Path(directory), 2)
            bot.agent_name = "Катрин"
            try:
                message = {"chat": {"id": 2}, "message_id": 11, "text": "Хочу отмечать прогулки каждый день",
                           "date": int(NOW.timestamp())}
                bot.handle(80, message, NOW)
                bot.handle(80, message, NOW)
                bot.telegram.message.assert_called_with(2, PRACTICE_RECORDED)
            finally:
                bot.db.close()
        active = self.book.context(sheet, chat=2, reply_to=11, owner=2)
        self.assertEqual(len(active), 1)
        self.assertEqual((active[0]["period"], active[0]["initiator"], active[0]["minimum"]), ("каждый день", 2, None))
        self.assertEqual((len(sheet.inbox), len(sheet.events)), (3, 0))
        self.assertEqual(sheet.inbox[0][4], "sample.ogg")
        self.assertEqual(json.loads(sheet.inbox[-1][3])["status"], "active")

    def test_group_proposal_is_private_until_bound_participant_accepts(self):
        offer = "Давай делать каждый день 5 приседаний перед тем, как покурить"
        self.assertEqual(self.send(7, 11, offer, 8, 2), PENDING)
        self.assertEqual(self.send(7, 11, offer, 8, 2), PENDING)
        self.assertIsNone(self.send(3, 12, "Да", 11, 7))
        self.assertIsNone(self.send(2, 13, "Да", None, 7))
        self.assertFalse(any(f.inbox for f in self.files.values()))
        self.assertEqual(self.send(2, 14, "Согласен", 11, 7), PRACTICE_RECORDED)
        self.send(2, 14, "Согласен", 11, 7)
        self.send(2, 15, "Да", 11, 7)
        self.assertFalse(self.files[7].inbox)
        self.assertFalse(self.files[3].inbox)
        self.assertEqual(len(self.files[2].inbox), 1)
        entries = self.book.context(self.files[2], chat=-100, reply_to=11, owner=2)
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]["minimum"], entries[0]["unit"]), (5, "приседаний"))
        self.assertEqual(entries[0]["condition"], "перед тем, как покурить")
        self.assertEqual((entries[0]["subject"], entries[0]["initiator"]), (2, 7))
        self.assertFalse(self.book.context(self.files[2], chat=-101, reply_to=11, owner=2))

    def test_explicit_delegation_revocation_and_previous_pending_offer(self):
        self.send(2, 8, "Разрешаю трекеру назначать мне практики")
        decision = self.send(7, 9, "Предлагаю практику читать 10 страниц каждый день", 7, 2)
        self.assertEqual(decision, PRACTICE_RECORDED)
        self.assertEqual(json.loads(self.files[2].inbox[0][3])["basis"], "delegated")
        self.send(2, 10, "Отзываю право трекера назначать мне практики")
        self.assertEqual(self.send(7, 11, "Давай ходить каждый день", 7, 2), PENDING)
        self.book.leave(-100, 2)
        self.assertIsNone(self.send(2, 12, "Да", 11, 7))
        self.assertEqual(len(self.files[2].inbox), 1)
        self.assertFalse(self.files[7].inbox)

    def test_orphan_or_unauthorized_offer_refusal_chat_and_revocation(self):
        self.assertIsNone(self.send(2, 1, "Давай делать 12 приседаний", 8, 7))
        self.assertIsNone(self.send(7, 2, "Давай читать каждый день"))
        self.assertIsNone(self.send(2, 3, "Хочу читать прямо сейчас?"))
        self.send(7, 4, "Давай читать каждый день", 23, 3)
        self.send(3, 5, "Нет", 4, 7)
        self.assertIsNone(self.send(3, 6, "Да", 4, 7))
        self.send(7, 7, "Давай читать каждый день", 24, 2)
        self.users.remove(7)
        self.assertIsNone(self.send(2, 8, "Да", 7, 7))
        self.assertFalse(any(f.inbox for f in self.files.values()))
        self.send(2, 9, "Хочу читать каждый день")
        self.send(2, 10, "Отзываю практику", 9, 2)
        self.assertFalse(self.book.context(self.files[2], chat=-100, reply_to=None, owner=2))
        self.assertEqual(len(self.files[2].inbox), 2)

    def test_existing_unverified_row_cannot_confirm_success(self):
        self.send(2, 11, "Хочу читать каждый день")
        self.files[2].inbox[0][3] = "{}"
        with self.assertRaises(InboxPending):
            self.send(2, 11, "Хочу читать каждый день")

    def test_tracker_private_offer_owner_can_review_and_accept_in_group(self):
        from types import SimpleNamespace
        telegram = Mock()
        telegram.api.return_value = {"status": "member"}
        bot = SimpleNamespace(registered_sheet=self.files.get, inbox_writes=InboxWrites(self.db),
                              source_id=lambda user, msg: f"test-private-{user}-{msg}")
        quiet = SimpleNamespace(groups={-100: {"tracker": 7, "code": "friends"}}, db=self.db,
                                telegram=telegram, bot=bot, consent=lambda chat, user: 1 if user in self.users else None)

        def private(user, number, text):
            message = {"message_id": number, "chat": {"id": user}, "from": {"id": user}, "text": text}
            self.assertTrue(practice_private_group_message(quiet, number, message, NOW))
            return telegram.message.call_args.args[1]

        private(7, 11, "Предлагаю практику friends 2: читать 10 страниц каждый день")
        self.assertIn("Ожидающих предложений нет", private(3, 12, "/practice_offers"))
        self.assertFalse(any(f.inbox for f in self.files.values()))
        listing = private(2, 13, "/practice_offers")
        token = re.search(" · ([a-f0-9]{12})", listing)[1]
        self.assertEqual(self.send(3, 14, f"Принимаю практику {token}"), "Предложение недоступно.")
        self.assertEqual(self.send(2, 15, f"Принимаю практику {token}"), PRACTICE_RECORDED)
        self.assertEqual(self.send(2, 15, f"Принимаю практику {token}"), PRACTICE_RECORDED)
        self.assertEqual(len(self.files[2].inbox), 1)
        self.assertIn("Ожидающих предложений нет", private(2, 16, "/practice_offers"))
        private(7, 17, "Предлагаю практику friends 2: бегать каждый день")
        listing = private(2, 18, "/practice_offers")
        token = re.search(" · ([a-f0-9]{12})", listing)[1]
        self.assertEqual(private(2, 19, f"Принимаю практику {token}"), PRACTICE_RECORDED)
        self.assertEqual(len(self.files[2].inbox), 2)
        self.assertFalse(self.files[7].inbox)

    def test_late_offer_does_not_inherit_subsequent_delegation(self):
        self.send(2, 41, "Разрешаю трекеру назначать мне практики")
        self.assertEqual(self.send(7, 40, "Давай читать каждый день", 23, 2), PENDING)
        self.assertFalse(self.files[2].inbox)

    def test_delayed_grant_cannot_reverse_a_later_revocation(self):
        self.send(2, 20, "Разрешаю трекеру назначать мне практики")
        self.send(2, 30, "Отзываю право трекера назначать мне практики")
        self.send(2, 20, "Разрешаю трекеру назначать мне практики")
        self.assertEqual(self.send(7, 31, "Давай делать пять приседаний перед сном", 7, 2), PENDING)
        self.send(2, 32, "Согласен", 31, 7)
        current, = self.book.context(self.files[2], chat=-100, reply_to=31, owner=2)
        self.assertEqual(current["minimum"], 5)
