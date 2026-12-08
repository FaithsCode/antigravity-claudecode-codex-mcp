"""Shared local hook state and telemetry helpers."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent
LIVE_PATH = ROOT / "live_router_state.json"
REVIEW_PATH = ROOT / "review_gate_state.json"
TRACE_PATH = ROOT / "router_trace.jsonl"
ACTIVE_TTL = 1200
ROUTE_TAG = re.compile(r"\[ROUTE:(FAST|WORK|HEAVY|REVIEW|AUDIT|DEEP|T[123])\]", re.I)
VERDICT_TAG = re.compile(r"\[VERDICT:(PASS|BLOCK)\]", re.I)
TERMINAL = {"completed", "failed", "cancelled", "canceled", "error", "success"}
EXEC_TOOLS = tuple(f"{server}_{action}" for server in ("codex", "claude")
                   for action in ("run_task", "start_task", "ask"))


def mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def read_json(path: Path) -> dict[str, Any]:
    try:
        return mapping(json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError, RecursionError):
        return {}


def read_records(path: Path, tail: int | None = None) -> Iterator[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8-sig", errors="replace") as stream:
            for line in stream if tail is None else deque(stream, maxlen=tail):
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        return


def atomic_write(path: Path, data: dict[str, Any]) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as stream:
            temp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=True, indent=2)
            stream.write("\n")
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


@contextmanager
def edit_state(path: Path) -> Iterator[dict[str, Any]]:
    """Lock a separate file so replacement cannot invalidate the writer lock."""
    with path.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        data = read_json(path)
        before = json.dumps(data)
        yield data
        if json.dumps(data) != before:
            atomic_write(path, data)


def append_trace(path: Path, record: dict[str, Any]) -> None:
    try:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=True) + "\n")
    except OSError:
        pass


def epoch(value: Any) -> float | None:
    try:
        if isinstance(value, bool):
            return None
        stamp = float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(value).timestamp()
        return stamp if math.isfinite(stamp) else None
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def expires(entry: dict[str, Any], now: float) -> bool:
    stamp = epoch(entry.get("updated_at") or entry.get("started_at") or entry.get("timestamp") or entry.get("ts"))
    return stamp is None or now - stamp > ACTIVE_TTL


def telemetry_path(server: str) -> Path:
    override = os.environ.get(f"{server.upper()}_TELEMETRY_FILE", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".gemini/config" / f"{server}-mcp-telemetry.jsonl"


def wrapped_args_key(args: dict[str, Any]) -> str:
    """Return the nested argument key ('arguments' or 'Arguments') used by MCP wrappers."""
    return "arguments" if "arguments" in args and "Arguments" not in args else "Arguments"


def tool_target(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any], bool]:
    name = name.strip().lower()
    candidates = (*EXEC_TOOLS, "codex_task_status", "claude_task_status", "write_file", "edit_file")
    if name in {"call_mcp_tool", "mcp_tool", "mcp_tool_call"} or "mcp_tool" in name:
        server = str(args.get("ServerName") or args.get("serverName") or args.get("server_name") or "").strip().lower()
        tool = str(args.get("ToolName") or args.get("toolName") or args.get("tool_name") or "").strip().lower()
        inner = mapping(args.get(wrapped_args_key(args)))
        if tool in candidates and ((server in {"codex", "claude"} and tool.startswith(server + "_")) or (not server and tool.startswith(("codex_", "claude_")))):
            return tool, inner, True
        return "", {}, True
    for tool in candidates:
        if name == tool or name.endswith(("_" + tool, "/" + tool, "." + tool, ":" + tool)):
            return tool, args, False
    return "", {}, False


def review_target(tool: str, args: dict[str, Any]) -> bool:
    is_astra = str(args.get("model") or "").lower().strip() == "gpt-6.2-astra"
    has_review_tag = bool(re.search(r"\[ROUTE:(REVIEW|AUDIT|DEEP)\]", str(args.get("prompt") or ""), re.I))
    if tool == "codex_ask":
        return is_astra or has_review_tag
    if tool == "codex_start_task":
        return is_astra or has_review_tag
    return False


def tagged_verdict(summary: Any) -> str:
    tags = {tag.upper() for tag in VERDICT_TAG.findall(str(summary or ""))}
    return "BLOCK" if "BLOCK" in tags else "PASS" if "PASS" in tags else ""

