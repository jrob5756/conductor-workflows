#!/usr/bin/env python3
"""Format an approval without posting it or calling a model."""

import json
import re
import sys
from zlib import crc32

from pr_kind import CONFIDENT


THANKS = {
    "bug_fix": ("tracking this down", "the fix", "taking care of this bug"),
    "feature": ("adding this", "the new feature", "building this out"),
    "docs_only": ("improving the docs", "the documentation update", "updating the docs"),
    "tests_only": ("the test updates", "working on the tests", "improving the tests"),
    "refactor": ("cleaning this up", "the refactor", "tidying this up"),
    "dependency_bump": ("the dependency update", "keeping dependencies current", "updating the dependencies"),
    "ci_or_build": ("the tooling update", "working on the tooling", "keeping the tooling up to date"),
    "followup": ("the updates", "following up", "taking another look"),
    "general": ("the contribution", "working on this", "putting this together"),
}
PREFIXES = {
    "fix": "bug_fix", "feat": "feature", "docs": "docs_only", "test": "tests_only",
    "refactor": "refactor", "deps": "dependency_bump", "ci": "ci_or_build", "build": "ci_or_build",
}
CONVENTIONAL = re.compile(r"([a-z]+)(?:\(([\w.-]+)\))?!?: (.+)", re.ASCII)


def specific_thanks(kind: str, subject: str) -> str:
    # Only reuse recognized phrases, never arbitrary text from the author's title.
    if kind == "feature":
        match = re.fullmatch(r"add ((?:JSON|CSV|YAML|XML|Markdown) (?:export|import|output|support))", subject)
        if match:
            return f"adding {match[1]}"
    if kind == "bug_fix":
        match = re.fullmatch(r"handle (expired sessions|timeouts|empty inputs|missing files|invalid arguments)", subject)
        if match:
            return f"handling {match[1]}"
        match = re.fullmatch(r"fix (timeout|error|retry|session|signal) handling", subject)
        if match:
            return f"fixing the {match[1]} handling"
    if kind == "docs_only":
        match = re.fullmatch(r"update (installation instructions|setup guide|README|API docs|configuration guide)", subject)
        if match:
            return f"updating the {match[1]}"
    return ""


def approval_body(repository: str, number: int, title: str, classification: dict, followup: bool) -> str:
    match = CONVENTIONAL.fullmatch(title)
    prefix, scope, subject = match.groups() if match else ("", "", "")
    if followup:
        kind = "followup"
    elif classification.get("probability", 0) >= CONFIDENT:
        kind = classification["kind"]
    elif prefix in ("chore", "build") and scope == "deps":
        kind = "dependency_bump"
    else:
        kind = PREFIXES.get(prefix, "general")

    seed = crc32(f"{repository.lower()}#{number}".encode())
    openings = ("LGTM.", "Looks good.", "Looks good to me.")
    variant, index = divmod(seed, len(openings))
    choices = THANKS.get(kind, THANKS["general"])
    thanks = specific_thanks(kind, subject) or choices[variant % len(choices)]
    return f"{openings[index]} Thanks for {thanks}!"


if __name__ == "__main__":
    print(json.dumps({"body": approval_body(**json.load(sys.stdin))}))
