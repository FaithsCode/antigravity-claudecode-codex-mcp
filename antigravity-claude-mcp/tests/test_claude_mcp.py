from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid

from claude_mcp import ClaudeCodeClient, TelemetryStore, __version__, compute_git_delta
from claude_mcp import find_claude_exe, get_git_status_map, read_claude_settings
from claude_mcp.client import _CREATE_SUSPENDED, _CallFailure, _WindowsJob, _spawn_process
from claude_mcp.discovery import redact_secrets
from claude_mcp.telemetry import _file_lock, atomic_write
import run_server


ROOT = Path(__file__).resolve().parents[1]
EXE = "test-claude.exe"


class TempWorkspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()


class DiscoveryTests(TempWorkspace):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("claude_mcp.discovery.Path.home", return_value=self.root))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.settings = self.root / ".claude/settings.json"
        self.settings.parent.mkdir()

    def test_allowed_metadata_and_no_secrets(self):
        self.settings.write_text(json.dumps({
            "model": "haiku", "apiKeyHelper": "top-secret-command",
            "env": {
                "ANTHROPIC_AUTH_TOKEN": "alpha-private-token",
                "ANTHROPIC_API_KEY": "beta-private-key",
                "ANTHROPIC_BASE_URL": "https://user:password@example.org:444/v1?token=query-token#fragment",
                "CLAUDE_CODE_SUBAGENT_MODEL": "claude-subagent",
                "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME": "Sonnet Custom",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "proxy/sonnet",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "alpha-private-token",
                "ANTHROPIC_DEFAULT_FABLE_MODEL": "proxy/fable",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "env-private-key",
            },
        }), encoding="utf-8-sig")
        with patch.dict(os.environ, {"PROVIDER_API_KEY": "env-private-key"}):
            result = read_claude_settings()
        self.assertEqual(result, {
            "base_url": "https://example.org:444/v1", "top_model": "haiku",
            "subagent_model": "claude-subagent", "aliases": {
                "sonnet": {"name": "Sonnet Custom", "model": "proxy/sonnet"},
                "fable": {"name": None, "model": "proxy/fable"},
            },
        })

    def test_secret_in_url_path_and_model(self):
        self.settings.write_text(json.dumps({
            "model": "sk-ant-abcdefgh1234567",
            "env": {"ANTHROPIC_AUTH_TOKEN": "private-value",
                    "ANTHROPIC_BASE_URL": "https://example.org/%70rivate-value"},
        }))
        self.assertIsNone(read_claude_settings()["base_url"])
        self.assertIsNone(read_claude_settings()["top_model"])

    def test_invalid_missing_and_nonobject_settings(self):
        empty = {"base_url": None, "top_model": None, "subagent_model": None, "aliases": {}}
        self.assertEqual(read_claude_settings(), empty)
        for content in ('{bad json', '["haiku"]', '{"env": 42}', '{"env":{"ANTHROPIC_BASE_URL":"https://[broken"}}'):
            with self.subTest(content=content):
                self.settings.write_text(content, encoding="utf-8")
                self.assertEqual(read_claude_settings(), empty)

    def test_redact_configured_credentials_and_common_patterns(self):
        self.settings.write_text('{"env":{"ANTHROPIC_AUTH_TOKEN":"settings-token"}}', encoding="utf-8")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "environment-key"}):
            self.assertEqual(redact_secrets("environment-key settings-token sk-ant-abcDEF123_- bearer a.b_c-D123456789"),
                             "[REDACTED] [REDACTED] [REDACTED] [REDACTED]")
            self.settings.write_text('{"env":{"ANTHROPIC_AUTH_TOKEN":"rotated-settings-token"}}', encoding="utf-8")
            self.assertEqual(redact_secrets("rotated-settings-token"), "[REDACTED]")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "prefix:sk-ant-abc"}):
            self.assertEqual(redact_secrets("prefix:sk-ant-abcDEF123_-"), "[REDACTED]")
        token = "abcdefghijklmnopqrstuv/xyz"
        self.settings.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": token}}), encoding="utf-8")
        self.assertIn(redact_secrets(f"Bearer {token}"), ("Bearer [REDACTED]", "[REDACTED]"))

    def test_redact_configured_secret_starting_with_redaction_marker(self):
        secret = "[REDACTED]still-a-secret"
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret, "ANTHROPIC_AUTH_TOKEN": "[REDACTED]"}):
            self.assertEqual(redact_secrets(f"{secret} [REDACTED] after"), "[REDACTED] [REDACTED] after")

    def test_exe_lookup_priority(self):
        relative = "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        native = self.root / "AppData/Roaming/npm" / relative
        native.parent.mkdir(parents=True)
        native.touch()
        explicit = self.root / "custom claude.exe"
        explicit.touch()
        shim = self.root / "bin/claude.cmd"
        sibling = shim.parent / relative
        sibling.parent.mkdir(parents=True)
        sibling.touch()
        with patch("claude_mcp.discovery.shutil.which") as which:
            with patch.dict(os.environ, {"CLAUDE_BIN": f'"{explicit}"'}):
                self.assertEqual(find_claude_exe(), str(explicit))
            self.assertEqual(find_claude_exe(), str(native))
            which.assert_not_called()
            native.unlink()
            which.side_effect = {"claude.exe": "path-claude.exe"}.get
            self.assertEqual(find_claude_exe(), "path-claude.exe")
            which.side_effect = {"claude.ps1": str(self.root / "unrelated/claude.ps1"), "claude.cmd": str(shim)}.get
            self.assertEqual(find_claude_exe(), str(sibling))
            which.side_effect = {"claude": "/local/bin/claude"}.get
            self.assertEqual(find_claude_exe(), "/local/bin/claude")
            which.side_effect = {}.get
            self.assertIsNone(find_claude_exe())


