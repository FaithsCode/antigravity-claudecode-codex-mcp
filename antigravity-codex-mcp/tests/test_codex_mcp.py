"""Unit tests for CodexMCP discovery, config parsing, telemetry, git delta, and MCP App framing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

MCP_DIR = Path(__file__).resolve().parents[1]
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import codex_client
import codex_mcp.client as codex_mcp_client
import run_server


class TestCodexDiscoveryAndConfig(unittest.TestCase):
    def test_find_codex_exe_prefers_explicit_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            explicit = Path(tmp) / "explicit.exe"
            env_exe = Path(tmp) / "env.exe"
            explicit.write_text("", encoding="utf-8")
            env_exe.write_text("", encoding="utf-8")

            self.assertEqual(
                codex_client.find_codex_exe(str(explicit), appx_location_fn=lambda: None),
                os.path.normpath(str(explicit)),
            )
            with mock.patch.dict(os.environ, {"CODEX_BIN": str(env_exe)}):
                self.assertEqual(
                    codex_client.find_codex_exe(None, appx_location_fn=lambda: None),
                    os.path.normpath(str(env_exe)),
                )

    def test_find_codex_exe_prefers_config_windowsapps_over_glob(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1120.6357.0_x64__abc"
            expected_exe = os.path.normpath(fake_root + r"\app\resources\codex.exe")

            cfg_file = Path(tmp) / "config.toml"
            cfg_file.write_text(
                f'notify = ["{fake_root.replace(chr(92), chr(92) * 2)}\\\\app\\\\tool.exe"]',
                encoding="utf-8",
            )

            with (
                mock.patch.dict(os.environ, {"CODEX_BIN": ""}),
                mock.patch("codex_mcp.discovery.sys.platform", "win32"),
                mock.patch(
                    "codex_mcp.discovery.os.path.isfile",
                    side_effect=lambda p: os.path.normpath(p) in (str(cfg_file), expected_exe),
                ),
            ):
                resolved = codex_client.find_codex_exe(
                    None,
                    config_path=cfg_file,
                    appx_location_fn=lambda: None,
                )
            self.assertEqual(resolved, expected_exe)

    def test_find_codex_exe_uses_platform_fallbacks(self) -> None:
        cases = (
            ("darwin", "/Applications/Codex.app/Contents/Resources/codex"),
            ("darwin", "/opt/homebrew/bin/codex"),
            ("linux", str(Path.home() / ".local" / "bin" / "codex")),
            ("linux", "/usr/local/bin/codex"),
        )
        for platform, expected in cases:
            with (
                self.subTest(platform=platform, expected=expected),
                mock.patch("codex_mcp.discovery.sys.platform", platform),
                mock.patch.dict(os.environ, {"CODEX_BIN": ""}),
                mock.patch("codex_mcp.discovery.shutil.which", return_value=None),
                mock.patch("codex_mcp.discovery.os.path.isfile", side_effect=lambda path: path == expected),
            ):
                appx_location_fn = mock.Mock()
                actual = codex_client.find_codex_exe(appx_location_fn=appx_location_fn)
                self.assertEqual(actual, os.path.normpath(expected))
                appx_location_fn.assert_not_called()

    def test_read_codex_defaults_parses_toml_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "config.toml").write_text(
                'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\nservice_tier = "default"\n',
                encoding="utf-8",
            )
            (base / "models_cache.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "gpt-6.2-sol",
                                "display_name": "GPT-6.2-Sol",
                                "default_reasoning_level": "low",
                                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                                "visibility": "list",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            defaults = codex_client.read_codex_defaults(base)
            self.assertEqual(defaults["default_model"], "gpt-6.2-sol")
            self.assertEqual(defaults["default_reasoning_effort"], "medium")
            self.assertIn("gpt-6.2-sol", defaults["cached_models"])
            self.assertEqual(
                defaults["cached_models"]["gpt-6.2-sol"]["supported_reasoning_levels"],
                ["low", "high"],
            )

    def test_git_delta_reports_non_git_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(codex_client.get_git_status_map(tmp))
            delta = codex_client.compute_git_delta(tmp, None)
            self.assertEqual(delta, {"is_git_repo": False, "changed_files": [], "diff_stat": ""})

    def test_git_delta_detects_edits_to_already_dirty_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args: str) -> None:
                subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True)

            git("init")
            git("config", "core.autocrlf", "false")
            git("config", "commit.gpgsign", "false")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "CodexMCP Test")
            subdir = root / "workspace"
            subdir.mkdir()
            touched = subdir / "dirty file.txt"
            untouched = root / "previously-dirty.txt"
            for path in (touched, untouched):
                path.write_bytes(b"clean\n")
            git("add", ".")
            git("commit", "-m", "Initial commit")

            touched.write_bytes(b"dirty\n")
            untouched.write_bytes(b"user edits\n")
            untracked = root / "untracked.txt"
            untracked.write_bytes(b"first\n")
            before = codex_client.get_git_status_map(str(subdir))
            self.assertEqual(codex_client.compute_git_delta(str(subdir), before)["diff_stat"], "")

            old_stat = touched.stat()
            touched.write_bytes(b"codex\n")
            os.utime(touched, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            untracked.write_bytes(b"second\n")
            (root / "new.txt").write_bytes(b"new\n")
            delta = codex_client.compute_git_delta(str(subdir), before)
            self.assertEqual(delta["changed_files"], [
                {"path": "new.txt", "status": "??"},
                {"path": "untracked.txt", "status": "??"},
                {"path": "workspace/dirty file.txt", "status": "M"},
            ])
            self.assertIn("workspace/dirty file.txt", delta["diff_stat"])
            self.assertNotIn("previously-dirty.txt", delta["diff_stat"])


class TestTelemetryStore(unittest.TestCase):
    def test_active_file_collision_preserves_telemetry_history(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / "telemetry.jsonl"
        original = b'{"call_id": "previous"}\n{"call_id": "also-previous"}\n'
        path.write_bytes(original)
        with mock.patch.dict(os.environ, {
            "CODEX_TELEMETRY_FILE": str(path),
            "CODEX_ACTIVE_FILE": str(path),
        }):
            store = codex_client.TelemetryStore()

        self.assertIsNone(store.active_path)
        call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                   sandbox="read-only", cwd=str(tmp), prompt="Test")
        self.assertEqual(path.read_bytes(), original)
        store.finish_call(call_id, status="completed")
        self.assertEqual([json.loads(line)["call_id"] for line in path.read_bytes().splitlines()],
                         ["previous", "also-previous", call_id])

    def test_shared_active_file_keeps_other_store_and_prunes_stale_entries(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store_a = codex_client.TelemetryStore(tmp / "a.jsonl", active_path=active_path)
        store_b = codex_client.TelemetryStore(tmp / "b.jsonl", active_path=active_path)
        args = dict(tool="codex_ask", model=None, reasoning_effort=None,
                    sandbox="read-only", cwd=str(tmp), prompt="Test")
        call_a = store_a.start_call(**args)
        snapshot = json.loads(active_path.read_bytes())
        stale = datetime.now().astimezone() - timedelta(seconds=1201)
        snapshot["active"].append({"call_id": "stale", "owner_id": "old", "updated_at": stale.isoformat()})
        active_path.write_text(json.dumps(snapshot), encoding="utf-8")

        call_b = store_b.start_call(**args)
        active = json.loads(active_path.read_bytes())["active"]
        self.assertEqual({entry["call_id"] for entry in active}, {call_a, call_b})
        self.assertEqual(len({entry["owner_id"] for entry in active}), 2)
        store_b.finish_call(call_b, status="completed")
        self.assertEqual([entry["call_id"] for entry in json.loads(active_path.read_bytes())["active"]], [call_a])
        store_a.finish_call(call_a, status="completed")
        self.assertEqual(json.loads(active_path.read_bytes())["active"], [])

    def test_shared_active_file_keeps_quiet_live_pid_until_hard_cap(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store_a = codex_client.TelemetryStore(tmp / "a.jsonl", active_path=active_path)
        store_b = codex_client.TelemetryStore(tmp / "b.jsonl", active_path=active_path)
        args = dict(tool="codex_ask", model=None, reasoning_effort=None,
                    sandbox="read-only", cwd=str(tmp), prompt="Test")
        call_a = store_a.start_call(**args)
        snapshot = json.loads(active_path.read_bytes())
        entry = snapshot["active"][0]
        self.assertEqual(entry["pid"], os.getpid())
        now = datetime.now().astimezone()
        entry["updated_at"] = (now - timedelta(seconds=1201)).isoformat()
        snapshot["active"].append(dict(
            entry, call_id="over-hard-cap", updated_at=(now - timedelta(seconds=7201)).isoformat(),
        ))
        active_path.write_text(json.dumps(snapshot), encoding="utf-8")

        call_b = store_b.start_call(**args)
        active = json.loads(active_path.read_bytes())["active"]
        self.assertEqual({item["call_id"] for item in active}, {call_a, call_b})

    def test_contended_sidecar_defers_flush(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store = codex_client.TelemetryStore(tmp / "telemetry.jsonl", active_path=active_path)
        flushed = threading.Event()
        real_replace = os.replace

        def signal_replace(source, destination):
            real_replace(source, destination)
            flushed.set()

        with mock.patch("codex_mcp.telemetry.os.replace", side_effect=signal_replace):
            with ThreadPoolExecutor(max_workers=1) as executor:
                with active_path.with_suffix(".json.lock").open("a+b") as lock_file:
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    start = executor.submit(store.start_call, tool="codex_ask", model=None,
                                            reasoning_effort=None, sandbox="read-only",
                                            cwd=str(tmp), prompt="Test")
                    call_id = start.result(timeout=1)
                    self.assertFalse(active_path.exists())
                self.assertTrue(flushed.wait(timeout=2), "deferred snapshot was not written")

        self.assertEqual(json.loads(active_path.read_bytes())["active"][0]["call_id"], call_id)

    def test_stream_deltas_coalesce_while_contended_flush_is_pending(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store = codex_client.TelemetryStore(tmp / "telemetry.jsonl", active_path=active_path)
        with mock.patch("codex_mcp.telemetry.time.monotonic", return_value=10.0) as clock:
            call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                       sandbox="read-only", cwd=str(tmp), prompt="Test")
            initial = active_path.read_bytes()

            def time_out_acquiring_lock(fd):
                clock.return_value += 0.15
                raise OSError("sidecar is locked")

            clock.return_value = 11.0
            with (
                mock.patch("codex_mcp.telemetry._acquire_sidecar_lock", side_effect=time_out_acquiring_lock) as lock,
                mock.patch("codex_mcp.telemetry.threading.Timer") as timer,
            ):
                store.append_stream(call_id, "output", "first")
                self.assertEqual(store._last_active_flush, 11.15)
                # Even beyond the throttle interval, the pending retry owns the next flush.
                clock.return_value = 11.5
                chunks = [f" chunk {index}" for index in range(20)]
                for chunk in chunks:
                    store.append_stream(call_id, "output", chunk)

                self.assertEqual(lock.call_count, 1)
                timer.assert_called_once()
                timer.return_value.start.assert_called_once_with()
                timer.return_value.cancel.assert_not_called()
                self.assertEqual(active_path.read_bytes(), initial)

                lock.side_effect = None
                timer.call_args.args[1]()

        self.assertEqual(lock.call_count, 2)
        snapshot = json.loads(active_path.read_bytes())["active"][0]
        self.assertEqual(snapshot["output_stream"], "first" + "".join(chunks))
        self.assertEqual(store._active_retry_count, 0)

    def test_permanent_snapshot_write_errors_stop_deferred_retries(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store = codex_client.TelemetryStore(tmp / "telemetry.jsonl", active_path=active_path)
        with (
            mock.patch("codex_mcp.telemetry.threading.Timer") as timer,
            mock.patch.object(store, "_replace_active_snapshot", side_effect=PermissionError("unwritable")) as write,
        ):
            call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                       sandbox="read-only", cwd=str(tmp), prompt="Test")
            for attempt, expected_delay in enumerate((0.25, 0.5, 1.0, 2.0, 4.0), start=1):
                self.assertEqual(timer.call_count, attempt)
                delay, flush = timer.call_args.args
                self.assertEqual(delay, expected_delay)
                flush()

            self.assertEqual(write.call_count, 6)
            self.assertEqual(timer.call_count, 5)
            self.assertIsNone(store._active_flush_timer)
            self.assertEqual(store._active_retry_count, 5)
            self.assertFalse(active_path.exists())

            with (
                mock.patch("codex_mcp.telemetry._acquire_sidecar_lock") as lock,
                mock.patch("codex_mcp.telemetry.time.monotonic", return_value=store._last_active_flush) as clock,
            ):
                chunks = ["buffered", " across", " deltas"]
                for chunk in chunks:
                    clock.return_value += 0.25
                    store.append_stream(call_id, "output", chunk)
                for total_tokens in (12, 24, 36):
                    clock.return_value += 0.25
                    store.update_call(call_id, live_tokens={"total_tokens": total_tokens})
                lock.assert_not_called()
            self.assertEqual(write.call_count, 6)
            self.assertEqual(timer.call_count, 5)

        store.update_call(call_id, progress_note="working")
        self.assertEqual(store._active_retry_count, 0)
        snapshot = json.loads(active_path.read_bytes())["active"][0]
        self.assertEqual(snapshot["output_stream"], "".join(chunks))
        self.assertEqual(snapshot["live_tokens"], {"total_tokens": 36})

    def test_finish_gets_fresh_retry_budget_after_stream_contention(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store = codex_client.TelemetryStore(tmp / "telemetry.jsonl", active_path=active_path)
        with mock.patch("codex_mcp.telemetry.time.monotonic", return_value=10.0) as clock:
            call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                       sandbox="read-only", cwd=str(tmp), prompt="Test")
            clock.return_value += 0.25
            with (
                mock.patch("codex_mcp.telemetry.threading.Timer") as timer,
                mock.patch("codex_mcp.telemetry._acquire_sidecar_lock", side_effect=OSError("sidecar is locked")) as lock,
            ):
                store.append_stream(call_id, "output", "buffered")
                for attempt in range(1, store.MAX_ACTIVE_RETRIES + 1):
                    self.assertEqual(timer.call_count, attempt)
                    timer.call_args.args[1]()
                self.assertEqual(store._active_retry_count, store.MAX_ACTIVE_RETRIES)
                self.assertIsNone(store._active_flush_timer)

                store.finish_call(call_id, status="completed")
                self.assertEqual(json.loads(active_path.read_bytes())["active"][0]["call_id"], call_id)
                self.assertEqual(timer.call_count, store.MAX_ACTIVE_RETRIES + 1)
                delay, flush = timer.call_args.args
                self.assertEqual(delay, 0.25)

                lock.side_effect = None
                flush()

        self.assertEqual(json.loads(active_path.read_bytes())["active"], [])
        self.assertEqual(store._active_retry_count, 0)

    def test_finish_retries_after_transient_replace_error(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store = codex_client.TelemetryStore(tmp / "telemetry.jsonl", active_path=active_path)
        call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                   sandbox="read-only", cwd=str(tmp), prompt="Test")
        real_replace = os.replace

        def replace_once(source, destination):
            if replace.call_count == 1:
                raise PermissionError("snapshot is in use")
            real_replace(source, destination)

        with mock.patch("codex_mcp.telemetry.os.replace", side_effect=replace_once) as replace:
            store.finish_call(call_id, status="completed")

        self.assertEqual(replace.call_count, 2)
        self.assertEqual(json.loads(active_path.read_bytes())["active"], [])
        self.assertEqual(list(tmp.glob("*.tmp")), [])

    def test_finish_retries_later_after_replace_exhaustion(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store = codex_client.TelemetryStore(tmp / "telemetry.jsonl", active_path=active_path)
        call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                   sandbox="read-only", cwd=str(tmp), prompt="Test")
        flushed = threading.Event()
        real_replace = os.replace

        def replace_after_exhaustion(source, destination):
            if replace.call_count <= 4:
                raise PermissionError("snapshot is in use")
            real_replace(source, destination)
            flushed.set()

        with mock.patch("codex_mcp.telemetry.os.replace", side_effect=replace_after_exhaustion) as replace:
            store.finish_call(call_id, status="completed")
            self.assertTrue(flushed.wait(timeout=2), "deferred finish did not clear the snapshot")

        self.assertEqual(replace.call_count, 5)
        self.assertEqual(json.loads(active_path.read_bytes())["active"], [])
        self.assertEqual(list(tmp.glob("*.tmp")), [])

    def test_throttled_stream_flushes_without_another_event(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "active.json"
        store = codex_client.TelemetryStore(tmp / "telemetry.jsonl", active_path=active_path)
        flushed = threading.Event()
        real_replace = os.replace

        def signal_replace(source, destination):
            real_replace(source, destination)
            flushed.set()

        with mock.patch("codex_mcp.telemetry.time.monotonic", return_value=10.0):
            call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                       sandbox="read-only", cwd=str(tmp), prompt="Test")
            self.addCleanup(store.finish_call, call_id, status="completed")
            initial = active_path.read_bytes()
            with mock.patch("codex_mcp.telemetry.os.replace", side_effect=signal_replace):
                store.append_stream(call_id, "output", "trailing chunk")
                self.assertEqual(active_path.read_bytes(), initial)
                self.assertTrue(flushed.wait(timeout=2), "trailing snapshot was not written")

        self.assertEqual(json.loads(active_path.read_bytes())["active"][0]["output_stream"], "trailing chunk")

    def test_append_stream_caps_tails_and_throttles_stream_and_token_writes(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "codex-mcp-active.json"
        store = codex_client.TelemetryStore(tmp / "telemetry.jsonl", active_path=active_path)
        with (
            mock.patch("codex_mcp.telemetry.time.monotonic", return_value=10.0) as clock,
            mock.patch("codex_mcp.telemetry.threading.Timer") as timer,
        ):
            call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                       sandbox="read-only", cwd=str(tmp), prompt="Test")
            initial = active_path.read_bytes()
            store.append_stream(call_id, "reasoning", "a" * 4000)
            clock.return_value = 10.249
            store.append_stream(call_id, "reasoning", "?")
            store.update_call(call_id, live_tokens={"total_tokens": 12})
            self.assertEqual(active_path.read_bytes(), initial)

            clock.return_value = 10.25
            store.append_stream(call_id, "output", "answer")
            self.assertEqual(active_path.read_bytes(), initial)
            timer.assert_called_once()
            timer.call_args.args[1]()
            snapshot = json.loads(active_path.read_bytes())["active"][0]
            self.assertEqual(snapshot["reasoning_stream"], "a" * 3999 + "?")
            self.assertEqual(snapshot["output_stream"], "answer")
            self.assertEqual(snapshot["live_tokens"], {"total_tokens": 12})
            self.assertEqual(snapshot["elapsed_ms"], 250)

            clock.return_value = 10.5
            store.update_call(call_id, live_tokens={"total_tokens": 24})
            snapshot = json.loads(active_path.read_bytes())["active"][0]
            self.assertEqual(snapshot["live_tokens"], {"total_tokens": 24})

            store.append_stream(call_id, "command", "running")
            store.update_call(call_id, progress_note="working")
            snapshot = json.loads(active_path.read_bytes())["active"][0]
            self.assertEqual(snapshot["progress_note"], "working")
            self.assertEqual(snapshot["command_stream"], "running")

    def test_active_file_atomic_replace_and_finish_cleanup(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_path = tmp / "config" / "codex-mcp-active.json"
        with mock.patch.dict(os.environ, {"CODEX_ACTIVE_FILE": str(active_path)}):
            store = codex_client.TelemetryStore(tmp / "telemetry.jsonl")
        with mock.patch("codex_mcp.telemetry.os.replace", wraps=os.replace) as replace:
            call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                       sandbox="read-only", cwd=str(tmp), prompt="Test")
            entry = json.loads(active_path.read_bytes())["active"][0]
            self.assertEqual(entry["call_id"], call_id)
            self.assertEqual(entry["pool"], "codex")
            self.assertEqual(entry["updated_at"], entry["timestamp"])
            self.assertIsNone(entry["live_tokens"])
            for field in ("reasoning_stream", "output_stream", "command_stream"):
                self.assertEqual(entry[field], "")
            self.assertNotIn("started_mono", entry)
            store.finish_call(call_id, status="completed")

        self.assertEqual(replace.call_count, 2)
        for replacement in replace.call_args_list:
            source, destination = replacement.args
            self.assertEqual(destination, active_path)
            self.assertEqual(source.parent, active_path.parent)
            self.assertEqual(source.suffix, ".tmp")
            self.assertFalse(source.exists())
        idle = json.loads(active_path.read_bytes())
        self.assertEqual(idle["active"], [])
        self.assertIsNotNone(datetime.fromisoformat(idle["updated_at"]).tzinfo)

    def test_daily_trend_and_p95_use_all_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "telemetry.jsonl"
            store = codex_client.TelemetryStore(path=path)
            today = datetime.now().astimezone().date()
            days = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
            self.assertEqual(store.get_snapshot()["stats"]["p95_duration_ms"], 0)
            records = [
                {"date": days[-1], "duration_ms": i, "status": "completed", "token_usage": {"total_tokens": 2}}
                for i in range(1, 19)
            ]
            records.extend([
                {"date": days[-1], "duration_ms": 19, "status": "failed"},
                {"date": (today - timedelta(days=7)).isoformat(), "duration_ms": 200, "status": "completed"},
            ])
            path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")

            snapshot = store.get_snapshot(limit=1)
            stats = snapshot["stats"]
            self.assertEqual(len(snapshot["history"]), 1)
            self.assertEqual(stats["p95_duration_ms"], 19)
            self.assertEqual([day["date"] for day in stats["daily_7d"]], days)
            self.assertEqual(stats["daily_7d"][0], {
                "date": days[0], "label": days[0][5:], "calls": 0, "tokens": 0, "failed": 0,
            })
            self.assertEqual(stats["daily_7d"][-1], {
                "date": days[-1], "label": days[-1][5:], "calls": 19, "tokens": 36, "failed": 1,
            })

    def test_record_active_complete_aggregate_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = codex_client.TelemetryStore(
                path=Path(tmp) / "telemetry.jsonl", active_path=Path(tmp) / "codex-mcp-active.json"
            )
            cid = store.start_call(
                tool="codex_ask",
                model="gpt-6.1-sol",
                reasoning_effort="low",
                sandbox="read-only",
                cwd=tmp,
                prompt="Explain X",
            )
            snap_live = store.get_snapshot(limit=10)
            self.assertEqual(len(snap_live["active_calls"]), 1)
            self.assertEqual(snap_live["active_calls"][0]["model"], "gpt-6.1-sol")

            store.finish_call(
                cid,
                status="completed",
                model="gpt-6.1-sol",
                reasoning_effort="low",
                sandbox="readOnly",
                cwd=tmp,
                thread_id="th-1",
                duration_ms=1200,
                token_usage={
                    "input_tokens": 1000,
                    "cached_input_tokens": 400,
                    "output_tokens": 150,
                    "reasoning_output_tokens": 20,
                    "total_tokens": 1150,
                },
                summary_preview="Done",
            )

            snap = store.get_snapshot(limit=10)
            self.assertEqual(len(snap["active_calls"]), 0)
            self.assertEqual(snap["stats"]["total_calls"], 1)
            self.assertEqual(snap["stats"]["success_count"], 1)
            self.assertEqual(snap["stats"]["total_tokens"], 1150)
            self.assertEqual(snap["stats"]["cache_hit_rate"], 40.0)
            self.assertEqual(snap["stats"]["by_model"][0]["model"], "gpt-6.1-sol")
            self.assertEqual(snap["history"][0]["thread_id"], "th-1")

            store.clear()
            snap_cleared = store.get_snapshot(limit=10)
            self.assertEqual(snap_cleared["stats"]["total_calls"], 0)
            self.assertEqual(snap_cleared["history"], [])


class TestAppServerClient(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.client = codex_client.CodexAppServerClient(sys.executable)
        self.client.telemetry = codex_client.TelemetryStore(
            Path(self.tmp) / "telemetry.jsonl", active_path=Path(self.tmp) / "codex-mcp-active.json"
        )
        self.addCleanup(self.client.shutdown)

    def _start_gated_task(self) -> tuple[str, threading.Event]:
        release_worker = threading.Event()
        self.addCleanup(release_worker.set)

        worker_started = threading.Event()

        def run_task(**kwargs):
            worker_started.set()
            if not release_worker.wait(timeout=5):
                raise RuntimeError("Test did not release the task worker")
            return {"thread_id": "th-1", "turn_id": "turn-1"}

        with mock.patch.object(self.client, "run_task", side_effect=run_task):
            job = self.client.start_task(prompt="test", cwd=self.tmp)
            self.assertTrue(worker_started.wait(timeout=2))
        return job["job_id"], release_worker

    def _call_task_status(self, job_id: str, wait_sec: float) -> dict:
        response = run_server.handle_message(
            self.client,
            {
                "method": "tools/call",
                "params": {
                    "name": "codex_task_status",
                    "arguments": {"job_id": job_id, "wait_sec": wait_sec},
                },
            },
        )
        return response["structuredContent"]

    def test_task_status_wait_wakes_when_job_completes(self) -> None:
        job_id, release_worker = self._start_gated_task()
        done_event = self.client._jobs[job_id]["done_event"]
        wait_started = threading.Event()
        event_wait = done_event.wait

        def wait_for_job(*, timeout):
            wait_started.set()
            return event_wait(timeout=timeout)

        with ThreadPoolExecutor(max_workers=1) as executor:
            with mock.patch.object(done_event, "wait", side_effect=wait_for_job) as wait:
                status = executor.submit(self._call_task_status, job_id, 4)
                try:
                    self.assertTrue(wait_started.wait(timeout=2))
                    self.assertFalse(status.done())
                finally:
                    release_worker.set()
                snapshot = status.result(timeout=2)
                wait.assert_called_once_with(timeout=4)

        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual(snapshot["result"]["turn_id"], "turn-1")
        self.assertNotIn("done_event", snapshot)

    def test_task_status_wait_times_out_and_zero_skips_wait(self) -> None:
        job_id, release_worker = self._start_gated_task()
        done_event = self.client._jobs[job_id]["done_event"]
        try:
            with mock.patch.object(done_event, "wait", wraps=done_event.wait) as wait:
                self.assertEqual(self._call_task_status(job_id, 0)["status"], "running")
                wait.assert_not_called()

                started = time.monotonic()
                self.assertEqual(self._call_task_status(job_id, 0.05)["status"], "running")
                self.assertGreaterEqual(time.monotonic() - started, 0.04)
                wait.assert_called_once_with(timeout=0.05)
        finally:
            release_worker.set()
            self.assertTrue(done_event.wait(timeout=2))

    def test_turn_notifications_update_live_steps_and_keep_final_message(self) -> None:
        snapshots = []
        def request(method, params, *, timeout_sec):
            if method == "thread/start":
                return {"thread": {"id": "th-1"}}
            self.assertEqual(method, "turn/start")
            events = self.client._thread_queues["th-1"]
            for kind in ("commandExecution", "fileChange", "reasoning", "mcpToolCall", "plan", "agentMessage"):
                item = {"type": kind, "phase": "final_answer", "text": "Final answer"}
                for state in ("started", "completed"):
                    events.put({"method": f"item/{state}", "params": {"turnId": "turn-1", "item": item}})
            events.put({"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed"}}})
            return {"turn": {"id": "turn-1"}}

        telemetry = self.client.telemetry
        record_step = telemetry.record_step

        def on_step(call_id, kind, label):
            record_step(call_id, kind, label)
            snapshots.append(telemetry.get_snapshot()["active_calls"][0])

        with (
            mock.patch.object(self.client, "ensure_started"),
            mock.patch.object(self.client, "_request", side_effect=request),
            mock.patch.object(telemetry, "record_step", side_effect=on_step),
        ):
            result = self.client.ask(prompt="Test", cwd=self.tmp)

        self.assertEqual(result["text"], "Final answer")
        self.assertEqual(snapshots[0]["progress_note"], "Started command execution")
        self.assertEqual(len(snapshots[0]["steps"]), 1)
        self.assertEqual(len(snapshots[-1]["steps"]), 12)
        self.assertEqual(snapshots[-1]["steps"][-1]["label"], "Final answer")
        self.assertEqual(snapshots[-1]["steps"][-1]["kind"], "agentMessage")
        self.assertIn("ts", snapshots[-1]["steps"][-1])

    def test_turn_notifications_route_live_deltas_and_tokens(self) -> None:
        telemetry = self.client.telemetry
        snapshots = []
        record_step = telemetry.record_step

        def request(method, params, *, timeout_sec):
            if method == "thread/start":
                return {"thread": {"id": "th-stream"}}
            self.assertEqual(method, "turn/start")
            events = self.client._thread_queues[params["threadId"]]
            for name, payload in (
                ("item/started", {"item": {"type": "commandExecution", "command": "echo test"}}),
                ("item/reasoning/summaryTextDelta", {"delta": "Thinking"}),
                ("item/agentMessage/delta", {"text": "Draft"}),
                ("item/agentMessage/delta", {"delta": {"unexpected": True}}),
                ("item/commandExecution/outputDelta", {"itemId": "cmd-streamed", "delta": "stdout\n"}),
                ("item/exec/outputDelta", {"delta": "exec\n"}),
                ("item/fileChange/outputDelta", {"delta": "patch\n"}),
                ("thread/tokenUsage/updated", {"tokenUsage": {"last": {"totalTokens": 42}}}),
                ("item/completed", {"item": {"type": "commandExecution", "id": "cmd-streamed",
                                             "aggregatedOutput": "stdout\n"}}),
                ("item/completed", {"item": {"type": "commandExecution", "id": "cmd-unstreamed",
                                             "aggregatedOutput": "done\n"}}),
                ("item/completed", {"item": {"type": "agentMessage", "phase": "final_answer", "text": "Final"}}),
                ("turn/completed", {"turn": {"id": "turn-stream", "status": "completed"}}),
            ):
                events.put({"method": name, "params": {"turnId": "turn-stream", **payload}})
            return {"turn": {"id": "turn-stream"}}

        def on_step(call_id, kind, label):
            record_step(call_id, kind, label)
            snapshots.append(json.loads(telemetry.active_path.read_bytes())["active"][0])

        with (
            mock.patch.object(self.client, "ensure_started"),
            mock.patch.object(self.client, "_request", side_effect=request),
            mock.patch.object(telemetry, "record_step", side_effect=on_step),
        ):
            result = self.client.ask(prompt="Test", cwd=self.tmp)

        self.assertEqual(result["text"], "Final")
        self.assertEqual(result["token_usage"]["total_tokens"], 42)
        self.assertEqual(snapshots[0]["command_stream"], "$ echo test\n")
        self.assertEqual(snapshots[-1]["reasoning_stream"], "Thinking")
        self.assertEqual(snapshots[-1]["output_stream"], "Draft")
        self.assertEqual(snapshots[-1]["command_stream"], "$ echo test\nstdout\nexec\npatch\ndone\n")
        self.assertEqual(snapshots[-1]["live_tokens"], result["token_usage"])
        self.assertEqual(json.loads(telemetry.active_path.read_bytes())["active"], [])

    def test_step_history_is_bounded(self) -> None:
        store = self.client.telemetry
        call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                   sandbox="read-only", cwd=self.tmp, prompt="Test")
        for i in range(14):
            store.record_step(call_id, "reasoning", str(i))
        active = store.get_snapshot()["active_calls"][0]
        self.assertEqual([step["label"] for step in active["steps"]], list(map(str, range(2, 14))))
        self.assertEqual(active["progress_note"], "13")

    def test_followup_turns_serialize_and_close_and_reset_release_idle_locks(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        waiting = threading.Event()
        second_entered = threading.Event()

        def execute(*, prompt, thread_id, **kwargs):
            if prompt == "first":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("Test did not release the first turn")
            else:
                second_entered.set()
            return {"thread_id": thread_id}

        start_call = self.client.telemetry.start_call

        def track_call(**kwargs):
            call_id = start_call(**kwargs)
            if kwargs["prompt"] == "second":
                waiting.set()
            return call_id

        with (
            mock.patch.object(self.client, "_execute_turn", side_effect=execute),
            mock.patch.object(self.client.telemetry, "start_call", side_effect=track_call),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            self.client._threads["th-1"] = {"thread_id": "th-1"}
            first = pool.submit(self.client.ask, prompt="first", cwd=self.tmp, thread_id="th-1")
            try:
                self.assertTrue(entered.wait(5))
                second = pool.submit(self.client.ask, prompt="second", cwd=self.tmp, thread_id="th-1")
                self.assertTrue(waiting.wait(5))
                self.assertFalse(second_entered.wait(0.1))
            finally:
                release.set()
            first.result(timeout=5)
            second.result(timeout=5)
        self.assertTrue(second_entered.is_set())
        self.assertTrue(self.client.manage_threads("close", "th-1")["closed"])
        self.assertEqual(self.client._thread_locks, {})
        self.client._threads["th-2"] = {"thread_id": "th-2"}
        with self.client._thread_turn_lock("th-2"):
            pass
        self.assertEqual(self.client.manage_threads("reset")["cleared_threads"], 1)
        self.assertEqual(self.client._thread_locks, {})

    def test_failed_start_reports_last_60_stderr_lines_and_clears_stale_threads(self) -> None:
        popen = subprocess.Popen
        script = "import sys\nfor i in range(80): print(f'diagnostic {i:02}', file=sys.stderr)"
        self.client._threads["stale"] = {"thread_id": "stale"}
        with mock.patch.object(codex_mcp_client.subprocess, "Popen",
                               side_effect=lambda args, **kwargs: popen([sys.executable, "-c", script], **kwargs)):
            with self.assertRaises(RuntimeError) as error:
                self.client.ensure_started()
        self.assertEqual(self.client.manage_threads("list")["count"], 0)
        lines = str(error.exception).splitlines()
        self.assertEqual(lines[-60:], [f"diagnostic {i:02}" for i in range(20, 80)])
        self.assertNotIn("diagnostic 19", lines)

    def test_doctor_reports_bundle_health_and_model_metadata(self) -> None:
        dist = Path(self.tmp) / "ui" / "dist"
        dist.mkdir(parents=True)
        (dist / "sidebar.html").write_bytes(b"side")
        models = {
            "user_agent": "codex/test", "account": {"type": "chatgpt"},
            "configured_default_model": "test-model", "configured_default_reasoning_effort": "high",
            "models": [{"id": "test-model"}],
        }
        with (
            mock.patch.object(codex_mcp_client, "_PROJECT_ROOT", Path(self.tmp)),
            mock.patch.object(self.client, "ensure_started") as ensure_started,
            mock.patch.object(self.client, "list_models", return_value=models) as list_models,
        ):
            missing = self.client.run_doctor()
            self.assertFalse(missing["ok"])
            self.assertFalse(missing["ui_bundles"]["dashboard"]["exists"])
            (dist / "dashboard.html").write_bytes(b"dashboard")
            report = self.client.run_doctor()

        self.assertEqual(ensure_started.call_count, 2)
        self.assertEqual(list_models.call_count, 2)
        self.assertTrue(report["ok"])
        self.assertEqual(report["python_version"], sys.version.split()[0])
        self.assertEqual(report["codex_exe"], os.path.normpath(sys.executable))
        self.assertEqual(report["account"], {"type": "chatgpt"})
        self.assertEqual(report["user_agent"], "codex/test")
        self.assertEqual(report["configured_default_model"], "test-model")
        self.assertEqual(report["configured_default_reasoning_effort"], "high")
        self.assertEqual(report["model_count"], 1)
        self.assertEqual(report["ui_bundles"]["sidebar"]["size_bytes"], 4)
        self.assertEqual(report["ui_bundles"]["dashboard"]["size_bytes"], 9)
        self.assertEqual(report["protocol"], "codex app-server --stdio")
        self.assertTrue(report["official_binary"])
        self.assertFalse(report["external_proxy"])
        self.assertEqual(report["auth_mode"], "chatgpt_official")

    def test_idle_timeout_extends_on_activity_and_reports_thread_id(self) -> None:
        from codex_mcp.client import _resolve_timeout

        with mock.patch.dict(os.environ, {"CODEX_DEFAULT_TIMEOUT_SEC": "1200"}):
            self.assertEqual(_resolve_timeout(None, 600.0), 1200.0)
            self.assertEqual(_resolve_timeout(45.0, 600.0), 45.0)
        with mock.patch.dict(os.environ, {"CODEX_DEFAULT_TIMEOUT_SEC": ""}):
            self.assertEqual(_resolve_timeout(None, 600.0), 600.0)

        # Simulate a delta keeping a short idle timeout alive, then completing cleanly.
        orig_max = max

        def _request(method: str, params: dict, timeout_sec: float = 30.0) -> dict:
            if method == "turn/start":
                tid = params["threadId"]
                q = self.client._thread_queues[tid]

                def _emit() -> None:
                    time.sleep(0.08)
                    q.put({"method": "item/reasoning/summaryTextDelta", "params": {"turnId": "t1", "delta": "Thinking"}})
                    time.sleep(0.08)
                    q.put({"method": "item/completed", "params": {"turnId": "t1", "item": {"type": "agentMessage", "phase": "final_answer", "text": "done"}}})
                    q.put({"method": "turn/completed", "params": {"turnId": "t1", "turn": {"id": "t1", "status": "completed"}}})

                threading.Thread(target=_emit, daemon=True).start()
                return {"turn": {"id": "t1"}}
            return {}

        with (
            mock.patch.object(self.client, "_request", side_effect=_request),
            mock.patch.object(codex_mcp_client, "max", create=True, side_effect=lambda a, b: b if a == 10.0 and b < 1.0 else orig_max(a, b)),
        ):
            res = self.client._run_turn(
                "th-idle",
                {"model": "gpt-6.2-astra", "reasoning_effort": "high", "sandbox": "readOnly"},
                "prompt",
                self.tmp,
                "read-only",
                "gpt-6.2-astra",
                "high",
                0.12,
                time.monotonic(),
                None,
                None,
            )
            self.assertEqual(res["text"], "done")

            # Now simulate no events at all -> idle timeout error must include thread_id & last_step.
            with mock.patch.object(self.client, "_request", return_value={"turn": {"id": "t2"}}):
                with self.assertRaises(RuntimeError) as ctx:
                    self.client._run_turn(
                        "th-stuck",
                        {"model": "gpt-6.2-astra", "reasoning_effort": "high", "sandbox": "readOnly"},
                        "prompt",
                        self.tmp,
                        "read-only",
                        "gpt-6.2-astra",
                        "high",
                        0.08,
                        time.monotonic(),
                        None,
                        None,
                    )
            self.assertIn("th-stuck", str(ctx.exception))
            self.assertIn("without progress", str(ctx.exception))

    def test_quota_disk_cache_and_swr_instant_return(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_ALLOW_API_KEY": ""}))
        cache_path = Path(self.tmp) / "codex-mcp-quota-cache.json"
        cached = {
            "available": True,
            "mode": "chatgpt_official",
            "plan_type": "plus",
            "primary": {"used_percent": 10, "remaining_percent": 90, "window_minutes": 300, "resets_at": 1800000000},
            "secondary": {"used_percent": 40, "remaining_percent": 60, "window_minutes": 10080, "resets_at": 1800500000},
            "reset_credits_available": 1,
            "fetched_at": int(time.time()) - 10,
        }
        cache_path.write_text(json.dumps(cached), encoding="utf-8")
        self.client._quota_cache_path = cache_path
        self.client._quota_cache = None
        self.client._load_quota_disk_cache()

        # Fresh disk cache returns immediately without calling live RPC.
        with mock.patch.object(self.client, "_fetch_rate_limits_live") as live_fetch:
            q = self.client.get_rate_limits(force=False)
            self.assertEqual(q["primary"]["remaining_percent"], 90)
            self.assertEqual(q["secondary"]["remaining_percent"], 60)
            live_fetch.assert_not_called()

        # Telemetry snapshot includes cached quota for zero-CLS instant rendering.
        snap = self.client.get_telemetry(limit=5)
        self.assertEqual(snap["quota"]["primary"]["remaining_percent"], 90)


class TestMcpFramingAndApps(unittest.TestCase):
    def test_initialize_tools_and_resources(self) -> None:
        dummy_client = mock.MagicMock()
        init_res = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        self.assertEqual(init_res["protocolVersion"], "2025-03-26")
        self.assertEqual(init_res["serverInfo"]["version"], codex_client.__version__)
        self.assertEqual(init_res["capabilities"], {"tools": {}, "resources": {}})

        tools_res = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        by_name = {tool["name"]: tool for tool in tools_res["tools"]}
        self.assertEqual(
            list(by_name),
            [
                "codex_list_models",
                "codex_ask",
                "codex_run_task",
                "codex_start_task",
                "codex_task_status",
                "codex_cancel_task",
                "codex_manage_threads",
                "codex_open_monitor",
                "codex_open_status",
                "codex_get_telemetry",
                "codex_clear_telemetry",
                "codex_app_health",
                "codex_app_quota",
                "codex_app_models",
                "codex_app_threads",
            ],
        )
        self.assertNotIn("_meta", by_name["codex_ask"])
        self.assertNotIn("_meta", by_name["codex_run_task"])
        self.assertNotIn("_meta", by_name["codex_start_task"])
        self.assertNotIn("_meta", by_name["codex_task_status"])
        self.assertEqual(by_name["codex_open_monitor"]["_meta"]["ui"]["resourceUri"], run_server.DASHBOARD_URI)
        self.assertEqual(
            [ep["type"] for ep in by_name["codex_open_monitor"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]],
            ["global"],
        )
        self.assertEqual(by_name["codex_open_status"]["_meta"]["ui"]["resourceUri"], run_server.SIDEBAR_URI)
        self.assertEqual(
            [ep["type"] for ep in by_name["codex_open_status"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]],
            ["aux_pane"],
        )
        self.assertEqual(by_name["codex_get_telemetry"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertEqual(by_name["codex_clear_telemetry"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertEqual(by_name["codex_app_quota"]["_meta"]["ui"]["visibility"], ["app"])
        for app_name, public_name in (("codex_app_models", "codex_list_models"), ("codex_app_threads", "codex_manage_threads")):
            self.assertEqual(by_name[app_name]["_meta"]["ui"]["visibility"], ["app"])
            self.assertEqual(by_name[app_name]["inputSchema"], by_name[public_name]["inputSchema"])

        res_list = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
        )
        uris = [r["uri"] for r in res_list["resources"]]
        self.assertEqual(uris, [run_server.SIDEBAR_URI, run_server.DASHBOARD_URI])

    def test_app_tools_dispatch_and_format_output(self) -> None:
        client = mock.Mock()
        client.list_models.return_value = {"models": [], "configured_default_model": "test-model"}
        client.manage_threads.return_value = {"action": "close", "closed": True}
        client.run_doctor.return_value = {"ok": True, "protocol": "codex app-server --stdio", "auth_mode": "chatgpt_official"}
        client.get_rate_limits.return_value = {
            "available": True,
            "primary": {"remaining_percent": 95, "used_percent": 5, "window_minutes": 300},
            "secondary": {"remaining_percent": 66, "used_percent": 34, "window_minutes": 10080},
        }
        for name, arguments, data, header in (
            ("codex_app_models", {}, client.list_models.return_value, "[Codex Default Model: test-model"),
            ("codex_app_threads", {"action": "close", "thread_id": "th-1"}, client.manage_threads.return_value,
             "[Codex Threads Action: close]"),
            ("codex_app_health", {}, client.run_doctor.return_value, "[Codex Health: OK | Protocol: codex app-server --stdio"),
            ("codex_app_quota", {"force": True}, client.get_rate_limits.return_value, "[Codex Quota | 5h Remaining: 95% | Weekly Remaining: 66%]"),
        ):
            with self.subTest(name=name):
                result = run_server.handle_message(client, {
                    "method": "tools/call", "params": {"name": name, "arguments": arguments},
                })
                self.assertEqual(result["structuredContent"], data)
                self.assertTrue(result["content"][0]["text"].startswith(header))
        client.list_models.assert_called_once_with()
        client.manage_threads.assert_called_once_with(action="close", thread_id="th-1")
        client.run_doctor.assert_called_once_with()
        client.get_rate_limits.assert_called_once_with(force=True)

    def test_doctor_cli_prints_json_and_returns_health_status(self) -> None:
        for ok in (True, False):
            with (
                self.subTest(ok=ok),
                mock.patch.object(sys, "argv", ["run_server.py", "--doctor"]),
                mock.patch.object(run_server, "CodexAppServerClient") as client_class,
                redirect_stdout(StringIO()) as output,
            ):
                report = {"ok": ok, "model_count": int(ok)}
                client_class.return_value.run_doctor.return_value = report
                self.assertEqual(run_server.main(), 0 if ok else 1)
                self.assertEqual(json.loads(output.getvalue()), report)
                client_class.return_value.run_doctor.assert_called_once_with()

    def test_resources_read_and_structured_content(self) -> None:
        dummy_client = mock.MagicMock()
        dummy_client.ask.return_value = {
            "status": "completed",
            "thread_id": "th-9",
            "model": "gpt-6.1-sol",
            "reasoning_effort": "low",
            "sandbox": "readOnly",
            "text": "OK",
        }

        call_res = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "codex_ask", "arguments": {"prompt": "hi"}}},
        )
        self.assertIn("structuredContent", call_res)
        self.assertEqual(call_res["structuredContent"]["model"], "gpt-6.1-sol")
        self.assertIn("gpt-6.1-sol", call_res["content"][0]["text"].splitlines()[0])

        card_read = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": run_server.CARD_URI}},
        )
        self.assertEqual(card_read["contents"][0]["mimeType"], run_server.MIME_MCP_APP)
        self.assertIn("<!doctype html>", card_read["contents"][0]["text"].lower())


if __name__ == "__main__":
    unittest.main()
