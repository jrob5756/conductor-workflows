#!/usr/bin/env python3
"""Ask a Copilot decision model typed questions (experimental).

Decision models answer yes/no and pick-one questions with probabilities, in
well under a second and for a fraction of a chat model's tokens. They sit in
front of the larger models: confident answers are acted on, unsure ones go on
to the model tier above.

The API is experimental. The Copilot runtime serves it only with its
DECISIONS_API feature flag, which this helper turns on for the runtime it
starts. Any failure (the flag gone, no entitled model, a timeout, no SDK)
comes back as ok=false so callers fall back to the next tier.

`ask()` works from any Python: the SDK call runs in a child process on
Conductor's own interpreter, which ships the Copilot SDK.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time

FLAG_VARIABLE = "COPILOT_CLI_ENABLED_FEATURE_FLAGS"
FLAG = "DECISIONS_API"
DEFAULT_MODEL = "microsoft-decision-1-1"
CALL_TIMEOUT_MS = 10000
PARALLEL = 4


def boolean(name: str, instructions: str, *, when_true: str = "", when_false: str = "") -> dict:
    question = {"kind": "boolean", "name": name, "instructions": instructions}
    if when_true:
        question["whenTrue"] = when_true
    if when_false:
        question["whenFalse"] = when_false
    return question


def choice(name: str, instructions: str, options: dict[str, str]) -> dict:
    return {"kind": "choice", "name": name, "instructions": instructions,
            "options": [{"value": value, "description": text} for value, text in options.items()]}


def context(value: object) -> dict:
    if isinstance(value, str):
        return {"kind": "text", "text": value}
    return {"kind": "json", "value": value}


def conductor_python() -> str:
    """The interpreter Conductor runs on (from its launcher's shebang), or ""."""
    launcher = shutil.which("conductor")
    if not launcher:
        return ""
    try:
        with open(os.path.realpath(launcher), "rb") as handle:
            first = handle.readline(512).decode("utf-8", "replace").strip()
    except OSError:
        return ""
    interpreter = first[2:].strip().split()[0] if first.startswith("#!") and first[2:].strip() else ""
    return interpreter if interpreter and os.path.basename(interpreter).startswith("python") \
        and os.access(interpreter, os.X_OK) else ""


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    flags = [f for f in env.get(FLAG_VARIABLE, "").split(",") if f.strip()]
    env[FLAG_VARIABLE] = ",".join([*flags, FLAG] if FLAG not in flags else flags)
    # The SDK's own runtime always speaks its protocol; a host CLI may not.
    env.pop("COPILOT_CLI_PATH", None)
    return env


def ask(requests: list[dict], model: str = DEFAULT_MODEL, *, timeout: int = 120,
        interpreter: str | None = None) -> dict:
    """Ask every request ({id, context, questions}) and return

    {"ok", "error", "model", "answers": {id: {question name: answer}}, "failed": {id: error},
     "input_tokens", "seconds"}. ok is false when nothing could be asked at all.
    """
    empty = {"ok": False, "error": "", "model": model, "answers": {}, "failed": {}, "input_tokens": 0, "seconds": 0.0}
    if not requests:
        return {**empty, "ok": True}
    python = interpreter or conductor_python()
    if not python:
        return {**empty, "error": "Conductor's Python interpreter was not found"}
    started = time.monotonic()
    try:
        proc = subprocess.run([python, os.path.abspath(__file__)], input=json.dumps({"model": model, "requests": requests}),
                              capture_output=True, text=True, timeout=timeout, env=child_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {**empty, "error": f"decision helper failed: {exc}"}
    try:
        result = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        tail = (proc.stderr or proc.stdout).strip()[-300:]
        return {**empty, "error": f"decision helper exited {proc.returncode}: {tail}"}
    return {**empty, **result, "seconds": round(time.monotonic() - started, 2)}


def error_kind(exc: BaseException) -> str:
    data = getattr(exc, "data", None)
    kind = data.get("kind") if isinstance(data, dict) else ""
    return str(kind or type(exc).__name__)


async def _child(payload: dict) -> dict:
    from copilot import CopilotClient, RuntimeConnection  # Conductor's interpreter ships the SDK

    model = str(payload.get("model") or DEFAULT_MODEL)
    out: dict = {"ok": True, "error": "", "model": model, "answers": {}, "failed": {}, "input_tokens": 0}
    async with CopilotClient(mode="coding-agent", runtime=RuntimeConnection.for_spawned_stdio()) as client:
        request = client._client.request
        gate = asyncio.Semaphore(PARALLEL)

        async def one(item: dict) -> None:
            body = {"model": model, "context": item["context"], "questions": item["questions"],
                    "timeoutMs": CALL_TIMEOUT_MS, "purpose": "other"}
            async with gate:
                try:
                    result = await request("decisions.ask", body)
                except Exception as exc:  # noqa: BLE001 - every failure means "fall back"
                    out["failed"][str(item["id"])] = error_kind(exc)
                    return
            out["answers"][str(item["id"])] = {a.get("name"): a for a in result.get("answers") or []}
            out["model"] = result.get("model") or model
            out["input_tokens"] += int((result.get("usage") or {}).get("inputTokens") or 0)

        await asyncio.gather(*(one(item) for item in payload.get("requests") or []))
    if out["failed"] and not out["answers"]:
        kinds = sorted(set(out["failed"].values()))
        out.update(ok=False, error="decisions failed: " + ", ".join(kinds))
    return out


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        result = asyncio.run(_child(payload))
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}", "answers": {}, "failed": {}}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