class TelemetryTests(TempWorkspace):
    def setUp(self):
        super().setUp()
        self.history = self.root / "logs/history.jsonl"
        self.active = self.root / "live/active.json"
        overrides = {"CLAUDE_TELEMETRY_FILE": str(self.history), "CLAUDE_ACTIVE_FILE": str(self.active)}
        self.enterContext(patch.dict(os.environ, overrides))
        self.store = TelemetryStore()

    def start(self, store=None, prompt="p" * 300):
        return (store or self.store).start_call(tool="claude_ask", model="sonnet", effort="medium",
            permission_mode="plan", cwd=str(self.root), prompt=prompt, session_id="uuid", job_id="job")

    def test_lifecycle_and_persistence(self):
        first, second = self.start(), self.start()
        self.assertEqual(self.store.path, self.history)
        for i in range(10):
            self.store.record_step(first, "reading", str(i))
        active = json.loads(self.active.read_text(encoding="utf-8"))
        self.assertEqual([x["call_id"] for x in active["active"]], [first, second])
        self.assertEqual(active["active"][0]["stage"], "reading")
        self.assertIsNotNone(datetime.fromisoformat(active["updated_at"]).utcoffset())
        record = self.store.finish_call(first, status="completed", duration_ms=20, cost_usd=0.25,
                                        usage={"input_tokens": 9, "cache_read_input_tokens": 3, "thinking_tokens": 5},
                                        summary_preview="s" * 999, diff_stat="d" * 1800)
        self.assertEqual(set(record), {
            "call_id", "job_id", "timestamp", "date", "tool", "status", "model", "effort", "permission_mode",
            "cwd", "session_id", "duration_ms", "cost_usd", "token_usage", "prompt_preview", "summary_preview",
            "steps", "changed_files", "diff_stat", "error",
        })
        self.assertEqual(record["date"], record["timestamp"][:10])
        self.assertEqual((len(record["prompt_preview"]), len(record["summary_preview"]), len(record["diff_stat"])), (240, 600, 1500))
        self.assertEqual([x["label"] for x in record["steps"]], list(map(str, range(2, 10))))
        self.assertEqual(record["token_usage"]["total_tokens"], 12)
        self.assertEqual(json.loads(self.active.read_text())["active"][0]["call_id"], second)
        self.store.finish_call(second, status="cancelled", duration_ms=0)
        self.assertEqual(json.loads(self.active.read_text())["active"], [])
        self.assertEqual(TelemetryStore().read_records()[0], record)
        self.assertEqual(set(self.active.parent.iterdir()), {self.active, self.active.with_suffix(".json.lock")})

    def test_two_stores_keep_foreign_entries_when_finishing(self):
        other = TelemetryStore(self.history, self.active)
        first, second = self.start(), self.start(other)
        entries = json.loads(self.active.read_text(encoding="utf-8"))["active"]
        self.assertEqual({entry["call_id"] for entry in entries}, {first, second})
        self.assertEqual({entry["pid"] for entry in entries}, {os.getpid()})
        self.assertEqual(len({entry["owner_id"] for entry in entries}), 2)
        other.finish_call(second, status="completed", duration_ms=1)
        entries = json.loads(self.active.read_text(encoding="utf-8"))["active"]
        self.assertEqual([entry["call_id"] for entry in entries], [first])
        self.store.finish_call(first, status="completed", duration_ms=1)
        self.assertEqual(json.loads(self.active.read_text())["active"], [])

    def test_retries_contended_snapshot_and_history(self):
        other = TelemetryStore(self.history, self.active)
        first, second = self.start(), self.start(other)
        self.store.finish_call(first, status="completed", duration_ms=1)
        other.TRIM_THRESHOLD = 1
        other.MAX_RECORDS = 2
        with _file_lock(self.active), _file_lock(self.history):
            other.finish_call(second, status="completed", duration_ms=1)
            self.assertEqual([entry["call_id"] for entry in self.store.read_records()], [first])
            self.assertEqual(len(json.loads(self.active.read_text())["active"]), 1)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if not json.loads(self.active.read_text())["active"] and len(self.store.read_records()) == 2:
                break
            time.sleep(0.01)
        # Visible history can precede the retry worker closing its Windows lock file.
        with other._lock:
            self.assertEqual(json.loads(self.active.read_text())["active"], [])
            self.assertEqual([entry["call_id"] for entry in self.store.read_records()], [first, second])

    def test_prunes_dead_stale_entries_and_caps_live_entries(self):
        now = datetime.now().astimezone()

        def entry(call_id, age, pid):
            timestamp = (now - timedelta(seconds=age)).isoformat()
            return {"call_id": call_id, "owner_id": "foreign", "pid": pid,
                    "timestamp": timestamp, "updated_at": timestamp}

        atomic_write(self.active, json.dumps({"active": [
            entry("fresh", 60, 0), entry("dead", 1300, 0),
            entry("live", 1300, os.getpid()), entry("expired", 7300, os.getpid()),
        ]}))
        call_id = self.start()
        active = json.loads(self.active.read_text())["active"]
        self.assertEqual({row["call_id"] for row in active}, {"fresh", "live", call_id})

    def test_split_stream_and_telemetry_fields_are_redacted(self):
        secret = "literal-configured-credential"
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": secret}):
            call_id = self.start(prompt=secret)
            for first, last in ((secret[:10], secret[10:]), ("sk-ant-abcd", "efgh0123456789"),
                                ("Bearer abcdef0123456789", ".continued")):
                self.store.append_stream(call_id, "output", first)
                self.store.record_step(call_id, "tool", secret)
                self.assertNotIn(first, self.active.read_text())
                self.store.append_stream(call_id, "output", last + "\n")
                self.store.record_step(call_id, "tool", secret)
                current = json.loads(self.active.read_text())["active"][0]
                self.assertTrue(current["output_stream"].endswith("[REDACTED]\n"))
            self.store.finish_call(call_id, status="failed", duration_ms=1, summary_preview=secret, error=secret)
        record = self.store.read_records()[0]
        for field in ("prompt_preview", "summary_preview", "error"):
            self.assertEqual(record[field], "[REDACTED]")
        self.assertTrue(all(step["label"] == "[REDACTED]" for step in record["steps"]))

    def test_split_bearer_with_slash_in_configured_token(self):
        for prefix in ("abc", "abcdefghijklmnopqrstuv"):
            with self.subTest(prefix=prefix), patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": prefix + "/xyz"}):
                call_id = self.start()
                self.store.append_stream(call_id, "output", f"before Bearer {prefix}")
                self.store.record_step(call_id, "tool", "flush")
                self.assertNotIn(prefix, json.loads(self.active.read_text())["active"][0]["output_stream"])

                self.store.append_stream(call_id, "output", "/xyz after")
                self.store.record_step(call_id, "tool", "flush")
                tail = json.loads(self.active.read_text())["active"][0]["output_stream"]
                self.assertIn(tail, ("before Bearer [REDACTED] after", "before [REDACTED] after"))
                self.store.finish_call(call_id, status="completed", duration_ms=0)
                self.assertNotIn("/xyz", self.history.read_text())

    def test_oversized_bearer_token_is_redacted_before_stream_tail_is_trimmed(self):
        for chunks in (
            ("before Bearer " + "a" * 9200 + " after",),
            ("before Bearer " + "a" * 9001, "b" * 9100, "/xyz after"),
            ("before Bearer " + "a" * 5000, "b" * 5000 + " after"),
            ("before Bearer " + "a" * 9000 + "Bearer ", "b" * 9000, " after"),
        ):
            with self.subTest(chunk_lengths=tuple(map(len, chunks))):
                call_id = self.start()
                for i, chunk in enumerate(chunks):
                    self.store.append_stream(call_id, "output", chunk)
                    self.store.record_step(call_id, "tool", "flush")
                    tail = json.loads(self.active.read_text())["active"][0]["output_stream"]
                    expected = "before [REDACTED]" + (" after" if i == len(chunks) - 1 else "")
                    self.assertEqual(tail, expected)
                self.store.finish_call(call_id, status="completed", duration_ms=0)

    def test_oversized_stream_keeps_clean_tail_after_existing_redaction(self):
        call_id = self.start()
        self.store.append_stream(call_id, "output", "a" * 9200 + " Bearer [REDACTED] after")
        self.store.record_step(call_id, "tool", "flush")
        tail = json.loads(self.active.read_text())["active"][0]["output_stream"]
        self.assertEqual(tail, ("a" * 9200 + " Bearer [REDACTED] after")[-4000:])
        self.store.finish_call(call_id, status="completed", duration_ms=0)

    def test_configured_credential_starts_late_in_split_bearer_token(self):
        prefix, suffix = "late-credential", "/xyz:configured-tail"
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": prefix + suffix}):
            call_id = self.start()
            for chunk, expected in (
                ("before Bearer " + "a" * 5000 + "/~+=", "before [REDACTED]"),
                (prefix, "before [REDACTED]"),
                (suffix + " after", "before [REDACTED] after"),
            ):
                self.store.append_stream(call_id, "output", chunk)
                self.store.record_step(call_id, "tool", "flush")
                tail = json.loads(self.active.read_text())["active"][0]["output_stream"]
                self.assertEqual(tail, expected)
            self.store.finish_call(call_id, status="completed", duration_ms=0)
            self.assertNotIn(suffix, self.history.read_text())

    def test_split_long_configured_secret_starting_with_redaction_marker(self):
        secret = "[REDACTED]" + "long-configured-secret-" * 410
        before = "x " * 8000 + "before "
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret}):
            call_id = self.start()
            for chunk, expected in (
                (before + secret[:9100], before + "[REDACTED]"),
                (secret[9100:] + " after", before + "[REDACTED] after"),
            ):
                self.store.append_stream(call_id, "output", chunk)
                self.store.record_step(call_id, "tool", "flush")
                tail = json.loads(self.active.read_text())["active"][0]["output_stream"]
                self.assertEqual(tail, expected[-4000:])
            self.store.finish_call(call_id, status="completed", duration_ms=0)

    def test_split_configured_secret_with_api_key_substring_after_oversized_output(self):
        before = "x " * 4100 + "before "
        prefix = "configured:sk-ant-0123456789abcdef:"
        suffix = "configured-tail"
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": prefix + suffix}):
            call_id = self.start()
            for chunk, expected in (
                (before + prefix, before + "[REDACTED]"),
                (suffix + " after", before + "[REDACTED] after"),
            ):
                self.store.append_stream(call_id, "output", chunk)
                self.store.record_step(call_id, "tool", "flush")
                tail = json.loads(self.active.read_text())["active"][0]["output_stream"]
                self.assertEqual(tail, expected[-4000:])
            self.store.finish_call(call_id, status="completed", duration_ms=0)

    def test_stream_tail_limits_and_flush_throttling(self):
        def active():
            return json.loads(self.active.read_text())["active"]

        with patch("claude_mcp.telemetry.time") as clock, patch("claude_mcp.telemetry.threading.Timer") as timer:
            clock.monotonic.return_value = 10
            call_id = self.start()
            entry = active()[0]
            self.assertEqual(entry["pool"], "claude_mcp")
            self.assertIsNone(entry["live_tokens"])
            self.assertEqual(entry["elapsed_ms"], 0)
            self.assertIsNotNone(datetime.fromisoformat(entry["updated_at"]).utcoffset())
            self.assertEqual([entry[f"{c}_stream"] for c in ("reasoning", "output", "command")], ["", "", ""])

            clock.monotonic.return_value = 10.125
            with patch("claude_mcp.telemetry.atomic_write", wraps=atomic_write) as write:
                for channel in ("reasoning", "output", "command"):
                    self.store.append_stream(call_id, channel, "a" * 4005)
                    self.store.append_stream(call_id, channel, "bc")
                write.assert_not_called()
                self.assertEqual(timer.call_count, 1)
                self.assertEqual(timer.call_args.args[0], 0.125)
                self.assertEqual(active(), [entry])

                clock.monotonic.return_value = 10.25
                self.store.append_stream(call_id, "output", "d")
                write.assert_called_once()
                entry = active()[0]
                self.assertEqual(entry["elapsed_ms"], 250)
                self.assertEqual(entry["reasoning_stream"], "a" * 3998 + "bc")
                self.assertEqual(entry["output_stream"], "a" * 3997 + "bcd")
                self.assertEqual(entry["command_stream"], "a" * 3998 + "bc")

                self.store.append_stream(call_id, "command", "new")
                self.assertEqual(write.call_count, 1)
                self.store.record_step(call_id, "executing", "Bash")
                self.assertEqual(write.call_count, 2)
                self.assertTrue(active()[0]["command_stream"].endswith("bcnew"))

                self.store.append_stream(call_id, "reasoning", "pending")
                self.store.finish_call(call_id, status="completed", duration_ms=250)
                self.store.append_stream(call_id, "output", "late")
                self.assertEqual(write.call_count, 3)
                self.assertEqual(active(), [])
                self.assertNotIn("pending", self.history.read_text())

    def test_retention_and_bad_lines(self):
        self.store.MAX_RECORDS, self.store.TRIM_THRESHOLD = 2, 3
        first, second, third, fourth = (self.start() for _ in range(4))
        for call_id in (first, second, third, fourth):
            self.store.finish_call(call_id, status="completed", duration_ms=0)
        self.assertEqual(len(self.history.read_text().splitlines()), 2)
        with self.history.open("a", encoding="utf-8") as file:
            file.write("bad json\n[]\n")
        self.assertEqual([r["call_id"] for r in self.store.read_records()], [third, fourth])


