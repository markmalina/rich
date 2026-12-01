# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from copy import deepcopy
import datetime as dt
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from .ledger import MOSCOW
from .main import Bot
from .onboarding import DRIVE_URL, REGISTRY, REGISTRY_HEADERS, SHEET_MIME, PilotProvisioner, verified_google_accounts
from .providers import ProviderError


class ProvisionerTest(unittest.TestCase):
    def test_external_owner_requires_the_verified_google_identity_and_write_access(self):
        pilot = PilotProvisioner(Mock(), "registry")
        request = {"id": "private-base", "mimeType": SHEET_MIME, "ownedByMe": False, "trashed": False,
                   "capabilities": {"canEdit": True}, "owners": [{"emailAddress": "b@example.test"}]}
        with patch.object(pilot, "google", return_value=request):
            self.assertEqual(pilot.external_base("private-base", "b@example.test").spreadsheet_id, "private-base")
            with self.assertRaisesRegex(ProviderError, "ownership"):
                pilot.external_base("private-base", "a@example.test")
            request["capabilities"]["canEdit"] = False
            with self.assertRaisesRegex(ProviderError, "unavailable"):
                pilot.external_base("private-base", "b@example.test")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            verified_google_accounts('{"7":"a@example.test","8":"A@example.test"}')

    def test_managed_access_reads_after_write_and_reopens_without_resharing(self):
        pilot = PilotProvisioner(Mock(), "registry")
        state = {"base": "private-base", "ready": True, "key": "a"}
        metadata = {"id": "private-base", "mimeType": SHEET_MIME, "ownedByMe": True, "trashed": False,
                    "capabilities": {"canEdit": True}, "appProperties": {"rxPilot": "a-base"}}
        owner = {"type": "user", "role": "owner", "emailAddress": "drive@example.test"}
        writer = {"type": "user", "role": "writer", "emailAddress": "b@example.test"}
        with patch.object(pilot, "google", side_effect=[
            metadata, {"permissions": [owner]}, {"id": "google-permission"}, {"permissions": [owner, writer]},
            metadata, {"permissions": [owner, writer]}, metadata, {"permissions": [owner, writer]},
        ]) as google:
            pilot.share_managed_base(state, "b@example.test")
            pilot.share_managed_base(state, "b@example.test")
            with self.assertRaisesRegex(ProviderError, "sharing configuration"):
                pilot.share_managed_base(state, "a@example.test")
        creates = [call for call in google.call_args_list if call.args[0] == "POST"]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0].kwargs["json"], writer)

    def test_managed_face_is_shared_read_only_to_the_verified_participant(self):
        pilot = PilotProvisioner(Mock(), "registry")
        state = {"ready": True, "key": "b", "base": "base-b", "face": "face-b"}
        owner = {"type": "user", "role": "owner"}
        reader = {"type": "user", "role": "reader", "emailAddress": "b@example.test"}
        face = {"id": "face-b", "mimeType": SHEET_MIME, "ownedByMe": True, "trashed": False,
                "capabilities": {"canEdit": True}, "appProperties": {"rxPilot": "b-face"}}
        with patch.object(pilot, "google", side_effect=[
            face, {"permissions": [owner]}, {"id": "permission"}, {"permissions": [owner, reader]},
            face, {"permissions": [owner, reader]}, face, {"permissions": [owner, reader]},
            dict(face, appProperties={"rxPilot": "other-face"}),
        ]) as google:
            link = ["https://docs.google.com/spreadsheets/d/face-b/edit"]
            self.assertEqual(pilot.personal_faces(state, "b@example.test"), link)
            self.assertEqual(pilot.personal_faces(state, "b@example.test"), link)
            with self.assertRaisesRegex(ProviderError, "sharing configuration"):
                pilot.personal_faces(state, "a@example.test")
            with self.assertRaisesRegex(ProviderError, "ownership"):
                pilot.personal_faces(state, "b@example.test")
        writes = [call for call in google.call_args_list if call.args[0] != "GET"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0].args[1], DRIVE_URL + "/face-b/permissions")
        self.assertEqual(writes[0].kwargs["json"], reader)

    def test_external_faces_use_owner_routes_and_require_direct_access_for_registered_other_owner(self):
        pilot = PilotProvisioner(Mock(), "registry")
        pilot.registry = Mock()
        base = Mock(spreadsheet_id="b-base")
        state = {"ready": True, "base": "b-base", "external": True}
        email = "b@example.test"
        base.read.return_value = [
            ["Face", "Таблица назначения"],
            ["Owned", "https://docs.google.com/spreadsheets/d/owned/edit?gid=1#gid=1"],
            ["Shared", "https://docs.google.com/spreadsheets/d/shared/edit#gid=2"],
            ["Not a Face", "https://docs.google.com/spreadsheets/d/b-base/edit#gid=1"],
            ["Fake", "https://other.example/spreadsheets/d/foreign/edit#gid=1"],
        ]
        metadata = lambda address: {"owners": [{"emailAddress": address}]}
        resources = {
            "owned": {"spreadsheetId": "owned", "properties": {"title": "Owned"},
                      "sheets": [{"properties": {"title": "События", "sheetId": 1}}]},
            "shared": {"spreadsheetId": "shared", "properties": {"title": "Shared"},
                       "sheets": [{"properties": {"title": "События", "sheetId": 2}}]},
        }
        permissions = [{"role": "reader", "type": "user", "emailAddress": email}]

        def google(method, url, **kwargs):
            self.assertEqual(method, "GET")
            if url.endswith("/permissions"):
                return {"permissions": permissions}
            return resources[url.rsplit("/", 1)[-1]]

        def drive(file_id, *, require_edit):
            self.assertFalse(require_edit)
            return DRIVE_URL + "/" + file_id, metadata(email if file_id == "owned" else "third@example.test")

        expected = ["https://docs.google.com/spreadsheets/d/owned/edit#gid=1",
                    "https://docs.google.com/spreadsheets/d/shared/edit#gid=2"]
        with patch.object(pilot, "external_base", return_value=base) as owner, \
                patch.object(pilot, "base_metadata", side_effect=drive), patch.object(pilot, "google", side_effect=google):
            pilot.registry.read.return_value = [REGISTRY_HEADERS, ["b-base", "shared", 2]]
            self.assertEqual(pilot.personal_faces(state, email), expected)
            owner.assert_called_once_with("b-base", email)
            permissions[0]["emailAddress"] = "stranger@example.test"
            self.assertEqual(pilot.personal_faces(state, email), expected[:1])
            permissions[0]["emailAddress"] = email
            pilot.registry.read.return_value = [REGISTRY_HEADERS, ["a-base", "shared", 2]]
            self.assertEqual(pilot.personal_faces(state, email), expected[:1])
            resources["owned"]["sheets"].append({"properties": {"title": "Входящие", "sheetId": 3}})
            self.assertEqual(pilot.personal_faces(state, email), [])

    def test_two_registrations_use_distinct_pairs_and_reopen_saved_base(self):
        pilot = PilotProvisioner(Mock(), "registry")
        pilot.registry = Mock()
        pilot.registry.read.return_value = [REGISTRY_HEADERS]
        stores = [{}, {}]

        def save_to(store):
            def save(state):
                store.update(deepcopy(state))
            return save

        with patch.object(pilot, "google", side_effect=[
            {}, {"id": "fa"}, {}, {"id": "ba"}, {}, {"id": "fb"}, {}, {"id": "bb"},
        ]) as google, patch.object(pilot, "setup", return_value=0), \
                patch.object(pilot, "register") as register, patch("bot.onboarding.Sheets") as sheets:
            sheets.return_value.read.side_effect = [
                [], [["Face · RX", "https://docs.google.com/spreadsheets/d/fa/edit#gid=0", *[True] * 6]],
                [], [["Face · RX", "https://docs.google.com/spreadsheets/d/fb/edit#gid=0", *[True] * 6]],
            ]
            for store in stores:
                pilot.provision(None, save_to(store))
            pilot.provision(stores[0], Mock())
            self.assertEqual(sheets.call_args.args, ("ba",))
        self.assertNotEqual(stores[0]["key"], stores[1]["key"])
        self.assertEqual([call.args[0] for call in register.call_args_list], [["ba", "fa", 0], ["bb", "fb", 0]])
        self.assertEqual(google.call_count, 8)

    def test_repairs_ambiguous_drive_create_without_a_second_create(self):
        pilot = PilotProvisioner(Mock(), "registry")
        state = {"key": "test"}
        save = Mock()
        with patch.object(pilot, "google", side_effect=[
            {}, ProviderError("Google pilot", "connection"), {}, {"files": [{"id": "same-face"}]},
        ]) as google:
            with self.assertRaisesRegex(ProviderError, "connection"):
                pilot.file(state, save, "face")
            self.assertTrue(state["face_creating"])
            with self.assertRaisesRegex(ProviderError, "previous file creation"):
                pilot.file(state, save, "face")
            self.assertEqual(pilot.file(state, save, "face"), "same-face")
            self.assertEqual(pilot.file(state, save, "face"), "same-face")
        methods = [call.args for call in google.call_args_list]
        self.assertEqual(methods.count(("POST", DRIVE_URL)), 1)
        self.assertNotIn("face_creating", state)

    def test_resumes_registered_pair_after_an_uncertain_append(self):
        pilot = PilotProvisioner(Mock(), "registry")
        pair = ["my-base", "my-face", 0]
        state, save = {}, Mock()
        pilot.registry = Mock()
        pilot.registry.read.side_effect = [[REGISTRY_HEADERS], [REGISTRY_HEADERS, pair]]
        pilot.registry.append.side_effect = ProviderError("Google pilot", "connection")
        with self.assertRaises(ProviderError):
            pilot.register(pair, state, save)
        self.assertTrue(state["registry_appending"])
        pilot.register(pair, state, save)
        pilot.registry.append.assert_called_once_with(REGISTRY, [pair])

    def test_rejects_registry_pair_that_shares_a_file_in_another_role(self):
        pilot = PilotProvisioner(Mock(), "registry")
        pilot.registry = Mock()
        pilot.registry.read.return_value = [REGISTRY_HEADERS, ["other-base", "my-base", 0]]
        with self.assertRaisesRegex(ProviderError, "registry pair conflict"):
            pilot.register(["my-base", "my-face", 0], {}, Mock())
        pilot.registry.append.assert_not_called()

    def test_definitively_rejected_registry_append_can_be_retried(self):
        pilot = PilotProvisioner(Mock(), "registry")
        pair = ["my-base", "my-face", 0]
        state, save = {}, Mock()
        pilot.registry = Mock()
        pilot.registry.read.side_effect = [[REGISTRY_HEADERS], [REGISTRY_HEADERS], [REGISTRY_HEADERS, pair]]
        pilot.registry.append.side_effect = [ProviderError("Google Sheets", 429), 1]
        with self.assertRaises(ProviderError):
            pilot.register(pair, state, save)
        self.assertNotIn("registry_appending", state)
        pilot.register(pair, state, save)
        self.assertEqual(pilot.registry.append.call_count, 2)


