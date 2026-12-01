# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Resolve one revision of the public Rich rules for a journal input."""

import re

from .providers import ProviderError, request

REPO = "https://github.com/markmalina/rich"
REPO_PATH = "markmalina/rich"
SCHEMA = "rich-google-base-v1"
MANIFEST = "Манифест"
LEGACY_MANIFEST = "Правило"
RULE_TAB = f"'{MANIFEST}'!A3:B5"
LOCAL_RULES = f"'{MANIFEST}'!A7:D50"
REVISION_HEADER = "Ревизия правил Rich"
REVISION = re.compile(r"[0-9a-f]{40}")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
TELEGRAM_PROMPT_FILES = ("diary-prompt.md", "telegram-prompt.md")


def rules_url(ref="main"):
    return f"{REPO}/blob/{ref}/tracking/event-rules.md"


def read_manifest_range(sheets, area):
    try:
        return sheets.read(area)
    except ProviderError as error:
        missing_range = (error.provider, error.status) in {
            ("Google Sheets", 400),
            ("Apps Script", "operation rejected (unsupported operation)"),
        }
        if not missing_range:
            raise
        return sheets.read(area.replace(f"'{MANIFEST}'!", f"'{LEGACY_MANIFEST}'!", 1))


class RichRules:
    def __init__(self, session, ref="main"):
        if not REF.fullmatch(ref):
            raise ProviderError("Rich", "invalid rules ref")
        self.session = session
        self.ref = ref
        self.cached = None

    def read(self, sheets):
        if read_manifest_range(sheets, RULE_TAB) != [
            ["Репозиторий", REPO],
            ["Публичные правила", rules_url(self.ref)],
            ["Версия схемы", SCHEMA],
        ]:
            raise ProviderError("Rich", "unsupported rule tab")
        if sheets.read("'Входящие'!I1") != [[REVISION_HEADER]]:
            raise ProviderError("Rich", "missing revision column")
        revision = self.resolve()
        if self.cached is None or self.cached[0] != revision:
            documents = ("event-rules.md", *TELEGRAM_PROMPT_FILES)
            self.cached = revision, "\n\n".join(self.document(revision, name) for name in documents)
        return revision, self.cached[1], read_manifest_range(sheets, LOCAL_RULES)

    def resolve(self):
        url = f"https://api.github.com/repos/{REPO_PATH}/git/ref/heads/{self.ref}"
        response = request(self.session, "Rich", "GET", url, timeout=10, allow_redirects=False)
        if response.status_code != 200:
            raise ProviderError("Rich", "rules ref unavailable")
        try:
            sha = response.json()["object"]["sha"]
        except (ValueError, KeyError, TypeError):
            raise ProviderError("Rich", "invalid rules revision") from None
        if not isinstance(sha, str) or not REVISION.fullmatch(sha):
            raise ProviderError("Rich", "invalid rules revision")
        return sha

    def document(self, revision, name):
        url = f"https://raw.githubusercontent.com/{REPO_PATH}/{revision}/tracking/{name}"
        with request(self.session, "Rich", "GET", url, timeout=10, allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise ProviderError("Rich", "rules document unavailable")
            content = bytearray()
            try:
                for chunk in response.iter_content(8192):
                    content.extend(chunk)
                    if len(content) > 64_000:
                        raise ProviderError("Rich", "rules document too large")
                text = content.decode("utf-8")
            except (UnicodeError, OSError):
                raise ProviderError("Rich", "rules document unreadable") from None
        if not text.strip():
            raise ProviderError("Rich", "rules document empty")
        return text
