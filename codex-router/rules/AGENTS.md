# 4-Pool Fine-Grained Model Router (14 Task Types × 3 Difficulties)

Coordinate tasks across **four model pools** for best cost-efficiency, quota balance, and **heterogeneous strong-model approval (异构审批)**:

- **Pool A — AGY Gemini**: `Gemini 4 Carbon`, `Gemini 4 Neon`, `Gemini 4 Hydrogen`
- **Pool B — AGY Claude**: `Claude Opus 5.5`, `Claude Sonnet`
- **Pool C — Codex CLI**: Allowed models: `gpt-6.2-sol`, `gpt-6.2-astra` (or user-configured Codex CLI models). **Never use legacy `gpt-5.6-*`, `gpt-5.5`, or `gpt-6-luna`.**
- **Pool D — Claude Code CLI**: `claude-sonnet-5-5`, `claude-opus-5-5`, `claude-fable-5.1` (or user-configured Claude Code models via official subscription or custom provider).

## 0. Active 4-Pool Role Assignments

| Role | Primary Model | Fallback Model |
| :--- | :--- | :--- |
| **主控编排 (Orchestrator)** | `Gemini 4 Neon` | `Gemini 4 Hydrogen` |
| **异构审批 (Reviewer)** | `gpt-6.2-astra` | `Claude Opus 5.5 / claude_ask(model="opus")（高危跨厂终审或人工接管）` |
| **重编码主力 (Coder)** | `gpt-6.2-sol` | `Gemini 4 Hydrogen` |
| **轻任务/检索/工具 (Fast)** | `Gemini 4 Hydrogen` | `gpt-6.2-sol` |
| **文本/前端创作 (Writer/UI)** | `Claude Sonnet` | `claude-sonnet-5-5 (claude MCP)` |

## 0.5 Khazix 四原则

1. **所有计划 / 方案类任务双盲提案（Neon + Opus 综合定稿）**：不分难度，按精准触发场景第 1 条执行。**评审只读**：异构评审者 Astra 检查实际 diff、验收条件与测试结果，不改文件、不自行修复。
2. **审查工具断网**：审查仅使用本地材料；禁止评审沙箱的工具联网，不影响宿主连接模型端点。
3. **无密钥**：不要把密钥、凭据文件或带有凭据的诊断输出交给评审；由部署环境隔离审查工作区与凭据。
4. **只报实质阻断**：首行输出 [VERDICT:PASS] 或 [VERDICT:BLOCK]。Bug、资金错误、数据丢失、越权、安全漏洞、契约破坏或测试失败可阻断；命名和样式只提建议。

只读、断网和密钥隔离依赖审查沙箱配置；路由 Hook 不替代这些权限限制。

## 0.6 Execution and Review Gate

- For medium/hard coding, explicitly delegate to the `codex` MCP with a route tag. Prefer `codex_start_task` / `codex_task_status` for long jobs. For writing/UI, use AGY Claude or the `claude` MCP; use `claude_start_task` / `claude_task_status` for long edits.
- After any tracked source change, call `codex_ask` with `[ROUTE:REVIEW]` (or `[ROUTE:DEEP]`) for the first review. Include the current diff scope, requirements and test results. PreToolUse injects the verdict contract; PostToolUse records the result; Stop reopens a pending or blocked turn.
- **Re-review Cache Reuse**. Starting with round 2, Astra re-reviews MUST reuse the previous Astra `thread_id` (`codex_ask(..., thread_id=...)` or `codex_start_task(..., thread_id=...)`). Send only the incremental diff or changed points since the previous review.
- Use `wait_sec` (for example, 60 to 120 seconds) on `codex_task_status` and `claude_task_status` to reduce polling. Reuse `session_id` on `claude_ask` and `claude_run_task` for follow-ups to reduce cold-start token overhead.
- Gate: `enabled=True`, at most 3 blocking review rounds or 6 Stop continuations per turn before escalation. Do not send user-facing intermediate fix/review reports. Do not claim PASS when the fuse or safety valve prevents approval.

### Claude Opus (`claude` MCP `model="opus"`) 精准触发场景

