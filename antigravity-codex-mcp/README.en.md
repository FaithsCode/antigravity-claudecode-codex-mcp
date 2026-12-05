<div align="center">

# Antigravity Codex MCP (`antigravity-codex-mcp`)

**Seamlessly delegate coding, refactoring, testing, and code review from Google Antigravity (Orchestrator) to your local official OpenAI Codex — with a right-pane Frosted Graphite MCP App Monitor, 3D constellation particle orb, and ZH/EN bilingual switching.**

[简体中文](./README.md) · **English**

[![CI](https://github.com/poliucode/antigravity-codex-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/poliucode/antigravity-codex-mcp/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20(Zero%20Deps)-3776ab?style=flat-square)](https://www.python.org/)
[![Protocol](https://img.shields.io/badge/Protocol-Official%20codex%20app--server-10b981?style=flat-square)](https://openai.com/codex/)
[![MCP Apps](https://img.shields.io/badge/MCP-Tools%20%2B%20SEP--1865%20Apps-6366f1?style=flat-square)](https://modelcontextprotocol.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981?style=flat-square)](./LICENSE)

</div>

---

## Official Protocol Guarantee · Zero Unofficial Ban or Risk-Control Risk

> [!IMPORTANT]
> **`antigravity-codex-mcp` runs 100% on OpenAI's official local `codex app-server --stdio` protocol.**
> It is **NOT** a reverse-engineered web wrapper, cookie harvester, OAuth hijacker, or third-party proxy pool.

- **Direct Official Binary**: Spawns your locally installed official OpenAI Codex executable (`codex app-server --stdio`), the exact same JSON-RPC protocol used by the official Codex desktop app and IDE extensions.
- **Zero Credential Access**: Never reads, extracts, or transmits cookies, session tokens, or API keys from `~/.codex`.
- **Zero External Proxy / Zero Outbound HTTP**: This MCP server makes **zero** network requests of its own. All traffic goes directly from your local official OpenAI Codex binary to OpenAI's official servers—identical to running `codex` yourself in a terminal.
- **No Unofficial Account Ban Risk**: Because every call goes through OpenAI's official client and respects official subscription or API quotas, there is **no ban or risk-control exposure caused by unofficial reverse-engineered clients**.

| Security Dimension | `antigravity-codex-mcp` (This Project) | Unofficial Reverse Proxies / Cookie Wrappers |
| :--- | :--- | :--- |
| **Underlying Protocol** | Official OpenAI `codex app-server --stdio` | Reverse-engineered web endpoints / private APIs |
| **Credential Handling** | Never touches tokens or cookies (managed by official CLI) | Extracts & forwards ChatGPT cookies / OAuth tokens |
| **Network Path** | Local official `codex` binary → OpenAI directly | Routed through third-party proxies / shared pools |
| **Telemetry Storage** | Local JSONL file only (`~/.gemini/config/`), zero upload | Often logged on remote relay servers |
| **Account Safety** | **Safe · Official OpenAI client behavior** | High risk of fraud detection or account suspension |

---

## Interface Preview (v2.2 Frosted Graphite · 7-State Morphing Orb + Micro-Interactions + 5h/Weekly Quota)

Clean separation of concerns: the **right auxiliary pane (`codex_open_status`)** shows only active/latest task execution with a compact 36px **7-state phase-aware morphing orb**, while the **global dashboard (`codex_open_monitor`)** presents 28px mini ring quota gauges, 7-day charts with frosted tooltips, history, and thread controls—all with zero-flicker DOM diffing and automatic background sleep.

### Right Auxiliary Pane (Execution-Only · 7-State Morphing Orb & Typed Step Icons)
![Codex Monitor Right Sidebar](./docs/images/dashboard-sidebar.png)

### Official 5-Hour & Weekly Codex Quota (Live Official RPC · Zero LLM Tokens)

Reads live subscription rate limits directly from OpenAI's official local `codex app-server --stdio` RPC (`account/rateLimits/read`, 60s cache, zero reverse-engineering) via the app-only tool `codex_app_quota`:
- **5-Hour Window & Weekly (7d) Limit**: Remaining/used percentages, color-coded threshold bars (`<70%` blue, `>=70%` amber, `>=90%` coral), and exact reset countdowns/timestamps.
- **Plan & Reset Credits**: Shows active plan tier (`PLUS` / `PRO` / `TEAM`) and available free reset credits; gracefully notes pay-as-you-go status when `CODEX_ALLOW_API_KEY=1` is enabled.

![Official Codex Quota](./docs/images/quota-overview.png)

### Global Dashboard — Light Theme
![Codex Monitor Light](./docs/images/dashboard-light.png)

### Global Dashboard — Dark Theme
![Codex Monitor Dark](./docs/images/dashboard-dark.png)

---

## Quick Start

### 1. Prerequisites
- **Python 3.11+** (3.13 recommended, zero external packages needed)
- **Official OpenAI Codex** installed and signed in locally (`codex login` or Codex Desktop app)

### 2. Clone & Register MCP Server

```powershell
git clone https://github.com/poliucode/antigravity-codex-mcp.git
```

Add `"codex"` to your Antigravity MCP config `~/.gemini/config/mcp_config.json` (see [examples/mcp_config.json](./examples/mcp_config.json)) and verify your setup:

```powershell
python run_server.py --doctor
```

### 3. Enable Autonomous Orchestrator Delegation (Recommended)
Copy the bundled Rule and Skill into your Antigravity global config directory:
- Rule: [examples/rules/codex-orchestrator.md](./examples/rules/codex-orchestrator.md) → `~/.gemini/config/rules/codex-orchestrator.md`
- Skill: [examples/skills/codex-orchestration/SKILL.md](./examples/skills/codex-orchestration/SKILL.md) → `~/.gemini/config/skills/codex-orchestration/SKILL.md`

---

## Development & Testing

- **Timeout Protection**: Defaults to generous idle timeouts (`codex_ask`: 600s, `codex_run_task`: 900s, `codex_start_task`: 1800s; override via `CODEX_DEFAULT_TIMEOUT_SEC`) that automatically extend whenever Codex emits active progress events so long-thinking runs are never cut short.

```powershell
python -m unittest discover -s tests -v
cd ui && npm install && npm run build
```

See [CHANGELOG.md](./CHANGELOG.md) for release history.
