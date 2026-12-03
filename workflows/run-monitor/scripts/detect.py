#!/usr/bin/env python3
"""Parse Conductor event logs and detect failures, loops, stalls and crashes.

Everything here is deterministic and token-free. A detector returns
*occurrences*: one concrete sighting of a problem in one run. Occurrences that
share a fingerprint are the same problem, so the analyst sees each problem once
no matter how many runs hit it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import statistics

# Fields kept from each event. Tool arguments, tool results, prompts, messages,
# reasoning and step outputs are dropped on read: they carry whatever the run
# was working on, which may be private, and none of it is needed to detect a
# problem.
KEPT_FIELDS = (
    "agent_name", "agent_type", "error_type", "message", "exit_code", "elapsed",
    "cost_usd", "model", "tool_name", "reason", "error", "attempt", "max_attempts",
    "possible_loop", "current_iteration", "max_iterations", "stopped_by_user",
    "is_explicit", "status", "timeout_seconds", "server", "tool", "iteration",
    "from_agent", "to_agent",
)
TEXT_LIMIT = 600
STDERR_TAIL_LINES = 20

# A step that failed for real. mcp_failed is reported separately because a
# failed MCP server does not necessarily fail the step.
STEP_FAILURE_EVENTS = (
    "agent_failed", "script_failed", "agent_timeout", "set_failed",
    "subworkflow_failed", "wait_failed", "parallel_agent_failed",
)
TERMINAL_EVENTS = ("workflow_completed", "workflow_failed")
# Error types that are a workflow doing what it was designed to do.
DESIGNED_FAILURES = ("WorkflowTerminated",)

# Opening event -> events that close it. While any is open the run is waiting
# on a person, a timer, or a script whose own timeout the engine enforces, so
# silence is expected.
WAITING_PAIRS = {
    "gate_presented": ("gate_resolved",),
    "questions_presented": ("questions_completed",),
    "wait_started": ("wait_completed", "wait_failed"),
    "iteration_limit_reached": ("iteration_limit_resolved",),
    "agent_paused": ("agent_resumed",),
    "script_started": ("script_completed", "script_failed"),
}
AGENT_CLOSERS = ("agent_completed", "agent_failed", "agent_timeout")

# Loading a skill and polling a background agent or shell repeat by design.
LOOP_EXEMPT_TOOLS = {"skill", "read_agent", "read_bash", "list_agents", "list_bash", "report_intent"}

_TRACEBACK_FRAME = re.compile(r'^\s*File "([^"]+)", line (\d+), in (\S+)')


@dataclass
class RunLog:
    path: Path
    key: str
    run_id: str = ""
    workflow: str = ""
    version: str = ""
    yaml_source: str = ""
    step_types: dict[str, str] = field(default_factory=dict)
    system: dict = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    terminal: str = ""
    stopped_by_user: bool = False
    terminal_error_type: str = ""
    terminal_message: str = ""
    terminal_step: str = ""
    last_ts: float = 0.0
    first_ts: float = 0.0


def _clip(value: object, limit: int = TEXT_LIMIT) -> object:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value


def slim_event(raw: dict, index: int) -> dict:
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    slim = {k: _clip(data[k]) for k in KEPT_FIELDS if k in data}
    if "stderr" in data and isinstance(data["stderr"], str):
        slim["stderr_tail"] = "\n".join(data["stderr"].splitlines()[-STDERR_TAIL_LINES:])[-2000:]
    if raw.get("type") == "agent_tool_start":
        args = data.get("arguments")
        text = args if isinstance(args, str) else json.dumps(args, sort_keys=True, default=str)
        slim["args_digest"] = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]
    ts = raw.get("timestamp")
    return {"i": index, "type": str(raw.get("type") or ""), "ts": float(ts) if isinstance(ts, (int, float)) else 0.0, **slim}


def parse_log(path: Path) -> RunLog:
    run = RunLog(path=path, key=path.name)
    with open(path, encoding="utf-8", errors="replace") as handle:
        for index, line in enumerate(handle):
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            event = slim_event(raw, index)
            data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
            if event["type"] == "workflow_started":
                run.run_id = str(data.get("run_id") or "")
                run.workflow = str(data.get("name") or "")
                run.version = str(data.get("version") or "")
                run.yaml_source = str(data.get("yaml_source") or "")
                run.system = data.get("system") if isinstance(data.get("system"), dict) else {}
                for agent in data.get("agents") or []:
                    if isinstance(agent, dict) and agent.get("name"):
                        run.step_types[str(agent["name"])] = str(agent.get("type") or "agent")
            elif event["type"] in TERMINAL_EVENTS:
                run.terminal = "completed" if event["type"] == "workflow_completed" else "failed"
                run.stopped_by_user = bool(data.get("stopped_by_user"))
                run.terminal_error_type = str(data.get("error_type") or "")
                run.terminal_message = str(_clip(data.get("message") or ""))
                run.terminal_step = str(data.get("agent_name") or "")
            if event["ts"]:
                run.first_ts = run.first_ts or event["ts"]
                run.last_ts = event["ts"]
            run.events.append(event)
    return run


# --------------------------------------------------------------------------
# Occurrences and fingerprints
# --------------------------------------------------------------------------

def occurrence(run: RunLog, kind: str, *, step: str = "", event: dict | None = None,
               error_type: str = "", message: str = "", details: dict | None = None,
               key_suffix: str = "") -> dict:
    index = event["i"] if event else -1
    return {
        "kind": kind,
        "run_key": run.key,
        "run_id": run.run_id,
        "workflow": run.workflow,
        "version": run.version,
        "step": step,
        "step_type": run.step_types.get(step, ""),
        "error_type": error_type,
        "message": message,
        "event_index": index,
        "timestamp": event["ts"] if event else run.last_ts,
        "details": details or {},
        "key": f"{kind}:{step}:{key_suffix or index}",
    }


_NORMALIZERS = (
    (re.compile(r"https?://\S+"), "<url>"),
    (re.compile(r"(?:[A-Za-z]:\\|/)[^\s'\"]+"), "<path>"),
    (re.compile(r"\b[0-9a-f]{7,}\b", re.IGNORECASE), "<hex>"),
    (re.compile(r"\[[^\]]*\]"), "<list>"),
    (re.compile(r"'[^']*'|\"[^\"]*\""), "<str>"),
    (re.compile(r"\d+(?:\.\d+)?"), "<n>"),
    (re.compile(r"\s+"), " "),
)


def normalize_message(message: str) -> str:
    """Reduce a message to its shape so the same error with different values matches."""
    text = (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    for pattern, replacement in _NORMALIZERS:
        text = pattern.sub(replacement, text)
    return text.strip().lower()[:240]


def fingerprint(occ: dict) -> str:
    details = occ.get("details") or {}
    frames = "|".join(f"{f.get('file', '')}:{f.get('function', '')}" for f in details.get("frames", [])[-3:])
    if occ.get("kind") == "engine_traceback":
        # The same engine bug surfaces under any workflow and step.
        parts = [occ.get("kind", ""), occ.get("error_type", ""), frames]
    else:
        parts = [
            occ.get("kind", ""), occ.get("workflow", ""), occ.get("step", ""),
            occ.get("error_type", ""), normalize_message(str(occ.get("message", ""))),
            details.get("tool", ""), details.get("server", ""),
        ]
    digest = hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    # One alphanumeric token, so GitHub search finds it verbatim in an issue body.
    return "rmfp" + digest[:12]


# --------------------------------------------------------------------------
# Detectors
# --------------------------------------------------------------------------

def detect_step_failure(run: RunLog) -> list[dict]:
    """The step that failed a run, or the run failure itself when no step did."""
    if run.terminal != "failed" or run.stopped_by_user:
        return []
    for event in run.events:
        if event["type"] not in STEP_FAILURE_EVENTS:
            continue
        step = str(event.get("agent_name") or "")
        explicit = event.get("is_explicit") or run.step_types.get(step) == "terminate"
        if explicit or event.get("error_type") in DESIGNED_FAILURES:
            continue
        message = str(event.get("message") or "")
        if event["type"] == "agent_timeout" and not message:
            message = f"Step timed out after {event.get('timeout_seconds', '?')}s"
        return [occurrence(
            run, "step_failed", step=step, event=event,
            error_type=str(event.get("error_type") or event["type"]), message=message,
            details={"event": event["type"], "exit_code": event.get("exit_code"),
                     "stderr_tail": event.get("stderr_tail", "")},
        )]
    if run.terminal_error_type in DESIGNED_FAILURES:
        return []
    terminal = next((e for e in reversed(run.events) if e["type"] == "workflow_failed"), None)
    return [occurrence(
        run, "workflow_failed", step=run.terminal_step, event=terminal,
        error_type=run.terminal_error_type, message=run.terminal_message,
    )]


def detect_mcp_failures(run: RunLog) -> list[dict]:
    seen: dict[tuple, dict] = {}
    for event in run.events:
        if event["type"] != "mcp_failed":
            continue
        step = str(event.get("agent_name") or "")
        key = (step, event.get("server"), event.get("error_type"))
        if key not in seen:
            seen[key] = occurrence(
                run, "mcp_failed", step=step, event=event,
                error_type=str(event.get("error_type") or ""), message=str(event.get("message") or ""),
                details={"server": event.get("server", ""), "tool": event.get("tool", "")},
                key_suffix=str(event.get("server") or ""),
            )
    return list(seen.values())


def detect_parse_recoveries(run: RunLog) -> list[dict]:
    """One occurrence per step whose structured output had to be repaired."""
    found: dict[str, dict] = {}
    for event in run.events:
        if event["type"] != "agent_parse_recovery":
            continue
        step = str(event.get("agent_name") or "")
        if step in found:
            found[step]["details"]["attempts"] += 1
            continue
        found[step] = occurrence(
            run, "parse_recovery", step=step, event=event,
            error_type=str(event.get("reason") or "parse"), message=str(event.get("error") or ""),
            details={"attempts": 1, "max_attempts": event.get("max_attempts")}, key_suffix="run",
        )
    return list(found.values())


def detect_possible_loops(run: RunLog) -> list[dict]:
    return [
        occurrence(
            run, "possible_loop", step=str(e.get("agent_name") or ""), event=e,
            error_type="IterationLimit",
            message=f"Iteration limit {e.get('max_iterations')} reached and the engine flagged a possible loop",
        )
        for e in run.events
        if e["type"] == "iteration_limit_reached" and e.get("possible_loop")
    ]


def detect_tool_loops(run: RunLog, threshold: int) -> list[dict]:
    """The same tool called with identical arguments `threshold` times in a row by one step.

    Copilot attributes subagent tool calls to the parent step, so a fan-out
    (seven reviewers each loading the same skill, or reading the same file)
    produces many identical calls that are not a loop. Only an unbroken run
    counts, and skill loading and polling tools are ignored.
    """
    if threshold <= 0:
        return []
    found: list[dict] = []
    last: dict[str, tuple] = {}
    streak: dict[str, list[dict]] = {}
    for event in run.events:
        step = str(event.get("agent_name") or "")
        if event["type"] == "agent_started":
            last.pop(step, None)
            streak.pop(step, None)
        elif event["type"] == "agent_tool_start" and event.get("args_digest"):
            tool = str(event.get("tool_name") or "")
            if tool in LOOP_EXEMPT_TOOLS:
                continue
            key = (tool, event["args_digest"])
            if last.get(step) != key:
                last[step], streak[step] = key, []
            streak[step].append(event)
            if len(streak[step]) == threshold:
                found.append(occurrence(
                    run, "tool_loop", step=step, event=streak[step][0], error_type="RepeatedToolCall",
                    message=f"Tool '{tool}' called {threshold} times in a row with identical arguments",
                    details={"tool": tool, "calls": threshold},
                ))
    return found


def detect_cost_outliers(run: RunLog, baselines: dict, *, factor: float, min_cost: float,
                         min_samples: int) -> list[dict]:
    if factor <= 0:
        return []
    found = []
    for event in run.events:
        if event["type"] != "agent_completed" or not isinstance(event.get("cost_usd"), (int, float)):
            continue
        step = str(event.get("agent_name") or "")
        samples = baselines.get(f"{run.workflow}::{step}") or []
        if len(samples) < min_samples:
            continue
        median = statistics.median(samples)
        cost = float(event["cost_usd"])
        if cost >= min_cost and cost >= factor * median:
            found.append(occurrence(
                run, "cost_outlier", step=step, event=event, error_type="CostOutlier",
                message=f"Step cost ${cost:.2f}, {cost / median if median else 0:.1f}x its median of ${median:.2f}",
                details={"cost_usd": round(cost, 4), "median_usd": round(median, 4), "samples": len(samples),
                         "model": event.get("model", "")},
            ))
    return found


def update_baselines(run: RunLog, baselines: dict, keep: int = 50) -> None:
    for event in run.events:
        if event["type"] == "agent_completed" and isinstance(event.get("cost_usd"), (int, float)):
            key = f"{run.workflow}::{event.get('agent_name') or ''}"
            baselines[key] = (baselines.get(key) or [])[-(keep - 1):] + [round(float(event["cost_usd"]), 6)]


def parse_engine_tracebacks(text: str, engine_dir: str) -> list[dict]:
    """Tracebacks whose innermost frame lives in the Conductor engine itself.

    Agent tool output is echoed into the same log and often contains the
    agent's own tracebacks, so only frames inside the installed engine count.
    """
    engine_dir = engine_dir.rstrip("/\\")
    fallback = re.compile(r"site-packages[/\\]conductor[/\\]")
    lines = text.splitlines()
    found = []
    for i, line in enumerate(lines):
        if not line.startswith("Traceback (most recent call last):"):
            continue
        frames, j = [], i + 1
        while j < len(lines) and (lines[j].startswith((" ", "\t")) or not lines[j].strip()):
            match = _TRACEBACK_FRAME.match(lines[j])
            if match:
                frames.append({"path": match.group(1), "line": int(match.group(2)), "function": match.group(3)})
            j += 1
        if not frames:
            continue
        innermost = frames[-1]["path"]
        in_engine = innermost.startswith(engine_dir + os.sep) if engine_dir else bool(fallback.search(innermost))
        if not in_engine:
            continue
        for frame in frames:
            path = frame.pop("path")
            if engine_dir and path.startswith(engine_dir + os.sep):
                frame["file"] = "conductor/" + path[len(engine_dir) + 1:].replace("\\", "/")
            else:
                frame["file"] = "<outside conductor>/" + os.path.basename(path)
        exception = lines[j].strip() if j < len(lines) else ""
        found.append({"exception": exception, "frames": frames})
    return found


def detect_engine_tracebacks(run: RunLog, engine_dir: str) -> list[dict]:
    path = run.system.get("bg_stderr_log")
    if not isinstance(path, str) or not path or not os.path.isfile(path):
        return []
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found, seen = [], set()
    for tb in parse_engine_tracebacks(text, engine_dir):
        signature = (tb["exception"].split(":")[0], tuple(f["file"] for f in tb["frames"][-3:]))
        if signature in seen:
            continue
        seen.add(signature)
        error_type, _, message = tb["exception"].partition(":")
        found.append(occurrence(
            run, "engine_traceback", step=run.terminal_step, error_type=error_type.strip(),
            message=message.strip(), details={"frames": tb["frames"][-8:]},
            key_suffix=hashlib.sha1(repr(signature).encode()).hexdigest()[:8],
        ))
    return found


def waiting_on(run: RunLog) -> str:
    """The open gate, question set, timer or script the run is waiting on, if any."""
    open_items: dict[str, int] = {}
    closers = {close: opener for opener, closes in WAITING_PAIRS.items() for close in closes}
    for event in run.events:
        if event["type"] in WAITING_PAIRS:
            open_items[event["type"]] = open_items.get(event["type"], 0) + 1
        elif event["type"] in closers:
            opener = closers[event["type"]]
            open_items[opener] = max(0, open_items.get(opener, 0) - 1)
    return next((name for name, count in open_items.items() if count > 0), "")


def open_agents(run: RunLog) -> dict[str, dict]:
    running: dict[str, dict] = {}
    for event in run.events:
        step = str(event.get("agent_name") or "")
        if event["type"] == "agent_started" and run.step_types.get(step, "agent") == "agent":
            running[step] = event
        elif event["type"] in AGENT_CLOSERS:
            running.pop(step, None)
    return running


def detect_stall(run: RunLog, now: float, stall_after: int) -> list[dict]:
    if stall_after <= 0 or run.terminal or not run.last_ts or now - run.last_ts < stall_after:
        return []
    if waiting_on(run):
        return []
    found = []
    for step, started in open_agents(run).items():
        found.append(occurrence(
            run, "stalled", step=step, event=started, error_type="Stalled",
            message=f"No events for {int((now - run.last_ts) // 60)} minutes while the step was running",
            details={"silent_seconds": int(now - run.last_ts)},
        ))
    return found


def detect_crash(run: RunLog) -> list[dict]:
    """A background run whose process is gone but never logged a terminal event.

    Only call this for runs still in Conductor's run registry: `conductor stop`
    removes the PID file once the process is confirmed gone, so a registered
    run with a dead PID exited without anyone stopping it.
    """
    if run.terminal:
        return []
    last = run.events[-1] if run.events else None
    step = str(last.get("agent_name") or "") if last else ""
    return [occurrence(
        run, "crashed", step=step, event=last, error_type="ProcessExited",
        message=f"Run process exited without a terminal event; last event was {last['type'] if last else 'none'}",
        key_suffix="run",
    )]


def detect_finished(run: RunLog, *, baselines: dict, engine_dir: str, loop_threshold: int,
                    cost_factor: float, min_cost: float, min_samples: int) -> list[dict]:
    return [
        *detect_step_failure(run),
        *detect_mcp_failures(run),
        *detect_parse_recoveries(run),
        *detect_possible_loops(run),
        *detect_tool_loops(run, loop_threshold),
        *detect_cost_outliers(run, baselines, factor=cost_factor, min_cost=min_cost, min_samples=min_samples),
        *detect_engine_tracebacks(run, engine_dir),
    ]


def detect_live(run: RunLog, *, now: float, stall_after: int, loop_threshold: int) -> list[dict]:
    return [*detect_stall(run, now, stall_after), *detect_tool_loops(run, loop_threshold)]
