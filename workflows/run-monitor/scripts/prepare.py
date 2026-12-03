#!/usr/bin/env python3
"""Take the next queued problem and build the redacted evidence the analyst will see.

Problems already filed on GitHub (found by fingerprint) are closed here
without spending a token. Everything in the bundle passes through the
Redactor; tool arguments and results, prompts, messages, reasoning and step
outputs never enter it at all. The original values the Redactor removed are
kept in a private file beside the case for the leak check.
"""

from __future__ import annotations

import getpass
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile

from common import (
    case_dir,
    emit,
    load_state,
    read_stdin_json,
    save_state,
    state_lock,
    to_iso,
    utc_now,
    write_private,
)
from detect import RunLog, parse_log
from redact import Redactor

TIMELINE_EVENTS = {
    "workflow_started", "workflow_completed", "workflow_failed",
    "agent_started", "agent_completed", "agent_failed", "agent_timeout", "agent_retry",
    "agent_parse_recovery", "agent_paused", "agent_resumed",
    "script_started", "script_completed", "script_failed",
    "set_started", "set_completed", "set_failed", "subworkflow_failed", "parallel_agent_failed",
    "route_taken", "gate_presented", "gate_resolved", "questions_presented", "questions_completed",
    "wait_started", "wait_completed", "wait_failed", "iteration_limit_reached",
    "iteration_limit_resolved", "mcp_failed", "guidance_received",
}
TIMELINE_LIMIT = 40
YAML_EXCERPT_LINES = 150

KIND_DESCRIPTIONS = {
    "step_failed": "A step failed and the run ended in failure.",
    "workflow_failed": "The run failed without a failing step event.",
    "mcp_failed": "An MCP server or tool call failed during a step.",
    "parse_recovery": "A step's structured output did not match its schema and had to be repaired.",
    "possible_loop": "The run hit its iteration limit and the engine flagged a possible loop.",
    "tool_loop": "A step called the same tool with identical arguments over and over.",
    "cost_outlier": "A step cost far more than it usually does.",
    "engine_traceback": "The Conductor engine logged a Python traceback.",
    "stalled": "A running step went silent without waiting on a gate, timer or script.",
    "crashed": "The run's process exited without recording an outcome.",
}


