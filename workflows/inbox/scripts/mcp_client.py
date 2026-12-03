#!/usr/bin/env python3
"""Minimal stdio MCP client for the Teams and Mail servers behind `agency mcp`.

Scripts call the servers' tools directly over JSON-RPC, so polling spends no
model tokens. Each tool returns JSON text; Graph-backed tools wrap the Graph
payload in a `rawResponse` string, which `call` unwraps.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
from typing import Any

PROTOCOL_VERSION = "2025-06-18"
DEFAULT_TIMEOUT = 120


class McpError(RuntimeError):
    """A tool or transport failure."""


class AuthError(McpError):
    """The server could not authenticate the signed-in user."""


_AUTH_MARKERS = ("401", "unauthorized", "invalidauthenticationtoken", "aadsts", "login required", "interaction_required")


def unwrap(text: str) -> Any:
    """Parse a tool's text result, unwrapping Graph `rawResponse` envelopes.

    Some tools prefix the JSON with a status line ("... retrieved successfully."),
    so a payload starting later in the text is accepted too.
    """
    try:
        value = json.loads(text, strict=False)
    except json.JSONDecodeError:
        starts = [i for i in (text.find("{"), text.find("[")) if i > 0]
        if not starts:
            return text
        try:
            value, _ = json.JSONDecoder(strict=False).raw_decode(text[min(starts):])
        except json.JSONDecodeError:
            return text
    if isinstance(value, dict) and isinstance(value.get("rawResponse"), str):
        try:
            return json.loads(value["rawResponse"], strict=False)
        except json.JSONDecodeError:
            return value["rawResponse"]
    return value


def parse_parts(parts: list[str]) -> Any:
    """Return the first JSON payload among a result's text parts (servers append correlation footers)."""
    for text in parts:
        value = unwrap(text)
        if not isinstance(value, str):
            return value
    return "\n".join(parts)


class McpSession:
    def __init__(self, server: str, *, command: list[str] | None = None, timeout: int = DEFAULT_TIMEOUT):
        self.server = server
        self.command = command or ["agency", "mcp", server]
        self.timeout = timeout
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._next_id = 0

    def __enter__(self) -> "McpSession":
        try:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError as exc:
            raise McpError(f"Could not start `{' '.join(self.command)}`: {exc}") from exc
        threading.Thread(target=self._pump, daemon=True).start()
        self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "inbox-monitor", "version": "1.0.0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.kill()
            self._proc.wait(timeout=10)

    def _pump(self) -> None:
        assert self._proc and self._proc.stdout
        for line in self._proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _send(self, message: dict) -> None:
        assert self._proc and self._proc.stdin
        try:
            self._proc.stdin.write(json.dumps(message) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise McpError(f"{self.server} MCP server exited: {exc}") from exc

    def _request(self, method: str, params: dict) -> dict:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            try:
                line = self._lines.get(timeout=self.timeout)
            except queue.Empty:
                raise McpError(f"{self.server} MCP server timed out on {method}.") from None
            if line is None:
                raise McpError(f"{self.server} MCP server closed the connection during {method}.")
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                error = message["error"]
                text = str(error.get("message") if isinstance(error, dict) else error)
                raise classify(f"{self.server} {method} failed: {text}")
            return message.get("result") or {}

    def call(self, tool: str, arguments: dict | None = None) -> Any:
        result = self._request("tools/call", {"name": tool, "arguments": arguments or {}})
        parts = [
            str(part.get("text", "")) for part in result.get("content", []) if isinstance(part, dict)
        ]
        if result.get("isError"):
            raise classify(f"{self.server}.{tool} failed: {' '.join(parts)[:500]}")
        return parse_parts(parts)


def classify(message: str) -> McpError:
    lowered = message.lower()
    if any(marker in lowered for marker in _AUTH_MARKERS):
        return AuthError(message)
    return McpError(message)
