# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import re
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

    def test_clarification_survives_restart_and_accepts_only_bound_private_reply(self):
        record = self.model.plan.return_value
        self.model.plan.side_effect = [{"decision": "clarify"}, record]
        self.telegram.message.return_value = {"message_id": 750}
        self.groups.receive(4, message(-1001, 7), NOW)
        self.groups.process(5)
        self.assertFalse(self.a.inbox)
        self.groups = QuietGroups(self.bot, 999, self.groups.groups)
        answer = {"message_id": 90, "text": "Речь о яблоках", "reply_to_message": {"message_id": 750}}
        self.assertFalse(self.groups.answer(5, 8, answer))
        self.assertFalse(self.groups.answer(6, 7, {"message_id": 99, "text": "Другая запись"}))
        self.assertTrue(self.groups.answer(7, 7, answer))
        self.assertTrue(self.groups.answer(7, 7, answer))
        self.groups.process(8)
        self.assertEqual(len(self.a.inbox), 1)
        self.assertIn("Речь о яблоках", self.a.inbox[0][3])
        self.assertEqual(len(self.a.events), 1)
        self.assertFalse(self.b.events)

    def test_blocked_dm_allows_same_owner_group_reply_and_withdrawal_cancels(self):
        self.model.plan.return_value = {"decision": "clarify"}
        self.telegram.message.side_effect = ProviderError("Telegram", 403)
        self.groups.receive(4, message(-1001, 7), NOW)
        self.groups.receive(5, message(-1001, 8, 18), NOW)
        self.groups.process(6)
        self.telegram.message.side_effect = None
        self.groups.private_command(6, 8, "/untrack_group a")
        self.groups.private_command(7, 8, "/track_group a")
        self.assertFalse(self.groups.answer(8, 8, {"text": "Да", "reply_to_message": {"message_id": 18}}, -1001))
        self.model.plan.return_value = {"decision": "record", "events": [event("fact", action="Яблоко")]}
        self.groups.receive(9, message(-1001, 7, 21, text="Яблоки", reply_to_message={"message_id": 17}), NOW)
        self.groups.process(10)
        self.assertEqual(len(self.a.events), 1)
        self.assertFalse(self.b.events)

    def test_edit_preserves_source_history_deduplicates_and_changes_completion_to_skip(self):
        from .ledger import current_events
        self.groups.receive(4, message(-1001, 7), NOW)
        self.groups.process(5)
        self.model.plan.return_value = {"decision": "record", "events": [event("fact", action="Яблоко", quantity=5)]}
        changed = message(-1001, 7, text="Было пять", edit_date=int(NOW.timestamp()) + 1)
        self.groups.receive(5, changed, NOW, edited=True)
        self.groups.receive(5, changed, NOW, edited=True)
        self.groups.process(6)
        self.groups.receive(6, message(-1001, 7, text="не сделал", edit_date=int(NOW.timestamp()) + 3),
                            NOW, edited=True)
        self.groups.receive(7, changed, NOW, edited=True)
        self.groups.process(8)
        self.assertEqual([r[4] for r in self.a.events], [12, 5, 0])
        self.assertEqual(len({r[11] for r in self.a.events}), 1)
        self.assertEqual([r[4] for r in current_events(self.a.events)], [0])
        self.assertEqual(len(self.a.inbox), 3)
        self.assertFalse(self.b.events)

    def test_explicit_cancellation_retracts_source_and_changed_binding_cannot_write(self):
        from .ledger import current_events
        self.groups.receive(4, message(-1001, 7), NOW)
        self.groups.process(5)
        reply = message(-1001, 7, 40, text="отмени отметку", reply_to_message={"message_id": 17, "from": {"id": 7}})
        self.groups.receive(5, reply, NOW)
        self.groups.process(6)
        self.assertEqual(current_events(self.a.events), [])
        self.assertEqual(len(self.a.events), 2)
        self.bot.registered_sheet.side_effect = lambda _: self.b
        self.groups.receive(6, message(-1001, 7, text="12 раз", edit_date=int(NOW.timestamp()) + 2), NOW, edited=True)
        self.groups.process(7)
        self.assertEqual(len(self.b.inbox), 0)

    def test_edits_from_unseen_or_rejoined_user_do_not_acquire_another_source(self):
        self.groups.receive(4, message(-1001, 7), NOW)
        self.groups.process(5)
        edit = {"text": "Исправил", "edit_date": int(NOW.timestamp()) + 1}
        self.groups.receive(5, message(-1001, 8, **edit), NOW, edited=True)
        self.groups.receive(6, message(-1001, 8, 444, **edit), NOW, edited=True)
        self.groups.private_command(7, 7, "/untrack_group a")
        self.groups.private_command(8, 7, "/track_group a")
        self.groups.receive(9, message(-1001, 7, **edit), NOW, edited=True)
        self.groups.process(10)
        self.assertEqual(len(self.a.events), 1)
        self.assertEqual(len(self.b.events), 0)


    def test_group_proposal_consent_two_distinct_completions_and_skip(self):
        class PracticeRuleSheet(RuleSheet):
            def read(self, area):
                match = re.fullmatch(r"'Входящие'!A(\d+):D\1", area)
                if match:
                    return [self.inbox[int(match[1]) - 2][:4]]
                if area == "'Действия'!A2:G":
                    return super().read(area) + [["Практика", "Практики", "раз", "", "", "", "Практики"]]
                return super().read(area)

        self.b = PracticeRuleSheet()
        self.b.spreadsheet_id = "second-private-base"
        self.bot.registered_sheet.side_effect = {7: self.a, 8: self.b}.get
        self.groups.groups[-1001].update(tracker=7, reaction=None)
        reply_b = {"message_id": 45, "from": {"id": 8}}
        self.groups.receive(4, message(-1001, 7, 46, text="Давай читать 5 страниц ежедневно", reply_to_message=reply_b), NOW)
        self.groups.process(5)
        self.assertFalse(self.b.inbox)
        reply_tracker = {"message_id": 46, "from": {"id": 7}}
        self.groups.receive(5, message(-1001, 8, 47, text="да", reply_to_message=reply_tracker), NOW)
        self.groups.process(6)
        self.assertEqual(len(self.b.inbox), 1)
        self.assertFalse(self.b.events)
        for update_id, mark in [(6, "сделал"), (7, "сделал"), (8, "сегодня пропустил")]:
            entry = message(-1001, 8, 50 + update_id, text=mark, reply_to_message=reply_tracker)
            self.groups.receive(update_id, entry, NOW)
            self.groups.receive(update_id, entry, NOW)
            self.groups.process(update_id + 1)
        self.assertEqual([r[4] for r in self.b.events], [5, 5, 0])
        self.assertEqual(len({r[11] for r in self.b.events}), 3)
        self.assertEqual(len({r[2].split("[")[1] for r in self.b.events}), 1)
        self.assertFalse(self.a.inbox)
        self.model.plan.assert_not_called()
        self.telegram.message.assert_not_called()

    def test_edited_message_is_routed_once_only_to_quiet_group(self):
        self.bot.quiet_groups = self.groups
        edited = {"update_id": 8, "edited_message": message(-1001, 7, edit_date=int(NOW.timestamp()) + 1)}
        self.groups.receive(4, message(-1001, 7), NOW)
        self.groups.process(5)
        self.bot.receive([edited])
        self.bot.process_update(edited)
        self.bot.process_update(edited)
        self.groups.process(9)
        self.assertEqual([r[8] for r in self.a.events], ["tgg-1001-17", "tgg-1001-17-r1"])
        self.assertEqual(len({r[11] for r in self.a.events}), 1)

    def test_tracker_forward_needs_subject_and_explicit_new_or_verified_existing_source(self):
        self.groups.groups[-1001].update(tracker=7, reaction=None)
        forward = {"type": "user", "sender_user": {"id": 8}, "date": int(NOW.timestamp())}
        self.groups.receive(4, message(-1001, 7, 22, forward_origin=forward), NOW)
        self.groups.process(5)
        self.assertFalse(self.b.inbox)
        self.model.plan.assert_not_called()
        def confirmation(number, target, text, actor=8):
            return message(-1001, actor, number, text=text,
                           reply_to_message={"message_id": target, "from": {"id": 7}, "forward_origin": forward})
        self.groups.receive(5, confirmation(23, 22, "подтверждаю новую отметку", actor=7), NOW)
        self.groups.process(6)
        self.assertFalse(self.a.inbox)
        self.groups.receive(6, confirmation(24, 22, "подтверждаю новую отметку"), NOW)
        self.groups.process(7)
        self.assertEqual(len(self.b.inbox), 1)
        self.assertIn("переслал трекер 7", self.b.inbox[0][2])
        self.assertEqual(len(self.b.events), 1)
        self.groups.receive(7, message(-1001, 7, 25, forward_origin=forward), NOW)
        self.groups.receive(8, confirmation(26, 25, "уже учтено https://t.me/c/1/24"), NOW)
        self.groups.process(9)
        self.assertFalse(self.a.inbox)
        self.assertEqual(len(self.b.events), 1)
        self.assertEqual(self.model.plan.call_count, 1)
        self.assertTrue(all(call.args[0] == 8 for call in self.telegram.message.call_args_list))

    def test_forwarded_report_revocation_invalidates_scheduled_confirmation(self):
        self.groups.groups[-1001].update(tracker=7, reaction=None)
        forward = {"type": "user", "sender_user": {"id": 8}, "date": int(NOW.timestamp())}
        self.groups.receive(4, message(-1001, 7, 22, forward_origin=forward), NOW)
        self.groups.receive(5, message(-1001, 8, 24, text="подтверждаю новую отметку",
                                       reply_to_message={"message_id": 22, "from": {"id": 7}}), NOW)
        self.groups.private_command(6, 7, "/untrack_group a")
        self.groups.private_command(7, 7, "/track_group a")
        self.groups.process(8)
        self.assertFalse(self.a.inbox)
        self.assertFalse(self.b.inbox)
        self.model.plan.assert_not_called()
