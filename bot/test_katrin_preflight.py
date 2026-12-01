# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

from contextlib import redirect_stdout
import io
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, patch

from . import katrin_preflight as k
from .onboarding import OAUTH_KEYS
from .providers import ProviderError


class KatrinPreflightTest(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(sys.modules, requests=MagicMock()))
        self.secret = "secret-must-not-be-in-output"
        self.env = {**dict.fromkeys(OAUTH_KEYS, self.secret), k.GOOGLE_EMAIL: "rich.drive.box@example.invalid",
                    "KATRIN_PROBE_TOKEN": self.secret, "KATRIN_PRECHECK_WORKBOOK_ID": "sensitive-base",
                    "TRACKER_PILOT_REGISTRY_ID": "sensitive-registry", "TRACKER_DATA_DIR": self.directory}
        self.scope = k.registry_scope(391, self.env[k.GOOGLE_EMAIL])
        self.telegram = self.enterContext(patch.object(k, "verify_telegram", return_value={"id": 391}))
        self.enterContext(patch.object(k, "oauth_session"))

    def test_named_secret_takes_precedence_for_the_configured_katrin_bot(self):
        self.env.update({k.KATRIN_TOKEN: "synthetic-token", k.BOT_USERNAME: "KatrinMalinBot"})
        telegram = self.enterContext(patch.object(k, "Telegram"))
        self.enterContext(patch.object(k, "account", side_effect=k.CheckFailed("unexpected_account")))

        report, ok = k.run("inspect", self.env)

        self.assertFalse(ok)
        self.assertEqual(report["telegram"]["status"], "ok")
        self.assertEqual(telegram.call_args.args[1], "synthetic-token")
        self.telegram.assert_called_once_with(telegram.return_value, "katrinmalinbot")
        self.assertNotIn("synthetic-token", json.dumps(report))

    def test_wrong_address_blocks_all_google_resources_without_printing_provider_text(self):
        self.enterContext(patch.object(k, "google", return_value={"user": {"emailAddress": "wrong@example.invalid"}}))
        api = self.enterContext(patch.object(k, "PilotProvisioner"))
        report, ok = k.run("init-registry", self.env)
        self.assertFalse(ok)
        self.assertEqual(report["google_account"], {"status": "unexpected_account"})
        self.assertEqual(report["registry"], {"status": "blocked"})
        api.assert_not_called()
        report = {}
        k.section(report, "test", Mock(side_effect=ProviderError(self.secret, self.secret)))
        k.section(report, "code", Mock(side_effect=k.CheckFailed(self.secret)))
        self.assertNotIn(self.secret, json.dumps(report))

    def test_inspect_keeps_destination_fingerprints_and_independent_results_on_404(self):
        self.enterContext(patch.object(k, "account", return_value="sensitive-account"))
        registry = self.enterContext(patch.object(k, "verify_registry", side_effect=ProviderError("Drive", 404)))
        self.enterContext(patch.object(k, "inspect_base", return_value="sensitive-base"))
        self.enterContext(patch.object(k, "inspect_faces", side_effect=ProviderError("Face", 403)))
        create = self.enterContext(patch.object(k, "provision_registry"))
        report, ok = k.run("inspect", self.env)
        self.assertFalse(ok)
        self.assertEqual(report["workbook"], {"status": "ok", "fingerprint": k.fingerprint("sensitive-base"),
                                              "configured_fingerprint": k.fingerprint("sensitive-base")})
        self.assertEqual(report["registry"], {"status": "provider_error", "http": 404,
                                              "fingerprint": k.fingerprint("sensitive-registry")})
        self.assertEqual(report["face"]["http"], 403)
        self.assertEqual(report["face_timer"]["status"], "not_observed")
        self.assertFalse(list(Path(self.directory).iterdir()))
        self.assertNotIn("sensitive", json.dumps(report))
        registry.assert_called_once()
        create.assert_not_called()

    def test_bridge_checks_only_expected_workbook_headers_even_if_oauth_uses_another_account(self):
        self.env.update(KATRIN_PRECHECK_BRIDGE_URL="configured-url", KATRIN_PRECHECK_BRIDGE_TOKEN=self.secret)
        self.enterContext(patch.object(k, "account", side_effect=k.CheckFailed("unexpected_account")))
        bridge = self.enterContext(patch.object(k, "ScriptSheets"))
        sheets = bridge.return_value
        sheets.read.side_effect = [[k.INBOX_HEADERS], [["ID входящего"]], [[k.REVISION_HEADER]],
                                   [["Версия схемы", k.SCHEMA]]]
        report, ok = k.run("inspect", self.env)
        self.assertFalse(ok)
        self.assertEqual(report["workbook_bridge"]["status"], "ok")
        self.assertEqual(report["workbook"]["status"], "blocked")
        bridge.assert_called_once()
        self.assertEqual(bridge.call_args.args[1:], ("configured-url", self.secret, "sensitive-base"))
        self.assertEqual([call.args[0] for call in sheets.read.call_args_list],
                         ["'Входящие'!A1:H1", "'События'!I1", "'Входящие'!I1", k.RULE_TAB])
        self.assertFalse(sheets.append.called or sheets.update.called)
        self.assertNotIn(self.secret, json.dumps(report))

    def test_bridge_reports_legacy_cells_without_disclosing_private_values(self):
        env = dict(self.env, KATRIN_PRECHECK_BRIDGE_URL="configured-url", KATRIN_PRECHECK_BRIDGE_TOKEN=self.secret)
        bridge = self.enterContext(patch.object(k, "ScriptSheets")).return_value
        bridge.read.side_effect = [[k.INBOX_HEADERS], [["ID входящего"]], [], [["Репозиторий", self.secret]]]
        report = k.inspect_bridge(Mock(), env, "sensitive-base")
        self.assertEqual(report["status"], "workbook_schema")
        self.assertEqual(report["checks"], {"inbox_header": True, "event_source_header": True,
                                           "revision_header": False, "schema_version": False})
        self.assertNotIn(self.secret, json.dumps(report))

    def test_telegram_401_never_uses_a_secondary_credential(self):
        self.env["KATRIN_PRECHECK_SECONDARY_TOKEN"] = "secondary-secret"
        self.telegram.side_effect = ProviderError("Telegram", 401)
        self.enterContext(patch.object(k, "account", side_effect=k.CheckFailed("unexpected_account")))
        telegram = self.enterContext(patch.object(k, "Telegram"))
        report, ok = k.run("inspect", self.env)
        self.assertFalse(ok)
        self.assertEqual(report["telegram"], {"status": "provider_error", "http": 401})
        self.assertNotIn("telegram_secondary", report)
        self.assertEqual(telegram.call_args.args[-1], self.secret)
        telegram.assert_called_once()
        self.telegram.assert_called_once()
        self.assertNotIn("secondary-secret", json.dumps(report))

    def test_group_requires_the_exact_chat_and_self_admin_in_a_private_supergroup(self):
        chat = {"id": -123, "type": "group", "title": "Друзья"}
        member = {"user": {"id": 391}, "status": "member"}
        telegram = Mock()
        telegram.api.side_effect = lambda method, args: chat if method == "getChat" else member
        self.assertEqual(k.inspect_group(telegram, 391, "-123")["status"], "configuration_required")
        chat["type"], member["status"] = "supergroup", "administrator"
        self.assertEqual(k.inspect_group(telegram, 391, "-123")["status"], "ok")
        chat["has_visible_history"] = True
        self.assertEqual(k.inspect_group(telegram, 391, "-123")["status"], "configuration_required")
        chat["title"] = "Unrelated"
        with self.assertRaises(k.CheckFailed):
            k.inspect_group(telegram, 391, "-123")

    def test_cli_prints_only_sanitized_output_on_unexpected_failure(self):
        with patch.object(k, "run", side_effect=RuntimeError(self.secret)), patch.object(k.logging, "disable"):
            stream = io.StringIO()
            with redirect_stdout(stream):
                self.assertEqual(k.main(["inspect"]), 1)
        self.assertEqual(json.loads(stream.getvalue()), {"preflight": {"status": "internal_error"}})

    def test_wrong_bot_cannot_create_or_poll_from_the_diagnostic_command(self):
        self.telegram.side_effect = ProviderError("Telegram", self.secret)
        self.enterContext(patch.object(k, "account", return_value="synthetic-account"))
        self.enterContext(patch.object(k, "inspect_base", return_value="synthetic-base"))
        self.enterContext(patch.object(k, "inspect_faces", return_value=[]))
        provision = self.enterContext(patch.object(k, "registry"))
        report, ok = k.run("init-registry", self.env)
        self.assertFalse(ok)
        self.assertEqual(report["registry"]["status"], "blocked")
        provision.assert_not_called()

    def test_untagged_registry_or_incomplete_search_prevents_creation(self):
        with patch.object(k, "google", return_value={"files": [{"id": "untagged"}]}) as api:
            with self.assertRaisesRegex(k.CheckFailed, "ambiguous"):
                k.provision_registry(None, self.directory, self.scope, self.env[k.GOOGLE_EMAIL])
            self.assertEqual([call.args[1] for call in api.call_args_list], ["GET"])
        with patch.object(k, "google", return_value={"files": [], "incompleteSearch": True}):
            with self.assertRaisesRegex(k.CheckFailed, "incomplete"):
                k.provision_registry(None, self.directory, self.scope, self.env[k.GOOGLE_EMAIL])

    def test_ambiguous_create_resumes_by_tag_then_restarts_using_only_saved_private_reference(self):
        actions = []
        visible = False
        def cloud(session, method, url, **kwargs):
            actions.append((method, url))
            if method == "POST":
                raise ProviderError("Google", "connection")
            if url.endswith("/permissions"):
                return {"permissions": [{"type": "user", "role": "owner"}]}
            return {"files": [{"id": "work-registry", "appProperties": {k.REGISTRY_MARK: self.scope}}] if visible else []}
        self.enterContext(patch.object(k, "google", side_effect=cloud))
        pilot = self.enterContext(patch.object(k, "PilotProvisioner"))
        pilot.return_value.base_metadata.return_value = ("fake-url", {"ownedByMe": True,
                                                         "appProperties": {k.REGISTRY_MARK: self.scope}})
        init = self.enterContext(patch.object(k, "init_registry"))
        email = self.env[k.GOOGLE_EMAIL]
        with self.assertRaises(ProviderError):
            k.provision_registry(None, self.directory, self.scope, email)
        with self.assertRaisesRegex(k.CheckFailed, "previous_creation_unconfirmed"):
            k.provision_registry(None, self.directory, self.scope, email)
        visible = True
        for _ in range(2):
            self.assertEqual(k.provision_registry(None, self.directory, self.scope, email), "work-registry")
        self.assertEqual(sum(method == "POST" for method, _ in actions), 1)
        self.assertEqual(k.read_registry(self.directory, 391, email), "work-registry")
        self.assertEqual((Path(self.directory) / k.STATE).stat().st_mode & 0o777, 0o600)
        for bot_id, other_email in ((391, "other@example.invalid"), (392, email)):
            with self.assertRaises(ProviderError):
                k.read_registry(self.directory, bot_id, other_email)
        init.assert_called_once_with(None, "work-registry")

    def test_face_refuses_alias_before_reading_any_foreign_sheet(self):
        schema = json.loads(k.SPEC_PATH.read_text())
        header = next(tab["header"] for tab in schema["sheets"] if tab["title"] == "Faces")
        sheets = self.enterContext(patch.object(k, "Sheets"))
        sheets.return_value.read.return_value = [header, ["other", "https://docs.google.com/spreadsheets/d/base/edit#gid=1"]]
        pilot = self.enterContext(patch.object(k, "PilotProvisioner"))
        with self.assertRaisesRegex(k.CheckFailed, "face_route_invalid"):
            k.inspect_faces(None, "base")
        pilot.assert_not_called()

    def test_identity_confirms_full_address_and_the_expected_project(self):
        email = self.env[k.GOOGLE_EMAIL]
        with patch.object(k, "google", return_value={"user": {"emailAddress": email.upper(), "permissionId": "p"}}):
            self.assertEqual(k.account(None, email), "p")
        with patch.object(k, "google", return_value={"user": {"emailAddress": "other@example.invalid"}}):
            with self.assertRaisesRegex(k.CheckFailed, "unexpected_account"):
                k.account(None, "other@example.invalid")

    def test_base_requires_edit_access_and_validated_headers(self):
        pilot = self.enterContext(patch.object(k, "PilotProvisioner")).return_value
        values = {"'Входящие'!A1:H1": [k.INBOX_HEADERS], "'События'!I1": [["ID входящего"]],
                  "'Входящие'!I1": [[k.REVISION_HEADER]], k.RULE_TAB: [["Версия схемы", k.SCHEMA]]}
        pilot.registry.read.side_effect = values.__getitem__
        self.assertEqual(k.inspect_base(None, "test-base"), "test-base")
        pilot.base_metadata.assert_called_once_with("test-base")
        values[k.RULE_TAB] = [["Версия схемы", "another-schema"]]
        with self.assertRaisesRegex(k.CheckFailed, "workbook_schema"):
            k.inspect_base(None, "test-base")
        pilot.base_metadata.side_effect = ProviderError("Google", 403)
        with self.assertRaises(ProviderError):
            k.inspect_base(None, "test-base")

    def test_face_confirms_link_tab_and_header_without_reading_private_events(self):
        spec = json.loads(k.SPEC_PATH.read_text())
        header = next(tab["header"] for tab in spec["sheets"] if tab["title"] == "Faces")
        sheets = self.enterContext(patch.object(k, "Sheets"))
        sheets.return_value.read.return_value = [header, ["Personal", "https://docs.google.com/spreadsheets/d/f123/edit#gid=42", False]]
        pilot = self.enterContext(patch.object(k, "PilotProvisioner")).return_value
        pilot.registry.read.return_value = [spec["face"]["header"]]
        self.enterContext(patch.object(k, "google", return_value={"spreadsheetId": "f123", "properties": {"title": "Personal"},
                                                             "sheets": [{"properties": {"title": "События", "sheetId": 42}}]}))
        self.assertEqual(k.inspect_faces(None, "base"), [k.fingerprint("f123")])
        pilot.base_metadata.assert_called_once_with("f123")
        pilot.registry.read.assert_called_once_with("'События'!A1:J1")

    def test_init_with_explicit_inaccessible_registry_never_creates_a_replacement(self):
        create = self.enterContext(patch.object(k, "provision_registry"))
        self.enterContext(patch.object(k, "verify_registry", side_effect=ProviderError("Drive", 404)))
        with self.assertRaises(ProviderError):
            k.registry(None, self.env, 391, "init-registry")
        create.assert_not_called()
