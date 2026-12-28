#!/usr/bin/env python3
"""Turn code-review findings into questions the triage node can present.

This is a script rather than part of the reviewing agent's output contract
because Conductor's `QuestionDef` forbids unknown keys: a single stray field on
one entry aborts the questions node at runtime, which is *after* an expensive
review has already been paid for. Deriving the questions here guarantees the
shape, and re-keying the findings guarantees the ids are unique and ordered.

Both arrays are emitted. They join on `id`, and downstream steps read the
normalized `findings` here rather than the reviewer's raw output.

Eligible Actions failures also offer one failed-job rerun. For wording, a choice
reading "reword it" would record that label and no wording, since choices carry
no follow-up prompt. The third choice is the severity the finding does *not*
currently carry, so one tap moves it between blocking and recommended. The
choice strings themselves live in `triage_choices.py`, shared with the script
that reads the answers back.

Usage:
    build_questions.py            # {code_findings: [...], ci_findings: [...]} on stdin

Output:
    ok, error, questions, findings, question_count, blocking_count,
    recommended_count, nits_dropped
"""

from __future__ import annotations

import hashlib
import json
import sys

from triage_choices import (
    BLOCKING,
    DO_NOT_POST,
    FLIP_CHOICE,
    POST_AS_IS,
    RECOMMENDED,
    RERUN,
    TITLE_LIMIT,
    line_of,
    severity_of,
    text_of,
)


def answer_guidance(severity: str) -> str:
    """The three choices spelled out, naming the severity this finding can move to."""
    flip = FLIP_CHOICE[severity]
    return (
        f"Choose '{POST_AS_IS}' to post this wording at {severity}, "
        f"'{flip}' to post the same wording at the other severity, "
        f"'{DO_NOT_POST}' to drop it, or write your own note to post it with "
        "your changes applied."
    )


def emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload))
    sys.exit(0)


def fail(message: str) -> None:
    emit(
        {
            "ok": False,
            "error": message,
            "questions": [],
            "findings": [],
            "question_count": 0,
            "blocking_count": 0,
            "recommended_count": 0,
            "nits_dropped": 0,
        }
    )


def normalize(entry: object) -> tuple[dict[str, object] | None, str]:
    """Reduce one raw finding to the fields downstream steps rely on.

    Returns `(finding, reason)`. The finding is None when the entry cannot
    become a decision worth a human's time, and the reason says why: `nit` for
    one that was deliberately filtered, `invalid` for one that was malformed.
    The two are counted separately so a reviewer whose output could not be
    parsed is never reported as a review that found nothing.
    """
    if isinstance(entry, str):
        body = entry.strip()
        if not body:
            return None, "invalid"
        return {
            "severity": RECOMMENDED,
            "path": "",
            "line": 0,
            "title": body.splitlines()[0][:TITLE_LIMIT],
            "body": body,
            "suggestion": "",
        }, ""

    if not isinstance(entry, dict):
        return None, "invalid"

    severity = severity_of(entry.get("severity"))
    if not severity:
        return None, "nit"

    body = text_of(entry.get("body")) or text_of(entry.get("description"))
    title = text_of(entry.get("title")) or (body.splitlines()[0] if body else "")
    if not title:
        return None, "invalid"
    if not body:
        body = title

    return {
        "severity": severity,
        "source_type": entry.get("source_type", "code"),
        "path": text_of(entry.get("path")) or text_of(entry.get("file")),
        "line": line_of(entry.get("line")),
        "title": title[:TITLE_LIMIT],
        "body": body,
        "suggestion": text_of(entry.get("suggestion")),
    }, ""


def location_of(finding: dict[str, object]) -> str:
    path = finding["path"]
    if not path:
        return ""
    line = finding["line"]
    return f"{path}:{line}" if line else str(path)


def annotate_ci(finding, raw, payload):
    """Only the verifier supplies retry targets. An agent can add prose, never remove a blocker."""
    finding["ci_key"] = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
    run = raw.get("actions") if isinstance(raw, dict) else None
    if not run:
        return
    if "saved" not in payload:
        finding["retry_run"] = run["id"]
    key = f"{run['id']}:{run['expected_attempt']}"
    reports = payload.get("reports")
    if not isinstance(reports, list):
        return
    matches = [r for r in reports if isinstance(r, dict) and r.get("key") == key]
    if len(matches) != 1:
        return
    report = matches[0]
    if (report.get("cause") not in ("code", "test", "flaky", "infrastructure", "configuration", "unknown")
            or report.get("relationship") not in ("related", "likely related", "likely unrelated", "unrelated", "unknown")
            or report.get("confidence") not in ("low", "medium", "high")):
        return
    for name, limit in (("evidence", 1200), ("action", 500)):
        value = report.get(name)
        if (not isinstance(value, str) or not value.strip() or len(value) > limit
                or any(marker in value for marker in ("<!--", "://", "@", "\x00"))):
            return
    finding["body"] += (
        f"\n\n{report['evidence'].strip()}\n\nAssessment: {report['cause']}; "
        f"{report['relationship']} to this PR ({report['confidence']} confidence)."
    )
    finding["suggestion"] = report["action"].strip()


