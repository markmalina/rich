# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

import argparse
import json
import os
import re
from uuid import uuid4

from tracking.bootstrap import setup_requests, workbook

from .ledger import INBOX_HEADERS
from .providers import ProviderError, SHEETS_URL, Sheets, request

DRIVE_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
OAUTH_SCOPE = "https://www.googleapis.com/auth/drive.file"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"
REGISTRY = "'Пары'!A:C"
REGISTRY_HEADERS = ["БАЗА", "Face", "Лист Face"]
WRITE_REJECTED = {400, 401, 403, 429}
OAUTH_KEYS = ("TRACKER_OAUTH_CLIENT_ID", "TRACKER_OAUTH_CLIENT_SECRET", "TRACKER_OAUTH_REFRESH_TOKEN")
PILOT_REQUIRED = (*OAUTH_KEYS, "TRACKER_PILOT_REGISTRY_ID")
FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
FACE_ROUTE = re.compile(
    r"https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]{1,200})/edit"
    r"(?:\?[^\s#]*)?(?:#gid=[0-9]+)?"
)
FACE_GID = re.compile(r"[?#&]gid=([0-9]{1,10})(?:[&#]|$)")


def runtime_registry_id(env, bot_id):
    target = env["TRACKER_PILOT_REGISTRY_ID"]
    if target == "@katrin-volume":
        from .katrin_preflight import read_registry

        return read_registry(env.get("TRACKER_DATA_DIR"), bot_id, env["TRACKER_PILOT_GOOGLE_EMAIL"])
    return target


