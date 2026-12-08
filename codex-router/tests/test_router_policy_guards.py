"""Regression tests for effort tiers, re-review step-down, Claude guards, and Codex cost estimation."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

import codex_router_hook as hook  # noqa: E402
import review_gate_hook as gate  # noqa: E402
import router_mcp_server as server  # noqa: E402
import router_runtime as rt  # noqa: E402
import traffic_analytics as ta  # noqa: E402


def _base_policy() -> dict:
    return json.loads((_ROOT / "routing_policy.json").read_text(encoding="utf-8"))


class RouterPolicyGuardsTests(unittest.TestCase):
    def test_strict_write_guard_denies_new_code_extensions(self):
        policy = _base_policy()
        quota = ("normal", "", policy["quota_thresholds"]["codex"])
        cases = (
            ("strict", "normal"),
            ("audit_large_code", "low_quota"),
            ("audit_large_code", "warn"),
            ("audit_large_code", "exhausted"),
        )
        with patch.object(hook, "_evaluate_codex_quota", return_value=quota):
            for mode, status in cases:
                policy["write_guard"]["mode"] = mode
                policy["quota_thresholds"]["agy_gemini"]["status"] = status
                for extension in (".gd", ".gdshader", ".mjs", ".cjs", ".tscn"):
                    for tool in ("write_file", "edit_file"):
                        with self.subTest(mode=mode, status=status, extension=extension, tool=tool):
                            result = hook._check_write_guard(tool, {"Path": f"src/game{extension}"}, policy)
                            self.assertEqual(result["decision"], "deny")

    def test_audit_write_guard_counts_replacement_lines(self):
        policy = _base_policy()
        policy["write_guard"].update(mode="audit_large_code", max_direct_code_lines=4)
        policy["quota_thresholds"]["agy_gemini"]["status"] = "normal"
        quota = ("normal", "", policy["quota_thresholds"]["codex"])
        cases = (
            ({"Replacement": "one\n"}, "allow"),
            ({"Replacement": "one\ntwo\nthree\nfour\n"}, "allow"),
            ({"Replacement": "one\ntwo\nthree\nfour\nfive"}, "deny"),
            ({"Edits": [{"Replacement": "one\ntwo"}, {"Replacement": "three\nfour\n"}]}, "allow"),
            ({"Edits": [{"Replacement": "one\ntwo"}, {"Replacement": "three\nfour\nfive"}]}, "deny"),
        )
        with patch.object(hook, "_evaluate_codex_quota", return_value=quota):
            for args, decision in cases:
                with self.subTest(args=args):
                    result = hook._check_write_guard("edit_file", {"TargetFile": "src/game.gd", **args}, policy)
                    self.assertEqual(result["decision"], decision)
                    if decision == "deny":
                        self.assertIn("gpt-6.2-sol", result["reason"])

    def test_audit_write_guard_denies_non_dict_edit_entries(self):
        policy = _base_policy()
        policy["write_guard"].update(mode="audit_large_code", max_direct_code_lines=80)
        policy["quota_thresholds"]["agy_gemini"]["status"] = "normal"
        quota = ("normal", "", policy["quota_thresholds"]["codex"])
        with patch.object(hook, "_evaluate_codex_quota", return_value=quota):
            for edits in ([None], ["bad"]):
                with self.subTest(edits=edits):
                    result = hook._check_write_guard(
                        "edit_file", {"TargetFile": "src/game.gd", "Edits": edits}, policy,
                    )
                    self.assertEqual(result["decision"], "deny")

    def test_audit_write_guard_respects_zero_line_threshold(self):
        policy = _base_policy()
        policy["write_guard"].update(mode="audit_large_code", max_direct_code_lines=0)
        policy["quota_thresholds"]["agy_gemini"]["status"] = "normal"
        quota = ("normal", "", policy["quota_thresholds"]["codex"])
        cases = (
            ("write_file", {"Path": "src/game.gd", "Content": "one"}),
            ("edit_file", {"TargetFile": "src/game.gd", "Edits": [{"Replacement": "one"}]}),
        )
        with patch.object(hook, "_evaluate_codex_quota", return_value=quota):
            for tool, args in cases:
                with self.subTest(tool=tool):
                    result = hook._check_write_guard(tool, args, policy)
                    self.assertEqual(result["decision"], "deny")

    def test_render_agents_includes_complexity_rubric_before_matrix(self):
        policy = _base_policy()
        heading = "## 0.8 复杂度边界定义 (Easy / Medium / Hard)"
        matrix_heading = "## 1. Task Type × Difficulty Routing Matrix"
        rendered = server._render_agents_md(policy)
        rubric_start = rendered.index(heading)
        matrix_start = rendered.index(matrix_heading)
        section = rendered[rubric_start:matrix_start]
        for level in ("easy", "medium", "hard"):
            with self.subTest(level=level):
                self.assertIn(f"| **{level.title()}** | {policy['complexity_rubric'][level]} |", section)

        del policy["complexity_rubric"]
        self.assertNotIn(heading, server._render_agents_md(policy))

    def test_audit_tier_and_review_target(self):
        policy = _base_policy()
        with patch.object(hook, "_evaluate_codex_quota", return_value=("normal", "", policy["quota_thresholds"]["codex"])):
            res = hook._route_codex_call(
                "codex_ask", {"prompt": "[ROUTE:AUDIT] check auth diff"}, False, policy, "conv-1",
            )
        self.assertEqual(res["decision"], "allow")
        self.assertEqual(res["overwrite"]["model"], "gpt-6.2-astra")
        self.assertEqual(res["overwrite"]["reasoning_effort"], "high")
        self.assertTrue(rt.review_target("codex_start_task", {"prompt": "[ROUTE:REVIEW] diff"}))

    def test_codex_start_task_defaults_medium_and_blocks_unauthorized_max(self):
        policy = _base_policy()
        with patch.object(hook, "_evaluate_codex_quota", return_value=("normal", "", policy["quota_thresholds"]["codex"])):
            default_res = hook._route_codex_call("codex_start_task", {"prompt": "impl feature"}, False, policy, "conv-2")
            self.assertEqual(default_res["decision"], "allow")
            self.assertEqual(default_res["overwrite"]["reasoning_effort"], "medium")

            deny_res = hook._route_codex_call(
                "codex_ask", {"model": "gpt-6.2-astra", "reasoning_effort": "ultra", "prompt": "audit"}, False, policy, "conv-2",
            )
            self.assertEqual(deny_res["decision"], "deny")

    def test_rereview_steps_down_but_normal_coding_does_not(self):
        policy = _base_policy()
        with tempfile.TemporaryDirectory() as tmp:
            rev_path = Path(tmp) / "review_gate_state.json"
            rev_path.write_text(json.dumps({"conv-r": {"review_rounds": 1}}), encoding="utf-8")
            with patch.object(hook, "REVIEW_PATH", rev_path), patch.object(
                hook, "_evaluate_codex_quota", return_value=("normal", "", policy["quota_thresholds"]["codex"]),
            ):
                re_res = hook._route_codex_call(
                    "codex_ask", {"prompt": "[ROUTE:DEEP] follow up", "thread_id": "t1"}, False, policy, "conv-r",
                )
                self.assertEqual(re_res["decision"], "allow")
                self.assertEqual(re_res["overwrite"]["reasoning_effort"], "medium")

                coding_res = hook._route_codex_call(
                    "codex_start_task",
                    {"prompt": "[ROUTE:HEAVY] continue coding", "thread_id": "t2"},
                    False,
                    policy,
                    "conv-r",
                )
                self.assertEqual(coding_res["decision"], "allow")
                self.assertEqual(coding_res["overwrite"]["reasoning_effort"], "high")

    def test_claude_guards_inject_and_block_poison_session_or_budget(self):
        policy = _base_policy()
        with tempfile.TemporaryDirectory() as tmp:
            tel = Path(tmp) / "claude-mcp-telemetry.jsonl"
            now_iso = datetime.now().astimezone().isoformat()
            tel.write_text(
                "\n".join([
                    json.dumps({
                        "ts": now_iso, "session_id": "sess-poison", "cost_usd": 1.2,
                        "token_usage": {"input_tokens": 120000, "output_tokens": 1000},
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"CLAUDE_TELEMETRY_FILE": str(tel)}), patch.object(
                hook, "_evaluate_codex_quota", return_value=("normal", "", policy["quota_thresholds"]["codex"]),
            ):
                ask_res = hook._route_claude_call("claude_ask", {"prompt": "[ROUTE:AUDIT] plan B", "model": "opus"}, False, policy)
                self.assertEqual(ask_res["decision"], "allow")
                self.assertTrue(ask_res["overwrite"]["disable_tools"])
                self.assertEqual(ask_res["overwrite"]["max_budget_usd"], 0.6)

                poison_res = hook._route_claude_call(
                    "claude_ask", {"prompt": "continue", "session_id": "sess-poison"}, False, policy,
                )
                self.assertEqual(poison_res["decision"], "deny")

                ultra_res = hook._route_claude_call(
                    "claude_ask", {"prompt": "test", "effort": "ultra"}, False, policy,
                )
                self.assertEqual(ultra_res["decision"], "deny")

                # Exceed daily budget when configured ($5.0)
                policy["quota_thresholds"]["claude_mcp"]["daily_budget_usd"] = 5.0
                with tel.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"ts": now_iso, "session_id": "sess-other", "cost_usd": 4.0}) + "\n")
                budget_res = hook._route_claude_call("claude_ask", {"prompt": "new call"}, False, policy)
                self.assertEqual(budget_res["decision"], "deny")

    def test_codex_estimated_cost_populated(self):
        local = datetime.now().astimezone()
        row = ta._work(
            {
                "model": "gpt-6.2-astra",
                "tool": "codex_ask",
                "token_usage": {"input_tokens": 100000, "cached_input_tokens": 80000, "output_tokens": 2000},
            },
            "codex",
            "codex",
            local.isoformat(),
            local,
            set(),
        )
        self.assertEqual(row["cost_usd"], 0.0)
        self.assertGreater(row["estimated_cost_usd"], 0.0)
        self.assertEqual(row["cost_source"], "estimated")

    def test_async_review_enforces_readonly_sandbox_and_closes_gate(self):
        policy = _base_policy()
        with patch.object(hook, "_evaluate_codex_quota", return_value=("normal", "", policy["quota_thresholds"]["codex"])):
            omitted = hook._route_codex_call(
                "codex_start_task", {"prompt": "[ROUTE:REVIEW] inspect", "cwd": "."}, False, policy, "conv-a",
            )
            self.assertEqual(omitted["decision"], "allow")
            self.assertEqual(omitted["overwrite"]["sandbox"], "read-only")

            writable = hook._route_codex_call(
                "codex_start_task",
                {"prompt": "[ROUTE:REVIEW] inspect", "cwd": ".", "sandbox": "workspace-write"},
                False,
                policy,
                "conv-a",
            )
            self.assertEqual(writable["decision"], "deny")

            reused_thread = hook._route_codex_call(
                "codex_start_task",
                {"prompt": "[ROUTE:REVIEW] inspect", "cwd": ".", "thread_id": "t-writable"},
                False,
                policy,
                "conv-a",
            )
            self.assertEqual(reused_thread["decision"], "deny")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            live_path = tmp_dir / "live.json"
            rev_path = tmp_dir / "rev.json"
            codex_tel = tmp_dir / "codex.jsonl"
            codex_tel.write_text("", encoding="utf-8")
            with patch.object(hook, "LIVE_PATH", live_path), patch.object(gate, "LIVE_PATH", live_path), patch.object(
                gate, "REVIEW_PATH", rev_path,
            ), patch.object(hook, "REVIEW_PATH", rev_path), patch.object(
                gate, "ROOT", _ROOT,
            ), patch.object(hook, "_evaluate_codex_quota", return_value=("normal", "", policy["quota_thresholds"]["codex"])), patch.dict(
                os.environ, {"CODEX_TELEMETRY_FILE": str(codex_tel)},
            ):
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "edit-1", "name": "codex_run_task", "args": {"prompt": "code"}},
                    "toolResponse": {"status": "completed", "changed_files": ["src/app.py"]},
                })
                self.assertTrue(rt.read_json(rev_path)["conv-a"]["needs_review"])

                start_payload = {
                    "hookEventName": "PreToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "rev-1", "name": "codex_start_task", "args": {"prompt": "[ROUTE:REVIEW] diff", "cwd": "."}},
                }
                pre_res = hook._handle(start_payload, policy)
                self.assertEqual(pre_res["decision"], "allow")
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "rev-1", "name": "codex_start_task", "args": pre_res["overwrite"]},
                    "toolResponse": {"job_id": "job-r1", "status": "running"},
                })
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "poll-1", "name": "codex_task_status", "args": {"job_id": "job-r1"}},
                    "toolResponse": {
                        "job_id": "job-r1", "status": "completed",
                        "result": {"status": "completed", "text": "[VERDICT:PASS]\nok", "changed_files": []},
                    },
                })
                self.assertFalse(rt.read_json(rev_path)["conv-a"]["needs_review"])
                self.assertEqual(rt.read_json(rev_path)["conv-a"]["last_verdict"], "PASS")

                # Duplicate poll of completed review job must not re-open review gate
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "poll-2", "name": "codex_task_status", "args": {"job_id": "job-r1"}},
                    "toolResponse": {
                        "job_id": "job-r1", "status": "completed",
                        "result": {"status": "completed", "text": "[VERDICT:PASS]\nok", "changed_files": []},
                    },
                })
                self.assertFalse(rt.read_json(rev_path)["conv-a"]["needs_review"])

                # Completed before poll -> Stop must consume review verdict instead of marking code change
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "edit-2", "name": "codex_run_task", "args": {"prompt": "code2"}},
                    "toolResponse": {"status": "completed", "changed_files": ["src/app.py"]},
                })
                start_payload2 = {
                    "hookEventName": "PreToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "rev-2", "name": "codex_start_task", "args": {"prompt": "[ROUTE:REVIEW] diff2", "cwd": "."}},
                }
                pre_res2 = hook._handle(start_payload2, policy)
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "rev-2", "name": "codex_start_task", "args": pre_res2["overwrite"]},
                    "toolResponse": {"job_id": "job-r2", "status": "running"},
                })
                codex_tel.write_text(json.dumps({
                    "ts": datetime.now().astimezone().isoformat(),
                    "conversation_id": "conv-a", "tool": "codex_start_task", "job_id": "job-r2",
                    "model": "gpt-6.2-astra", "status": "completed",
                    "summary_preview": "[VERDICT:PASS]\nasync ok", "changed_files": [],
                }) + "\n", encoding="utf-8")
                stop_res = gate.handle_event("Stop", {
                    "hookEventName": "Stop", "conversationId": "conv-a",
                    "terminationReason": "NO_TOOL_CALL", "fullyIdle": True,
                })
                self.assertEqual(stop_res, {})
                self.assertFalse(rt.read_json(rev_path)["conv-a"]["needs_review"])

                # Sync codex_ask omitted model/tag -> PreToolUse fills astra -> PostToolUse with raw args & empty telemetry
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "edit-3", "name": "codex_run_task", "args": {"prompt": "code3"}},
                    "toolResponse": {"status": "completed", "changed_files": ["src/app.py"]},
                })
                codex_tel.write_text("", encoding="utf-8")
                raw_ask = {"prompt": "inspect"}
                hook._handle({
                    "hookEventName": "PreToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "ask-raw", "name": "codex_ask", "args": raw_ask},
                }, policy)
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "ask-raw", "name": "codex_ask", "args": raw_ask},
                    "toolResponse": {"status": "completed", "text": "[VERDICT:PASS]\ndirect pass"},
                })
                self.assertFalse(rt.read_json(rev_path)["conv-a"]["needs_review"])

                # Sync codex_ask must deny reusing a writable thread_id
                codex_tel.write_text(json.dumps({
                    "ts": datetime.now().astimezone().isoformat(),
                    "tool": "codex_run_task", "thread_id": "t-write-sync", "sandbox": "workspace-write",
                }) + "\n", encoding="utf-8")
                ask_writable = hook._route_codex_call(
                    "codex_ask",
                    {"prompt": "[ROUTE:REVIEW] diff", "thread_id": "t-write-sync"},
                    False,
                    policy,
                    "conv-a",
                )
                self.assertEqual(ask_writable["decision"], "deny")

                # Stale async review started before a newer code change must not clear needs_review
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "edit-4", "name": "codex_run_task", "args": {"prompt": "code4"}},
                    "toolResponse": {"status": "completed", "changed_files": ["src/app.py"]},
                })
                pre_stale = hook._handle({
                    "hookEventName": "PreToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "rev-stale", "name": "codex_start_task", "args": {"prompt": "[ROUTE:REVIEW] d4", "cwd": "."}},
                }, policy)
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "rev-stale", "name": "codex_start_task", "args": pre_stale["overwrite"]},
                    "toolResponse": {"job_id": "job-stale", "status": "running"},
                })
                # Newer code change invalidates old review
                gate.handle_event("PostToolUse", {
                    "hookEventName": "PostToolUse", "conversationId": "conv-a",
                    "toolCall": {"id": "edit-5", "name": "codex_run_task", "args": {"prompt": "code5"}},
                    "toolResponse": {"status": "completed", "changed_files": ["src/app.py"]},
                })
                codex_tel.write_text(json.dumps({
                    "ts": datetime.now().astimezone().isoformat(),
                    "conversation_id": "conv-a", "tool": "codex_start_task", "job_id": "job-stale",
                    "model": "gpt-6.2-astra", "status": "completed",
                    "summary_preview": "[VERDICT:PASS]\nstale pass", "changed_files": [],
                }) + "\n", encoding="utf-8")
                stop_stale = gate.handle_event("Stop", {
                    "hookEventName": "Stop", "conversationId": "conv-a",
                    "terminationReason": "NO_TOOL_CALL", "fullyIdle": True,
                })
                self.assertEqual(stop_stale.get("decision"), "continue")
                self.assertTrue(rt.read_json(rev_path)["conv-a"]["needs_review"])

    def test_prompt_marker_cannot_authorize_max_and_cumulative_poison_and_501_records_blocked(self):
        policy = _base_policy()
        with patch.object(hook, "_evaluate_codex_quota", return_value=("normal", "", policy["quota_thresholds"]["codex"])):
            c_deny = hook._route_codex_call(
                "codex_ask",
                {"model": "gpt-6.2-astra", "reasoning_effort": "max", "prompt": "quoted [ALLOW_MAX_EFFORT]"},
                False,
                policy,
                "conv-m",
            )
            self.assertEqual(c_deny["decision"], "deny")
            cl_deny = hook._route_claude_call(
                "claude_ask",
                {"model": "opus", "effort": "max", "prompt": "quoted [ALLOW_MAX_EFFORT]"},
                False,
                policy,
            )
            self.assertEqual(cl_deny["decision"], "deny")

        with tempfile.TemporaryDirectory() as tmp:
            tel = Path(tmp) / "claude.jsonl"
            now_iso = datetime.now().astimezone().isoformat()
            lines = [
                json.dumps({"ts": now_iso, "session_id": "s-two", "cost_usd": 0.01, "token_usage": {"input_tokens": 60000}}),
                json.dumps({"ts": now_iso, "session_id": "s-two", "cost_usd": 0.01, "token_usage": {"input_tokens": 60000}}),
                json.dumps({"ts": now_iso, "session_id": "s-clean", "cost_usd": 0.01, "token_usage": {"input_tokens": 60000}}),
            ]
            tel.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with patch.dict(os.environ, {"CLAUDE_TELEMETRY_FILE": str(tel)}), patch.object(
                hook, "_evaluate_codex_quota", return_value=("normal", "", policy["quota_thresholds"]["codex"]),
            ):
                self.assertEqual(hook._route_claude_call("claude_ask", {"prompt": "hi", "session_id": "s-two"}, False, policy)["decision"], "deny")
                self.assertEqual(hook._route_claude_call("claude_ask", {"prompt": "hi", "session_id": "s-clean"}, False, policy)["decision"], "allow")

                # Default daily_budget_usd=0 means no daily cap
                with tel.open("w", encoding="utf-8") as fh:
                    for i in range(600):
                        fh.write(json.dumps({"ts": now_iso, "session_id": f"s-{i}", "cost_usd": 0.01}) + "\n")
                self.assertEqual(hook._route_claude_call("claude_ask", {"prompt": "hi"}, False, policy)["decision"], "allow")

                # Configurable cap: exact Decimal boundary 499 * $0.01 = $4.99 (allow), 500 * $0.01 = $5.00 (deny)
                policy["quota_thresholds"]["claude_mcp"]["daily_budget_usd"] = 5.0
                with tel.open("w", encoding="utf-8") as fh:
                    for i in range(499):
                        fh.write(json.dumps({"ts": now_iso, "session_id": f"s-{i}", "cost_usd": 0.01}) + "\n")
                self.assertEqual(hook._route_claude_call("claude_ask", {"prompt": "hi"}, False, policy)["decision"], "allow")
                with tel.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"ts": now_iso, "session_id": "s-499", "cost_usd": 0.01}) + "\n")
                self.assertEqual(hook._route_claude_call("claude_ask", {"prompt": "hi"}, False, policy)["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
