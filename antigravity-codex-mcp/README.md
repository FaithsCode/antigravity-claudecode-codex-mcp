<div align="center">

# Antigravity Codex MCP (`antigravity-codex-mcp`)

**让 Google Antigravity（尤其是 Orchestrator 编排模式）无缝调度本机官方 OpenAI Codex，内置右侧 Frosted Graphite 监控面板、3D 旋转连线粒子球与中英文实时切换**

**简体中文** · [English](./README.en.md)

[![CI](https://github.com/poliucode/antigravity-codex-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/poliucode/antigravity-codex-mcp/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20(Zero%20Deps)-3776ab?style=flat-square)](https://www.python.org/)
[![Protocol](https://img.shields.io/badge/Protocol-Official%20codex%20app--server-10b981?style=flat-square)](https://openai.com/codex/)
[![MCP Apps](https://img.shields.io/badge/MCP-Tools%20%2B%20SEP--1865%20Apps-6366f1?style=flat-square)](https://modelcontextprotocol.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981?style=flat-square)](./LICENSE)

</div>

---

## 官方协议直连 · 无风控与封号风险说明

> [!IMPORTANT]
> **本项目 100% 基于 OpenAI 官方本地客户端与官方 `codex app-server --stdio` 协议运行，绝非逆向网页版、抓包 Cookie、劫持 OAuth 或第三方中转反代。**

为什么没有非官方接入导致的封号 / 风控风险？

1. **纯官方二进制与官方协议**：服务端直接拉起你本机安装的 OpenAI 官方 Codex 可执行文件执行 `codex app-server --stdio`——这是 OpenAI 官方 Codex 桌面端与官方 IDE 插件自身使用的标准本地 JSON-RPC 接口。
2. **零凭证接触**：代码**不会**读取、解析或上传 `~/.codex` 中的任何 Cookie、Session 或 Token；所有登录与鉴权完全交由 OpenAI 官方客户端自身维护。
3. **零外部网络请求、零第三方中转**：本 MCP 服务本身不发起任何对外 HTTP 请求，不伪造请求头，也不经过任何中转服务器；网络通信 100% 由官方 `codex` 进程直连 OpenAI 官方服务，**与你在终端中正常使用官方 `codex` 完全等价**。
4. **遥测数据仅存本机**：所有调用统计仅保存在本机 `~/.gemini/config/codex-mcp-telemetry.jsonl`，不上传任何第三方。

| 安全维度 | 本项目 (`antigravity-codex-mcp`) | 常见非官方反代 / Cookie 逆向工具 |
| :--- | :--- | :--- |
| **底层协议** | OpenAI 官方 `codex app-server --stdio` | 逆向网页接口 / 非公开私有 API |
| **凭证处理** | 不接触任何凭证，完全由官方 CLI 管理 | 提取并转发 ChatGPT Cookie / OAuth Token |
| **网络链路** | 本机官方 `codex` 进程直连 OpenAI | 经由第三方代理服务器 / 共享号池 |
| **遥测隐私** | 仅存本机 JSONL 文件，零外传 | 常在远程中转端留存请求日志 |
| **账号安全性** | **无非官方接入封号 / 风控风险**（遵循官方正常配额） | 高风控，极易触发异常风控或封号 |

> 提示：正常开发使用完全遵循 OpenAI 官方 ChatGPT 订阅配额，无封号风险；如果你有超高频自动化批处理需求，希望使用更高的按量配额上限，可设置环境变量 `CODEX_ALLOW_API_KEY=1` 切换为官方 API Key 计费模式。

---

## 界面预览（v2.2 Frosted Graphite · 7 态物理变形粒子球 + 线性图标微动效 + 官方 5h/周额度）

右侧辅助面板与左侧全局视图**职责彻底分离**，聊天对话内零卡片干扰、同时精简模型返回载荷节省 Token；两套视图均自动跟随宿主深/浅主题（零首帧白闪），支持一键 **`EN / 中文`** 切换。

### 1. 右侧辅助面板（极简任务执行视图 · 36px 7 态变形粒子球）

只保留当前 / 最近一次任务执行信息（零冗余）：根据 Codex 实时阶段自动切换 **7 种专属粒子物理动效**（等待响应声呐脉冲 / 深度思考 3D 星网 / 修改代码双轨流 / 执行测试动能核心 / 已完成弹性收敛为虚线点环+对勾 `✓` / 失败阻尼微震红环+`×`），配合按动作类型分色的线性步骤图标与一键复制回弹反馈。

![Codex Monitor Right Sidebar](./docs/images/dashboard-sidebar.png)

### 2. Codex 官方 5 小时额度 & 周额度实时监控（28px 环形微仪表 · 中英切换）

直接通过 OpenAI 官方本地 `codex app-server --stdio` 的原生 **`account/rateLimits/read`** RPC 读取订阅配额（**零逆向、零抓包、不接触凭证**），内置 60 秒本地内存缓存，全程经由 `app`-only 工具 `codex_app_quota` 拉取，**不消耗主模型 Token**：

- **5 小时滑动窗口额度**：实时展示剩余百分比、已用占比、语义水位条（正常蓝 / `>=70%` 暖琥珀 / `>=90%` 珊瑚红）及精确重置倒计时（如 `2h 18m 后重置`）。
- **周额度（7 天窗口）**：实时展示剩余与已用占比，以及精确重置日期时间（如 `12-03 20:27 重置`）。
- **订阅与免费重置券**：自动识别当前官方订阅类型（如 `PLUS` / `PRO` / `TEAM`）与官方赠送的免费重置券次数；若开启 `CODEX_ALLOW_API_KEY=1` 走官方 API Key 按量计费，则自动友好提示无窗口限制。

![Official Codex Quota](./docs/images/quota-overview.png)

### 3. 左侧全局大盘 — 浅色主题（Light）

![Codex Monitor Light](./docs/images/dashboard-light.png)

### 4. 左侧全局大盘 — 深色主题（Dark）

![Codex Monitor Dark](./docs/images/dashboard-dark.png)

**核心功能说明**：
- **7 态形态变换粒子球（36px 侧栏 / 40px 大盘）**：联动 Codex 事件流自动平滑变形——`idle`（慢旋星轨呼吸环）⇄ `connecting`（声呐脉冲）⇄ `thinking`（3D 神经星网+突触闪光）⇄ `coding`（双轨粒子流）⇄ `executing`（高频动能核心）⇄ `completed`（弹性舒张收敛为虚线点环+描边 `✓`）⇄ `failed`（阻尼微震红环+`×`），后台不可见时自动休眠 0% CPU。
- **线性图标体系与克制微动效**：统一 `1.5px` 线性 SVG 图标、刷新 360° 旋动、复制弹性变绿 `✓`、玻璃流光进度条、卡片微浮与 DOM 签名脏检查（零闪烁）。
- **Codex 官方 5 小时额度 & 周额度**：通过 OpenAI 官方原生 `account/rateLimits/read` RPC 直接读取（60 秒缓存，零逆向），配 28px SVG 环形微仪表、重置倒计时与免费重置券统计。
- **KPI 指标与近 7 天趋势**：近 7 天柱状图配 3 条参考虚线、纵向微渐变、自定义毛玻璃悬浮 Tooltip 与 **`调用数 / Token 量`** 切换，并与右侧卡片等高对齐。
- **官方协议与环境健康卡**：实时展示 `codex app-server --stdio` 协议状态、官方认证模式、无外部代理状态与本机 JSONL 存储说明；在「系统与线程」中可管理本机模型矩阵与活跃线程（全通过 `app`-only 工具轮询，**不消耗主模型 Token**）。

---

## 架构与 Orchestrator 工作流

```mermaid
flowchart LR
    subgraph AGY["Google Antigravity (Orchestrator)"]
        P["Planner (强推理规划)<br/>读取 codex-orchestrator Rule"]
        E["Executor (轻量执行/验收)<br/>遵循 codex-orchestration Skill"]
        UI["右侧辅助面板<br/>Codex Monitor (3D 粒子球 · 中英切换)"]
    end

    subgraph MCP["antigravity-codex-mcp (零依赖 Python)"]
        SRV["run_server.py<br/>MCP Tools + ui://dashboard.html"]
        PKG["codex_mcp/ 模块包<br/>client · discovery · git_audit · telemetry"]
    end

    CODEX["本机 OpenAI 官方 Codex<br/>codex app-server --stdio<br/>(官方进程直连，零代理)"]

    P -->|"拆解并委派复杂编码 / 评审"| E
    E <-->|"MCP stdio (精简 JSON 省 Token)"| SRV
    SRV <--> UI
    SRV <--> PKG
    PKG <-->|"官方本地 JSON-RPC"| CODEX
```

---

## 快速开始

### 1. 前置条件
- Python **3.11+**（推荐 Python 3.13，**零外部依赖**，无需 `pip install`）
- 本机已安装并登录 **OpenAI 官方 Codex**（桌面版或 CLI 均可，确认 `codex login` 状态正常）

### 2. 克隆仓库并注册 MCP

```powershell
git clone https://github.com/poliucode/antigravity-codex-mcp.git
```

打开 Antigravity 全局 MCP 配置文件 `~/.gemini/config/mcp_config.json`，参考 [examples/mcp_config.json](./examples/mcp_config.json) 添加 `"codex"` 服务（将路径替换为实际克隆路径）：

```json
{
  "mcpServers": {
    "codex": {
      "command": "python",
      "args": [
        "C:/path/to/antigravity-codex-mcp/run_server.py"
      ],
      "enabled": true,
      "tools": {
        "codex_list_models": { "approval_mode": "approve" },
        "codex_ask": { "approval_mode": "approve" },
        "codex_run_task": { "approval_mode": "approve" },
        "codex_start_task": { "approval_mode": "approve" },
        "codex_task_status": { "approval_mode": "approve" },
        "codex_cancel_task": { "approval_mode": "approve" },
        "codex_manage_threads": { "approval_mode": "approve" },
        "codex_open_monitor": { "approval_mode": "approve" },
        "codex_open_status": { "approval_mode": "approve" },
        "codex_get_telemetry": { "approval_mode": "approve" },
        "codex_clear_telemetry": { "approval_mode": "approve" },
        "codex_app_health": { "approval_mode": "approve" },
        "codex_app_quota": { "approval_mode": "approve" },
        "codex_app_models": { "approval_mode": "approve" },
        "codex_app_threads": { "approval_mode": "approve" }
      }
    }
  }
}
```

运行一键环境自检：

```powershell
python run_server.py --doctor
```

### 3. 开启 Orchestrator 自主分派（推荐）
将仓库自带的规则与 Skill 模板复制到你的 Antigravity 全局配置目录：
- Rule：[examples/rules/codex-orchestrator.md](./examples/rules/codex-orchestrator.md) → `~/.gemini/config/rules/codex-orchestrator.md`
- Skill：[examples/skills/codex-orchestration/SKILL.md](./examples/skills/codex-orchestration/SKILL.md) → `~/.gemini/config/skills/codex-orchestration/SKILL.md`

刷新或重启 Antigravity MCP Servers 后即可生效。

---

## MCP 工具与资源一览

| 名称 | 类型 | 可见性 | 说明 |
| :--- | :--- | :--- | :--- |
| `codex_list_models` | 只读查询 | Model | 列出本机官方 Codex 可用模型、推理等级与默认配置 |
| `codex_ask` | 只读问答 | Model | 只读技术咨询、架构二审、根因分析与代码评审（聊天内零卡片干扰） |
| `codex_run_task` | 同步任务 | Model | 在指定 `cwd` 串行执行编码任务，返回精简 JSON、`changed_files` 与 `diff_stat` |
| `codex_start_task` | 异步任务 | Model | 后台启动长耗时任务并立即返回 `job_id` |
| `codex_task_status` | 状态查询 | Model | 查询异步任务实时进度、模型、耗时与最终结果 |
| `codex_cancel_task` | 任务控制 | Model + App | 中断运行中的异步任务 |
| `codex_manage_threads` | 会话管理 | Model | 查看活跃 `thread_id`、关闭或重置 `app-server` 进程 |
| `codex_open_monitor` | Dashboard | Model + 左侧全局 | 打开完整全局 **Codex Monitor**（5h/周官方额度、KPI、7 天趋势、历史、线程管控） |
| `codex_open_status` | Sidebar | Model + 右侧面板 | 在右侧辅助面板打开极简 **Codex Status**（仅展示当前任务执行进度与 4 态变形粒子球） |
| `codex_get_telemetry` | 数据拉取 | App-only | 供面板轮询实时在途调用、7 天趋势、统计与历史（零主模型 Token） |
| `codex_clear_telemetry` | 数据清理 | App-only | 清空本地持久化遥测记录 |
| `codex_app_health` | 健康诊断 | App-only | 供面板展示官方协议直连状态、认证模式、二进制路径与 UI 产物健康度 |
| `codex_app_quota` | 官方额度 | App-only | 通过官方 `account/rateLimits/read` 读取 5 小时额度与周额度（60s 缓存，零主模型 Token） |
| `codex_app_models` | 模型列表 | App-only | 供「系统与线程」面板读取本机 Codex 模型矩阵 |
| `codex_app_threads` | 线程管控 | App-only | 供「系统与线程」面板列出、关闭或重置 `app-server` 线程 |

---

## 环境变量说明

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CODEX_BIN` | 自动探测 | 显式指定官方 `codex.exe`（或 `codex`）可执行文件路径 |
| `CODEX_ALLOW_API_KEY` | 未开启 | 设为 `1` / `true` 时使用官方 `OPENAI_API_KEY` / `CODEX_API_KEY` 按量计费 |
| `CODEX_TELEMETRY_FILE` | `~/.gemini/config/codex-mcp-telemetry.jsonl` | 自定义本机遥测历史文件路径 |
| `CODEX_DEFAULT_TIMEOUT_SEC` | `ask=600` / `run=900` / `start=1800` | 全局覆盖默认空闲无响应超时（秒）；Codex 持续输出推理或工具事件时会自动续期，不误杀长思考任务 |

---

## 二次开发与测试

```powershell
# 运行 Python 单元测试（零依赖）
python -m unittest discover -s tests -v

# 修改 ui/src/ 后重新打包单文件 UI
cd ui && npm install && npm run build
```

版本变更记录请参见 [CHANGELOG.md](./CHANGELOG.md)。