1. **所有计划 / 方案类任务双盲提案（Neon + Opus 综合定稿）**：凡提示词包含做计划、出方案、规划、架构、设计（如架构设计）或 plan 等意图时，不分任务类别或难度，优先执行本流程。Gemini `Neon` 独立拟定方案 A，同时新开无历史上下文的 `claude_ask(model="opus")`（**严禁附带方案 A 草稿，仅传原始需求与代码现状**）独立输出方案 B；随后将方案 A 与方案 B 汇总回传给 `claude_ask(model="opus")`（复用该次 `session_id` 命中 Cache）进行对比取舍，**由 Opus 产出最终定稿方案**。
2. **复杂前端设计系统 / 高审美页面（Hard 档）**：普通前端用 `sonnet`，涉及整套视觉风格重构、复杂交互动效时优先 AGY `Opus 5.5`（降额或需独立上下文调 `claude_run_task(model="opus")` / `claude_start_task(model="opus")`）。
3. **高危模块跨厂终审**：涉及资金、数据迁移、权限安全的核心改动，在 `gpt-6.2-astra` 初审 `[VERDICT:PASS]` 后，追加一次 `claude_ask(model="opus")` 跨厂终审，补齐单厂盲区。

## 1. Task Type × Difficulty Routing Matrix

| Domain | Task Type | 简单 (Easy) | 中等 (Medium) | 困难 (Hard — Plan + Heterogeneous Review) |
| :--- | :--- | :--- | :--- | :--- |
| **研发** | **1. 架构设计/方案** | Hydrogen / Neon | Gemini Neon 拟方案 A + 独立双盲 claude_ask(model="opus") 拟方案 B → 汇总由 Opus 定稿输出 | Gemini Neon 拟方案 A + 独立双盲 claude_ask(model="opus") 拟方案 B → Opus 综合定稿 → gpt-6.2-astra ([ROUTE:DEEP]) 红队终审 |
| **研发** | **2. 业务编码/重构** | 1-2 文件：Hydrogen；单测/CRUD：gpt-6.2-sol/low ([ROUTE:FAST]) | Neon/Opus 5.5 规划 → gpt-6.2-sol/medium ([ROUTE:WORK]) 实现 → 强模型审批 | Neon/Opus 5.5 + gpt-6.2-astra 审方案 → codex_start_task [ROUTE:HEAVY] (gpt-6.2-sol/high) → 异构终审 |
| **研发** | **3. 前端 UI/交互** | Hydrogen / stitch MCP | AGY Claude Sonnet → Claude MCP sonnet（AGY Claude 降额时） | Opus 5.5（或 claude_run_task(model="opus")）定设计系统与高审美页面 → Sonnet/claude MCP 实现 → astra + browser (flash) 验收 |
| **研发** | **4. Bug 排查/调优** | Hydrogen 或 gpt-6.2-sol/low | gpt-6.2-sol/medium ([ROUTE:WORK]) 定位修复 + 单测验证 | gpt-6.2-astra ([ROUTE:REVIEW]) 与 Neon 双路根因分析 → gpt-6.2-sol/high ([ROUTE:HEAVY]) 修复 → 异构复验 |
| **研发** | **5. 代码评审/安全审计** | gpt-6.2-sol/low（Lint/单测） | 与编写者异构的强模型（Neon / Opus 5.5 / gpt-6.2-astra） | gpt-6.2-astra ([ROUTE:DEEP]) 初审 PASS 后，高危改动（资金/数据/权限）追加 claude_ask(model="opus") 跨厂异构终审 |
| **数据运维** | **6. 运维/DevOps/CI** | Hydrogen 或 gpt-6.2-sol/low | gpt-6.2-sol/medium 写流水线/脚本 + Neon 审高危命令 | Neon/Opus 5.5 拟割接/回滚方案 + gpt-6.2-astra ([ROUTE:REVIEW]) 安全终审 |
| **数据运维** | **7. 数据分析/建模** | Hydrogen 或 gpt-6.2-sol/low（清洗/SQL） | gpt-6.2-sol/medium 建模/出图 → Neon 解读洞察 | gpt-6.2-sol/high ([ROUTE:HEAVY]) 复杂计算 → Neon/Opus 5.5 + gpt-6.2-astra 双核口径 |
| **数据运维** | **8. 浏览器自动化** | AGY browser (flash) | browser (flash) + gpt-6.2-sol/low 结构化清洗 | browser (flash) 采集 → Neon 编排与汇总 |
| **商业办公** | **9. 问答/辅导/脑暴** | AGY Hydrogen / 当前对话直答 | Hydrogen / Neon / Sonnet | Neon/Opus 5.5 主答 + gpt-6.2-astra ([ROUTE:REVIEW]) 反向质疑 |
| **商业办公** | **10. 搜索/深度调研** | Hydrogen (search_web/research) | Hydrogen 并行采集 → Neon 整理 | Hydrogen 并发采集 → Neon/Opus 5.5 研判 + gpt-6.2-astra 抽检事实逻辑 |
| **商业办公** | **11. 尽调/财报/法务** | Hydrogen 直调 qcc-* MCP | Hydrogen (qcc-*/mineru) 取数 → Neon/Opus 5.5 初审 | Hydrogen 批量取数 → Opus 5.5/Neon 主笔 → 异构强模型（gpt-6.2-astra/另一池强模型）逐条风险复核 |
| **商业办公** | **12. 办公批处理/PDF** | Hydrogen 调 mineru OCR / 格式转换 | Hydrogen 取数 + gpt-6.2-sol/low ([ROUTE:FAST]) 写 Office 批处理脚本 | Neon 定结构 + gpt-6.2-sol/medium 建生成流水线 + 本地抽检 |
| **创作多模态** | **13. 文本书写/翻译** | Hydrogen（邮件/周报/摘要/翻译） | AGY Claude Sonnet → Claude MCP sonnet（AGY Claude 降额时） | Claude Opus 5.5（或 Neon）主笔 → 另一池强模型（Neon/Opus 5.5/gpt-6.2-astra）异构审校 |
| **创作多模态** | **14. 多模态/音视频** | Hydrogen / image-generator / gemini-api | Neon（多模态强）+ gemini-api/mineru | Neon 统筹理解与策划 + Opus 5.5/Sonnet 润色脚本 + gemini-api 生成 |

