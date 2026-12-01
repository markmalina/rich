# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call

from .event_write import EVENTS, INBOX
from .ledger import INBOX_HEADERS
from .main import OWNER_VOICE_PROBE_CAPTION, Bot, bound_base_ids, pilot_user_ids
from .providers import ProviderError
from .rich_rules import LOCAL_RULES, REVISION_HEADER, RULE_TAB, RichRules, read_manifest_range
from .test_tracker import FakeGoogle, NOW, event
from tracking.rules_migration import rule_rows


class RuleSheet(FakeGoogle):
    def __init__(self, local="Личное правило A"):
        super().__init__()
        self.local = local
        self.stamps = {}
        self.fail_stamp = False

    def read(self, area):
        if area == f"'{INBOX}'!A1:H1":
            return [INBOX_HEADERS]
        if area == f"'{EVENTS}'!I1":
            return [["ID входящего"]]
        if area == RULE_TAB:
            return rule_rows("tracker-test")
        if area == LOCAL_RULES:
            return [[self.local]]
        if area == "'Входящие'!I1":
            return [[REVISION_HEADER]]
        if area.startswith("'Входящие'!F"):
            row = int(area.rpartition("F")[2]) - 2
            return [[self.inbox[row][5]]]
        if area.startswith("'Входящие'!I"):
            return self.stamps.get(area, [])
        return super().read(area)

    def update(self, area, values):
        if area.startswith("'Входящие'!I"):
            if self.fail_stamp:
                raise ProviderError("Google Sheets", 503)
            self.stamps[area] = values
        super().update(area, values)


class LiveRulesTest(unittest.TestCase):
    def setUp(self):
        self.rules = RichRules(Mock(), "tracker-test")
        self.rules.resolve = Mock(return_value="a" * 40)
        self.rules.document = Mock(side_effect=lambda sha, name: f"{name} {sha}")

    def test_manifest_reads_legacy_range_and_does_not_repeat_an_access_denial(self):
        for provider, status in (("Google Sheets", 400),
                                 ("Apps Script", "operation rejected (unsupported operation)")):
            with self.subTest(provider=provider):
                sheet = Mock()
                rules = [["Личный пункт"]]
                sheet.read.side_effect = [ProviderError(provider, status), rules]
                self.assertEqual(read_manifest_range(sheet, LOCAL_RULES), rules)
                self.assertEqual(sheet.read.call_args_list, [call(LOCAL_RULES), call("'Правило'!A7:D50")])
        denied = Mock()
        denied.read.side_effect = ProviderError("Google Sheets", 403)
        with self.assertRaises(ProviderError):
            read_manifest_range(denied, LOCAL_RULES)
        denied.read.assert_called_once_with(LOCAL_RULES)

    def test_refreshes_coherently_and_keeps_local_rules_isolated(self):
        first = self.rules.read(RuleSheet())
        second = self.rules.read(RuleSheet("Личное правило B"))
        self.assertEqual(first[:2], second[:2])
        self.assertNotEqual(first[2], second[2])
        self.assertEqual(self.rules.resolve.call_count, 2)
        self.assertEqual(self.rules.document.call_count, 3)
        self.rules.document.assert_any_call("a" * 40, "diary-prompt.md")
        self.rules.resolve.return_value = "b" * 40
        third = self.rules.read(RuleSheet())
        self.assertEqual(third[0], "b" * 40)
        self.assertNotIn("a" * 40, third[1])
        self.assertEqual(self.rules.document.call_count, 6)
        self.rules.resolve.side_effect = ProviderError("Rich", 503)
        with self.assertRaises(ProviderError):
            self.rules.read(RuleSheet())

    def test_private_route_passes_bundled_diary_prompt_without_a_rule_tab(self):
        sheet, telegram, model = RuleSheet(), Mock(), Mock()
        model.plan.return_value = {"decision": "clarify", "continues": False, "extracted": None,
                                   "message": "Как учесть травяной настой?", "events": []}
        message = {"chat": {"id": 7}, "from": {"id": 7}, "message_id": 5,
                   "text": "Выпил травяной настой", "date": int(NOW.timestamp())}
        with TemporaryDirectory() as root:
            bot = Bot(telegram, sheet, model, Path(root), 7)
            try:
                bot.agent_name = "Катрин"
                bot.dispatch(5, message, NOW)
            finally:
                bot.db.close()
        instructions, payload, *_ = model.plan.call_args.args
        self.assertIn("Правила ведения Дневника Rich", instructions)
        self.assertEqual((payload["channel"], payload["assistant"]), ("private", "Катрин"))
        self.assertFalse(sheet.events)

    def test_recovery_does_not_replan_prepared_events_after_changes(self):
        sheet, telegram, model = RuleSheet(), Mock(), Mock()
        model.plan.return_value = {
            "decision": "record", "continues": False, "message": "",
            "events": [event("fact", action="Завтрак", time="06:20", quantity=80, unit="г")],
        }
        message = {"chat": {"id": 7}, "from": {"id": 7}, "message_id": 5,
                   "text": "В 6:20 съел 80 г гранолы", "date": int(NOW.timestamp())}
        with TemporaryDirectory() as root:
            bot = Bot(telegram, sheet, model, Path(root), 7)
            bot.rules = self.rules
            self.rules.resolve.side_effect = ProviderError("Rich", 503)
            bot.process_private(5, message, NOW)
            self.assertEqual(len(sheet.inbox), 1)
            self.assertFalse(sheet.events)
            model.plan.assert_not_called()
            self.assertTrue(bot.inbox_writes.waiting(7))

            self.rules.resolve.side_effect = None
            sheet.fail_stamp = True
            bot.reconcile_inbox(6)
            self.assertFalse(sheet.events)
            self.assertEqual(bot.event_writes.find(7, 5).rules_revision, "a" * 40)
            bot.db.close()

            sheet.fail_stamp = False
            self.rules.resolve.return_value = "b" * 40
            bot = Bot(telegram, sheet, model, Path(root), 7)
            try:
                bot.rules = self.rules
                bot.reconcile_events(6)
                self.assertEqual(sheet.stamps["'Входящие'!I2"], [["a" * 40]])
                self.assertEqual(len(sheet.events), 1)
                self.assertEqual(len(sheet.inbox), 1)
                self.assertIn("Записал", telegram.message.call_args.args[1])
                self.assertEqual(model.plan.call_count, 1)
            finally:
                bot.db.close()


