# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Stable Railway entry point for the Katrin service."""

import os
from threading import Event

from . import katrin_preflight, main as worker
from .pilot_check import BOT_USERNAME, KATRIN_TOKEN, KATRIN_USERNAMES


# Change the operating mode through a reviewed Rich release.
START_MODE = "paused"


def main():
    if os.environ.get("RAILWAY_SERVICE_NAME") != "katrin-bot":
        raise SystemExit("Katrin launcher requires the katrin-bot Railway service")

    if START_MODE == "paused":
        print("Katrin: Telegram diagnostic and polling paused by incident hold", flush=True)
        Event().wait()
        return

    if START_MODE in {"inspect", "init-registry"}:
        status = katrin_preflight.main([START_MODE])
        print(f"Katrin {START_MODE} finished; check_exit={status}; polling disabled", flush=True)
        Event().wait()
        return

    if START_MODE != "polling":
        raise SystemExit("Invalid Katrin start mode")
    pilot_username = os.environ.get(BOT_USERNAME, "").strip().removeprefix("@").casefold()
    if os.environ.get("TRACKER_PILOT") != "1" or pilot_username not in KATRIN_USERNAMES:
        raise SystemExit("Katrin polling requires the Katrin Telegram pilot configuration")
    if token := os.environ.get(KATRIN_TOKEN):
        os.environ["TELEGRAM_BOT_TOKEN"] = token
    worker.main()


if __name__ == "__main__":
    main()
