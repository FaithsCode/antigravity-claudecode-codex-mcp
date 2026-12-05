"""Claude Code CLI adapter, with streaming telemetry and cancellable jobs."""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, TextIO
import uuid

from .discovery import (
    MODEL_ALIASES, _discover_claude_exe, find_claude_exe, read_claude_settings, redact_payload, redact_secrets, strip_watermarks,
)
from .git_audit import compute_git_delta, get_git_status_map
from .telemetry import CONFIG_DIR, TelemetryStore, atomic_write, local_timestamp, token_usage


EFFORTS = ("low", "medium", "high", "xhigh", "max")
PERMISSION_MODES = ("manual", "acceptEdits", "plan", "dontAsk", "bypassPermissions", "auto")
MAX_STATUS_WAIT_SEC = 150
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?")
_TOOLS = {"Edit": "coding", "Write": "coding", "NotebookEdit": "coding", "Bash": "executing",
          "Read": "reading", "Grep": "reading", "Glob": "reading"}
_USAGE_FIELDS = {
    "input_tokens": "inputTokens", "cache_creation_input_tokens": "cacheCreationInputTokens",
    "cache_read_input_tokens": "cacheReadInputTokens", "output_tokens": "outputTokens",
    "thinking_tokens": "thinkingTokens",
}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _clean_display(value: Any) -> str:
    safe = redact_secrets(_text(value))
    return redact_secrets(strip_watermarks(safe).strip())


def _with_line_ending(text: str) -> str:
    return text if text.endswith(("\n", "\r")) else text + "\n"


def _display_value(raw: str | None, normalized: str) -> str:
    if raw is not None and (safe := redact_secrets(raw)) != raw:
        return safe
    return redact_secrets(normalized)


def _finite(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


@dataclass
class _Stream:
    session_id: str
    model: str
    text: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    initialized: bool = False


@dataclass
class _Job:
    id: str
    status: str = "queued"
    stage: str = "initializing"
    progress_note: str = "Initializing"
    result: dict[str, Any] | None = None
    thread: threading.Thread | None = None
    lock: Any = field(default_factory=threading.Lock)
    cancel: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)


class _CallFailure(Exception):
    pass


class _WindowsLaunchFailure(_CallFailure, RuntimeError):
    pass


class _Cancelled(Exception):
    pass


def _read_stdout(stream: TextIO, lines: Queue[str | None], stop: threading.Event) -> None:
    def put(line: str | None) -> None:
        while not stop.is_set():
            try:
                lines.put(line, timeout=0.1)
                return
            except Full:
                continue

    try:
        with stream as source:
            for line in source:
                if stop.is_set():
                    break
                put(line)
    except (OSError, ValueError):
        pass
    finally:
        put(None)


_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_CREATE_SUSPENDED = 0x00000004  # Win32 flag not exported by subprocess.


class _JobBasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimits), ("IoInfo", ctypes.c_ulonglong * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _WindowsJob:
    def __init__(self) -> None:
        kernel = ctypes.windll.kernel32
        self.create = kernel.CreateJobObjectW
        self.create.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        self.create.restype = wintypes.HANDLE
        self.configure = kernel.SetInformationJobObject
        self.configure.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        self.assign = kernel.AssignProcessToJobObject
        self.assign.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        self.terminate = kernel.TerminateJobObject
        self.terminate.argtypes = (wintypes.HANDLE, wintypes.UINT)
        self.close = kernel.CloseHandle
        self.close.argtypes = (wintypes.HANDLE,)
        for func in (self.configure, self.assign, self.terminate, self.close):
            func.restype = wintypes.BOOL

    @classmethod
    def attach(cls, process: subprocess.Popen[str]) -> _WindowsJob | None:
        try:
            process_handle = int(process._handle)
            job = cls()
            job.handle = job.create(None, None)
            if not job.handle:
                return None
            attached = False
            try:
                limits = _JobExtendedLimits()
                limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                attached = bool(job.configure(job.handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                              ctypes.byref(limits), ctypes.sizeof(limits))
                                and job.assign(job.handle, process_handle))
                return job if attached else None
            finally:
                if not attached:
                    job.close(job.handle)
        except (AttributeError, OSError):
            return None

    def release(self, *, terminate: bool) -> bool:
        terminated = closed = False
        try:
            terminated = not terminate or bool(self.terminate(self.handle, 1))
        except OSError:
            pass
        finally:
            try:
                closed = bool(self.close(self.handle))
            except OSError:
                pass
        return terminated and closed


def _stop_process(process: subprocess.Popen[str], *, tree: bool, windows_job: _WindowsJob | None = None) -> None:
    job_stopped = windows_job is not None and windows_job.release(terminate=tree)
    if tree and not job_stopped:
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                               capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=2)
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
    except OSError:
        pass


