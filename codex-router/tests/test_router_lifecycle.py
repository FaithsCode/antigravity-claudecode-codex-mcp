from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import codex_discovery as discovery
import codex_router_hook as pre
import review_gate_hook as gate
import router_mcp_server as server
import traffic_analytics as traffic


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def log(path, *values):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(value) + "\n" for value in values), encoding="utf-8")


class RouterFixture(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.config = self.root / ".gemini/config"
        self.live = self.root / "live_router_state.json"
        self.state = self.root / "review_gate_state.json"
        self.trace = self.root / "router_trace.jsonl"
        self.codex = self.config / "codex-mcp-telemetry.jsonl"
        self.claude = self.config / "claude-mcp-telemetry.jsonl"
        stack.enter_context(patch.object(Path, "home", return_value=self.root))
        stack.enter_context(patch.dict("os.environ", {"CODEX_TELEMETRY_FILE": str(self.codex),
                                                     "CLAUDE_TELEMETRY_FILE": str(self.claude),
                                                     "CODEX_ACTIVE_FILE": "", "CLAUDE_ACTIVE_FILE": "",
                                                     "CLAUDE_MCP_REPO": ""}))
        for module in (pre, gate, traffic):
            stack.enter_context(patch.object(module, "LIVE_PATH", self.live))
            stack.enter_context(patch.object(module, "TRACE_PATH", self.trace))
        for module in (gate, traffic):
            stack.enter_context(patch.object(module, "REVIEW_PATH", self.state))
        stack.enter_context(patch.object(gate, "ROOT", self.root))
        stack.enter_context(patch.object(discovery, "QUOTA_CACHE_PATH", self.root / "quota_cache.json"))
        self.policy = server._load_policy()
        self.policy["quota_thresholds"]["codex"]["enabled"] = False
        self.policy["write_guard"]["mode"] = "off"
        dump(self.root / "routing_policy.json", self.policy)
        self.stop = {"conversationId": "c", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}

    def payload(self, tool, args=None, call_id="call", **extra):
        return {"conversationId": "c", "toolCall": {"name": tool, "args": args or {}, "id": call_id}, **extra}

    def state_for(self, cid="c"):
        return gate.read_json(self.state).get(cid, {})

    def dirty(self):
        gate.handle_event("PostToolUse", self.payload("edit_file", {"Path": "module.PY"}))
        self.assertEqual(self.state_for()["last_verdict"], "PENDING")

    def test_wrapped_review_and_claude_guard(self):
        payload = self.payload("call_mcp_tool", {"ServerName": "codex", "ToolName": "codex_ask",
                                                "Arguments": {"prompt": "[ROUTE:REVIEW] inspect diff"}})
        result = pre._handle(payload, self.policy)
        args = result["overwrite"]["Arguments"]
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(args["model"], "gpt-6.2-astra")
        self.assertTrue(args["prompt"].endswith(pre._REVIEW_CONTRACT))
        self.assertNotIn("overwrite", pre._route_codex_call("codex_ask", args, True, self.policy))
        self.assertEqual(pre.read_json(self.live)["call"]["stage"], "dispatching")
        self.assertEqual(pre._handle(self.payload("mcp__claude__claude_ask", {"model": "haiku", "prompt": "[ROUTE:DEEP]"}), self.policy)["overwrite"]["model"], "opus")
        self.assertEqual(pre._handle(self.payload("claude_run_task", {"prompt": "write UI"}), self.policy)["overwrite"]["model"], "sonnet")
        fast_haiku = pre._handle(self.payload("claude_ask", {"model": "haiku", "prompt": "[ROUTE:FAST]"}), self.policy)
        self.assertEqual(fast_haiku["decision"], "allow")
        self.assertEqual(fast_haiku["overwrite"]["model"], "haiku")
        self.assertTrue(fast_haiku["overwrite"]["disable_tools"])

    def test_fuse_for_both_and_warning_keeps_astra(self):
        self.policy["quota_thresholds"]["codex"]["enabled"] = True
        with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "remaining_usd": 5}):
            for tool in ("codex_run_task", "claude_ask"):
                self.assertEqual(pre._handle(self.payload(tool), self.policy)["decision"], "deny")
            self.assertFalse(self.live.exists())
        with patch.object(pre, "fetch_sub2api_quota", return_value={"available": True, "used_percent": 85}):
            result = pre._handle(self.payload("codex_ask", {"prompt": "[ROUTE:DEEP] review"}), self.policy)
            self.assertEqual(result["overwrite"]["model"], "gpt-6.2-astra")

    def test_post_review_lifecycle(self):
        self.dirty()
        self.assertEqual(gate.handle_event("Stop", self.stop)["decision"], "continue")
        for verdict in ("BLOCK", "PASS"):
            prompt = "[ROUTE:REVIEW] inspect " + verdict
            payload = self.payload("codex_ask", {"prompt": prompt}, call_id=verdict)
            pre._handle(payload, self.policy)
            log(self.codex, {"timestamp": time.time(), "tool": "codex_ask", "model": "gpt-6.2-astra",
                             "call_id": verdict, "prompt_preview": prompt, "summary_preview": f"[VERDICT:{verdict}]"})
            self.assertEqual(gate.handle_event("PostToolUse", payload), {})
            self.assertNotIn(verdict, pre.read_json(self.live))
            self.assertEqual(self.state_for()["last_verdict"], verdict)
            if verdict == "BLOCK":
                self.assertEqual(self.state_for()["review_rounds"], 1)
                self.assertIn("静默修复", gate.handle_event("Stop", self.stop)["reason"])
        self.assertFalse(self.state_for()["needs_review"])
        self.assertEqual(self.state_for()["review_rounds"], 0)
        self.assertEqual(self.state_for()["stop_blocks_this_turn"], 0)
        self.assertEqual(gate.handle_event("Stop", self.stop), {})

    def test_stop_ignores_foreign_and_stale_pass_and_accepts_current(self):
        self.dirty()
        changed = self.state_for()["last_code_change_ts"]
        row = {"tool": "codex_ask", "model": "gpt-6.2-astra", "summary_preview": "[VERDICT:PASS]"}
        log(self.codex, {**row, "conversation_id": "c", "timestamp": changed - 1},
            {**row, "conversation_id": "unrelated", "timestamp": time.time()})
        self.assertEqual(gate.handle_event("Stop", self.stop)["decision"], "continue")
        self.assertEqual(gate.handle_event("Stop", {**self.stop, "fullyIdle": False}), {})
        self.assertEqual(gate.handle_event("Stop", {**self.stop, "terminationReason": "CANCELLED"}), {})
        review = self.payload("codex_ask", {"prompt": "[ROUTE:REVIEW] inspect the diff"}, call_id="current-review")
        pre._handle(review, self.policy)
        log(self.codex, {**row, "conversation_id": "c", "timestamp": time.time(), "call_id": "current-review"})
        self.assertEqual(gate.handle_event("Stop", self.stop), {})
        self.assertFalse(self.state_for()["needs_review"])

    def test_escalation_caps(self):
        self.dirty()
        for _ in range(6):
            self.assertEqual(gate.handle_event("Stop", self.stop)["decision"], "continue")
        self.assertEqual(gate.handle_event("Stop", self.stop), {})
        self.assertFalse(self.state_for()["needs_review"])
        self.assertEqual(list(gate.read_records(self.trace))[-1]["event"], "review_gate_escalated")
        dump(self.state, {"c": {"needs_review": True, "last_verdict": "BLOCK", "review_rounds": 3}})
        self.assertEqual(gate.handle_event("Stop", self.stop), {})
        self.assertFalse(self.state_for()["needs_review"])

    def test_only_successful_source_changes_and_latest_50(self):
        for path in ("readme.md", "config.txt", "quota_cache.json", "live_router_state.json", "history.jsonl"):
            gate.handle_event("PostToolUse", self.payload("write_file", {"Path": path}))
        gate.handle_event("PostToolUse", self.payload("codex_run_task", error="Failed"))
        self.assertFalse(self.state_for())
        for i in range(55):
            gate.handle_event("PostToolUse", self.payload("write_file", {"Path": "src.js"}, conversationId=str(i)))
        states = gate.read_json(self.state)
        self.assertEqual(len(states), 50)
        self.assertNotIn("0", states)
        self.assertIn("54", states)

    def test_async_status_and_telemetry(self):
        for provider in ("codex", "claude"):
            payload = self.payload(f"{provider}_start_task", {"prompt": "edit source"}, call_id=provider)
            pre._handle(payload, self.policy)
            gate.handle_event("PostToolUse", {**payload, "toolResponse": {"structuredContent": {"status": "running", "job_id": provider}}})
            self.assertEqual(pre.read_json(self.live)[provider]["stage"], "async_running")
        self.assertFalse(self.state_for())
        status = self.payload("claude_task_status", {"job_id": "claude"}, toolResponse={"status": "completed"})
        gate.handle_event("PostToolUse", status)
        snapshot = self.state_for()
        self.assertEqual(snapshot["last_author"], "claude")
        gate.handle_event("PostToolUse", status)
        self.assertEqual(self.state_for(), snapshot)
        self.assertNotIn("claude", pre.read_json(self.live))
        log(self.codex, {"tool": "codex_start_task", "job_id": "codex", "status": "completed", "timestamp": time.time()})
        self.assertEqual(gate.handle_event("Stop", self.stop)["decision"], "continue")
        self.assertEqual(self.state_for()["last_author"], "codex")
        self.assertFalse(pre.read_json(self.live))

    def test_summary_costs_live_dedup_and_work_order(self):
        now = time.time()
        transcript = self.root / ".gemini/antigravity/brain/c/transcript.jsonl"
        log(transcript, {"created_at": now - 4, "type": "PLANNER_RESPONSE", "model": "Gemini", "input_tokens": 9},
            {"created_at": now - 3, "type": "PLANNER_RESPONSE", "model": "Claude Sonnet", "output_tokens": 5})
        log(self.codex, {"timestamp": now - 2, "model": "gpt-6.2-astra", "summary_preview": "[VERDICT:PASS]",
                         "token_usage": {"input_tokens": 10, "cached_input_tokens": 8, "output_tokens": 3}})
        log(self.claude, {"timestamp": now - 1, "model": "claude-sonnet-5-5", "cost_usd": 0.05,
                          "token_usage": {"input_tokens": 1, "cache_read_input_tokens": 2,
                                          "cache_creation_input_tokens": 3, "output_tokens": 4}})
        log(self.trace, {"ts": now, "tool": "review_gate_escalated", "status": "escalated"})
        dump(self.config / "claude-mcp-active.json", {"active": [{"call_id": "rich", "job_id": "job",
             "timestamp": now - 1, "tool": "claude_start_task", "model": "sonnet", "output_stream": "stream"}]})
        dump(self.live, {"rich": {"pool": "claude_mcp", "job_id": "job", "ts": now - 2},
                         "stale": {"pool": "codex", "ts": now - 1201}})
        self.dirty()
        snap = traffic.collect_traffic_snapshot("all", "c", 3)
        self.assertEqual(tuple(snap["by_pool"]), ("agy_gemini", "agy_claude", "codex", "claude_mcp", "other"))
        self.assertEqual(snap["by_pool"]["claude_mcp"]["cost_usd"], 0.05)
        self.assertEqual(snap["by_pool"]["codex"]["input_tokens"], 2)
        hook, claude, codex = snap["work_records"]
        self.assertEqual((hook["source"], claude["total_tokens"], codex["verdict"]), ("hook", 10, "PASS"))
        calls = snap["live_activity"]["active_calls"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["output_stream"], "stream")
        self.assertTrue(snap["live_activity"]["review_gate"]["needs_review"])

    def test_quota_queries_both_and_redacts_reflected_secret(self):
        token = "fake-secret-from-claude-settings"
        dump(self.root / ".claude/settings.json", {"model": token, "env": {"ANTHROPIC_AUTH_TOKEN": token,
             "ANTHROPIC_BASE_URL": f"https://example.test?auth={token}", "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5"}})
        claude = discovery.discover_claude_models()
        self.assertEqual(claude["base_url"], "https://example.test")
        self.assertEqual(set(claude["aliases"]), {"sonnet", "opus", "fable", "haiku"})
        self.assertNotIn(token, json.dumps(claude))

        codex = {"base_url": "https://example.test/v1", "provider_name": "Sub2API", "_token": "codex-fixture"}
        calls = []

        def query(base, headers):
            calls.append((base, headers["Authorization"]))
            return {"remaining": 60, "planName": token, "subscription": {"monthly_limit_usd": 100, "monthly_usage_usd": 40},
                    "usage": {"today": {"actual_cost": 2, "requests": 3, "total_tokens": 4}}}, ""

        with patch.object(discovery, "_read_provider_config", return_value=codex), patch.object(discovery, "_query_usage", side_effect=query):
            result = discovery.fetch_sub2api_quota()
            self.assertTrue(discovery.fetch_codex_quota()["cached"])
        self.assertCountEqual(calls, [("https://example.test/v1", "Bearer codex-fixture"),
                                      ("https://example.test", f"Bearer {token}")])
        self.assertEqual(result["monthly_usage_usd"], 40)
        self.assertEqual(result["today_actual_cost"], 4)
        self.assertEqual(result["keys"]["claude"]["today_tokens"], 4)
        self.assertNotIn(token, json.dumps(result))

    def test_usage_url_and_auth_header(self):
        from io import BytesIO
        from unittest.mock import Mock

        opener = Mock()
        opener.open.side_effect = lambda *a, **k: BytesIO(b'{"remaining": 60}')
        with patch.object(discovery.urllib.request, "build_opener", return_value=opener):
            for base in ("https://example.test", "https://example.test/v1"):
                self.assertEqual(discovery._query_usage(base, {"Authorization": "Bearer fixture"}), ({"remaining": 60}, ""))
                request = opener.open.call_args.args[0]
                self.assertEqual(request.full_url, "https://example.test/v1/usage")
                self.assertEqual(request.get_header("Authorization"), "Bearer fixture")

    def test_stop_recovers_post_telemetry_race(self):
        self.dirty()
        prompt = "[ROUTE:DEEP] inspect the diff after the edit"
        payload = self.payload("codex_ask", {"prompt": prompt})
        pre._handle(payload, self.policy)
        requested = self.state_for()["review_requested_ts"]
        gate.handle_event("PostToolUse", payload)
        self.assertTrue(self.state_for()["needs_review"])
        log(self.codex, {"tool": "codex_ask", "model": "gpt-6.2-astra", "status": "completed",
                         "timestamp": requested, "call_id": "call",
                         "prompt_preview": prompt, "summary_preview": "[VERDICT:PASS]"})
        self.assertEqual(gate.handle_event("Stop", self.stop), {})
        self.assertEqual(self.state_for()["last_verdict"], "PASS")

    def test_fallback_verdicts(self):
        self.assertEqual(gate._verdict("Review verdict: PASS. No blockers found.", strict=False), "")
        self.assertEqual(gate._verdict("PASS, except an actual data loss issue", strict=False), "BLOCK")
        self.assertEqual(gate._verdict("Everything looks fine", strict=False), "")
        self.assertEqual(gate._verdict("PASS", strict=True), "")

    def test_quota_one_key_available(self):
        codex = {"base_url": "https://example.test", "provider_name": "Sub2API", "_token": "codex-fixture"}

        def query(base, headers):
            if "Authorization" not in headers:
                return {}, "missing endpoint or key"
            return {"remaining": 50, "usage": {"total": {"requests": 1}}}, ""

        with patch.object(discovery, "_read_provider_config", return_value=codex), patch.object(discovery, "_query_usage", side_effect=query):
            result = discovery.fetch_sub2api_quota(force=True)
        self.assertTrue(result["available"])
        self.assertIn("claude", result["error"])
        self.assertEqual(result["keys"]["claude"]["total_requests"], 0)
        self.assertEqual(result["total_requests"], 1)


if __name__ == "__main__":
    unittest.main()

