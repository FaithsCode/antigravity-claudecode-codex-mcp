"""Run the Claude Code MCP server over newline-delimited stdio JSON-RPC."""

from __future__ import annotations

import argparse
import json
import math
from queue import Queue
import sys
import threading
import time
from typing import Any

from claude_mcp import ClaudeCodeClient, __version__
from claude_mcp.client import EFFORTS, MAX_STATUS_WAIT_SEC, PERMISSION_MODES
from claude_mcp.discovery import redact_payload, redact_secrets


SERVER_INFO = {"name": "claude-mcp", "version": __version__}
PROTOCOL_VERSION = "2025-11-25"
_SUPPORTED = {PROTOCOL_VERSION, "2025-06-18", "2025-03-26", "2024-11-05"}


def _string(description: str, **constraints: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **constraints}


def _tool(name: str, description: str, properties: dict[str, Any], *required: str) -> dict[str, Any]:
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                        "additionalProperties": False},
    }


def _call_properties(default_effort: str, timeout: int, *, task: bool = False) -> dict[str, Any]:
    properties = {
        "prompt": _string("Prompt to send to Claude Code.", minLength=1),
        "model": _string("Model alias or full model ID. An empty value selects sonnet.", default="sonnet"),
        "effort": _string("Claude reasoning effort.", enum=list(EFFORTS), default=default_effort),
        "session_id": _string("Resume a previous Claude session by ID.", minLength=1),
        "cwd": _string("Working directory for Claude Code.", minLength=1),
        "timeout_sec": {"type": "number", "description": "Timeout in seconds.", "exclusiveMinimum": 0,
                        "default": timeout},
        "enable_plugins": {"type": "boolean", "description": "Enable Claude Code slash commands and plugins.",
                           "default": False},
    }
    if task:
        properties["permission_mode"] = _string("Claude permission mode; controls whether edits need approval.",
                                                enum=list(PERMISSION_MODES), default="acceptEdits")
    return properties


_JOB_ID = _string("ID returned by claude_start_task.", minLength=1)
_SESSION_HINT = " Reuse the same session_id across follow-up turns for prompt-cache hits."
TOOLS = [
    _tool("claude_list_models", "List Claude model aliases and sanitized settings metadata.", {}),
    _tool("claude_ask", "Ask Claude a question in plan mode, without allowing edits." + _SESSION_HINT,
          _call_properties("medium", 600), "prompt"),
    _tool("claude_run_task", "Run a Claude Code task and return its result and Git change summary." + _SESSION_HINT,
          _call_properties("medium", 900, task=True), "prompt", "cwd"),
    _tool("claude_start_task", "Start a Claude Code task in the background and return its job ID." + _SESSION_HINT,
          _call_properties("high", 1800, task=True), "prompt", "cwd"),
    _tool("claude_task_status", "Check a background task's progress or wait for its final result.", {
        "job_id": _JOB_ID,
        "wait_sec": {"type": "number", "description": "Seconds to wait for a running task to finish.",
                     "minimum": 0, "maximum": MAX_STATUS_WAIT_SEC, "default": 0},
    }, "job_id"),
    _tool("claude_cancel_task", "Request cancellation of a background Claude task.", {"job_id": _JOB_ID}, "job_id"),
    _tool("claude_manage_sessions", "List known sessions or forget one locally. This does not delete CLI history.", {
        "action": _string("List sessions or clear one.", enum=["list", "clear"], default="list"),
        "session_id": _string("Session ID to clear, required for action=clear.", minLength=1),
    }),
]
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
_METHODS = {name: name.removeprefix("claude_") for name in _SCHEMAS}
_SYNC_TASKS = {"claude_ask", "claude_run_task"}


def _validate_tool(name: str, arguments: dict[str, Any]) -> None:
    schema = _SCHEMAS.get(name)
    if schema is None:
        raise ValueError("Unknown tool.")
    properties = schema["properties"]
    if arguments.keys() - properties.keys():
        raise ValueError("Unexpected tool argument.")
    if missing := set(schema["required"]) - arguments.keys():
        raise ValueError(f"Missing required tool argument: {', '.join(sorted(missing))}.")
    for key, value in arguments.items():
        prop = properties[key]
        if prop["type"] == "string":
            valid = isinstance(value, str) and len(value) >= prop.get("minLength", 0)
            if valid and "enum" in prop:
                valid = value in prop["enum"]
        elif prop["type"] == "boolean":
            valid = type(value) is bool
        else:
            valid = type(value) is int or (type(value) is float and math.isfinite(value))
            if valid and "exclusiveMinimum" in prop:
                valid = value > prop["exclusiveMinimum"]
            if valid and "minimum" in prop:
                valid = value >= prop["minimum"]
            if valid and "maximum" in prop:
                valid = value <= prop["maximum"]
        if not valid:
            raise ValueError(f"Invalid tool argument: {key}.")