def _windows_resume_process():
    try:
        resume = ctypes.windll.ntdll.NtResumeProcess
    except (AttributeError, OSError):
        return None
    resume.argtypes = (wintypes.HANDLE,)
    resume.restype = wintypes.LONG  # NTSTATUS
    return resume


def _spawn_process(
    cmd: list[str], cwd: str | None, *, encoding: str | None = "utf-8",
) -> tuple[subprocess.Popen[Any], _WindowsJob | None]:
    windows = sys.platform == "win32"
    flags = subprocess.CREATE_NO_WINDOW if windows else 0

    def spawn(creationflags: int) -> subprocess.Popen[Any]:
        return subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding=encoding, errors="replace" if encoding else None,
            creationflags=creationflags, start_new_session=not windows,
        )

    if not windows:
        return spawn(flags), None

    resume = _windows_resume_process()
    if resume is None:
        raise _WindowsLaunchFailure("NtResumeProcess is unavailable. Claude requires a suspended launch on Windows.")
    try:
        process = spawn(flags | _CREATE_SUSPENDED)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise _WindowsLaunchFailure("Could not launch Claude suspended on Windows.") from exc

    windows_job = None
    resumed = False
    try:
        try:
            windows_job = _WindowsJob.attach(process)
        except Exception as exc:
            raise _WindowsLaunchFailure("Could not attach the suspended Claude process to a Windows Job Object.") from exc
        if windows_job is None:
            raise _WindowsLaunchFailure("Could not attach the suspended Claude process to a Windows Job Object.")
        try:
            status = resume(int(process._handle))
        except Exception as exc:
            raise _WindowsLaunchFailure("Could not resume the suspended Claude process.") from exc
        if status != 0:
            raise _WindowsLaunchFailure(f"Could not resume the Claude process (NTSTATUS 0x{status & 0xFFFFFFFF:08X}).")
        resumed = True
        return process, windows_job
    finally:
        if not resumed:
            _stop_process(process, tree=False, windows_job=windows_job)
            if process.stdout is not None:
                process.stdout.close()


