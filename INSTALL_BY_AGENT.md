# Agent 自动安装指南 / Install by Agent

[中文指南](#中文指南) · [English Guide](#english-guide)

---

<a id="中文指南"></a>

## 中文指南

把本文件（或仓库地址）直接交给你的桌面端 Agent（**Antigravity**、**Claude Code** 或 **Codex**），对它说：

> “请严格按照 `INSTALL_BY_AGENT.md` 为我完成安装与健康自检。”

### Agent 执行步骤（严格按序执行）

1. **确认运行环境**：
   - 检查 Python >= 3.10（本工具集**零第三方 Python 依赖**，无需 `pip install`）。
2. **执行一键安装器（自动探测本机已安装的宿主与 CLI）**：
   ```powershell
   python scripts/installer.py --target auto --non-interactive
   ```
   - 自动探测本机 `python`、`claude` 与 `codex` 可执行文件路径（不写入任何特定厂商或中转 URL/密钥）。
   - 自动为已存在的宿主配置文件生成 `.bak` 备份，并以原子写入方式合并注册：
     - **Antigravity**：注册 `codex` / `claude` MCP 到 `~/.gemini/config/mcp_config.json`，并安装 `codex-router` 插件到 `~/.gemini/config/plugins/codex-router/`（使用本机 `sys.executable` 动态渲染 `hooks.json`）。
     - **Claude Code**：注册 `codex` MCP 到 `~/.claude.json`。
     - **Codex**：注册 `claude` MCP 到 `~/.codex/config.toml`。
   - 原有的其他 MCP 服务、模型配置、认证信息均完整保留。
3. **运行全量自检**：
   ```powershell
   python scripts/health_check.py --full
   ```
4. **向用户汇报结果**：
   - 告知已注册的宿主与检测到的 CLI 路径。
   - 若 `claude` 或 `codex` 的 `--doctor` 提示未认证，提示用户**自行**选择官方订阅登录（`claude login` / `codex login`）或配置其自己的 API 端点，**严禁**替用户写入或猜测任何凭据。
   - 提示用户重启对应的桌面端 Agent 使 MCP 与插件生效。

### 卸载与清理

```powershell
# 仅移除本工具集注册的 MCP 与插件（保留遥测历史与用户原配置）
python scripts/installer.py --uninstall

# 彻底清理（含遥测与状态文件）
python scripts/installer.py --uninstall --purge
```

---

<a id="english-guide"></a>

## English Guide

Share this repository with your desktop Agent (**Antigravity**, **Claude Code**, or **Codex**) and prompt:

> "Follow `INSTALL_BY_AGENT.md` to install and verify this MCP & router suite on my machine."

### Agent Execution Steps

1. **Verify Python 3.10+** (zero third-party Python dependencies required).
2. **Run the installer**:
   ```bash
   python scripts/installer.py --target auto --non-interactive
   ```
   - Automatically locates `python`, `claude`, and `codex` binaries without hardcoding any relay URLs or credentials.
   - Creates `.bak` backups and atomically merges MCP/plugin entries into detected hosts (`~/.gemini/config/mcp_config.json`, `~/.claude.json`, `~/.codex/config.toml`) while preserving all existing user servers and auth settings.
3. **Run health check & unit tests**:
   ```bash
   python scripts/health_check.py --full
   ```
4. **Report status to the user**:
   - Summarize registered hosts and detected CLI paths.
   - If `claude` or `codex` `--doctor` reports missing auth, instruct the user to authenticate via their own official subscription (`claude login` / `codex login`) or their own provider config. Never inject or fabricate credentials.
   - Remind the user to restart their desktop Agent(s).
