#!/usr/bin/env python3
"""Redact local and personal data from evidence, and catch anything that slips into a draft.

Two layers, both deterministic:

* ``Redactor`` rewrites evidence before any model sees it, replacing home
  directories, usernames, hosts, emails, tokens, IPs, private repositories,
  absolute paths, hashes and identifiers with placeholders. Every original
  value it removes is recorded.
* ``find_leaks`` scans a draft issue for those recorded values and for the
  same generic patterns, and reports what kind of data leaked, never the
  value itself, so the report is safe to hand back to the model.
"""

from __future__ import annotations

import re
from typing import Iterable

SECRET_PATTERNS = (
    r"\bgh[pousr]_[A-Za-z0-9]{20,}\b",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b",
    r"\bsk-[A-Za-z0-9_-]{20,}\b",
    r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",
    r"(?i:\bbearer\s+[A-Za-z0-9._~+/=-]{12,})",
    r"(?i:\b(?:token|secret|password|passwd|api[_-]?key|access[_-]?key)\s*[=:]\s*['\"]?[^\s'\"]{6,})",
)
SECRET_RE = re.compile("|".join(f"(?:{p})" for p in SECRET_PATTERNS))
URL_RE = re.compile(r"\bhttps?://[^\s<>'\"`)\]}]+")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
REPO_REF_RE = re.compile(r"\b([A-Za-z0-9][\w.-]*)/([\w.-]+)#(\d+)\b")
PATH_RE = re.compile(r"(?<![\w.~<>/\\-])(?:~|[A-Za-z]:)?(?:[/\\][\w.@+%=-]+){2,}[/\\]?")
IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
HEX_RE = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b", re.IGNORECASE)
ISSUE_NUMBER_RE = re.compile(r"(?<![\w&/])#(\d+)\b")
LOCAL_IPS = {"127.0.0.1", "0.0.0.0"}

# Absolute paths that are always personal, whatever the recorded values say.
PERSONAL_PATH_RE = re.compile(
    r"(?:/Users/[^/\s]+|/home/[^/\s]+|[A-Za-z]:\\Users\\[^\\\s]+|/var/folders/|/private/var/)",
)

CATEGORY = {
    "<HOME>": "home directory",
    "<USER>": "local username",
    "<HOST>": "machine name",
    "<GH_USER>": "GitHub login",
    "<NAME>": "personal name",
    "<EMAIL>": "email address",
    "<TMPDIR>": "temporary directory",
    "<SECRET>": "token or secret",
    "<URL>": "private URL",
    "<REPO>": "private repository reference",
    "<PATH>": "local file path",
    "<IP>": "IP address",
    "<UUID>": "identifier",
    "<HEX>": "hash or identifier",
    "<INPUT>": "workflow input value",
    "<WORKFLOW>": "private workflow name",
    "<STEP>": "private step name",
}


def _word(value: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])", re.IGNORECASE)


def _repo_word(repo: str) -> re.Pattern:
    return re.compile(r"(?<![\w.-])" + re.escape(repo) + r"(?![\w.-])", re.IGNORECASE)


def _repo_slug(url_or_slug: str) -> str:
    match = re.search(r"github\.com[/:]([\w.-]+)/([\w.-]+)", url_or_slug)
    if match:
        return f"{match.group(1)}/{match.group(2).removesuffix('.git')}".lower()
    return ""


