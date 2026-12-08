"""Zero-dependency stdio MCP server + MCP App for the codex-router plugin."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from codex_discovery import (  # noqa: E402
    _build_auth_headers, _claude_settings, _public_text, _read_provider_config,
    discover_claude_models, discover_codex_models, fetch_codex_quota, fetch_sub2api_quota,
    redact_payload, redact_secrets,
)
from router_runtime import mapping  # noqa: E402
from switch_channel import get_channel_status, switch_channels, test_channels  # noqa: E402
from traffic_analytics import collect_live_delta, collect_traffic_snapshot  # noqa: E402

SERVER_INFO = {"name": "codex-router-mcp", "version": "2.0.0"}
CONFIG_UI_URI = "ui://codex-router/configurator.html"
MIME_MCP_APP = "text/html;profile=mcp-app"
POLICY_PATH = PLUGIN_ROOT / "routing_policy.json"
AGENTS_MD_PATH = PLUGIN_ROOT / "rules" / "AGENTS.md"
UI_HTML_PATH = PLUGIN_ROOT / "ui" / "configurator.html"

_STDOUT_LOCK = threading.Lock()
_POLICY_LOCK = threading.Lock()
_DISCOVERY_LOCK = threading.Lock()
_QUOTA_LOCK = threading.Lock()
_DISCOVERY_TTL_SECONDS = 60
_QUOTA_RETRY_SECONDS = 10
_app_discovery: tuple[float, dict[str, Any]] | None = None
_quota_retry: tuple[float, dict[str, Any]] | None = None


REVIEW_PRINCIPLES = (
    "**技术/架构方案双盲 + 三厂裁决**：Medium/Hard 级技术、架构、安全方案由 `Neon`（方案 A）与无盘单轮 `claude_ask(model=\"opus\", disable_tools=True)`（方案 B，**严禁附带方案 A**）各自独立拟定，再交由 **OpenAI `gpt-6.2-astra` 匿名三厂裁决**；UI/商业长文类则由新会话无盘 `Opus` 编辑定稿。**评审只读**：Astra 只检 diff/证据，不改文件。",
    "**轻模型侦察 + 信息缺口自报**：由主控（Neon/Hydrogen）先行搬运客观原文与精简 diff；无盘 `Opus` 遇材料不足时必须列出【信息缺口清单】由主控补料，严禁放开读盘或复用 >100K Token 毒 Session。",
    "**审查工具断网 & 无密钥**：审查仅使用本地材料，严禁把密钥、凭据文件或含凭据诊断输出交给评审。",
    "**只报实质阻断**：首行输出 [VERDICT:PASS] 或 [VERDICT:BLOCK]。Bug、资金错误、数据丢失、越权、安全漏洞、契约破坏或测试失败可阻断；纯命名/样式/轻微 P2 建议严禁判 BLOCK，仅列建议区。",
)


RESOURCES: list[dict[str, Any]] = [
    {
        "uri": CONFIG_UI_URI,
        "name": "Model Router",
        "description": "Four-pool Live Router Observability Monitor with live streams, shared Sub2API quota, usage, work history, and active rules.",
        "mimeType": MIME_MCP_APP,
        "_meta": {"ui": {"prefersBorder": False}},
    }
]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "router_open_configurator",
        "description": "Open Model Router, the read-only Live Router Observability Monitor for all four pools.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "_meta": {
            "ui": {"resourceUri": CONFIG_UI_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Model Router"},
                    {"type": "global", "title": "Model Router"},
                ]
            },
        },
    },
    {
        "name": "router_get_config",
        "description": "Read current codex-router policy (6 Hook gears incl. AUDIT, 14×3 task routing matrix, write_guard) and live discovered Codex models.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "router_refresh_models",
        "description": "Query live Codex / Sub2API models via antigravity-codex-mcp & ~/.codex/config.toml and optionally sync non-legacy models into routing_policy.json.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sync_allowed": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, update allowed_models and pools.codex.models with newly discovered non-legacy Codex models.",
                }
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "router_update_routing",
        "description": "Update Hook gears (FAST/WORK/HEAVY/REVIEW/AUDIT/DEEP), task_matrix rows, allowed_models, or write_guard, then save routing_policy.json and regenerate rules/AGENTS.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pools": {"type": "object", "description": "Optional updates to agy_gemini / agy_claude model lists."},
                "roles": {"type": "object", "description": "3-pool role assignments (planner/reviewer/coder/fast_local/writer_ui -> {primary, fallback})."},
                "tiers": {"type": "object", "description": "Partial or full map of tier name -> {model, reasoning_effort, fallback}."},
                "task_matrix": {"type": "array", "description": "Optional replacement or partial rows (matched by id) for the 14×3 task matrix."},
                "allowed_models": {"type": "array", "items": {"type": "string"}},
                "write_guard": {"type": "object", "description": "Partial update for write_guard (mode: off|audit_large_code|strict, max_direct_code_lines: int)."},
                "quota_thresholds": {"type": "object", "description": "Quota thresholds & failover targets for codex, agy_gemini, and agy_claude."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "router_app_get_state",
        "description": "App-only: fetch full routing policy and live Codex model discovery state.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "router_app_refresh_models",
        "description": "App-only: refresh live Codex models from Sub2API / antigravity-codex-mcp.",
        "inputSchema": {
            "type": "object",
            "properties": {"sync_allowed": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "router_app_get_overview",
        "description": "App-only: read Sub2API quota and per-key usage, four-pool traffic and live streams, active routing rules, and model discovery.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "range": {"type": "string", "enum": ["today", "7d", "all"], "default": "7d"},
                "force_quota": {"type": "boolean", "default": False},
                "conversation_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "router_get_traffic",
        "description": "Get multi-model token traffic breakdown (AGY Gemini, AGY Claude, Codex MCP, Claude MCP) and step-by-step reasoning trace for a conversation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "range": {"type": "string", "enum": ["today", "7d", "all"], "default": "7d"},
                "conversation_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "router_app_get_live_delta",
        "description": "App-only hot-path: fetch incremental live stream deltas without scanning history or querying quota.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cursors": {"type": "object"},
                "conversation_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "router_app_get_traffic",
        "description": "App-only: fetch multi-model token traffic bar chart data, step-by-step reasoning trace, and Hook audit events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "range": {"type": "string", "enum": ["today", "7d", "all"], "default": "7d"},
                "conversation_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "router_switch_channel",
        "description": "Switch Codex and/or Claude Code API channels across configured profiles (or check status).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string"},
                "codex": {"type": "string"},
                "claude": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "router_app_switch_channel",
        "description": "App-only: switch Codex and/or Claude Code channels across configured profiles.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string"},
                "codex": {"type": "string"},
                "claude": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "router_app_test_channel",
        "description": "App-only: run a zero-token connectivity and latency probe on active Codex and Claude channels.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


def _write_stdout(obj: dict[str, Any]) -> None:
    raw = json.dumps(obj, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.buffer.write(raw.encode("utf-8"))
        sys.stdout.buffer.flush()


def _load_policy() -> dict[str, Any]:
    with _POLICY_LOCK:
        return json.loads(POLICY_PATH.read_text(encoding="utf-8"))


def _render_agents_md(policy: dict[str, Any]) -> str:
    tiers = policy.get("tiers") or {}
    roles = policy.get("roles") or {}
    pools = policy.get("pools") or {}
    matrix = policy.get("task_matrix") or []
    allowed = policy.get("allowed_models") or []
    guard = policy.get("write_guard") or {}
    gemini_models = (pools.get("agy_gemini") or {}).get("models") or ["Gemini 4 Carbon", "Gemini 4 Neon", "Gemini 4 Hydrogen"]
    claude_models = (pools.get("agy_claude") or {}).get("models") or ["Claude Opus 5.5", "Claude Sonnet"]

    claude_mcp_models = (pools.get("claude_mcp") or {}).get("models") or []
    review_gate = policy.get("review_gate") or {}

    def fmt_tier(key: str) -> str:
        t = tiers.get(key) or {}
        return f"`{t.get('model', 'gpt-6.2-sol')} / {t.get('reasoning_effort', 'medium')}`"

    lines = [
        "# 4-Pool Fine-Grained Model Router (14 Task Types × 3 Difficulties)",
        "",
        "Coordinate tasks across **four model pools** for best cost-efficiency, quota balance, and **heterogeneous strong-model approval (异构审批)**:",
        "",
        f"- **Pool A — AGY Gemini**: {', '.join(f'`{m}`' for m in gemini_models)}（宿主界面手动选档，推荐日常固定 `Neon Medium` + Plan-Execute；`low_quota` 时 `write_guard=strict`）",
        f"- **Pool B — AGY Claude**: {', '.join(f'`{m}`' for m in claude_models)}（**`scarce` 纯人工切换池**：仅在你手动切 UI 模型或 `/swarm` 时使用，已移出单对话自动降级链）",
        f"- **Pool C — Sub2API Codex**: Allowed models: {', '.join(f'`{m}`' for m in allowed)}. **Never use legacy `gpt-5.6-*`, `gpt-5.5`, or `gpt-6-luna`.**",
        f"- **Pool D — Claude Code (`claude` MCP)**: {', '.join(f'`{m}`' for m in claude_mcp_models)}（主力按需精准调用池，受无盘单轮、毒 Session 与独立日预算护栏管控；`claude-fable-5.1` 不进入架构与裁判路由）。",
        "",
    ]
    if roles:
        lines.extend([
            "## 0. Active 4-Pool Role Assignments",
            "",
            "| Role | Primary Model | Fallback Model |",
            "| :--- | :--- | :--- |",
        ])
        for r in roles.values():
            if isinstance(r, dict):
                lines.append(f"| **{r.get('label', '')}** | `{r.get('primary', '')}` | `{r.get('fallback', '')}` |")
        lines.append("")

    lines.extend([
        "## 0.5 Khazix 四原则",
        "",
        *(f"{index}. {principle}" for index, principle in enumerate(REVIEW_PRINCIPLES, 1)),
        "",
        "只读、断网和密钥隔离依赖审查沙箱配置；路由 Hook 不替代这些权限限制。",
        "",
        "## 0.6 Execution and Review Gate",
        "",
        "- For medium/hard coding, explicitly delegate to the `codex` MCP with a route tag (`codex_start_task` defaults to `sol/medium`, use `[ROUTE:HEAVY]` for `high`). For visual UI and writing, delegate directly to `claude` MCP `sonnet` (do not assume automatic fallback from AGY Claude).",
        "- After any tracked source change, call `codex_ask` with `[ROUTE:REVIEW]` (or `[ROUTE:AUDIT]` / `[ROUTE:DEEP]` for complex/high-stakes round 1). Include the current diff scope, requirements and test results. PreToolUse injects the verdict contract; PostToolUse records the result; Stop reopens a pending or blocked turn.",
        "- **Re-review Cache Reuse & Tier Step-Down**. Starting with round 2, Astra re-reviews MUST reuse the previous Astra `thread_id` and send only incremental diffs. Hook automatically steps down round 2+ re-reviews to `medium`; 3 consecutive BLOCKs stop auto-loop for human review.",
        "- Use `wait_sec` (60–120s) on `codex_task_status` / `claude_task_status`. **Never reuse a `claude` `session_id` whose context exceeded 100K tokens**; double-blind calls always start fresh with `disable_tools=True`.",
        f"- Gate: `enabled={review_gate.get('enabled', True)}`, at most {review_gate.get('max_auto_fix_rounds', 3)} blocking review rounds or 6 Stop continuations per turn before escalation. Do not send user-facing intermediate fix/review reports. Do not claim PASS when the fuse or safety valve prevents approval.",
        "",
        "### Claude Opus (`claude` MCP `model=\"opus\"`) & 思考强度统一规范",
        "",
        "1. **Effort 4+1 档规范**：`low`（机械/CRUD/小修）→ `medium`（默认主力档，覆盖常规编码/首轮常规评审/复审/前端/文案/无盘双盲提案）→ `high`（攻坚编码 `[ROUTE:HEAVY]` / 复杂评审 `[ROUTE:AUDIT]` / 高危跨厂终审）→ `xhigh`（仅限高后果首轮 `[ROUTE:DEEP]`，第 2 轮起自动回 `medium`）。**常规路由禁止未授权 `max` / `ultra`**（需用户显式授权并附 `[ALLOW_MAX_EFFORT]`）。",
        "2. **双盲分流裁决**：Easy 规划由 Neon 单路决策，不触发双盲；Medium/Hard 技术与架构方案由 `Neon`（方案 A）+ 新会话无盘 `claude_ask(model=\"opus\", disable_tools=True)`（方案 B）→ **`gpt-6.2-astra` 匿名三厂裁决**；产品/UI/长文则由新会话无盘 `Opus` 编辑定稿。",
        "3. **高危跨厂终审**：涉及资金、数据迁移、权限安全的核心改动，在 `gpt-6.2-astra` 初审 `[VERDICT:PASS]` 后，主控导出精简 diff 交由无盘 `claude_ask(model=\"opus\", effort=\"high\", disable_tools=True)` 做单轮跨厂终审。",
        "",
    ])
    rubric = policy.get("complexity_rubric")
    if rubric:
        lines.extend([
            "## 0.8 复杂度边界定义 (Easy / Medium / Hard)",
            "",
            "同时满足多个档位时，按最高档位执行。",
            "",
            "| 档位 | 判定条件与执行路径 |",
            "| :--- | :--- |",
        ])
        for level in ("easy", "medium", "hard"):
            entry = rubric[level].replace("|", r"\|")
            lines.append(f"| **{level.title()}** | {entry} |")
        lines.append("")

    lines.extend([
        "## 1. Task Type × Difficulty Routing Matrix",
        "",
        "| Domain | Task Type | 简单 (Easy) | 中等 (Medium) | 困难 (Hard — Plan + Heterogeneous Review) |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ])
    for row in matrix:
        lines.append(
            f"| **{row.get('domain', '')}** | **{row.get('name', '')}** | {row.get('easy', '')} | {row.get('medium', '')} | {row.get('hard', '')} |"
        )

    lines.extend([
        "",
        "## 2. Hard Hook Gears & Heterogeneous Approval",
        "",
        "- **6 Codex Hook Gears (`PreToolUse`)**: Always prefix Codex prompts with:",
        f"  - `[ROUTE:FAST]` → {fmt_tier('FAST')}",
        f"  - `[ROUTE:WORK]` → {fmt_tier('WORK')}",
        f"  - `[ROUTE:HEAVY]` → {fmt_tier('HEAVY')}",
        f"  - `[ROUTE:REVIEW]` → {fmt_tier('REVIEW')}",
        f"  - `[ROUTE:AUDIT]` → {fmt_tier('AUDIT')}",
        f"  - `[ROUTE:DEEP]` → {fmt_tier('DEEP')}（高后果首轮，第 2 轮起自动降 `medium`）",
        f"- **Write Guard**: mode=`{guard.get('mode', 'audit_large_code')}`, threshold=`{guard.get('max_direct_code_lines', 80)}` lines.",
        "- **No Self-Approval**: Never let the authoring model approve its own high-stakes output; use `gpt-6.2-astra` (`codex_ask [ROUTE:REVIEW]`) as frontline code diff reviewer for `gpt-6.2-sol`, and reserve `Neon` / `Opus 5.5` (prefer fresh short chats for `Opus 5.5` on Pro plans) for architecture & global sign-off.",
        "- **Quota Fallback**: Strong pool `Neon` ⇄ `Opus 5.5` (`swarm(action=\"model\")` hot-swap with context) ⇄ `gpt-6.2-astra` → `gpt-6.2-sol (high)`; Execution pool `gpt-6.2-sol` → `gpt-6.1-sol` (omit `[ROUTE:...]` tag on manual fallback) → `Hydrogen` / `Sonnet`.",
        "- **Workspace Safety & Visibility**: Never edit the same `cwd` concurrently while Codex runs; inspect `changed_files`/`diff_stat` and always report model pool, model name, `reasoning_effort`, and `thread_id`. Read `codex-orchestration` skill for full details.",
    ])
    img_cfg = policy.get("image_generation") or {}
    if isinstance(img_cfg, dict) and img_cfg:
        img_tiers = img_cfg.get("tiers") or {}
        fast_m = (img_tiers.get("fast") or {}).get("model", "gpt-image-2.6-flare")
        qual_m = (img_tiers.get("quality") or {}).get("model", "gpt-image-2.6-sunburst")
        bal_m = (img_tiers.get("balanced") or {}).get("model", "gpt-image-2.6")
        creds_file = img_cfg.get("credentials_file", "~/.codex/sub2api_image.json")
        script_rel = img_cfg.get("script", "scripts/sub2api_image.py")
        lines.extend([
            "",
            "## 2.2 Sub2API Image Generation",
            "",
            f"- **默认优先**：所有生图任务优先通过 `{script_rel}` 调用 `{img_cfg.get('provider', 'Sub2API gpt-image')}`（支持 `background=transparent` 原生透明底），仅在未配置凭据或全部回退失败时回退 `image-generator` / `gemini-api`。",
            f"- **分档选模**：快速草图/多方案预览用 `fast`（`{fast_m}` → `2.5-flare`）；精细立绘/像素/UI/带文字定稿用 `quality`（`{qual_m}` → `2.5-sunburst`）；通用均衡用 `balanced`（`{bal_m}`）。",
            f"- **凭据隔离**：密钥仅从环境变量 `{img_cfg.get('credentials_env', 'SUB2API_IMAGE_API_KEY')}` 或本机 `{creds_file}` 读取，严禁写入插件目录、仓库或输出到对话/评审。",
        ])
    qt = policy.get("quota_thresholds") or {}
    cqt = qt.get("codex") or {}
    gqt = qt.get("agy_gemini") or {}
    clqt = qt.get("agy_claude") or {}
    cmqt = qt.get("claude_mcp") or {}
    cm_daily = float(cmqt.get("daily_budget_usd") or 0)
    cm_daily_label = f"${cm_daily:g}" if cm_daily > 0 else "off (0)"
    lines.extend([
        "",
        "## 2.5 Quota Thresholds & Auto-Failover",
        "",
        f"- **Sub2API Codex Live Guard** (`enabled={cqt.get('enabled', True)}`): warn at `{cqt.get('warn_used_percent', 80)}%` → non-review Codex calls downgrade to `{cqt.get('warn_fallback_model', 'gpt-6.1-sol')}/{cqt.get('warn_fallback_effort', 'medium')}`; stop at `{cqt.get('stop_used_percent', 95)}%` or remaining `<= ${cqt.get('min_remaining_usd', 30)}` → switch to `{cqt.get('stop_fallback_model', 'Gemini 4 Hydrogen')}`.",
        f"- **Claude MCP Budget Guard** (`enabled={cmqt.get('enabled', True)}`): daily cap=`{cm_daily_label}`, `claude_ask` default cap=`${cmqt.get('default_ask_max_budget_usd', 0.6)}` (`disable_tools=True`), task default cap=`${cmqt.get('default_task_max_budget_usd', 2.0)}`, max session reuse=`{cmqt.get('max_session_tokens', 100000)}` tokens.",
        f"- **AGY Gemini Pool**: status=`{gqt.get('status', 'normal')}`, trigger=`5h <= {gqt.get('min_remaining_5h_percent', 10)}% OR 7d <= {gqt.get('min_remaining_7d_percent', 10)}%` remaining → fallback=`{gqt.get('fallback_model', 'gpt-6.2-sol')}` / review=`{gqt.get('fallback_review_model', 'gpt-6.2-astra')}`.",
        f"- **AGY Claude Pool**: status=`{clqt.get('status', 'scarce')}` (`manual_only={clqt.get('manual_only', True)}`), **不参与自动降级链**，日常视觉/文本在 Gemini 主控中直接委派 `claude` MCP `sonnet`。",
    ])
    for pname, pcfg in (("AGY Gemini", gqt),):
        st = str(pcfg.get("status") or "normal").lower()
        if st in ("low_quota", "warn", "exhausted"):
            fb_main = pcfg.get("fallback_model", "gpt-6.2-sol")
            fb_rev = pcfg.get("fallback_review_model", "gpt-6.2-astra")
            lines.append(
                f"> [!IMPORTANT]\n> **{pname} 池已处于 `{st}`（5h/7d 剩余 ≤ {pcfg.get('min_remaining_5h_percent', 10)}% 切流模式）**："
                f"按 `14×3` Rules 区分轻重任务并切流："
                f"**原池任务**→ `{fb_main}`；"
                f"**重型架构、疑难分析、安全审计与异构审批**（`[ROUTE:REVIEW]` / `[ROUTE:DEEP]`）→ `{fb_rev}`。"
                "仅 AGY Gemini 降额时，`Write Guard` 自动升级为 `strict`。"
            )
    lines.append("")
    return "\n".join(lines)


def _save_policy_and_sync(updates: dict[str, Any]) -> dict[str, Any]:
    with _POLICY_LOCK:
        policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))

        if isinstance(updates.get("pools"), dict):
            pools = policy.setdefault("pools", {})
            for pk in ("agy_gemini", "agy_claude"):
                pv = updates["pools"].get(pk)
                if isinstance(pv, dict) and isinstance(pv.get("models"), list):
                    cleaned_pool = [str(m).strip() for m in pv["models"] if str(m).strip()]
                    if cleaned_pool:
                        pools.setdefault(pk, {})["models"] = cleaned_pool

        if isinstance(updates.get("roles"), dict):
            roles = policy.setdefault("roles", {})
            for rk, rv in updates["roles"].items():
                if isinstance(rv, dict):
                    cur = dict(roles.get(rk) or {})
                    for f in ("label", "primary", "fallback"):
                        if rv.get(f):
                            cur[f] = str(rv[f]).strip()
                    roles[rk] = cur

        if isinstance(updates.get("allowed_models"), list) and updates["allowed_models"]:
            cleaned = [str(m).strip() for m in updates["allowed_models"] if str(m).strip()]
            if cleaned:
                policy["allowed_models"] = cleaned
                policy.setdefault("pools", {}).setdefault("codex", {})["models"] = cleaned

        if isinstance(updates.get("tiers"), dict):
            tiers = policy.setdefault("tiers", {})
            for key, val in updates["tiers"].items():
                if isinstance(val, dict):
                    k = str(key).upper()
                    existing = dict(tiers.get(k) or {})
                    if val.get("model"):
                        existing["model"] = str(val["model"]).strip()
                    if val.get("reasoning_effort"):
                        existing["reasoning_effort"] = str(val["reasoning_effort"]).strip().lower()
                    if isinstance(val.get("fallback"), list):
                        existing["fallback"] = [str(x).strip() for x in val["fallback"] if str(x).strip()]
                    tiers[k] = existing
            # Keep T1/T2/T3 aliases synced with FAST/WORK/REVIEW
            for alias, target in (("T1", "FAST"), ("T2", "WORK"), ("T3", "REVIEW")):
                if target in tiers:
                    tiers[alias] = dict(tiers[target])
            # Sync tool_defaults with WORK/HEAVY/REVIEW
            td = policy.setdefault("tool_defaults", {})
            if "WORK" in tiers:
                td["codex_run_task"] = {"model": tiers["WORK"]["model"], "reasoning_effort": tiers["WORK"]["reasoning_effort"]}
            if "HEAVY" in tiers:
                td["codex_start_task"] = {"model": tiers["HEAVY"]["model"], "reasoning_effort": tiers["HEAVY"]["reasoning_effort"]}
            if "REVIEW" in tiers:
                td["codex_ask"] = {"model": tiers["REVIEW"]["model"], "reasoning_effort": tiers["REVIEW"]["reasoning_effort"]}

        if isinstance(updates.get("task_matrix"), list) and updates["task_matrix"]:
            incoming = updates["task_matrix"]
            if len(incoming) == len(policy.get("task_matrix") or []):
                policy["task_matrix"] = incoming
            else:
                by_id = {str(r.get("id")): r for r in (policy.get("task_matrix") or []) if isinstance(r, dict)}
                for patch in incoming:
                    if isinstance(patch, dict) and str(patch.get("id")) in by_id:
                        by_id[str(patch["id"])].update(patch)
                policy["task_matrix"] = list(by_id.values())

        if isinstance(updates.get("write_guard"), dict):
            wg = policy.setdefault("write_guard", {})
            for k in ("mode", "max_direct_code_lines"):
                if k in updates["write_guard"]:
                    wg[k] = updates["write_guard"][k]

        if isinstance(updates.get("quota_thresholds"), dict):
            qt = policy.setdefault("quota_thresholds", {})
            for pool_key in ("codex", "agy_gemini", "agy_claude"):
                pv = updates["quota_thresholds"].get(pool_key)
                if isinstance(pv, dict):
                    cur = dict(qt.get(pool_key) or {})
                    cur.update(pv)
                    qt[pool_key] = cur

        POLICY_PATH.write_text(json.dumps(policy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        AGENTS_MD_PATH.parent.mkdir(parents=True, exist_ok=True)
        AGENTS_MD_PATH.write_text(_render_agents_md(policy), encoding="utf-8")
        return policy


def _build_state(force_quota: bool = False, *, app: bool = False) -> dict[str, Any]:
    return {
        "policy": _load_policy(),
        "discovery": _get_app_discovery()["codex"] if app else discover_codex_models(),
        "quota": fetch_codex_quota(force=force_quota),
        "traffic": collect_traffic_snapshot("7d"),
        "policy_path": str(POLICY_PATH),
        "agents_md_path": str(AGENTS_MD_PATH),
    }


def _get_app_discovery(force: bool = False) -> dict[str, Any]:
    global _app_discovery
    with _DISCOVERY_LOCK:
        if not force and _app_discovery and time.monotonic() - _app_discovery[0] < _DISCOVERY_TTL_SECONDS:
            return _app_discovery[1]

        codex = discover_codex_models()
        claude = discover_claude_models()
        # Allowlist display fields and scrub configured credentials even if a provider echoes them.
        headers = _build_auth_headers(_read_provider_config())
        _, claude_env = _claude_settings()
        secrets = {value for key, value in headers.items() if key.lower() != "user-agent"}
        secrets.update(value.split(" ", 1)[-1] for value in tuple(secrets))
        for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
            secrets.update((str(claude_env.get(key) or ""), os.environ.get(key, "")))

        def public(value: Any) -> str:
            return redact_secrets(_public_text(value, secrets), secrets=secrets)

        public_codex = {key: public(codex.get(key)) for key in (
            "provider_name", "default_model", "default_reasoning_effort",
        )}
        for key in ("live_models", "recommended_models", "legacy_models"):
            models = codex.get(key)
            public_codex[key] = [text for model in models if (text := public(model))] if isinstance(models, list) else []
        public_claude = {
            "top_model": public(claude.get("top_model")),
            "aliases": {
                alias: {field: public(mapping(details).get(field)) for field in ("name", "model")}
                for alias, details in mapping(claude.get("aliases")).items()
                if alias in ("sonnet", "opus", "fable", "haiku")
            },
        }
        result = {"codex": public_codex, "claude": public_claude}
        _app_discovery = (time.monotonic(), result)
        return result


def _get_overview_quota(force: bool) -> dict[str, Any]:
    global _quota_retry
    with _QUOTA_LOCK:
        # The provider helper already caches successful responses. Back off after a
        # failed refresh so live polling does not continuously retry an offline provider.
        if not force and _quota_retry and time.monotonic() < _quota_retry[0]:
            return _quota_retry[1]
        quota = fetch_sub2api_quota(force=force)
        _quota_retry = (time.monotonic() + _QUOTA_RETRY_SECONDS, quota) if quota.get("error") else None
        return quota


def _build_overview(range_key: str = "7d", force_quota: bool = False,
                    conversation_id: str | None = None) -> dict[str, Any]:
    quota = _get_overview_quota(force_quota)
    discovery = _get_app_discovery()
    traffic = collect_traffic_snapshot(
        range_key=range_key, conversation_id=conversation_id, max_trace_steps=50,
    )
    for turn in traffic.get("turn_records") or []:
        if isinstance(turn, dict) and isinstance(turn.get("details"), list) and len(turn["details"]) > 10:
            turn["details"] = sorted(turn["details"], key=lambda d: str(d.get("ts_local") or ""))[-10:]
    for call in (traffic.get("live_activity") or {}).get("active_calls") or []:
        if isinstance(call, dict):
            for sfield in ("reasoning_stream", "output_stream", "command_stream"):
                sval = str(call.get(sfield) or "")
                if len(sval) > 240:
                    call[sfield] = sval[-240:]
    today = traffic if range_key == "today" else collect_traffic_snapshot(range_key="today", max_trace_steps=0)
    traffic["today_total_tokens"] = today["summary"]["total_tokens"]
    traffic["review_gate"] = traffic["live_activity"]["review_gate"]
    return {
        "quota": quota,
        "channels": redact_payload(get_channel_status()),
        "traffic": redact_payload(traffic),
        "policy": _load_policy(),
        "discovery": discovery,
        "review_principles": [principle.replace("**", "") for principle in REVIEW_PRINCIPLES],
    }


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "router_open_configurator":
        return _build_overview(range_key="7d")

    if name == "router_app_get_overview":
        return _build_overview(
            range_key=str(args.get("range") or "7d"),
            force_quota=args.get("force_quota") is True,
            conversation_id=str(args.get("conversation_id") or "").strip() or None,
        )

    if name == "router_app_get_live_delta":
        return redact_payload(collect_live_delta(cursors=mapping(args.get("cursors"))))

    if name in ("router_get_config", "router_app_get_state"):
        return _build_state(app=name == "router_app_get_state")

    if name in ("router_get_traffic", "router_app_get_traffic"):
        rng = str(args.get("range") or "7d")
        cid = str(args.get("conversation_id") or "").strip() or None
        return collect_traffic_snapshot(range_key=rng, conversation_id=cid)

    if name in ("router_refresh_models", "router_app_refresh_models"):
        disc = _get_app_discovery(force=True)["codex"] if name == "router_app_refresh_models" else discover_codex_models()
        quota = fetch_codex_quota(force=True)
        sync_requested = name == "router_refresh_models" and bool(args.get("sync_allowed", False))
        if sync_requested and disc.get("recommended_models"):
            _save_policy_and_sync({"allowed_models": disc["recommended_models"]})
        return {
            "policy": _load_policy(),
            "discovery": disc,
            "quota": quota,
            "traffic": collect_traffic_snapshot("7d"),
            "synced": sync_requested,
        }

    if name == "router_update_routing":
        saved = _save_policy_and_sync(args)
        return {
            "saved": True,
            "policy": saved,
            "discovery": discover_codex_models(),
            "quota": fetch_codex_quota(force=False),
        }

    if name in ("router_switch_channel", "router_app_switch_channel"):
        global _app_discovery, _quota_retry
        ch = str(args.get("channel") or "").strip() or None
        codex_ch = str(args.get("codex") or "").strip() or ch
        claude_ch = str(args.get("claude") or "").strip() or ch
        if not codex_ch and not claude_ch:
            return {"switched": False, "channels": redact_payload(get_channel_status())}
        res = redact_payload(
            switch_channels(codex=codex_ch, claude=claude_ch, refresh_mcp=True, refresh_router=False)
        )
        with _DISCOVERY_LOCK:
            _app_discovery = None
        with _QUOTA_LOCK:
            _quota_retry = None
        res["quota"] = _get_overview_quota(True)
        return res

    if name == "router_app_test_channel":
        return redact_payload(test_channels())

    raise LookupError(f"Unknown tool: {name}")


def _format_output(name: str, data: dict[str, Any]) -> str:
    if name == "router_app_get_live_delta":
        active = bool(data.get("active"))
        calls = len(data.get("active_calls") or [])
        return f"[Model Router · Live Delta] active={active} calls={calls}"
    if name in ("router_open_configurator", "router_app_get_overview"):
        tr = data.get("traffic") or {}
        q = data.get("quota") or {}
        rem = q.get("remaining_usd")
        rem_str = f"${rem}" if rem is not None else "unknown"
        turns = len(tr.get("turn_records") or [])
        active = bool((tr.get("live_activity") or {}).get("active"))
        return (
            f"[Model Router · Overview] range={tr.get('range_key', '7d')} "
            f"remaining={rem_str} turns={turns} active={active}"
        )
    if name in ("router_switch_channel", "router_app_switch_channel"):
        st = (data.get("status") or data.get("channels") or {})
        cx = (st.get("codex") or {}).get("channel", "?")
        cl = (st.get("claude") or {}).get("channel", "?")
        return f"[Model Router · Channel] codex={cx} claude={cl}\n" + json.dumps(data, ensure_ascii=False)
    if name == "router_app_test_channel":
        cx = data.get("codex") or {}
        cl = data.get("claude") or {}
        return (
            f"[Model Router · Channel Test] "
            f"codex={'OK' if cx.get('ok') else 'ERR'}({cx.get('latency_ms', 0)}ms) "
            f"claude={'OK' if cl.get('ok') else 'ERR'}({cl.get('latency_ms', 0)}ms)"
        )
    policy = data.get("policy") or {}
    disc = data.get("discovery") or {}
    quota = data.get("quota") or {}
    tiers = policy.get("tiers") or {}
    gear_str = ", ".join(
        f"{k}={tiers[k]['model']}/{tiers[k]['reasoning_effort']}"
        for k in ("FAST", "WORK", "HEAVY", "REVIEW", "AUDIT", "DEEP")
        if k in tiers
    )
    q_str = f" | Codex Bal: ${quota['remaining_usd']}" if quota.get("available") and quota.get("remaining_usd") is not None else ""
    prefix = (
        f"[Codex Router | Provider: {disc.get('provider_name', '?')} | "
        f"Live Codex Models: {len(disc.get('live_models') or [])}{q_str} | "
        f"Gears: {gear_str}]"
    )
    return prefix + "\n" + json.dumps(data, ensure_ascii=False)


def handle_message(message: dict[str, Any]) -> dict[str, Any]:
    method = message.get("method")
    params = message.get("params") or {}

    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2025-03-26"),
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": SERVER_INFO,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "resources/list":
        return {"resources": RESOURCES}
    if method == "resources/read":
        uri = params.get("uri")
        if uri != CONFIG_UI_URI:
            raise ValueError(f"Unknown resource URI: {uri}")
        html = UI_HTML_PATH.read_text(encoding="utf-8")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": MIME_MCP_APP,
                    "text": html,
                    "_meta": {"ui": {"prefersBorder": False}},
                }
            ]
        }
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(args, dict):
            raise ValueError("Invalid tools/call parameters.")
        try:
            data = _call_tool(name, args)
            return {
                "content": [{"type": "text", "text": _format_output(name, data)}],
                "structuredContent": data,
            }
        except Exception as exc:
            message = redact_secrets(str(exc))
            if name in {"router_open_configurator", "router_app_get_overview", "router_app_get_live_delta", "router_app_get_state", "router_app_refresh_models"}:
                message = "Model Router could not load the requested monitor data."
            return {"isError": True, "content": [{"type": "text", "text": message}]}

    raise LookupError(f"Unknown MCP method: {method}")


def _dispatch(message: dict[str, Any]) -> None:
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    try:
        reply["result"] = handle_message(message)
    except LookupError as exc:
        reply["error"] = {"code": -32601, "message": redact_secrets(str(exc))}
    except ValueError as exc:
        reply["error"] = {"code": -32602, "message": redact_secrets(str(exc))}
    except Exception as exc:
        reply["error"] = {"code": -32603, "message": f"CodexRouterMCP error: {redact_secrets(str(exc))}"}
    _write_stdout(reply)


def main() -> int:
    if "--doctor" in sys.argv[1:]:
        sys.stdout.buffer.write((json.dumps(_build_overview(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return 0

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="router-mcp") as pool:
        for raw_line in sys.stdin.buffer:
            line = raw_line.strip()
            if not line:
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                _write_stdout({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON."}})
                continue
            if not isinstance(message, dict) or "id" not in message:
                continue
            if message.get("method") == "tools/call":
                pool.submit(_dispatch, message)
            else:
                _dispatch(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