def handle_message(
    client: ClaudeCodeClient, message: dict[str, Any], cancel: threading.Event | None = None,
) -> dict[str, Any]:
    method = message["method"]
    params = message.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("params must be an object.")
    if method == "initialize":
        requested = params.get("protocolVersion", PROTOCOL_VERSION)
        if not isinstance(requested, str):
            raise ValueError("protocolVersion must be a string.")
        return {"protocolVersion": requested if requested in _SUPPORTED else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method != "tools/call":
        raise LookupError("Method not found.")
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        raise ValueError("tools/call requires a name and optional arguments object.")
    _validate_tool(name, arguments)
    if cancel is not None and name in _SYNC_TASKS:
        arguments = {**arguments, "_cancel_event": cancel}
    try:
        data = getattr(client, _METHODS[name])(**arguments)
    except (ValueError, RuntimeError) as exc:
        return {"content": [{"type": "text", "text": redact_secrets(str(exc))}], "isError": True}
    data = redact_payload(data)
    is_error = bool(data.get("is_error"))
    text = data.get("result") if name in _SYNC_TASKS else None
    if is_error and isinstance(data.get("error"), str):
        text = f"{data['error']}\n\n{text}" if text else data["error"]
    if text:
        text = redact_secrets(text)
    else:
        text = json.dumps(data, ensure_ascii=True, allow_nan=False)
    return {"content": [{"type": "text", "text": text}], "structuredContent": data, "isError": is_error}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _valid_request(message: Any) -> bool:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return False
    request_id = message.get("id")
    return request_id is None or type(request_id) in (str, int) or (type(request_id) is float and math.isfinite(request_id))


def serve(client: ClaudeCodeClient) -> None:
    output_lock = threading.Lock()
    active_lock = threading.Lock()
    active: dict[Any, threading.Event] = {}
    work: Queue[tuple[dict[str, Any], threading.Event] | None] = Queue()

    def write(response: dict[str, Any]) -> None:
        payload = json.dumps(response, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        with output_lock:
            sys.stdout.write(payload + "\n")
            sys.stdout.flush()

    def dispatch(message: dict[str, Any], cancel: threading.Event | None = None) -> None:
        request_id = message["id"]
        try:
            if cancel is not None and cancel.is_set():
                return
            response = {"jsonrpc": "2.0", "id": request_id, "result": handle_message(client, message, cancel)}
        except ValueError as exc:
            response = _error(request_id, -32602, redact_secrets(str(exc)))
        except LookupError:
            response = _error(request_id, -32601, "Method not found.")
        except Exception:
            response = _error(request_id, -32603, "Internal server error.")
        finally:
            with active_lock:
                if cancel is not None and active.get(request_id) is cancel:
                    del active[request_id]
        if cancel is None or not cancel.is_set():
            write(response)

    def worker() -> None:
        while (item := work.get()) is not None:
            dispatch(*item)

    def invalid_constant(_: str) -> None:
        raise ValueError("Non-JSON constant.")

    # Daemon workers let the server exit even if a worker fails to cooperate.
    workers = [threading.Thread(target=worker, name=f"mcp-worker-{n}", daemon=True) for n in range(4)]
    for thread in workers:
        thread.start()
    try:
        for line in sys.stdin.buffer:
            if not line.strip():
                continue
            try:
                message = json.loads(line.decode("utf-8"), parse_constant=invalid_constant)
            except (ValueError, RecursionError):
                write(_error(None, -32700, "Parse error."))
                continue
            if not _valid_request(message):
                write(_error(None, -32600, "Invalid request."))
                continue
            if "id" not in message:
                params = message.get("params")
                if message["method"] == "notifications/cancelled" and isinstance(params, dict):
                    request_id = params.get("requestId")
                    if "requestId" in params and type(request_id) in (str, int, float, type(None)):
                        with active_lock:
                            if (cancel := active.get(request_id)) is not None:
                                cancel.set()
                continue  # Valid notifications receive no response.
            params = message.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            args = params.get("arguments") if isinstance(params, dict) else None
            wait_sec = args.get("wait_sec", 0) if isinstance(args, dict) else 0
            waits_for_status = name == "claude_task_status" and type(wait_sec) in (int, float) and wait_sec > 0
            if message["method"] == "tools/call" and isinstance(name, str) and (name in _SYNC_TASKS or waits_for_status):
                request_id = message["id"]
                cancel = threading.Event()
                with active_lock:
                    duplicate = request_id in active
                    if not duplicate:
                        active[request_id] = cancel
                if duplicate:
                    write(_error(request_id, -32600, "Request ID is already active."))
                else:
                    work.put((message, cancel))
            else:
                dispatch(message)
    finally:
        with active_lock:
            for cancel in active.values():
                cancel.set()
        for _ in workers:
            work.put(None)
        deadline = time.monotonic() + 5
        for thread in workers:
            thread.join(timeout=max(0, deadline - time.monotonic()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--doctor", action="store_true", help="Print a local CLI health report and exit.")
    options = parser.parse_args(argv)
    client = ClaudeCodeClient()
    try:
        if options.doctor:
            report = redact_payload(client.doctor())
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1
        serve(client)
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