## 2. Hard Hook Gears & Heterogeneous Approval

- **5 Codex Hook Gears (`PreToolUse`)**: Always prefix Codex prompts with:
  - `[ROUTE:FAST]` → `gpt-6.2-sol / low`
  - `[ROUTE:WORK]` → `gpt-6.2-sol / medium`
  - `[ROUTE:HEAVY]` → `gpt-6.2-sol / high`
  - `[ROUTE:REVIEW]` → `gpt-6.2-astra / medium`
  - `[ROUTE:DEEP]` → `gpt-6.2-astra / xhigh`
- **Write Guard**: mode=`audit_large_code`, threshold=`80` lines.
- **No Self-Approval**: Never let the authoring model approve its own high-stakes output; use `gpt-6.2-astra` (`codex_ask [ROUTE:REVIEW]`) as frontline code diff reviewer for `gpt-6.2-sol`, and reserve `Neon` / `Opus 5.5` (prefer fresh short chats for `Opus 5.5` on Pro plans) for architecture & global sign-off.
- **Quota Fallback**: Strong pool `Neon` ⇄ `Opus 5.5` (`swarm(action="model")` hot-swap with context) ⇄ `gpt-6.2-astra` → `gpt-6.2-sol (high)`; Execution pool `gpt-6.2-sol` → `gpt-6.1-sol` (omit `[ROUTE:...]` tag on manual fallback) → `Hydrogen` / `Sonnet`.
- **Workspace Safety & Visibility**: Never edit the same `cwd` concurrently while Codex runs; inspect `changed_files`/`diff_stat` and always report model pool, model name, `reasoning_effort`, and `thread_id`. Read `codex-orchestration` skill for full details.

## 2.5 Quota Thresholds & Auto-Failover

- **Shared CLI Quota Guard** (`enabled=False` by default, optional for custom API providers): warn at `80%` → non-review Codex calls downgrade to `gpt-6.1-sol/medium`; stop at `95%` or remaining `<= $30` → switch to `Gemini 4 Hydrogen`.
- **AGY Gemini Pool**: status=`normal`, trigger=`5h <= 10% OR 7d <= 10%` remaining → fallback=`gpt-6.2-sol` / review=`gpt-6.2-astra`.
- **AGY Claude Pool**: status=`normal`, trigger=`5h <= 10% OR 7d <= 10%` remaining → fallback=`claude-sonnet-5-5 (claude MCP)` / review=`gpt-6.2-astra`.