def verified_google_accounts(raw):
    accounts = json.loads(raw)
    if not isinstance(accounts, dict):
        raise ValueError("expected Telegram to Google identity mapping")
    result = {}
    addresses = set()
    for user, email in accounts.items():
        if (not re.fullmatch(r"[1-9][0-9]{0,17}", user) or not isinstance(email, str) or
                not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+", email) or len(email) > 254):
            raise ValueError("invalid Google identity mapping")
        address = email.casefold()
        if address in addresses:
            raise ValueError("ambiguous Google identity")
        addresses.add(address)
        result[int(user)] = address
    return result


def oauth_session(client_id, client_secret, refresh_token):
    from google.auth.exceptions import GoogleAuthError
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials

    class PilotOAuthSession(AuthorizedSession):
        def request(self, *args, **kwargs):
            try:
                return super().request(*args, **kwargs)
            except GoogleAuthError:
                raise ProviderError("Google OAuth", "authorization unavailable") from None

    return PilotOAuthSession(Credentials(
        token=None, refresh_token=refresh_token, client_id=client_id, client_secret=client_secret,
        token_uri="https://oauth2.googleapis.com/token", scopes=[OAUTH_SCOPE],
    ))


class PilotProvisioner:
    def __init__(self, session, registry_id, label="RX"):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", registry_id):
            raise ProviderError("RX pilot", "invalid registry ID")
        self.session = session
        self.registry_id = registry_id
        self.label = label
        self.registry = Sheets(registry_id, session=session)

    def google(self, method, url, **kwargs):
        return request(self.session, "Google pilot", method, url, timeout=30, **kwargs).json()

    def base_metadata(self, file_id, *, require_edit=True):
        if not FILE_ID.fullmatch(file_id):
            raise ProviderError("RX pilot", "invalid spreadsheet ID")
        url = f"{DRIVE_URL}/{file_id}"
        metadata = self.google("GET", url, params={
            "fields": "id,mimeType,ownedByMe,owners(emailAddress),trashed,capabilities(canEdit),appProperties",
        })
        if (metadata.get("id") != file_id or metadata.get("mimeType") != SHEET_MIME
                or metadata.get("trashed") is not False
                or (require_edit and metadata.get("capabilities", {}).get("canEdit") is not True)):
            raise ProviderError("RX pilot", "spreadsheet unavailable")
        return url, metadata

    def external_base(self, file_id, email):
        _, metadata = self.base_metadata(file_id)
        owners = metadata.get("owners", [])
        if (len(owners) != 1 or owners[0].get("emailAddress", "").casefold() != email
                or metadata.get("ownedByMe") is not False):
            raise ProviderError("RX pilot", "ownership not verified")
        return Sheets(file_id, session=self.session)

    def share_managed_base(self, state, email):
        self.share_managed_file(state, email, "base", "writer")

    def share_managed_file(self, state, email, kind, role):
        if not state.get("ready") or not state.get(kind) or not state.get("key"):
            raise ProviderError("RX pilot", "managed file not ready")
        url, metadata = self.base_metadata(state[kind])
        if (metadata.get("ownedByMe") is not True
                or metadata.get("appProperties", {}).get("rxPilot") != state["key"] + "-" + kind):
            raise ProviderError("RX pilot", "managed file ownership not verified")
        url += "/permissions"
        sufficient = {"writer"} if role == "writer" else {"reader", "commenter", "writer"}

        def check():
            result = self.google("GET", url, params={
                "fields": "nextPageToken,permissions(id,type,role,emailAddress,deleted)", "pageSize": 100,
            })
            permissions = [item for item in result.get("permissions", []) if not item.get("deleted")]
            others = [item for item in permissions if item.get("role") != "owner"]
            if (result.get("nextPageToken") or sum(item.get("role") == "owner" for item in permissions) != 1
                    or any(item.get("type") != "user" for item in permissions)
                    or len(others) > 1 or any(item.get("emailAddress", "").casefold() != email for item in others)):
                raise ProviderError("RX pilot", "unexpected sharing configuration")
            return others[0] if others else {}

        grant = check()
        if grant.get("role") in sufficient:
            return
        if not grant:
            self.google("POST", url, params={"fields": "id", "sendNotificationEmail": "false"},
                        json={"type": "user", "role": role, "emailAddress": email})
        elif grant.get("role") in {"reader", "commenter"} and FILE_ID.fullmatch(grant.get("id", "")):
            self.google("PATCH", url + "/" + grant["id"], params={"fields": "id"}, json={"role": role})
        else:
            raise ProviderError("RX pilot", "unexpected sharing configuration")
        if check().get("role") not in sufficient:
            raise ProviderError("RX pilot", "Google access not confirmed")

    def personal_faces(self, state, email):
        if not state.get("external"):
            self.share_managed_file(state, email, "face", "reader")
            return [f"https://docs.google.com/spreadsheets/d/{state['face']}/edit"]

        base = self.external_base(state["base"], email)
        routes = base.read("'Faces'!A:B")
        if not routes or routes[0] != ["Face", "Таблица назначения"]:
            raise ProviderError("RX pilot", "unsupported Face routes")
        links = []
        for row in routes[1:]:
            if len(row) < 2 or not isinstance(row[0], str) or not row[0].strip() or not isinstance(row[1], str):
                continue
            target, tab = FACE_ROUTE.fullmatch(row[1]), FACE_GID.search(row[1])
            if not target or not tab or target[1] in {base.spreadsheet_id, self.registry_id}:
                continue
            face_id, gid = target[1], int(tab[1])
            try:
                allowed = self.external_face_access(base.spreadsheet_id, face_id, gid, email)
                if allowed:
                    resource = self.google("GET", f"{SHEETS_URL}/{face_id}", params={
                        "fields": "spreadsheetId,properties(title),sheets(properties(sheetId,title))",
                    })
                    allowed = (resource.get("spreadsheetId") == face_id
                               and resource.get("properties", {}).get("title") == row[0].strip()
                               and [tab.get("properties", {}) for tab in resource.get("sheets", [])]
                               == [{"sheetId": gid, "title": "События"}])
            except ProviderError as error:
                if error.status not in {403, 404}:
                    raise
                allowed = False
            if allowed:
                link = f"https://docs.google.com/spreadsheets/d/{face_id}/edit#gid={gid}"
                if link not in links:
                    links.append(link)
        return links

    def external_face_access(self, base_id, face_id, gid, email):
        url, metadata = self.base_metadata(face_id, require_edit=False)
        owners = metadata.get("owners", [])
        if len(owners) == 1 and owners[0].get("emailAddress", "").casefold() == email:
            return True
        pairs = self.registry.read(REGISTRY)
        if not pairs or pairs[0] != REGISTRY_HEADERS:
            raise ProviderError("RX pilot", "unsupported registry schema")
        matches = [row for row in pairs[1:] if any(value in {base_id, face_id} for value in row[:2])]
        if matches != [[base_id, face_id, gid]]:
            return False
        access = self.google("GET", url + "/permissions", params={
            "fields": "nextPageToken,permissions(type,role,emailAddress,deleted)", "pageSize": 100,
        })
        return not access.get("nextPageToken") and any(
            item.get("type") == "user" and not item.get("deleted")
            and item.get("emailAddress", "").casefold() == email
            and item.get("role") in {"reader", "commenter", "writer"} for item in access.get("permissions", [])
        )

    def verify_registry(self, expected_email):
        account = self.google("GET", DRIVE_ABOUT_URL, params={"fields": "user(emailAddress)"})
        email = account.get("user", {}).get("emailAddress", "")
        if not email or email.casefold() != expected_email.strip().casefold():
            raise ProviderError("RX pilot", "unexpected Google account")
        url = f"{DRIVE_URL}/{self.registry_id}"
        metadata = self.google("GET", url, params={"fields": "id,mimeType,ownedByMe,trashed"})
        if (metadata.get("id") != self.registry_id or metadata.get("mimeType") != SHEET_MIME
                or metadata.get("ownedByMe") is not True or metadata.get("trashed") is not False):
            raise ProviderError("RX pilot", "registry must be owned by the pilot Google account")
        access = self.google("GET", url + "/permissions", params={
            "fields": "nextPageToken,permissions(type,role)", "pageSize": 20,
        })
        if access.get("nextPageToken") or access.get("permissions") != [{"type": "user", "role": "owner"}]:
            raise ProviderError("RX pilot", "registry must be private")
        if self.registry.read("'Пары'!A1:C1") != [REGISTRY_HEADERS]:
            raise ProviderError("RX pilot", "unsupported registry schema")

    def provision(self, state, save):
        if state is None:
            state = {"key": uuid4().hex, "label": self.label}
            save(state)
        if not state.get("ready"):
            registry = self.registry.read(REGISTRY)
            if not registry or registry[0] != REGISTRY_HEADERS:
                raise ProviderError("RX pilot", "unsupported registry schema")
            label = state.get("label", "RX")
            face_id = self.file(state, save, "face")
            face_gid = self.setup(face_id, f"Face · {label}", face=True)
            base_id = self.file(state, save, "base")
            self.setup(base_id, f"БАЗА · {label}")
            base = Sheets(base_id, session=self.session)
            route = [f"Face · {label}", f"https://docs.google.com/spreadsheets/d/{face_id}/edit#gid={face_gid}",
                     True, True, True, True, True, True]
            if base.read("'Faces'!A2:H2") != [route]:
                base.update("'Faces'!A2:H2", [route])
                if base.read("'Faces'!A2:H2") != [route]:
                    raise ProviderError("RX pilot", "Face route not confirmed")
            self.register([base_id, face_id, face_gid], state, save)
            state.pop("registry_appending", None)
            state["ready"] = True
            save(state)
        return Sheets(state["base"], session=self.session)

    def file(self, state, save, role):
        if state.get(role):
            return state[role]
        tag = state["key"] + "-" + role
        found = self.google("GET", DRIVE_URL, params={
            "q": f"trashed = false and mimeType = '{SHEET_MIME}' and "
                 f"appProperties has {{ key='rxPilot' and value='{tag}' }}",
            "fields": "nextPageToken,files(id)", "pageSize": 2,
        })
        files = found.get("files", [])
        if len(files) > 1 or found.get("nextPageToken"):
            raise ProviderError("RX pilot", "duplicate tagged file")
        if files:
            file_id = files[0]["id"]
        else:
            intent = role + "_creating"
            if state.get(intent):
                raise ProviderError("RX pilot", "previous file creation not confirmed")
            state[intent] = True
            save(state)
            try:
                result = self.google("POST", DRIVE_URL, params={"fields": "id"}, json={
                    "name": ("Face" if role == "face" else "БАЗА") + " · " + state.get("label", "RX"),
                    "mimeType": SHEET_MIME, "appProperties": {"rxPilot": tag},
                })
            except ProviderError as error:
                if error.status in WRITE_REJECTED:
                    state.pop(intent)
                    save(state)
                raise
            file_id = result.get("id")
        if not isinstance(file_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
            raise ProviderError("RX pilot", "unconfirmed file ID")
        state[role] = file_id
        state.pop(role + "_creating", None)
        save(state)
        return file_id

    def setup(self, file_id, title, face=False):
        url = f"{SHEETS_URL}/{file_id}"
        resource = workbook(title, face=face)
        expected = [tab["properties"]["title"] for tab in resource["sheets"]]
        actual = self.google("GET", url, params={"fields": "sheets(properties(sheetId,title))"})
        tabs = [sheet["properties"] for sheet in actual["sheets"]]
        default = tabs[0]["sheetId"]
        if [tab["title"] for tab in tabs] != expected:
            if len(tabs) != 1 or tabs[0]["title"] in expected:
                raise ProviderError("RX pilot", "unexpected workbook structure")
            tab_name = tabs[0]["title"].replace("'", "''")
            if Sheets(file_id, session=self.session).read(f"'{tab_name}'!A:Z"):
                raise ProviderError("RX pilot", "initial worksheet is not empty")
            batch = setup_requests(workbook(title, face=face, default_sheet_id=default),
                                   existing_default=True, face=face)
            self.google("POST", url + ":batchUpdate", json=batch)
        sheets = Sheets(file_id, session=self.session)
        header = [cell["userEnteredValue"]["stringValue"]
                  for cell in resource["sheets"][0]["data"][0]["rowData"][0]["values"]]
        if not face:
            header = INBOX_HEADERS
        first = "'События'!A1:J1" if face else "'Входящие'!A1:H1"
        if sheets.read(first) != [header] or (not face and
                sheets.read("'События'!I1") != [["ID входящего"]]):
            raise ProviderError("RX pilot", "workbook headers not confirmed")
        return default

    def register(self, pair, state, save):
        rows = self.registry.read(REGISTRY)
        if not rows or rows[0] != REGISTRY_HEADERS:
            raise ProviderError("RX pilot", "unsupported registry schema")
        matches = [row for row in rows[1:] if any(cell in pair[:2] for cell in row[:2])]
        if matches and matches != [pair]:
            raise ProviderError("RX pilot", "registry pair conflict")
        if matches:
            return
        if state.get("registry_appending"):
            raise ProviderError("RX pilot", "previous registry append not confirmed")
        state["registry_appending"] = True
        save(state)
        try:
            self.registry.append(REGISTRY, [pair])
        except ProviderError as error:
            if error.status in WRITE_REJECTED:
                state.pop("registry_appending")
                save(state)
            raise
        if self.registry.read(REGISTRY).count(pair) != 1:
            raise ProviderError("RX pilot", "registry write not confirmed")


def init_registry(session, registry_id):
    if registry_id is None:
        response = request(session, "Google Drive", "POST", DRIVE_URL, timeout=30, params={"fields": "id"},
                           json={"name": "Реестр Face · RX", "mimeType": SHEET_MIME})
        registry_id = response.json()["id"]
        print(registry_id, flush=True)
    pilot = PilotProvisioner(session, registry_id)
    url = f"{SHEETS_URL}/{registry_id}"
    resource = pilot.google("GET", url, params={"fields": "sheets(properties(sheetId,title))"})
    tabs = [item["properties"] for item in resource["sheets"]]
    if len(tabs) != 1:
        raise ProviderError("RX pilot", "registry must have one worksheet")
    tab = tabs[0]
    if tab["title"] != "Пары":
        name = tab["title"].replace("'", "''")
        if pilot.registry.read(f"'{name}'!A:Z"):
            raise ProviderError("RX pilot", "initial registry worksheet is not empty")
        pilot.google("POST", url + ":batchUpdate", json={"requests": [{"updateSheetProperties": {
            "properties": {"sheetId": tab["sheetId"], "title": "Пары"}, "fields": "title",
        }}]})
    rows = pilot.registry.read(REGISTRY)
    if not rows:
        pilot.registry.update("'Пары'!A1:C1", [REGISTRY_HEADERS])
    elif rows[0] != REGISTRY_HEADERS:
        raise ProviderError("RX pilot", "unsupported registry schema")
    if pilot.registry.read("'Пары'!A1:C1") != [REGISTRY_HEADERS]:
        raise ProviderError("RX pilot", "registry headers not confirmed")


def main():
    parser = argparse.ArgumentParser(description="Set up the private Face registry with RX OAuth.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--create-registry", action="store_true")
    action.add_argument("--resume-registry", metavar="FILE_ID")
    args = parser.parse_args()
    missing = [name for name in OAUTH_KEYS if not os.environ.get(name)]
    if missing:
        parser.error("Missing environment variables: " + ", ".join(missing))
    init_registry(oauth_session(*(os.environ[name] for name in OAUTH_KEYS)), args.resume_registry)


if __name__ == "__main__":
    main()
