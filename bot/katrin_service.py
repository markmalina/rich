# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Stable Railway entry point for the Katrin service."""

from contextlib import ExitStack, closing
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from threading import Event
from time import sleep

from . import katrin_preflight, main as worker
from .diary_learning import DiaryLearning
from .diary_review import DiaryAudits, DiaryReviewer
from .jar_conversation import JarConversation
from .live_progress import ProgressCard
from .onboarding import OAUTH_KEYS
from .pilot_check import BOT_USERNAME, GOOGLE_EMAIL, KATRIN_TOKEN, KATRIN_USERNAMES, verify_telegram
from .providers import Model, ProviderError, ScriptSheets, Sheets, Telegram, TelegramAccessRevoked, TelegramPollConflict
from .rich_rules import LOCAL_RULES, read_manifest_range


# Change the operating mode through a reviewed Rich release.
START_MODE = "paused"
IDENTITY_CLAIM = ".katrin-identity-20261201-confirmed-username"
TEST_BASE_ID = "KATRIN_TEST_BASE_ID"
TEST_PROBE_PROFILE = "KATRIN_TEST_PROBE_PROFILE_ID"
PROBE_BOT_ID = 402612010000000001
PROBE_MESSAGE_ID = 40120261201
ACTIVE_BOT = "KATRIN_ACTIVE_BOT"
ROUTE_HOLD = ".katrin-telegram-hold"
MAIN_BOT = "katrinmalinbot"
PERSONAL_MODE = "KATRIN_PERSONAL_MODE"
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
            if bridge and bridge["status"] == "ok" and env.get(TEST_PROBE_PROFILE):
                result = katrin_preflight.section(
                    report, "test_write", lambda: check_test_write(session, env, target), summarize=lambda _: None)
                if result:
                    report["test_write"] = result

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


class ProbeReply:
    """Discard local replies. This transport has no Telegram client."""

    def message(self, _chat_id, _text):
        pass


def check_test_write(session, env, target):
    profile, = worker.pilot_user_ids(f"[{env[TEST_PROBE_PROFILE]}]")
    sheets = ScriptSheets(session, env["KATRIN_PRECHECK_BRIDGE_URL"], env["KATRIN_PRECHECK_BRIDGE_TOKEN"], target)
    if not any(row and str(row[0]).startswith(f"tg-{profile}-") for row in sheets.read("'Входящие'!A2:A")):
        return {"status": "profile_history_missing"}
    try:
        return replay_test_record(Path(env["TRACKER_DATA_DIR"]), sheets, profile)
    except worker.InboxPending:
        return {"status": "write_pending"}