class ClaudeCodeClient:
    def __init__(
        self, claude_exe: str | None = None, *, telemetry: TelemetryStore | None = None,
        disable_external_mcps: bool = True,
    ):
        self.claude_exe = claude_exe
        self.telemetry = telemetry if telemetry is not None else TelemetryStore()
        self.disable_external_mcps = disable_external_mcps
        self._config_lock = threading.Lock()
        self._temp_config: tempfile.TemporaryDirectory[str] | None = None
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._jobs: dict[str, _Job] = {}
        self._closed = False

    def list_models(self) -> dict[str, Any]:
        settings = read_claude_settings()
        return {
            "default_model": "sonnet", "efforts": list(EFFORTS),
            "models": [
                {"alias": alias, "name": alias.title(), "model": alias, **{
                    k: v for k, v in settings["aliases"].get(alias, {}).items() if v is not None
                }} for alias in MODEL_ALIASES
            ],
            **settings,
        }

    def doctor(self) -> dict[str, Any]:
        exe, raw_override = (self.claude_exe, None) if self.claude_exe else _discover_claude_exe()
        version = None
        version_error = None
        if exe:
            try:
                self._check_executable(exe)
                # Keep CRLF intact until the version output has been redacted.
                process, windows_job = _spawn_process([exe, "--version"], None, encoding=None)
                try:
                    stdout, _ = process.communicate(timeout=10)
                    returncode = process.returncode
                finally:
                    try:
                        _stop_process(process, tree=windows_job is not None or process.poll() is None,
                                      windows_job=windows_job)
                    finally:
                        if process.stdout is not None:
                            process.stdout.close()
                if isinstance(stdout, bytes):
                    stdout = stdout.decode("utf-8", errors="surrogateescape")
                first_word = redact_secrets(stdout).split(maxsplit=1)
                if returncode == 0 and first_word and _VERSION.fullmatch(first_word[0]):
                    version = first_word[0]
                else:
                    version_error = "Claude --version did not return a recognized version."
            except (OSError, ValueError, subprocess.SubprocessError, _CallFailure):
                version_error = "Could not run Claude --version."
        else:
            version_error = "Claude executable not found. Set CLAUDE_BIN or add Claude to PATH."
        return redact_payload({
            "ok": bool(exe), "claude_exe": _display_value(raw_override, exe) if exe else None,
            "claude_version": version, "version_error": version_error,
            "settings": read_claude_settings(), "telemetry_path": str(self.telemetry.path),
            "active_path": str(self.telemetry.active_path), "disable_external_mcps": self.disable_external_mcps,
        })

    @staticmethod
    def _check_executable(exe: str) -> None:
        if sys.platform == "win32" and Path(exe).suffix.lower() in {".cmd", ".bat", ".ps1"}:
            raise _CallFailure("A shell shim cannot safely accept prompts. Set CLAUDE_BIN to the native claude.exe.")

    def _empty_config(self) -> Path:
        with self._config_lock:
            config = Path.home() / CONFIG_DIR / "claude-mcp-empty-mcp.json"
            if self._temp_config is not None:
                config = Path(self._temp_config.name) / config.name
            try:
                if json.loads(config.read_text(encoding="utf-8")) == {"mcpServers": {}}:
                    return config
            except (OSError, ValueError, RecursionError):
                pass
            try:
                atomic_write(config, '{"mcpServers": {}}\n')
            except OSError:
                if self._temp_config is None:
                    self._temp_config = tempfile.TemporaryDirectory(prefix="claude-mcp-")
                config = Path(self._temp_config.name) / config.name
                atomic_write(config, '{"mcpServers": {}}\n')
            return config

    def _build_command(
        self, exe: str, prompt: str, model: str, effort: str | None, permission_mode: str,
        session_id: str | None, new_id: str, enable_plugins: bool,
    ) -> list[str]:
        cmd = [exe, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--model", model, "--permission-mode", permission_mode]
        if not enable_plugins:
            cmd.append("--disable-slash-commands")
        if effort:
            cmd.extend(("--effort", effort))
        if self.disable_external_mcps:
            cmd.extend(("--strict-mcp-config", "--mcp-config", str(self._empty_config())))
        cmd.extend(("--resume", session_id) if session_id else ("--session-id", new_id))
        return [*cmd, "--", prompt]

    @staticmethod
    def _validate(
        prompt: str, cwd: str | None, model: str | None, effort: str | None,
        permission_mode: str, session_id: str | None, timeout_sec: float,
    ) -> tuple[str, str, float, str, str]:
        if not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt:
            raise ValueError("prompt must be a non-empty string without NUL characters.")
        if model is not None and not isinstance(model, str):
            raise ValueError("model must be a string.")
        raw_model = model
        model = (model or "").strip() or "sonnet"
        if model.startswith("-") or "\0" in model:
            raise ValueError("Invalid model.")
        if effort is not None and effort not in EFFORTS:
            raise ValueError("Unsupported effort.")
        if permission_mode not in PERMISSION_MODES:
            raise ValueError("Unsupported permission_mode.")
        if session_id is not None and (
            not isinstance(session_id, str) or not session_id.strip() or session_id.startswith("-") or "\0" in session_id
        ):
            raise ValueError("Invalid session_id.")
        try:
            timeout = float(timeout_sec) if _finite(timeout_sec) else 0
        except OverflowError:
            timeout = 0
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout_sec must be a positive finite number.")
        try:
            workspace = Path(cwd if cwd is not None else ".").expanduser().resolve()
            if not workspace.is_dir() or cwd == "":
                raise ValueError("cwd must point to an existing directory.")
        except (OSError, RuntimeError, TypeError) as exc:
            raise ValueError("cwd must point to an existing directory.") from exc
        return str(workspace), model, timeout, _display_value(cwd, str(workspace)), _display_value(raw_model, model)

    def _step(self, call_id: str, kind: str, label: str, job: _Job | None) -> None:
        self.telemetry.record_step(call_id, kind, label)
        if job:
            with job.lock:
                job.stage, job.progress_note = redact_secrets(kind), redact_secrets(label)

    def _event(self, line: str, state: _Stream, call_id: str, job: _Job | None) -> None:
        try:
            obj = _object(json.loads(line, parse_constant=lambda _: None))
        except (ValueError, RecursionError):
            return
        event_type = obj.get("type")
        if event_type == "system" and obj.get("subtype") == "init":
            state.initialized = True
            state.session_id = _text(obj.get("session_id")) or state.session_id
            state.model = _clean_display(obj.get("model")) or state.model
            self.telemetry.update_call(call_id, session_id=_clean_display(state.session_id), model=state.model)
            self._step(call_id, "running", "Claude session initialized", job)
        elif event_type == "stream_event":
            event = _object(obj.get("event"))
            if event.get("type") == "content_block_delta":
                delta = _object(event.get("delta"))
                if delta.get("type") == "thinking_delta":
                    self.telemetry.append_stream(call_id, "reasoning", _text(delta.get("thinking")))
                elif delta.get("type") == "text_delta":
                    self.telemetry.append_stream(call_id, "output", _text(delta.get("text")))
        elif event_type in ("assistant", "user"):
            content = _object(obj.get("message")).get("content")
            message_text = []
            for block in content if isinstance(content, list) else ():
                block = _object(block)
                kind = block.get("type")
                if event_type == "user":
                    if kind == "tool_result":
                        self._append_tool_result(call_id, block, _object(obj.get("tool_use_result")))
                elif kind in ("thinking", "redacted_thinking"):
                    self._step(call_id, "thinking", "Thinking", job)
                elif kind == "tool_use":
                    name = _clean_display(block.get("name"))[:80] or "Tool"
                    if name == "Bash" and (command := _text(_object(block.get("input")).get("command"))):
                        self.telemetry.append_stream(call_id, "command", _with_line_ending(f"$ {command}"))
                    self._step(call_id, _TOOLS.get(name, "tool"), name, job)
                elif kind == "text" and (text := _text(block.get("text"))):
                    message_text.append(text)
            if message_text:
                state.text.append("".join(message_text))
        elif event_type == "result":
            state.session_id = _text(obj.get("session_id")) or state.session_id
            state.result = obj

    def _append_tool_result(self, call_id: str, block: dict[str, Any], result: dict[str, Any]) -> None:
        content = block.get("content")
        if isinstance(content, list):
            snippet = "".join(_text(_object(item).get("text")) for item in content)
        else:
            snippet = _text(content)
        snippet = snippet or _text(_object(content).get("stdout")) or _text(result.get("stdout"))
        if snippet:
            self.telemetry.append_stream(call_id, "command", _with_line_ending(snippet))

    def _stream(
        self, cmd: list[str], cwd: str, deadline: float, state: _Stream,
        call_id: str, job: _Job | None, cancel: threading.Event | None,
    ) -> int:
        def remaining() -> float:
            if cancel is not None and cancel.is_set():
                raise _Cancelled
            time_left = deadline - time.monotonic()
            if time_left <= 0:
                raise _CallFailure("Claude call timed out.")
            return min(0.1, time_left)

        remaining()
        process, windows_job = _spawn_process(cmd, cwd)
        lines: Queue[str | None] = Queue(maxsize=256)
        stop = threading.Event()
        assert process.stdout is not None
        reader = threading.Thread(target=_read_stdout, args=(process.stdout, lines, stop), daemon=True)
        interrupted = False
        try:
            reader.start()
            while True:
                try:
                    line = lines.get(timeout=remaining())
                except Empty:
                    # A child tool may have inherited the pipe after Claude exited.
                    code = process.poll()
                    if code is not None and (state.result is not None or code != 0):
                        return code
                    continue
                if line is None:
                    break
                self._event(line, state, call_id, job)
            while True:
                try:
                    return process.wait(timeout=remaining())
                except subprocess.TimeoutExpired:
                    continue
        except (_Cancelled, _CallFailure):
            interrupted = True
            raise
        finally:
            stop.set()
            _stop_process(process, tree=interrupted or process.poll() is None, windows_job=windows_job)
            if reader.ident is not None:
                reader.join(timeout=0.2)
            else:
                process.stdout.close()

    def _execute(
        self, tool: str, prompt: str, cwd: str, model: str, effort: str | None,
        permission_mode: str, session_id: str | None, timeout_sec: float, job: _Job | None = None,
        cancel: threading.Event | None = None, *, display_cwd: str, display_model: str, enable_plugins: bool = False,
    ) -> dict[str, Any]:
        cancel = job.cancel if job else cancel
        start = time.monotonic()
        state = _Stream(session_id or str(uuid.uuid4()), display_model)
        call_id = self.telemetry.start_call(
            tool=tool, cwd=display_cwd, model=display_model, effort=effort, permission_mode=permission_mode,
            prompt=prompt, session_id=session_id, job_id=job.id if job else None,
        )
        status, error, exit_code = "failed", None, None
        changed_files, diff_stat = [], ""
        before = None
        try:
            if cancel is not None and cancel.is_set():
                raise _Cancelled
            exe = self.claude_exe or find_claude_exe()
            if not exe:
                raise _CallFailure("Claude executable not found. Set CLAUDE_BIN or add Claude to PATH.")
            self._check_executable(exe)
            command = self._build_command(
                exe, prompt, model, effort, permission_mode, session_id, state.session_id, enable_plugins,
            )
            if tool != "claude_ask":
                before = get_git_status_map(cwd)
            exit_code = self._stream(command, cwd, start + timeout_sec, state, call_id, job, cancel)
            if state.result and state.result.get("is_error"):
                raise _CallFailure("Claude reported an error.")
            if exit_code:
                raise _CallFailure(f"Claude exited with code {exit_code}.")
            if state.result is None and not state.text:
                raise _CallFailure("Claude returned no result or assistant text.")
            status = "completed"
        except _Cancelled:
            status, error = "cancelled", "Claude call cancelled."
        except _CallFailure as exc:
            error = str(exc)
        except (OSError, ValueError, subprocess.SubprocessError):
            error = "Could not start or communicate with Claude."
        except Exception:
            error = "Unexpected error while running Claude."

        if tool != "claude_ask":
            after = get_git_status_map(cwd) if before is not None and not (cancel and cancel.is_set()) else None
            changed_files, diff_stat = compute_git_delta(before, after, cwd)
        raw = state.result or {}
        text = _clean_display(raw.get("result")) or _clean_display("".join(map(_with_line_ending, state.text)))
        model_usage = {
            key: {k: v for k, v in values.items() if _finite(v)}
            for key, values in _object(raw.get("modelUsage")).items() if isinstance(values, dict)
        }
        usage = _object(raw.get("usage")).copy()
        for key, camel in _USAGE_FIELDS.items():
            if type(usage.get(key)) is not int:
                usage[key] = sum(v[camel] for v in model_usage.values() if type(v.get(camel)) is int)
        cost = raw.get("total_cost_usd")
        cost = cost if _finite(cost) and cost >= 0 else None
        duration = raw.get("duration_ms")
        if type(duration) is not int or duration < 0:
            duration = int((time.monotonic() - start) * 1000)
        observed_id = state.session_id if state.initialized or state.result is not None or session_id else None
        display_id = _clean_display(observed_id) if observed_id is not None else None
        if observed_id and (state.initialized or status == "completed"):
            with self._lock:
                session_key = strip_watermarks(observed_id).strip()
                self._sessions[session_key] = {
                    "session_id": display_id, "model": state.model, "cwd": display_cwd, "updated_at": local_timestamp(),
                }

        with job.lock if job else nullcontext():
            if cancel is not None and cancel.is_set():
                status, error = "cancelled", "Claude call cancelled."
            if error is not None:
                error = redact_secrets(error)
            self.telemetry.update_call(call_id, session_id=display_id, model=state.model)
            record = self.telemetry.finish_call(
                call_id, status=status, duration_ms=duration, cost_usd=cost, usage=usage,
                summary_preview=text, changed_files=changed_files, diff_stat=diff_stat, error=error,
            )
            result = {
                "status": status, "is_error": status != "completed", "result": text, "error": error,
                "call_id": call_id, "session_id": display_id, "model": state.model, "duration_ms": duration,
                "exit_code": exit_code, "cost_usd": cost, "token_usage": token_usage(usage),
                "model_usage": redact_payload(model_usage, keys=True),
                "steps": record["steps"], "changed_files": record["changed_files"],
                "diff_stat": redact_secrets(diff_stat).strip(),
            }
            if job:
                job.status, job.result = status, result
            return result

    def ask(
        self, prompt: str, model: str = "sonnet", effort: str | None = "medium",
        session_id: str | None = None, cwd: str | None = None, timeout_sec: float = 600, enable_plugins: bool = False,
        *, _cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        cwd, model, timeout_sec, display_cwd, display_model = self._validate(prompt, cwd, model, effort, "plan", session_id, timeout_sec)
        return self._execute("claude_ask", prompt, cwd, model, effort, "plan", session_id, timeout_sec,
                             cancel=_cancel_event, display_cwd=display_cwd, display_model=display_model,
                             enable_plugins=enable_plugins)

    def run_task(
        self, prompt: str, cwd: str, model: str = "sonnet", effort: str | None = "medium",
        permission_mode: str = "acceptEdits", session_id: str | None = None, timeout_sec: float = 900, enable_plugins: bool = False,
        *, _cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        cwd, model, timeout_sec, display_cwd, display_model = self._validate(prompt, cwd, model, effort, permission_mode, session_id, timeout_sec)
        return self._execute("claude_run_task", prompt, cwd, model, effort, permission_mode, session_id, timeout_sec,
                             cancel=_cancel_event, display_cwd=display_cwd, display_model=display_model,
                             enable_plugins=enable_plugins)

    def start_task(
        self, prompt: str, cwd: str, model: str = "sonnet", effort: str | None = "high",
        permission_mode: str = "acceptEdits", session_id: str | None = None, timeout_sec: float = 1800, enable_plugins: bool = False,
    ) -> dict[str, Any]:
        cwd, model, timeout_sec, display_cwd, display_model = self._validate(prompt, cwd, model, effort, permission_mode, session_id, timeout_sec)
        job = _Job(uuid.uuid4().hex)

        def run() -> None:
            try:
                with job.lock:
                    if not job.cancel.is_set():
                        job.status = "running"
                self._execute("claude_start_task", prompt, cwd, model, effort, permission_mode, session_id, timeout_sec,
                              job, display_cwd=display_cwd, display_model=display_model, enable_plugins=enable_plugins)
            except Exception:
                with job.lock:
                    job.status = "cancelled" if job.cancel.is_set() else "failed"
                    error = "Claude call cancelled." if job.status == "cancelled" else "Unexpected error while running Claude."
                    job.result = {"status": job.status, "is_error": True, "result": "", "error": error}
            finally:
                job.done.set()

        job.thread = threading.Thread(target=run, name=f"claude-task-{job.id[:8]}", daemon=True)
        with self._lock:
            if self._closed:
                raise RuntimeError("Claude client is closed.")
            self._jobs[job.id] = job
            try:
                job.thread.start()
            except RuntimeError:
                self._jobs.pop(job.id)
                raise
        return {"job_id": job.id, "status": "queued"}

    def _get_job(self, job_id: str) -> _Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if not job:
            raise ValueError("Unknown job_id.")
        return job

    def task_status(self, job_id: str, wait_sec: float = 0) -> dict[str, Any]:
        job = self._get_job(job_id)
        if wait_sec > 0:
            with job.lock:
                running = job.status == "running"
            if running:
                job.done.wait(min(wait_sec, float(MAX_STATUS_WAIT_SEC)))
        with job.lock:
            snapshot = {"job_id": job.id, "status": job.status, "stage": job.stage, "progress_note": job.progress_note}
            if job.result is not None:
                snapshot["result"] = deepcopy(job.result)
                snapshot["is_error"] = job.status == "failed"
            return snapshot

    def cancel_task(self, job_id: str) -> dict[str, Any]:
        job = self._get_job(job_id)
        with job.lock:
            if job.result is not None:
                return {"job_id": job.id, "status": job.status, "cancel_requested": False}
            job.cancel.set()
            job.status = "cancelling"
            return {"job_id": job.id, "status": job.status, "cancel_requested": True}

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return sorted((entry.copy() for entry in self._sessions.values()), key=lambda e: e["updated_at"], reverse=True)

    def clear_session(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def manage_sessions(self, action: str = "list", session_id: str | None = None) -> dict[str, Any]:
        if action == "list":
            return {"sessions": self.list_sessions()}
        if action == "clear" and session_id:
            return {"session_id": redact_secrets(session_id), "cleared": self.clear_session(session_id)}
        raise ValueError("action must be 'list' or 'clear'; 'clear' requires session_id.")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel.set()
        deadline = time.monotonic() + 5
        for job in jobs:
            if job.thread is not None:
                job.thread.join(timeout=max(0, deadline - time.monotonic()))
        with self._config_lock:
            if self._temp_config is not None:
                self._temp_config.cleanup()
                self._temp_config = None
