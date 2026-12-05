# Antigravity Claude Code + Codex MCP & 4-Pool Model Router

[中文](#中文) · [English](#english) · [Agent 一键安装 / Install by Agent](./INSTALL_BY_AGENT.md)

---

<a id="中文"></a>

## 中文简介

本仓库提供 **Google Antigravity**、**Claude Code** 与 **Codex** 三端协同的零依赖 MCP 桥接与四池路由门禁方案。无论你的 `claude` / `codex` CLI 背后使用**官方订阅登录**还是**自定义 API 端点**，均可开箱即用、零硬编码复现部署。

### 核心组件

| 组件 | 说明 | 关键特性 |
| :--- | :--- | :--- |
| `antigravity-claude-mcp/` | 零依赖 Python MCP 服务 | 静默直连本机 `claude` CLI（`--output-format stream-json --strict-mcp-config --disable-slash-commands`），支持 `--resume` 会话缓存、Windows Job Object 进程树隔离、`wait_sec` 长等待与实时遥测。 |
| `antigravity-codex-mcp/` | 本地 Codex MCP 桥接 | 基于官方 `codex app-server --stdio` 协议，支持 `wait_sec` 长等待、多进程锁合并、重试上限控制与内置 SEP-1865 UI 面板（`ui/dist/`）。 |
| `codex-router/` | 4 池细粒度模型路由插件 | 支持 `AGY Gemini` / `AGY Claude` / `Codex CLI` / `Claude Code CLI` 四池协同；内置 `PreToolUse` + `PostToolUse` + `Stop` 异构审查门禁（`review_gate_hook.py`）与只读实时观测面板（`ui/configurator.html`）。 |
| `scripts/installer.py` | 跨宿主一键安装器 | 自动探测 `python` / `claude` / `codex`，保留原配置并生成 `.bak` 备份，原子写入注册至 Antigravity / Claude Code / Codex；支持 `--uninstall` 与 `--purge`。 |
| `scripts/health_check.py` | 统一健康自检 | 串联检查 `--doctor`、路由配置合法性与全部单元测试。 |

### 一键安装（推荐通过 Agent 自动完成）

只需将本仓库交给任意桌面端 Agent（Antigravity / Claude Code / Codex），让它按 [INSTALL_BY_AGENT.md](./INSTALL_BY_AGENT.md) 执行即可；或手动运行：

```powershell
# 1. 自动探测并注册到本机已安装的宿主（Antigravity / Claude Code / Codex）
python .\scripts\installer.py --target auto --non-interactive

# 2. 全量健康检查与单元测试
python .\scripts\health_check.py --full
```

---

<a id="english"></a>

## English Overview

A zero-dependency multi-agent MCP bridge and 4-pool model router connecting **Google Antigravity**, **Claude Code**, and **Codex**. Completely provider-agnostic: works seamlessly whether your local `claude` and `codex` CLIs use **official subscriptions** or **custom API endpoints**.

### Components

| Component | Description | Highlights |
| :--- | :--- | :--- |
| `antigravity-claude-mcp/` | Zero-dependency Python MCP server for Claude Code CLI | Invokes local `claude` silently (`--output-format stream-json --strict-mcp-config --disable-slash-commands`), supports `--resume` session caching, Windows Job Object process-tree isolation, `wait_sec` long-polling, and live telemetry. |
| `antigravity-codex-mcp/` | Official local Codex MCP bridge | Bridges `codex app-server --stdio` with `wait_sec` long-polling, multi-process lock coalescing, retry limits, and bundled SEP-1865 UI panels (`ui/dist/`). |
| `codex-router/` | 4-pool fine-grained model router plugin | Coordinates `AGY Gemini`, `AGY Claude`, `Codex CLI`, and `Claude Code CLI`; enforces a `PreToolUse` + `PostToolUse` + `Stop` heterogeneous review gate (`review_gate_hook.py`) and read-only live observability dashboard (`ui/configurator.html`). |
| `scripts/installer.py` | Cross-host one-click installer | Auto-detects `python`, `claude`, and `codex`, backs up existing configs (`.bak`), and atomically merges entries for Antigravity / Claude Code / Codex; supports `--uninstall` and `--purge`. |
| `scripts/health_check.py` | Unified health check | Runs `--doctor` checks, validates router configs, and executes all component unit tests. |

### Quick Start (Agent-Driven or Manual)

Point any desktop Agent (Antigravity / Claude Code / Codex) to [INSTALL_BY_AGENT.md](./INSTALL_BY_AGENT.md), or run manually:

```bash
# 1. Auto-detect installed hosts and register MCP servers / plugin
python scripts/installer.py --target auto --non-interactive

# 2. Run full doctor checks & unit tests
python scripts/health_check.py --full
```