def replay_test_record(root, sheets, profile):
    import fcntl

    state = root / ".tracker4-google-probe"
    state.mkdir(mode=0o700, exist_ok=True)
    received = datetime(2026, 12, 1, 17, 50, tzinfo=worker.MOSCOW)
    message = {"chat": {"type": "private", "id": profile}, "from": {"id": profile},
               "message_id": PROBE_MESSAGE_ID, "date": int(received.timestamp()),
               "text": "/record Завтрак | Гранола Tracker 4 · синтетический контроль | 80 г"}
    read_backs = []
    with (state / "probe.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for _ in range(2):
            bot = worker.Bot(ProbeReply(), None, None, state, None)
            with closing(bot.db):
                bot.bind_telegram_sources(PROBE_BOT_ID)
                bot.install_bound_sheets({profile: sheets}, None)
                if bot.registered_sheet(profile) is not sheets:
                    return {"status": "profile_not_bound"}
                bot.dispatch(PROBE_MESSAGE_ID, message, received)
                origin = bot.source_id(profile, PROBE_MESSAGE_ID)
            inbox = [i for i, row in enumerate(sheets.read("'Входящие'!A2:A"), 2) if row and row[0] == origin]
            events = [(i, row) for i, row in enumerate(sheets.read("'События'!A2:O"), 2)
                      if len(row) > 8 and row[8] == origin]
            if len(inbox) != 1 or len(events) != 1:
                return {"status": "write_unconfirmed"}
            event_row, event = events[0]
            if len(event) <= 11 or event[3:6] != ["Завтрак", 80, "г"] or event[11] != f"{origin}-e1":
                return {"status": "write_unconfirmed"}
            read_backs.append((inbox[0], event_row))
    if read_backs[0] != read_backs[1]:
        return {"status": "replay_changed_rows"}
    inbox, event = read_backs[0]
    return {"status": "verified", "binding": "isolated_probe", "inbox_row": inbox,
            "event_row": event, "replay": "same_rows"}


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


def saved_startup_cards(database, owner, target, since, test_text):
    """Use only previously bound, acknowledged and still queued personal messages."""
    if not database.is_file():
        return None, []
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            state = {key: json.loads(value) for key, value in db.execute(
                "SELECT key, value FROM state WHERE key IN ('personal_destination', 'telegram_source_identity')")}
            identity = state.get("telegram_source_identity")
            if (state.get("personal_destination") != [owner, target] or not isinstance(identity, dict)
                    or identity.get("mode") != "bot" or type(identity.get("bot")) is not int or identity["bot"] <= 0):
                return None, []
            rows = db.execute("""
                SELECT p.update_id, p.thread_id, p.source_id, p.message_id, i.payload, d.payload
                FROM live_progress p
                LEFT JOIN personal_intake i ON i.id=p.update_id
                LEFT JOIN deferred_inbox d ON d.update_id=p.update_id AND d.user=p.chat_id AND d.needs_review=0
                LEFT JOIN diary_audits a ON a.update_id=p.update_id
                WHERE p.chat_id=? AND p.finished=0 AND p.source_id>0 AND p.message_id>0
                    AND (i.id IS NOT NULL OR d.update_id IS NOT NULL)
                    AND (a.phase IS NULL OR a.phase IN ('ready','awaiting'))
                ORDER BY p.update_id
            """, (owner,)).fetchall()
        cards = []
        for update_id, thread, source, message_id, pending, deferred in rows:
            if type(message_id) is not int or message_id <= 0:
                continue
            if pending is not None:
                update = json.loads(pending)
                if update.get("update_id") != update_id:
                    continue
                message = update.get("message", {})
                if message.get("message_thread_id") != thread:
                    continue
            else:
                message = json.loads(deferred)
            if (worker.accepts_personal_message(owner, message, since, test_text)
                    and type(message.get("message_id")) is int and message["message_id"] == source):
                cards.append((update_id, owner, thread, source, message_id))
        return identity["bot"], cards
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        logging.warning("Katrin personal: saved startup cards unavailable")
        return None, []


class StartupWorkbook:
    """Retry only the specific read-only preflight call; never replay the worker."""

    def __init__(self, sheets, notice, alternate=None):
        self.sheets = sheets
        self.notice = notice
        self.alternate = alternate

    def read(self, area):
        for attempt in (1, 2):
            try:
                return self.sheets.read(area)
            except ProviderError as error:
                logging.warning("Katrin personal startup: workbook read %s, attempt %s: %s", area, attempt, error)
                if attempt == 2 or not worker.retryable(error):
                    raise
                if self.alternate is not None and error.provider == "Apps Script" and error.status != 429:
                    logging.info("Katrin personal startup: verifying the same workbook via Google Sheets")
                    self.sheets = self.alternate()
                    self.alternate = None
                    return self.sheets.read(area)
                self.notice("Связь с БАЗОЙ прервалась. Сообщение в очереди, повторю проверку.")
                sleep(max(20, getattr(error, "retry_after", 0)))


def verify_personal_telegram(telegram):
    try:
        return verify_telegram(telegram, MAIN_BOT)
    except ProviderError as error:
        if error.provider != "Telegram" or error.status == 429 or not worker.retryable(error):
            raise
        logging.warning("Katrin personal startup: temporary Telegram check failure (%s); retrying once", error.status)
        sleep(20)
        return verify_telegram(telegram, MAIN_BOT)


def run_personal_route(env, mode):
    import fcntl
    import requests

    profile = env.get("TRACKER_OWNER_ID", "")
    since = env.get("KATRIN_PERSONAL_START_AT", "")
    test_text = env.get("KATRIN_PERSONAL_TEST_TEXT") if mode == "closed" else None
    if mode == "closed" and (messages := env.get("KATRIN_PERSONAL_TEST_MESSAGES")):
        try:
            parsed = json.loads(messages)
        except ValueError:
            return "configuration_required"
        if (not isinstance(parsed, list) or not 1 <= len(parsed) <= 16
                or any(not isinstance(item, str) or not item.strip() or len(item) > 3000 for item in parsed)):
            return "configuration_required"
        test_text = tuple(parsed)
    expected = env.get(BOT_USERNAME, "").strip().removeprefix("@").casefold()
    if (expected != MAIN_BOT or env.get(ACTIVE_BOT) != MAIN_BOT
            or not re.fullmatch(r"[1-9][0-9]{0,17}", profile)
            or not re.fullmatch(r"[1-9][0-9]{9}", since) or (mode == "closed" and not test_text)
            or not all(env.get(key) for key in (KATRIN_TOKEN, "OPENAI_API_KEY", "TRACKER_DATA_DIR"))):
        return "configuration_required"
    try:
        production = katrin_preflight.checked_id(env.get("TRACKER_SPREADSHEET_ID"))
        if production != env.get("KATRIN_PRECHECK_WORKBOOK_ID"):
            return "destination_mismatch"
        target = katrin_preflight.checked_id(env.get("KATRIN_PERSONAL_TEST_BOOK")) if mode == "closed" else production
    except katrin_preflight.CheckFailed:
        return "configuration_required"
    if mode == "closed" and target == production:
        return "test_target_is_production"

    root = Path(env["TRACKER_DATA_DIR"])
    root.mkdir(parents=True, exist_ok=True)
    hold = root / ROUTE_HOLD
    with (root / ".katrin-route.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if hold.exists():
            return "held"
        data = root / ("personal-closed" if mode == "closed" else "personal")
        data.mkdir(mode=0o700, exist_ok=True)
        with requests.Session() as session, requests.Session() as telegram_session, ExitStack() as startup_sessions:
            telegram_session.max_redirects = 0
            phase = "startup"
            progress = None
            cards = []

            def notice(text):
                for card in cards:
                    if not card.edit_startup_notice(telegram_session, text):
                        break

            def alternate_workbook():
                google = startup_sessions.enter_context(katrin_preflight.oauth_session(*(env[key] for key in OAUTH_KEYS)))
                try:
                    katrin_preflight.account(google, env[GOOGLE_EMAIL])
                except katrin_preflight.CheckFailed:
                    raise ProviderError("Google Sheets", "account identity mismatch") from None
                return Sheets(target, session=google)

            try:
                from .katrin_snapshot import PersonalSnapshot
                from .personal_intake import PersonalHealth

                sheets = ScriptSheets(session, env["KATRIN_PRECHECK_BRIDGE_URL"], env["KATRIN_PRECHECK_BRIDGE_TOKEN"], target)
                health = PersonalHealth()
                sheets.on_success = health.google_success
                telegram = Telegram(telegram_session, env[KATRIN_TOKEN], state_dir=root)
                database = data / "bot.sqlite"
                saved_bot, pending = saved_startup_cards(database, int(profile), target, int(since), test_text)
                account = None
                if pending:
                    account = verify_personal_telegram(telegram)
                    if account["id"] != saved_bot:
                        return "destination_mismatch"
                    progress = worker.LiveProgress(database, telegram)
                    cards = [ProgressCard(progress, *row) for row in pending]
                    notice("Перезапустилась. Сообщение в очереди, проверяю доступ к БАЗЕ.")
                try:
                    alternate = alternate_workbook if mode == "live" and all(env.get(key) for key in (*OAUTH_KEYS, GOOGLE_EMAIL)) else None
                    startup = StartupWorkbook(sheets, notice, alternate)
                    worker.verify_ledger_schema(startup)
                    read_manifest_range(startup, LOCAL_RULES)
                    if mode == "live" and not any(
                            row and str(row[0]).startswith(f"tg-{profile}-") for row in startup.read("'Входящие'!A2:A")):
                        notice("Не удалось подтвердить привязку БАЗЫ. Сообщение сохранено, обработка приостановлена.")
                        return "owner_history_unconfirmed"
                except (TelegramAccessRevoked, TelegramPollConflict):
                    raise
                except ProviderError:
                    notice("Связь с БАЗОЙ не подтверждена. Сообщение сохранено, обработка приостановлена.")
                    raise
                finally:
                    startup_sessions.close()
                if account is None:
                    account = verify_personal_telegram(telegram)
                model = Model(session, env["OPENAI_API_KEY"], "gpt-5.4-mini", "gpt-transcribe", "ru")
                bot = worker.Bot(telegram, sheets, model, data, int(profile), typing=telegram.typing,
                                 live_progress=progress or worker.LiveProgress(database, telegram))
                with closing(bot.db):
                    review_model = Model(session, env["OPENAI_API_KEY"], "gpt-5.4-nano", "gpt-transcribe", "ru")
                    review_prompt = (worker.ROOT / "tracking" / "diary-review-prompt.md").read_text(encoding="utf-8")
                    text_replay_review = (worker.ROOT / "tracking" / "diary-replay-review-prompt.md").read_text(
                        encoding="utf-8")
                    event_rules = (worker.ROOT / "tracking" / "event-rules.md").read_text(encoding="utf-8")
                    bot.diary_reviewer = DiaryReviewer(review_model, review_prompt + "\n\n" + event_rules,
                                                       text_replay_instructions=text_replay_review)
                    bot.diary_audits = DiaryAudits(bot.db)
                    feedback_prompt = (worker.ROOT / "tracking" / "diary-feedback-prompt.md").read_text(
                        encoding="utf-8")
                    rules_directory = root if mode == "live" else data
                    bot.diary_learning = DiaryLearning(bot, review_model, feedback_prompt,
                                                       rules_directory / "shared-diary-rules.sqlite")
                    bot.personal_health = health
                    if mode == "live":
                        bot.personal_snapshot = PersonalSnapshot(root)
                        granola_profile = env.get("KATRIN_GRANOLA_OWNER_ID", "")
                        granola_owner = int(granola_profile) if re.fullmatch(r"[1-9][0-9]{0,17}", granola_profile) else None
                        if granola_owner is None:
                            logging.warning("Katrin personal: granola operator ID is missing or invalid")
                        bot.jar_conversation = JarConversation(
                            telegram, session, account["id"], db=bot.db, owner=granola_owner,
                            channel_url=env.get("KATRIN_GRANOLA_CHANNEL_URL"),
                            sbp_phone=env.get("KATRIN_GRANOLA_SBP_PHONE"),
                            verified_codes=env.get("KATRIN_GRANOLA_VERIFIED_CODES", ""),
                        )
                    bot.instructions = event_rules + "\n\n" + bot.instructions
                    bot.bind_telegram_sources(account["id"], "bot")
                    destination = [int(profile), target]
                    if bot.get("personal_destination", destination) != destination:
                        return "destination_mismatch"
                    bot.put("personal_destination", destination)
                    bot.agent_name = "Катрин"
                    bot.diary_replay_enabled = mode == "live"
                    bot.diary_recovery = True
                    logging.info("Katrin personal: %s profile, workbook and manifest verified", mode)
                    phase = "polling"
                    bot.run(personal_since=int(since), personal_test_text=test_text)
            except (TelegramAccessRevoked, TelegramPollConflict) as error:
                hold.touch(mode=0o600, exist_ok=True)
                return f"http_{error.status}"
            except ProviderError as error:
                logging.warning("Katrin personal %s: %s", phase, error)
                return f"{phase}_provider_unavailable"
    return "stopped"


def main():
    if os.environ.get("RAILWAY_SERVICE_NAME") != "katrin-bot":
        raise SystemExit("Katrin launcher requires the katrin-bot Railway service")

    if START_MODE == "paused":
        mode = os.environ.get(PERSONAL_MODE, "")
        if mode in {"closed", "live"}:
            logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
            try:
                status = run_personal_route(os.environ, mode)
            except Exception as error:
                status = type(error).__name__
            print(f"Katrin personal: {status}; polling disabled", flush=True)
            Event().wait()
            return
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