class Redactor:
    """Rewrite text so only generic, public detail remains.

    ``literals`` maps exact personal values (home directory, username, host,
    logins, emails...) to the placeholder that replaces them. ``engine_dir``
    is the installed Conductor package, whose paths are public and kept as
    ``conductor/...``. ``public_dirs`` are the registry's public workflow
    directories (``workflows/ship``), kept relative wherever they are checked
    out or cached. ``allowed_repos`` are public repositories that may be
    named, such as the two the monitor files issues in.
    """

    def __init__(self, literals: dict[str, str], *, allowed_repos: Iterable[str] = (),
                 engine_dir: str = "", public_dirs: Iterable[str] = ()) -> None:
        self.literals = sorted(
            ((value, placeholder) for value, placeholder in literals.items() if value and len(value) >= 3),
            key=lambda item: -len(item[0]),
        )
        self._literal_patterns = [(_word(value), value, placeholder) for value, placeholder in self.literals]
        self.allowed = {repo.lower() for repo in allowed_repos if repo}
        self.engine_dir = engine_dir.replace("\\", "/").rstrip("/")
        self.public_dirs = [d.replace("\\", "/").strip("/") + "/" for d in public_dirs if d]
        self.removed: dict[str, str] = {}

    def _record(self, raw: str, placeholder: str) -> str:
        if raw and len(raw) >= 4:
            self.removed[raw] = CATEGORY.get(placeholder, "personal data")
        return placeholder

    def _allowed_text(self, raw: str) -> bool:
        slug = _repo_slug(raw)
        return bool(slug) and slug in self.allowed

    def text(self, value: object) -> str:
        if value is None:
            return ""
        text = value if isinstance(value, str) else str(value)
        if not text:
            return text
        protected: list[str] = []

        def protect(kept: str) -> str:
            protected.append(kept)
            return f"\x00{len(protected) - 1}\x00"

        text = SECRET_RE.sub(lambda m: self._record(m.group(0), "<SECRET>"), text)
        text = URL_RE.sub(self._url(protect), text)
        text = EMAIL_RE.sub(lambda m: self._record(m.group(0), "<EMAIL>"), text)
        text = REPO_REF_RE.sub(self._repo_ref(protect), text)
        for repo in self.allowed:
            text = _repo_word(repo).sub(lambda m: protect(m.group(0)), text)
        text = PATH_RE.sub(self._path(protect), text)
        for pattern, raw, placeholder in self._literal_patterns:
            if pattern.search(text):
                self._record(raw, placeholder)
                text = pattern.sub(placeholder, text)
        text = IP_RE.sub(lambda m: m.group(0) if m.group(0) in LOCAL_IPS else self._record(m.group(0), "<IP>"), text)
        text = UUID_RE.sub(lambda m: self._record(m.group(0), "<UUID>"), text)
        text = HEX_RE.sub(lambda m: self._record(m.group(0), "<HEX>"), text)
        text = ISSUE_NUMBER_RE.sub("#<N>", text)
        return re.sub(r"\x00(\d+)\x00", lambda m: protected[int(m.group(1))], text)

    def _url(self, protect):
        def replace(match: re.Match) -> str:
            raw = match.group(0)
            if self._allowed_text(raw):
                return protect(raw)
            host = re.match(r"https?://([^/:]+)", raw)
            if host and host.group(1) in ("127.0.0.1", "localhost"):
                return protect(re.sub(r"(https?://[^/]+).*", r"\1/<…>", raw))
            return self._record(raw, "<URL>")
        return replace

    def _repo_ref(self, protect):
        def replace(match: re.Match) -> str:
            slug = f"{match.group(1)}/{match.group(2)}".lower()
            if slug in self.allowed:
                return protect(match.group(0))
            self._record(f"{match.group(1)}/{match.group(2)}", "<REPO>")
            return "<REPO>#<N>"
        return replace

    def _path(self, protect):
        def replace(match: re.Match) -> str:
            raw = match.group(0)
            norm = raw.replace("\\", "/")
            if self.engine_dir and norm.startswith(self.engine_dir + "/"):
                return protect("conductor/" + norm[len(self.engine_dir) + 1:])
            marker = norm.find("site-packages/")
            if marker >= 0:
                self._record(raw[:marker], "<PATH>")
                return protect("<site-packages>/" + norm[marker + len("site-packages/"):])
            for public in self.public_dirs:
                marker = norm.find("/" + public)
                if marker >= 0:
                    self._record(raw[:marker], "<PATH>")
                    return protect(norm[marker + 1:])
            return self._record(raw, "<PATH>")
        return replace


def find_leaks(text: str, removed: dict[str, str], *, allowed_repos: Iterable[str] = ()) -> list[str]:
    """Kinds of personal data present in ``text``. Values are never echoed back."""
    if not text:
        return []
    allowed = {repo.lower() for repo in allowed_repos if repo}
    scrubbed = text
    for repo in allowed:
        scrubbed = re.sub(r"https?://github\.com/" + re.escape(repo) + r"(?![\w.-])[^\s)>\]]*", " ", scrubbed,
                          flags=re.IGNORECASE)
        scrubbed = _repo_word(repo).sub(" ", scrubbed)
    kinds: set[str] = set()
    for raw, category in removed.items():
        if len(raw) >= 4 and _word(raw).search(scrubbed):
            kinds.add(category)
    if SECRET_RE.search(scrubbed):
        kinds.add("token or secret")
    if EMAIL_RE.search(scrubbed):
        kinds.add("email address")
    if PERSONAL_PATH_RE.search(scrubbed):
        kinds.add("home or temporary directory path")
    for match in URL_RE.finditer(scrubbed):
        if "github.com" in match.group(0) and _repo_slug(match.group(0)) not in allowed:
            kinds.add("private repository reference")
    for match in REPO_REF_RE.finditer(scrubbed):
        if f"{match.group(1)}/{match.group(2)}".lower() not in allowed:
            kinds.add("private repository reference")
    if any(ip not in LOCAL_IPS for ip in IP_RE.findall(scrubbed)):
        kinds.add("IP address")
    return sorted(kinds)
