#!/usr/bin/env python3
"""Zero-dependency cross-host installer for Antigravity Claude+Codex MCP & Router."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
IGNORE_PATTERNS = shutil.ignore_patterns(
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".git",
    "*.lock",
    "*state.json",
    "*active.json",
    "*.jsonl",
)

CODEX_APPROVED_TOOLS = {
    name: {"approval_mode": "approve"}
    for name in (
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
    )
}

CLAUDE_APPROVED_TOOLS = {
    name: {"approval_mode": "approve"}
    for name in (
        "claude_list_models",
        "claude_ask",
        "claude_run_task",
        "claude_start_task",
        "claude_task_status",
        "claude_cancel_task",
        "claude_manage_sessions",
    )
}


def atomic_write_text(path: Path, text: str, backup: bool = True) -> None:
    """Write text atomically; preserve first .bak and save subsequent edits to .bak.prev."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        bak_path = path.with_suffix(path.suffix + ".bak")
        if not bak_path.exists():
            shutil.copy2(path, bak_path)
        else:
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak.prev"))
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def read_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def discover_claude_bin() -> str | None:
    """Locate local Claude Code CLI without assuming any specific provider."""
    found = shutil.which("claude")
    if found:
        return found
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates = [
                Path(appdata) / "npm" / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe",
                Path(appdata) / "npm" / "claude.cmd",
            ]
            for cand in candidates:
                if cand.exists():
                    return str(cand)
    else:
        for cand in (Path.home() / ".npm-global" / "bin" / "claude", Path("/usr/local/bin/claude")):
            if cand.exists():
                return str(cand)
    return None


def discover_codex_bin() -> str | None:
    """Locate local OpenAI Codex CLI without assuming any specific provider."""
    found = shutil.which("codex")
    if found:
        return found
    if os.name == "nt":
        win_apps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
        if win_apps.exists():
            matches = sorted(win_apps.glob("OpenAI.Codex_*/app/resources/codex.exe"), reverse=True)
            if matches:
                return str(matches[0])
    else:
        for cand in (Path("/usr/local/bin/codex"), Path.home() / ".local" / "bin" / "codex"):
            if cand.exists():
                return str(cand)
    return None


def render_hooks_json(repo_root: Path, python_exe: str) -> str:
    tmpl_path = repo_root / "templates" / "hooks.json.tmpl"
    tmpl = tmpl_path.read_text(encoding="utf-8")
    quoted_py = json.dumps(f'"{python_exe}"')[1:-1]
    return tmpl.replace("{{PYTHON_EXE_QUOTED}}", quoted_py)


def _merge_mcp_entry(
    existing: Any,
    command: str,
    args: list[str],
    default_env: dict[str, str],
    default_tools: dict[str, Any] | None = None,
    include_enabled: bool = False,
) -> dict[str, Any]:
    """Merge our MCP entry into an existing one, preserving user env/disabled/tool overrides."""
    merged = dict(existing) if isinstance(existing, dict) else {}
    merged["command"] = command
    merged["args"] = args
    if include_enabled and "enabled" not in merged:
        merged["enabled"] = True
    if default_env:
        env = dict(merged.get("env")) if isinstance(merged.get("env"), dict) else {}
        for k, v in default_env.items():
            env.setdefault(k, v)
        merged["env"] = env
    if default_tools is not None:
        tools = dict(merged.get("tools")) if isinstance(merged.get("tools"), dict) else {}
        for k, v in default_tools.items():
            tools.setdefault(k, v)
        merged["tools"] = tools
    return merged


def _is_our_mcp_entry(entry: Any, component_dir: str, repo_root: Path | None = None) -> bool:
    """Return True only when entry's args point to our package's run_server.py."""
    if not isinstance(entry, dict):
        return False
    args = entry.get("args")
    if not isinstance(args, list) or not args:
        return False
    script_path = Path(str(args[0]))
    if repo_root is not None:
        expected = (repo_root / component_dir / "run_server.py").resolve()
        try:
            return script_path.resolve() == expected
        except OSError:
            return False
    return script_path.name == "run_server.py" and script_path.parent.name == component_dir