def run_cmd(args: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return proc.returncode, proc.stdout.strip()


def existing_issue(fp: str, repos: list[str]) -> str:
    """URL of an issue in the target repositories that already carries this fingerprint."""
    args = ["gh", "search", "issues", fp, "--json", "url", "--limit", "1"]
    for repo in repos:
        args += ["--repo", repo]
    rc, out = run_cmd(args)
    if rc != 0 or not out:
        return ""
    try:
        hits = json.loads(out)
    except json.JSONDecodeError:
        return ""
    return str(hits[0].get("url") or "") if isinstance(hits, list) and hits else ""


def gh_logins() -> list[str]:
    rc, out = run_cmd(["gh", "auth", "status", "--json", "hosts"])
    if rc != 0 or not out:
        return []
    try:
        hosts = json.loads(out).get("hosts", {})
    except (json.JSONDecodeError, AttributeError):
        return []
    return [str(a.get("login")) for accounts in hosts.values() if isinstance(accounts, list)
            for a in accounts if isinstance(a, dict) and a.get("login")]


def personal_literals(run_start: dict, *, public: bool, step_names: list[str]) -> dict[str, str]:
    literals: dict[str, str] = {}
    home = str(Path.home())
    literals[home] = "<HOME>"
    literals[os.path.realpath(home)] = "<HOME>"
    tmp = tempfile.gettempdir()
    literals[tmp] = "<TMPDIR>"
    literals[os.path.realpath(tmp)] = "<TMPDIR>"
    try:
        literals[getpass.getuser()] = "<USER>"
    except (KeyError, OSError):
        pass
    host = socket.gethostname()
    literals[host] = "<HOST>"
    literals[host.split(".")[0]] = "<HOST>"
    for login in gh_logins():
        literals[login] = "<GH_USER>"
    for key, placeholder in (("user.name", "<NAME>"), ("user.email", "<EMAIL>")):
        rc, value = run_cmd(["git", "config", "--global", key], timeout=5)
        if rc == 0 and value:
            literals[value] = placeholder
            if placeholder == "<NAME>":
                for part in value.split():
                    if len(part) >= 4:
                        literals[part] = placeholder
    system = run_start.get("system") if isinstance(run_start.get("system"), dict) else {}
    if isinstance(system.get("cwd"), str):
        literals[system["cwd"]] = "<PATH>"
    inputs = run_start.get("inputs") if isinstance(run_start.get("inputs"), dict) else {}
    for value in _strings(inputs):
        if len(value) >= 4 and not re.fullmatch(r"[\d.]+[smhd]?|true|false|none|null", value, re.IGNORECASE):
            literals[value] = "<INPUT>"
    if not public:
        name = str(run_start.get("name") or "")
        if name:
            literals[name] = "<WORKFLOW>"
        for step in step_names:
            literals[step] = "<STEP>"
    return {k: v for k, v in literals.items() if k}


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def first_event_data(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                raw = json.loads(line)
                if isinstance(raw, dict) and raw.get("type") == "workflow_started":
                    return raw.get("data") if isinstance(raw.get("data"), dict) else {}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def timeline(run: RunLog, upto: int, redactor: Redactor) -> list[str]:
    events = [e for e in run.events if upto < 0 or e["i"] <= upto]
    start = run.first_ts or (events[0]["ts"] if events else 0)
    lines: list[str] = []
    tools: dict[str, int] = {}

    def flush() -> None:
        if tools:
            total = sum(tools.values())
            detail = ", ".join(f"{name or '?'} {n}" for name, n in sorted(tools.items(), key=lambda x: -x[1]))
            lines.append(f"{'':>10}  … {total} tool call(s) ({detail}); arguments and results withheld")
            tools.clear()

    for event in events:
        if event["type"] == "agent_tool_start":
            name = str(event.get("tool_name") or "")
            tools[name] = tools.get(name, 0) + 1
            continue
        if event["type"] not in TIMELINE_EVENTS:
            continue
        flush()
        lines.append(f"+{event['ts'] - start:>8.1f}s  {describe(event)}")
    flush()
    return [redactor.text(line) for line in lines[-TIMELINE_LIMIT:]]


def describe(event: dict) -> str:
    kind = event["type"]
    step = event.get("agent_name") or ""
    if kind == "route_taken":
        return f"route_taken {event.get('from_agent')} → {event.get('to_agent')}"
    parts = [kind, str(step)]
    if kind == "agent_completed":
        parts.append(f"model={event.get('model')} elapsed={event.get('elapsed', 0):.0f}s "
                     f"cost=${float(event.get('cost_usd') or 0):.2f}")
    if event.get("exit_code") not in (None, 0):
        parts.append(f"exit_code={event.get('exit_code')}")
    if event.get("error_type"):
        parts.append(f"{event.get('error_type')}:")
    for key in ("message", "error", "reason"):
        if event.get(key):
            parts.append(str(event[key])[:240].replace("\n", " "))
            break
    if kind == "agent_retry":
        parts.append(f"attempt {event.get('attempt')}/{event.get('max_attempts')}")
    return " ".join(p for p in parts if p)


def yaml_excerpt(source: str, step: str) -> str:
    lines = source.splitlines()
    pattern = re.compile(r"^(\s*)- name:\s*['\"]?" + re.escape(step) + r"['\"]?\s*$")
    for i, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        indent = len(match.group(1))
        end = i + 1
        while end < len(lines):
            current = lines[end]
            stripped = current.lstrip()
            if stripped and len(current) - len(stripped) <= indent:
                break
            end += 1
        return "\n".join(lines[i:min(end, i + YAML_EXCERPT_LINES)])
    return ""


def signal_section(occ: dict, redactor: Redactor) -> list[str]:
    details = occ.get("details") or {}
    out = [f"- error type: `{redactor.text(occ.get('error_type') or '')}`",
           f"- message: {redactor.text(occ.get('message') or '(none)')}"]
    kind = occ["kind"]
    if kind == "step_failed":
        out.append(f"- failing event: `{details.get('event')}`; exit code: {details.get('exit_code')}")
        if details.get("stderr_tail"):
            out += ["- stderr tail:", "```", redactor.text(details["stderr_tail"]), "```"]
    elif kind == "engine_traceback":
        out += ["- engine frames (innermost last):", "```"]
        out += [f"{f.get('file')}:{f.get('line')} in {f.get('function')}" for f in details.get("frames", [])]
        out.append("```")
    elif kind == "tool_loop":
        out.append(f"- tool `{details.get('tool')}` called {details.get('calls')}× with identical arguments")
    elif kind == "cost_outlier":
        out.append(f"- cost ${details.get('cost_usd')} vs median ${details.get('median_usd')} over "
                   f"{details.get('samples')} earlier runs; model {details.get('model')}")
    elif kind == "parse_recovery":
        out.append(f"- repairs needed in this run: {details.get('attempts')} (max {details.get('max_attempts')})")
    elif kind == "mcp_failed":
        out.append(f"- server `{redactor.text(details.get('server'))}`, tool `{redactor.text(details.get('tool'))}`")
    elif kind == "stalled":
        out.append(f"- silent for {int(details.get('silent_seconds', 0)) // 60} minutes")
    return out


def build_bundle(fp: str, sig: dict, occ: dict, run: RunLog | None, start: dict, cfg: dict,
                 redactor: Redactor, public_path: str) -> str:
    public = bool(public_path)
    workflow = occ["workflow"] if public else "<WORKFLOW>"
    step = redactor.text(occ.get("step") or "")
    system = start.get("system") if isinstance(start.get("system"), dict) else {}
    workflows = sorted({o.get("workflow", "") for o in sig.get("occurrences", [])})
    lines = [
        f"# Case {fp}",
        "",
        f"- detector: `{occ['kind']}`: {KIND_DESCRIPTIONS.get(occ['kind'], '')}",
        f"- workflow: `{workflow}`"
        + (f" (public, `{public_path}` in this registry)" if public else " (private; name and step names withheld)"),
        f"- step: `{step or '(none)'}` ({occ.get('step_type') or 'unknown type'})",
        f"- conductor version in the run: {occ.get('version') or system.get('conductor_version') or 'unknown'}; "
        f"installed now: {cfg.get('conductor_version') or 'unknown'}",
        f"- platform: {system.get('platform', 'unknown')}, python {system.get('python_version', 'unknown')}",
        f"- seen {sig.get('count', 1)} time(s) in {len(sig.get('runs', []))} run(s) between "
        f"{sig.get('first_seen')} and {sig.get('last_seen')}"
        + (f"; workflows: {', '.join(redactor.text(w) if w in cfg['public_workflows'] else '<WORKFLOW>' for w in workflows)}"
           if len(workflows) > 1 else ""),
        "",
        "## Signal",
        "",
        *signal_section(occ, redactor),
        "",
        "## Timeline up to the signal",
        "",
        "Structural events only. Tool arguments and results, prompts, messages and outputs are not recorded here.",
        "",
        "```",
        *(timeline(run, occ.get("event_index", -1), redactor) if run else ["(event log no longer available)"]),
        "```",
    ]
    if public and run and occ.get("step"):
        excerpt = yaml_excerpt(run.yaml_source, occ["step"])
        if excerpt:
            lines += ["", "## Step definition", "", "```yaml", redactor.text(excerpt), "```"]
    return "\n".join(lines) + "\n"


def next_case(state: dict) -> tuple[str, dict] | tuple[None, None]:
    while state["queue"]:
        fp = state["queue"].pop(0)
        sig = state["signatures"].get(fp)
        if sig and sig.get("status") == "queued" and sig.get("occurrences"):
            return fp, sig
    return None, None


def main() -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg["state_file"]))
    repos = [cfg["engine_repo"], cfg["workflows_repo"]]
    public_map: dict = cfg.get("public_workflows") or {}
    closed: list[str] = []
    while True:
        with state_lock(state_path):
            state = load_state(state_path)
            fp, sig = next_case(state)
            if fp:
                sig["status"] = "analyzing"
            save_state(state_path, state)
        if not fp:
            emit({"ok": True, "has_case": False, "queued": 0,
                  "summary": "No queued problems." + (f" Already filed: {', '.join(closed)}." if closed else "")})

        url = existing_issue(fp, repos)
        if url:
            with state_lock(state_path):
                state = load_state(state_path)
                state["signatures"][fp].update(status="filed", issue_url=url)
                state["history"].append({"at": to_iso(utc_now()), "fingerprint": fp, "outcome": "already_filed",
                                         "issue_url": url})
                save_state(state_path, state)
            closed.append(url)
            continue
        break

    try:
        occ = sig["occurrences"][-1]
        log_path = Path(cfg["log_dir"]) / occ["run_key"]
        run = parse_log(log_path) if log_path.is_file() else None
        start = first_event_data(log_path) if run else {}
        public_path = public_map.get(occ["workflow"], "")
        redactor = Redactor(
            personal_literals(start, public=bool(public_path), step_names=list(run.step_types) if run else []),
            allowed_repos=repos, engine_dir=cfg.get("engine_dir", ""),
            public_dirs=[str(Path(p).parent) for p in public_map.values()],
        )
        bundle = build_bundle(fp, sig, occ, run, start, cfg, redactor, public_path)
        case_id = f"{fp}-{utc_now().strftime('%Y%m%d%H%M%S')}"
        folder = case_dir(state_path, fp)
        write_private(folder / "bundle.md", bundle)
        write_private(folder / "removed.json", json.dumps(redactor.removed, indent=2))
        write_private(folder / "case.json", json.dumps({
            "case_id": case_id, "fingerprint": fp, "public": bool(public_path), "attempts": 0,
            "workflow": occ["workflow"],
        }, indent=2))
        with state_lock(state_path):
            remaining = len(load_state(state_path)["queue"])
        emit({
            "ok": True,
            "has_case": True,
            "case_id": case_id,
            "fingerprint": fp,
            "kind": occ["kind"],
            "public_workflow": bool(public_path),
            "workflow_label": occ["workflow"] if public_path else "a private workflow",
            "workflow_path": public_path,
            "occurrences": int(sig.get("count") or 1),
            "bundle": bundle,
            "queued": remaining,
            "summary": f"Analyzing {occ['kind']} in {occ['workflow'] if public_path else 'a private workflow'} "
                       f"({fp}, seen {sig.get('count', 1)}×); {remaining} more queued.",
        })
    except Exception as exc:  # noqa: BLE001 - park the case and keep monitoring
        with state_lock(state_path):
            state = load_state(state_path)
            state["signatures"][fp].update(status="error", error=f"{type(exc).__name__}: {exc}")
            save_state(state_path, state)
        emit({"ok": False, "has_case": False, "queued": 0,
              "error": f"Could not prepare {fp}: {type(exc).__name__}: {exc}",
              "summary": f"Could not prepare {fp}; it is retried when it recurs."})


if __name__ == "__main__":
    main()
