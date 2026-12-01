# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Stable Railway entry point for the Katrin service."""

import json
import os
from pathlib import Path
from threading import Event

from . import katrin_preflight, main as worker
from .onboarding import OAUTH_KEYS
from .pilot_check import BOT_USERNAME, GOOGLE_EMAIL, KATRIN_TOKEN, KATRIN_USERNAMES
from .providers import ProviderError, Telegram, TelegramAccessRevoked, TelegramPollConflict


# Change the operating mode through a reviewed Rich release.
START_MODE = "paused"
IDENTITY_CLAIM = ".katrin-identity-20261201-confirmed-username"
TEST_BASE_ID = "KATRIN_TEST_BASE_ID"
ACTIVE_BOT = "KATRIN_ACTIVE_BOT"
ROUTE_HOLD = ".katrin-telegram-hold"
MAIN_BOT = "katrinmalinbot"
ROUTE_SECRETS = {
    MAIN_BOT: KATRIN_TOKEN,
    "erexobot": "KATRIN_RESERVE_EREXO_TOKEN",
    "katrinmalinabot": "KATRIN_RESERVE_MALINA_TOKEN",
}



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


def check_test_binding(env):
    import requests

    production = env.get("KATRIN_PRECHECK_WORKBOOK_ID")
    if not production:
        return "production_anchor_missing"
    try:
        katrin_preflight.checked_id(production)
    except katrin_preflight.CheckFailed:
        return "production_anchor_invalid"

    raw = env.get("KATRIN_PRECHECK_BOUND_BASES") or "{}"
    try:
        mapping = json.loads(raw)
    except json.JSONDecodeError:
        return "test_mapping_invalid_json"
    if not isinstance(mapping, dict):
        return "test_mapping_not_object"
    if production in mapping.values():
        return "test_mapping_contains_production"
    try:
        bound = worker.bound_base_ids(raw, None, production)
    except ValueError:
        return "test_mapping_invalid_entry"
    try:
        users = worker.pilot_user_ids(env.get("TRACKER_PILOT_USERS") or "[]")
    except ValueError:
        return "test_allowlist_invalid"
    selected = bound.keys() & users
    if not selected:
        return "test_binding_missing"
    if len(selected) != 1:
        return "test_binding_ambiguous"
    user, = selected
    with requests.Session() as session:
        try:
            result = katrin_preflight.inspect_bridge(session, env, bound[user])
        except KeyError:
            return "bridge_configuration_required"
        except katrin_preflight.CheckFailed:
            return "test_workbook_invalid"
        except ProviderError as error:
            status = error.status
            return f"http_{status}" if type(status) is int and 400 <= status < 600 else "bridge_unavailable"
    return "verified" if result["status"] == "ok" else "test_workbook_schema"


def check_google_test_base(env):
    """Read the pinned synthetic workbook while Telegram remains paused."""
    import requests

    report = {}
    with requests.Session() as session:
        target = katrin_preflight.section(
            report, "test_target", lambda: checked_test_target(env), summarize=lambda _: None)
        if target:
            katrin_preflight.section(
                report, "test_binding", lambda: single_test_binding(env, target), summarize=lambda _: None)
            bridge = katrin_preflight.section(
                report, "test_bridge", lambda: katrin_preflight.inspect_bridge(session, env, target),
                summarize=lambda _: None)
            if bridge:
                report["test_bridge"] = {"status": bridge["status"]}

    def check_reach_drive():
        with katrin_preflight.oauth_session(*(env[key] for key in OAUTH_KEYS)) as session:
            identity = katrin_preflight.account(session, env[GOOGLE_EMAIL])
            registry = env.get("TRACKER_PILOT_REGISTRY_ID", "")
            katrin_preflight.section(
                report, "test_registry", lambda: katrin_preflight.verify_registry(
                    session, registry, env[GOOGLE_EMAIL]), summarize=lambda _: None)
            if target:
                katrin_preflight.section(
                    report, "test_oauth_workbook", lambda: katrin_preflight.inspect_base(session, target),
                    summarize=lambda _: None)
            return identity

    katrin_preflight.section(report, "test_oauth_account", check_reach_drive, summarize=lambda _: None)
    return {name: {key: value for key, value in result.items() if key != "fingerprint"}
            for name, result in report.items()}


def checked_test_target(env):
    workbooks = [env.get(TEST_BASE_ID), env.get("KATRIN_PRECHECK_WORKBOOK_ID")]
    target, production = map(katrin_preflight.checked_id, workbooks)
    if target == production:
        raise katrin_preflight.CheckFailed("test_target_is_production")
    return target


def single_test_binding(env, target):
    try:
        bindings = worker.bound_base_ids(env.get("KATRIN_PRECHECK_BOUND_BASES") or "{}",
                                         None, env["KATRIN_PRECHECK_WORKBOOK_ID"])
        users = worker.pilot_user_ids(env.get("TRACKER_PILOT_USERS") or "[]")
    except ValueError:
        raise katrin_preflight.CheckFailed("test_binding_invalid") from None
    active = {user: sheet for user, sheet in bindings.items() if user in users}
    if len(active) != 1 or target not in active.values():
        raise katrin_preflight.CheckFailed("test_binding_missing")
    return next(iter(active))


def run_polling_route(env):
    import fcntl

    route = env.get(ACTIVE_BOT, MAIN_BOT).strip().removeprefix("@").casefold()
    secret = ROUTE_SECRETS.get(route)
    if env.get("TRACKER_PILOT") != "1" or not secret or not env.get(secret) or not env.get("TRACKER_DATA_DIR"):
        raise SystemExit("Katrin polling route requires an explicit pilot configuration and its named credential")
    root = Path(env["TRACKER_DATA_DIR"])
    root.mkdir(parents=True, exist_ok=True)
    hold = root / ROUTE_HOLD
    with (root / ".katrin-route.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if hold.exists():
            return "held"
        # Each reserve begins with its own cursor and retry state. The principal
        # route keeps its existing directory. All routes keep the workspace's bindings.
        data = root if route == MAIN_BOT else root / "reserves" / route
        if env.get(BOT_USERNAME, "").strip().removeprefix("@").casefold() != route:
            raise SystemExit("Katrin polling route requires a matching expected username")
        env[BOT_USERNAME] = route
        env["TELEGRAM_BOT_TOKEN"] = env[secret]
        env["TRACKER_DATA_DIR"] = str(data)
        try:
            worker.run_worker()
        except (TelegramAccessRevoked, TelegramPollConflict) as error:
            hold.touch(mode=0o600, exist_ok=True)
            return f"http_{error.status}"
    return "stopped"


def main():
    if os.environ.get("RAILWAY_SERVICE_NAME") != "katrin-bot":
        raise SystemExit("Katrin launcher requires the katrin-bot Railway service")

    if START_MODE == "paused":
        if os.environ.get(TEST_BASE_ID):
            report = check_google_test_base(os.environ)
            print(f"Katrin Google test base: {json.dumps(report, sort_keys=True)}", flush=True)
        print("Katrin: Telegram diagnostic and polling paused by incident hold", flush=True)
        Event().wait()
        return

    if START_MODE == "test-binding":
        status = check_test_binding(os.environ)
        print(f"Katrin test binding: {status}; polling disabled", flush=True)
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
    if worker.TELEGRAM_INCIDENT_PAUSED:
        status = "held"
    else:
        status = run_polling_route(os.environ)
    print(f"Katrin polling: {status}", flush=True)
    Event().wait()


if __name__ == "__main__":
    main()
