# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import base64
from contextlib import contextmanager
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
import re
from threading import Event, Thread, local
from time import monotonic
from urllib.parse import quote, urlsplit

SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets"
OPENAI_URL = "https://api.openai.com/v1"
MAX_MEDIA = 18 * 1024 * 1024
TYPING_INTERVAL = 3.5


class ProviderError(RuntimeError):
    def __init__(self, provider, status, *, transport=None):
        super().__init__(f"{provider}: {status}")
        self.provider = provider
        self.status = status
        self.transport = transport


class BridgeError(ProviderError):
    def __init__(self, operation, phase, error):
        super().__init__("Apps Script", error.status, transport=error.transport)
        self.operation = operation
        self.phase = phase

    def __str__(self):
        cause = self.transport or self.status
        return f"Apps Script: {self.operation}/{self.phase}: {cause}"


class TelegramAccessRevoked(ProviderError):
    def __init__(self):
        super().__init__("Telegram", 401)


class TelegramPollConflict(ProviderError):
    def __init__(self):
        super().__init__("Telegram", 409)


class TelegramFloodWait(ProviderError):
    def __init__(self, retry_after):
        super().__init__("Telegram", 429)
        self.retry_after = retry_after


class RecipientUnavailable(ProviderError):
    def __init__(self, chat_id):
        super().__init__("Telegram", 403)
        self.chat_id = chat_id


def request(session, provider, method, url, *, inspect_forbidden=False, inspect_rate_limit=False,
            inspect_bad_request=False, **kwargs):
    import requests

    try:
        response = session.request(method, url, **kwargs)
    except requests.RequestException as error:
        # Exception messages may contain a token, a deployment URL or a redirect key.
        raise ProviderError(provider, "connection", transport=type(error).__name__) from None
    if not response.ok and not (
        inspect_forbidden and response.status_code == 403
    ) and not (inspect_rate_limit and response.status_code == 429) and not (inspect_bad_request and response.status_code == 400):
        raise ProviderError(provider, response.status_code)
    return response


