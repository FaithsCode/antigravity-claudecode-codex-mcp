# 4-Pool Fine-Grained Model Router (14 Task Types × 3 Difficulties)

Coordinate tasks across **four model pools** for best cost-efficiency, quota balance, and **heterogeneous strong-model approval (异构审批)**:

- **Pool A — AGY Gemini**: `Gemini 4 Carbon`, `Gemini 4 Neon`, `Gemini 4 Hydrogen`（宿主界面手动选档，推荐日常固定 `Neon Medium` + Plan-Execute；`low_quota` 时 `write_guard=strict`）
- **Pool B — AGY Claude**: `Claude Opus 5.5`, `Claude Sonnet`（**`scarce` 纯人工切换池**：仅在你手动切 UI 模型或 `/swarm` 时使用，已移出单对话自动降级链）
- **Pool C — Sub2API Codex**: Allowed models: `gpt-6.2-sol`, `gpt-6.2-astra`. **Never use legacy `gpt-5.6-*`, `gpt-5.5`, or `gpt-6-luna`.**
- **Pool D — Claude Code (`claude` MCP)**: `claude-sonnet-5-5`, `claude-opus-5-5`, `claude-fable-5.1`（主力按需精准调用池，受无盘单轮、毒 Session 与独立日预算护栏管控；`claude-fable-5.1` 不进入架构与裁判路由）。

## 0. Active 4-Pool Role Assignments

| Role | Primary Model | Fallback Model |
| :--- | :--- | :--- |
| **主控编排 (Orchestrator)** | `Gemini 4 Neon` | `Gemini 4 Hydrogen` |
| **异构审批 (Reviewer)** | `gpt-6.2-astra` | `Claude Opus 5.5 / claude_ask(model="opus")（高危跨厂终审或人工接管）` |
| **重编码主力 (Coder)** | `gpt-6.2-sol` | `Gemini 4 Hydrogen` |
| **轻任务/检索/工具 (Fast)** | `Gemini 4 Hydrogen` | `gpt-6.2-sol` |
| **文本/前端创作 (Writer/UI)** | `claude-sonnet-5-5 (claude MCP)` | `gpt-6.2-sol/medium（纯逻辑）或人工切 AGY Claude` |
| **图像生成 (Image)** | `Sub2API gpt-image-2.6-sunburst / flare` | `gpt-image-2.5-sunburst / AGY image-generator / gemini-api` |

## 0.5 Khazix 四原则

1. **技术/架构方案双盲 + 三厂裁决**：Medium/Hard 级技术、架构、安全方案由 `Neon`（方案 A）与无盘单轮 `claude_ask(model="opus", disable_tools=True)`（方案 B，**严禁附带方案 A**）各自独立拟定，再交由 **OpenAI `gpt-6.2-astra` 匿名三厂裁决**；UI/商业长文类则由新会话无盘 `Opus` 编辑定稿。**评审只读**：Astra 只检 diff/证据，不改文件。
2. **轻模型侦察 + 信息缺口自报**：由主控（Neon/Hydrogen）先行搬运客观原文与精简 diff；无盘 `Opus` 遇材料不足时必须列出【信息缺口清单】由主控补料，严禁放开读盘或复用 >100K Token 毒 Session。
3. **审查工具断网 & 无密钥**：审查仅使用本地材料，严禁把密钥、凭据文件或含凭据诊断输出交给评审。
4. **只报实质阻断**：首行输出 [VERDICT:PASS] 或 [VERDICT:BLOCK]。Bug、资金错误、数据丢失、越权、安全漏洞、契约破坏或测试失败可阻断；纯命名/样式/轻微 P2 建议严禁判 BLOCK，仅列建议区。

只读、断网和密钥隔离依赖审查沙箱配置；路由 Hook 不替代这些权限限制。

## 0.6 Execution and Review Gate

- For medium/hard coding, explicitly delegate to the `codex` MCP with a route tag (`codex_start_task` defaults to `sol/medium`, use `[ROUTE:HEAVY]` for `high`). For visual UI and writing, delegate directly to `claude` MCP `sonnet` (do not assume automatic fallback from AGY Claude).
- After any tracked source change, call `codex_ask` with `[ROUTE:REVIEW]` (or `[ROUTE:AUDIT]` / `[ROUTE:DEEP]` for complex/high-stakes round 1). Include the current diff scope, requirements and test results. PreToolUse injects the verdict contract; PostToolUse records the result; Stop reopens a pending or blocked turn.
- **Re-review Cache Reuse & Tier Step-Down**. Starting with round 2, Astra re-reviews MUST reuse the previous Astra `thread_id` and send only incremental diffs. Hook automatically steps down round 2+ re-reviews to `medium`; 3 consecutive BLOCKs stop auto-loop for human review.
- Use `wait_sec` (60–120s) on `codex_task_status` / `claude_task_status`. **Never reuse a `claude` `session_id` whose context exceeded 100K tokens**; double-blind calls always start fresh with `disable_tools=True`.
- Gate: `enabled=True`, at most 3 blocking review rounds or 6 Stop continuations per turn before escalation. Do not send user-facing intermediate fix/review reports. Do not claim PASS when the fuse or safety valve prevents approval.

