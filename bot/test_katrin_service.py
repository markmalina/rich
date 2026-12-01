# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import os
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from . import katrin_service
from .pilot_check import BOT_USERNAME, KATRIN_TOKEN
from .providers import ProviderError


SERVICE = {"RAILWAY_SERVICE_NAME": "katrin-bot"}
PILOT = {**SERVICE, "TRACKER_PILOT": "1", BOT_USERNAME: "KatrinMalinaBot"}


class KatrinServiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules, requests=MagicMock()))
        self.inspect = self.enterContext(patch.object(katrin_service.katrin_preflight, "main"))
        self.worker = self.enterContext(patch.object(katrin_service.worker, "main"))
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
        with patch.dict(os.environ, PILOT, clear=True), patch.object(katrin_service, "START_MODE", "polling"):
            katrin_service.main()
        self.worker.assert_called_once_with()
        self.inspect.assert_not_called()
        self.wait.assert_not_called()

    def test_named_secret_is_used_by_the_polling_worker(self):
        env = {**PILOT, BOT_USERNAME: "KatrinMalinBot", KATRIN_TOKEN: "synthetic-token",
               "TELEGRAM_BOT_TOKEN": "former-token"}
        with patch.dict(os.environ, env, clear=True), patch.object(katrin_service, "START_MODE", "polling"):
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
