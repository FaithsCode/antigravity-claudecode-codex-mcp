---
name: codex-orchestration
description: Four-pool routing for AGY Gemini, AGY Claude, Codex CLI and Claude Code CLI. Use for task delegation, quota fallback, and the mandatory Astra code review and silent fix loop.
---

# Codex Router：四池协同与 Astra 门禁

## Khazix 四原则

1. **所有计划 / 方案类任务双盲提案（Neon + Opus 综合定稿）**：不分难度，按精准触发场景第 1 条执行。**评审只读**：异构评审者 Astra 检查实际 diff、验收条件与测试结果，不改文件、不自行修复。
2. **审查工具断网**：审查仅使用本地材料；禁止评审沙箱的工具联网，不影响宿主连接外部模型端点。
3. **无密钥**：不要把密钥、凭据文件或带有凭据的诊断输出交给评审；由部署环境隔离审查工作区与凭据。
4. **只报实质阻断**：首行输出 [VERDICT:PASS] 或 [VERDICT:BLOCK]。Bug、资金错误、数据丢失、越权、安全漏洞、契约破坏或测试失败可阻断；命名和样式只提建议。

只读、断网和密钥隔离依赖审查沙箱配置；路由 Hook 不替代这些权限限制。

## 路由与执行

- **主控**：Gemini 4 Neon 负责计划 / 方案类任务的独立方案 A；Gemini 4 Hydrogen 负责轻任务、检索与工具调用，也是 CLI 池熔断时的后备。
- **编码**：通过 `codex_run_task` 调用 `gpt-6.2-sol`。长任务用 `codex_start_task` 并轮询 `codex_task_status`，直到完成才验收。等待期间不并发编辑相同工作区。
- **写作/UI**：优先用 AGY Claude；额度紧张时用 `claude` MCP 的 `sonnet`（`claude-sonnet-5-5`），长任务使用 `claude_start_task` 和 `claude_task_status`。未提供模型或未明确请求的 Haiku 会被替换为 `sonnet`，深度/审查路由改用 `opus`。Claude MCP 的模型池还包括 `claude-opus-5-5` 与 `claude-fable-5.1`。
- **审查**：`codex_ask` 使用 `gpt-6.2-astra`。直接调用或通过 `call_mcp_tool` 指定 `ServerName="codex"` 或 `"claude"`，并在 `Arguments` 中传递工具参数。
- 在 `codex_task_status` 和 `claude_task_status` 中设置 `wait_sec`（例如 60–120 秒）以减少轮询。通过 `claude_ask` 或 `claude_run_task` 继续同一任务时，复用 `session_id` 以降低冷启动的 token 开销。

| 标签 | Codex 模型 | 推理等级 | 用途 |
| :--- | :--- | :--- | :--- |
| `[ROUTE:FAST]` | `gpt-6.2-sol` | `low` | 单测、CRUD、小脚本 |
| `[ROUTE:WORK]` | `gpt-6.2-sol` | `medium` | 常规开发、Bug 修复 |
| `[ROUTE:HEAVY]` | `gpt-6.2-sol` | `high` | 跨模块重构、复杂实现 |
| `[ROUTE:REVIEW]` | `gpt-6.2-astra` | `medium` | 代码 diff、回归、验收评审 |
| `[ROUTE:DEEP]` | `gpt-6.2-astra` | `xhigh` | 深度架构或关键路径复核 |

### Claude Opus (`claude` MCP `model="opus"`) 精准触发场景

1. **所有计划 / 方案类任务双盲提案（Neon + Opus 综合定稿）**：凡提示词包含做计划、出方案、规划、架构、设计（如架构设计）或 plan 等意图时，不分任务类别或难度，优先执行本流程。Gemini `Neon` 独立拟定方案 A，同时新开无历史上下文的 `claude_ask(model="opus")`（**严禁附带方案 A 草稿，仅传原始需求与代码现状**）独立输出方案 B；随后将方案 A 与方案 B 汇总回传给 `claude_ask(model="opus")`（复用该次 `session_id` 命中 Cache）进行对比取舍，**由 Opus 产出最终定稿方案**。
2. **复杂前端设计系统 / 高审美页面（Hard 档）**：普通前端用 `sonnet`，涉及整套视觉风格重构、复杂交互动效时优先 AGY `Opus 5.5`（降额或需独立上下文调 `claude_run_task(model="opus")` / `claude_start_task(model="opus")`）。
3. **高危模块跨厂终审**：涉及资金、数据迁移、权限安全的核心改动，在 `gpt-6.2-astra` 初审 `[VERDICT:PASS]` 后，追加一次 `claude_ask(model="opus")` 跨厂终审，补齐单厂盲区。

## 静默修复流程

1. 源码写入或 Codex/Claude 编码完成后，检查实际 diff 和测试结果。文档写入及日志、状态与缓存不触发门禁。
2. 首轮立刻用 `codex_ask` 发起 `[ROUTE:REVIEW]` 或 `[ROUTE:DEEP]`，附上 **当前 diff 范围、验收要求和测试结果**。PreToolUse 自动追加 `[REVIEW_CONTRACT]`。
3. `[VERDICT:PASS]` 后才向用户交付；收到 `[VERDICT:BLOCK]` 时，不发送中间汇报，用 sol 或相应作者修复后验测，再按下方的缓存复用规则送交 Astra 复审。没有明确 verdict 不等于 PASS。
4. Stop 会重开尚未通过的对话。默认达到 3 次阻断评审或单轮 6 次 Stop 重试后停止自动修复；此时说明剩余阻断项或无法完成的验证，不能宣称已通过。

**Re-review Cache Reuse**。第 2 轮起，Astra 复审**必须**复用上一次 Astra 审查的 `thread_id`（`codex_ask(..., thread_id=...)` 或 `codex_start_task(..., thread_id=...)`）。仅提交自上次审查以来的增量 diff 或变更点。

## 额度与切换

Codex 和 Claude MCP 使用各自本机 CLI 配置的官方订阅或第三方端点。若启用了共享配额守卫，预警仅给非审查 Codex 调用降档，不把 Astra 换成作者模型；熔断时停止两个 MCP 的新执行调用。AGY 池降额按 `routing_policy.json` 切换，AGY Claude 的写作/UI 切到 Claude MCP。切换时保留任务上下文，不擅自并发修改同一工作区。完整 14 类任务矩阵见 `rules/AGENTS.md`。