class Telegram:
    def __init__(self, session, token, *, state_dir=None):
        self.session = session
        self.base = "https://api.telegram.org"
        self.token = token
        self._revoked = False
        self._poll_conflict = False
        self._revoked_marker = None
        self._typing = local()
        self._typing_resume_at = 0.0
        if state_dir is not None:
            fingerprint = sha256(token.encode()).hexdigest()
            self._revoked_marker = Path(state_dir) / ".telegram-auth" / fingerprint

    def _reject_access(self):
        self._revoked = True
        if self._revoked_marker is not None:
            try:
                self._revoked_marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._revoked_marker.touch(mode=0o600, exist_ok=True)
            except OSError:
                logging.error("Telegram: unable to persist the access hold")
        raise TelegramAccessRevoked() from None

    def _request(self, provider, method, url, *, session=None, **kwargs):
        if self._revoked or (self._revoked_marker is not None and self._revoked_marker.exists()):
            raise TelegramAccessRevoked()
        if self._poll_conflict:
            raise TelegramPollConflict()
        try:
            return request(self.session if session is None else session, provider, method, url, **kwargs)
        except ProviderError as error:
            if error.status == 401:
                self._reject_access()
            raise

    @contextmanager
    def before_reply(self, chat_id, callback, thread_id=None):
        previous = getattr(self._typing, "reply", None)
        self._typing.reply = (chat_id, callback, thread_id)
        try:
            yield
        finally:
            self._typing.reply = previous

    def api(self, method, body, *, session=None, timeout=None, progress_message=False, **kwargs):
        chat = body.get("chat_id")
        if method.startswith("send") and method != "sendChatAction" and not progress_message:
            active = getattr(self._typing, "current", None)
            if active and active[0] == chat:
                active[1]()
            reply = getattr(self._typing, "reply", None)
            if reply and reply[0] == chat:
                reply[1]()
                if reply[2] is not None and "message_thread_id" not in body:
                    body = {**body, "message_thread_id": reply[2]}
        options = {"data": body, **kwargs} if "files" in kwargs else {"json": body}
        if timeout is None:
            timeout = 1.5 if method == "sendChatAction" else 45
        delivery = method in {"sendMessage", "sendRichMessage", "sendVoice", "sendDocument"} and type(chat) is int and chat > 0
        progress_edit = progress_message and method == "editMessageText"
        try:
            response = self._request("Telegram", "POST", f"{self.base}/bot{self.token}/{method}",
                                     session=session, timeout=timeout,
                                     inspect_forbidden=delivery, inspect_rate_limit=True,
                                     inspect_bad_request=progress_edit, **options)
        except ProviderError as error:
            if (method == "getUpdates" or progress_message) and error.status == 409:
                self._poll_conflict = True
                raise TelegramPollConflict() from None
            raise
        try:
            result = response.json()
        except ValueError:
            raise ProviderError("Telegram", response.status_code) from None
        if not isinstance(result, dict):
            raise ProviderError("Telegram", response.status_code)
        if not response.ok or not result.get("ok"):
            status = response.status_code if not response.ok else result.get("error_code", "request rejected")
            description = result.get("description")
            if (progress_edit and status == 400 and isinstance(description, str)
                    and description.partition(": specified new message content")[0] == "Bad Request: message is not modified"):
                return True
            if status == 401:
                self._reject_access()
            if (method == "getUpdates" or progress_message) and status == 409:
                self._poll_conflict = True
                raise TelegramPollConflict()
            if status == 429:
                retry = result.get("parameters", {}).get("retry_after")
                if type(retry) is int and retry > 0:
                    raise TelegramFloodWait(retry)
            if (delivery and status == 403 and result.get("error_code") == 403 and
                    result.get("description") in ("Forbidden: bot was blocked by the user", "Forbidden: user is deactivated")):
                raise RecipientUnavailable(chat)
            raise ProviderError("Telegram", status)
        if "result" not in result:
            raise ProviderError("Telegram", "missing result")
        return result["result"]

    @contextmanager
    def typing(self, chat_id, thread_id=None):
        import requests

        body = {"chat_id": chat_id, "action": "typing"}
        if thread_id is not None:
            body["message_thread_id"] = thread_id
        stopped = Event()
        with requests.Session() as session:
            session.max_redirects = 0
            retrying = False

            def pulse():
                nonlocal retrying
                started = monotonic()
                try:
                    if self.api("sendChatAction", body, session=session) is not True:
                        raise ProviderError("Telegram", "unconfirmed typing status")
                except TelegramAccessRevoked:
                    raise
                except ProviderError as error:
                    delay = TYPING_INTERVAL
                    if isinstance(error, TelegramFloodWait):
                        delay = max(delay, error.retry_after)
                        self._typing_resume_at = monotonic() + delay
                    transient = error.status in {"connection", 408, 429} or (
                        type(error.status) is int and 500 <= error.status < 600)
                    logging.warning("Telegram typing: %s", error.status)
                    if retrying or not transient:
                        return None
                    retrying = True
                    return delay
                retrying = False
                return max(0, TYPING_INTERVAL - (monotonic() - started))

            def renew(delay):
                try:
                    while delay is not None and not stopped.wait(delay):
                        delay = pulse()
                except TelegramAccessRevoked:
                    self._revoked = True

            cooldown = self._typing_resume_at - monotonic()
            delay = cooldown if cooldown > 0 else pulse()
            if delay is None:
                yield
                return
            heartbeat = Thread(target=renew, args=(delay,), name="telegram-typing", daemon=True)
            heartbeat.start()

            def stop():
                stopped.set()
                heartbeat.join()

            previous = getattr(self._typing, "current", None)
            self._typing.current = (chat_id, stop)
            try:
                yield
            finally:
                stop()
                self._typing.current = previous
                if self._revoked:
                    raise TelegramAccessRevoked()

    def message(self, chat_id, text, *, reply_to_message_id=None):
        body = {"chat_id": chat_id, "text": text[:3900]}
        if reply_to_message_id is not None:
            body["reply_parameters"] = {"message_id": reply_to_message_id}
        return self.api("sendMessage", body)

    def media(self, file_id, known_size):
        if known_size and known_size > MAX_MEDIA:
            raise ProviderError("Telegram media", "size")
        result = self.api("getFile", {"file_id": file_id})
        path = result.get("file_path") if isinstance(result, dict) else None
        if not isinstance(path, str) or not path:
            raise ProviderError("Telegram media", "file unavailable")
        try:
            with self._request("Telegram media", "GET", f"{self.base}/file/bot{self.token}/{path}",
                               timeout=45, stream=True) as response:
                data = bytearray()
                for chunk in response.iter_content(65536):
                    data.extend(chunk)
                    if len(data) > MAX_MEDIA:
                        raise ProviderError("Telegram media", "size")
        except OSError:
            raise ProviderError("Telegram media", "connection") from None
        return bytes(data)