### Claude Opus (`claude` MCP `model="opus"`) & 思考强度统一规范

1. **Effort 4+1 档规范**：`low`（机械/CRUD/小修）→ `medium`（默认主力档，覆盖常规编码/首轮常规评审/复审/前端/文案/无盘双盲提案）→ `high`（攻坚编码 `[ROUTE:HEAVY]` / 复杂评审 `[ROUTE:AUDIT]` / 高危跨厂终审）→ `xhigh`（仅限高后果首轮 `[ROUTE:DEEP]`，第 2 轮起自动回 `medium`）。**常规路由禁止未授权 `max` / `ultra`**（需用户显式授权并附 `[ALLOW_MAX_EFFORT]`）。
2. **双盲分流裁决**：Easy 规划由 Neon 单路决策，不触发双盲；Medium/Hard 技术与架构方案由 `Neon`（方案 A）+ 新会话无盘 `claude_ask(model="opus", disable_tools=True)`（方案 B）→ **`gpt-6.2-astra` 匿名三厂裁决**；产品/UI/长文则由新会话无盘 `Opus` 编辑定稿。
3. **高危跨厂终审**：涉及资金、数据迁移、权限安全的核心改动，在 `gpt-6.2-astra` 初审 `[VERDICT:PASS]` 后，主控导出精简 diff 交由无盘 `claude_ask(model="opus", effort="high", disable_tools=True)` 做单轮跨厂终审。

## 0.8 复杂度边界定义 (Easy / Medium / Hard)

同时满足多个档位时，按最高档位执行。

| 档位 | 判定条件与执行路径 |
| :--- | :--- |
| **Easy** | 单文件、净改动 ≤ 30 行、不新增模块/状态机/公共接口/Schema/核心算法、不涉及资金/存档/权限/并发/确定性仿真核心 → 单路直做（不触发双盲）；low_quota 下源码修改仍经 gpt-6.2-sol/low ([ROUTE:FAST]) |
| **Medium** | 2–4 个文件，或净改动 31–180 行，或新增独立组件/状态机/工具类，或跨模块/跨层接口改动（表现层↔仿真层、UI↔后端） → 架构/设计方案类强制双盲（Neon 方案 A + 无盘 Opus 方案 B → Astra 匿名三厂裁决）；编码走 gpt-6.2-sol/medium ([ROUTE:WORK]) → gpt-6.2-astra/medium ([ROUTE:REVIEW]) |
| **Hard** | ≥ 5 个文件，或净改动 > 180 行，或核心架构重构/新引擎子系统，或涉及资金/交易/存档防损/安全鉴权/确定性仿真内核/数据迁移 → 强制双盲 + 三厂裁决（[ROUTE:AUDIT]/[ROUTE:DEEP]）→ gpt-6.2-sol/high ([ROUTE:HEAVY]) → Astra 首审高档位（高危追加无盘 Opus 跨厂终审） |

## 1. Task Type × Difficulty Routing Matrix

