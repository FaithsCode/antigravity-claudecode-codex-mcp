"""Local JSONL history and a shared, atomic live activity snapshot."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid
from typing import Any

from .discovery import StreamBuffer, redact_payload, redact_secrets


CONFIG_DIR = Path(".gemini/config")
_STREAM_FIELDS = {channel: f"{channel}_stream" for channel in ("reasoning", "output", "command")}
_STREAM_TAIL_LIMIT = 4000
_STREAM_RAW_LIMIT = 8192
_STREAM_FLUSH_INTERVAL = 0.25
_RETRY_INTERVAL = 0.5
_STALE_AGE = 1200
_MAX_AGE = 7200
TOKEN_KEYS = (
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    "output_tokens", "thinking_tokens",
)


def local_timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def token_usage(raw: dict[str, Any]) -> dict[str, int]:
    normalized = {}
    for key in TOKEN_KEYS:
        value = raw.get(key)
        normalized[key] = max(0, value) if type(value) is int else 0
    normalized["total_tokens"] = sum(normalized[key] for key in TOKEN_KEYS[:4])
    return normalized


def atomic_write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
        # A Windows reader can briefly block replacement of an open snapshot.
        for attempt in range(3):
            try:
                os.replace(filename, path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.01 * (attempt + 1))
    finally:
        Path(filename).unlink(missing_ok=True)


@contextmanager
def _file_lock(path: Path):
    # Lock a stable sidecar, not the file whose inode is atomically replaced.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            def acquire():
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

        stream.seek(0)
        for attempt in range(3):
            try:
                acquire()
                break
            except OSError as exc:
                if attempt == 2:
                    raise BlockingIOError("Telemetry lock is unavailable") from exc
                time.sleep(0.01 * (attempt + 1))
        yield  # Closing the sidecar releases the OS lock, even on failure.


def _pid_alive(pid: Any) -> bool:
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID absent.
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: exited.
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _keep_active(entry: dict[str, Any], now: float) -> bool:
    def age(field: str) -> float:
        try:
            stamp = datetime.fromisoformat(entry[field])
            return now - stamp.timestamp()
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return float("inf")

    return age("timestamp") <= _MAX_AGE and (age("updated_at") <= _STALE_AGE or _pid_alive(entry.get("pid")))


class TelemetryStore:
    MAX_RECORDS = 2000
    TRIM_THRESHOLD = 2200

    def __init__(self, path: str | Path | None = None, active_path: str | Path | None = None):
        config = Path.home() / CONFIG_DIR
        self.path = Path(path or os.getenv("CLAUDE_TELEMETRY_FILE") or config / "claude-mcp-telemetry.jsonl").expanduser()
        self.active_path = Path(active_path or os.getenv("CLAUDE_ACTIVE_FILE") or config / "claude-mcp-active.json").expanduser()
        self._lock = threading.Lock()
        self._instance_id = uuid.uuid4().hex
        self._active: dict[str, dict[str, Any]] = {}
        self._started_at: dict[str, float] = {}
        # Raw stream data stays separate from the records serialized to disk.
        self._stream_buffers: dict[tuple[str, str], StreamBuffer] = {}
        self._last_active_write = float("-inf")
        self._stream_timer: threading.Timer | None = None
        self._history_timer: threading.Timer | None = None
        self._pending_history: list[str] = []

    def _schedule_active(self, delay: float) -> None:
        if self._stream_timer is None:
            self._stream_timer = threading.Timer(delay, self._flush_pending_stream)
            self._stream_timer.daemon = True
            self._stream_timer.start()

    def _write_active(self) -> None:
        if self._stream_timer is not None:
            self._stream_timer.cancel()
            self._stream_timer = None
        for (call_id, channel), buffer in self._stream_buffers.items():
            self._active[call_id][_STREAM_FIELDS[channel]] = buffer.tail(_STREAM_TAIL_LIMIT)
        try:
            with _file_lock(self.active_path):
                try:
                    previous = json.loads(self.active_path.read_text(encoding="utf-8"), parse_constant=lambda _: None)
                except (FileNotFoundError, ValueError, RecursionError):
                    previous = {}
                entries = previous.get("active") if isinstance(previous, dict) else None
                now = time.time()
                merged = {
                    entry["call_id"]: redact_payload(entry) for entry in entries if isinstance(entry, dict)
                    and isinstance(entry.get("call_id"), str) and entry.get("owner_id") != self._instance_id
                    and _keep_active(entry, now)
                } if isinstance(entries, list) else {}
                merged.update(self._active)
                snapshot = {"updated_at": local_timestamp(), "active": list(merged.values())}
                atomic_write(self.active_path, json.dumps(snapshot, allow_nan=False) + "\n")
        except (BlockingIOError, PermissionError):
            self._schedule_active(_RETRY_INTERVAL)
        except OSError:
            pass  # Telemetry must not interrupt a Claude call.
        self._last_active_write = time.monotonic()

    def _touch(self, entry: dict[str, Any]) -> None:
        entry["updated_at"] = local_timestamp()
        entry["elapsed_ms"] = int((time.monotonic() - self._started_at[entry["call_id"]]) * 1000)

    def _flush_pending_stream(self) -> None:
        with self._lock:
            # An immediate write may have superseded this timer while it waited for the lock.
            if self._stream_timer is threading.current_thread():
                self._stream_timer = None
                self._write_active()

    def append_stream(self, call_id: str, channel: str, chunk: str) -> None:
        if channel not in _STREAM_FIELDS or not chunk:
            return
        with self._lock:
            if entry := self._active.get(call_id):
                key = (call_id, channel)
                buffer = self._stream_buffers.get(key)
                if buffer is None:
                    buffer = self._stream_buffers[key] = StreamBuffer()
                buffer.append(chunk, _STREAM_RAW_LIMIT, _STREAM_TAIL_LIMIT)
                self._touch(entry)
                delay = _STREAM_FLUSH_INTERVAL - (time.monotonic() - self._last_active_write)
                if delay <= 0:
                    self._write_active()
                else:
                    self._schedule_active(delay)

    def start_call(
        self, *, tool: str, model: str, effort: str | None, permission_mode: str,
        cwd: str, prompt: str, session_id: str | None = None, job_id: str | None = None,
    ) -> str:
        call_id = uuid.uuid4().hex
        timestamp = local_timestamp()
        with self._lock:
            self._started_at[call_id] = time.monotonic()
            self._active[call_id] = redact_payload({
                "call_id": call_id, "job_id": job_id, "timestamp": timestamp,
                "owner_id": self._instance_id, "pid": os.getpid(),
                "date": timestamp[:10], "tool": tool, "status": "running", "model": model,
                "effort": effort, "permission_mode": permission_mode, "cwd": cwd,
                "session_id": session_id, "prompt_preview": prompt,
                "stage": "initializing", "progress_note": "Initializing", "steps": [],
                "pool": "claude_mcp", "live_tokens": None, "updated_at": timestamp, "elapsed_ms": 0,
                **dict.fromkeys(_STREAM_FIELDS.values(), ""),
            })
            self._active[call_id]["prompt_preview"] = self._active[call_id]["prompt_preview"][:240]
            self._write_active()
        return call_id

    def update_call(self, call_id: str, *, session_id: str | None, model: str) -> None:
        with self._lock:
            if entry := self._active.get(call_id):
                entry.update(redact_payload({"model": model, "session_id": session_id}))
                self._touch(entry)
                self._write_active()

    def record_step(self, call_id: str, kind: str, label: str) -> None:
        with self._lock:
            if entry := self._active.get(call_id):
                kind, label = redact_secrets(kind), redact_secrets(label)
                entry["steps"].append({"ts": local_timestamp(), "kind": kind, "label": label})
                del entry["steps"][:-8]
                entry.update(stage=kind, progress_note=label)
                self._touch(entry)
                self._write_active()

    def finish_call(
        self, call_id: str, *, status: str, duration_ms: int, cost_usd: float | None = None,
        usage: dict[str, Any] | None = None, summary_preview: str = "",
        changed_files: list[dict[str, str]] | None = None, diff_stat: str = "",
        error: str | None = None,
    ) -> dict[str, Any]:
        if status not in {"completed", "failed", "cancelled"}:
            raise ValueError("Invalid terminal call status.")
        with self._lock:
            record = self._active.pop(call_id)
            del self._started_at[call_id]
            for channel in _STREAM_FIELDS:
                self._stream_buffers.pop((call_id, channel), None)
            for field in (*_STREAM_FIELDS.values(), "owner_id", "pid", "stage", "progress_note", "pool",
                          "live_tokens", "updated_at", "elapsed_ms"):
                del record[field]
            record.update(
                status=status, duration_ms=duration_ms, cost_usd=cost_usd,
                token_usage=token_usage(usage or {}), summary_preview=redact_secrets(summary_preview)[:600],
                changed_files=redact_payload(changed_files or []), diff_stat=redact_secrets(diff_stat).strip()[:1500],
                error=redact_secrets(error) if error is not None else None,
            )
            self._write_active()
            self._pending_history.append(json.dumps(record, allow_nan=False) + "\n")
            self._write_history()
            return record

    def _retry_history(self) -> None:
        with self._lock:
            self._history_timer = None
            self._write_history()

    @staticmethod
    def _read_record(line: str) -> dict[str, Any] | None:
        def finite_float(raw: str) -> float | None:
            value = float(raw)
            return value if math.isfinite(value) else None

        try:
            record = json.loads(line, parse_constant=lambda _: None, parse_float=finite_float)
            return redact_payload(record) if isinstance(record, dict) else None
        except (ValueError, RecursionError):
            return None

    def _write_history(self) -> None:
        if not self._pending_history:
            return
        try:
            with _file_lock(self.path):
                with self.path.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.writelines(self._pending_history)
                self._pending_history.clear()
                lines = self.path.read_text(encoding="utf-8", errors="replace").split("\n")
                if len(lines) - 1 > self.TRIM_THRESHOLD:
                    records = (self._read_record(line) for line in lines[-self.MAX_RECORDS - 1:])
                    atomic_write(self.path, "".join(json.dumps(record, allow_nan=False) + "\n"
                                                    for record in records if record is not None))
        except (BlockingIOError, PermissionError):
            if self._pending_history and self._history_timer is None:
                self._history_timer = threading.Timer(_RETRY_INTERVAL, self._retry_history)
                self._history_timer.daemon = True
                self._history_timer.start()
        except OSError:
            self._pending_history.clear()

    def read_records(self) -> list[dict[str, Any]]:
        with self._lock:
            try:
                lines = self.path.read_text(encoding="utf-8", errors="replace").split("\n")
            except OSError:
                return []
        records = []
        for line in lines:
            if (record := self._read_record(line)) is not None:
                records.append(record)
        return records[-self.MAX_RECORDS:]
