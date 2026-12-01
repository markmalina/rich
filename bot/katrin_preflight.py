# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Private deployment checks for Katrin. Output consists exclusively of status codes and fingerprints."""

from contextlib import ExitStack, closing
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys

from tracking.bootstrap import SPEC_PATH
from .ledger import INBOX_HEADERS
from .onboarding import (
    DRIVE_ABOUT_URL, DRIVE_URL, FILE_ID, OAUTH_KEYS, SHEET_MIME, WRITE_REJECTED,
    PilotProvisioner, init_registry, oauth_session,
)
from .pilot_check import BOT_USERNAME, GOOGLE_EMAIL, KATRIN_TOKEN, KATRIN_USERNAMES, verify_telegram
from .providers import ProviderError, SHEETS_URL, ScriptSheets, Sheets, Telegram, request
from .rich_rules import REVISION_HEADER, RULE_TAB, SCHEMA, read_manifest_range

VOLUME_REGISTRY = "@katrin-volume"
STATE = "katrin-registry.sqlite"
REGISTRY_NAME = "Реестр Face · Катрин"
REGISTRY_MARK = "katrinFreeRegistryV1"
FACE_URL = re.compile(r"https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]{1,200})/edit(?:[?#][^\s]*)?")
FACE_TAB = re.compile(r"[?#&]gid=([0-9]+)(?:[&#]|$)")


PUBLIC_FAILURES = {
    "unexpected_account", "account_id_missing", "invalid_file_id", "registry_search_incomplete",
    "registry_identity_ambiguous", "volume_missing", "volume_identity_conflict", "previous_creation_unconfirmed",
    "registry_owner_or_tag", "registry_shared", "registry_unconfigured", "workbook_schema",
    "group_id_invalid", "group_identity_mismatch", "group_membership_unconfirmed",
    "face_routes_schema", "face_route_invalid", "face_schema_or_target", "face_unconfigured", "telegram_identity",
    "test_target_is_production", "test_binding_invalid", "test_binding_missing",
}


class CheckFailed(Exception):
    """An expected preflight condition; the reporter emits only whitelisted codes."""


def fingerprint(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


def google(session, verb, url, **kwargs):
    return request(session, "Google", verb, url, timeout=30, **kwargs).json()


def account(session, expected):
    user = google(session, "GET", DRIVE_ABOUT_URL, params={"fields": "user(emailAddress,permissionId)"})["user"]
    actual = user.get("emailAddress", "").strip().casefold()
    # Both the full pinned address and the established Rich Drive Box identity are required.
    if not actual or actual != expected.strip().casefold() or actual.partition("@")[0].replace(".", "") != "richdrivebox":
        raise CheckFailed("unexpected_account")
    ident = user.get("permissionId")
    if not isinstance(ident, str) or not ident:
        raise CheckFailed("account_id_missing")
    return ident


def checked_id(value):
    if not isinstance(value, str) or not FILE_ID.fullmatch(value):
        raise CheckFailed("invalid_file_id")
    return value


def registry_scope(bot_id, email):
    return hashlib.sha256(f"{bot_id}\n{email.strip().casefold()}".encode()).hexdigest()


def read_registry(directory, bot_id, email):
    """Open a verified private local reference in read-only mode; never poll or provision."""
    if not directory or not (Path(directory) / STATE).is_file():
        raise ProviderError("Katrin", "registry reference unavailable")
    db_path = (Path(directory) / STATE).resolve()
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT id FROM registry WHERE scope=? AND ready=1",
                         (registry_scope(bot_id, email),)).fetchone()
    if not row or not isinstance(row[0], str) or not FILE_ID.fullmatch(row[0]):
        raise ProviderError("Katrin", "registry reference unavailable")
    return row[0]


