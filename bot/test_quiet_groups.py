# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from .main import Bot
from .providers import ProviderError
from .quiet_groups import QuietGroups, configured_tracking_groups
from .test_rich_rules import RuleSheet
from .test_tracker import NOW, event


def message(chat, user, number=17, **fields):
    return {"chat": {"type": "supergroup", "id": chat}, "from": {"id": user}, "message_id": number,
            "date": int(NOW.timestamp()), "text": "Подтянулся 12 раз", **fields}


class QuietGroupsTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.telegram, self.model = Mock(), Mock()
        self.a = RuleSheet()
        self.b = RuleSheet("Другое личное правило")
        self.b.spreadsheet_id = "second-private-base"
        self.bot = Bot(self.telegram, self.a, self.model, Path(directory), 7)
        self.addCleanup(self.bot.db.close)
        self.bot.registered_sheet = Mock(side_effect={7: self.a, 8: self.b}.get)
        self.bot.rules = Mock()
        self.bot.rules.read.side_effect = lambda sheet: ("b" * 40, "Общие правила", [[sheet.local]])
        self.model.plan.return_value = {"decision": "record",
                                       "events": [event("fact", action="Яблоко", quantity=12, unit="шт.")] }
        groups = configured_tracking_groups('[{"chat":-1001,"code":"a","members":[7,8],"reaction":"👍"},'
                                             '{"chat":-1002,"code":"b","members":[7]}]')
        self.telegram.api.side_effect = self.api
        self.groups = QuietGroups(self.bot, 999, groups)
        self.groups.private_command(1, 7, "/track_group a")
        self.groups.private_command(2, 7, "/track_group b")
        self.groups.private_command(3, 8, "/track_group a")
        self.telegram.reset_mock()

    def api(self, method, body):
        if method == "getChat":
            return {"type": "supergroup"}
        if method == "getChatMember":
            return {"status": "administrator" if body["user_id"] == 999 else "member"}
        if method == "setMessageReaction":
            expected = self.a if body["message_id"] == 17 else self.b
            self.assertTrue(expected.events)
            return True
        self.fail(method)

    def test_distinct_sources_quiet_and_at_most_one_reaction_per_delivery(self):
        self.groups.receive(4, message(-1001, 7), NOW)
        self.groups.receive(5, message(-1002, 7), NOW)
        self.groups.receive(6, message(-1001, 8, 18), NOW)
        self.groups.receive(7, message(-1001, 7), NOW)
        self.groups.process(8)
        self.groups.process(8)
        self.groups.receive(8, message(-1001, 7), NOW)
        self.groups.process(9)
        self.assertEqual({r[8] for r in self.a.events}, {"tgg-1001-17", "tgg-1002-17"})
        self.assertEqual([r[8] for r in self.b.events], ["tgg-1001-18"])
        self.assertEqual([r[4] for r in self.a.events], [12, 12])
        self.assertEqual(self.model.plan.call_count, 3)
        self.assertEqual(self.bot.event_writes.due(99, 1_000_000_000_000), [])
        self.telegram.message.assert_not_called()
        reactions = [call.args[1] for call in self.telegram.api.call_args_list if call.args[0] == "setMessageReaction"]
        self.assertEqual([body["message_id"] for body in reactions], [17, 18])

    def test_filters_unapproved_sources_removes_quotes_and_rechecks_revocation(self):
        hidden = {"type": "hidden_user", "sender_user_name": "Original sender"}
        self.groups.receive(4, message(-1001, 97), NOW)
        self.groups.receive(5, message(-9999, 7), NOW)
        self.groups.receive(6, message(-1001, 7, forward_origin=hidden), NOW)
        self.groups.receive(7, message(-1001, 7, sender_chat={"id": -1001}), NOW)
        own = dict(message(-1001, 7), text="🔒 секрет\nМоя отметка", reply_to_message={"text": "unapproved"},
                   entities=[{"type": "blockquote", "offset": 0, "length": 9}])
        self.groups.receive(8, own, NOW)
        self.groups.receive(9, message(-1001, 8, 18), NOW)
        self.groups.private_command(10, 8, "/untrack_group a")
        self.telegram.reset_mock()
        self.groups.process(11)
        self.model.plan.assert_called_once()
        payload = self.model.plan.call_args.args[1]
        self.assertEqual(payload["text"], "Моя отметка")
        self.assertNotIn("unapproved", str(payload))
        self.assertFalse(self.b.inbox)
        self.telegram.message.assert_not_called()

    def test_retries_readback_and_keeps_a_confirmed_entry_when_reaction_is_unavailable(self):
        self.a.fail_stamp = True
        self.groups.receive(4, message(-1001, 7), NOW)
        self.groups.process(5)
        self.assertFalse(self.a.events)
        self.assertNotIn("setMessageReaction", [call.args[0] for call in self.telegram.api.call_args_list])
        self.assertTrue(self.bot.event_writes.find(7, 4))
        self.a.fail_stamp = False
        self.bot.db.execute("UPDATE quiet_group_inputs SET next_check=0")

        def rejects_reaction(method, body):
            if method == "setMessageReaction":
                self.assertEqual(len(self.a.events), 1)
                raise ProviderError("Telegram", 400)
            return self.api(method, body)

        self.telegram.api.side_effect = rejects_reaction
        self.groups.process(5)
        self.groups.process(5)
        self.assertEqual(len(self.a.events), 1)
        self.assertEqual(len(self.a.inbox), 1)
        self.assertEqual(self.bot.db.execute("SELECT reaction FROM quiet_group_inputs").fetchone(), ("unavailable",))
        self.model.plan.assert_called_once()
        self.telegram.message.assert_not_called()

    def test_voice_archive_and_transcript_belong_to_the_sending_participant(self):
        archive = Path(__file__).with_name("voice-sample.ogg").read_bytes()
        self.telegram.media.return_value = archive
        self.model.transcribe.return_value = "Съел яблоко."
        directory = self.bot.participant_directory(8)
        directory.mkdir(parents=True)
        voice = dict(message(-1001, 8, 18, voice={"file_id": "fixture-voice", "mime_type": "audio/ogg"}), text="")
        self.groups.receive(4, voice, NOW)
        self.groups.process(5)
        self.model.transcribe.assert_called_once_with("voice.ogg", archive, "audio/ogg")
        ref = self.b.inbox[0][4]
        self.assertEqual((directory / ref).read_bytes(), archive)
        self.assertEqual(self.b.inbox[0][5], "Съел яблоко.")
        self.assertFalse(self.a.inbox)
        self.telegram.message.assert_not_called()
