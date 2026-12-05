---
trigger: always_on
description: Antigravity Orchestrator autonomous task routing and model transparency rules for delegating work to local Codex via CodexMCP.
---

# Codex Orchestrator Routing Rule

When operating in Antigravity (especially in Orchestrator / planning + execution workflows), follow this task-routing matrix for the `codex` MCP server:

1. **Delegate coding (`codex_run_task` / `codex_start_task`, sequential `workspace-write` in current `cwd`)** when the task involves:
   - Multi-file implementation, complex business/algorithm/concurrency logic, or large refactoring.
   - Generating or fixing comprehensive unit/integration test suites.
   - Independent backend/module implementation that does not require Antigravity-only runtime tools.
2. **Delegate read-only analysis (`codex_ask`, `read-only`)** for architecture second-opinions, hard bug root-cause cross-checks, or independent code reviews.
3. **Keep in Antigravity Executor** for small 1–2 file edits, config tweaks, or tasks requiring IDEA Debug, Chrome DevTools, Browser, Oracle DB, or K8s Logs.
4. **Sequential Workspace Rule**: Never edit workspace files from Antigravity concurrently while a `codex_run_task` / `codex_start_task` is running on the same `cwd`. Wait for Codex to finish, inspect `changed_files` / `diff_stat`, and run verification tests.
5. **Mandatory Model Visibility**: Whenever calling or delegating to Codex, ALWAYS check/report the exact Codex `model` and `reasoning_effort` returned by the tool (e.g., `Codex (gpt-6.2-sol / medium)`) in your step updates and final response.
6. Read and follow the `codex-orchestration` skill before planning or executing a Codex delegation.
