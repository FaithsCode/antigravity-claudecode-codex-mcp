#!/usr/bin/env python3
"""Unified health check and test runner for Antigravity Claude+Codex MCP & Router."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def run_json_cmd(cmd: list[str], cwd: Path) -> dict[str, Any]:
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False)
    output = proc.stdout.strip() or proc.stderr.strip()
    try:
        payload = json.loads(output)
    except ValueError:
        payload = {"raw": output}
    return {"returncode": proc.returncode, "payload": payload}


def check_router_files(repo_root: Path) -> dict[str, Any]:
    router_dir = repo_root / "codex-router"
    issues: list[str] = []
    for rel in ("plugin.json", "hooks.json", "routing_policy.json"):
        path = router_dir / rel
        if not path.exists():
            issues.append(f"missing {rel}")
            continue
        text = path.read_text(encoding="utf-8")
        if "{{" in text and "}}" in text:
            issues.append(f"unrendered template placeholder in {rel}")
        try:
            json.loads(text)
        except ValueError as exc:
            issues.append(f"invalid JSON in {rel}: {exc}")
    return {"ok": not issues, "issues": issues}


def run_unit_tests(repo_root: Path, python_exe: str) -> dict[str, Any]:
    results: dict[str, Any] = {}
    all_ok = True
    suites = [
        ("installer", repo_root),
        ("antigravity-claude-mcp", repo_root / "antigravity-claude-mcp"),
        ("antigravity-codex-mcp", repo_root / "antigravity-codex-mcp"),
        ("codex-router", repo_root / "codex-router"),
    ]
    for label, cwd in suites:
        proc = subprocess.run(
            [python_exe, "-m", "unittest", "discover", "-s", "tests", "-q"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        ok = proc.returncode == 0
        all_ok = all_ok and ok
        results[label] = {
            "ok": ok,
            "returncode": proc.returncode,
            "summary": (proc.stderr or proc.stdout).strip().splitlines()[-3:],
        }
    return {"ok": all_ok, "components": results}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Health check for Antigravity Claude+Codex MCP & Router.")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--full", action="store_true", help="Also run unit tests for all 3 components.")
    args = parser.parse_args(argv)

    py = sys.executable
    claude_doc = run_json_cmd([py, str(args.repo_root / "antigravity-claude-mcp" / "run_server.py"), "--doctor"], args.repo_root)
    codex_doc = run_json_cmd([py, str(args.repo_root / "antigravity-codex-mcp" / "run_server.py"), "--doctor"], args.repo_root)
    router_chk = check_router_files(args.repo_root)

    report: dict[str, Any] = {
        "python": sys.version.split()[0],
        "claude_mcp_doctor": claude_doc["payload"],
        "codex_mcp_doctor": codex_doc["payload"],
        "codex_router_check": router_chk,
    }
    if args.full:
        report["unit_tests"] = run_unit_tests(args.repo_root, py)

    overall_ok = (
        claude_doc["returncode"] == 0
        and codex_doc["returncode"] == 0
        and router_chk["ok"]
        and (not args.full or report["unit_tests"]["ok"])
    )
    report["ok"] = overall_ok
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
