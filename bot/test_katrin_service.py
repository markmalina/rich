# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import os
import unittest
from unittest.mock import patch

from . import katrin_service
from .pilot_check import BOT_USERNAME, KATRIN_TOKEN


SERVICE = {"RAILWAY_SERVICE_NAME": "katrin-bot"}
PILOT = {**SERVICE, "TRACKER_PILOT": "1", BOT_USERNAME: "KatrinMalinaBot"}


class KatrinServiceTests(unittest.TestCase):
    def setUp(self):
        self.inspect = self.enterContext(patch.object(katrin_service.katrin_preflight, "main"))
        self.worker = self.enterContext(patch.object(katrin_service.worker, "main"))
        event = self.enterContext(patch.object(katrin_service, "Event"))
        self.wait = event.return_value.wait

    def test_incident_hold_skips_inspection_and_polling(self):
        with patch.dict(os.environ, {**PILOT, KATRIN_TOKEN: "synthetic-token"}, clear=True), patch("builtins.print"):
            katrin_service.main()
            self.assertNotIn("TELEGRAM_BOT_TOKEN", os.environ)
        self.inspect.assert_not_called()
        self.worker.assert_not_called()
        self.wait.assert_called_once_with()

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