class FreeStartTest(unittest.TestCase):
    def test_pilot_allowlist_accepts_only_positive_telegram_ids(self):
        self.assertEqual(pilot_user_ids("[8, 9]"), {8, 9})
        for raw in ('{}', '["8"]', '[true]', '[-8]', '[0]', '[1000000000000000000]'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                pilot_user_ids(raw)

    def test_queued_start_and_first_report_reuse_the_pair_after_restart(self):
        telegram, sheet, provisioner, model = Mock(), RuleSheet(), Mock(), Mock()
        model.plan.return_value = {
            "decision": "record", "continues": False, "message": "",
            "events": [event("fact", action="Завтрак", quantity=80, unit="г")],
        }
        states = []

        def provision(state, save):
            states.append(state)
            if state is None:
                save({"key": "initial"})
                raise ProviderError("Google pilot", 503)
            if not state.get("ready"):
                save({"key": "initial", "base": sheet.spreadsheet_id, "ready": True})
            return sheet

        provisioner.provision.side_effect = provision
        message = {"chat": {"id": 8}, "from": {"id": 8}, "message_id": 1,
                   "text": "/start", "date": int(NOW.timestamp())}
        report = dict(message, message_id=2, text="Съел 80 г гранолы")
        outsider = dict(message, chat={"id": 9}, **{"from": {"id": 9}})
        with TemporaryDirectory() as root:
            bot = Bot(telegram, None, model, Path(root), 7, provisioner)
            bot.free_start = True
            bot.pilot_users = {8}
            bot.dispatch(1, outsider, NOW)
            provisioner.provision.assert_not_called()
            self.assertFalse(bot.participant_directory(9).exists())
            bot.process_private(1, message, NOW)
            bot.process_private(2, report, NOW)
            bot.db.close()
            bot = Bot(telegram, None, model, Path(root), 7, provisioner)
            bot.free_start = True
            bot.pilot_users = {8}
            try:
                bot.reconcile_inbox(3)
                bot.reconcile_inbox(3)
                bot.process_private(3, dict(message, message_id=3), NOW)
                self.assertIsNotNone(bot.registered_sheet(8))
                bot.pilot_users = set()
                self.assertIsNone(bot.registered_sheet(8))
            finally:
                bot.db.close()
        self.assertEqual(len(sheet.events), 1)
        self.assertEqual(states.count(None), 1)
        self.assertTrue(states[-1]["ready"])
        self.assertIn("Что будем отмечать?", telegram.message.call_args.args[1])


class BoundBaseTest(unittest.TestCase):
    def test_marked_native_voice_reaches_only_bound_base_and_is_single_use(self):
        owner, copy, telegram, model, rules = RuleSheet(), RuleSheet(), Mock(), Mock(), Mock()
        copy.spreadsheet_id = "copy"
        rules.read.return_value = ("a" * 40, "Общие правила", [])
        model.transcribe.return_value = "На завтрак съел 80 г гранолы"
        model.plan.return_value = {
            "decision": "record", "continues": False, "message": "",
            "events": [event("fact", action="Завтрак", quantity=80, unit="г")],
        }
        sample = Path(__file__).with_name("voice-sample.ogg").read_bytes()
        telegram.media.side_effect = [b"wrong", sample]
        message = {"chat": {"id": 7, "type": "private"}, "from": {"id": 7}, "message_id": 5,
                   "caption": OWNER_VOICE_PROBE_CAPTION, "date": int(NOW.timestamp()),
                   "voice": {"file_id": "fixture", "mime_type": "audio/ogg"}}
        with TemporaryDirectory() as root:
            directory = Path(root)
            bot = Bot(telegram, owner, model, directory, 7)
            bot.install_bound_sheets({8: copy}, rules)
            bot.configure_owner_voice_probe(json.dumps({"profile": 8, "sha256": sha256(sample).hexdigest()}))
            bot.rx_acceptance = Mock()
            try:
                updates = [{"update_id": i, "message": dict(message, message_id=i)} for i in (5, 6, 7)]
                bot.receive(updates)
                for update in updates:
                    bot.process_update(update)
                self.assertFalse(owner.inbox)
                self.assertFalse(owner.events)
                self.assertEqual(len(copy.inbox), 1)
                self.assertEqual(len(copy.events), 1)
                self.assertEqual(copy.inbox[0][0:4:3], ["tg-7-6", ""])
                self.assertEqual((directory / "owner-voice-probe/tg-7-6.ogg").read_bytes(), sample)
                model.transcribe.assert_called_once_with("voice.ogg", sample, "audio/ogg")
                bot.rx_acceptance.process.assert_not_called()
                bot.originals(message, "/original tg-7-6.ogg")
                self.assertEqual(telegram.api.call_args.args[0], "sendDocument")
            finally:
                bot.db.close()

    def test_binding_prevents_owner_or_file_reuse(self):
        for raw in ('{"7":"copy"}', '{"8":"original"}', '{"8":"copy","9":"copy"}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                bound_base_ids(raw, 7, "original")
        self.assertEqual(bound_base_ids('{"8":"copy"}', 7, "original"), {8: "copy"})

    def test_status_routes_private_input_and_removed_binding_never_falls_through(self):
        original, copy, telegram, model, rules = RuleSheet(), RuleSheet(), Mock(), Mock(), Mock()
        copy.spreadsheet_id = "copy"
        rules.read.return_value = ("a" * 40, "Общие правила", [])
        model.plan.return_value = {
            "decision": "record", "continues": False, "message": "",
            "events": [event("fact", action="Завтрак", quantity=80, unit="г")],
        }
        message = {"chat": {"id": 8}, "from": {"id": 8}, "message_id": 5,
                   "text": "/status", "date": int(NOW.timestamp())}
        with TemporaryDirectory() as root:
            bot = Bot(telegram, original, model, Path(root), 7)
            bot.install_bound_sheets({8: copy}, rules)
            bot.process_private(5, message, NOW)
            self.assertIn("Контрольная «БАЗА» подключена. Код файла", telegram.message.call_args.args[1])
            bot.process_private(6, dict(message, message_id=6, text="Съел 80 г гранолы"), NOW)
            self.assertEqual(len(copy.events), 1)
            self.assertFalse(original.inbox)
            self.assertFalse(original.events)
            bot.db.close()

            provisioner = Mock()
            bot = Bot(telegram, original, model, Path(root), 7, provisioner)
            try:
                self.assertIsNone(bot.registered_sheet(8))
                bot.process_private(7, dict(message, message_id=7, text="Съел 50 г гранолы"), NOW)
                provisioner.provision.assert_not_called()
                self.assertFalse(original.events)
                self.assertEqual(len(copy.events), 1)
            finally:
                bot.db.close()
