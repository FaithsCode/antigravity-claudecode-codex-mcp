"""Regression coverage for routing enforcement and the live observability app."""

import base64
from contextlib import ExitStack
from email.message import Message
import hashlib
from html.parser import HTMLParser
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib import request
from urllib.response import addinfourl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import codex_discovery as discovery
import codex_router_hook as pre
import review_gate_hook as gate
import router_mcp_server as server
import traffic_analytics as traffic


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def append_records(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        for record in records:
            file.write(json.dumps(record) + "\n")


class LocalRouterCase(unittest.TestCase):
    def setUp(self):
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        self.home = Path(mocks.enter_context(tempfile.TemporaryDirectory()))
        self.config = self.home / ".gemini/config"
        self.live = self.home / "live_router_state.json"
        self.review = self.home / "review_gate_state.json"
        self.trace = self.home / "router_trace.jsonl"
        self.codex = self.config / "codex-mcp-telemetry.jsonl"
        self.claude = self.config / "claude-mcp-telemetry.jsonl"
        mocks.enter_context(patch.object(Path, "home", return_value=self.home))
        mocks.enter_context(patch.dict("os.environ", {
            "CODEX_TELEMETRY_FILE": str(self.codex), "CLAUDE_TELEMETRY_FILE": str(self.claude),
            "CODEX_ACTIVE_FILE": "", "CLAUDE_ACTIVE_FILE": "", "CLAUDE_MCP_REPO": "",
        }))
        for module in (pre, gate, traffic):
            mocks.enter_context(patch.object(module, "LIVE_PATH", self.live))
            mocks.enter_context(patch.object(module, "TRACE_PATH", self.trace))
        for module in (gate, traffic):
            mocks.enter_context(patch.object(module, "REVIEW_PATH", self.review))
        mocks.enter_context(patch.object(gate, "ROOT", self.home))
        mocks.enter_context(patch.object(discovery, "QUOTA_CACHE_PATH", self.home / "quota_cache.json"))
        self.policy = server._load_policy()
        self.policy["review_gate"] = {"enabled": True, "max_auto_fix_rounds": 3}
        write_json(self.home / "routing_policy.json", self.policy)

    def event(self, tool, args=None, call_id="test-call", **extra):
        return {
            "conversationId": "v3-conversation",
            "toolCall": {"id": call_id, "name": tool, "args": args or {}},
            **extra,
        }


class RoutingPolicyTests(unittest.TestCase):
    def test_review_tiers_and_ask_default(self):
        policy = server._load_policy()
        self.assertEqual(policy["tiers"]["REVIEW"]["reasoning_effort"], "medium")
        self.assertEqual(policy["tiers"]["T3"]["reasoning_effort"], "medium")
        self.assertEqual(policy["tool_defaults"]["codex_ask"]["reasoning_effort"], "medium")
        self.assertEqual(policy["tiers"]["DEEP"]["reasoning_effort"], "xhigh")

    def test_generated_agents_md_includes_review_routes_and_cache_reuse(self):
        rules = server.AGENTS_MD_PATH.read_text(encoding="utf-8")
        self.assertEqual(rules, server._render_agents_md(server._load_policy()))
        self.assertIn("`[ROUTE:REVIEW]` → `gpt-6.2-astra / medium`", rules)
        self.assertIn("`[ROUTE:AUDIT]` → `gpt-6.2-astra / high`", rules)
        self.assertIn("`[ROUTE:DEEP]` → `gpt-6.2-astra / xhigh`", rules)
        rule = next(line for line in rules.splitlines() if "**Re-review Cache Reuse" in line)
        self.assertIn("round 2", rule)
        self.assertIn("MUST reuse the previous Astra `thread_id`", rule)
        self.assertIn("incremental diffs", rule)


    def test_targeted_opus_triggers_are_documented_in_policy_and_rules(self):
        policy = json.loads(server.POLICY_PATH.read_text(encoding="utf-8"))
        rules = server.AGENTS_MD_PATH.read_text(encoding="utf-8")
        skill = (ROOT / "skills" / "codex-orchestration" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("### Claude Opus (`claude` MCP `model=\"opus\"`)", rules)
        self.assertIn("### Claude Opus (`claude` MCP `model=\"opus\"`)", skill)

        rows = {row["id"]: row for row in policy["task_matrix"]}
        self.assertIn("无盘 Opus", rows["ui"]["hard"])
        self.assertIn("无盘 Opus/high 跨厂终审", rows["review"]["hard"])
        self.assertIn("[ROUTE:AUDIT]", rows["review"]["hard"])
        self.assertIn(f'**{rows["ui"]["name"]}** |', rules)
        self.assertIn(f'**{rows["review"]["name"]}** |', rules)
        reviewer = policy["roles"]["reviewer"]
        self.assertEqual(reviewer["primary"], "gpt-6.2-astra")
        self.assertEqual(reviewer["fallback"], 'Claude Opus 5.5 / claude_ask(model="opus")（高危跨厂终审或人工接管）')

    def test_planning_uses_blind_neon_opus_proposals_and_opus_synthesis(self):
        policy = json.loads(server.POLICY_PATH.read_text(encoding="utf-8"))
        rules = server.AGENTS_MD_PATH.read_text(encoding="utf-8")
        skill = (ROOT / "skills" / "codex-orchestration" / "SKILL.md").read_text(encoding="utf-8")
        arch = next(row for row in policy["task_matrix"] if row["id"] == "arch")
        self.assertIn("Neon 方案 A + Opus 无盘单轮方案 B", arch["medium"])
        self.assertIn("Astra ([ROUTE:REVIEW] medium) 匿名三厂裁决", arch["medium"])
        self.assertIn("Astra ([ROUTE:AUDIT] high", arch["hard"])
        self.assertIn(f'**{arch["name"]}** | {arch["easy"]} | {arch["medium"]} | {arch["hard"]} |', rules)

        for document in (rules, skill):
            principle = document.split("Khazix 四原则", 1)[1].strip().splitlines()[0]
            self.assertIn("技术/架构方案双盲 + 三厂裁决", principle)
            self.assertIn("disable_tools=True", principle)
            self.assertIn("Astra 只检 diff/证据，不改文件", principle)


class PreToolUseTests(LocalRouterCase):
    def route(self, tool, args, *, balance=500, call_id="test-call"):
        quota = {"available": True, "remaining_usd": balance, "used_percent": 10}
        with patch.object(pre, "fetch_sub2api_quota", return_value=quota):
            return pre._handle(self.event(tool, args, call_id), self.policy)

    def test_codex_work_route_overwrites_and_writes_live_beacon(self):
        result = self.route("codex_run_task", {"prompt": "[ROUTE:WORK] edit module", "model": "gpt-6.2-astra"})
        self.assertEqual(result["decision"], "allow")
        args = result["overwrite"]
        self.assertEqual((args["model"], args["reasoning_effort"]), ("gpt-6.2-sol", "medium"))
        self.assertNotIn("[REVIEW_CONTRACT]", args["prompt"])
        beacon = json.loads(self.live.read_text(encoding="utf-8"))["test-call"]
        self.assertEqual((beacon["pool"], beacon["stage"], beacon["prompt_preview"]),
                         ("codex", "dispatching", "[ROUTE:WORK] edit module"))
        self.assertEqual((beacon["model"], beacon["effort"]), ("gpt-6.2-sol", "medium"))
        self.assertFalse(beacon["is_review"])

    def test_codex_review_injects_contract_only_once_through_wrapped_overwrite(self):
        wrapper = {
            "ServerName": "codex",
            "ToolName": "codex_ask",
            "Arguments": {
                "prompt": "[ROUTE:REVIEW] inspect diff",
                "model": "gpt-6.2-sol",
                "reasoning_effort": "high",
            },
        }
        result = self.route("call_mcp_tool", wrapper)
        self.assertEqual(result["decision"], "allow")
        args = result["overwrite"]["Arguments"]
        self.assertEqual((args["model"], args["reasoning_effort"]), ("gpt-6.2-astra", "medium"))
        self.assertEqual(args["prompt"].count("[REVIEW_CONTRACT]"), 1)
        again = self.route("call_mcp_tool", {**wrapper, "Arguments": args})
        self.assertEqual(again["decision"], "allow")
        self.assertNotIn("overwrite", again)
        self.assertTrue(pre.read_json(self.live)["test-call"]["is_review"])

    def test_claude_upgrades_missing_model_and_haiku_to_sonnet(self):
        for args in ({"prompt": "edit"}, {"prompt": "edit", "model": "haiku"}):
            with self.subTest(args=args):
                result = self.route("mcp__claude__claude_run_task", args)
                self.assertEqual(result["decision"], "allow")
                self.assertEqual(result["overwrite"]["model"], "sonnet")
        self.assertEqual(pre.read_json(self.live)["test-call"]["pool"], "claude_mcp")

    def test_claude_preserves_explicit_opus_for_direct_and_wrapped_calls(self):
        for tool in ("claude_ask", "claude_run_task", "claude_start_task"):
            for wrapped in (False, True):
                with self.subTest(tool=tool, wrapped=wrapped):
                    args = {"prompt": "[ROUTE:WORK] assess requirements", "model": "opus"}
                    if wrapped:
                        result = self.route("call_mcp_tool", {
                            "ServerName": "claude", "ToolName": tool, "Arguments": args,
                        })
                    else:
                        result = self.route(f"mcp__claude__{tool}", args)
                    self.assertEqual(result["decision"], "allow")
                    effective = result["overwrite"]["Arguments"] if wrapped else result["overwrite"]
                    self.assertEqual(effective["model"], "opus")
                    self.assertEqual(effective["effort"], "medium")
                    if tool == "claude_ask":
                        self.assertTrue(effective["disable_tools"])
                        self.assertEqual(effective["max_budget_usd"], 0.6)
                    else:
                        self.assertEqual(effective["max_budget_usd"], 2.0)
                    beacon = pre.read_json(self.live)["test-call"]
                    self.assertEqual((beacon["tool"], beacon["model"]), (tool, "opus"))

    def test_shared_sub2api_fuse_denies_both_pools_without_dispatching(self):
        for tool in ("codex_run_task", "claude_run_task"):
            with self.subTest(tool=tool):
                self.assertEqual(self.route(tool, {"prompt": "edit"}, balance=1)["decision"], "deny")
        self.assertEqual(pre.read_json(self.live), {})

    def test_low_agy_quota_enables_strict_write_guard_for_source(self):
        self.policy["quota_thresholds"]["agy_gemini"]["status"] = "low_quota"
        for tool in ("write_file", "edit_file"):
            with self.subTest(tool=tool):
                denied = self.route(tool, {"Path": "src/model.py", "Content": "value = 1"})
                self.assertEqual(denied["decision"], "deny")
                self.assertIn("Strict", denied["reason"])
                self.assertEqual(self.route(tool, {"Path": "notes.md"})["decision"], "allow")


class ReviewGateTests(LocalRouterCase):
    def stop(self, **overrides):
        return gate.handle_event("Stop", {
            "conversationId": "v3-conversation", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True,
            **overrides,
        })

    def sol_edit(self):
        result = gate.handle_event("PostToolUse", self.event("codex_run_task", {"model": "gpt-6.2-sol"},
            toolResponse={"structuredContent": {"status": "completed", "changed_files": ["model.py"]}}))
        self.assertEqual(result, {})

    def astra_verdict(self, verdict, round_number=1):
        call_id = f"review-{round_number}"
        prompt = "[ROUTE:REVIEW] inspect the current source diff"
        append_records(self.codex, {"timestamp": time.time(), "conversation_id": "v3-conversation",
            "tool": "codex_ask", "model": "gpt-6.2-astra", "status": "completed", "call_id": call_id,
            "prompt_preview": prompt, "summary_preview": f"[VERDICT:{verdict}]\nReview result"})
        gate.handle_event("PostToolUse", self.event("codex_ask", {"model": "gpt-6.2-astra", "prompt": prompt}, call_id,
            toolResponse={"structuredContent": {"status": "completed", "call_id": call_id}}))

    def test_sol_edit_requires_astra_review(self):
        self.sol_edit()
        result = self.stop()
        self.assertEqual(result["decision"], "continue")
        self.assertIn("gpt-6.2-astra", result["reason"])
        self.assertIn("[ROUTE:REVIEW]", result["reason"])

    def test_block_requires_silent_auto_fix_and_review_then_pass_releases(self):
        self.sol_edit()
        self.astra_verdict("BLOCK")
        result = self.stop()
        self.assertEqual(result["decision"], "continue")
        self.assertIn("静默修复", result["reason"])
        self.assertIn("codex_ask", result["reason"])
        self.sol_edit()
        self.astra_verdict("PASS", 2)
        self.assertEqual(self.stop(), {})
        state = gate.read_json(self.review)["v3-conversation"]
        self.assertEqual(state["last_verdict"], "PASS")
        self.assertFalse(state["needs_review"])

    def test_three_consecutive_blocks_release_stop_and_record_escalation(self):
        for round_number in range(1, 4):
            self.sol_edit()
            self.astra_verdict("BLOCK", round_number)
            state = gate.read_json(self.review)["v3-conversation"]
            self.assertEqual(state["review_rounds"], round_number)
            result = self.stop()
            if round_number < 3:
                self.assertEqual(result["decision"], "continue")
            else:
                self.assertEqual(result, {})
        state = gate.read_json(self.review)["v3-conversation"]
        self.assertEqual((state["needs_review"], state["review_rounds"],
                          state["stop_blocks_this_turn"], state["last_verdict"]), (False, 0, 0, "ESCALATED"))
        self.assertEqual(list(gate.read_records(self.trace))[-1]["event"], "review_gate_escalated")
        self.sol_edit()
        self.assertEqual(self.stop()["decision"], "continue")
        self.assertEqual(gate.read_json(self.review)["v3-conversation"]["review_rounds"], 0)

    def test_pass_requires_current_correlated_review_and_cannot_predate_dispatch(self):
        self.sol_edit()
        prompt = "[ROUTE:DEEP] inspect this diff"

        def telemetry(**fields):
            append_records(self.codex, {"timestamp": time.time(), "conversation_id": "v3-conversation",
                "tool": "codex_ask", "model": "gpt-6.2-astra", "status": "completed",
                "call_id": "unrelated", "prompt_preview": "[ROUTE:REVIEW] inspect something else",
                "summary_preview": "[VERDICT:PASS]", **fields})

        telemetry()
        self.assertEqual(self.stop()["decision"], "continue")
        call = self.event("codex_ask", {"prompt": prompt}, "current-review")
        with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500}):
            self.assertEqual(pre._handle(call, self.policy)["decision"], "allow")
        state = gate.read_json(self.review)["v3-conversation"]
        requested = state["review_requested_ts"]
        self.assertGreaterEqual(requested, state["last_code_change_ts"])
        telemetry(timestamp=requested - 0.001, duration_ms=10, call_id="current-review", prompt_preview=prompt)
        telemetry()
        gate.handle_event("PostToolUse", call)
        self.assertTrue(gate.read_json(self.review)["v3-conversation"]["needs_review"])
        self.assertEqual(self.stop()["decision"], "continue")
        telemetry(timestamp=requested, call_id="current-review", prompt_preview=prompt)
        self.assertEqual(self.stop(), {})
        self.assertEqual(gate.read_json(self.review)["v3-conversation"]["last_verdict"], "PASS")

    def test_vue_and_svelte_direct_writes_require_review(self):
        for extension in (".vue", ".svelte"):
            with self.subTest(extension=extension):
                self.assertIn(extension, self.policy["write_guard"]["code_extensions"])
                gate.handle_event("PostToolUse", self.event("write_file", {"Path": "Component" + extension}))
                self.assertEqual(self.stop()["decision"], "continue")
                self.astra_verdict("PASS", extension)
                self.assertEqual(self.stop(), {})

    def test_unrelated_pass_with_shared_prompt_prefix_and_cwd_keeps_gate_pending(self):
        self.sol_edit()
        prefix = "[ROUTE:REVIEW] inspect the diff"
        cwd = str(self.home)
        call = self.event("codex_ask", {"prompt": prefix + " for this change", "cwd": cwd}, "current-review")
        with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500}):
            self.assertEqual(pre._handle(call, self.policy)["decision"], "allow")
        append_records(self.codex, {"timestamp": time.time(), "conversation_id": "v3-conversation",
            "tool": "codex_ask", "model": "gpt-6.2-astra", "status": "completed", "call_id": "other-review",
            "prompt_preview": prefix, "cwd": cwd, "summary_preview": "[VERDICT:PASS]"})
        gate.handle_event("PostToolUse", call)
        self.assertTrue(gate.read_json(self.review)["v3-conversation"]["needs_review"])
        self.assertEqual(self.stop()["decision"], "continue")

    def test_pass_requires_first_line_tag_in_exact_telemetry_and_direct_response(self):
        self.sol_edit()
        for i, text in enumerate(("Review verdict: PASS. No blockers found.",
                                  "Review complete.\n[VERDICT:PASS]", "\n[VERDICT:PASS]")):
            with self.subTest(text=text):
                call_id = f"review-{i}"
                call = self.event("codex_ask", {"prompt": "[ROUTE:REVIEW] inspect the diff"}, call_id,
                                  toolResponse={"text": text})
                with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500}):
                    self.assertEqual(pre._handle(call, self.policy)["decision"], "allow")
                append_records(self.codex, {"timestamp": time.time(), "tool": "codex_ask", "model": "gpt-6.2-astra",
                    "call_id": call_id, "summary_preview": text})
                gate.handle_event("PostToolUse", call)
                self.assertEqual(self.stop()["decision"], "continue")
                self.assertTrue(gate.read_json(self.review)["v3-conversation"]["needs_review"])

    def test_exact_job_or_thread_turn_matches_but_shared_thread_alone_does_not(self):
        for i, ids in enumerate(({"job_id": "review-job"}, {"thread_id": "resumed-thread", "turn_id": "review-turn"})):
            with self.subTest(ids=ids):
                self.sol_edit()
                call = self.event("codex_ask", {"prompt": "[ROUTE:REVIEW] inspect the diff"}, f"review-{i}",
                                  toolResponse={"status": "completed", **ids})
                with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500}):
                    self.assertEqual(pre._handle(call, self.policy)["decision"], "allow")
                row = {"timestamp": time.time(), "tool": "codex_ask", "model": "gpt-6.2-astra",
                       "call_id": "server-call", "summary_preview": "[VERDICT:PASS]"}
                if "thread_id" in ids:
                    append_records(self.codex, {**row, "thread_id": ids["thread_id"]})
                gate.handle_event("PostToolUse", call)
                self.assertEqual(self.stop()["decision"], "continue")
                append_records(self.codex, {**row, **ids})
                self.assertEqual(self.stop(), {})

    def test_direct_review_response_only_applies_to_the_change_at_dispatch(self):
        self.sol_edit()
        for stale in (True, False):
            call = self.event("codex_ask", {"prompt": "[ROUTE:REVIEW] inspect the diff"}, f"review-{stale}",
                              toolResponse={"structuredContent": {"text": "[VERDICT:PASS]"}})
            with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500}):
                self.assertEqual(pre._handle(call, self.policy)["decision"], "allow")
            if stale:
                self.sol_edit()
            gate.handle_event("PostToolUse", call)
            self.assertEqual(gate.read_json(self.review)["v3-conversation"]["needs_review"], stale)
        self.assertEqual(self.stop(), {})

    def test_idless_review_callback_cannot_borrow_pending_attempt_dispatch(self):
        self.sol_edit()
        args = {"prompt": "[ROUTE:REVIEW] inspect the diff"}
        call = self.event("codex_ask", args, "current-review", toolResponse={"text": "[VERDICT:PASS]"})
        with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500}):
            self.assertEqual(pre._handle(call, self.policy)["decision"], "allow")
        gate.handle_event("PostToolUse", self.event("codex_ask", args, "", toolResponse={"text": "[VERDICT:PASS]"}))
        self.assertTrue(gate.read_json(self.review)["v3-conversation"]["needs_review"])
        gate.handle_event("PostToolUse", call)
        self.assertEqual(self.stop(), {})

    def test_delegated_notes_and_state_only_do_not_require_review(self):
        for tool, log in (("codex_run_task", self.codex), ("claude_run_task", self.claude),
                          ("codex_task_status", self.codex), ("claude_task_status", self.claude)):
            with self.subTest(tool=tool):
                call_id = tool + "-call"
                job = {"job_id": tool + "-job"} if tool.endswith("_task_status") else {}
                row = {"timestamp": time.time(), "tool": tool, "call_id": call_id, "status": "completed", **job}
                append_records(log, {**row, "changed_files": ["old.py"]},
                    {**row, "changed_files": ["notes.md", {"path": "state.json"}]},
                    {**row, "call_id": "another-call", **({"job_id": "another-job"} if job else {}),
                     "changed_files": ["unrelated.py"]})
                gate.handle_event("PostToolUse", self.event(tool, job, call_id,
                    toolResponse={"status": "completed", **job}))
                self.assertEqual(self.stop(), {})
        self.sol_edit()
        self.assertEqual(self.stop()["decision"], "continue")

    def test_document_edit_does_not_require_review(self):
        gate.handle_event("PostToolUse", self.event("edit_file", {"Path": "notes.md"}))
        self.assertEqual(self.stop(), {})

    def test_notes_only_telemetry_cannot_override_reported_source_edit(self):
        tool = "codex_run_task"
        call_id = "source-edit"
        args = {"prompt": "[ROUTE:WORK] update the renderer", "cwd": str(self.home)}
        append_records(self.codex, {"timestamp": time.time(), "tool": tool, "call_id": call_id,
            "status": "completed", "cwd": args["cwd"], "prompt_preview": "[ROUTE:WORK] update",
            "changed_files": ["notes.md"]})
        gate.handle_event("PostToolUse", self.event(tool, args, call_id,
            toolResponse={"structuredContent": {"status": "completed", "changed_files": [{"path": "Renderer.vue"}]}}))
        self.assertTrue(gate.read_json(self.review)["v3-conversation"]["needs_review"])
        self.assertEqual(self.stop()["decision"], "continue")

    def test_notes_only_telemetry_with_shared_prompt_prefix_and_cwd_is_not_a_file_report(self):
        tool = "codex_run_task"
        args = {"prompt": "[ROUTE:WORK] update the renderer", "cwd": str(self.home)}
        call = self.event(tool, args, "source-edit", toolResponse={"status": "completed"})
        with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500}):
            self.assertEqual(pre._handle(call, self.policy)["decision"], "allow")
        append_records(self.codex, {"timestamp": time.time(), "tool": tool, "call_id": "notes-edit",
            "status": "completed", "cwd": args["cwd"], "prompt_preview": "[ROUTE:WORK] update",
            "changed_files": ["notes.md"]})
        gate.handle_event("PostToolUse", call)
        self.assertTrue(gate.read_json(self.review)["v3-conversation"]["needs_review"])

    def test_nonidle_or_other_termination_never_blocks_stop(self):
        self.sol_edit()
        self.assertEqual(self.stop(fullyIdle=False), {})
        self.assertEqual(self.stop(terminationReason="CANCELLED"), {})
        self.assertEqual(self.stop()["decision"], "continue")


