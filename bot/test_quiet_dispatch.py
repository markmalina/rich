# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from .main import Bot
from .quiet_groups import QuietGroups, configured_tracking_groups
from .test_quiet_groups import message
from .test_rich_rules import RuleSheet
from .test_tracker import NOW, event


class DispatcherSheet(RuleSheet):
    def read(self, area):
        parsed = re.fullmatch(r"'Входящие'!A(\d+):D\1", area)
        if parsed:
            return [self.inbox[int(parsed[1]) - 2][:4]]
        if area == "'Действия'!A2:G":
            return super().read(area) + [["Практика", "Практики", "раз", "", "", "", "Практики"]]
        return super().read(area)


class QuietGroupDispatchTest(unittest.TestCase):
    def setUp(self):
        self.a, self.b = DispatcherSheet(), DispatcherSheet()
        self.a.spreadsheet_id, self.b.spreadsheet_id = "private-a", "private-b"
        self.model, self.tg, self.provisioner = Mock(), Mock(), Mock()
        self.model.plan.return_value = {"decision": "record", "continues": False, "extracted": None, "message": "",
                                        "events": [event("fact", action="Яблоко", quantity=2, unit="шт.")]}
        self.tg.api.side_effect = lambda method, _: ({"type": "supergroup"} if method == "getChat" else {"status": "administrator"})
        self.tg.message.return_value = {"message_id": 990}
        self.provisioner.provision.side_effect = self.provision
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.bot = Bot(self.tg, self.a, self.model, directory, 7, self.provisioner)
        self.addCleanup(self.bot.db.close)
        self.bot.bind_telegram_sources(12345)
        self.bot.agent_name = "Катрин"
        self.bot.rules = Mock()
        self.bot.rules.read.return_value = ("a" * 40, "Правила", [])
        self.bot.pilot_users = {8}
        self.bot.free_start = True
        self.bot.quiet_groups = QuietGroups(self.bot, 12345, configured_tracking_groups(
            '[{"chat":-1001,"code":"echo","members":[7,8],"tracker":7}]'))
        self.enterContext(patch("bot.main.Sheets", side_effect=lambda file, *, session: {"private-b": self.b}[file]))

    def provision(self, state, save):
        if not state:
            save({"ready": True, "base": "private-b"})
        return self.b

    def send(self, update_id, msg, kind="message"):
        incoming = {"update_id": update_id, kind: msg}
        self.bot.receive([incoming])
        self.bot.process_update(incoming)
        self.bot.quiet_groups.process(update_id + 1)

    def private(self, user, number, text, **fields):
        return {"chat": {"type": "private", "id": user}, "from": {"id": user},
                "message_id": number, "date": int(NOW.timestamp()), "text": text, **fields}

    def test_two_users_through_private_group_edit_and_denial(self):
        self.send(1, self.private(8, 1, "/start"))
        self.send(2, self.private(7, 2, "/track_group echo"))
        self.send(3, self.private(8, 2, "/track_group echo"))
        self.send(4, self.private(7, 3, "Два яблока"))
        self.send(5, self.private(8, 3, "Два яблока"))
        self.send(6, message(-1001, 7, 4))
        self.send(7, message(-1001, 8, 5))
        self.send(8, message(-1001, 8, 5, text="Не сделал", edit_date=int(NOW.timestamp()) + 1), "edited_message")
        self.send(9, message(-1001, 7, 5, text="Это было моё", edit_date=int(NOW.timestamp()) + 2), "edited_message")
        self.send(10, message(-1001, 9, 6))
        self.send(11, message(-2000, 7, 7))
        self.send(12, self.private(8, 4, "/untrack_group echo"))
        self.send(13, message(-1001, 8, 8))
        self.assertEqual([r[8] for r in self.a.events], [self.bot.source_id(7, 3), self.bot.source_id(-1001, 4)])
        self.assertEqual([r[8] for r in self.b.events], [
            self.bot.source_id(8, 3), self.bot.source_id(-1001, 5), self.bot.source_id(-1001, 5) + "-r1"])
        self.assertEqual([r[4] for r in self.b.events], [2, 2, 0])
        self.assertTrue(all(call.args[0] > 0 for call in self.tg.message.call_args_list))

    def test_explicit_private_practice_answer_on_unrelated_tracker_prompt(self):
        self.send(1, self.private(8, 1, "/start"))
        self.send(2, self.private(7, 2, "/track_group echo"))
        self.send(3, self.private(8, 2, "/track_group echo"))
        self.send(4, message(-1001, 8, 21, text="Хочу читать 5 страниц ежедневно"))
        self.send(5, message(-1001, 8, 23, text="Сделал", reply_to_message={"message_id": 22, "from": {"id": 7}}))
        self.send(6, self.private(8, 3, "читать 5 страниц ежедневно", reply_to_message={"message_id": 990}))
        self.assertEqual([r[4] for r in self.b.events], [5])
        self.assertFalse(self.a.inbox)

    def test_edit_with_pending_write_withdraws_previous_success_reaction(self):
        def api(method, body):
            if method == "getChat":
                return {"type": "supergroup"}
            if method == "getChatMember":
                return {"status": "administrator"}
            return True
        self.tg.api.side_effect = api
        self.bot.quiet_groups.groups[-1001]["reaction"] = "👍"
        self.send(1, self.private(7, 1, "/track_group echo"))
        self.send(2, message(-1001, 7, 2))
        self.model.plan.return_value = {"decision": "clarify"}
        self.send(3, message(-1001, 7, 2, text="Потянулся", edit_date=int(NOW.timestamp()) + 1), "edited_message")
        receipts = [c.args[1]["reaction"] for c in self.tg.api.call_args_list if c.args[0] == "setMessageReaction"]
        self.assertEqual(receipts, [[{"type": "emoji", "emoji": "👍"}], []])
        self.assertEqual(len(self.a.events), 1)

    def test_forwarded_private_command_does_not_opt_a_participant_into_group_tracking(self):
        self.send(1, self.private(8, 1, "/start"))
        self.send(2, self.private(8, 2, "/track_group echo", forward_origin={"type": "user", "sender_user": {"id": 7}}))
        self.send(3, message(-1001, 8, 5))
        self.assertIsNone(self.bot.quiet_groups.consent(-1001, 8))
        self.assertFalse(self.b.events)