def pending_questions(findings, payload, make_question):
    """Code IDs are stable within each severity; CI must match the original run and attempt."""
    saved = payload.get("saved", {}) if isinstance(payload, dict) else {}
    pending = []
    for finding in findings:
        prior = saved.get(finding.get("ci_key", finding["id"]))
        if prior:
            finding["saved_answer"] = prior["answer"]
            if "ci_key" in finding:
                finding.update(body=prior["body"], suggestion=prior["suggestion"])
        else:
            pending.append(finding)
    return {
        "questions": [make_question(f) for f in pending],
        "question_count": len(pending),
        "blocking_count": sum(f["severity"] == BLOCKING for f in pending),
        "recommended_count": sum(f["severity"] == RECOMMENDED for f in pending),
        "rechecked": isinstance(payload, dict) and "saved" in payload,
    }


def question_for(finding: dict[str, object]) -> dict[str, object]:
    """Build one strictly `QuestionDef`-shaped entry. No other keys may appear."""
    severity = str(finding["severity"])
    location = location_of(finding)
    suffix = f" ({location})" if location else ""
    hint_parts = [str(finding["body"])]
    if finding["suggestion"]:
        hint_parts.append(f"Suggested fix: {finding['suggestion']}")
    hint_parts.append(answer_guidance(severity))
    choices = [POST_AS_IS, FLIP_CHOICE[severity], DO_NOT_POST]
    if "retry_run" in finding:
        choices.append(RERUN)
        hint_parts.append("Rerun failed jobs and their dependents once for this run. "
                          "After triage, recheck CI before posting anything. Other decisions are kept.")

    return {
        "id": finding["id"],
        "text": f"{severity}: {finding['title']}{suffix}",
        "hint": "\n\n".join(hint_parts),
        "choices": choices,
        "allow_free_text": True,
        "default": POST_AS_IS,
        "required": False,
        "multiline": True,
    }


def main() -> None:
    raw = sys.stdin.read().strip()
    if not raw:
        emit(
            {
                "ok": True,
                "error": "",
                "questions": [],
                "findings": [],
                "question_count": 0,
                "blocking_count": 0,
                "recommended_count": 0,
                "nits_dropped": 0,
            }
        )

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        fail(f"Findings are not valid JSON: {exc}")

    if isinstance(parsed, dict):
        code, ci = parsed.get("code_findings"), parsed.get("ci_findings")
        if not isinstance(code, list) or not isinstance(ci, list):
            fail("Code and CI findings must be JSON arrays.")
        entries = [(entry, "code") for entry in code] + [(entry, "ci") for entry in ci]
    elif isinstance(parsed, list):
        entries = [(entry, "code") for entry in parsed]
    else:
        fail(f"Findings must be a JSON array or object, got {type(parsed).__name__}")

    normalized: list[dict[str, object]] = []
    invalid = 0
    nits = 0
    for entry, source_type in entries:
        finding, reason = normalize(entry)
        if finding is not None:
            finding["source_type"] = source_type
            if source_type == "ci":
                annotate_ci(finding, entry, parsed)
            normalized.append(finding)
        elif reason == "nit":
            nits += 1
        else:
            invalid += 1

    if invalid:
        fail(
            f"{invalid} of {len(entries)} findings could not be read. A finding "
            "the reviewer produced but this step cannot parse would be dropped "
            "without anyone deciding to drop it, so the run stops instead."
        )

    blocking = [f for f in normalized if f["severity"] == BLOCKING]
    recommended = [f for f in normalized if f["severity"] == RECOMMENDED]

    findings: list[dict[str, object]] = []
    for prefix, group in (("b", blocking), ("r", recommended)):
        for index, finding in enumerate(group, 1):
            finding["id"] = f"{prefix}{index}"
            findings.append(finding)

    emit(
        {
            "ok": True,
            "error": "",
            **pending_questions(findings, parsed, question_for),
            "findings": findings,
            "nits_dropped": nits,
        }
    )


if __name__ == "__main__":
    main()
