# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Stable Railway entry point for the Katrin service."""

import os
from pathlib import Path
from threading import Event

from . import katrin_preflight, main as worker
from .pilot_check import BOT_USERNAME, KATRIN_TOKEN, KATRIN_USERNAMES
from .providers import ProviderError, Telegram


# Change the operating mode through a reviewed Rich release.
START_MODE = "identity"
IDENTITY_CLAIM = ".katrin-identity-20261201-confirmed-username"



def check_identity_once(env):
    import requests

    token = env.get(KATRIN_TOKEN)
    data = env.get("TRACKER_DATA_DIR")
    expected = env.get(BOT_USERNAME, "KatrinMalinaBot").strip().removeprefix("@").casefold()
    if not token or not data or expected not in KATRIN_USERNAMES:
        return "configuration_required"

    # Take the claim before calling Telegram, so an uncertain result or a restart cannot repeat it.
    claim = Path(data) / IDENTITY_CLAIM
    try:
        with claim.open("x") as mark:
            mark.write("started\n")
            mark.flush()
            os.fsync(mark.fileno())
        directory = os.open(claim.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except FileExistsError:
        return "already_claimed"
    except OSError:
        return "state_unavailable"

    with requests.Session() as session:
        session.max_redirects = 0
        try:
            account = Telegram(session, token, state_dir=data).api("getMe", {})
        except ProviderError as error:
            status = error.status
            return f"http_{status}" if type(status) is int and 400 <= status < 600 else "transport_error"
        except (TypeError, KeyError, ValueError):
            return "invalid_response"
    if (not isinstance(account, dict) or account.get("is_bot") is not True
            or type(account.get("id")) is not int or account["id"] <= 0
            or str(account.get("username", "")).casefold() != expected):
        return "identity_mismatch"
    return "verified"

def main():
    if os.environ.get("RAILWAY_SERVICE_NAME") != "katrin-bot":
        raise SystemExit("Katrin launcher requires the katrin-bot Railway service")

    if START_MODE == "paused":
        print("Katrin: Telegram diagnostic and polling paused by incident hold", flush=True)
        Event().wait()
        return

    if START_MODE == "identity":
        status = check_identity_once(os.environ)
        print(f"Katrin identity: {status}; polling disabled", flush=True)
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