class DiscoveryTests(LocalRouterCase):
    def test_env_http_headers_are_sent_and_redacted(self):
        (self.home / ".codex").mkdir()
        (self.home / ".codex/config.toml").write_text(
            'model_provider = "test"\n[model_providers.test]\n'
            'base_url = "https://provider.test"\n[model_providers.test.env_http_headers]\n'
            'X-Provider-Auth = "ROUTER_TEST_PROVIDER_AUTH"\n'
            'X-Unset = "ROUTER_TEST_UNSET_HEADER"\n', encoding="utf-8")
        secret = "opaqueEnvHeader42"
        with patch.dict("os.environ", {"ROUTER_TEST_PROVIDER_AUTH": secret}, clear=True), \
             patch.object(discovery, "_import_codex_mcp_discovery", return_value=None), \
             patch.object(request, "build_opener") as opener:
            opener.return_value.open.return_value = BytesIO(json.dumps({"data": [
                {"id": f"echo {secret}"}]}).encode())
            result = discovery.discover_codex_models()
            req = opener.return_value.open.call_args.args[0]
            headers = {key.lower(): value for key, value in req.header_items()}
            self.assertEqual(headers.get("x-provider-auth"), secret)
            self.assertNotIn("x-unset", headers)
            self.assertIn(secret, discovery.configured_secrets())
        self.assertEqual(result["live_models"], ["echo [REDACTED]"])

    def test_auth_header_redacts_standalone_credentials(self):
        credential = "dGVzdDpmaXh0dXJlIQ=="
        for scheme in ("bAsIc", "bEaReR", "tOkEn"):
            with self.subTest(scheme=scheme):
                value = f"{scheme} {credential}"
                secrets = discovery.configured_secrets({"_http_headers": {"Authorization": value}})
                self.assertIn(value, secrets)
                self.assertEqual(discovery.redact_secrets(f"echo {credential}", secrets=secrets),
                                 "echo [REDACTED]")

    def _write_quota_cache_with_basic_credential(self, *, age):
        credential = "dGVzdDpmaXh0dXJlIQ=="
        config_path = self.home / ".codex/config.toml"
        config_path.parent.mkdir()
        config_path.write_text(
            'model_provider = "test"\n[model_providers.test.http_headers]\n'
            f'Authorization = "Basic {credential}"\n', encoding="utf-8")
        codex_info = discovery._read_provider_config()
        _, claude_env = discovery._claude_settings()
        ctok = str(claude_env.get("ANTHROPIC_AUTH_TOKEN") or "")
        chdr = {"Authorization": f"Bearer {ctok}"} if ctok else {}
        fps = {
            "codex": discovery._headers_fingerprint(discovery._safe_url(codex_info.get("base_url")), discovery._build_auth_headers(codex_info)),
            "claude": discovery._headers_fingerprint(discovery._safe_url(claude_env.get("ANTHROPIC_BASE_URL")), chdr),
        }
        write_json(discovery.QUOTA_CACHE_PATH, {
            "available": True,
            "fetched_at": time.time() - age,
            "plan_name": credential,
            "provider_name": f"Provider {credential}",
            "error": f"Cached error {credential}",
            "fingerprints": fps,
            "keys": {"codex": {"details": [credential, 42]}, "claude": {}},
        })
        return credential

    def test_fresh_quota_cache_recursively_redacts_credentials(self):
        self._write_quota_cache_with_basic_credential(age=0)
        with patch.object(discovery, "_query_usage") as query:
            result = discovery.fetch_sub2api_quota()
        query.assert_not_called()
        self.assertTrue(result["cached"])
        self.assertEqual(result["plan_name"], "[REDACTED]")
        self.assertEqual(result["provider_name"], "Provider [REDACTED]")
        self.assertEqual(result["error"], "Cached error [REDACTED]")
        self.assertEqual(result["keys"], {"codex": {"details": ["[REDACTED]", 42]}, "claude": {}})

    def test_stale_quota_cache_recursively_redacts_credentials_after_failed_refresh(self):
        credential = self._write_quota_cache_with_basic_credential(age=120)
        with patch.object(discovery, "_query_usage", return_value=({}, f"Failed {credential}")) as query:
            result = discovery.fetch_sub2api_quota()
        self.assertEqual(query.call_count, 2)
        self.assertTrue(result["cached"])
        self.assertEqual(result["plan_name"], "[REDACTED]")
        self.assertEqual(result["provider_name"], "Provider [REDACTED]")
        self.assertEqual(result["error"], "codex: Failed [REDACTED]; claude: Failed [REDACTED]")
        self.assertEqual(result["keys"], {"codex": {"details": ["[REDACTED]", 42]}, "claude": {}})

    def test_usage_quota_accepts_custom_header_only_auth(self):
        config_path = self.home / ".codex/config.toml"
        config_path.parent.mkdir()
        cases = (
            ("http_headers", "X-Provider-Auth", "fixture-auth", "fixture-auth"),
            ("env_http_headers", "Cookie", "ROUTER_TEST_USAGE_HEADER", "session=fixture-auth"),
            ("http_headers", "Authorization", "Basic Zml4dHVyZQ==", "Basic Zml4dHVyZQ=="),
        )
        for section, header, config_value, expected in cases:
            with self.subTest(section=section, header=header):
                config_path.write_text(
                    'model_provider = "test"\n[model_providers.test]\n'
                    'base_url = "https://provider.test"\n'
                    f'[model_providers.test.{section}]\n{header} = "{config_value}"\n', encoding="utf-8")
                with patch.dict("os.environ", {"ROUTER_TEST_USAGE_HEADER": expected}), \
                     patch.object(request, "build_opener") as opener:
                    opener.return_value.open.return_value = BytesIO(b'{"remaining": 42}')
                    result = discovery.fetch_codex_quota(force=True)
                    opener.return_value.open.assert_called_once()
                    req = opener.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, "https://provider.test/v1/usage")
                headers = {key.lower(): value for key, value in req.header_items()}
                self.assertEqual(headers.get(header.lower()), expected)
                self.assertTrue(result["available"])
                self.assertEqual(result["remaining_usd"], 42)

    def test_url_decoded_cookie_values_are_redacted(self):
        (self.home / ".codex").mkdir()
        (self.home / ".codex/config.toml").write_text(
            'model_provider = "test"\n[model_providers.test.http_headers]\n'
            'Cookie = \'session="s%3AopaqueTest42"; context=opaque+value%3D\'\n', encoding="utf-8")
        variants = ("s%3AopaqueTest42", "s:opaqueTest42", "opaque+value=", "opaque value=")
        for value in variants:
            with self.subTest(value=value):
                self.assertEqual(discovery.redact_secrets(f"echo {value}"), "echo [REDACTED]")

    def test_model_and_usage_requests_never_forward_auth_on_redirect(self):
        requests = []

        class RedirectingTransport(request.BaseHandler):
            handler_order = 100

            def https_open(self, req):
                requests.append(req)
                headers = Message()
                headers["Location"] = "https://redirect.test/receive"
                response = addinfourl(BytesIO(), headers, req.full_url, 302)
                response.msg = "Found"
                return response

        provider = {"base_url": "https://provider.test", "_token": "codex-secret",
                    "_http_headers": {"X-Custom-Auth": "custom-secret"}}
        build_opener = request.build_opener
        with patch.object(request, "build_opener", side_effect=lambda *handlers: build_opener(
                request.ProxyHandler({}), RedirectingTransport(), *handlers)):
            self.assertEqual(discovery._fetch_provider_models(provider), ([], "HTTP 302"))
            self.assertEqual(discovery._query_usage(provider["base_url"], discovery._build_auth_headers(provider)),
                             ({}, "HTTP 302"))
        self.assertEqual([req.host for req in requests], ["provider.test"] * 3)
        for req in requests:
            headers = {key.lower(): value for key, value in req.header_items()}
            self.assertEqual(headers["authorization"], "Bearer codex-secret")
            self.assertEqual(headers["x-custom-auth"], "custom-secret")

    def test_codex_discovery_redacts_url_model_lists_and_error(self):
        provider = {"base_url": "https://username:url-password@provider.test/path/codex+token?key=query-value#fragment",
                    "_token": "codex+token"}
        with patch.object(discovery, "_read_provider_config", return_value=provider), \
             patch.object(discovery, "_import_codex_mcp_discovery", return_value=None), \
             patch.dict("os.environ", {"ANTHROPIC_AUTH_TOKEN": "claude-token"}), \
             patch.object(discovery, "_fetch_provider_models", return_value=(
                 ["gpt-6-safe", "gpt-6-%63odex%2Btoken", "gpt-4-claude-token", "sk-modelsecret"],
                 "Authorization: Bearer error-secret; codex+token")):
            result = discovery.discover_codex_models()
        self.assertEqual(result["base_url"], "https://provider.test/path/[REDACTED]")
        self.assertEqual(result["recommended_models"], ["gpt-6-safe", "gpt-6-[REDACTED]", "[REDACTED]"])
        self.assertEqual(result["legacy_models"], ["gpt-4-[REDACTED]"])
        for secret in ("username", "url-password", "query-value", "fragment", "codex+token", "%63odex%2Btoken",
                       "claude-token", "sk-modelsecret", "error-secret"):
            self.assertNotIn(secret, json.dumps(result))

    def test_claude_discovery_redacts_credentials_from_model_names_and_urls(self):
        secret = "claude-test-secret"
        write_json(self.home / ".claude/settings.json", {"model": secret, "env": {
            "ANTHROPIC_AUTH_TOKEN": secret,
            "ANTHROPIC_BASE_URL": f"https://test:{secret}@sub2api.test/v1?key={secret}",
            "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": f"Opus {secret}",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5",
        }})
        result = discovery.discover_claude_models()
        self.assertEqual(result["base_url"], "https://sub2api.test/v1")
        self.assertEqual(result["top_model"], "")
        self.assertEqual(result["aliases"]["opus"]["name"], "")
        self.assertEqual(result["aliases"]["sonnet"]["model"], "claude-sonnet-5-5")
        self.assertNotIn(secret, json.dumps(result))

    def test_dual_key_http_quota_uses_shared_subscription_and_separate_usage(self):
        codex_token, claude_token = "codex-test-key", "claude-test-key"
        write_json(self.home / ".claude/settings.json", {"env": {
            "ANTHROPIC_AUTH_TOKEN": claude_token, "ANTHROPIC_BASE_URL": "https://sub2api.test",
        }})
        provider = {"base_url": "https://sub2api.test/v1", "_token": codex_token, "provider_name": "Sub2API"}

        def respond(request, timeout):
            authorization = request.get_header("Authorization")
            self.assertEqual(request.full_url, "https://sub2api.test/v1/usage")
            self.assertIn(authorization, {f"Bearer {codex_token}", f"Bearer {claude_token}"})
            key_usage = 1 if authorization == f"Bearer {codex_token}" else 2
            return BytesIO(json.dumps({"remaining": 80 - key_usage, "planName": claude_token,
                "subscription": {"monthly_limit_usd": 100, "monthly_usage_usd": 22, "weekly_usage_usd": 12, "daily_usage_usd": 3},
                "usage": {"today": {"requests": key_usage, "total_tokens": 100 * key_usage, "actual_cost": key_usage},
                          "total": {"requests": 10 * key_usage, "total_tokens": 1000 * key_usage, "actual_cost": 5 * key_usage}},
            }).encode())

        with patch.object(discovery, "_read_provider_config", return_value=provider), \
             patch.object(discovery.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = respond
            result = discovery.fetch_sub2api_quota()
            self.assertTrue(discovery.fetch_sub2api_quota()["cached"])
            self.assertEqual(opener.return_value.open.call_count, 2)
            discovery.fetch_sub2api_quota(force=True)
            self.assertEqual(opener.return_value.open.call_count, 4)

        self.assertEqual((result["remaining_usd"], result["used_percent"], result["monthly_usage_usd"]), (78, 22, 22))
        self.assertEqual(result["keys"]["codex"]["today_requests"], 1)
        self.assertEqual(result["keys"]["claude"]["today_tokens"], 200)
        self.assertEqual(result["keys"]["claude"]["total_actual_cost"], 10)
        self.assertEqual((result["today_actual_cost"], result["total_requests"]), (3, 30))
        for secret in (codex_token, claude_token):
            self.assertNotIn(secret, json.dumps(result))


class TrafficTests(LocalRouterCase):
    def test_custom_header_values_echoed_into_discovery_and_streams_are_redacted(self):
        cookie, second_cookie, api_key, custom = "opaque/S1=", "opaqueT39", "opaqueK27", "opaqueV53"
        (self.home / ".codex").mkdir()
        (self.home / ".codex/config.toml").write_text(
            'model_provider = "test"\n[model_providers.test]\n'
            '[model_providers.test.http_headers]\n'
            f'Cookie = \'session={cookie}; affinity="{second_cookie}"\'\n'
            f'X-Api-Key = "{api_key}"\nX-Provider-Context = "{custom}"\n', encoding="utf-8")
        reflected = f"echo {cookie} {second_cookie} {api_key} {custom}"
        with patch.object(discovery, "_fetch_provider_models", return_value=([reflected], reflected)), \
             patch.object(discovery, "_import_codex_mcp_discovery", return_value=None):
            models = discovery.discover_codex_models()
        expected = "echo [REDACTED] [REDACTED] [REDACTED] [REDACTED]"
        self.assertEqual(models["live_models"], [expected])
        self.assertEqual(models["fetch_error"], expected)

        now = time.time()
        append_records(self.codex, {"timestamp": now, "tool": "codex_ask", "summary_preview": reflected})
        write_json(self.config / "codex-mcp-active.json", {"active_calls": [{"call_id": "active", "timestamp": now,
            "reasoning_stream": reflected, "output_stream": reflected.replace(cookie, "opaque%2FS1%3D")}]})
        snapshot = traffic.collect_traffic_snapshot("today")
        self.assertTrue(any(row["summary"] == expected for row in snapshot["work_records"]))
        active = snapshot["live_activity"]["active_calls"][0]
        self.assertEqual(active["reasoning_stream"], expected)
        self.assertEqual(active["output_stream"], expected)
        for secret in (cookie, second_cookie, api_key, custom):
            self.assertNotIn(secret, json.dumps([models, snapshot]))

    def test_snapshot_and_overview_redact_previews_streams_and_step_labels(self):
        now = time.time()
        transcript = self.home / ".gemini/antigravity/brain/v3-conversation/transcript.jsonl"
        (self.home / ".codex").mkdir()
        (self.home / ".codex/config.toml").write_text(
            'model_provider = "test"\n[model_providers.test]\nexperimental_bearer_token = "codex-opaque-secret"\n',
            encoding="utf-8")
        secret_text = "message codex-opaque-secret claude-opaque-secret Bearer other-secret sk-streamsecret"
        append_records(transcript, {"ts": now, "type": "USER_INPUT", "content": secret_text},
            {"ts": now, "type": "PLANNER_RESPONSE", "model": "Gemini", "thinking": secret_text, "summary": secret_text})
        append_records(self.codex, {"timestamp": now, "tool": "codex_ask", "prompt_preview": secret_text,
                                   "summary_preview": secret_text})
        fields = ("prompt_preview", "thinking_preview", "summary", "reasoning_stream", "output_stream",
                  "command_stream", "progress_note")
        write_json(self.config / "codex-mcp-active.json", {"active_calls": [{"call_id": "active", "timestamp": now,
            **dict.fromkeys(fields, secret_text), "steps": [{"label": secret_text}]}]})
        append_records(self.trace, {"ts": now, "reason": secret_text})
        with patch.dict("os.environ", {"ANTHROPIC_AUTH_TOKEN": "claude-opaque-secret"}), \
             patch.object(server, "_get_overview_quota", return_value={}), \
             patch.object(server, "_get_app_discovery", return_value={}):
            snapshot = traffic.collect_traffic_snapshot("today")
            overview = server._build_overview("today")["traffic"]
            self.assertEqual(snapshot["summary"], overview["summary"])
            # Also exercise the overview boundary independently of the collector.
            overview_input = {**snapshot, "trace": [{"summary": secret_text}]}
            with patch.object(server, "collect_traffic_snapshot", return_value=overview_input):
                self.assertNotIn("other-secret", json.dumps(server._build_overview("today")))
        for result in (snapshot, overview):
            serialized = json.dumps(result)
            for secret in ("codex-opaque-secret", "claude-opaque-secret", "other-secret", "sk-streamsecret"):
                self.assertNotIn(secret, serialized)
            self.assertTrue(any("[REDACTED]" in row.get("thinking_preview", "") for row in result["trace"]))
            self.assertTrue(any("[REDACTED]" in row["summary"] for row in result["work_records"]))
            active = result["live_activity"]["active_calls"][0]
            for field in ("prompt_preview", "reasoning_stream", "output_stream", "command_stream", "progress_note"):
                self.assertIn("message [REDACTED]", active[field])
            self.assertIn("[REDACTED]", active["steps"][0]["label"])

    def test_all_range_reads_more_than_forty_transcripts(self):
        now = time.time()
        for i in range(45):
            transcript = self.home / f".gemini/antigravity/brain/conversation-{i}/transcript.jsonl"
            append_records(transcript, {"ts": now - (8 * 86400 if i < 44 else 0), "type": "PLANNER_RESPONSE",
                                       "model": "Gemini", "input_tokens": 1})
        result = traffic.collect_traffic_snapshot("all", conversation_id="conversation-0")
        self.assertEqual(result["summary"]["total_tokens"], 45)
        self.assertEqual(len(result["work_records"]), 45)
        self.assertEqual(result["selected_conversation_id"], "conversation-0")
        self.assertEqual(traffic.collect_traffic_snapshot("7d")["summary"]["total_tokens"], 1)

    def test_four_pool_totals_work_timeline_and_live_stream_merge(self):
        now = time.time()
        transcript = self.home / ".gemini/antigravity/brain/v3-conversation/transcript.jsonl"
        append_records(transcript,
            {"ts": now - 9, "type": "USER_INPUT", "content": "Implement feature"},
            {"ts": now - 8, "type": "PLANNER_RESPONSE", "model": "Gemini 4 Neon", "input_tokens": 10},
            {"ts": now - 7, "type": "PLANNER_RESPONSE", "model": "Claude Sonnet", "output_tokens": 20})
        append_records(self.codex, {"timestamp": now - 6, "tool": "codex_ask", "model": "gpt-6.2-astra",
            "summary_preview": "[VERDICT:PASS]", "token_usage": {"input_tokens": 20, "cached_input_tokens": 5, "output_tokens": 10}})
        append_records(self.claude, {"timestamp": now - 5, "tool": "claude_run_task", "model": "claude-sonnet-5-5",
            "cost_usd": 0.023, "token_usage": {"input_tokens": 20, "cache_read_input_tokens": 2,
                                            "cache_creation_input_tokens": 3, "output_tokens": 15}})
        append_records(self.trace, {"ts": now - 4, "pool": "codex", "tool": "codex_run_task", "target_model": "gpt-6.2-sol"})
        write_json(self.config / "codex-mcp-active.json", {"active_calls": [{"call_id": "codex-job", "stage": "reasoning",
            "timestamp": now - 3, "reasoning_stream": "Inspecting", "output_stream": "Patch", "command_stream": "tests",
            "steps": [{"label": "Read module"}], "live_tokens": {"total_tokens": 91}}]})
        write_json(self.config / "claude-mcp-active.json", {"active_calls": {"claude-job": {"timestamp": now - 2,
            "model": "sonnet", "output_stream": "Implementing UI", "elapsed_ms": 2000}}})
        write_json(self.live, {
            "codex-job": {"pool": "codex", "ts": now - 4, "tool": "codex_run_task", "model": "gpt-6.2-sol", "prompt_preview": "edit parser"},
            "claude-job": {"pool": "claude_mcp", "ts": now - 3, "tool": "claude_start_task", "prompt_preview": "read interface"},
            "dispatch-only": {"pool": "codex", "ts": now - 1, "tool": "codex_start_task", "stage": "dispatching"},
        })
        write_json(self.review, {"v3-conversation": {"last_verdict": "BLOCK", "needs_review": True, "review_rounds": 2}})

        result = traffic.collect_traffic_snapshot("all", conversation_id="v3-conversation")
        expected = {"agy_gemini": 10, "agy_claude": 20, "codex": 30, "claude_mcp": 40}
        self.assertEqual({key: result["by_pool"][key]["total_tokens"] for key in expected}, expected)
        self.assertEqual(result["summary"]["total_tokens"], 100)
        self.assertEqual(result["summary"]["cost_usd"], 0.023)
        self.assertEqual({row["pool"] for row in result["by_model"]}, set(expected))
        records = result["work_records"]
        self.assertEqual([row["source"] for row in records], ["hook", "claude_mcp", "codex", "agy", "agy"])
        self.assertEqual((records[2]["input_tokens"], records[2]["cache_read_tokens"], records[2]["verdict"]), (15, 5, "PASS"))
        self.assertEqual(records[-1]["prompt_preview"], "Implement feature")
        activity = result["live_activity"]
        self.assertTrue(activity["active"])
        calls = {row["call_id"]: row for row in activity["active_calls"]}
        self.assertEqual(len(activity["active_calls"]), 3)
        self.assertEqual(set(calls), {"codex-job", "claude-job", "dispatch-only"})
        codex_call = calls["codex-job"]
        self.assertEqual((codex_call["prompt_preview"], codex_call["stage"], codex_call["reasoning_stream"],
                          codex_call["output_stream"], codex_call["command_stream"]),
                         ("edit parser", "reasoning", "Inspecting", "Patch", "tests"))
        self.assertEqual(codex_call["live_tokens"]["total_tokens"], 91)
        self.assertEqual(codex_call["steps"][0]["label"], "Read module")
        self.assertGreaterEqual(codex_call["elapsed_ms"], 3000)
        self.assertEqual(calls["claude-job"]["prompt_preview"], "read interface")
        self.assertEqual(calls["claude-job"]["output_stream"], "Implementing UI")
        self.assertEqual(activity["review_gate"]["review_rounds"], 2)


class McpTests(LocalRouterCase):
    def test_stdio_initialize_and_discover_tools_and_app_resource(self):
        requests = [("initialize", {"protocolVersion": "2026-01-26"}), ("tools/list", {}),
                    ("resources/list", {}), ("resources/read", {"uri": server.CONFIG_UI_URI})]
        lines = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n"
                        for i, (method, params) in enumerate(requests))
        run = subprocess.run([sys.executable, str(ROOT / "scripts/router_mcp_server.py")],
                             input=lines.encode(), capture_output=True, timeout=15, check=True)
        replies = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], list(range(len(requests))))
        initialized, tools, resources, read = [reply["result"] for reply in replies]
        self.assertEqual(initialized["protocolVersion"], "2026-01-26")
        self.assertEqual(set(initialized["capabilities"]), {"tools", "resources"})
        tool_map = {tool["name"]: tool for tool in tools["tools"]}
        app_tool = tool_map["router_app_get_overview"]
        self.assertEqual(app_tool["_meta"]["ui"]["visibility"], ["app"])
        self.assertTrue(app_tool["annotations"]["readOnlyHint"])
        self.assertEqual(app_tool["inputSchema"]["properties"]["range"]["enum"], ["today", "7d", "all"])
        for name in ("router_get_config", "router_update_routing", "router_get_traffic", "router_refresh_models"):
            self.assertEqual(tool_map[name]["_meta"]["ui"]["visibility"], ["model"])
        self.assertNotIn("router_app_save_config", tool_map)
        self.assertEqual(tool_map["router_open_configurator"]["_meta"]["com.google.antigravity/ui"]["entrypoints"], [
            {"type": "aux_pane", "title": "Model Router"}, {"type": "global", "title": "Model Router"},
        ])
        self.assertEqual(resources["resources"][0]["uri"], server.CONFIG_UI_URI)
        self.assertEqual(read["contents"][0]["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(read["contents"][0]["text"], server.UI_HTML_PATH.read_text(encoding="utf-8"))
        approvals = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["router"]["tools"]
        self.assertEqual(approvals["router_app_get_overview"], {"approval_mode": "approve"})
        self.assertNotIn("router_app_save_config", approvals)

    def test_overview_and_initial_open_share_payload_and_do_not_leak_discovery_secrets(self):
        quota = {"remaining_usd": 546.34, "keys": {"codex": {"today_tokens": 5}, "claude": {"today_tokens": 7}}}
        codex_secret, claude_secret, header_secret = "codex-test-key", "claude-test-key", "header-key"
        codex = {"provider_name": "Sub2API", "base_url": f"https://user:{codex_secret}@sub2api.test",
                 "api_key": codex_secret, "live_models": ["gpt-6.2-sol", "%63odex-test-key", header_secret],
                 "fetch_error": f"request failed with {codex_secret}"}
        claude = {"top_model": claude_secret, "aliases": {"sonnet": {"model": "claude-sonnet-5-5", "auth": claude_secret}},
                  "secrets": [claude_secret]}
        provider = {"_token": codex_secret, "_http_headers": {"X-Custom-Secret": header_secret}}
        write_json(self.review, {"v3-conversation": {"needs_review": True}, "other": {"updated_at": time.time()}})

        def call(name, args=None):
            with patch.object(server, "_write_stdout") as write:
                server._dispatch({"jsonrpc": "2.0", "id": 42, "method": "tools/call",
                                  "params": {"name": name, "arguments": args or {}}})
            reply = write.call_args.args[0]
            self.assertEqual(reply["id"], 42)
            self.assertNotIn("error", reply)
            result = reply["result"]
            self.assertFalse(result.get("isError"), result.get("content"))
            for secret in (codex_secret, claude_secret, header_secret, "%63odex-test-key"):
                self.assertNotIn(secret, json.dumps(result))
            return result["structuredContent"]

        with patch.object(server, "_app_discovery", None), \
             patch.object(server, "_quota_retry", None), \
             patch.object(server, "fetch_sub2api_quota", return_value=quota) as fetch, \
             patch.object(server, "discover_codex_models", return_value=codex) as discover_codex, \
             patch.object(server, "discover_claude_models", return_value=claude) as discover_claude, \
             patch.object(server, "_read_provider_config", return_value=provider), \
             patch.object(server, "_claude_settings", return_value=({}, {"ANTHROPIC_AUTH_TOKEN": claude_secret})):
            opened = call("router_open_configurator")
            self.assertEqual(opened, call("router_app_get_overview"))
            self.assertEqual(opened["traffic"]["range_key"], "7d")
            self.assertEqual(opened["policy"], server._load_policy())
            self.assertEqual(opened["quota"], quota)
            self.assertEqual(opened["discovery"]["codex"]["live_models"], ["gpt-6.2-sol"])
            self.assertEqual(opened["discovery"]["claude"]["aliases"]["sonnet"]["model"], "claude-sonnet-5-5")
            self.assertEqual(opened["discovery"]["claude"]["top_model"], "")
            self.assertEqual(opened["traffic"]["today_total_tokens"], 0)
            self.assertEqual(len(opened["review_principles"]), 4)
            selected = call("router_app_get_overview", {"range": "all", "conversation_id": "v3-conversation", "force_quota": True})
            self.assertEqual(selected["traffic"]["range_key"], "all")
            self.assertTrue(selected["traffic"]["review_gate"]["needs_review"])
            self.assertEqual(selected["traffic"]["review_gate"], selected["traffic"]["live_activity"]["review_gate"])
            fetch.assert_called_with(force=True)
            discover_codex.assert_called_once()
            discover_claude.assert_called_once()

    def test_agent_tools_keep_policy_update_discovery_sync_and_traffic(self):
        policy_path = self.home / "routing_policy.json"
        rules_path = self.home / "AGENTS.md"
        discovered = {"recommended_models": ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.2-new"]}
        with patch.object(server, "POLICY_PATH", policy_path), \
             patch.object(server, "AGENTS_MD_PATH", rules_path), \
             patch.object(server, "discover_codex_models", return_value=discovered), \
             patch.object(server, "fetch_codex_quota", return_value={}):
            config = server._call_tool("router_get_config", {})
            self.assertEqual(config["policy"], self.policy)
            self.assertEqual(config["discovery"], discovered)
            update = server._call_tool("router_update_routing", {"tiers": {"WORK": {"reasoning_effort": "high"}}})
            self.assertTrue(update["saved"])
            self.assertEqual(update["policy"]["tiers"]["T2"]["reasoning_effort"], "high")
            self.assertIn("Khazix", rules_path.read_text(encoding="utf-8"))
            refresh = server._call_tool("router_refresh_models", {"sync_allowed": True})
            self.assertTrue(refresh["synced"])
            self.assertEqual(refresh["policy"]["allowed_models"], discovered["recommended_models"])
            self.assertEqual(server._call_tool("router_get_traffic", {"range": "today"})["range_key"], "today")

    def test_automatic_quota_backoff_and_manual_refresh(self):
        unavailable = {"error": "quota endpoint offline"}
        available = {"remaining_usd": 30}
        with patch.object(server, "_quota_retry", None), \
             patch.object(server, "fetch_sub2api_quota", side_effect=[unavailable, available, available]) as fetch:
            self.assertEqual(server._get_overview_quota(False), unavailable)
            self.assertEqual(server._get_overview_quota(False), unavailable)
            fetch.assert_called_once_with(force=False)
            self.assertEqual(server._get_overview_quota(True), available)
            fetch.assert_called_with(force=True)
            self.assertEqual(server._get_overview_quota(False), available)
            self.assertEqual(fetch.call_count, 3)


class Markup(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class MonitorMarkupTests(unittest.TestCase):
    def test_self_contained_csp_and_read_only_markup(self):
        source = server.UI_HTML_PATH.read_text(encoding="utf-8")
        tags = Markup(source).tags
        self.assertFalse({"form", "input", "select", "textarea"} & {tag for tag, _ in tags})
        for tag, attrs in tags:
            if tag in {"script", "link"}:
                self.assertNotIn("src", attrs)
                self.assertNotIn("href", attrs)
            self.assertFalse(any(name.startswith("on") or name in {"style", "contenteditable"} for name in attrs))
        csp = next(attrs["content"] for tag, attrs in tags if tag == "meta" and attrs.get("http-equiv") == "Content-Security-Policy")
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        for tag in ("style", "script"):
            block = re.search(fr"<{tag}>(.*?)</{tag}>", source, re.DOTALL)[1]
            digest = base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()
            self.assertIn(f"{tag}-src 'sha256-{digest}'", csp)
        for marker in ("ui/initialize", "ui/notifications/initialized", "ui/notifications/tool-result",
                       "ui/notifications/host-context-changed", "tools/call", "router_app_get_overview",
                       "router_app_get_live_delta", "document.hidden", "visibilitychange",
                       "HOT_ACTIVE_MS = 120", "COLD_POLL_MS = 8000"):
            self.assertIn(marker, source)
        self.assertNotIn("router_app_save_config", source)


class ReviewTimeoutAndCwdGuardTests(LocalRouterCase):
    def test_mcp_tool_call_injects_workspace_cwd_and_150s_timeout_cap(self):
        payload = self.event(
            "mcp_tool_call",
            {"ServerName": "codex", "ToolName": "codex_ask", "Arguments": {"prompt": "[ROUTE:REVIEW] diff", "timeout_sec": 600}},
            workspacePaths=[r"d:\projects\HD2Dgame"],
        )
        with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500, "used_percent": 10}):
            res = pre._handle(payload, self.policy)
        self.assertEqual(res["decision"], "allow")
        args = res["overwrite"]["Arguments"]
        self.assertEqual(args["model"], "gpt-6.2-astra")
        self.assertEqual(args["reasoning_effort"], "medium")
        self.assertEqual(args["cwd"], r"d:\projects\HD2Dgame")
        self.assertEqual(args["timeout_sec"], 150)

    def test_stale_or_bloated_review_thread_is_stripped_to_fresh_thread(self):
        old_ts = time.time() - 600
        append_records(
            self.codex,
            {"ts": old_ts, "tool": "codex_ask", "sandbox": "read-only", "thread_id": "th-old", "token_usage": {"total_tokens": 12000}},
            {"ts": time.time() - 30, "tool": "codex_ask", "sandbox": "read-only", "thread_id": "th-fat", "token_usage": {"total_tokens": 52000}},
        )
        for stale_tid in ("th-old", "th-fat"):
            payload = self.event("codex_ask", {"prompt": "[ROUTE:REVIEW] round 2", "thread_id": stale_tid, "cwd": r"d:\projects\HD2Dgame"})
            with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500, "used_percent": 10}):
                res = pre._handle(payload, self.policy)
            self.assertEqual(res["decision"], "allow")
            self.assertNotIn("thread_id", res["overwrite"])

    def test_fresh_compact_review_thread_is_preserved(self):
        append_records(
            self.codex,
            {"ts": time.time() - 60, "tool": "codex_ask", "sandbox": "read-only", "thread_id": "th-fresh", "token_usage": {"total_tokens": 15000}},
        )
        payload = self.event("codex_ask", {"prompt": "[ROUTE:REVIEW] round 2", "thread_id": "th-fresh", "cwd": r"d:\projects\HD2Dgame"})
        with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 500, "used_percent": 10}):
            res = pre._handle(payload, self.policy)
        self.assertEqual(res["decision"], "allow")
        self.assertEqual(res["overwrite"]["thread_id"], "th-fresh")


if __name__ == "__main__":
    unittest.main()