class ParticipantDispatchTest(unittest.TestCase):
    def test_private_commands_route_owner_and_second_participant_and_fail_closed_without_google_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            telegram, pilot = Mock(), Mock()
            root = Bot(telegram, Mock(spreadsheet_id="a-base"), Mock(), Path(directory), 7, pilot)
            self.addCleanup(root.db.close)
            root.free_start = True
            root.agent_name = "Катрин"
            root.pilot_users = {8, 9}
            root.google_accounts = {7: "a@example.test", 8: "b@example.test"}
            root.rules = Mock()
            external = Mock(spreadsheet_id="b-base")
            pilot.external_base.return_value = external
            pilot.personal_faces.side_effect = lambda state, email: [
                "https://docs.google.com/spreadsheets/d/" + state["base"] + "-face/edit"
            ]

            def dispatch(user, text, chat=None):
                message = {"chat": {"id": user if chat is None else chat, "type": "private"},
                           "from": {"id": user}, "message_id": 1, "text": text}
                root.dispatch(1, message, dt.datetime.now(MOSCOW))

            dispatch(8, "/start bind")
            pilot.provision.assert_not_called()
            self.assertIn("/bind_base", telegram.message.call_args.args[1])
            with patch("bot.main.verify_ledger_schema") as schema:
                dispatch(8, "/bind_base b-base")
                schema.assert_called_once_with(external)
            root.rules.read.assert_called_once_with(external)
            dispatch(7, "/face")
            dispatch(8, "/face")
            dispatch(9, "/face")
            dispatch(8, "/face", chat=-123)
            self.assertEqual([call.args for call in pilot.personal_faces.call_args_list], [
                ({"ready": True, "external": True, "base": "a-base"}, "a@example.test"),
                ({"ready": True, "external": True, "base": "b-base"}, "b@example.test"),
            ])
            replies = [call.args for call in telegram.message.call_args_list[-3:]]
            self.assertIn("a-base-face", replies[0][1])
            self.assertIn("b-base-face", replies[1][1])
            self.assertEqual(replies[2][0], 9)
            self.assertNotIn("https://", replies[2][1])
            pilot.provision.assert_not_called()

    def test_first_messages_and_retries_stay_in_each_users_database(self):
        telegram = Mock()
        legacy_sheet = Mock()
        model = Mock()
        provisioner = Mock()
        sheets = {10: Mock(), 20: Mock()}
        provisioning_states = []
        pending = iter(sheets)
        actions = []
        now = dt.datetime(2026, 11, 25, 14, 0, tzinfo=MOSCOW)

        def handle(bot, update, message, received):
            actions.append((update, bot.sheets, bot.get("question"), received))
            bot.put("question", message["text"])

        def provision(state, save):
            provisioning_states.append(deepcopy(state))
            if state is None:
                state = {"base": next(pending)}
                save(state)
            return sheets[state["base"]]

        provisioner.provision.side_effect = provision
        with tempfile.TemporaryDirectory(dir=".") as directory:
            bot = Bot(telegram, legacy_sheet, model, Path(directory), 7, provisioner)
            try:
                with patch.object(Bot, "handle", autospec=True, side_effect=handle):
                    for update, user, text in [(1, 10, "first"), (2, 20, "second"),
                                               (3, 10, "next"), (4, 7, "legacy")]:
                        bot.dispatch(update, {"from": {"id": user}, "chat": {"id": user}, "text": text}, now)
                    bot.dispatch(5, {"from": {"id": 20}, "chat": {"id": 10}}, now)
            finally:
                bot.db.close()
        self.assertEqual(provisioning_states, [None, None, {"base": 10}])
        self.assertEqual(actions, [(1, sheets[10], None, now), (2, sheets[20], None, now),
                                   (3, sheets[10], "first", now), (4, legacy_sheet, None, now)])