class Sheets:
    def __init__(self, spreadsheet_id, credentials_info=None, *, session=None):
        if session is None:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2.service_account import Credentials

            credentials = Credentials.from_service_account_info(
                credentials_info, scopes=["https://www.googleapis.com/auth/spreadsheets"],
            )
            session = AuthorizedSession(credentials)
        self.session = session
        self.spreadsheet_id = spreadsheet_id
        self.url = f"{SHEETS_URL}/{quote(spreadsheet_id, safe='')}/values"

    def read(self, area):
        url = f"{self.url}/{quote(area, safe='')}"
        return request(self.session, "Google Sheets", "GET", url,
                       params={"valueRenderOption": "UNFORMATTED_VALUE"}, timeout=30).json().get("values", [])

    def owner_diary_rows(self, source):
        if source == "manifest":
            url = self.url.removesuffix("/values")
            metadata = request(self.session, "Google Sheets", "GET", url,
                               params={"fields": "sheets(properties(title))"}, timeout=30).json()
            titles = {sheet["properties"]["title"] for sheet in metadata["sheets"]}
            for title in ("Манифест", "Правило"):
                if title in titles:
                    return title, self.read(f"'{title}'!A1:D")
            raise ProviderError("Google Sheets", "manifest sheet missing")
        if source == "actions":
            return "Действия", self.read("'Действия'!A2:I")
        columns = {"inbox": ("A2:D", "F2:F"), "time_basis": ("A2:A", "G2:H")}[source]
        ranges = [f"'Входящие'!{col}" for col in columns]
        data = request(self.session, "Google Sheets", "GET", self.url + ":batchGet",
                       params={"ranges": ranges, "valueRenderOption": "UNFORMATTED_VALUE"},
                       timeout=30).json().get("valueRanges", [])
        if len(data) != 2 or any(not isinstance(part, dict) for part in data):
            raise ProviderError("Google Sheets", "incomplete diary response")
        left, right = (part.get("values", []) for part in data)
        width = 4 if source == "inbox" else 1
        rows = []
        for i in range(max(len(left), len(right))):
            first = left[i] if i < len(left) else []
            second = right[i] if i < len(right) else []
            rows.append(first + [""] * (width - len(first)) + second)
        return "Входящие", rows

    def append(self, area, rows):
        url = f"{self.url}/{quote(area, safe='')}:append"
        response = request(self.session, "Google Sheets", "POST", url,
                           params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                           json={"values": rows}, timeout=30)
        try:
            return response.json()["updates"]["updatedRows"]
        except (ValueError, KeyError, TypeError):
            raise ProviderError("Google Sheets", "unconfirmed append response") from None

    def update(self, area, values):
        url = f"{self.url}/{quote(area, safe='')}"
        request(self.session, "Google Sheets", "PUT", url, params={"valueInputOption": "RAW"},
                json={"values": values}, timeout=30)


