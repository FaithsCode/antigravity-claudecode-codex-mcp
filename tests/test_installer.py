#!/usr/bin/env python3
"""Integration tests for scripts/installer.py and scripts/health_check.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import health_check  # noqa: E402
import installer  # noqa: E402


class TestInstaller(unittest.TestCase):
    def test_full_install_preserves_existing_configs_and_uninstalls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            gemini_cfg = home / ".gemini" / "config"
            gemini_cfg.mkdir(parents=True)
            (gemini_cfg / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"custom_tool": {"command": "npx", "args": ["-y", "demo"]}}}),
                encoding="utf-8",
            )
            (home / ".claude.json").write_text(
                json.dumps({"mcpServers": {"existing": {"command": "node", "args": ["a.js"]}}}),
                encoding="utf-8",
            )
            codex_dir = home / ".codex"
            codex_dir.mkdir(parents=True)
            (codex_dir / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")

            rc = installer.main(["--target", "all", "--home-dir", str(home), "--non-interactive"])
            self.assertEqual(rc, 0)

            mcp = json.loads((gemini_cfg / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("custom_tool", mcp["mcpServers"])
            self.assertIn("codex", mcp["mcpServers"])
            self.assertIn("claude", mcp["mcpServers"])
            self.assertTrue((gemini_cfg / "mcp_config.json.bak").exists())

            hooks_text = (gemini_cfg / "plugins" / "codex-router" / "hooks.json").read_text(encoding="utf-8")
            self.assertNotIn("{{PYTHON_EXE_QUOTED}}", hooks_text)
            json.loads(hooks_text)

            claude_cfg = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
            self.assertIn("existing", claude_cfg["mcpServers"])
            self.assertIn("codex", claude_cfg["mcpServers"])

            toml_text = (codex_dir / "config.toml").read_text(encoding="utf-8")
            self.assertIn('model = "gpt-5"', toml_text)
            self.assertIn("[mcp_servers.claude]", toml_text)

            # Uninstall only codex target with --purge and verify Antigravity state/configs remain intact.
            (gemini_cfg / "review_gate_state.json").write_text("{}", encoding="utf-8")
            rc_codex_un = installer.main(["--uninstall", "--target", "codex", "--purge", "--home-dir", str(home)])
            self.assertEqual(rc_codex_un, 0)
            self.assertTrue((gemini_cfg / "review_gate_state.json").exists())
            self.assertIn("codex", json.loads((gemini_cfg / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"])
            self.assertIn("codex", json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"])
            self.assertNotIn("[mcp_servers.claude]", (codex_dir / "config.toml").read_text(encoding="utf-8"))

            # Re-install with custom user env and verify merge + original .bak preservation.
            mcp_now = json.loads((gemini_cfg / "mcp_config.json").read_text(encoding="utf-8"))
            mcp_now["mcpServers"]["codex"]["env"] = {"OPENAI_BASE_URL": "https://custom.example/v1"}
            (gemini_cfg / "mcp_config.json").write_text(json.dumps(mcp_now), encoding="utf-8")
            rc_re = installer.main(["--target", "all", "--home-dir", str(home), "--non-interactive"])
            self.assertEqual(rc_re, 0)
            mcp_re = json.loads((gemini_cfg / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(mcp_re["mcpServers"]["codex"]["env"]["OPENAI_BASE_URL"], "https://custom.example/v1")
            # Original .bak still has only custom_tool from before first install.
            orig_bak = json.loads((gemini_cfg / "mcp_config.json.bak").read_text(encoding="utf-8"))
            self.assertEqual(list(orig_bak["mcpServers"].keys()), ["custom_tool"])

            # Uninstall all and verify existing user entries remain intact.
            rc_un = installer.main(["--uninstall", "--target", "all", "--purge", "--home-dir", str(home)])
            self.assertEqual(rc_un, 0)

            mcp_after = json.loads((gemini_cfg / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("custom_tool", mcp_after["mcpServers"])
            self.assertNotIn("codex", mcp_after["mcpServers"])
            self.assertFalse((gemini_cfg / "plugins" / "codex-router").exists())

            claude_after = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
            self.assertIn("existing", claude_after["mcpServers"])
            self.assertNotIn("codex", claude_after["mcpServers"])

            toml_after = (codex_dir / "config.toml").read_text(encoding="utf-8")
            self.assertIn('model = "gpt-5"', toml_after)
            self.assertNotIn("[mcp_servers.claude]", toml_after)

    def test_preserves_unrelated_same_name_mcp_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            gemini_cfg = home / ".gemini" / "config"
            gemini_cfg.mkdir(parents=True)
            other_script = home / "other-checkout" / "antigravity-codex-mcp" / "run_server.py"
            other_script.parent.mkdir(parents=True)
            other_script.write_text("# other checkout\n", encoding="utf-8")
            custom_entry = {"command": "python", "args": [str(other_script)]}
            (gemini_cfg / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"codex": custom_entry}}),
                encoding="utf-8",
            )
            rc = installer.main(["--target", "antigravity", "--home-dir", str(home), "--non-interactive"])
            self.assertEqual(rc, 0)
            after_install = json.loads((gemini_cfg / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(after_install["mcpServers"]["codex"], custom_entry)

            rc_un = installer.main(["--uninstall", "--target", "antigravity", "--home-dir", str(home)])
            self.assertEqual(rc_un, 0)
            after_un = json.loads((gemini_cfg / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(after_un["mcpServers"]["codex"], custom_entry)

    def test_skips_windowsapps_codex_bin_case_insensitively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            mixed = r"C:\Program Files\windowsapps\openai.codex_26.1123.13983.0_x64__2p2nqsd0c76g0\app\resources\codex.exe"
            installer.install_antigravity(
                REPO_ROOT,
                home,
                sys.executable,
                claude_bin=None,
                codex_bin=mixed,
            )
            mcp = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertNotIn("CODEX_BIN", mcp["mcpServers"]["codex"].get("env", {}))

    def test_router_files_valid(self) -> None:
        res = health_check.check_router_files(REPO_ROOT)
        self.assertTrue(res["ok"], res)


if __name__ == "__main__":
    unittest.main()