| Domain | Task Type | 简单 (Easy) | 中等 (Medium) | 困难 (Hard — Plan + Heterogeneous Review) |
| :--- | :--- | :--- | :--- | :--- |
| **研发** | **1. 架构设计/方案** | Neon 单路（不触发双盲） | 技术方案：Neon 方案 A + Opus 无盘单轮方案 B (effort=medium) → Astra ([ROUTE:REVIEW] medium) 匿名三厂裁决；UI/文档类由新会话无盘 Opus 编辑定稿 | 技术方案：Neon 方案 A + Opus 无盘单轮方案 B (effort=medium/high) → Astra ([ROUTE:AUDIT] high，仅高后果首审 [ROUTE:DEEP] xhigh) 匿名三厂裁决 |
| **研发** | **2. 业务编码/重构** | 机械改动：gpt-6.2-sol/low ([ROUTE:FAST]) 或 Hydrogen | Neon 规划 → gpt-6.2-sol/medium ([ROUTE:WORK]) 实现（送审前附测试与自检）→ Astra ([ROUTE:REVIEW] medium) 评审 | 双盲定稿 → codex_start_task [ROUTE:HEAVY] (gpt-6.2-sol/high) → Astra ([ROUTE:AUDIT] high / 高危首审 [ROUTE:DEEP] xhigh，第 2 轮起降 medium) |
| **研发** | **3. 前端 UI/交互** | 局部样式：claude MCP sonnet/low；纯逻辑：gpt-6.2-sol/low | 视觉与组件表现：claude MCP sonnet/medium；状态/接口/单测：gpt-6.2-sol/medium | 视觉系统：claude MCP sonnet/medium（必要时无盘 Opus 定规范）→ 复杂状态/性能交 gpt-6.2-sol/high → Astra + browser (flash) 验收 |
| **研发** | **4. Bug 排查/调优** | Hydrogen 或 gpt-6.2-sol/low | gpt-6.2-sol/medium ([ROUTE:WORK]) 定位修复 + 单测验证 | gpt-6.2-astra ([ROUTE:REVIEW]) 与 Neon 双路根因分析 → gpt-6.2-sol/high ([ROUTE:HEAVY]) 修复 → 异构复验 |
| **研发** | **5. 代码评审/安全审计** | gpt-6.2-sol/low（Lint/单测）或 Astra/medium | gpt-6.2-astra/medium ([ROUTE:REVIEW])；复审仅核上轮阻断项与回归 | 复杂首审 Astra/high ([ROUTE:AUDIT])，资金/数据/权限高后果首审 Astra/xhigh ([ROUTE:DEEP])；同评审单第 2 轮起自动降 medium；高危 PASS 后可追加无盘 Opus/high 跨厂终审 |
| **数据运维** | **6. 运维/DevOps/CI** | Hydrogen 或 gpt-6.2-sol/low | gpt-6.2-sol/medium 写流水线/脚本 + Neon 审高危命令 | Neon/Opus 5.5 拟割接/回滚方案 + gpt-6.2-astra ([ROUTE:REVIEW]) 安全终审 |
| **数据运维** | **7. 数据分析/建模** | Hydrogen 或 gpt-6.2-sol/low（清洗/SQL） | gpt-6.2-sol/medium 建模/出图 → Neon 解读洞察 | gpt-6.2-sol/high ([ROUTE:HEAVY]) 复杂计算 → Neon/Opus 5.5 + gpt-6.2-astra 双核口径 |
| **数据运维** | **8. 浏览器自动化** | AGY browser (flash) | browser (flash) + gpt-6.2-sol/low 结构化清洗 | browser (flash) 采集 → Neon 编排与汇总 |
| **商业办公** | **9. 问答/辅导/脑暴** | AGY Hydrogen / 当前对话直答 | Hydrogen / Neon / Sonnet | Neon/Opus 5.5 主答 + gpt-6.2-astra ([ROUTE:REVIEW]) 反向质疑 |
| **商业办公** | **10. 搜索/深度调研** | Hydrogen (search_web/research) | Hydrogen 并行采集 → Neon 整理 | Hydrogen 并发采集 → Neon/Opus 5.5 研判 + gpt-6.2-astra 抽检事实逻辑 |
| **商业办公** | **11. 尽调/财报/法务** | Hydrogen 直调 qcc-* MCP | Hydrogen (qcc-*/mineru) 取数 → Neon/Opus 5.5 初审 | Hydrogen 批量取数 → Opus 5.5/Neon 主笔 → 异构强模型（gpt-6.2-astra/另一池强模型）逐条风险复核 |
| **商业办公** | **12. 办公批处理/PDF** | Hydrogen 调 mineru OCR / 格式转换 | Hydrogen 取数 + gpt-6.2-sol/low ([ROUTE:FAST]) 写 Office 批处理脚本 | Neon 定结构 + gpt-6.2-sol/medium 建生成流水线 + 本地抽检 |
| **创作多模态** | **13. 文本书写/翻译** | Hydrogen（机械整理/摘要）或 claude MCP sonnet/low | claude MCP sonnet/medium 主笔 | claude MCP sonnet/medium 分段写作 → 重要对外口径由无盘 Opus/medium 编辑定稿 |
| **创作多模态** | **14. 多模态/音视频** | 生图优先 Sub2API gpt-image-2.6-flare（回退 2.5-flare / image-generator）；轻多模态用 Hydrogen / gemini-api | 生图优先 Sub2API gpt-image-2.6-sunburst（回退 2.5-sunburst，支持透明底）；多模态理解/OCR 用 Neon + mineru / gemini-api | Neon 统筹理解与策划 + Opus 5.5/Sonnet 润色脚本 + 生图用 Sub2API gpt-image-2.6-sunburst（回退 2.5-sunburst），音视频用 gemini-api |

