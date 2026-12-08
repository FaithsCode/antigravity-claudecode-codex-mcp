"""Tests for live delta cursors, turn records, quota fingerprints, and UI CSP."""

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

import codex_discovery as cd  # noqa: E402
import codex_router_hook as hook  # noqa: E402
import router_mcp_server as server  # noqa: E402
import traffic_analytics as ta  # noqa: E402
import update_ui_csp as csp  # noqa: E402


class ModelRouterUiAndDeltaTests(unittest.TestCase):
    def test_ui_csp_valid_and_no_unsafe_eval(self):
        html_path = _ROOT / "ui" / "configurator.html"
        self.assertTrue(csp.update_or_check(html_path, check_only=True))
        html = html_path.read_text(encoding="utf-8")
        self.assertNotIn("unsafe-eval", html)
        self.assertNotIn("https://", html)
        self.assertIn("router_app_get_live_delta", html)
        self.assertIn("camp-canvas", html)
        self.assertIn("刘备", html)
        self.assertIn("诸葛亮", html)
        self.assertIn("关羽", html)

    def test_live_delta_unicode_cursors_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            active = cfg / "codex-mcp-active.json"
            now_iso = datetime.now().astimezone().isoformat()
            active.write_text(json.dumps({
                "active": [{
                    "call_id": "c1", "tool": "codex_ask", "model": "gpt-6.2-astra",
                    "stage": "reasoning", "reasoning_stream": "中文🔥思考1 ", "output_stream": "",
                    "updated_at": now_iso,
                }],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_ACTIVE_FILE": str(active), "CLAUDE_ACTIVE_FILE": str(cfg / "none.json")}):
                d1 = ta.collect_live_delta({})
                s1 = d1["active_calls"][0]["streams"]["reasoning_stream"]
                self.assertEqual(s1["delta"], "中文🔥思考1 ")
                self.assertFalse(s1["reset"])

                # Append second chunk
                active.write_text(json.dumps({
                    "active": [{
                        "call_id": "c1", "tool": "codex_ask", "model": "gpt-6.2-astra",
                        "stage": "reasoning", "reasoning_stream": "中文🔥思考1 +后续 ", "output_stream": "",
                        "updated_at": now_iso,
                    }],
                }), encoding="utf-8")
                d2 = ta.collect_live_delta({"c1:reasoning_stream": s1["cursor"]})
                s2 = d2["active_calls"][0]["streams"]["reasoning_stream"]
                self.assertEqual(s2["delta"], "+后续 ")
                self.assertFalse(s2["reset"])

                # Truncated/reset stream
                active.write_text(json.dumps({
                    "active": [{
                        "call_id": "c1", "tool": "codex_ask", "model": "gpt-6.2-astra",
                        "stage": "reasoning", "reasoning_stream": "新 ", "output_stream": "",
                        "updated_at": now_iso,
                    }],
                }), encoding="utf-8")
                d3 = ta.collect_live_delta({"c1:reasoning_stream": s2["cursor"]})
                s3 = d3["active_calls"][0]["streams"]["reasoning_stream"]
                self.assertTrue(s3["reset"])
                self.assertEqual(s3["delta"], "新 ")

        res = server._call_tool("router_app_get_live_delta", {"cursors": {}})
        self.assertIn("active", res)
        self.assertIn("review_gate", res)

    def test_turn_records_aggregation_and_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            brain = home / ".gemini" / "antigravity" / "brain" / "conv-123"
            brain.mkdir(parents=True)
            now = datetime.now().astimezone()
            ts1 = now.isoformat()
            (brain / "transcript.jsonl").write_text("\n".join([
                json.dumps({"type": "USER_INPUT", "ts": ts1, "content": "<USER_REQUEST>修复路由余额</USER_REQUEST>"}),
                json.dumps({"type": "PLANNER_RESPONSE", "ts": ts1, "model": "gemini-4-neon-medium", "tool_calls": [{"name": "codex_ask"}], "input_tokens": 100, "output_tokens": 20}),
            ]) + "\n", encoding="utf-8")
            codex_tel = home / "codex.jsonl"
            codex_tel.write_text(json.dumps({
                "ts": ts1, "conversation_id": "conv-123", "cwd": r"D:\projects\RouterApp",
                "tool": "codex_ask", "model": "gpt-6.2-astra", "status": "completed",
                "prompt_preview": "[ROUTE:REVIEW] 审查代码", "summary_preview": "[VERDICT:PASS]\nok",
                "token_usage": {"input_tokens": 500, "output_tokens": 50},
            }) + "\n", encoding="utf-8")
            with patch.object(Path, "home", return_value=home), patch.dict(
                os.environ, {"CODEX_TELEMETRY_FILE": str(codex_tel), "CLAUDE_TELEMETRY_FILE": str(home / "no.jsonl")},
            ):
                snap = ta.collect_traffic_snapshot("today")
            self.assertTrue(snap["turn_records"])
            tr = snap["turn_records"][0]
            self.assertEqual(tr["project_name"], "RouterApp")
            self.assertIn("修复路由余额", tr["conversation_title"])
            self.assertEqual(tr["task_short"], "代码审查")
            self.assertEqual(tr["verdict"], "PASS")
            self.assertEqual(len(tr["details"]), 2)

    def test_quota_upgrade_600_to_1800_and_key_switch_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            qcache = Path(tmp) / "quota_cache.json"
            pinfo1 = {"base_url": "https://sub.example.com/v1", "_token": "sk-old-1", "provider_name": "Sub2API"}
            pinfo2 = {"base_url": "https://sub.example.com/v1", "_token": "sk-new-2", "provider_name": "Sub2API"}
            pinfo_hdr1 = {"base_url": "https://sub.example.com/v1", "_http_headers": {"X-API-Key": "k1"}, "provider_name": "Sub2API"}
            pinfo_hdr2 = {"base_url": "https://sub.example.com/v1", "_http_headers": {"X-API-Key": "k2"}, "provider_name": "Sub2API"}
            claude_env = {"ANTHROPIC_BASE_URL": "https://sub.example.com", "ANTHROPIC_AUTH_TOKEN": "sk-old-1"}
            resp_600 = ({"remaining": 100, "planName": "Pro600", "subscription": {"monthly_limit_usd": 600, "monthly_usage_usd": 500, "expires_at": "2026-12-31"}}, "")
            resp_1800 = ({"remaining": 1300, "planName": "Max1800", "subscription": {"monthly_limit_usd": 1800, "monthly_usage_usd": 500, "expires_at": "2026-12-31"}}, "")

            with patch.object(cd, "QUOTA_CACHE_PATH", qcache), patch.object(
                cd, "_claude_settings", return_value=({}, claude_env),
            ), patch.object(cd, "_read_provider_config", return_value=pinfo1), patch.object(
                cd, "_query_usage", return_value=resp_600,
            ):
                q1 = cd.fetch_sub2api_quota(force=True)
                self.assertEqual(q1["monthly_limit_usd"], 600.0)
                self.assertTrue(q1["shared_billing"])

            # Same key, upgraded 600 -> 1800 with force=True
            with patch.object(cd, "QUOTA_CACHE_PATH", qcache), patch.object(
                cd, "_claude_settings", return_value=({}, claude_env),
            ), patch.object(cd, "_read_provider_config", return_value=pinfo1), patch.object(
                cd, "_query_usage", return_value=resp_1800,
            ):
                q2 = cd.fetch_sub2api_quota(force=True)
                self.assertEqual(q2["monthly_limit_usd"], 1800.0)
                self.assertTrue(q2["limit_changed"])

            # Key changed within TTL -> invalidates cache immediately; if upstream fails, do not serve old card balance
            with patch.object(cd, "QUOTA_CACHE_PATH", qcache), patch.object(
                cd, "_claude_settings", return_value=({}, claude_env),
            ), patch.object(cd, "_read_provider_config", return_value=pinfo2), patch.object(
                cd, "_query_usage", return_value=({}, "HTTP 502"),
            ):
                q3 = cd.fetch_sub2api_quota(force=False, cache_ttl_sec=60)
                self.assertFalse(q3["available"])
                self.assertIsNone(q3["remaining_usd"])
                self.assertTrue(q3["channel_changed"])

            # Legacy cache missing fingerprints -> treated as untrusted and invalidated
            qcache.write_text(json.dumps({"available": True, "fetched_at": 9e12, "remaining_usd": 999, "keys": {"codex": {}, "claude": {}}}), encoding="utf-8")
            with patch.object(cd, "QUOTA_CACHE_PATH", qcache), patch.object(
                cd, "_claude_settings", return_value=({}, claude_env),
            ), patch.object(cd, "_read_provider_config", return_value=pinfo_hdr1), patch.object(
                cd, "_query_usage", return_value=resp_600,
            ) as qmock:
                q_legacy = cd.fetch_sub2api_quota(force=False, cache_ttl_sec=60)
                self.assertTrue(qmock.called)
                self.assertEqual(q_legacy["remaining_usd"], 100.0)

            # Custom auth header (X-API-Key) rotation invalidates cache
            with patch.object(cd, "QUOTA_CACHE_PATH", qcache), patch.object(
                cd, "_claude_settings", return_value=({}, claude_env),
            ), patch.object(cd, "_read_provider_config", return_value=pinfo_hdr2), patch.object(
                cd, "_query_usage", return_value=resp_1800,
            ):
                q_rot = cd.fetch_sub2api_quota(force=False, cache_ttl_sec=60)
                self.assertTrue(q_rot["channel_changed"])
                self.assertEqual(q_rot["monthly_limit_usd"], 1800.0)

    def test_live_delta_cross_chunk_secret_and_4000_rolling_window_and_split_fuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            active = cfg / "codex-mcp-active.json"
            now_iso = datetime.now().astimezone().isoformat()
            secret = "sk-SecretCanaryValue99999"
            # Secret split across boundary + full redaction before slicing
            active.write_text(json.dumps({
                "active": [{
                    "call_id": "c-sec", "tool": "codex_ask", "model": "gpt-6.2-astra",
                    "stage": "output", "output_stream": f"head {secret} tail", "updated_at": now_iso,
                }],
            }), encoding="utf-8")
            with patch.dict(os.environ, {
                "CODEX_ACTIVE_FILE": str(active), "CLAUDE_ACTIVE_FILE": str(cfg / "none.json"),
                "ANTHROPIC_API_KEY": secret,
            }):
                d1 = ta.collect_live_delta({}, max_chunk=8)
                s1 = d1["active_calls"][0]["streams"]["output_stream"]
                d2 = ta.collect_live_delta({"c-sec:output_stream": s1["cursor"]}, max_chunk=50)
                s2 = d2["active_calls"][0]["streams"]["output_stream"]
                combined = s1["delta"] + s2["delta"]
                self.assertNotIn("CanaryValue", combined)
                self.assertIn("[REDACTED]", combined)

            # Opaque cursor contains no raw secret text, and short text without trailing space delivers immediately
            active.write_text(json.dumps({
                "active": [{
                    "call_id": "c-part", "tool": "codex_ask", "model": "gpt-6.2-astra",
                    "stage": "output", "output_stream": "短句无尾随空格", "updated_at": now_iso,
                }],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_ACTIVE_FILE": str(active), "CLAUDE_ACTIVE_FILE": str(cfg / "none.json")}):
                p1 = ta.collect_live_delta({})["active_calls"][0]["streams"]["output_stream"]
                self.assertEqual(p1["delta"], "短句无尾随空格")
                self.assertNotIn("短句", json.dumps(p1["cursor"], ensure_ascii=False))

            # Duplicate 64-char anchor later in stream must not drop delta
            dup_block = "X" * 64 + " "
            active.write_text(json.dumps({
                "active": [{
                    "call_id": "c-dup", "tool": "codex_ask", "model": "gpt-6.2-astra",
                    "stage": "output", "output_stream": "start " + dup_block, "updated_at": now_iso,
                }],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_ACTIVE_FILE": str(active), "CLAUDE_ACTIVE_FILE": str(cfg / "none.json")}):
                du1 = ta.collect_live_delta({})["active_calls"][0]["streams"]["output_stream"]
                active.write_text(json.dumps({
                    "active": [{
                        "call_id": "c-dup", "tool": "codex_ask", "model": "gpt-6.2-astra",
                        "stage": "output", "output_stream": "start " + dup_block + "middle " + dup_block, "updated_at": now_iso,
                    }],
                }), encoding="utf-8")
                du2 = ta.collect_live_delta({"c-dup:output_stream": du1["cursor"]})["active_calls"][0]["streams"]["output_stream"]
                self.assertEqual(du2["delta"], "middle " + dup_block)

            # 4000-char rolling window keeps length=4000 but advances via tail anchor
            win1 = ("A" * 3950) + ("B" * 49) + " "
            active.write_text(json.dumps({
                "active": [{
                    "call_id": "c-roll", "tool": "codex_ask", "model": "gpt-6.2-astra",
                    "stage": "output", "output_stream": win1, "updated_at": now_iso,
                }],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_ACTIVE_FILE": str(active), "CLAUDE_ACTIVE_FILE": str(cfg / "none.json")}):
                r1 = ta.collect_live_delta({})["active_calls"][0]["streams"]["output_stream"]
                win2 = win1[19:] + "NEW_TAIL_19_CHARS! "
                self.assertEqual(len(win2), 4000)
                active.write_text(json.dumps({
                    "active": [{
                        "call_id": "c-roll", "tool": "codex_ask", "model": "gpt-6.2-astra",
                        "stage": "output", "output_stream": win2, "updated_at": now_iso,
                    }],
                }), encoding="utf-8")
                r2 = ta.collect_live_delta({"c-roll:output_stream": r1["cursor"]})["active_calls"][0]["streams"]["output_stream"]
                self.assertFalse(r2["reset"])
                self.assertEqual(r2["delta"], "NEW_TAIL_19_CHARS! ")

        # Single-side timeout on distinct endpoints must NOT mark shared_billing=True or block healthy Codex
        with tempfile.TemporaryDirectory() as qtmp:
            qcache = Path(qtmp) / "qc.json"
            p_codex = {"base_url": "https://codex.example.com/v1", "_token": "sk-c", "provider_name": "Codex"}
            c_env = {"ANTHROPIC_BASE_URL": "https://openrouter.example.com", "ANTHROPIC_AUTH_TOKEN": "sk-o"}
            def fake_query(url, _hdrs):
                if "codex" in url:
                    return ({}, "timeout")
                return ({"remaining": 0.5, "subscription": {"monthly_limit_usd": 100, "monthly_usage_usd": 99.5}}, "")
            with patch.object(cd, "QUOTA_CACHE_PATH", qcache), patch.object(
                cd, "_read_provider_config", return_value=p_codex,
            ), patch.object(cd, "_claude_settings", return_value=({}, c_env)), patch.object(
                cd, "_query_usage", side_effect=fake_query,
            ):
                q_split = cd.fetch_sub2api_quota(force=True)
                self.assertFalse(q_split["shared_billing"])
                policy = json.loads((_ROOT / "routing_policy.json").read_text(encoding="utf-8"))
                with patch.object(hook, "fetch_sub2api_quota", return_value=q_split):
                    self.assertEqual(hook._evaluate_codex_quota(policy, "codex")[0], "normal")
                    self.assertEqual(hook._evaluate_codex_quota(policy, "claude")[0], "stop")

    def test_mcp_config_approves_live_delta_and_call_result_under_1mib(self):
        cfg = json.loads((_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        tools_cfg = cfg["mcpServers"]["router"]["tools"]
        self.assertEqual(tools_cfg.get("router_app_get_live_delta"), {"approval_mode": "approve"})

        with patch.object(server, "_get_overview_quota", return_value={"remaining_usd": 500.0}), \
             patch.object(server, "_get_app_discovery", return_value={}):
            for tool_name in ("router_open_configurator", "router_app_get_overview"):
                res = server.handle_message({"method": "tools/call", "params": {"name": tool_name, "arguments": {}}})
                text_out = res["content"][0]["text"]
                self.assertTrue(text_out.startswith("[Model Router · Overview]"))
                self.assertLess(len(text_out), 256)
                payload_bytes = len(json.dumps(res, ensure_ascii=False).encode("utf-8"))
                self.assertLess(payload_bytes, 700_000)

            delta_res = server.handle_message({"method": "tools/call", "params": {"name": "router_app_get_live_delta", "arguments": {"cursors": {}}}})
            self.assertTrue(delta_res["content"][0]["text"].startswith("[Model Router · Live Delta]"))
            self.assertLess(len(delta_res["content"][0]["text"]), 128)

        # Stress test: 6 concurrent calls x 3 streams x 16,000 ESC/emoji chars must stay well under 1 MiB for all 3 tools
        with tempfile.TemporaryDirectory() as tmp:
            active = Path(tmp) / "codex-mcp-active.json"
            now_iso = datetime.now().astimezone().isoformat()
            big = ("\x1b[32m🔥" * 4000)[:16000]
            active.write_text(json.dumps({
                "active": [
                    {
                        "call_id": f"c-{i}", "tool": "codex_ask", "model": "gpt-6.2-sol", "stage": "output",
                        "reasoning_stream": big, "output_stream": big, "command_stream": big, "updated_at": now_iso,
                    }
                    for i in range(6)
                ],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_ACTIVE_FILE": str(active), "CLAUDE_ACTIVE_FILE": str(Path(tmp) / "none.json")}), \
                 patch.object(server, "_get_overview_quota", return_value={"remaining_usd": 500.0}), \
                 patch.object(server, "_get_app_discovery", return_value={}):
                for ov_tool in ("router_open_configurator", "router_app_get_overview"):
                    ov_res = server.handle_message({"method": "tools/call", "params": {"name": ov_tool, "arguments": {}}})
                    self.assertLess(len(json.dumps(ov_res, ensure_ascii=False).encode("utf-8")), 700_000)

                stress_1 = server.handle_message({"method": "tools/call", "params": {"name": "router_app_get_live_delta", "arguments": {"cursors": {}}}})
                self.assertLess(len(json.dumps(stress_1, ensure_ascii=False).encode("utf-8")), 700_000)
                c1_out = stress_1["structuredContent"]["active_calls"][0]["streams"]["output_stream"]
                self.assertTrue(c1_out["delta"])
                next_cursors = {
                    f"{c['call_id']}:{sf}": sv["cursor"]
                    for c in stress_1["structuredContent"]["active_calls"]
                    for sf, sv in c["streams"].items()
                }
                stress_2 = server.handle_message({"method": "tools/call", "params": {"name": "router_app_get_live_delta", "arguments": {"cursors": next_cursors}}})
                self.assertLess(len(json.dumps(stress_2, ensure_ascii=False).encode("utf-8")), 700_000)
                c2_out = stress_2["structuredContent"]["active_calls"][0]["streams"]["output_stream"]
                self.assertTrue(c2_out["delta"] or not c1_out["has_more"])
                self.assertFalse(c2_out["reset"])

        # Verify _recent_agy_live_call parses recent transcript (json import + tail scan)
        with tempfile.TemporaryDirectory() as btmp:
            conv_dir = Path(btmp) / "conv-live-1"
            conv_dir.mkdir(parents=True)
            tfile = conv_dir / "transcript.jsonl"
            now_iso = datetime.now().astimezone().isoformat()
            tfile.write_text("\n".join([
                json.dumps({"type": "USER_INPUT", "ts": now_iso, "content": "测试实时AGY活跃"}),
                json.dumps({"type": "PLANNER_RESPONSE", "ts": now_iso, "model": "gemini-4-neon-medium"}),
            ]) + "\n", encoding="utf-8")
            now_ts = datetime.now().astimezone().timestamp()
            live = ta._recent_agy_live_call(Path(btmp), now_ts, set())
            self.assertIsNotNone(live)
            self.assertEqual(live["call_id"], "agy-live:conv-live-1")
            self.assertEqual(live["pool"], "agy_gemini")

    def test_pretooluse_hook_supports_camelcase_mcp_tool_payload(self):
        policy = json.loads((_ROOT / "routing_policy.json").read_text(encoding="utf-8"))
        payload = {
            "toolCall": {
                "name": "mcp_tool",
                "args": {
                    "serverName": "codex",
                    "toolName": "codex_ask",
                    "arguments": {"prompt": "[ROUTE:REVIEW] review camelCase"},
                },
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            with patch.object(hook, "_evaluate_codex_quota", return_value=("normal", "", {})), \
                 patch.object(hook, "LIVE_PATH", tdir / "live.json"), \
                 patch.object(hook, "TRACE_PATH", tdir / "trace.jsonl"), \
                 patch.object(hook, "REVIEW_PATH", tdir / "review.json"):
                res = hook._handle(payload, policy)
        self.assertEqual(res["decision"], "allow")
        inner = res["overwrite"]["arguments"]
        self.assertEqual(inner["model"], "gpt-6.2-astra")
        self.assertEqual(inner["reasoning_effort"], "medium")
        self.assertIn("[REVIEW_CONTRACT]", inner["prompt"])

    def test_removed_ui_sections_absent_and_core_sections_present(self):
        html = (_ROOT / "ui" / "configurator.html").read_text(encoding="utf-8")
        for removed in (
            'id="pipeline"',
            'id="drawer"',
            'id="ps-log"',
            'class="ps-shell"',
            "PowerShell 实时执行终端",
            'id="traffic-panel"',
            "各模型 Token 消耗",
            'id="rules"',
            "当前生效路由规则",
        ):
            self.assertNotIn(removed, html)
        for kept in (
            'id="beacon"',
            'id="channel-switcher"',
            'id="camp-canvas"',
            'id="quota-panel"',
            'id="timeline"',
            'id="ranges"',
            'id="pool-filters"',
        ):
            self.assertIn(kept, html)


if __name__ == "__main__":
    unittest.main()