def discover(session, scope):
    # Previous releases could create an untagged registry. Its identity must be pinned explicitly.
    result = google(session, "GET", DRIVE_URL, params={
        "q": f"trashed = false and 'me' in owners and mimeType = '{SHEET_MIME}' and "
             f"(appProperties has {{key='{REGISTRY_MARK}' and value='{scope}'}} "
             f"or name='{REGISTRY_NAME}' or name='Реестр Face · RX')",
        "fields": "incompleteSearch,nextPageToken,files(id,appProperties)", "pageSize": 100,
    })
    files = result["files"]
    if result.get("incompleteSearch") or result.get("nextPageToken"):
        raise CheckFailed("registry_search_incomplete")
    tagged = [entry for entry in files if entry.get("appProperties", {}).get(REGISTRY_MARK) == scope]
    if len(tagged) == 1:
        return checked_id(tagged[0]["id"])
    if tagged or files:
        raise CheckFailed("registry_identity_ambiguous")
    return None


def verify_registry(session, target, email):
    target = checked_id(target)
    pilot = PilotProvisioner(session, target)
    pilot.base_metadata(target)  # includes the active OAuth user's canEdit capability
    pilot.verify_registry(email)
    return target


def provision_registry(session, directory, scope, email):
    if not directory:
        raise CheckFailed("volume_missing")
    root = Path(directory)
    root.mkdir(exist_ok=True, parents=True)
    state = root / STATE
    # A separate lock serializes setup through restarts and other processes on this volume.
    with os.fdopen(os.open(root / "katrin-registry.lock", os.O_CREAT | os.O_RDWR, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        os.close(os.open(state, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(state)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS registry (scope TEXT PRIMARY KEY, id TEXT, ready INTEGER DEFAULT 0)")
            prior = db.execute("SELECT scope,id,ready FROM registry").fetchone()
            if prior and prior[0] != scope:
                raise CheckFailed("volume_identity_conflict")
            target = prior[1] if prior else None
            if target and prior[2]:
                return verify_registry(session, target, email)
            if not target:
                target = discover(session, scope)
            if not target:
                if prior:
                    raise CheckFailed("previous_creation_unconfirmed")
                # Commit intent before POST. On unknown outcome, retry may discover the tag, never issue a second POST.
                with db:
                    db.execute("INSERT INTO registry(scope) VALUES (?)", (scope,))
                try:
                    result = google(session, "POST", DRIVE_URL, params={"fields": "id"}, json={
                        "name": REGISTRY_NAME, "mimeType": SHEET_MIME, "appProperties": {REGISTRY_MARK: scope},
                    })
                except ProviderError as error:
                    if error.status in WRITE_REJECTED:
                        with db:
                            db.execute("DELETE FROM registry WHERE scope=?", (scope,))
                    raise
                target = checked_id(result.get("id"))
            with db:
                db.execute("INSERT INTO registry(scope,id) VALUES (?,?) ON CONFLICT(scope) DO UPDATE SET id=excluded.id",
                           (scope, target))
            pilot = PilotProvisioner(session, target)
            url, meta = pilot.base_metadata(target)
            if (meta.get("ownedByMe") is not True or meta.get("appProperties", {}).get(REGISTRY_MARK) != scope):
                raise CheckFailed("registry_owner_or_tag")
            permissions = google(session, "GET", url + "/permissions", params={
                "fields": "nextPageToken,permissions(type,role)", "pageSize": 20,
            })
            if permissions.get("nextPageToken") or permissions.get("permissions") != [{"type": "user", "role": "owner"}]:
                raise CheckFailed("registry_shared")
            init_registry(session, target)  # explicit ID: no file creation or ID printed by onboarding
            verify_registry(session, target, email)
            with db:
                db.execute("UPDATE registry SET ready=1 WHERE scope=?", (scope,))
            return target


def registry(session, env, bot_id, mode):
    expected = env[GOOGLE_EMAIL]
    target = env.get("TRACKER_PILOT_REGISTRY_ID")
    if target and target != VOLUME_REGISTRY:
        return verify_registry(session, target, expected)
    scope = registry_scope(bot_id, expected)
    directory = env.get("TRACKER_DATA_DIR")
    if mode == "init-registry":
        return provision_registry(session, directory, scope, expected)
    if directory and (Path(directory) / STATE).exists():
        target = read_registry(directory, bot_id, expected)
    else:
        target = discover(session, scope)
    if not target:
        raise CheckFailed("registry_unconfigured")
    return verify_registry(session, target, expected)


def verify_workbook_schema(sheets):
    if (sheets.read("'Входящие'!A1:H1") != [INBOX_HEADERS]
            or sheets.read("'События'!I1") != [["ID входящего"]]
            or sheets.read("'Входящие'!I1") != [[REVISION_HEADER]]
            or ["Версия схемы", SCHEMA] not in read_manifest_range(sheets, RULE_TAB)):
        raise CheckFailed("workbook_schema")


def inspect_base(session, base_id):
    target = checked_id(base_id)
    pilot = PilotProvisioner(session, target)
    pilot.base_metadata(target)
    verify_workbook_schema(pilot.registry)
    return target


def inspect_bridge(session, env, base_id):
    """Check the existing workbook-scoped Rich bridge through its read API."""
    target = checked_id(base_id)
    sheets = ScriptSheets(session, env["KATRIN_PRECHECK_BRIDGE_URL"], env["KATRIN_PRECHECK_BRIDGE_TOKEN"], target)
    checks = {
        "inbox_header": sheets.read("'Входящие'!A1:H1") == [INBOX_HEADERS],
        "event_source_header": sheets.read("'События'!I1") == [["ID входящего"]],
        "revision_header": sheets.read("'Входящие'!I1") == [[REVISION_HEADER]],
        "schema_version": ["Версия схемы", SCHEMA] in read_manifest_range(sheets, RULE_TAB),
    }
    return {"status": "ok" if all(checks.values()) else "workbook_schema",
            "fingerprint": fingerprint(target), "checks": checks}


def inspect_faces(session, base_id):
    target = checked_id(base_id)
    spec = json.loads(SPEC_PATH.read_text())
    header = next(tab["header"] for tab in spec["sheets"] if tab["title"] == "Faces")
    rows = Sheets(target, session=session).read("'Faces'!A:H")
    if not rows or rows[0] != header:
        raise CheckFailed("face_routes_schema")
    seen = {target}
    verified = []
    for row in rows[1:]:
        if not any(row):
            continue
        if len(row) < 2 or not all(isinstance(item, str) and item.strip() for item in row[:2]):
            raise CheckFailed("face_route_invalid")
        match, tab = FACE_URL.fullmatch(row[1]), FACE_TAB.search(row[1])
        if not match or not tab or match[1] in seen or any(type(flag) is not bool and flag != "" for flag in row[2:]):
            raise CheckFailed("face_route_invalid")
        file_id = match[1]
        seen.add(file_id)
        pilot = PilotProvisioner(session, file_id)
        pilot.base_metadata(file_id)
        info = google(session, "GET", f"{SHEETS_URL}/{file_id}", params={
            "fields": "spreadsheetId,properties(title),sheets(properties(title,sheetId))",
        })
        if (info.get("spreadsheetId") != file_id or info["properties"]["title"] != row[0].strip()
                or not any(sheet["properties"] == {"title": "События", "sheetId": int(tab[1])} for sheet in info["sheets"])
                or pilot.registry.read("'События'!A1:J1") != [spec["face"]["header"]]):
            raise CheckFailed("face_schema_or_target")
        verified.append(fingerprint(file_id))
    if not verified:
        raise CheckFailed("face_unconfigured")
    return verified


def section(report, name, operation, *, summarize=fingerprint):
    try:
        value = operation()
        report[name] = {"status": "ok", "fingerprint": summarize(value)}
        return value
    except CheckFailed as error:
        report[name] = {"status": error.args[0] if error.args and error.args[0] in PUBLIC_FAILURES else "check_failed"}
    except ProviderError as error:
        report[name] = {"status": "provider_error"}
        if type(error.status) is int and 100 <= error.status < 600:
            report[name]["http"] = error.status
    except (KeyError, ValueError, TypeError, AttributeError, OSError, sqlite3.Error):
        report[name] = {"status": "configuration_or_response_error"}


def inspect_group(telegram, bot_id, raw_id):
    """Check only the named pilot chat. Report no participant identifiers."""
    if not re.fullmatch(r"-[1-9][0-9]{0,16}", raw_id):
        raise CheckFailed("group_id_invalid")
    chat_id = int(raw_id)
    chat = telegram.api("getChat", {"chat_id": chat_id})
    if chat.get("id") != chat_id or chat.get("type") not in {"group", "supergroup"} or chat.get("title") != "Друзья":
        raise CheckFailed("group_identity_mismatch")
    member = telegram.api("getChatMember", {"chat_id": chat_id, "user_id": bot_id})
    if member.get("user", {}).get("id") != bot_id:
        raise CheckFailed("group_membership_unconfirmed")
    role = member.get("status")
    if role not in {"administrator", "member", "restricted", "left", "kicked"}:
        raise CheckFailed("group_membership_unconfirmed")
    private = not (chat.get("username") or chat.get("active_usernames"))
    hidden = not chat.get("has_visible_history", False)
    forum = bool(chat.get("is_forum"))
    ready = chat["type"] == "supergroup" and private and hidden and not forum and role == "administrator"
    return {"status": "ok" if ready else "configuration_required", "type": chat["type"],
            "bot_role": role, "private": private, "hidden_history": hidden, "forum": forum}


def run(mode, env):
    import requests
    names = ("telegram", "google_account", "registry", "workbook", "face")
    report = {name: {"status": "blocked"} for name in names}
    report["face_timer"] = {"status": "not_observed"}
    if mode not in {"inspect", "init-registry"}:
        return {"mode": {"status": "invalid"}}, False
    with ExitStack() as stack:
        tg = stack.enter_context(requests.Session())
        def check_telegram():
            expected = env.get(BOT_USERNAME, "KatrinMalinaBot").strip().removeprefix("@").casefold()
            if expected not in KATRIN_USERNAMES:
                raise CheckFailed("telegram_identity")
            identity = verify_telegram(telegram, expected)
            if type(identity.get("id")) is not int or identity["id"] <= 0:
                raise CheckFailed("telegram_identity")
            return identity["id"]
        token = env.get(KATRIN_TOKEN) or env.get("KATRIN_PROBE_TOKEN") or env.get("TELEGRAM_BOT_TOKEN", "")
        telegram = Telegram(tg, token,
                            state_dir=env.get("TRACKER_DATA_DIR"))
        bot_id = section(report, "telegram", check_telegram)
        if env.get("KATRIN_PRECHECK_GROUP_ID"):
            report["telegram_group"] = {"status": "blocked"}
            if bot_id:
                result = section(report, "telegram_group", lambda: inspect_group(
                    telegram, bot_id, env["KATRIN_PRECHECK_GROUP_ID"]), summarize=lambda value: None)
                if result:
                    report["telegram_group"] = result
        google_session = None
        def check_account():
            nonlocal google_session
            google_session = stack.enter_context(oauth_session(*(env[key] for key in OAUTH_KEYS)))
            return account(google_session, env[GOOGLE_EMAIL])
        owner = section(report, "google_account", check_account)
        base = env.get("KATRIN_PRECHECK_WORKBOOK_ID") or env.get("TRACKER_SPREADSHEET_ID")
        if any(env.get(name) for name in ("KATRIN_PRECHECK_BRIDGE_URL", "KATRIN_PRECHECK_BRIDGE_TOKEN")):
            bridge = section(report, "workbook_bridge", lambda: inspect_bridge(tg, env, base),
                             summarize=lambda value: None)
            if bridge:
                report["workbook_bridge"] = bridge
        if owner:
            if bot_id:
                section(report, "registry", lambda: registry(google_session, env, bot_id, mode))
            section(report, "workbook", lambda: inspect_base(google_session, base))
            configured_registry = env.get("TRACKER_PILOT_REGISTRY_ID", "")
            if FILE_ID.fullmatch(configured_registry):
                report["registry"]["fingerprint"] = fingerprint(configured_registry)
            section(report, "face", lambda: inspect_faces(google_session, base), summarize=lambda values: values)
        if isinstance(base, str) and FILE_ID.fullmatch(base):
            report["workbook"]["configured_fingerprint"] = fingerprint(base)
    required = list(names if mode == "inspect" else names[:3])
    if mode == "inspect" and "telegram_group" in report:
        required.append("telegram_group")
    return report, all(report[name]["status"] == "ok" for name in required)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    logging.disable(logging.CRITICAL)
    try:
        report, ok = run(args[0] if len(args) == 1 else "", os.environ)
    except Exception:
        report, ok = {"preflight": {"status": "internal_error"}}, False
    print(json.dumps(report, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