## 2. Hard Hook Gears & Heterogeneous Approval

- **6 Codex Hook Gears (`PreToolUse`)**: Always prefix Codex prompts with:
  - `[ROUTE:FAST]` → `gpt-6.2-sol / low`
  - `[ROUTE:WORK]` → `gpt-6.2-sol / medium`
  - `[ROUTE:HEAVY]` → `gpt-6.2-sol / high`
  - `[ROUTE:REVIEW]` → `gpt-6.2-astra / medium`
  - `[ROUTE:AUDIT]` → `gpt-6.2-astra / high`
  - `[ROUTE:DEEP]` → `gpt-6.2-astra / xhigh`（高后果首轮，第 2 轮起自动降 `medium`）
- **Write Guard**: mode=`audit_large_code`, threshold=`80` lines.
- **No Self-Approval**: Never let the authoring model approve its own high-stakes output; use `gpt-6.2-astra` (`codex_ask [ROUTE:REVIEW]`) as frontline code diff reviewer for `gpt-6.2-sol`, and reserve `Neon` / `Opus 5.5` (prefer fresh short chats for `Opus 5.5` on Pro plans) for architecture & global sign-off.
- **Quota Fallback**: Strong pool `Neon` ⇄ `Opus 5.5` (`swarm(action="model")` hot-swap with context) ⇄ `gpt-6.2-astra` → `gpt-6.2-sol (high)`; Execution pool `gpt-6.2-sol` → `gpt-6.1-sol` (omit `[ROUTE:...]` tag on manual fallback) → `Hydrogen` / `Sonnet`.
- **Workspace Safety & Visibility**: Never edit the same `cwd` concurrently while Codex runs; inspect `changed_files`/`diff_stat` and always report model pool, model name, `reasoning_effort`, and `thread_id`. Read `codex-orchestration` skill for full details.

## 2.2 Sub2API Image Generation

- **默认优先**：所有生图任务优先通过 `scripts/sub2api_image.py` 调用 `Sub2API gpt-image`（支持 `background=transparent` 原生透明底），仅在未配置凭据或全部回退失败时回退 `image-generator` / `gemini-api`。
- **分档选模**：快速草图/多方案预览用 `fast`（`gpt-image-2.6-flare` → `2.5-flare`）；精细立绘/像素/UI/带文字定稿用 `quality`（`gpt-image-2.6-sunburst` → `2.5-sunburst`）；通用均衡用 `balanced`（`gpt-image-2.6`）。
- **凭据隔离**：密钥仅从环境变量 `SUB2API_IMAGE_API_KEY` 或本机 `~/.codex/sub2api_image.json` 读取，严禁写入插件目录、仓库或输出到对话/评审。

## 2.5 Quota Thresholds & Auto-Failover

- **Sub2API Codex Live Guard** (`enabled=True`): warn at `80%` → non-review Codex calls downgrade to `gpt-6.1-sol/medium`; stop at `95%` or remaining `<= $30` → switch to `Gemini 4 Hydrogen`.
- **Claude MCP Budget Guard** (`enabled=True`): daily cap=`off (0)`, `claude_ask` default cap=`$0.6` (`disable_tools=True`), task default cap=`$2.0`, max session reuse=`100000` tokens.
- **AGY Gemini Pool**: status=`low_quota`, trigger=`5h <= 10% OR 7d <= 10%` remaining → fallback=`gpt-6.2-sol` / review=`gpt-6.2-astra`.
- **AGY Claude Pool**: status=`scarce` (`manual_only=True`), **不参与自动降级链**，日常视觉/文本在 Gemini 主控中直接委派 `claude` MCP `sonnet`。
> [!IMPORTANT]
> **AGY Gemini 池已处于 `low_quota`（5h/7d 剩余 ≤ 10% 切流模式）**：按 `14×3` Rules 区分轻重任务并切流：**原池任务**→ `gpt-6.2-sol`；**重型架构、疑难分析、安全审计与异构审批**（`[ROUTE:REVIEW]` / `[ROUTE:DEEP]`）→ `gpt-6.2-astra`。仅 AGY Gemini 降额时，`Write Guard` 自动升级为 `strict`。
