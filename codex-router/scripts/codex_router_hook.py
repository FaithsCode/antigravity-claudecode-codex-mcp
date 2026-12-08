"""Deterministic PreToolUse routing, quota guard, and live beacons."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sys
import time
from typing import Any
from uuid import uuid4

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from codex_discovery import _host_key, _read_provider_config, fetch_sub2api_quota
from review_gate_hook import record_review_request
from router_runtime import (
    EXEC_TOOLS, LIVE_PATH, REVIEW_PATH, ROOT, ROUTE_TAG, TRACE_PATH, append_trace, edit_state,
    epoch, expires, mapping, read_json, read_records, review_target, telemetry_path, tool_target,
    wrapped_args_key,
)

_EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max", "ultra"]
_RE_REVIEW_HINT = re.compile(r"复审|二审|三审|re-?review|round[-\s]*[2-9]", re.I)
_REVIEW_THREAD_MAX_AGE_SEC = 480.0
_REVIEW_THREAD_MAX_TOKENS = 45000
_REVIEW_CONTRACT = (
    "\n\n[REVIEW_CONTRACT] 请在回复第一行严格输出 [VERDICT:PASS]（无P0阻断问题）或 "
    "[VERDICT:BLOCK]（存在Bug/算错钱/丢数据/越权/安全漏洞/破坏契约/测试失败等P0阻断问题）。"
    "若判 BLOCK，必须逐条写明阻断项、代码证据、影响及可验证解除条件；"
    "纯代码风格、命名或轻微 P2 优化建议严禁判 BLOCK，仅列在建议区。"
)


def _load_policy() -> dict[str, Any]:
    return read_json(ROOT / "routing_policy.json")


def _evaluate_codex_quota(policy: dict[str, Any], pool_key: str = "codex") -> tuple[str, str, dict[str, Any]]:
    """Return ('normal'|'warn'|'stop', message, codex_quota_cfg)."""
    qt = policy.get("quota_thresholds") or {}
    qcfg = dict(qt.get("codex") or {})
    if not qcfg.get("enabled", True):
        return "normal", "", qcfg
    try:
        q = fetch_sub2api_quota(force=False, cache_ttl_sec=60)
    except Exception:
        return "normal", "", qcfg
    if not q.get("available"):
        return "normal", "", qcfg

    channels = mapping(q.get("channels"))
    ch = mapping(channels.get(pool_key))
    if q.get("shared_billing") is False:
        if not ch or not ch.get("available"):
            return "normal", "", qcfg
        used_pct = ch.get("used_percent")
        rem_usd = ch.get("remaining_usd")
        today_cost = ch.get("today_actual_cost")
        monthly_limit = ch.get("monthly_limit_usd")
    else:
        used_pct = q.get("used_percent")
        rem_usd = q.get("remaining_usd")
        today_cost = q.get("today_actual_cost")
        monthly_limit = q.get("monthly_limit_usd")
    stop_pct = float(qcfg.get("stop_used_percent") or 0)
    warn_pct = float(qcfg.get("warn_used_percent") or 0)
    is_vercel = (
        ch.get("provider_kind") == "vercel"
        or ch.get("plan_name") == "Vercel AI Gateway"
        or (q.get("shared_billing") is not False and q.get("provider_name") == "Vercel AI Gateway")
    )
    min_rem = float(qcfg.get("vercel_min_remaining_usd", 1.0) if is_vercel else (qcfg.get("min_remaining_usd") or 0))
    daily_budget = float(qcfg.get("daily_budget_usd") or 0)
    stop_fb = str(qcfg.get("stop_fallback_model") or "Gemini 4 Hydrogen")
    warn_fb = str(qcfg.get("warn_fallback_model") or "gpt-6.1-sol")
    provider_label = "Vercel AI Gateway" if is_vercel else str(q.get("provider_name") or "Sub2API")

    stop_reasons: list[str] = []
    if used_pct is not None and stop_pct > 0 and float(used_pct) >= stop_pct:
        stop_reasons.append(f"月度已用 {used_pct}% >= 熔断阈值 {stop_pct}%")
    if rem_usd is not None and min_rem > 0 and float(rem_usd) <= min_rem:
        stop_reasons.append(f"剩余余额 ${rem_usd} <= 最低保留 ${min_rem}")
    if daily_budget > 0 and today_cost is not None and float(today_cost) >= daily_budget:
        stop_reasons.append(f"今日已消费 ${today_cost} >= 日上限 ${daily_budget}")

    if stop_reasons:
        limit_info = f"（总额度 ${monthly_limit}）" if monthly_limit else ""
        return (
            "stop",
            f"{provider_label} 渠道已触发余额熔断：{'；'.join(stop_reasons)}{limit_info}。"
            f"请立即停止调用 Codex 和 Claude MCP，自动切换至备用模型：{stop_fb}。",
            qcfg,
        )

    if used_pct is not None and warn_pct > 0 and float(used_pct) >= warn_pct:
        return (
            "warn",
            f"{provider_label} 已达预警阈值（已用 {used_pct}% >= {warn_pct}%），自动降档为 {warn_fb}",
            qcfg,
        )

    return "normal", "", qcfg


def _active_codex_model_prefix() -> str:
    try:
        cfg = _read_provider_config()
    except Exception:
        return ""
    return "openai/" if _host_key(str(cfg.get("base_url") or "")) == "https://ai-gateway.vercel.sh" else ""


def _review_thread_health(tid: str, rows: list[dict[str, Any]], now: float | None = None) -> tuple[bool, str]:
    """Return (is_healthy, stale_reason) for reusing an existing review thread_id."""
    cur_now = time.time() if now is None else now
    last_ts: float | None = None
    cum_tokens = 0
    for row in rows:
        if str(row.get("thread_id") or "").strip() != tid:
            continue
        ts = epoch(row.get("timestamp") or row.get("ts"))
        if ts is not None and (last_ts is None or ts > last_ts):
            last_ts = ts
        usage = mapping(row.get("token_usage") or row.get("usage"))
        try:
            tot = int(usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            tot = 0
        cum_tokens += max(0, tot)
    if last_ts is not None and (cur_now - last_ts) > _REVIEW_THREAD_MAX_AGE_SEC:
        mins = int((cur_now - last_ts) // 60)
        return False, f"距上次活跃已超 {mins} 分钟"
    if cum_tokens > _REVIEW_THREAD_MAX_TOKENS:
        return False, f"累计上下文达 {cum_tokens} tokens (> {_REVIEW_THREAD_MAX_TOKENS})"
    return True, ""


def _route_codex_call(
    codex_tool: str, target_args: dict[str, Any], is_wrapped: bool, policy: dict[str, Any],
    conversation_id: str = "", wrap_key: str = "Arguments", default_cwd: str = "",
) -> dict[str, Any]:
    quota_level, quota_msg, qcfg = _evaluate_codex_quota(policy)
    if quota_level == "stop":
        return {"decision": "deny", "reason": quota_msg}

    allowed_models = set(policy.get("allowed_models") or [])
    aliases = dict(policy.get("model_aliases") or {})
    effort_limits = dict(policy.get("model_effort_limits") or {})
    tiers = dict(policy.get("tiers") or {})
    tool_defaults = dict(policy.get("tool_defaults") or {})
    default_cfg = dict(tool_defaults.get(codex_tool) or {"model": "gpt-6.2-sol", "reasoning_effort": "medium"})

    updated = dict(target_args)
    reasons: list[str] = []

    if codex_tool == "codex_ask" and not str(updated.get("cwd") or "").strip() and default_cwd:
        updated["cwd"] = default_cwd
        reasons.append("自动补全工作目录 cwd")

    prompt = str(updated.get("prompt") or "")
    route_match = ROUTE_TAG.search(prompt)
    tier_cfg: dict[str, Any] | None = None
    if route_match:
        tier_key = route_match.group(1).upper()
        tier_cfg = tiers.get(tier_key)
        if isinstance(tier_cfg, dict):
            desired_model = str(tier_cfg.get("model") or default_cfg["model"])
            desired_effort = str(tier_cfg.get("reasoning_effort") or default_cfg["reasoning_effort"])
            if updated.get("model") != desired_model:
                updated["model"] = desired_model
                reasons.append(f"根据 [ROUTE:{tier_key}] 锁定模型为 {desired_model}")
            if updated.get("reasoning_effort") != desired_effort:
                updated["reasoning_effort"] = desired_effort
                reasons.append(f"根据 [ROUTE:{tier_key}] 锁定推理等级为 {desired_effort}")

    model = str(updated.get("model") or "").strip().removeprefix("openai/")
    if not model:
        model = str(default_cfg["model"]).removeprefix("openai/")
        updated["model"] = model
        reasons.append(f"未指定 model，自动补全默认模型 {model}")
    else:
        updated["model"] = model

    if model in aliases:
        mapped = str(aliases[model])
        reasons.append(f"模型 {model} 已淘汰或不可用，已自动升级为 {mapped}")
        model = mapped
        updated["model"] = model
    elif allowed_models and model not in allowed_models:
        fallback_model = str(default_cfg["model"])
        reasons.append(f"模型 {model} 不在允许的 GPT-6.x 白名单，已回退为 {fallback_model}")
        model = fallback_model
        updated["model"] = model

    supported_efforts = list(effort_limits.get(model) or effort_limits.get("*") or ["low", "medium", "high"])
    effort = str(updated.get("reasoning_effort") or "").strip().lower()
    if not effort:
        effort = str((tier_cfg or default_cfg).get("reasoning_effort") or "medium")
        if effort not in supported_efforts:
            effort = supported_efforts[-1]
        updated["reasoning_effort"] = effort
        reasons.append(f"自动补全推理等级 {effort}")
    elif effort not in supported_efforts:
        clamped = supported_efforts[-1]
        updated["reasoning_effort"] = clamped
        reasons.append(f"{model} 不支持 reasoning_effort={effort}，已收敛为 {clamped}")

    allow_max_ultra = bool(qcfg.get("allow_max_ultra_effort", False))
    if updated.get("reasoning_effort") in {"max", "ultra"} and not allow_max_ultra:
        return {
            "decision": "deny",
            "reason": (
                f"Codex 常规路由禁止未授权的 reasoning_effort={updated['reasoning_effort']}。"
                "请降档至 high/xhigh，或在 routing_policy.json 中显式开启 allow_max_ultra_effort。"
            ),
        }

    is_review = review_target(codex_tool, target_args) or review_target(codex_tool, updated)
    if is_review:
        codex_rows = list(read_records(telemetry_path("codex"), tail=500))
        if updated.get("thread_id"):
            tid = str(updated["thread_id"]).strip()
            writable_used = False
            known_ro = False
            for row in codex_rows:
                if str(row.get("thread_id") or "").strip() == tid:
                    sb = str(row.get("sandbox") or "").strip().lower()
                    if row.get("tool") in {"codex_run_task", "codex_start_task"} and sb != "read-only":
                        writable_used = True
                    elif row.get("tool") == "codex_ask" or sb == "read-only":
                        known_ro = True
            if writable_used or (codex_tool == "codex_start_task" and not known_ro):
                return {
                    "decision": "deny",
                    "reason": f"评审禁止复用可写或未知权限的 thread_id={tid[:12]}...；请移除 thread_id 新开只读评审线程。",
                }
            healthy, stale_reason = _review_thread_health(tid, codex_rows)
            if not healthy:
                updated.pop("thread_id", None)
                reasons.append(f"旧评审线程已过期或膨胀（{stale_reason}），已自动剥离 thread_id 新开只读线程防首包超时")
        if codex_tool == "codex_ask":
            req_timeout = updated.get("timeout_sec")
            if req_timeout is None or (isinstance(req_timeout, (int, float)) and not isinstance(req_timeout, bool) and float(req_timeout) > 150.0):
                updated["timeout_sec"] = 150
                reasons.append("收敛 codex_ask 同步超时上限为 150s（防撞宿主 180s 硬限）")
        if codex_tool == "codex_start_task":
            req_sandbox = str(updated.get("sandbox") or "").strip().lower()
            if req_sandbox and req_sandbox != "read-only":
                return {
                    "decision": "deny",
                    "reason": f"异步评审任务禁止可写沙箱 sandbox={req_sandbox}，请省略 sandbox 或设为 read-only。",
                }
            if req_sandbox != "read-only":
                updated["sandbox"] = "read-only"
                reasons.append("异步评审强制锁定 sandbox=read-only")
        re_effort = str(qcfg.get("re_review_effort") or "medium").strip().lower()
        review_state = mapping(read_json(REVIEW_PATH).get(conversation_id)) if conversation_id else {}
        is_followup_review = int(review_state.get("review_rounds") or 0) >= 1 or (
            bool(updated.get("thread_id")) and bool(_RE_REVIEW_HINT.search(prompt))
        )
        if is_followup_review and re_effort in supported_efforts and updated.get("reasoning_effort") in _EFFORT_ORDER:
            if _EFFORT_ORDER.index(updated["reasoning_effort"]) > _EFFORT_ORDER.index(re_effort):
                updated["reasoning_effort"] = re_effort
                reasons.append(f"复审第 2 轮起自动降档为 {re_effort}")
        if "[REVIEW_CONTRACT]" not in prompt:
            updated["prompt"] = prompt + _REVIEW_CONTRACT
            reasons.append("已注入 Astra 审查结论契约")
        # Do not silently downgrade the mandatory reviewer when the fuse only warns.
        if quota_level == "warn":
            reasons.append("Sub2API 共享池达到预警阈值；保留 Astra 审查")
    elif quota_level == "warn":
        warn_model = str(qcfg.get("warn_fallback_model") or "gpt-6.1-sol").strip()
        warn_effort = str(qcfg.get("warn_fallback_effort") or "medium").strip().lower()
        if warn_model:
            updated["model"] = warn_model
        if warn_effort in _EFFORT_ORDER and updated.get("reasoning_effort") in _EFFORT_ORDER:
            if _EFFORT_ORDER.index(updated["reasoning_effort"]) > _EFFORT_ORDER.index(warn_effort):
                updated["reasoning_effort"] = warn_effort
        reasons.append(quota_msg)

    prefix = _active_codex_model_prefix()
    if prefix and updated.get("model") and not str(updated["model"]).startswith(prefix):
        updated["model"] = f"{prefix}{updated['model']}"

    return _allow(target_args, updated, is_wrapped, "；".join(reasons), wrap_key=wrap_key)


def _allow(original: dict[str, Any], updated: dict[str, Any], wrapped: bool, reason: str,
           wrap_key: str = "Arguments") -> dict[str, Any]:
    result: dict[str, Any] = {"decision": "allow"}
    if reason:
        result["reason"] = reason
    if updated != original:
        result["overwrite"] = {wrap_key: updated} if wrapped else updated
    return result


def _claude_usage_guards(
    session_id: str | None, daily_budget: float, max_session_tokens: int,
) -> tuple[Decimal, int]:
    """Return (today_cost_usd, cumulative_session_tokens) from full Claude telemetry."""
    today = datetime.now().astimezone().date()
    today_cost = Decimal("0")
    session_tokens = 0
    for row in read_records(telemetry_path("claude")):
        ts = epoch(row.get("timestamp") or row.get("ts"))
        if daily_budget > 0 and ts is not None:
            if datetime.fromtimestamp(ts).astimezone().date() == today:
                raw_c = row.get("cost_usd")
                if raw_c is not None:
                    try:
                        c = Decimal(str(raw_c))
                        if c.is_finite() and c > 0:
                            today_cost += c
                    except (InvalidOperation, ValueError, TypeError):
                        pass
        if session_id and str(row.get("session_id") or "").strip() == session_id:
            usage = mapping(row.get("token_usage") or row.get("usage"))
            row_total = 0
            for k in ("input_tokens", "cache_read_tokens", "cache_read_input_tokens", "cache_creation_tokens", "cache_creation_input_tokens", "output_tokens"):
                try:
                    row_total += max(0, int(usage.get(k) or 0))
                except (TypeError, ValueError):
                    pass
            try:
                explicit_total = max(0, int(usage.get("total_tokens") or 0))
            except (TypeError, ValueError):
                explicit_total = 0
            session_tokens += max(explicit_total, row_total)
    return today_cost, session_tokens


def _route_claude_call(
    claude_tool: str, args: dict[str, Any], wrapped: bool, policy: dict[str, Any],
    wrap_key: str = "Arguments",
) -> dict[str, Any]:
    level, message, _ = _evaluate_codex_quota(policy, pool_key="claude")
    if level == "stop":
        return {"decision": "deny", "reason": message}

    qt = policy.get("quota_thresholds") or {}
    c_cfg = dict(qt.get("claude_mcp") or {})
    updated = dict(args)
    prompt = str(args.get("prompt") or "")
    reasons: list[str] = []

    if c_cfg.get("enabled", True):
        daily_budget = float(c_cfg.get("daily_budget_usd") or 0)
        max_sess_tok = int(c_cfg.get("max_session_tokens") or 0)
        sess_id = str(args.get("session_id") or "").strip() or None
        if daily_budget > 0 or (sess_id and max_sess_tok > 0):
            today_cost, sess_tok = _claude_usage_guards(sess_id, daily_budget, max_sess_tok)
            budget_dec = Decimal(str(daily_budget))
            if daily_budget > 0 and today_cost >= budget_dec:
                return {
                    "decision": "deny",
                    "reason": f"Claude MCP 今日消费已达 ${today_cost:.2f} >= 日上限 ${budget_dec:.2f}，已触发独立日预算熔断。",
                }
            if sess_id and max_sess_tok > 0 and sess_tok > max_sess_tok:
                return {
                    "decision": "deny",
                    "reason": (
                        f"Claude session_id={sess_id[:12]}... 累计上下文达 {sess_tok} tokens（> 上限 {max_sess_tok}），"
                        "禁止继续复用毒 Session，请新开干净会话。"
                    ),
                }

    raw_effort = str(args.get("effort") or "").strip().lower()
    if raw_effort == "ultra":
        return {"decision": "deny", "reason": "Claude MCP 不支持 effort=ultra，已拒绝调用。"}
    allow_max = bool(c_cfg.get("allow_max_effort", False))
    if raw_effort == "max" and not allow_max:
        return {
            "decision": "deny",
            "reason": "Claude MCP 常规路由禁止未授权的 effort=max，请降档至 medium/high 或在 routing_policy.json 开启 allow_max_effort。",
        }
    if not raw_effort:
        updated["effort"] = "medium"
        reasons.append("自动收敛默认 effort=medium")

    model = str(args.get("model") or "").strip()
    permits_haiku = re.search(r"\[ROUTE:FAST\]|\bhaiku\b", prompt, re.I)
    if not model or ("haiku" in model.lower() and not permits_haiku):
        updated["model"] = "opus" if re.search(r"\[ROUTE:(DEEP|AUDIT|REVIEW)\]", prompt, re.I) else "sonnet"
        reasons.append(f"Claude Model Guard: {updated['model']}")

    if claude_tool == "claude_ask":
        if "disable_tools" not in args and "[ALLOW_TOOLS]" not in prompt:
            updated["disable_tools"] = True
            reasons.append("claude_ask 默认禁用工具（--tools \"\"）")
        ask_budget = float(c_cfg.get("default_ask_max_budget_usd") or 0)
        if "max_budget_usd" not in args and ask_budget > 0:
            updated["max_budget_usd"] = ask_budget
            reasons.append(f"注入单次预算上限 ${ask_budget:g}")
    elif claude_tool in {"claude_start_task", "claude_run_task"}:
        task_budget = float(c_cfg.get("default_task_max_budget_usd") or 0)
        if "max_budget_usd" not in args and task_budget > 0:
            updated["max_budget_usd"] = task_budget
            reasons.append(f"注入任务预算上限 ${task_budget:g}")

    if level == "warn":
        reasons.append("Sub2API Codex / Claude 共享池达到预警阈值")
    return _allow(args, updated, wrapped, "；".join(reasons), wrap_key=wrap_key)


def _check_write_guard(
    tool_name: str, args: dict[str, Any], policy: dict[str, Any]
) -> dict[str, Any]:
    guard = dict(policy.get("write_guard") or {})
    mode = str(guard.get("mode") or "off").strip().lower()
    if mode == "off":
        return {"decision": "allow"}

    quota_level, _, _ = _evaluate_codex_quota(policy)
    if quota_level == "stop":
        return {"decision": "allow"}

    qt = policy.get("quota_thresholds") or {}
    gemini_status = str((qt.get("agy_gemini") or {}).get("status") or "normal").lower()
    if gemini_status in ("low_quota", "warn", "exhausted"):
        mode = "strict"

    raw_path = str(args.get("Path") or args.get("TargetFile") or args.get("path") or "").strip()
    if not raw_path:
        return {"decision": "allow"}

    norm_path = raw_path.replace("\\", "/").lower()
    allow_subs = [str(s).lower() for s in (guard.get("allow_path_substrings") or [])]
    if any(sub in norm_path for sub in allow_subs):
        return {"decision": "allow"}

    code_exts = tuple(str(e).lower() for e in (guard.get("code_extensions") or []))
    if not any(norm_path.endswith(ext) for ext in code_exts):
        return {"decision": "allow"}

    if mode == "strict":
        return {
            "decision": "deny",
            "reason": "Strict Codex Router 模式已开启：业务源码修改必须委派给 codex_run_task / codex_start_task 执行。",
        }

    tool = tool_name.lower()
    if mode == "audit_large_code" and tool in {"write_file", "edit_file"}:
        if tool == "write_file":
            line_count = len(str(args.get("Content") or "").splitlines())
            action = "写入"
        else:
            edits = args.get("Edits")
            if isinstance(edits, list):
                if any(not isinstance(edit, dict) for edit in edits):
                    return {
                        "decision": "deny",
                        "reason": "edit_file Edits 参数格式无效，请修正或委派给 codex_run_task。",
                    }
                line_count = sum(len(str(edit.get("Replacement") or "").splitlines()) for edit in edits)
            else:
                line_count = len(str(args.get("Replacement") or "").splitlines())
            action = "编辑"
        raw_max = guard.get("max_direct_code_lines")
        max_lines = 80 if raw_max is None else int(raw_max)
        if line_count > max_lines:
            return {
                "decision": "deny",
                "reason": (
                    f"检测到直接{action}大段源码（{line_count} 行 > 阈值 {max_lines} 行）。"
                    "请按路由规则委派给 codex_run_task（[ROUTE:FAST] 或 [ROUTE:WORK] -> gpt-6.2-sol）以节省 AGY 主池额度。"
                ),
            }

    return {"decision": "allow"}


def _write_beacon(call_id: str, record: dict[str, Any], args: dict[str, Any], review_enabled: bool) -> None:
    now = time.time()
    entry = {
        **record, "call_id": call_id, "stage": "dispatching", "started_at": now,
        "prompt_preview": str(args.get("prompt") or "")[:240],
        "model": record["target_model"], "effort": record["target_effort"],
        "cwd": args.get("cwd"), "thread_id": args.get("thread_id"),
        "is_review": review_target(record["tool"], args),
    }
    try:
        with edit_state(LIVE_PATH) as state:
            for key, existing in list(state.items()):
                if expires(mapping(existing), now):
                    del state[key]
            state[call_id] = entry
        if review_enabled and entry["is_review"]:
            record_review_request(entry)
    except OSError:
        pass


def _handle(payload: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    tool_call = mapping(payload.get("toolCall"))
    raw_args = mapping(tool_call.get("args"))
    wrap_key = wrapped_args_key(raw_args)
    tool, args, wrapped = tool_target(str(tool_call.get("name") or ""), raw_args)
    pool = "other"
    cid = str(payload.get("conversationId") or payload.get("conversation_id") or "")
    ws_paths = payload.get("workspacePaths")
    default_cwd = str(
        payload.get("cwd")
        or (ws_paths[0] if isinstance(ws_paths, list) and ws_paths else "")
        or ""
    ).strip()
    if tool in EXEC_TOOLS:
        pool = "codex" if tool.startswith("codex_") else "claude_mcp"
        result = (
            _route_codex_call(tool, args, wrapped, policy, cid, wrap_key=wrap_key, default_cwd=default_cwd)
            if pool == "codex"
            else _route_claude_call(tool, args, wrapped, policy, wrap_key=wrap_key)
        )
    elif tool in {"write_file", "edit_file"}:
        result = _check_write_guard(tool, args, policy)
        model = str(payload.get("modelName") or "").lower()
        pool = "agy_claude" if "claude" in model else "agy_gemini" if "gemini" in model else "other"
    else:
        return {"decision": "allow"}

    overwrite = mapping(result.get("overwrite"))
    effective = (mapping(overwrite.get(wrap_key)) if wrapped else overwrite) or args
    call_id = str(tool_call.get("id") or uuid4())
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "conversation_id": str(payload.get("conversationId") or payload.get("conversation_id") or ""),
        "agy_model": str(payload.get("modelName") or ""),
        "call_id": call_id,
        "tool": tool,
        "pool": pool,
        "decision": result["decision"],
        "reason": str(result.get("reason") or ""),
        "target_model": str(effective.get("model") or ""),
        "target_effort": str(effective.get("reasoning_effort") or effective.get("effort") or ""),
    }
    if tool in EXEC_TOOLS or result["decision"] == "deny":
        append_trace(TRACE_PATH, record)
    if tool in EXEC_TOOLS and result["decision"] == "allow":
        _write_beacon(call_id, record, effective, mapping(policy.get("review_gate")).get("enabled", True))
    return result


def main() -> None:
    try:
        result = _handle(mapping(json.load(sys.stdin)), _load_policy())
    except (OSError, ValueError, TypeError, RecursionError):
        result = {"decision": "allow"}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