class ScriptSheets:
    """The same Sheets operations, through a spreadsheet-scoped Apps Script deployment."""

    def __init__(self, session, url, token, spreadsheet_id):
        if not re.fullmatch(r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]+/exec", url):
            raise ProviderError("Apps Script", "invalid deployment URL")
        if not re.fullmatch(r"[a-f0-9]{64}", token):
            raise ProviderError("Apps Script", "invalid bridge token")
        self.session = session
        self.url = url
        self.token = token
        self.spreadsheet_id = spreadsheet_id
        self.on_success = None

    def exchange(self, operation, phase, method, url, **kwargs):
        try:
            return request(self.session, "Apps Script", method, url, timeout=30, allow_redirects=False, **kwargs)
        except ProviderError as error:
            raise BridgeError(operation, phase, error) from None

    @staticmethod
    def rejected(operation, phase, status):
        return BridgeError(operation, phase, ProviderError("Apps Script", status))

    def call(self, operation, area, rows=None):
        response = self.exchange(
            operation, "request", "POST", self.url,
            json={"operation": operation, "range": area, "rows": rows, "token": self.token,
                  "spreadsheet_id": self.spreadsheet_id},
        )
        if response.status_code in {302, 303}:
            location = response.headers.get("Location", "")
            target = urlsplit(location)
            if (target.scheme != "https" or target.netloc != "script.googleusercontent.com"
                    or target.path != "/macros/echo"):
                raise self.rejected(operation, "redirect", "unexpected redirect")
            response = self.exchange(operation, "redirect", "GET", location)
        if response.status_code != 200:
            raise self.rejected(operation, "response", response.status_code)
        try:
            result = response.json()
        except ValueError:
            raise self.rejected(operation, "response", "invalid response") from None
        if not isinstance(result, dict) or "error" in result:
            codes = {"denied": "access denied", "request failed": "execution failed",
                     "unsupported operation": "unsupported operation", "bad request": "bad request", "conflict": "diary conflict"}
            code = result.get("error") if isinstance(result, dict) else None
            status = codes.get(code, "unspecified") if isinstance(code, str) else "unspecified"
            raise self.rejected(operation, "response", f"operation rejected ({status})")
        if self.on_success is not None:
            self.on_success()
        return result

    def read(self, area):
        values = self.call("read", area).get("values")
        if not isinstance(values, list) or any(not isinstance(row, list) for row in values):
            raise ProviderError("Apps Script", "invalid values")
        return values

    def owner_diary_rows(self, source):
        if source not in {"manifest", "actions", "inbox", "time_basis"}:
            raise ValueError("unknown diary source")
        result = self.call("owner_diary_read", source)
        values, title = result.get("values"), result.get("sheet")
        allowed = {"manifest": {"Манифест", "Правило"}, "actions": {"Действия"},
                   "inbox": {"Входящие"}, "time_basis": {"Входящие"}}[source]
        if title not in allowed or not isinstance(values, list) or any(not isinstance(row, list) for row in values):
            raise ProviderError("Apps Script", "invalid diary response")
        return title, values

    def capture_inbox(self, row):
        index = self.call("capture_inbox", "'Входящие'!A:H", [row]).get("row")
        if type(index) is not int or index < 2:
            raise ProviderError("Apps Script", "inbox row not confirmed")
        return index

    def append(self, area, rows):
        count = self.call("append", area, rows).get("updated_rows")
        if type(count) is not int or count != len(rows):
            raise ProviderError("Apps Script", "unexpected number of rows")
        return count

    def update(self, area, values):
        result = self.call("update", area, values)
        if result.get("updated_rows") != len(values):
            raise ProviderError("Apps Script", "update not confirmed")


    def replace_diary_events(self, origin, before, after, fallback):
        before = [[row[i] if i < len(row) else "" for i in range(15)] for row in before]
        result = self.call("replace_diary_events", "'События'!A:O",
                           {"origin": origin, "before": before, "after": after, "fallback": fallback})
        if result.get("updated_rows") != len(after):
            raise ProviderError("Apps Script", "diary replacement not confirmed")

    def append_manifest_rule(self, title, rule, operation_id):
        result = self.call("append_manifest_rule", "'Манифест'!A7:D50", [[title, rule, operation_id]])
        row = result.get("row")
        if type(row) is not int or not 7 <= row <= 50:
            raise ProviderError("Apps Script", "manifest rule row not confirmed")
        return row

    def revise_diary_event(self, before, after, *, message_time):
        result = self.call("revise_diary_event", "'События'!A:O",
                           {"rows": [*before, *after], "messageTime": message_time})
        if result.get("updated_rows") != len(after):
            raise ProviderError("Apps Script", "diary revision not confirmed")


