"""Thread-safe active call tracker and cached local JSONL telemetry store."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
import uuid


def _normalize_token_usage(raw: dict[str, Any] | None) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    input_tokens = int(raw.get("inputTokens") or raw.get("input_tokens") or 0)
    cached_tokens = int(raw.get("cachedInputTokens") or raw.get("cached_input_tokens") or 0)
    output_tokens = int(raw.get("outputTokens") or raw.get("output_tokens") or 0)
    reasoning_tokens = int(raw.get("reasoningOutputTokens") or raw.get("reasoning_output_tokens") or 0)
    total_tokens = int(raw.get("totalTokens") or raw.get("total_tokens") or (input_tokens + output_tokens))
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning_tokens,
        "total_tokens": total_tokens,
    }


def _pid_is_alive(pid: Any) -> bool:
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return False
    if os.name == "nt":
        # Windows os.kill(pid, 0) terminates the process rather than probing it.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            # Only ERROR_INVALID_PARAMETER confirms the PID was not found.
            return ctypes.get_last_error() != 87
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0 means exited.
        finally:
            kernel.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except OSError:
        # An inaccessible process may still be alive.
        pass
    return True


def _acquire_sidecar_lock(fd: int) -> None:
    deadline = time.monotonic() + 0.15
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.01, remaining))


class TelemetryStore:
    """Thread-safe active call tracker and persistent local JSONL call history store."""

    MAX_RECORDS = 2000
    TRIM_THRESHOLD = 2200
    MAX_ACTIVE_RETRIES = 5

    def __init__(self, path: Path | None = None, active_path: Path | None = None) -> None:
        env_path = os.environ.get("CODEX_TELEMETRY_FILE", "").strip()
        self.path = path or (
            Path(env_path) if env_path else (Path.home() / ".gemini" / "config" / "codex-mcp-telemetry.jsonl")
        )
        env_active_path = os.environ.get("CODEX_ACTIVE_FILE", "").strip()
        self.active_path: Path | None = active_path or (
            Path(env_active_path) if env_active_path else (Path.home() / ".gemini" / "config" / "codex-mcp-active.json")
        )
        if self.active_path.resolve() == self.path.resolve():
            self.active_path = None
        self._instance_id = f"{os.getpid()}-{uuid.uuid4().hex}"
        self._last_active_flush = float("-inf")
        self._active_retry_count = 0
        self._active_flush_timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}
        self._cached_sig: tuple[int, int] | None = None
        self._cached_records: list[dict[str, Any]] = []

    def start_call(
        self,
        *,
        tool: str,
        model: str | None,
        reasoning_effort: str | None,
        sandbox: str,
        cwd: str,
        prompt: str,
        thread_id: str | None = None,
        job_id: str | None = None,
    ) -> str:
        call_id = uuid.uuid4().hex[:12]
        now_dt = datetime.now().astimezone()
        entry: dict[str, Any] = {
            "call_id": call_id,
            "owner_id": self._instance_id,
            "pid": os.getpid(),
            "job_id": job_id,
            "tool": tool,
            "status": "running",
            "timestamp": now_dt.isoformat(timespec="seconds"),
            "started_mono": time.monotonic(),
            "model": model,
            "reasoning_effort": reasoning_effort,
            "sandbox": sandbox,
            "cwd": cwd,
            "thread_id": thread_id,
            "prompt_preview": (prompt or "")[:240],
            "progress_note": "initializing",
            "steps": [],
            "pool": "codex",
            "reasoning_stream": "",
            "output_stream": "",
            "command_stream": "",
            "live_tokens": None,
            "updated_at": now_dt.isoformat(timespec="seconds"),
        }
        with self._lock:
            self._active[call_id] = entry
            self._active_retry_count = 0
            self._flush_active_locked()
        return call_id

    def update_call(self, call_id: str, **fields: Any) -> None:
        with self._lock:
            entry = self._active.get(call_id)
            if not entry:
                return
            progress_note = entry["progress_note"]
            live_tokens = entry["live_tokens"]
            for k, v in fields.items():
                if v is not None:
                    entry[k] = v
            entry["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            if entry["progress_note"] != progress_note:
                self._flush_active_locked()
            elif entry["live_tokens"] != live_tokens:
                self._flush_active_locked(throttled=True)

    def append_stream(self, call_id: str, channel: str, chunk: str) -> None:
        field = {
            "reasoning": "reasoning_stream",
            "output": "output_stream",
            "command": "command_stream",
        }.get(channel)
        if field is None or not chunk:
            return
        with self._lock:
            entry = self._active.get(call_id)
            if entry is None:
                return
            entry[field] = (entry[field] + chunk)[-4000:]
            entry["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            self._flush_active_locked(throttled=True)

    def record_step(self, call_id: str, kind: str, label: str) -> None:
        with self._lock:
            entry = self._active.get(call_id)
            if entry is None:
                return
            steps: list[dict[str, str]] = entry["steps"]
            updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
            steps.append({"ts": updated_at, "kind": kind, "label": label})
            del steps[:-12]
            entry["progress_note"] = label
            entry["updated_at"] = updated_at
            self._active_retry_count = 0
            self._flush_active_locked()

    def finish_call(
        self,
        call_id: str,
        *,
        status: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox: str | None = None,
        cwd: str | None = None,
        thread_id: str | None = None,
        duration_ms: int = 0,
        token_usage: dict[str, int] | None = None,
        summary_preview: str = "",
        changed_files: list[dict[str, str]] | None = None,
        diff_stat: str = "",
        error: str | None = None,
    ) -> dict[str, Any]:
        now_dt = datetime.now().astimezone()
        with self._lock:
            active = self._active.pop(call_id, None) or {}
            self._active_retry_count = 0
            self._flush_active_locked()
            record: dict[str, Any] = {
                "call_id": call_id,
                "job_id": active.get("job_id"),
                "timestamp": active.get("timestamp") or now_dt.isoformat(timespec="seconds"),
                "date": now_dt.strftime("%Y-%m-%d"),
                "tool": active.get("tool") or "codex_ask",
                "status": status,
                "model": model or active.get("model") or "unknown",
                "reasoning_effort": reasoning_effort or active.get("reasoning_effort") or "unknown",
                "sandbox": sandbox or active.get("sandbox") or "unknown",
                "cwd": cwd or active.get("cwd") or "",
                "thread_id": thread_id or active.get("thread_id"),
                "duration_ms": int(duration_ms),
                "token_usage": token_usage,
                "prompt_preview": active.get("prompt_preview") or "",
                "summary_preview": (summary_preview or "")[:600],
                "steps": [dict(step) for step in (active.get("steps") or [])[-8:]],
                "changed_files": list(changed_files or []),
                "diff_stat": (diff_stat or "")[:1500],
                "error": error,
            }
            self._append_record_locked(record)
        return record

    def _active_entries_locked(self, now_mono: float) -> list[dict[str, Any]]:
        active_calls: list[dict[str, Any]] = []
        for entry in self._active.values():
            snap = dict(entry)
            snap["steps"] = [dict(step) for step in entry["steps"]]
            started = snap.pop("started_mono", now_mono)
            snap["elapsed_ms"] = max(0, int((now_mono - started) * 1000))
            active_calls.append(snap)
        active_calls.sort(key=lambda entry: entry["elapsed_ms"], reverse=True)
        return active_calls

    def _schedule_active_flush_locked(self, delay: float = 0.28) -> None:
        if self._active_flush_timer is not None:
            return

        def flush_trailing() -> None:
            with self._lock:
                if self._active_flush_timer is timer:
                    self._active_flush_timer = None
                    self._flush_active_locked()

        timer = threading.Timer(delay, flush_trailing)
        timer.daemon = True
        self._active_flush_timer = timer
        timer.start()

    def _other_active_entries(self, path: Path, now: datetime) -> list[dict[str, Any]]:
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []
        entries = snapshot.get("active") if isinstance(snapshot, dict) else None
        if not isinstance(entries, list):
            return []
        cutoff = now - timedelta(seconds=1200)
        hard_cutoff = now - timedelta(seconds=7200)
        active = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("owner_id") == self._instance_id:
                continue
            updated_at = entry.get("updated_at") or entry.get("timestamp")
            if not isinstance(updated_at, str):
                continue
            try:
                updated = datetime.fromisoformat(updated_at).astimezone()
            except (ValueError, OverflowError, OSError):
                continue
            if updated >= cutoff or (updated >= hard_cutoff and _pid_is_alive(entry.get("pid"))):
                active.append(entry)
        return active

    def _flush_active_locked(self, *, throttled: bool = False) -> None:
        path = self.active_path
        if path is None:
            return
        if throttled:
            if self._active_retry_count >= self.MAX_ACTIVE_RETRIES or self._active_flush_timer is not None:
                return
            if time.monotonic() - self._last_active_flush < 0.25:
                self._schedule_active_flush_locked()
                return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Lock a persistent sidecar: replacing the snapshot changes its file identity.
            with path.with_name(path.name + ".lock").open("a+b") as lock_file:
                lock_file.seek(0)
                _acquire_sidecar_lock(lock_file.fileno())
                now = datetime.now().astimezone()
                now_mono = time.monotonic()
                snapshot = {
                    "updated_at": now.isoformat(timespec="seconds"),
                    "active": self._other_active_entries(path, now)
                    + self._active_entries_locked(now_mono),
                }
                self._replace_active_snapshot(path, snapshot)
        except OSError:
            self._last_active_flush = time.monotonic()
            if self._active_flush_timer is None and self._active_retry_count < self.MAX_ACTIVE_RETRIES:
                delay = 0.25 * (2 ** self._active_retry_count)
                self._active_retry_count += 1
                self._schedule_active_flush_locked(delay=delay)
        else:
            self._last_active_flush = now_mono
            self._active_retry_count = 0
            if self._active_flush_timer is not None:
                self._active_flush_timer.cancel()
                self._active_flush_timer = None

    @staticmethod
    def _replace_active_snapshot(path: Path, snapshot: dict[str, Any]) -> None:
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
            ) as tmp:
                tmp_path = Path(tmp.name)
                json.dump(snapshot, tmp)
            for attempt in range(4):
                try:
                    os.replace(tmp_path, path)
                except OSError:
                    if attempt == 3:
                        raise
                    time.sleep(0.02 * (attempt + 1))
                else:
                    tmp_path = None
                    break
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _invalidate_cache_locked(self) -> None:
        self._cached_sig = None
        self._cached_records = []

    def _append_record_locked(self, record: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            lines = self.path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(lines) > self.TRIM_THRESHOLD:
                trimmed = lines[-self.MAX_RECORDS :]
                self.path.write_text("\n".join(trimmed) + "\n", encoding="utf-8")
            self._invalidate_cache_locked()
        except OSError:
            pass

    def _read_records_locked(self) -> list[dict[str, Any]]:
        try:
            info = self.path.stat()
        except OSError:
            self._invalidate_cache_locked()
            return []

        sig = (info.st_mtime_ns, info.st_size)
        if self._cached_sig == sig:
            return list(self._cached_records)

        records: list[dict[str, Any]] = []
        try:
            for line in self.path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        records.append(item)
                except ValueError:
                    continue
        except OSError:
            return []

        self._cached_sig = sig
        self._cached_records = records
        return list(records)

    def get_snapshot(self, *, limit: int = 50, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
        today = datetime.now().astimezone().date()
        today_str = today.isoformat()
        daily = {}
        for offset in range(6, -1, -1):
            day = today - timedelta(days=offset)
            day_str = day.isoformat()
            daily[day_str] = {"date": day_str, "label": day.strftime("%m-%d"), "calls": 0, "tokens": 0, "failed": 0}
        with self._lock:
            active_calls = self._active_entries_locked(time.monotonic())
            records = self._read_records_locked()

        total_calls = len(records)
        success_count = 0
        failed_count = 0
        total_duration_ms = 0
        total_tokens = 0
        input_tokens = 0
        cached_input_tokens = 0
        output_tokens = 0
        reasoning_output_tokens = 0
        model_buckets: dict[str, dict[str, Any]] = {}
        durations: list[int] = []

        for rec in records:
            completed = rec.get("status") == "completed"
            if completed:
                success_count += 1
            else:
                failed_count += 1
            dur = int(rec.get("duration_ms") or 0)
            total_duration_ms += dur
            durations.append(dur)
            tu = rec.get("token_usage") or {}
            t_tok = int(tu.get("total_tokens") or 0)
            day_bucket = daily.get(rec.get("date"))
            if day_bucket is not None:
                day_bucket["calls"] += 1
                day_bucket["tokens"] += t_tok
                day_bucket["failed"] += int(not completed)
            i_tok = int(tu.get("input_tokens") or 0)
            c_tok = int(tu.get("cached_input_tokens") or 0)
            o_tok = int(tu.get("output_tokens") or 0)
            r_tok = int(tu.get("reasoning_output_tokens") or 0)
            total_tokens += t_tok
            input_tokens += i_tok
            cached_input_tokens += c_tok
            output_tokens += o_tok
            reasoning_output_tokens += r_tok

            m_name = rec.get("model") or "unknown"
            bucket = model_buckets.setdefault(
                m_name,
                {
                    "model": m_name,
                    "calls": 0,
                    "completed": 0,
                    "failed": 0,
                    "total_tokens": 0,
                    "total_duration_ms": 0,
                    "efforts": {},
                },
            )
            bucket["calls"] += 1
            if completed:
                bucket["completed"] += 1
            else:
                bucket["failed"] += 1
            bucket["total_tokens"] += t_tok
            bucket["total_duration_ms"] += dur
            eff = rec.get("reasoning_effort") or "unknown"
            bucket["efforts"][eff] = bucket["efforts"].get(eff, 0) + 1

        by_model = sorted(model_buckets.values(), key=lambda b: (b["calls"], b["total_tokens"]), reverse=True)
        for b in by_model:
            b["avg_duration_ms"] = int(b["total_duration_ms"] / b["calls"]) if b["calls"] else 0

        cache_hit_rate = round((cached_input_tokens / input_tokens) * 100, 1) if input_tokens > 0 else 0.0
        avg_duration_ms = int(total_duration_ms / total_calls) if total_calls else 0
        p95_duration_ms = sorted(durations)[math.ceil(0.95 * total_calls) - 1] if durations else 0
        history = list(reversed(records[-max(1, min(int(limit), 200)) :]))

        return {
            "active_calls": active_calls,
            "stats": {
                "today_calls": daily[today_str]["calls"],
                "total_calls": total_calls,
                "success_count": success_count,
                "failed_count": failed_count,
                "avg_duration_ms": avg_duration_ms,
                "p95_duration_ms": p95_duration_ms,
                "daily_7d": list(daily.values()),
                "total_tokens": total_tokens,
                "input_tokens": input_tokens,
                "cached_input_tokens": cached_input_tokens,
                "output_tokens": output_tokens,
                "reasoning_output_tokens": reasoning_output_tokens,
                "cache_hit_rate": cache_hit_rate,
                "by_model": by_model,
            },
            "history": history,
            "defaults": defaults or {},
        }

    def clear(self) -> dict[str, Any]:
        with self._lock:
            if self.path.is_file():
                try:
                    self.path.write_text("", encoding="utf-8")
                except OSError:
                    pass
            self._invalidate_cache_locked()
        return {"cleared": True}
