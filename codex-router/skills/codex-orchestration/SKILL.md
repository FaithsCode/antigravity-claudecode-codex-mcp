---
name: codex-orchestration
description: Four-pool routing for AGY Gemini, AGY Claude, Sub2API Codex and Sub2API Claude Code. Use for task delegation, quota fallback, and the mandatory Astra code review and silent fix loop.
---

# Codex Router：四池协同与 Astra 门禁

## Khazix 四原则

1. **技术/架构方案双盲 + 三厂裁决**：Medium/Hard 级技术、架构、安全方案由 `Neon`（方案 A）与无盘单轮 `claude_ask(model="opus", disable_tools=True)`（方案 B，**严禁附带方案 A**）各自独立拟定，再交由 **OpenAI `gpt-6.2-astra` 匿名三厂裁决**；UI/商业长文类则由新会话无盘 `Opus` 编辑定稿。**评审只读**：Astra 只检 diff/证据，不改文件。
2. **审查工具断网**：审查仅使用本地材料；禁止评审沙箱的工具联网，不影响宿主连接 Sub2API 模型端点。
3. **无密钥**：不要把密钥、凭据文件或带有凭据的诊断输出交给评审；由部署环境隔离审查工作区与凭据。
4. **只报实质阻断**：首行输出 [VERDICT:PASS] 或 [VERDICT:BLOCK]。Bug、资金错误、数据丢失、越权、安全漏洞、契约破坏或测试失败可阻断；命名和样式只提建议。

只读、断网和密钥隔离依赖审查沙箱配置；路由 Hook 不替代这些权限限制。

## 路由与执行

- **主控**：Gemini 4 Neon 负责计划 / 方案类任务的独立方案 A；Gemini 4 Hydrogen 负责轻任务、检索与工具调用，也是 Sub2API 熔断时的后备。
- **编码**：通过 `codex_run_task` / `codex_start_task`（默认 `sol/medium`，`[ROUTE:HEAVY]` 升 `high`）调用 `gpt-6.2-sol`，等待期间不并发编辑相同工作区。
- **写作/UI**：在 Gemini 主控对话中直接委派 `claude` MCP 的 `sonnet`（`claude-sonnet-5-5`），AGY Claude（Pool B）为 `scarce` 纯人工切换池、不参与自动降级；长任务使用 `claude_start_task`（默认 `effort="medium"`）。
- **审查**：`codex_ask` 使用 `gpt-6.2-astra`（常规 `[ROUTE:REVIEW]` `medium`、复杂首审 `[ROUTE:AUDIT]` `high`、高危首审 `[ROUTE:DEEP]` `xhigh`）。
- **生图**：优先运行 `scripts/sub2api_image.py` 调用 Sub2API `gpt-image` 分组（快速预览 `--tier fast` 用 `gpt-image-2.6-flare`，精细像素/UI/透明底定稿 `--tier quality` 用 `gpt-image-2.6-sunburst`，支持 `--background transparent`；失败时自动回退 `2.5` 系列及 `image-generator` / `gemini-api`），凭据仅读取 `SUB2API_IMAGE_API_KEY` 或 `~/.codex/sub2api_image.json`。
- 在 `codex_task_status` 和 `claude_task_status` 中设置 `wait_sec`（60–120 秒）减少轮询。**严禁复用累计超过 100K Token 的 Claude `session_id`**；双盲提案与裁判均须新开干净会话并开启 `disable_tools=True`。

| 标签 | Codex 模型 | 推理等级 | 用途 |
| :--- | :--- | :--- | :--- |
| `[ROUTE:FAST]` | `gpt-6.2-sol` | `low` | 单测、CRUD、小脚本 |
| `[ROUTE:WORK]` | `gpt-6.2-sol` | `medium` | 常规开发、Bug 修复 |
| `[ROUTE:HEAVY]` | `gpt-6.2-sol` | `high` | 跨模块重构、复杂实现 |
| `[ROUTE:REVIEW]` | `gpt-6.2-astra` | `medium` | 代码 diff、回归、第 2 轮起复审 |
| `[ROUTE:AUDIT]` | `gpt-6.2-astra` | `high` | 复杂首审、技术方案三厂裁决 |
| `[ROUTE:DEEP]` | `gpt-6.2-astra` | `xhigh` | 高后果首轮安全审计（第 2 轮起自动降 `medium`） |

### Claude Opus (`claude` MCP `model="opus"`) 精准触发场景

1. **双盲提案与分流裁决**：Easy 规划由 Neon 单路决策，不触发双盲。Medium/Hard 级规划时，`Neon` 独立拟定方案 A，主控搬运客观原文给新会话无盘 `claude_ask(model="opus", disable_tools=True)`（**严禁附带方案 A 草稿**，遇不足须列【信息缺口清单】）输出方案 B；**技术/架构/安全方案交 `gpt-6.2-astra` 匿名三厂裁决**，**UI/商业长文交新会话无盘 `Opus` 编辑定稿**。
2. **复杂前端设计系统**：普通前端视觉/组件用 `claude` MCP `sonnet/medium`，涉及整套视觉规范时可由无盘 `Opus` 定规范。
3. **高危模块跨厂终审**：涉及资金、数据迁移、权限安全的核心改动，在 `gpt-6.2-astra` 初审 `[VERDICT:PASS]` 后，主控导出精简 diff 交由无盘 `claude_ask(model="opus", effort="high", disable_tools=True)` 做单轮跨厂终审。

## 静默修复流程

1. 源码写入或 Codex/Claude 编码完成后，检查实际 diff 和测试结果。文档写入及日志、状态与缓存不触发门禁。
2. 首轮立刻用 `codex_ask` 发起 `[ROUTE:REVIEW]` 或 `[ROUTE:DEEP]`，附上 **当前 diff 范围、验收要求和测试结果**。PreToolUse 自动追加 `[REVIEW_CONTRACT]`。
3. `[VERDICT:PASS]` 后才向用户交付；收到 `[VERDICT:BLOCK]` 时，不发送中间汇报，用 sol 或相应作者修复后验测，再按下方的缓存复用规则送交 Astra 复审。没有明确 verdict 不等于 PASS。
4. Stop 会重开尚未通过的对话。默认达到 3 次阻断评审或单轮 6 次 Stop 重试后停止自动修复；此时说明剩余阻断项或无法完成的验证，不能宣称已通过。

**Re-review Cache Reuse**。第 2 轮起，Astra 复审**必须**复用上一次 Astra 审查的 `thread_id`（`codex_ask(..., thread_id=...)` 或 `codex_start_task(..., thread_id=...)`）。仅提交自上次审查以来的增量 diff 或变更点。

## 额度与切换

Codex 和 Claude MCP **共享 Sub2API 订阅额度**，但用量按各自的 key 记录。预警只给非审查 Codex 调用降档，不把 Astra 换成作者模型；熔断时停止两个 MCP 的新执行调用。AGY 池降额按 `routing_policy.json` 切换，AGY Claude 的写作/UI 切到 Claude MCP。切换时保留任务上下文，不擅自并发修改同一工作区。完整 14 类任务矩阵见 `rules/AGENTS.md`。