def _atomic_swap_plugin_dir(
    src_dir: Path,
    plugin_dst: Path,
    repo_root: Path,
    python_exe: str,
    rendered_hooks: str,
) -> None:
    """Stage plugin files into a sibling dir and swap atomically with rollback."""
    staging = plugin_dst.parent / f".{plugin_dst.name}.staging"
    backup = plugin_dst.parent / f".{plugin_dst.name}.backup"
    # Recover interrupted previous upgrade before cleaning temp dirs.
    if not plugin_dst.exists() and backup.exists():
        os.replace(backup, plugin_dst)
    for tmp in (staging, backup):
        if tmp.exists():
            shutil.rmtree(tmp)

    shutil.copytree(src_dir, staging, ignore=IGNORE_PATTERNS)
    atomic_write_text(staging / "hooks.json", rendered_hooks, backup=False)
    plugin_mcp_path = staging / "mcp_config.json"
    if plugin_mcp_path.exists():
        plugin_mcp = read_json_dict(plugin_mcp_path)
        router_srv = (plugin_mcp.get("mcpServers") or {}).get("router")
        if isinstance(router_srv, dict):
            router_srv["command"] = python_exe
            env = dict(router_srv.get("env")) if isinstance(router_srv.get("env"), dict) else {}
            env["CODEX_MCP_REPO"] = str(repo_root / "antigravity-codex-mcp")
            env["CLAUDE_MCP_REPO"] = str(repo_root / "antigravity-claude-mcp")
            router_srv["env"] = env
            atomic_write_text(plugin_mcp_path, json.dumps(plugin_mcp, indent=2, ensure_ascii=False) + "\n", backup=False)

    policy_dst = plugin_dst / "routing_policy.json"
    if policy_dst.exists():
        shutil.copy2(policy_dst, staging / "routing_policy.json")

    had_existing = plugin_dst.exists()
    try:
        if had_existing:
            os.replace(plugin_dst, backup)
        os.replace(staging, plugin_dst)
    except Exception:
        if not plugin_dst.exists() and backup.exists():
            os.replace(backup, plugin_dst)
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise
    else:
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def install_antigravity(
    repo_root: Path,
    home_dir: Path,
    python_exe: str,
    claude_bin: str | None,
    codex_bin: str | None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install MCP servers and codex-router plugin for Antigravity."""
    config_dir = home_dir / ".gemini" / "config"
    mcp_path = config_dir / "mcp_config.json"
    plugin_dst = config_dir / "plugins" / "codex-router"

    mcp_cfg = read_json_dict(mcp_path)
    servers = mcp_cfg.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        mcp_cfg["mcpServers"] = servers

    skipped: list[str] = []
    codex_env = (
        {"CODEX_BIN": codex_bin}
        if codex_bin and "windowsapps\\openai.codex_" not in codex_bin.replace("/", "\\").lower()
        else {}
    )
    for key, comp_dir, default_env, default_tools in (
        (
            "codex",
            "antigravity-codex-mcp",
            codex_env,
            CODEX_APPROVED_TOOLS,
        ),
        (
            "claude",
            "antigravity-claude-mcp",
            {"CLAUDE_BIN": claude_bin} if claude_bin else {},
            CLAUDE_APPROVED_TOOLS,
        ),
    ):
        existing = servers.get(key)
        if existing is not None and not _is_our_mcp_entry(existing, comp_dir, repo_root):
            skipped.append(f"{key}: preserved existing non-package MCP entry")
            continue
        servers[key] = _merge_mcp_entry(
            existing,
            command=python_exe,
            args=[str(repo_root / comp_dir / "run_server.py")],
            default_env=default_env,
            default_tools=default_tools,
            include_enabled=True,
        )

    rendered_hooks = render_hooks_json(repo_root, python_exe)
    if not dry_run:
        atomic_write_text(mcp_path, json.dumps(mcp_cfg, indent=2, ensure_ascii=False) + "\n")
        _atomic_swap_plugin_dir(repo_root / "codex-router", plugin_dst, repo_root, python_exe, rendered_hooks)

    result: dict[str, Any] = {"host": "antigravity", "mcp_config": str(mcp_path), "plugin_dir": str(plugin_dst)}
    if skipped:
        result["skipped"] = skipped
    return result


def install_claude_code(repo_root: Path, home_dir: Path, python_exe: str, codex_bin: str | None, dry_run: bool = False) -> dict[str, Any]:
    """Register codex MCP server into ~/.claude.json without touching auth/provider settings."""
    claude_json = home_dir / ".claude.json"
    cfg = read_json_dict(claude_json)
    servers = cfg.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        cfg["mcpServers"] = servers

    existing = servers.get("codex")
    if existing is not None and not _is_our_mcp_entry(existing, "antigravity-codex-mcp", repo_root):
        return {
            "host": "claude_code",
            "config": str(claude_json),
            "skipped": ["codex: preserved existing non-package MCP entry"],
        }

    servers["codex"] = _merge_mcp_entry(
        existing,
        command=python_exe,
        args=[str(repo_root / "antigravity-codex-mcp" / "run_server.py")],
        default_env={"CODEX_BIN": codex_bin} if codex_bin else {},
    )

    if not dry_run:
        atomic_write_text(claude_json, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    return {"host": "claude_code", "config": str(claude_json)}


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def install_codex_cli(repo_root: Path, home_dir: Path, python_exe: str, claude_bin: str | None, dry_run: bool = False) -> dict[str, Any]:
    """Register claude MCP server into ~/.codex/config.toml without touching auth/provider settings."""
    toml_path = home_dir / ".codex" / "config.toml"
    existing = toml_path.read_text(encoding="utf-8") if toml_path.exists() else ""
    marker_start = "# >>> antigravity-claude-mcp >>>"
    marker_end = "# <<< antigravity-claude-mcp <<<"

    env_line = f'\nenv = {{ CLAUDE_BIN = "{_toml_escape(claude_bin)}" }}' if claude_bin else ""
    block = (
        f"{marker_start}\n"
        f"[mcp_servers.claude]\n"
        f'command = "{_toml_escape(python_exe)}"\n'
        f'args = ["{_toml_escape(str(repo_root / "antigravity-claude-mcp" / "run_server.py"))}"]'
        f"{env_line}\n"
        f"{marker_end}\n"
    )

    if marker_start in existing and marker_end in existing:
        before = existing.split(marker_start, 1)[0].rstrip()
        after = existing.split(marker_end, 1)[1].lstrip("\r\n")
        updated = (before + "\n\n" if before else "") + block + (after if after else "")
    elif "[mcp_servers.claude]" in existing:
        return {"host": "codex", "config": str(toml_path), "skipped": "existing [mcp_servers.claude] preserved"}
    else:
        updated = (existing.rstrip() + "\n\n" if existing.strip() else "") + block

    if not dry_run:
        atomic_write_text(toml_path, updated)
    return {"host": "codex", "config": str(toml_path)}


def uninstall_all(
    home_dir: Path,
    targets: list[str],
    repo_root: Path | None = None,
    purge: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove registered MCP entries and codex-router plugin for the specified targets."""
    removed: list[str] = []
    if "antigravity" in targets:
        mcp_path = home_dir / ".gemini" / "config" / "mcp_config.json"
        if mcp_path.exists():
            cfg = read_json_dict(mcp_path)
            servers = cfg.get("mcpServers")
            if isinstance(servers, dict):
                changed = False
                for key, comp_dir in (("codex", "antigravity-codex-mcp"), ("claude", "antigravity-claude-mcp")):
                    if key in servers and _is_our_mcp_entry(servers[key], comp_dir, repo_root):
                        servers.pop(key, None)
                        changed = True
                if changed and not dry_run:
                    atomic_write_text(mcp_path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
                if changed:
                    removed.append(f"antigravity:mcpServers({mcp_path})")

        plugin_dst = home_dir / ".gemini" / "config" / "plugins" / "codex-router"
        if plugin_dst.exists():
            if not dry_run:
                shutil.rmtree(plugin_dst)
            removed.append(str(plugin_dst))

        if purge:
            config_dir = home_dir / ".gemini" / "config"
            for pattern in ("claude-mcp-*.json*", "codex-mcp-*.json*", "live_router_state*", "review_gate_state*"):
                for item in config_dir.glob(pattern):
                    if not dry_run:
                        item.unlink(missing_ok=True)
                    removed.append(str(item))

    if "claude" in targets:
        claude_json = home_dir / ".claude.json"
        if claude_json.exists():
            cfg = read_json_dict(claude_json)
            servers = cfg.get("mcpServers")
            if isinstance(servers, dict) and _is_our_mcp_entry(servers.get("codex"), "antigravity-codex-mcp", repo_root):
                servers.pop("codex", None)
                if not dry_run:
                    atomic_write_text(claude_json, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
                removed.append(f"claude_code:mcpServers.codex({claude_json})")

    if "codex" in targets:
        toml_path = home_dir / ".codex" / "config.toml"
        if toml_path.exists():
            text = toml_path.read_text(encoding="utf-8")
            marker_start = "# >>> antigravity-claude-mcp >>>"
            marker_end = "# <<< antigravity-claude-mcp <<<"
            if marker_start in text and marker_end in text:
                before = text.split(marker_start, 1)[0].rstrip()
                after = text.split(marker_end, 1)[1].lstrip("\r\n")
                updated = (before + "\n" if before else "") + after
                if not dry_run:
                    atomic_write_text(toml_path, updated)
                removed.append(f"codex:mcp_servers.claude({toml_path})")

    return {"removed": removed, "targets": targets, "purge": purge, "dry_run": dry_run}


def detect_targets(home_dir: Path, target_arg: str) -> list[str]:
    if target_arg == "all":
        return ["antigravity", "claude", "codex"]
    if target_arg != "auto":
        return [target_arg]
    targets: list[str] = []
    if (home_dir / ".gemini").exists():
        targets.append("antigravity")
    if (home_dir / ".claude").exists() or (home_dir / ".claude.json").exists() or discover_claude_bin():
        targets.append("claude")
    if (home_dir / ".codex").exists() or discover_codex_bin():
        targets.append("codex")
    return targets or ["antigravity"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install Antigravity Claude+Codex MCP & Router.")
    parser.add_argument("--target", choices=("auto", "antigravity", "claude", "codex", "all"), default="auto")
    parser.add_argument("--home-dir", type=Path, default=Path.home(), help="Override user home directory.")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Override repository root.")
    parser.add_argument("--non-interactive", action="store_true", help="Run without prompts.")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing files.")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed MCP/plugin entries.")
    parser.add_argument("--purge", action="store_true", help="Also delete telemetry and runtime state files on uninstall.")
    args = parser.parse_args(argv)

    if sys.version_info < (3, 10):
        print(json.dumps({"ok": False, "error": f"Python 3.10+ required, found {sys.version}"}))
        return 1

    targets = detect_targets(args.home_dir, args.target)

    if args.uninstall:
        result = uninstall_all(
            args.home_dir,
            targets=targets,
            repo_root=args.repo_root,
            purge=args.purge,
            dry_run=args.dry_run,
        )
        print(json.dumps({"ok": True, "action": "uninstall", **result}, indent=2, ensure_ascii=False))
        return 0

    python_exe = sys.executable
    claude_bin = discover_claude_bin()
    codex_bin = discover_codex_bin()

    installed: list[dict[str, Any]] = []
    for target in targets:
        if target == "antigravity":
            installed.append(install_antigravity(args.repo_root, args.home_dir, python_exe, claude_bin, codex_bin, args.dry_run))
        elif target == "claude":
            installed.append(install_claude_code(args.repo_root, args.home_dir, python_exe, codex_bin, args.dry_run))
        elif target == "codex":
            installed.append(install_codex_cli(args.repo_root, args.home_dir, python_exe, claude_bin, args.dry_run))

    summary = {
        "ok": True,
        "action": "install",
        "dry_run": args.dry_run,
        "python_exe": python_exe,
        "detected_bins": {"claude": claude_bin, "codex": codex_bin},
        "targets": installed,
        "next_steps": [
            "Ensure `claude` is authenticated (official `claude login` or your own settings.json).",
            "Ensure `codex` is authenticated (official `codex login` or your own ~/.codex/config.toml).",
            "Restart your desktop Agent(s) to load the newly registered MCP servers/plugin.",
        ],
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