def _ndjson(*events):
    return "\n".join(json.dumps(event) for event in events) + "\n"


class FakeProcess:
    def __init__(self, stream, *, returncode=0, stubborn=False):
        self.pid = 1234567
        self._handle = 0x123456789
        self.ended = threading.Event()
        self.stdout = io.StringIO(stream) if returncode is not None else self.blocked_pipe(stream)
        self.returncode = returncode
        self.stubborn = stubborn
        self.terminated = False
        self.killed = False

    @contextmanager
    def blocked_pipe(self, stream):
        def lines():
            yield from io.StringIO(stream)
            self.ended.wait(5)
        yield lines()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None and not self.ended.wait(timeout if not self.stubborn else 0):
            raise subprocess.TimeoutExpired(EXE, timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self.stubborn:
            self.returncode = -15
            self.ended.set()

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.ended.set()


INIT = {"type": "system", "subtype": "init", "session_id": "cli-session", "model": "claude-sonnet-4-6"}
ASSISTANT = {"type": "assistant", "message": {"content": [
    {"type": "thinking", "thinking": "don't store the reasoning"},
    *({"type": "tool_use", "name": name} for name in ("Grep", "Write", "Bash", "Other")),
    {"type": "text", "text": "fallback text"},
]}}
RESULT = {"type": "result", "is_error": False, "duration_ms": 770, "total_cost_usd": 0.012,
          "result": " \ufeffA\u200bB\u200cC\u200dD\u2060E ",
          "usage": {"input_tokens": 100, "cache_creation_input_tokens": 400, "cache_read_input_tokens": 2000,
                    "output_tokens": 50, "server_tool_use": {"web_search_requests": 0}},
          "modelUsage": {INIT["model"]: {"inputTokens": 100, "cacheCreationInputTokens": 400,
                                         "cacheReadInputTokens": 2000, "outputTokens": 50,
                                         "thinkingTokens": 9, "costUSD": 0.012}}}


class ClientTests(TempWorkspace):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("claude_mcp.client.Path.home", return_value=self.root))
        self.popen = self.enterContext(patch("claude_mcp.client.subprocess.Popen"))
        self.resume = Mock(return_value=0)
        self.resume_lookup = self.enterContext(patch("claude_mcp.client._windows_resume_process", return_value=self.resume))
        if sys.platform == "win32":
            self.real_job_attach = _WindowsJob.attach
            job = Mock()
            job.release.return_value = True
            self.job = job
            self.job_attach = self.enterContext(patch.object(_WindowsJob, "attach", return_value=job))
            self.tree_kill = self.enterContext(patch("claude_mcp.client.subprocess.run"))
        else:
            self.tree_kill = self.enterContext(patch("claude_mcp.client.os.killpg"))
        self.git = self.enterContext(patch("claude_mcp.client.get_git_status_map", return_value={}))
        self.delta = self.enterContext(patch("claude_mcp.client.compute_git_delta", return_value=([], "")))
        self.telemetry = TelemetryStore(self.root / "history.jsonl", self.root / "active.json")
        self.client = ClaudeCodeClient(EXE, telemetry=self.telemetry)
        self.addCleanup(self.client.close)

    def until(self, probe, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if result := probe():
                return result
            time.sleep(0.01)
        self.fail("Condition did not become true before the deadline")

    def test_ask_command_and_stream_json(self):
        settings = self.root / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text('{"model":"haiku"}')
        self.popen.return_value = FakeProcess("malformed line\n" + _ndjson(INIT, ASSISTANT, RESULT))
        response = self.client.ask("--not-a-flag", model=" ", cwd=str(self.root))
        args, kwargs = self.popen.call_args
        cmd = args[0]
        self.assertEqual(cmd[:10], [EXE, "-p", "--output-format", "stream-json", "--verbose",
                                   "--include-partial-messages", "--model", "sonnet", "--permission-mode", "plan"])
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertNotIn("--bare", cmd)
        self.assertEqual(cmd[-2:], ["--", "--not-a-flag"])
        self.assertEqual(json.loads(Path(cmd[cmd.index("--mcp-config") + 1]).read_text()), {"mcpServers": {}})
        uuid.UUID(cmd[cmd.index("--session-id") + 1])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["creationflags"],
                         subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED if sys.platform == "win32" else 0)
        self.assertEqual(response["result"], "ABCDE")
        self.assertEqual(response["session_id"], "cli-session")
        self.assertEqual(response["model"], INIT["model"])
        self.assertEqual(response["duration_ms"], 770)
        self.assertEqual(response["cost_usd"], 0.012)
        self.assertEqual(response["token_usage"], {"input_tokens": 100, "cache_creation_input_tokens": 400,
                                                   "cache_read_input_tokens": 2000, "output_tokens": 50,
                                                   "thinking_tokens": 9, "total_tokens": 2550})
        self.assertEqual(response["model_usage"], RESULT["modelUsage"])
        self.assertEqual([s["kind"] for s in response["steps"]], ["running", "thinking", "reading", "coding", "executing", "tool"])
        self.assertNotIn("don't store the reasoning", self.telemetry.path.read_text())
        self.assertEqual(self.client.list_models()["default_model"], "sonnet")
        self.git.assert_not_called()

    def test_slash_commands_disabled_by_default_and_enabled_on_request(self):
        for tool in ("ask", "run_task", "start_task"):
            for options in ({}, {"enable_plugins": True}):
                with self.subTest(tool=tool, options=options):
                    self.popen.reset_mock()
                    self.popen.return_value = FakeProcess(_ndjson(INIT, RESULT))
                    response = run_server.handle_message(self.client, {"method": "tools/call", "params": {
                        "name": f"claude_{tool}",
                        "arguments": {"prompt": "work", "cwd": str(self.root), **options},
                    }})["structuredContent"]
                    if tool == "start_task":
                        job = self.client._get_job(response["job_id"])
                        self.assertTrue(job.done.wait(4))
                        response = self.client.task_status(job.id)
                    self.assertEqual(response["status"], "completed")
                    self.assertEqual("--disable-slash-commands" in self.popen.call_args.args[0], not options)

    def test_tool_result_redacts_credential_across_lines(self):
        first = "prefix:sk-ant-abcDEF123_-"
        suffix = "private-second-line-suffix"
        for ending, supplied in (("\n", ""), ("\n", "\n"), ("\r\n", "\r\n"), ("\r", "\r")):
            with self.subTest(ending=ending, supplied=supplied), patch.dict(
                os.environ, {"ANTHROPIC_AUTH_TOKEN": first + ending + suffix},
            ):
                call_id = self.telemetry.start_call(
                    tool="ask", model="sonnet", effort=None, permission_mode="plan",
                    cwd=str(self.root), prompt="test tool output",
                )
                self.client._append_tool_result(call_id, {"content": f"before\n{first}{supplied}"}, {})
                self.client._append_tool_result(call_id, {"content": f"{suffix}\nafter"}, {})
                self.telemetry.record_step(call_id, "tool", "flush")
                snapshot = json.loads(self.telemetry.active_path.read_text())
                self.assertEqual(snapshot["active"][0]["command_stream"], "before\n[REDACTED]\nafter\n")
                self.telemetry.finish_call(call_id, status="completed", duration_ms=0)

    def test_tool_result_redacts_credential_split_midline_across_text_blocks(self):
        secret = "private-first-line\nprivate-second-line"
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": secret}):
            call_id = self.telemetry.start_call(
                tool="ask", model="sonnet", effort=None, permission_mode="plan",
                cwd=str(self.root), prompt="test tool output",
            )
            self.client._append_tool_result(call_id, {"content": [
                {"type": "text", "text": "before\nprivate-first-line\nprivate-sec"},
                {"type": "text", "text": "ond-line\nafter"},
            ]}, {})
            self.telemetry.record_step(call_id, "tool", "flush")
            snapshot = json.loads(self.telemetry.active_path.read_text())
            self.assertEqual(snapshot["active"][0]["command_stream"], "before\n[REDACTED]\nafter\n")

    def test_changed_filename_is_redacted_in_history_and_mcp(self):
        secret = "private-filename-canary"
        self.popen.return_value = FakeProcess(_ndjson(INIT, RESULT))
        self.delta.return_value = ([{"path": f"src/{secret}.txt", "status": "M"}], f" {secret}.txt | 1 +\n")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret}):
            response = run_server.handle_message(self.client, {
                "method": "tools/call", "params": {"name": "claude_run_task",
                                                   "arguments": {"prompt": "edit", "cwd": str(self.root)}},
            })
            history = json.loads(self.telemetry.path.read_text(encoding="utf-8"))
            for data in (response["structuredContent"], history):
                self.assertEqual(data["changed_files"], [{"path": "src/[REDACTED].txt", "status": "M"}])
                self.assertEqual(data["diff_stat"], "[REDACTED].txt | 1 +")
            self.assertNotIn(secret, json.dumps(response))
            self.assertNotIn(secret, self.telemetry.active_path.read_text(encoding="utf-8"))

    def test_redaction_precedes_output_formatting_across_surfaces(self):
        marker = "[REDACTED]"
        secret = "first-canary\u200b\r\n second-canary"
        summary_prefix = "s" * 589
        prompt_prefix = "p" * 229
        diff_prefix = "d" * 1489
        self.delta.return_value = ([{"path": f"src/{secret}.txt", "status": "M"}], diff_prefix + secret)
        active = {}

        def stream(_command, _cwd, _deadline, state, call_id, job, _cancel):
            events = (
                {**INIT, "model": secret, "session_id": secret},
                {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {
                    "type": "thinking_delta", "thinking": secret}}},
                {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {
                    "type": "text_delta", "text": secret}}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": secret}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": secret}]}},
                {**RESULT, "session_id": secret, "result": summary_prefix + secret,
                 "modelUsage": {secret: {"inputTokens": 1}}},
            )
            for event in events:
                self.client._event(json.dumps(event), state, call_id, job)
            active.update(json.loads(self.telemetry.active_path.read_text(encoding="utf-8"))["active"][0])
            raise _CallFailure(secret)

        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": secret}), patch.object(
            self.client, "_stream", side_effect=stream,
        ):
            response = run_server.handle_message(self.client, {
                "method": "tools/call", "params": {"name": "claude_run_task",
                    "arguments": {"prompt": prompt_prefix + secret, "cwd": str(self.root)}},
            })
            history_text = self.telemetry.path.read_text(encoding="utf-8")
            history = json.loads(history_text)
            data = response["structuredContent"]
            self.client.claude_exe = f"path/{secret}/claude.exe"
            with patch("claude_mcp.client._spawn_process", side_effect=OSError):
                doctor = self.client.doctor()
                with patch("run_server.ClaudeCodeClient", return_value=self.client), patch(
                    "sys.stdout", new_callable=io.StringIO,
                ) as stdout:
                    self.assertEqual(run_server.main(["--doctor"]), 0)
                    doctor_text = stdout.getvalue()

        for field, actual, expected in (
            ("active prompt_preview", active["prompt_preview"], prompt_prefix + marker),
            ("active reasoning_stream", active["reasoning_stream"], marker),
            ("active output_stream", active["output_stream"], marker),
            ("active command_stream", active["command_stream"], marker + "\n"),
            ("active stage label", active["progress_note"], marker),
            ("active model", active["model"], marker),
            ("active session", active["session_id"], marker),
            ("history steps", history["steps"][-1]["label"], marker),
            ("history error", history["error"], marker),
            ("history prompt_preview", history["prompt_preview"], prompt_prefix + marker),
            ("history summary_preview", history["summary_preview"], summary_prefix + marker),
            ("history changed_files", history["changed_files"][0]["path"], f"src/{marker}.txt"),
            ("history diff_stat", history["diff_stat"], diff_prefix + marker),
            ("MCP result", data["result"], summary_prefix + marker),
            ("MCP error", data["error"], marker),
            ("MCP steps", data["steps"][-1]["label"], marker),
            ("MCP changed_files", data["changed_files"][0]["path"], f"src/{marker}.txt"),
            ("MCP diff_stat", data["diff_stat"], diff_prefix + marker),
            ("MCP model usage", list(data["model_usage"]), [marker]),
            ("MCP text", response["content"][0]["text"], marker + "\n\n" + summary_prefix + marker),
            ("doctor executable", doctor["claude_exe"], f"path/{marker}/claude.exe"),
        ):
            with self.subTest(field=field):
                self.assertEqual(actual, expected)
        for serialized in (json.dumps(active), history_text, json.dumps(response), doctor_text,
                           self.telemetry.active_path.read_text(encoding="utf-8")):
            self.assertNotIn("first-canary", serialized)
            self.assertNotIn("second-canary", serialized)

    def test_assistant_fallback_preserves_raw_credential_across_blocks(self):
        secret = " first-fallback-canary\r\n second-fallback-canary "
        assistant = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "before\n first-fallback-canary\r\n second-fall"},
            {"type": "text", "text": "back-canary \nafter"},
        ]}}
        self.popen.return_value = FakeProcess(_ndjson(INIT, assistant))
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": secret}):
            result = self.client.ask("test fallback")
        self.assertEqual(result["result"], "before\n[REDACTED]\nafter")

    def test_doctor_redacts_raw_version_before_extracting_first_word(self):
        secret = "2.91.73\r\nprivate-version-canary"
        process = Mock(returncode=0, **{"poll.return_value": 0, "communicate.return_value": (secret.encode(), None)})
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": secret}), patch(
            "claude_mcp.client._spawn_process", return_value=(process, None),
        ):
            report = self.client.doctor()
        self.assertIsNone(report["claude_version"])
        self.assertNotIn("2.91.73", json.dumps(report))

    def test_tool_result_preserves_credential_second_line_leading_space(self):
        first = "sk-ant-abcDEF123_-"
        suffix = " suffix"
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": f"{first}\n{suffix}"}):
            call_id = self.telemetry.start_call(
                tool="ask", model="sonnet", effort=None, permission_mode="plan",
                cwd=str(self.root), prompt="test tool output",
            )
            self.client._append_tool_result(call_id, {"content": first}, {})
            self.client._append_tool_result(call_id, {"content": f"{suffix}\nafter"}, {})
            self.telemetry.record_step(call_id, "tool", "flush")
            snapshot = json.loads(self.telemetry.active_path.read_text())
            self.assertEqual(snapshot["active"][0]["command_stream"], "[REDACTED]\nafter\n")

    def test_run_task_resume_fallback_and_audit(self):
        self.client.disable_external_mcps = False
        self.popen.return_value = FakeProcess(_ndjson(INIT, ASSISTANT))
        self.git.side_effect = [{}, {"file": "??"}]
        self.delta.return_value = ([{"path": "file", "status": "??"}], "stat")
        result = self.client.run_task("edit", str(self.root), model="haiku", effort=None, session_id="cli-session")
        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(cmd[cmd.index("--resume") + 1], "cli-session")
        for flag in ("--strict-mcp-config", "--mcp-config", "--effort", "--session-id"):
            self.assertNotIn(flag, cmd)
        self.assertEqual(result["result"], "fallback text")
        self.assertEqual(result["changed_files"], [{"path": "file", "status": "??"}])
        self.assertEqual(result["diff_stat"], "stat")
        self.delta.assert_called_once_with({}, {"file": "??"}, str(self.root))
        self.assertEqual(self.client.manage_sessions()["sessions"][0]["session_id"], "cli-session")
        self.assertTrue(self.client.manage_sessions("clear", "cli-session")["cleared"])
        self.assertEqual(self.client.list_sessions(), [])

    def test_error_result_and_missing_exe_clear_active(self):
        self.popen.return_value = FakeProcess(_ndjson(INIT, {**RESULT, "is_error": True}), returncode=1)
        self.assertTrue(self.client.ask("bad", cwd=str(self.root))["is_error"])
        self.client.claude_exe = None
        with patch("claude_mcp.client.find_claude_exe", return_value=None):
            self.assertIn("not found", self.client.ask("bad", cwd=str(self.root))["error"])
        self.assertEqual([r["status"] for r in self.telemetry.read_records()], ["failed", "failed"])
        self.assertEqual(json.loads(self.telemetry.active_path.read_text())["active"], [])

    def test_result_and_steps_do_not_return_credentials(self):
        secret = "sk-ant-abcDEF123_-"
        assistant = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": secret}]}}
        self.popen.return_value = FakeProcess(_ndjson(INIT, assistant, {**RESULT, "result": f"Output: {secret}"}))
        result = self.client.ask(secret, cwd=str(self.root))
        self.assertEqual(result["result"], "Output: [REDACTED]")
        self.assertEqual(result["steps"][-1]["label"], "[REDACTED]")
        self.assertNotIn(secret, self.telemetry.path.read_text())
        self.assertEqual(self.telemetry.read_records()[0]["summary_preview"], result["result"])

    def test_timeout_kills_stubborn_process_without_waiting_for_stdout(self):
        process = FakeProcess("", returncode=None, stubborn=True)
        self.popen.return_value = process
        result = self.client.ask("test", cwd=str(self.root), timeout_sec=0.3)
        self.assertIn("timed out", result["error"])
        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)
        self.assertEqual(self.popen.call_args.kwargs["start_new_session"], sys.platform != "win32")
        if sys.platform == "win32":
            self.job.release.assert_called_once_with(terminate=True)
            self.tree_kill.assert_not_called()
        else:
            self.tree_kill.assert_called_once_with(process.pid, signal.SIGKILL)

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Objects")
    def test_windows_job_is_attached_before_suspended_process_resumes(self):
        process = FakeProcess("")
        process._handle = 0x123456789
        job = Mock()
        self.popen.return_value = process
        calls = Mock(resume=Mock(return_value=0))
        calls.attach_mock(self.popen, "popen")
        self.resume_lookup.return_value = calls.resume
        cmd, cwd = [EXE], str(self.root)
        with patch("claude_mcp.client._WindowsJob.attach", return_value=job) as attach:
            calls.attach_mock(attach, "attach")
            self.assertEqual(_spawn_process(cmd, cwd), (process, job))
        self.assertEqual([entry[0] for entry in calls.mock_calls], ["popen", "attach", "resume"])
        self.assertEqual(self.popen.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED)
        attach.assert_called_once_with(process)
        calls.resume.assert_called_once_with(process._handle)

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Objects")
    def test_windows_missing_resume_api_prevents_launch(self):
        self.resume_lookup.return_value = None
        with self.assertRaisesRegex(RuntimeError, "NtResumeProcess is unavailable"):
            _spawn_process([EXE], str(self.root))
        self.popen.assert_not_called()
        self.job_attach.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Objects")
    def test_windows_unsupported_suspended_flag_fails_without_retry(self):
        unsupported = OSError("Unsupported creation flag")
        unsupported.winerror = 50
        self.popen.side_effect = unsupported
        with self.assertRaisesRegex(RuntimeError, "Could not launch Claude suspended"):
            _spawn_process([EXE], str(self.root))
        self.popen.assert_called_once()
        self.assertEqual(self.popen.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED)
        self.job_attach.assert_not_called()
        self.resume.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Objects")
    def test_windows_failed_job_attachment_terminates_suspended_process(self):
        for failure in (None, OSError("Job assignment failed")):
            with self.subTest(failure=failure):
                process = FakeProcess("", returncode=None)
                process.stdout = io.StringIO()
                self.popen.return_value = process
                self.job_attach.return_value = None
                self.job_attach.side_effect = failure
                with self.assertRaisesRegex(RuntimeError, "Could not attach"):
                    _spawn_process([EXE], str(self.root))
                self.resume.assert_not_called()
                self.assertTrue(process.terminated)
                self.assertTrue(process.stdout.closed)
                self.tree_kill.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Objects")
    def test_windows_failed_resume_releases_job_and_terminates_process(self):
        process = FakeProcess("", returncode=None)
        process.stdout = io.StringIO()
        self.popen.return_value = process
        self.resume.return_value = -1073741790
        with self.assertRaisesRegex(RuntimeError, "NTSTATUS 0xC0000022"):
            _spawn_process([EXE], str(self.root))
        self.job.release.assert_called_once_with(terminate=False)
        self.assertTrue(process.terminated)
        self.assertTrue(process.stdout.closed)

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Objects")
    def test_windows_job_stops_descendants_after_parent_exits(self):
        self.job_attach.side_effect = self.real_job_attach
        for mode, failure in (("cancel", None), ("timeout", None), ("timeout", "terminate")):
            with self.subTest(mode=mode, failure=failure), patch("claude_mcp.client.ctypes.windll") as windll:
                self.tree_kill.reset_mock()
                process = FakeProcess("", returncode=None)
                self.addCleanup(process.ended.set)
                process._handle = 0x123456789
                self.popen.return_value = process
                kernel = windll.kernel32
                job_handle = 0x987654321
                kernel.CreateJobObjectW.return_value = job_handle
                kernel.SetInformationJobObject.return_value = 1
                kernel.AssignProcessToJobObject.return_value = 1
                kernel.TerminateJobObject.return_value = int(failure != "terminate")
                kernel.CloseHandle.return_value = 1
                cancel = threading.Event()

                @contextmanager
                def inherited_pipe():
                    process.returncode = 0
                    if mode == "cancel":
                        cancel.set()
                    yield inherited_lines()

                def inherited_lines():
                    process.ended.wait(5)
                    yield from ()

                process.stdout = inherited_pipe()
                result = self.client.ask("test", cwd=str(self.root), timeout_sec=0.3, _cancel_event=cancel)
                process.ended.set()
                self.assertIn("cancelled" if mode == "cancel" else "timed out", result["error"])
                kernel.AssignProcessToJobObject.assert_called_once_with(job_handle, process._handle)
                kernel.CloseHandle.assert_called_once_with(job_handle)
                kernel.TerminateJobObject.assert_called_once_with(job_handle, 1)
                if failure:
                    self.tree_kill.assert_called_once_with(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=2)
                else:
                    self.tree_kill.assert_not_called()
                self.assertFalse(process.terminated)

    def test_background_completion(self):
        self.popen.return_value = FakeProcess(_ndjson(INIT, RESULT))
        started = self.client.start_task("work", str(self.root))
        self.assertEqual(started["status"], "queued")
        job_id = started["job_id"]
        self.until(lambda: self.client.task_status(job_id)["status"] == "completed")
        self.assertEqual(self.client.task_status(job_id)["result"]["result"], "ABCDE")
        self.assertEqual(self.telemetry.read_records()[0]["job_id"], job_id)
        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        self.assertFalse(self.client.cancel_task(job_id)["cancel_requested"])

    def test_partial_events_publish_live_streams(self):
        def partial(kind, **fields):
            return {"type": "stream_event", "event": {"type": "content_block_delta",
                    "delta": {"type": kind, **fields}}}

        bash = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "echo he\u2060llo"}},
            {"type": "text", "text": "final assistant text"},
        ]}}
        results = {"type": "user", "message": {"content": [
            {"type": "text", "text": "ordinary user content"},
            {"type": "tool_result", "content": "\ufeffhello"},
            {"type": "tool_result", "content": [{"type": "text", "text": "n\u200cext"}]},
            {"type": "tool_result", "content": {"stdout": "logs"}},
        ]}}
        fallback_stdout = {"type": "user", "message": {"content": [{"type": "tool_result"}]},
                           "tool_use_result": {"stdout": "fallback"}}
        self.popen.return_value = FakeProcess(_ndjson(
            INIT,
            partial("thinking_delta", thinking="Plan\u200b "),
            partial("thinking_delta", thinking="first"),
            partial("text_delta", text="First line\n"),
            partial("text_delta", text="  in\u200ddented"),
            partial("input_json_delta", partial_json='{"command":'),
            bash, results, fallback_stdout,
        ), returncode=None)
        job_id = self.client.start_task("work", str(self.root))["job_id"]

        self.until(lambda: self.client.task_status(job_id)["stage"] == "executing")

        def live_streams():
            entries = json.loads(self.telemetry.active_path.read_text())["active"]
            if entries and entries[0]["command_stream"].endswith("fallback\n"):
                return entries[0]

        snapshot = self.until(live_streams)
        self.assertEqual(snapshot["stage"], "executing")
        self.assertEqual(snapshot["reasoning_stream"], "Plan first")
        self.assertEqual(snapshot["output_stream"], "First line\n  indented")
        self.assertEqual(snapshot["command_stream"], "$ echo hello\nhello\nnext\nlogs\nfallback\n")
        self.assertTrue(self.client.cancel_task(job_id)["cancel_requested"])
        self.until(lambda: self.client.task_status(job_id)["status"] == "cancelled")
        self.assertEqual(json.loads(self.telemetry.active_path.read_text())["active"], [])

    def test_background_progress_and_cancel(self):
        process = FakeProcess(_ndjson(INIT, ASSISTANT), returncode=None)
        self.popen.return_value = process
        job_id = self.client.start_task("work", str(self.root))["job_id"]
        self.until(lambda: self.client.task_status(job_id)["stage"] == "tool")
        snapshot = json.loads(self.telemetry.active_path.read_text())["active"][0]
        self.assertEqual((snapshot["job_id"], snapshot["stage"]), (job_id, "tool"))
        self.assertTrue(self.client.cancel_task(job_id)["cancel_requested"])
        self.until(lambda: self.client.task_status(job_id)["status"] == "cancelled")
        self.assertTrue(process.terminated)
        self.assertFalse(process.killed)
        self.assertEqual(json.loads(self.telemetry.active_path.read_text())["active"], [])

    def status_tool(self, job_id, wait_sec):
        return run_server.handle_message(self.client, {"method": "tools/call", "params": {
            "name": "claude_task_status", "arguments": {"job_id": job_id, "wait_sec": wait_sec},
        }})["structuredContent"]

    def test_status_wait_returns_immediately_for_completed_job(self):
        self.popen.return_value = FakeProcess(_ndjson(INIT, RESULT))
        job_id = self.client.start_task("work", str(self.root))["job_id"]
        job = self.client._get_job(job_id)
        self.assertTrue(job.done.wait(4))
        with patch.object(job.done, "wait", wraps=job.done.wait) as wait:
            self.assertEqual(self.status_tool(job_id, 150)["status"], "completed")
        wait.assert_not_called()

    def test_status_wait_returns_on_job_completion(self):
        process = FakeProcess(_ndjson(INIT, RESULT), returncode=None)
        self.popen.return_value = process
        job_id = self.client.start_task("work", str(self.root))["job_id"]
        job = self.client._get_job(job_id)
        self.until(lambda: self.client.task_status(job_id)["stage"] == "running")
        wait_for_completion = job.done.wait

        def finish_during_wait(timeout):
            process.returncode = 0
            process.ended.set()
            self.assertTrue(wait_for_completion(timeout))

        with patch.object(job.done, "wait", side_effect=finish_during_wait) as wait:
            status = self.status_tool(job_id, 4)
        wait.assert_called_once_with(4)
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["result"]["result"], "ABCDE")

    def test_status_wait_times_out_while_job_is_running(self):
        self.popen.return_value = FakeProcess(_ndjson(INIT), returncode=None)
        job_id = self.client.start_task("work", str(self.root))["job_id"]
        job = self.client._get_job(job_id)
        self.until(lambda: self.client.task_status(job_id)["stage"] == "running")
        with patch.object(job.done, "wait", wraps=job.done.wait) as wait:
            self.assertEqual(self.status_tool(job_id, 0)["status"], "running")
            self.assertEqual(self.client.task_status(job_id, -1)["status"], "running")
            wait.assert_not_called()
            before = time.monotonic()
            self.assertEqual(self.status_tool(job_id, 0.05)["status"], "running")
            self.assertGreaterEqual(time.monotonic() - before, 0.05)
            wait.assert_called_once_with(0.05)
        with patch.object(job.done, "wait", return_value=False) as wait:
            self.assertEqual(self.client.task_status(job_id, 151)["status"], "running")
        wait.assert_called_once_with(150.0)

    def test_doctor_checks_version_without_exposing_process_output(self):
        with patch("claude_mcp.client._spawn_process", return_value=(Mock(returncode=0), None)) as spawn:
            process, _ = spawn.return_value
            process.poll.return_value = 0
            process.communicate.return_value = ("2.1.0 (Claude Code)\n", None)
            self.assertEqual(self.client.doctor()["claude_version"], "2.1.0")
            self.assertEqual(spawn.call_args.args[0], [EXE, "--version"])
            process.communicate.return_value = ("unrecognized output with a secret", None)
            report = self.client.doctor()
            self.assertTrue(report["ok"])
            self.assertIsNone(report["claude_version"])
            self.assertNotIn("secret", json.dumps(report))

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Objects")
    def test_doctor_uses_contained_launcher_and_terminates_job(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                calls = Mock()
                process = Mock(returncode=0, _handle=0x123456789)
                process.poll.return_value = 0
                process.communicate.return_value = ("2.1.0 (Claude Code)\n", None)
                if timeout:
                    process.communicate.side_effect = subprocess.TimeoutExpired([EXE, "--version"], 10)
                self.popen.return_value = process
                for name, step in (
                    ("popen", self.popen), ("attach", self.job_attach), ("resume", self.resume),
                    ("communicate", process.communicate), ("release", self.job.release),
                    ("poll", process.poll), ("close_stdout", process.stdout.close),
                ):
                    calls.attach_mock(step, name)
                report = self.client.doctor()
                self.assertEqual(report["claude_version"], None if timeout else "2.1.0")
                self.assertEqual(report["version_error"], "Could not run Claude --version." if timeout else None)
                self.assertEqual(self.popen.call_args.args[0], [EXE, "--version"])
                self.assertEqual(self.popen.call_args.kwargs["creationflags"],
                                 subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED)
                self.assertEqual(self.job_attach.call_args.args, (process,))
                self.assertEqual(self.resume.call_args.args, (process._handle,))
                process.communicate.assert_called_once_with(timeout=10)
                self.assertEqual(self.job.release.call_args.kwargs, {"terminate": True})
                self.assertEqual([call[0] for call in calls.mock_calls],
                                 ["popen", "attach", "resume", "communicate", "release", "poll", "close_stdout"])



class GitAuditTests(TempWorkspace):
    def test_nonrepo_and_plain_status_delta(self):
        self.assertIsNone(get_git_status_map(str(self.root)))
        changed, diff = compute_git_delta({"cleaned": " M", "unchanged": "M "},
                                          {"added": "??", "unchanged": "M "}, str(self.root))
        self.assertEqual(changed, [{"path": "added", "status": "??"},
                                   {"path": "cleaned", "status": "reverted_or_committed"}])
        self.assertEqual(diff, "")

    def test_failed_or_timed_out_git_snapshot_is_not_clean(self):
        root = str(self.root)
        for outcome in (subprocess.CompletedProcess([], 1, b""), subprocess.TimeoutExpired("git", 5)):
            with self.subTest(outcome=outcome), patch("claude_mcp.git_audit.subprocess.run") as run:
                run.side_effect = [subprocess.CompletedProcess([], 0, os.fsencode(root) + b"\n"), outcome]
                snapshot = get_git_status_map(root)
                self.assertIsNone(snapshot)
                self.assertEqual(compute_git_delta({"dirty.txt": " M"}, snapshot, root),
                                 ([], "(git audit unavailable)"))
        with patch("claude_mcp.git_audit.subprocess.run", side_effect=FileNotFoundError):
            self.assertIsNone(get_git_status_map(root))

    def test_failed_or_timed_out_diff_stat_preserves_changed_files(self):
        root = str(self.root)
        for outcome in (subprocess.CompletedProcess([], 1, b""), subprocess.TimeoutExpired("git", 5)):
            with self.subTest(outcome=outcome), patch("claude_mcp.git_audit.subprocess.run") as run:
                run.side_effect = [subprocess.CompletedProcess([], 0, os.fsencode(root) + b"\n"),
                                   subprocess.CompletedProcess([], 0, b"a" * 40 + b"\n"), outcome]
                self.assertEqual(compute_git_delta({}, {"dirty.txt": " M"}, root),
                                 ([{"path": "dirty.txt", "status": "M"}], "(git diff-stat unavailable)"))
                self.assertEqual(run.call_count, 3)

    def test_single_numstat_diff_renders_and_checks_both_rename_paths(self):
        root = str(self.root)
        secret = "private-canary"
        safe_records = b"3\t2\tsrc/plain.txt\0-\t-\tsrc/image.bin\0"
        for old, new, expected in (
            (b"src/old.txt", b"src/new.txt",
             "src/plain.txt | +3 -2\nsrc/image.bin | binary\nsrc/old.txt => src/new.txt | +0 -0"),
            (b"src/private-canary/old.txt", b"src/new.txt", ""),
            (b"src/old.txt", b"src/private-canary/new.txt", ""),
        ):
            with self.subTest(old=old, new=new), patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret}), patch(
                "claude_mcp.git_audit.subprocess.run",
            ) as run:
                raw = safe_records + b"0\t0\t\0" + old + b"\0" + new + b"\0"
                run.side_effect = [subprocess.CompletedProcess([], 0, os.fsencode(root) + b"\n"),
                                   subprocess.CompletedProcess([], 0, b"a" * 40 + b"\n"),
                                   subprocess.CompletedProcess([], 0, raw)]
                self.assertEqual(compute_git_delta({}, {"src": " M"}, root),
                                 ([{"path": "src", "status": "M"}], expected))
                self.assertEqual(run.call_count, 3)
                self.assertEqual(run.call_args_list[1].args[0][-3:], ["rev-parse", "--verify", "HEAD"])
                self.assertEqual(run.call_args.args[0], [
                    "git", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
                    "-C", root, "diff", "--no-ext-diff", "--no-textconv", "-z", "--numstat", "HEAD", "--", "src",
                ])

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_sensitive_tracked_filename_is_redacted_before_git_formats_stat(self):
        secret = "private-filename-\u00e9-canary"
        filename = f"source-{secret}.txt"

        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

        git("init", "-q")
        path = self.root / filename
        path.write_text("original\n")
        git("add", "--", filename)
        before = get_git_status_map(str(self.root))
        path.write_text("updated\n")
        after = get_git_status_map(str(self.root))
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret}):
            changed, diff_stat = compute_git_delta(before, after, str(self.root))
        self.assertEqual(changed, [{"path": "source-[REDACTED].txt", "status": "AM"}])
        self.assertEqual(diff_stat, "[REDACTED] (diff stat omitted for sensitive paths)")

    def test_sensitive_paths_in_either_snapshot_suppress_stat(self):
        secret = "private-snapshot-canary"
        filename = f"src/{secret}.txt"
        for before, after in (({filename: "??"}, {}), ({}, {filename: "??"}),
                              ({"old.txt": f"R \0{filename}\0fingerprint"}, {})):
            with self.subTest(before=before, after=after), patch.dict(
                os.environ, {"ANTHROPIC_API_KEY": secret},
            ):
                changed, diff_stat = compute_git_delta(before, {**after, "src": " M"}, str(self.root))
                self.assertNotIn(secret, json.dumps(changed))
                self.assertEqual(diff_stat, "[REDACTED] (diff stat omitted for sensitive paths)")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_sensitive_descendant_omits_diff_stat_even_if_missing_from_snapshots(self):
        secret = "private-\u00e9-canary"
        parent = self.root / "src"
        child = parent / f"{secret}.txt"

        def git(*args):
            return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True).stdout

        git("init", "-q")
        git("config", "core.quotePath", "true")
        parent.mkdir()
        child.write_text("new content\n")
        git("add", "--", "src")
        self.assertIn(br'"src/private-\303\251-canary.txt"', git("diff", "--cached", "--stat", "--", "src"))

        # A tracked ancestor pathspec can include a child missing from the snapshots.
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret}):
            changed, diff_stat = compute_git_delta({}, {"src": "A "}, str(self.root))
        self.assertEqual(changed, [{"path": "src", "status": "A"}])
        self.assertEqual(diff_stat, "")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_tab_in_sensitive_descendant_omits_diff_stat(self):
        secret = "private\tcanary"
        path = f"src/{secret}.txt".encode("ascii")

        def git(*args, input=None):
            return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(self.root), *args],
                                  input=input, check=True, capture_output=True).stdout

        git("init", "-q")
        blob = git("hash-object", "-w", "--stdin", input=b"new content\n").strip()
        # Stage a path without creating a tabbed filename on Windows.
        git("-c", "core.protectNTFS=false", "update-index", "-z", "--index-info",
            input=b"100644 " + blob + b"\t" + path + b"\0")
        scope = ("--cached", "--", "src")
        self.assertEqual(git("diff", "-z", "--numstat", *scope), b"1\t0\t" + path + b"\0")

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret}):
            changed, diff_stat = compute_git_delta({}, {"src": "A "}, str(self.root))
        self.assertEqual(changed, [{"path": "src", "status": "A"}])
        self.assertEqual(diff_stat, "")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_staged_changes_in_unborn_repo_and_already_dirty_file_edits(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

        git("init", "-q")
        file = self.root / "file [literal].txt"
        file.write_text("original\n")
        git("add", "--", file.name)
        staged = get_git_status_map(str(self.root))
        self.assertEqual(compute_git_delta({}, staged, str(self.root))[0], [{"path": file.name, "status": "A"}])
        file.write_text("initial edits\n")
        before = get_git_status_map(str(self.root))
        file.write_text("another edit\n")
        loose = self.root / "untracked file.txt"
        loose.write_text("some file\n")
        nested = self.root / "nested"
        nested.mkdir()
        changed, stat = compute_git_delta(before, get_git_status_map(str(nested)), str(nested))
        self.assertEqual(changed, [{"path": file.name, "status": "AM"}, {"path": loose.name, "status": "??"}])
        self.assertEqual(stat, f"{file.name} | +1 -0\n{file.name} | +1 -1")


class ServerTests(unittest.TestCase):
    def test_initialize_and_tool_dispatch(self):
        client = Mock(spec=ClaudeCodeClient)
        init = run_server.handle_message(client, {"method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["serverInfo"], {"name": "claude-mcp", "version": __version__})
        self.assertEqual(init["protocolVersion"], "2025-03-26")
        self.assertEqual(set(init["capabilities"]), {"tools"})
        tools = run_server.handle_message(client, {"method": "tools/list"})["tools"]
        calls = {"list_models": {}, "ask": {"prompt": "test"}, "run_task": {"prompt": "test", "cwd": "."},
                 "start_task": {"prompt": "test", "cwd": "."}, "task_status": {"job_id": "job"},
                 "cancel_task": {"job_id": "job"}, "manage_sessions": {"action": "clear", "session_id": "uuid"}}
        self.assertEqual({tool["name"] for tool in tools}, {f"claude_{name}" for name in calls})
        for method, args in calls.items():
            with self.subTest(method=method):
                handler = getattr(client, method)
                handler.return_value = {"status": "completed", "result": "ok"}
                response = run_server.handle_message(client, {"method": "tools/call",
                    "params": {"name": f"claude_{method}", "arguments": args}})
                handler.assert_called_once_with(**args)
                self.assertFalse(response["isError"])
                self.assertEqual(response["structuredContent"], handler.return_value)

    def test_validation_and_tool_error(self):
        client = Mock(spec=ClaudeCodeClient)
        for args in ({}, {"prompt": 1}, {"prompt": "ok", "timeout_sec": True}, {"prompt": "ok", "bad": 0}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                run_server.handle_message(client, {"method": "tools/call", "params": {"name": "claude_ask", "arguments": args}})
        client.ask.return_value = {"is_error": True, "error": "CLI not found", "result": ""}
        error = run_server.handle_message(client, {"method": "tools/call", "params": {"name": "claude_ask", "arguments": {"prompt": "ok"}}})
        self.assertTrue(error["isError"])
        self.assertEqual(error["content"][0]["text"], "CLI not found")

    def test_status_wait_schema_validation(self):
        client = Mock(spec=ClaudeCodeClient)
        for value in (-1, 151, True, "1", float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                run_server.handle_message(client, {"method": "tools/call", "params": {
                    "name": "claude_task_status", "arguments": {"job_id": "job", "wait_sec": value},
                }})
        with self.assertRaises(ValueError):
            run_server.handle_message(client, {"method": "tools/call", "params": {
                "name": "claude_ask", "arguments": {"prompt": "work", "enable_plugins": 1},
            }})

    def test_stdio_status_wait_leaves_reader_available_for_cancellation(self):
        client = Mock(spec=ClaudeCodeClient)
        waiting, cancelled, responded = threading.Event(), threading.Event(), threading.Event()

        def task_status(job_id, wait_sec):
            waiting.set()
            self.assertTrue(cancelled.wait(wait_sec))
            return {"status": "cancelled"}

        def cancel_task(job_id):
            cancelled.set()
            return {"status": "cancelling"}

        def lines():
            yield _ndjson({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "claude_task_status", "arguments": {"job_id": "job", "wait_sec": 4},
            }}).encode()
            self.assertTrue(waiting.wait(4))
            yield _ndjson({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "claude_cancel_task", "arguments": {"job_id": "job"},
            }}).encode()
            self.assertTrue(responded.wait(4))

        class ResponseStream(io.StringIO):
            def write(self, payload):
                count = super().write(payload)
                if json.loads(payload)["id"] == 1:
                    responded.set()
                return count

        client.task_status.side_effect = task_status
        client.cancel_task.side_effect = cancel_task
        with patch("sys.stdin", buffer=lines()), patch("sys.stdout", new_callable=ResponseStream) as stdout:
            run_server.serve(client)
            replies = {reply["id"]: reply for reply in map(json.loads, stdout.getvalue().splitlines())}
        self.assertEqual(replies[1]["result"]["structuredContent"]["status"], "cancelled")
        self.assertEqual(replies[2]["result"]["structuredContent"]["status"], "cancelling")

    def test_stdio_wire_protocol(self):
        requests = [
            {"id": 0, "method": "initialize", "params": {"protocolVersion": "unsupported"}},
            {"method": "notifications/initialized"}, {"id": 1, "method": "tools/list"},
            {"id": 2, "method": "tools/call", "params": {"name": "claude_list_models"}},
            {"id": 3, "method": "unknown"}, {"id": 4, "method": "tools/call", "params": []},
        ]
        wire = "malformed\n[]\n" + _ndjson(*({"jsonrpc": "2.0", **request} for request in requests))
        result = subprocess.run([sys.executable, str(ROOT / "run_server.py")], cwd=ROOT, input=wire,
                                capture_output=True, encoding="utf-8", timeout=10, check=True)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [None, None, 0, 1, 2, 3, 4])
        self.assertEqual([r["error"]["code"] for r in replies if "error" in r], [-32700, -32600, -32601, -32602])
        self.assertEqual(replies[2]["result"]["protocolVersion"], run_server.PROTOCOL_VERSION)
        self.assertEqual(len(replies[3]["result"]["tools"]), 7)
        self.assertEqual(replies[4]["result"]["structuredContent"]["default_model"], "sonnet")
        self.assertEqual(result.stderr, "")

    def test_cancel_notification_and_eof_signal_running_requests(self):
        for notification in (True, False):
            with self.subTest(notification=notification):
                client = Mock(spec=ClaudeCodeClient)
                entered, cancelled = threading.Event(), threading.Event()

                def ask(**args):
                    entered.set()
                    if args["_cancel_event"].wait(2):
                        cancelled.set()
                    return {"result": "should not be sent"}

                def lines():
                    yield _ndjson({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
                        "name": "claude_ask", "arguments": {"prompt": "work"},
                    }}).encode()
                    self.assertTrue(entered.wait(2))
                    if notification:
                        yield _ndjson({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                       "params": {"requestId": 7}}).encode()
                        self.assertTrue(cancelled.wait(2))  # Verify cancellation before stdin closes.
                    yield b'{"jsonrpc":"2.0","id":8,"method":"ping"}\n'

                client.ask.side_effect = ask
                with patch("sys.stdin", buffer=lines()), patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    run_server.serve(client)
                    self.assertTrue(cancelled.is_set())
                    self.assertEqual([json.loads(line)["id"] for line in stdout.getvalue().splitlines()], [8])

    def test_doctor_exit_codes(self):
        for found in (True, False):
            with patch("run_server.ClaudeCodeClient") as factory, patch("sys.stdout", new_callable=io.StringIO) as stdout:
                factory.return_value.doctor.return_value = {"ok": found}
                self.assertEqual(run_server.main(["--doctor"]), 0 if found else 1)
                self.assertEqual(json.loads(stdout.getvalue()), {"ok": found})


if __name__ == "__main__":
    unittest.main()
