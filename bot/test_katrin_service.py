# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from . import katrin_service, test_source_identity
from .pilot_check import BOT_USERNAME, KATRIN_TOKEN
from .providers import ProviderError, TelegramAccessRevoked, TelegramPollConflict
from .test_intake_guards import MediaGoogle


SERVICE = {"RAILWAY_SERVICE_NAME": "katrin-bot"}
PILOT = {**SERVICE, "TRACKER_PILOT": "1", BOT_USERNAME: "KatrinMalinBot"}


def personal_env(root):
    return {**PILOT, katrin_service.ACTIVE_BOT: katrin_service.MAIN_BOT,
            "TRACKER_DATA_DIR": root, "TRACKER_OWNER_ID": "7", "TRACKER_SPREADSHEET_ID": "owner-book",
            "KATRIN_PRECHECK_WORKBOOK_ID": "owner-book", "KATRIN_PERSONAL_TEST_BOOK": "test-book",
            "KATRIN_PERSONAL_TEST_TEXT": "fixture",
            "KATRIN_PERSONAL_START_AT": "1796137200", KATRIN_TOKEN: "fixture",
            "OPENAI_API_KEY": "fixture", "KATRIN_PRECHECK_BRIDGE_URL": "fixture",
            "KATRIN_PRECHECK_BRIDGE_TOKEN": "fixture"}


class KatrinServiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules, requests=MagicMock()))
        self.inspect = self.enterContext(patch.object(katrin_service.katrin_preflight, "main"))
        self.worker = self.enterContext(patch.object(katrin_service.worker, "run_worker"))
        event = self.enterContext(patch.object(katrin_service, "Event"))
        self.wait = event.return_value.wait

    def test_incident_hold_skips_inspection_and_polling(self):
        with patch.dict(os.environ, {**PILOT, KATRIN_TOKEN: "synthetic-token"}, clear=True), \
                patch("builtins.print"), patch.object(katrin_service, "START_MODE", "paused"):
            katrin_service.main()
            self.assertNotIn("TELEGRAM_BOT_TOKEN", os.environ)
        self.inspect.assert_not_called()
        self.worker.assert_not_called()
        self.wait.assert_called_once_with()

    def test_identity_runs_one_get_me_and_stays_idle_across_restarts(self):
        with TemporaryDirectory() as directory:
            env = {**PILOT, BOT_USERNAME: "KatrinMalinBot", KATRIN_TOKEN: "synthetic-token", "TRACKER_DATA_DIR": directory}
            telegram = self.enterContext(patch.object(katrin_service, "Telegram")).return_value
            telegram.api.return_value = {"id": 391, "is_bot": True, "username": "KatrinMalinBot"}
            with patch.dict(os.environ, env, clear=True), patch("builtins.print") as output, \
                    patch.object(katrin_service, "START_MODE", "identity"):
                katrin_service.main()
                output.assert_called_once_with("Katrin identity: verified; polling disabled", flush=True)
                output.reset_mock()
                katrin_service.main()
                output.assert_called_once_with("Katrin identity: already_claimed; polling disabled", flush=True)
            telegram.api.assert_called_once_with("getMe", {})
            self.assertEqual(self.wait.call_count, 2)
            self.worker.assert_not_called()
            self.inspect.assert_not_called()

    def test_identity_never_falls_back_after_refusal(self):
        with TemporaryDirectory() as directory:
            env = {**PILOT, KATRIN_TOKEN: "synthetic-token", "KATRIN_PROBE_TOKEN": "former-token",
                   "TRACKER_DATA_DIR": directory}
            telegram = self.enterContext(patch.object(katrin_service, "Telegram"))
            telegram.return_value.api.side_effect = ProviderError("Telegram", 401)
            self.assertEqual(katrin_service.check_identity_once(env), "http_401")
            self.assertEqual(katrin_service.check_identity_once(env), "already_claimed")
            telegram.return_value.api.assert_called_once_with("getMe", {})
            self.assertEqual(telegram.call_args.args[1], "synthetic-token")

    def test_binding_verifies_one_allowlisted_profile_on_the_test_file(self):
        env = {"KATRIN_PRECHECK_WORKBOOK_ID": "production",
               "KATRIN_PRECHECK_BOUND_BASES": '{"41": "test-sheet", "42": "other-sheet"}',
               "TRACKER_PILOT_USERS": "[41]"}
        bridge = self.enterContext(patch.object(katrin_service.katrin_preflight, "inspect_bridge",
                                               return_value={"status": "ok"}))
        self.assertEqual(katrin_service.check_test_binding(env), "verified")
        self.assertEqual(bridge.call_args.args[2], "test-sheet")

    def test_binding_rejects_production_and_missing_allowlist_before_google(self):
        bridge = self.enterContext(patch.object(katrin_service.katrin_preflight, "inspect_bridge"))
        env = {"KATRIN_PRECHECK_WORKBOOK_ID": "production",
               "KATRIN_PRECHECK_BOUND_BASES": '{"41": "production"}', "TRACKER_PILOT_USERS": "[41]"}
        self.assertEqual(katrin_service.check_test_binding(env), "test_mapping_contains_production")
        env["KATRIN_PRECHECK_BOUND_BASES"] = '{"41": "test-sheet"}'
        env["TRACKER_PILOT_USERS"] = "[]"
        self.assertEqual(katrin_service.check_test_binding(env), "test_binding_missing")
        bridge.assert_not_called()

    def test_inspection_stays_idle_after_the_check(self):
        self.inspect.return_value = 1
        with patch.dict(os.environ, PILOT, clear=True), patch("builtins.print"), \
                patch.object(katrin_service, "START_MODE", "inspect"):
            katrin_service.main()
        self.inspect.assert_called_once_with(["inspect"])
        self.wait.assert_called_once_with()
        self.worker.assert_not_called()

    def test_registry_preparation_stays_idle_on_success_and_failure(self):
        for status in (0, 1):
            with self.subTest(status=status), patch.dict(os.environ, SERVICE, clear=True):
                self.inspect.reset_mock(return_value=True)
                self.wait.reset_mock()
                self.inspect.return_value = status
                with patch.object(katrin_service, "START_MODE", "init-registry"), patch("builtins.print") as output:
                    katrin_service.main()
                self.inspect.assert_called_once_with(["init-registry"])
                self.wait.assert_called_once_with()
                output.assert_called_once_with(
                    f"Katrin init-registry finished; check_exit={status}; polling disabled", flush=True)
                self.worker.assert_not_called()

    def test_polling_delegates_to_normal_worker(self):
        with TemporaryDirectory() as root, patch.dict(
                os.environ, {**PILOT, KATRIN_TOKEN: "synthetic-token", "TRACKER_DATA_DIR": root}, clear=True
        ), patch("builtins.print"), patch.object(katrin_service, "START_MODE", "polling"):
            katrin_service.main()
        self.worker.assert_called_once_with()
        self.inspect.assert_not_called()
        self.wait.assert_called_once_with()

    def test_named_secret_is_used_by_the_polling_worker(self):
        env = {**PILOT, BOT_USERNAME: "KatrinMalinBot", KATRIN_TOKEN: "synthetic-token",
               "TELEGRAM_BOT_TOKEN": "former-token"}
        with TemporaryDirectory() as root, patch.dict(
                os.environ, {**env, "TRACKER_DATA_DIR": root}, clear=True
        ), patch("builtins.print"), patch.object(katrin_service, "START_MODE", "polling"):
            katrin_service.main()
            self.assertEqual(os.environ["TELEGRAM_BOT_TOKEN"], "synthetic-token")
        self.worker.assert_called_once_with()

    def test_invalid_service_or_polling_identity_cannot_start(self):
        cases = (
            ("inspect", {"RAILWAY_SERVICE_NAME": "tracker-bot"}),
            ("polling", {**PILOT, "RAILWAY_SERVICE_NAME": "tracker-bot"}),
            ("polling", SERVICE),
            ("polling", {**PILOT, BOT_USERNAME: "ErexoBot"}),
            ("unknown", PILOT),
        )
        for mode, environment in cases:
            with self.subTest(mode=mode, keys=tuple(environment)), patch.dict(os.environ, environment, clear=True):
                with patch.object(katrin_service, "START_MODE", mode), self.assertRaises(SystemExit):
                    katrin_service.main()
        self.inspect.assert_not_called()
        self.worker.assert_not_called()
        self.wait.assert_not_called()

    def test_google_only_check_reports_bridge_and_oauth_independently(self):
        oauth = self.enterContext(patch.object(katrin_service.katrin_preflight, "oauth_session"))
        account = self.enterContext(patch.object(katrin_service.katrin_preflight, "account"))
        account.side_effect = katrin_service.katrin_preflight.CheckFailed("unexpected_account")
        bridge = self.enterContext(patch.object(katrin_service.katrin_preflight, "inspect_bridge",
                                               return_value={"status": "ok"}))
        env = {**SERVICE, katrin_service.TEST_BASE_ID: "closed-test", "KATRIN_PRECHECK_WORKBOOK_ID": "production",
               "TRACKER_PILOT_USERS": "[7]", "KATRIN_PRECHECK_BOUND_BASES": '{"7":"closed-test"}',
               katrin_service.GOOGLE_EMAIL: "synthetic@example.test"}
        env.update(dict.fromkeys(katrin_service.OAUTH_KEYS, "synthetic"))
        with patch.dict(os.environ, env, clear=True), patch("builtins.print") as output:
            katrin_service.main()
        self.assertIn('"test_binding": {"status": "ok"}', output.call_args_list[0].args[0])
        self.assertIn('"test_oauth_account": {"status": "unexpected_account"}', output.call_args_list[0].args[0])
        self.assertIn('"test_bridge": {"status": "ok"}', output.call_args_list[0].args[0])
        self.assertNotIn("closed-test", output.call_args_list[0].args[0])
        oauth.assert_called_once()
        bridge.assert_called_once()
        self.inspect.assert_not_called()
        self.worker.assert_not_called()

    def test_google_only_check_never_opens_production_workbook(self):
        bridge = self.enterContext(patch.object(katrin_service.katrin_preflight, "inspect_bridge"))
        result = katrin_service.check_google_test_base({
            katrin_service.TEST_BASE_ID: "same-file", "KATRIN_PRECHECK_WORKBOOK_ID": "same-file",
        })
        self.assertEqual(result["test_target"], {"status": "test_target_is_production"})
        bridge.assert_not_called()

    def test_google_record_replays_through_the_bound_handler(self):
        class ClosedTestSheets(MediaGoogle):
            def read(self, area):
                if area == "'Входящие'!A1:H1":
                    return [katrin_service.worker.INBOX_HEADERS]
                if area == "'События'!I1":
                    return [["ID входящего"]]
                return super().read(area)

        with TemporaryDirectory() as root:
            sheets = ClosedTestSheets()
            sheets.inbox.append(["tg-7-10"])
            bridge = self.enterContext(patch.object(katrin_service, "ScriptSheets", return_value=sheets))
            env = {katrin_service.TEST_PROBE_PROFILE: "7", "TRACKER_DATA_DIR": root,
                   "KATRIN_PRECHECK_BRIDGE_URL": "fixture", "KATRIN_PRECHECK_BRIDGE_TOKEN": "fixture"}
            self.assertEqual(katrin_service.check_test_write(None, {**env, katrin_service.TEST_PROBE_PROFILE: "8"},
                                                             sheets.spreadsheet_id),
                             {"status": "profile_history_missing"})
            self.assertEqual(katrin_service.check_test_write(None, env, sheets.spreadsheet_id),
                             {"status": "verified", "binding": "isolated_probe", "inbox_row": 3,
                              "event_row": 2, "replay": "same_rows"})
            self.assertEqual(len(sheets.inbox), 2)
            self.assertEqual(len(sheets.events), 1)
            self.assertEqual(bridge.call_count, 2)
            self.worker.assert_not_called()

    def test_personal_runner_checks_old_owner_and_uses_only_the_primary_route(self):
        with TemporaryDirectory() as root:
            env = personal_env(root)
            sheets = self.enterContext(patch.object(katrin_service, "ScriptSheets")).return_value
            sheets.read.return_value = [["tg-7-10"]]
            self.enterContext(patch.object(katrin_service.worker, "verify_ledger_schema"))
            verify = self.enterContext(patch.object(katrin_service, "verify_telegram", return_value={"id": 29}))
            self.enterContext(patch.object(katrin_service, "Model"))
            with patch.object(katrin_service.worker.Bot, "run") as run:
                self.assertEqual(katrin_service.run_personal_route(env, "closed"), "stopped")
                self.assertEqual(katrin_service.run_personal_route(env, "live"), "stopped")
                self.assertEqual(katrin_service.run_personal_route(
                    {**env, "TRACKER_SPREADSHEET_ID": "another-book"}, "live"), "destination_mismatch")
                self.assertEqual(katrin_service.run_personal_route(
                    {**env, "KATRIN_PERSONAL_TEST_BOOK": "owner-book"}, "closed"), "test_target_is_production")
                sheets.read.return_value = [["tg-8-10"]]
                self.assertEqual(katrin_service.run_personal_route(env, "live"), "owner_history_unconfirmed")
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args_list[0].kwargs,
                                 {"personal_since": 1796137200, "personal_test_text": "fixture"})
                self.assertEqual(run.call_args_list[1].kwargs,
                                 {"personal_since": 1796137200, "personal_test_text": None})
                self.assertEqual(verify.call_count, 2)
                self.assertEqual(verify.call_args.args[1], katrin_service.MAIN_BOT)

    def test_personal_startup_retries_only_timed_out_read_before_polling(self):
        sheets = self.enterContext(patch.object(katrin_service, "ScriptSheets")).return_value
        timeout = ProviderError("Apps Script", "connection", transport="ReadTimeout")
        sheets.read.side_effect = [
            [katrin_service.worker.INBOX_HEADERS], timeout, [["ID входящего"]], [], [["tg-7-10"]],
        ]
        sleep = self.enterContext(patch.object(katrin_service, "sleep"))
        verify = self.enterContext(patch.object(katrin_service, "verify_telegram", return_value={"id": 29}))
        run = self.enterContext(patch.object(katrin_service.worker.Bot, "run"))
        with TemporaryDirectory() as root:
            self.assertEqual(katrin_service.run_personal_route(personal_env(root), "live"), "stopped")
        self.assertEqual([call.args[0] for call in sheets.read.call_args_list],
                         ["'Входящие'!A1:H1", "'События'!I1", "'События'!I1", katrin_service.LOCAL_RULES,
                          "'Входящие'!A2:A"])
        sleep.assert_called_once_with(20)
        verify.assert_called_once()
        run.assert_called_once()

    def test_personal_startup_stops_after_second_timeout_or_first_denial(self):
        for errors in ([503, 503], [401], [403], ["operation rejected (access denied)"]):
            with self.subTest(errors=errors), TemporaryDirectory() as root, \
                    patch.object(katrin_service, "ScriptSheets") as sheets, patch.object(katrin_service, "sleep") as sleep, \
                    patch.object(katrin_service, "verify_telegram") as verify, patch.object(katrin_service.worker.Bot, "run") as run:
                sheets.return_value.read.side_effect = [ProviderError("Apps Script", status) for status in errors]
                self.assertEqual(katrin_service.run_personal_route(personal_env(root), "live"),
                                 "startup_provider_unavailable")
                self.assertEqual(sheets.return_value.read.call_count, len(errors))
                self.assertEqual(sleep.call_count, len(errors) - 1)
                verify.assert_not_called()
                run.assert_not_called()

    def test_personal_worker_failure_does_not_repeat_bootstrap_or_processing(self):
        sheets = self.enterContext(patch.object(katrin_service, "ScriptSheets")).return_value
        sheets.read.side_effect = [[katrin_service.worker.INBOX_HEADERS], [["ID входящего"]], [], [["tg-7-10"]]]
        sleep = self.enterContext(patch.object(katrin_service, "sleep"))
        verify = self.enterContext(patch.object(katrin_service, "verify_telegram", return_value={"id": 29}))
        run = self.enterContext(patch.object(katrin_service.worker.Bot, "run", side_effect=ProviderError("Apps Script", 503)))
        with TemporaryDirectory() as root:
            self.assertEqual(katrin_service.run_personal_route(personal_env(root), "live"), "polling_provider_unavailable")
        self.assertEqual(sheets.read.call_count, 4)
        verify.assert_called_once()
        run.assert_called_once()
        sleep.assert_not_called()

    def test_personal_poll_only_processes_new_private_owner_messages_and_retries_once(self):
        with TemporaryDirectory() as root:
            telegram = MagicMock()
            bot = katrin_service.worker.Bot(telegram, None, None, Path(root), 7)
            self.addCleanup(bot.db.close)
            good = {"update_id": 5, "message": {"chat": {"type": "private", "id": 7},
                                               "from": {"id": 7}, "date": 101, "text": "fixture"}}
            old = {"update_id": 6, "message": {**good["message"], "date": 99}}
            stranger = {"update_id": 7, "message": {**good["message"], "from": {"id": 8}}}
            group = {"update_id": 8, "message": {**good["message"], "chat": {"type": "group", "id": -7}}}
            ordinary = {"update_id": 9, "message": {**good["message"], "text": "ordinary note"}}
            telegram.api.side_effect = [[good, old, stranger, group, ordinary], ProviderError("Telegram", 503),
                                        ProviderError("Telegram", 503)]
            with patch.object(bot, "process_update") as process, patch.object(katrin_service.worker.time, "sleep") as sleep:
                with self.assertRaises(ProviderError):
                    bot.run(personal_since=100, personal_test_text="fixture")
            process.assert_called_once_with(good)
            sleep.assert_called_once_with(20)
            self.assertEqual(telegram.api.call_count, 3)
            self.assertEqual(bot.get("offset"), 10)

    def test_each_reserve_replays_and_rolls_back_without_resetting_bindings_or_cursor(self):
        names = {katrin_service.MAIN_BOT: 11, "erexobot": 22, "katrinmalinabot": 33}
        for reserve in ("erexobot", "katrinmalinabot"):
            with self.subTest(reserve=reserve), TemporaryDirectory() as root:
                sheets = MediaGoogle()
                seen = []

                def worker():
                    route = os.environ[BOT_USERNAME]
                    data = Path(os.environ["TRACKER_DATA_DIR"])
                    data.mkdir(parents=True, exist_ok=True)
                    self.assertEqual(os.environ["TELEGRAM_BOT_TOKEN"], route + "-synthetic")
                    self.assertEqual(os.environ["TRACKER_BOUND_BASES"], '{"7":"fixture"}')
                    self.assertEqual(os.environ["TRACKER_PILOT_USERS"], "[7]")
                    bot = katrin_service.worker.Bot(MagicMock(), sheets, None, data, 7)
                    try:
                        bot.bind_telegram_sources(names[route])
                        seen.append(bot.get("offset"))
                        test_source_identity.SourceIdentityTest.submit(bot, 14, "/record Завтрак | Гранола | 80 г")
                        bot.put("offset", names[route])
                    finally:
                        bot.db.close()

                self.worker.side_effect = worker
                for route in (katrin_service.MAIN_BOT, reserve, reserve, katrin_service.MAIN_BOT):
                    env = {**PILOT, BOT_USERNAME: route, katrin_service.ACTIVE_BOT: route,
                           katrin_service.ROUTE_SECRETS[route]: route + "-synthetic", "TRACKER_DATA_DIR": root,
                           "TRACKER_BOUND_BASES": '{"7":"fixture"}', "TRACKER_PILOT_USERS": "[7]"}
                    with patch.dict(os.environ, env, clear=True):
                        self.assertEqual(katrin_service.run_polling_route(os.environ), "stopped")
                self.assertEqual(seen, [None, None, names[reserve], 11])
                self.assertEqual(len(sheets.inbox), 2)
                self.assertEqual(len(sheets.events), 2)

    def test_revocation_or_conflict_holds_all_routes_across_start(self):
        for error in (TelegramAccessRevoked(), TelegramPollConflict()):
            with self.subTest(error=error.status), TemporaryDirectory() as root:
                self.worker.reset_mock()
                self.worker.side_effect = error
                env = {**PILOT, KATRIN_TOKEN: "main-synthetic", "TRACKER_DATA_DIR": root}
                self.assertEqual(katrin_service.run_polling_route(env.copy()), f"http_{error.status}")
                reserve = {**env, katrin_service.ACTIVE_BOT: "erexobot", BOT_USERNAME: "erexobot",
                           katrin_service.ROUTE_SECRETS["erexobot"]: "reserve-synthetic"}
                self.assertEqual(katrin_service.run_polling_route(reserve), "held")
                self.worker.assert_called_once_with()
