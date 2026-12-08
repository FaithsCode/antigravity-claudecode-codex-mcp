"""Unit tests for dual-channel switching (Sub2API <-> Vercel AI Gateway)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import codex_discovery  # noqa: E402
import codex_router_hook  # noqa: E402
import router_mcp_server  # noqa: E402
import switch_channel  # noqa: E402
import traffic_analytics  # noqa: E402


class ChannelSwitchAndVercelTests(unittest.TestCase):
    def _write_sample_env(self, root: Path) -> tuple[Path, Path, Path, Path]:
        profiles_path = root / "channel_profiles.json"
        codex_cfg_path = root / "config.toml"
        claude_cfg_path = root / "settings.json"
        quota_cache_path = root / "quota_cache.json"

        profiles = {
            "sub2api": {
                "label": "Sub2API",
                "codex": {
                    "provider_key": "custom",
                    "name": "Sub2API",
                    "base_url": "https://api.psydo.top",
                    "wire_api": "responses",
                    "requires_openai_auth": False,
                    "http_headers": {"x-openai-actor-authorization": "local-image-extension"},
                    "experimental_bearer_token": "sk-test-sub2api-codex-1234",
                    "default_model": "gpt-6.2-sol",
                    "model_catalog_json": "C:\\Users\\demo\\.codex\\cc-switch-model-catalog.json",
                },
                "claude": {
                    "ANTHROPIC_BASE_URL": "https://api.psydo.top/",
                    "ANTHROPIC_AUTH_TOKEN": "sk-test-sub2api-claude-5678",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5[1m]",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5[1m]",
                },
            },
            "vercel": {
                "label": "Vercel AI Gateway",
                "codex": {
                    "provider_key": "vercel",
                    "name": "Vercel AI Gateway",
                    "base_url": "https://ai-gateway.vercel.sh/codex/v1",
                    "wire_api": "responses",
                    "requires_openai_auth": False,
                    "http_headers": {},
                    "experimental_bearer_token": "vck_test_vercel_codex_123456789",
                    "default_model": "openai/gpt-6.2-sol",
                    "model_catalog_json": "",
                },
                "claude": {
                    "ANTHROPIC_BASE_URL": "https://ai-gateway.vercel.sh",
                    "ANTHROPIC_AUTH_TOKEN": "vck_test_vercel_claude_987654321",
                    "ANTHROPIC_API_KEY": "",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "anthropic/claude-sonnet-5.5",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "anthropic/claude-opus-5.5",
                },
            },
        }
        profiles_path.write_text(json.dumps(profiles, indent=2), encoding="utf-8")

        codex_cfg_path.write_text(
            'model_provider = "custom"\n'
            'model = "gpt-6.2-sol"\n'
            'model_catalog_json = "C:\\\\Users\\\\demo\\\\.codex\\\\cc-switch-model-catalog.json"\n\n'
            '[model_providers.custom]\n'
            'name = "Sub2API"\n'
            'base_url = "https://api.psydo.top"\n'
            'wire_api = "responses"\n'
            'requires_openai_auth = false\n'
            'experimental_bearer_token = "sk-test-sub2api-codex-1234"\n\n'
            '[desktop]\n'
            'migratedFollowUpQueueToSteer = true\n',
            encoding="utf-8",
        )

        claude_cfg_path.write_text(
            json.dumps(
                {
                    "env": profiles["sub2api"]["claude"],
                    "enabledPlugins": {"rust-analyzer-lsp@claude-plugins-official": True},
                    "skipDangerousModePermissionPrompt": True,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        quota_cache_path.write_text('{"available": true}', encoding="utf-8")
        return profiles_path, codex_cfg_path, claude_cfg_path, quota_cache_path

    def test_switch_channels_roundtrip_and_independent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_path, codex_cfg, claude_cfg, qcache = self._write_sample_env(root)

            res1 = switch_channel.switch_channels(
                codex="vercel",
                claude="vercel",
                refresh_mcp=False,
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
                quota_cache_path=qcache,
            )
            self.assertFalse(qcache.exists())
            self.assertEqual(res1["status"]["codex"]["channel"], "vercel")
            self.assertEqual(res1["status"]["claude"]["channel"], "vercel")
            serialized = json.dumps(res1)
            self.assertNotIn("vck_", serialized)
            self.assertNotIn("sk-", serialized)

            parsed_toml = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed_toml["model_provider"], "vercel")
            self.assertEqual(parsed_toml["model"], "openai/gpt-6.2-sol")
            self.assertNotIn("model_catalog_json", parsed_toml)
            self.assertTrue(parsed_toml["desktop"]["migratedFollowUpQueueToSteer"])

            parsed_claude = json.loads(claude_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed_claude["env"]["ANTHROPIC_BASE_URL"], "https://ai-gateway.vercel.sh")
            self.assertEqual(parsed_claude["env"]["ANTHROPIC_API_KEY"], "")
            self.assertEqual(parsed_claude["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"], "anthropic/claude-sonnet-5.5")
            self.assertTrue(parsed_claude["skipDangerousModePermissionPrompt"])

            # Independent switch: restore codex to sub2api while keeping claude on vercel
            res2 = switch_channel.switch_channels(
                codex="sub2api",
                claude=None,
                refresh_mcp=False,
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
                quota_cache_path=qcache,
            )
            self.assertEqual(res2["status"]["codex"]["channel"], "sub2api")
            self.assertEqual(res2["status"]["claude"]["channel"], "vercel")
            parsed_toml2 = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed_toml2["model_provider"], "custom")
            self.assertEqual(parsed_toml2["model"], "gpt-6.2-sol")
            self.assertIn("model_catalog_json", parsed_toml2)

    def test_vercel_credits_parsing_string_values_and_redaction(self) -> None:
        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _limit=None):
                return json.dumps({"balance": "5", "token_pass": None, "total_used": "1.25"}).encode("utf-8")

        with mock.patch.object(codex_discovery.urllib.request, "build_opener") as opener_mock:
            opener_mock.return_value.open.return_value = _FakeResp()
            raw, err = codex_discovery._query_usage(
                "https://ai-gateway.vercel.sh/codex/v1",
                {"Authorization": "Bearer vck_secret_12345"},
            )
        self.assertEqual(err, "")
        self.assertEqual(raw["planName"], "Vercel AI Gateway")
        self.assertEqual(raw["remaining"], 5.0)
        self.assertEqual(raw["team_total_used_usd"], 1.25)
        self.assertEqual(raw["usage"]["total"]["actual_cost"], 0.0)

        ch = codex_discovery._channel_quota(raw, "", set())
        self.assertEqual(ch["provider_kind"], "vercel")
        self.assertIsNone(ch["used_percent"])

        redacted = codex_discovery.redact_secrets("token=vck_abc123XYZ_999")
        self.assertEqual(redacted, "token=[REDACTED]")

    def test_hook_applies_openai_prefix_and_vercel_min_remaining(self) -> None:
        policy = json.loads((PLUGIN_ROOT / "routing_policy.json").read_text(encoding="utf-8"))
        vercel_quota = {
            "available": True,
            "provider_name": "Vercel AI Gateway",
            "plan_name": "Vercel AI Gateway",
            "remaining_usd": 5.0,
            "monthly_limit_usd": None,
            "used_percent": None,
            "today_actual_cost": 0.0,
            "shared_billing": True,
            "channels": {
                "codex": {"available": True, "provider_kind": "vercel", "remaining_usd": 5.0, "used_percent": None},
                "claude": {"available": True, "provider_kind": "vercel", "remaining_usd": 5.0, "used_percent": None},
            },
        }
        with mock.patch.object(codex_router_hook, "fetch_sub2api_quota", return_value=vercel_quota), \
             mock.patch.object(
                 codex_router_hook,
                 "_read_provider_config",
                 return_value={"base_url": "https://ai-gateway.vercel.sh/codex/v1"},
             ):
            level, msg, _ = codex_router_hook._evaluate_codex_quota(policy)
            self.assertEqual(level, "normal", msg)

            decision = codex_router_hook._route_codex_call(
                "codex_ask",
                {"prompt": "[ROUTE:REVIEW] check diff", "model": "gpt-6.2-astra"},
                is_wrapped=False,
                policy=policy,
            )
            self.assertEqual(decision["decision"], "allow")
            self.assertEqual(decision["overwrite"]["model"], "openai/gpt-6.2-astra")
            self.assertEqual(decision["overwrite"]["reasoning_effort"], "medium")
            self.assertIn("[REVIEW_CONTRACT]", decision["overwrite"]["prompt"])

    def test_traffic_rates_strip_openai_prefix(self) -> None:
        c1 = traffic_analytics._estimate_codex_cost("gpt-6.2-astra", 1_000_000, 0, 0)
        c2 = traffic_analytics._estimate_codex_cost("openai/gpt-6.2-astra", 1_000_000, 0, 0)
        self.assertEqual(c1, c2)
        self.assertEqual(c2, 2.50)

    def test_mcp_server_switch_channel_tool(self) -> None:
        fake_res = {
            "switched": True,
            "requested": {"codex": "vercel", "claude": "vercel"},
            "status": {"codex": {"channel": "vercel"}, "claude": {"channel": "vercel"}},
        }
        with mock.patch.object(router_mcp_server, "switch_channels", return_value=fake_res) as sw_mock, \
             mock.patch.object(router_mcp_server, "_get_overview_quota", return_value={"available": True}):
            out = router_mcp_server._call_tool("router_app_switch_channel", {"channel": "vercel"})
        sw_mock.assert_called_once_with(codex="vercel", claude="vercel", refresh_mcp=True, refresh_router=False)
        self.assertTrue(out["switched"])

    def test_refresh_router_false_skips_self_refresh_and_test_channels_redacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_path, codex_cfg, claude_cfg, qcache = self._write_sample_env(root)
            with mock.patch.object(switch_channel, "_refresh_ls_mcp", return_value={"codex": True}) as ls_mock:
                switch_channel.switch_channels(
                    codex="vercel",
                    claude="vercel",
                    refresh_mcp=True,
                    refresh_router=False,
                    profiles_path=profiles_path,
                    codex_config_path=codex_cfg,
                    claude_settings_path=claude_cfg,
                    quota_cache_path=qcache,
                )
                ls_mock.assert_called_once_with(["codex"])
                ls_mock.reset_mock()
                switch_channel.switch_channels(
                    codex=None,
                    claude="sub2api",
                    refresh_mcp=True,
                    refresh_router=False,
                    profiles_path=profiles_path,
                    codex_config_path=codex_cfg,
                    claude_settings_path=claude_cfg,
                    quota_cache_path=qcache,
                )
                ls_mock.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp2:
            r2 = Path(tmp2)
            p2, cx2, cl2, _ = self._write_sample_env(r2)
            seen_urls: list[tuple[str, str]] = []

            def fake_query_usage(base_url: str, headers: dict[str, str]):
                seen_urls.append((base_url, headers.get("Authorization", "")))
                return {"planName": "Sub2API", "remaining": 120.5}, ""

            with mock.patch.object(codex_discovery, "_read_provider_config", side_effect=AssertionError("must not read default codex config")), \
                 mock.patch.object(codex_discovery, "_claude_settings", side_effect=AssertionError("must not read default claude settings")), \
                 mock.patch.object(switch_channel, "_query_usage", side_effect=fake_query_usage):
                res = switch_channel.test_channels(
                    profiles_path=p2,
                    codex_config_path=cx2,
                    claude_settings_path=cl2,
                )
            self.assertTrue(res["codex"]["ok"])
            self.assertTrue(res["claude"]["ok"])
            self.assertIsInstance(res["codex"]["latency_ms"], int)
            self.assertEqual(len(seen_urls), 2)
            self.assertNotIn("sk-test-sub2api", json.dumps(res))

    def test_mcp_dispatch_redacts_secrets_in_all_error_branches(self) -> None:
        secret = "vck_dispatch_secret_987654"
        with mock.patch.object(router_mcp_server, "_write_stdout") as out_mock:
            router_mcp_server._dispatch({"jsonrpc": "2.0", "id": 1, "method": f"unknown/{secret}"})
            r1 = out_mock.call_args[0][0]
            self.assertEqual(r1["error"]["code"], -32601)
            self.assertNotIn(secret, r1["error"]["message"])

            out_mock.reset_mock()
            router_mcp_server._dispatch(
                {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": f"ui://{secret}"}}
            )
            r2 = out_mock.call_args[0][0]
            self.assertEqual(r2["error"]["code"], -32602)
            self.assertNotIn(secret, r2["error"]["message"])

            out_mock.reset_mock()
            with mock.patch.object(router_mcp_server, "handle_message", side_effect=RuntimeError(f"boom {secret}")):
                router_mcp_server._dispatch({"jsonrpc": "2.0", "id": 3, "method": "ping"})
            r3 = out_mock.call_args[0][0]
            self.assertEqual(r3["error"]["code"], -32603)
            self.assertNotIn(secret, r3["error"]["message"])

    def test_preserves_custom_provider_fields_and_new_codex_unlink_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_path, codex_cfg, claude_cfg, qcache = self._write_sample_env(root)
            codex_cfg.write_text(
                'model_provider = "custom"\nmodel = "gpt-6.2-sol"\n\n'
                '[model_providers.custom]\nname = "Sub2API"\nbase_url = "https://api.psydo.top"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\nrequest_max_retries = 7\n'
                'experimental_bearer_token = "sk-test-sub2api-codex-1234"\n\n'
                '[model_providers.vercel]\nname = "Vercel"\nbase_url = "https://ai-gateway.vercel.sh/codex/v1"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\nrequest_max_retries = 9\n'
                'experimental_bearer_token = "vck_old"\n',
                encoding="utf-8",
            )
            switch_channel.switch_channels(
                codex="vercel",
                claude="vercel",
                refresh_mcp=False,
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
                quota_cache_path=qcache,
            )
            parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed["model_providers"]["custom"]["request_max_retries"], 7)
            self.assertEqual(parsed["model_providers"]["vercel"]["request_max_retries"], 9)

        with tempfile.TemporaryDirectory() as tmp2:
            r2 = Path(tmp2)
            p2, cx2, cl2, qc2 = self._write_sample_env(r2)
            cx2.unlink()  # Codex config does not exist beforehand
            real_replace = switch_channel._replace_file

            def fail_cl2(src: Path, dst: Path) -> None:
                if dst == cl2:
                    raise OSError("claude replace failed")
                real_replace(src, dst)

            with mock.patch.object(switch_channel, "_replace_file", side_effect=fail_cl2), \
                 mock.patch.object(Path, "unlink", side_effect=PermissionError("unlink denied")):
                with self.assertRaises(RuntimeError) as ctx:
                    switch_channel.switch_channels(
                        codex="vercel",
                        claude="vercel",
                        refresh_mcp=False,
                        profiles_path=p2,
                        codex_config_path=cx2,
                        claude_settings_path=cl2,
                        quota_cache_path=qc2,
                    )
            self.assertIn("双端状态不一致", str(ctx.exception))
            self.assertIn(str(cx2), str(ctx.exception))

    def test_toml_subtable_http_headers_and_indented_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_path, codex_cfg, claude_cfg, qcache = self._write_sample_env(root)
            # Subtable [model_providers.custom.http_headers] + indented   [desktop]
            codex_cfg.write_text(
                'model_provider = "custom"\nmodel = "gpt-6.2-sol"\n\n'
                '[model_providers.custom]\nname = "Sub2API"\nbase_url = "https://api.psydo.top"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\n'
                'experimental_bearer_token = "sk-old"\n\n'
                '[model_providers.custom.http_headers]\nAuthorization = "Bearer OLD_SUBTABLE_TOKEN"\n\n'
                '  [desktop]\n  migratedFollowUpQueueToSteer = true\n',
                encoding="utf-8",
            )
            # Switch to vercel (no http_headers) -> custom subtable headers must be replaced by profile's dict, desktop untouched
            switch_channel.switch_channels(
                codex="vercel",
                claude="vercel",
                refresh_mcp=False,
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
                quota_cache_path=qcache,
            )
            parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed["model_providers"]["vercel"]["base_url"], "https://ai-gateway.vercel.sh/codex/v1")
            self.assertNotIn("Authorization", parsed["model_providers"]["custom"].get("http_headers", {}))
            self.assertEqual(parsed["desktop"], {"migratedFollowUpQueueToSteer": True})

            # Now test switching a provider that previously had subtable http_headers to a new profile WITHOUT http_headers
            profiles = json.loads(profiles_path.read_text(encoding="utf-8"))
            profiles["sub2api"]["codex"]["http_headers"] = {}
            profiles_path.write_text(json.dumps(profiles), encoding="utf-8")
            codex_cfg.write_text(
                'model_provider = "custom"\nmodel = "gpt-6.2-sol"\n\n'
                '[model_providers.custom]\nname = "Sub2API"\nbase_url = "https://api.psydo.top"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\n\n'
                '[model_providers.custom.http_headers]\nAuthorization = "Bearer OLD_SUBTABLE_TOKEN"\n\n'
                '  [desktop]\n  migratedFollowUpQueueToSteer = true\n',
                encoding="utf-8",
            )
            switch_channel.switch_channels(
                codex="sub2api",
                claude="sub2api",
                refresh_mcp=False,
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
                quota_cache_path=qcache,
            )
            parsed2 = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("http_headers", parsed2["model_providers"]["custom"])
            self.assertEqual(parsed2["desktop"], {"migratedFollowUpQueueToSteer": True})

    def test_toml_commented_subtable_and_multiline_string_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_path, codex_cfg, claude_cfg, qcache = self._write_sample_env(root)
            note_text = "line1\n[model_providers.custom.http_headers]\nAuthorization = 'fake'\nline4"
            codex_cfg.write_text(
                'model_provider = "custom"\nmodel = "gpt-6.2-sol"\n\n'
                '[model_providers.custom]\nname = "Sub2API"\nbase_url = "https://api.psydo.top"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\n\n'
                '[model_providers.custom.http_headers] # gateway comment\nAuthorization = "Bearer SECRET_HDR"\n\n'
                '[desktop]\nnote = """\n' + note_text + '\n"""\n',
                encoding="utf-8",
            )
            # 1) Switch to custom with new http_headers
            switch_channel.switch_channels(
                codex="sub2api",
                claude="sub2api",
                refresh_mcp=False,
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
                quota_cache_path=qcache,
            )
            p1 = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(p1["model_providers"]["custom"]["http_headers"], {"x-openai-actor-authorization": "local-image-extension"})
            self.assertEqual(p1["desktop"]["note"].strip("\n"), note_text)

            # 2) Switch to profile without http_headers -> commented subtable removed, multiline string untouched
            profiles = json.loads(profiles_path.read_text(encoding="utf-8"))
            profiles["sub2api"]["codex"]["http_headers"] = {}
            profiles_path.write_text(json.dumps(profiles), encoding="utf-8")
            codex_cfg.write_text(
                'model_provider = "custom"\nmodel = "gpt-6.2-sol"\n\n'
                '[model_providers.custom]\nname = "Sub2API"\nbase_url = "https://api.psydo.top"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\n\n'
                '[model_providers.custom.http_headers] # gateway comment\nAuthorization = "Bearer SECRET_HDR"\n\n'
                '[desktop]\nnote = """\n' + note_text + '\n"""\n',
                encoding="utf-8",
            )
            switch_channel.switch_channels(
                codex="sub2api",
                claude="sub2api",
                refresh_mcp=False,
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
                quota_cache_path=qcache,
            )
            p2 = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("http_headers", p2["model_providers"]["custom"])
            self.assertEqual(p2["desktop"]["note"].strip("\n"), note_text)

    def test_mcp_config_and_ui_integrate_channel_switcher_and_tester(self) -> None:
        mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        tools = mcp_cfg["mcpServers"]["router"]["tools"]
        for t in ("router_switch_channel", "router_app_switch_channel", "router_app_test_channel"):
            self.assertEqual(tools[t]["approval_mode"], "approve")
        html = (PLUGIN_ROOT / "ui" / "configurator.html").read_text(encoding="utf-8")
        self.assertIn('id="channel-switcher"', html)
        self.assertIn("router_app_switch_channel", html)
        self.assertIn("router_app_test_channel", html)

    def test_vercel_same_key_not_double_counted_and_different_keys_not_shared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            qcache = Path(tmp) / "quota_cache.json"
            with mock.patch.object(codex_discovery, "QUOTA_CACHE_PATH", qcache), \
                 mock.patch.object(
                     codex_discovery,
                     "_read_provider_config",
                     return_value={
                         "provider_name": "Vercel AI Gateway",
                         "base_url": "https://ai-gateway.vercel.sh/codex/v1",
                         "_token": "vck_same_team_key",
                     },
                 ), \
                 mock.patch.object(
                     codex_discovery,
                     "_claude_settings",
                     return_value=({}, {"ANTHROPIC_BASE_URL": "https://ai-gateway.vercel.sh", "ANTHROPIC_AUTH_TOKEN": "vck_same_team_key"}),
                 ), \
                 mock.patch.object(
                     codex_discovery,
                     "_query_usage",
                     return_value=(
                         {
                             "planName": "Vercel AI Gateway",
                             "provider_kind": "vercel",
                             "unit": "USD",
                             "remaining": 5.0,
                             "team_total_used_usd": 1.25,
                             "subscription": {"monthly_limit_usd": None, "monthly_usage_usd": None},
                             "usage": {"today": {"actual_cost": 0.0}, "total": {"actual_cost": 0.0}},
                         },
                         "",
                     ),
                 ):
                q_same = codex_discovery.fetch_sub2api_quota(force=True)
            self.assertTrue(q_same["shared_billing"])
            self.assertEqual(q_same["team_total_used_usd"], 1.25)
            self.assertEqual(q_same["total_actual_cost"], 0.0)

            # Different Vercel keys ($0.50 vs $20.00): must NOT share ledger or block the $20 channel
            q_diff_map = [
                (
                    {
                        "planName": "Vercel AI Gateway",
                        "provider_kind": "vercel",
                        "unit": "USD",
                        "remaining": 0.50,
                        "team_total_used_usd": 2.0,
                        "subscription": {},
                        "usage": {"today": {}, "total": {}},
                    },
                    "",
                ),
                (
                    {
                        "planName": "Vercel AI Gateway",
                        "provider_kind": "vercel",
                        "unit": "USD",
                        "remaining": 20.0,
                        "team_total_used_usd": 1.0,
                        "subscription": {},
                        "usage": {"today": {}, "total": {}},
                    },
                    "",
                ),
            ]
            with mock.patch.object(codex_discovery, "QUOTA_CACHE_PATH", qcache), \
                 mock.patch.object(
                     codex_discovery,
                     "_read_provider_config",
                     return_value={
                         "provider_name": "Vercel AI Gateway",
                         "base_url": "https://ai-gateway.vercel.sh/codex/v1",
                         "_token": "vck_team_a",
                     },
                 ), \
                 mock.patch.object(
                     codex_discovery,
                     "_claude_settings",
                     return_value=({}, {"ANTHROPIC_BASE_URL": "https://ai-gateway.vercel.sh", "ANTHROPIC_AUTH_TOKEN": "vck_team_b"}),
                 ), \
                 mock.patch.object(codex_discovery, "_query_usage", side_effect=q_diff_map):
                q_diff = codex_discovery.fetch_sub2api_quota(force=True)
            self.assertFalse(q_diff["shared_billing"])
            policy = json.loads((PLUGIN_ROOT / "routing_policy.json").read_text(encoding="utf-8"))
            with mock.patch.object(codex_router_hook, "fetch_sub2api_quota", return_value=q_diff):
                lvl_codex, _, _ = codex_router_hook._evaluate_codex_quota(policy, "codex")
                lvl_claude, _, _ = codex_router_hook._evaluate_codex_quota(policy, "claude")
            self.assertEqual(lvl_codex, "stop")
            self.assertEqual(lvl_claude, "normal")

            # Same team, different keys (both return total_used=1.25): must NOT sum to $2.50
            q_same_team_two_keys = [
                (
                    {
                        "planName": "Vercel AI Gateway",
                        "provider_kind": "vercel",
                        "unit": "USD",
                        "remaining": 5.0,
                        "team_total_used_usd": 1.25,
                        "subscription": {},
                        "usage": {"today": {}, "total": {}},
                    },
                    "",
                ),
                (
                    {
                        "planName": "Vercel AI Gateway",
                        "provider_kind": "vercel",
                        "unit": "USD",
                        "remaining": 5.0,
                        "team_total_used_usd": 1.25,
                        "subscription": {},
                        "usage": {"today": {}, "total": {}},
                    },
                    "",
                ),
            ]
            with mock.patch.object(codex_discovery, "QUOTA_CACHE_PATH", qcache), \
                 mock.patch.object(
                     codex_discovery,
                     "_read_provider_config",
                     return_value={
                         "provider_name": "Vercel AI Gateway",
                         "base_url": "https://ai-gateway.vercel.sh/codex/v1",
                         "_token": "vck_same_team_codex",
                     },
                 ), \
                 mock.patch.object(
                     codex_discovery,
                     "_claude_settings",
                     return_value=({}, {"ANTHROPIC_BASE_URL": "https://ai-gateway.vercel.sh", "ANTHROPIC_AUTH_TOKEN": "vck_same_team_claude"}),
                 ), \
                 mock.patch.object(codex_discovery, "_query_usage", side_effect=q_same_team_two_keys):
                q_team = codex_discovery.fetch_sub2api_quota(force=True)
            self.assertIsNone(q_team["team_total_used_usd"])
            self.assertEqual(q_team["channels"]["codex"]["team_total_used_usd"], 1.25)
            self.assertEqual(q_team["channels"]["claude"]["team_total_used_usd"], 1.25)

    def test_switch_rejects_corrupt_claude_json_and_rolls_back_without_temp_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_path, codex_cfg, claude_cfg, qcache = self._write_sample_env(root)
            # Force CRLF in original config.toml to verify exact byte restoration
            codex_cfg.write_bytes(codex_cfg.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))
            orig_codex_bytes = codex_cfg.read_bytes()

            # 1) Corrupt / non-object JSON must raise and leave both files untouched
            for bad in ("{broken", "[]"):
                claude_cfg.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    switch_channel.switch_channels(
                        codex="vercel",
                        claude="vercel",
                        refresh_mcp=False,
                        profiles_path=profiles_path,
                        codex_config_path=codex_cfg,
                        claude_settings_path=claude_cfg,
                        quota_cache_path=qcache,
                    )
                self.assertEqual(codex_cfg.read_bytes(), orig_codex_bytes)
                self.assertEqual(claude_cfg.read_text(encoding="utf-8"), bad)

            # 2) Persistent temp-write denial after first swap: rollback uses pre-staged backup via os.replace only
            _, codex_cfg2, claude_cfg2, qcache2 = self._write_sample_env(root)
            codex_cfg2.write_bytes(codex_cfg2.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))
            orig_codex2_bytes = codex_cfg2.read_bytes()
            orig_claude2_bytes = claude_cfg2.read_bytes()
            real_replace = switch_channel._replace_file
            real_write_temp = switch_channel._write_temp_bytes
            state = {"swapped_first": False}

            def guarded_write_temp(target_dir: Path, prefix: str, data: bytes) -> Path:
                if state["swapped_first"]:
                    raise OSError("temp writes forbidden after first swap")
                return real_write_temp(target_dir, prefix, data)

            def fail_second_replace(src: Path, dst: Path) -> None:
                if dst == claude_cfg2:
                    raise OSError("disk full on second replace")
                real_replace(src, dst)
                state["swapped_first"] = True

            with mock.patch.object(switch_channel, "_write_temp_bytes", side_effect=guarded_write_temp), \
                 mock.patch.object(switch_channel, "_replace_file", side_effect=fail_second_replace):
                with self.assertRaises(OSError):
                    switch_channel.switch_channels(
                        codex="vercel",
                        claude="vercel",
                        refresh_mcp=False,
                        profiles_path=profiles_path,
                        codex_config_path=codex_cfg2,
                        claude_settings_path=claude_cfg2,
                        quota_cache_path=qcache2,
                    )
            self.assertEqual(codex_cfg2.read_bytes(), orig_codex2_bytes)
            self.assertEqual(claude_cfg2.read_bytes(), orig_claude2_bytes)

            # 3) If rollback os.replace also fails, .rbk backup is preserved byte-for-byte and error states inconsistency
            with tempfile.TemporaryDirectory() as tmp3:
                root3 = Path(tmp3)
                p3, cx3, cl3, qc3 = self._write_sample_env(root3)
                cx3.write_bytes(cx3.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))
                orig_cx3 = cx3.read_bytes()
                orig_cl3 = cl3.read_bytes()
                swapped_cx = {"done": False}

                def fail_claude_and_rollback(src: Path, dst: Path) -> None:
                    if dst == cl3:
                        raise OSError("claude replace failed")
                    if dst == cx3 and swapped_cx["done"]:
                        raise OSError("rollback replace failed")
                    real_replace(src, dst)
                    if dst == cx3:
                        swapped_cx["done"] = True

                with mock.patch.object(switch_channel, "_replace_file", side_effect=fail_claude_and_rollback):
                    with self.assertRaises(RuntimeError) as ctx:
                        switch_channel.switch_channels(
                            codex="vercel",
                            claude="vercel",
                            refresh_mcp=False,
                            profiles_path=p3,
                            codex_config_path=cx3,
                            claude_settings_path=cl3,
                            quota_cache_path=qc3,
                        )
                self.assertIn("双端状态不一致", str(ctx.exception))
                self.assertEqual(cl3.read_bytes(), orig_cl3)
                rbk_files = list(root3.glob("config.toml.rbk.*"))
                self.assertEqual(len(rbk_files), 1)
                self.assertEqual(rbk_files[0].read_bytes(), orig_cx3)

    def test_concurrent_switch_lock_prevents_failed_a_from_clobbering_b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_path, codex_cfg, claude_cfg, qcache = self._write_sample_env(root)
            real_replace = switch_channel._replace_file
            a_entered = threading.Event()

            def controlled_replace(src: Path, dst: Path) -> None:
                if threading.current_thread().name == "thread-A" and dst == claude_cfg:
                    a_entered.set()
                    threading.Event().wait(0.08)
                    raise OSError("A failed on claude replace")
                real_replace(src, dst)

            b_order: list[str] = []
            errors: list[BaseException] = []

            def run_a() -> None:
                try:
                    switch_channel.switch_channels(
                        codex="vercel",
                        claude="vercel",
                        refresh_mcp=False,
                        profiles_path=profiles_path,
                        codex_config_path=codex_cfg,
                        claude_settings_path=claude_cfg,
                        quota_cache_path=qcache,
                    )
                except OSError:
                    b_order.append("A_rolled_back")
                except BaseException as exc:
                    errors.append(exc)

            def run_b() -> None:
                a_entered.wait(timeout=5)
                switch_channel.switch_channels(
                    codex="vercel",
                    claude=None,
                    refresh_mcp=False,
                    profiles_path=profiles_path,
                    codex_config_path=codex_cfg,
                    claude_settings_path=claude_cfg,
                    quota_cache_path=qcache,
                )
                b_order.append("B_committed")

            with mock.patch.object(switch_channel, "_replace_file", side_effect=controlled_replace):
                ta = threading.Thread(target=run_a, name="thread-A")
                tb = threading.Thread(target=run_b, name="thread-B")
                ta.start()
                tb.start()
                ta.join(timeout=5)
                tb.join(timeout=5)

            self.assertEqual(errors, [])
            self.assertEqual(b_order, ["A_rolled_back", "B_committed"])
            st = switch_channel.get_channel_status(
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
            )
            self.assertEqual(st["codex"]["channel"], "vercel")
            self.assertEqual(st["claude"]["channel"], "sub2api")

    def test_channel_status_strips_url_credentials_and_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_path, codex_cfg, claude_cfg, _ = self._write_sample_env(root)
            profiles = json.loads(profiles_path.read_text(encoding="utf-8"))
            profiles["sub2api"]["codex"]["base_url"] = "https://userA:passA@api.psydo.top/v1?sig=SECRET_SUB"
            profiles["vercel"]["claude"]["ANTHROPIC_BASE_URL"] = "https://userB:passB@ai-gateway.vercel.sh/?token=SECRET_VERCEL"
            profiles_path.write_text(json.dumps(profiles), encoding="utf-8")
            codex_cfg.write_text(
                codex_cfg.read_text(encoding="utf-8").replace(
                    "https://api.psydo.top",
                    "https://userA:passA@api.psydo.top?sig=SECRET_SUB",
                ),
                encoding="utf-8",
            )

            st = switch_channel.get_channel_status(
                profiles_path=profiles_path,
                codex_config_path=codex_cfg,
                claude_settings_path=claude_cfg,
            )
            dumped = json.dumps(st)
            for secret_piece in ("userA", "passA", "SECRET_SUB", "userB", "passB", "SECRET_VERCEL"):
                self.assertNotIn(secret_piece, dumped)



if __name__ == "__main__":
    unittest.main()