class Model:
    def __init__(self, session, key, model, transcribe_model, transcribe_language=None):
        self.session = session
        self.headers = {"Authorization": f"Bearer {key}"}
        self.model = model
        self.transcribe_model = transcribe_model
        if transcribe_language is not None and not re.fullmatch(r"[a-z]{2}", transcribe_language):
            raise ProviderError("OpenAI transcription", "invalid language code")
        self.transcribe_language = transcribe_language

    def transcribe(self, name, data, mime):
        form = {"model": self.transcribe_model}
        if self.transcribe_language:
            field = "languages[]" if self.transcribe_model == "gpt-transcribe" else "language"
            form[field] = self.transcribe_language
        result = request(
            self.session, "OpenAI transcription", "POST", f"{OPENAI_URL}/audio/transcriptions",
            headers=self.headers, data=form,
            files={"file": (name, data, mime)}, timeout=100,
        )
        try:
            text = result.json()["text"]
        except (ValueError, KeyError, TypeError):
            raise ProviderError("OpenAI transcription", "invalid response") from None
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("OpenAI transcription", "invalid response")
        return text

    def plan(self, instructions, payload, schema, image=None):
        content = [{"type": "input_text", "text": json.dumps(payload, ensure_ascii=False)}]
        if image:
            data, mime = image
            url = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
            content.append({"type": "input_image", "image_url": url, "detail": "high"})
        result = request(
            self.session, "OpenAI", "POST", f"{OPENAI_URL}/responses", timeout=100,
            headers=self.headers, json={
                "model": self.model, "store": False, "instructions": instructions,
                "input": [{"role": "user", "content": content}],
                "text": {"format": {"type": "json_schema", "name": "tracker_plan", "schema": schema, "strict": True}},
            },
        )
        try:
            response = result.json()
        except ValueError:
            raise ProviderError("OpenAI", "invalid response") from None
        if not isinstance(response, dict):
            raise ProviderError("OpenAI", "invalid response")
        if response.get("status") == "completed":
            try:
                for output in response.get("output", []):
                    for part in output.get("content", []):
                        if part.get("type") != "output_text":
                            continue
                        plan = json.loads(part["text"])
                        if not schema_matches(plan, schema):
                            raise ValueError("plan schema")
                        return plan
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                raise ProviderError("OpenAI", "invalid response") from None
        raise ProviderError("OpenAI", "no plan")


def schema_matches(value, schema):
    # This handles the subset used by PLAN_SCHEMA before the plan touches Sheets.
    expected = schema["type"]
    kinds = expected if isinstance(expected, list) else [expected]
    if value is None:
        return "null" in kinds
    if "enum" in schema and value not in schema["enum"]:
        return False
    if "object" in kinds and isinstance(value, dict):
        properties = schema["properties"]
        return set(value) == set(properties) and all(schema_matches(value[key], spec) for key, spec in properties.items())
    if "array" in kinds and isinstance(value, list):
        return all(schema_matches(entry, schema["items"]) for entry in value)
    if "number" in kinds and type(value) in {int, float}:
        return type(value) is int or math.isfinite(value)
    return ("string" in kinds and isinstance(value, str)) or ("boolean" in kinds and type(value) is bool)
