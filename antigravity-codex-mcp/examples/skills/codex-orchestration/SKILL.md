---
name: codex-orchestration
description: Playbook for Antigravity Orchestrator (Planner & Executor) to autonomously delegate coding, refactoring, testing, and second-opinion review tasks to local Codex via CodexMCP while guaranteeing sequential workspace safety and explicit model visibility.
---

# codex-orchestration: Orchestrator 自主分派 Codex 执行规范

本规范用于指导 Antigravity 的 Planner 与 Executor 如何在不打扰用户的前提下，把合适的研发子任务自主分派给本机 Codex，并保证**当前工作区串行安全**与**每次调用的模型透明可见**。

## 1. 先选定本机 Codex 模型与推理等级

首次派发或不确定可用模型时，先调用 `codex_list_models` 获取本机最新可用模型列表与默认配置，按任务复杂度选择 `model` 与 `reasoning_effort`：

- **常规编码 / 单测 / 中等重构**：优先使用本机默认主力编码模型（如 `gpt-6.2-sol`）+ `medium`（简单清晰改动可用 `low`）。
- **复杂架构 / 疑难 Bug / 跨模块重重构 / 深度评审**：显式指定更强模型或提升推理等级（如 `gpt-6.2-astra` 或 `gpt-6.2-sol` + `high` / `xhigh`）。
- **严禁盲猜不存在的模型 ID**：必须使用 `codex_list_models` 返回列表中的 `id`（或省略以使用 `configured_default_model`）。

## 2. Planner 规划契约

当 Planner 判断某步骤适合交给 Codex 时，必须在执行计划中显式写明：
- 调用工具：`codex_run_task`（常规同步编码，默认空闲超时 900s）、`codex_start_task`（复杂长耗时编码或 `gpt-6.2-astra` / `high` 及以上深度只读方案设计，可传 `sandbox="read-only"`，默认空闲超时 1800s）、或 `codex_ask`（常规只读分析/二审，默认空闲超时 600s）。
- 建议的 `model` 与 `reasoning_effort`（对于复杂架构或预计思考超过 5 分钟的高推理任务，优先使用 `codex_start_task` + `codex_task_status` 异步轮询，彻底规避同步等待超时）。
- 允许改动的目录/文件范围与禁止越界项。
- Codex 完成后 Executor 要执行的本地验收命令（如单测、编译、lint）。

## 3. 编写高质量 Task Brief（不要倾倒对话全文）

Codex 可以直接读取 `cwd` 下的代码文件，因此 `prompt` 应简洁结构化：
- **目标**：要实现或修复什么行为。
- **范围**：重点涉及的文件或模块路径，明确不要改动的区域。
- **约束**：遵循项目代码规范、保持现有公共接口兼容。
- **验收**：需要满足的边界条件，以及交付前需自测的命令。

## 4. 串行工作区安全与多轮返工闭环

1. **串行写入原则**：在 `codex_run_task`（或 `codex_start_task` 运行期间）对目标 `cwd` 执行 `workspace-write` 时，Antigravity Executor **不得同时修改同一工作区文件**。
2. **异步长任务**：若使用 `codex_start_task`，获取 `job_id` 后通过 `codex_task_status` 轮询直到 `completed` 或 `failed`。
3. **结果审计与本地验收**：
   - 检查返回的 `changed_files` 与 `diff_stat`，确认没有越界修改。
   - 在本地运行计划指定的测试或编译命令验证结果。
4. **返工闭环（最多 2 轮）**：
   - 若本地测试/编译失败，将关键报错信息通过**同一个 `thread_id`** 发回 `codex_run_task` 要求 Codex 修复，无需从头开新会话。
   - 若连续 2 轮仍未通过，或发现需求超出原计划假设，停止重试并交回 Planner 重新规划。

## 5. 强制模型可见性汇报格式

每次调用 Codex 完成后，工具输出首行会明确给出：
`[Codex Model: <model> | Reasoning: <reasoning_effort> | Sandbox: <sandbox> | Thread: <thread_id>]`

Executor 和最终回复给用户时，**必须明确标出本次实际使用的 Codex 模型与推理等级**，例如：
- `已委派本机 Codex（模型：gpt-6.2-sol，推理等级：medium，thread：<id>）完成修改：...`
- 若同一对话中多次调用了不同 Codex 模型，需分别列出各步骤对应的模型。
