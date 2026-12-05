"""Deterministic PreToolUse routing, quota guard, and live beacons."""

from __future__ import annotations

from datetime import datetime, timezone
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

from codex_discovery import fetch_sub2api_quota
from review_gate_hook import record_review_request
from router_runtime import (
    EXEC_TOOLS, LIVE_PATH, ROOT, ROUTE_TAG, TRACE_PATH, append_trace, edit_state,
    expires, mapping, read_json, review_target, tool_target,
)

_EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max", "ultra"]
_REVIEW_CONTRACT = (
    "\n\n[REVIEW_CONTRACT] 请在回复第一行严格输出 [VERDICT:PASS]（无P0阻断问题）或 "
    "[VERDICT:BLOCK]（存在Bug/算错钱/丢数据/越权/安全漏洞/破坏契约/测试失败等P0阻断问题）。"
    "纯代码风格或轻微优化建议不判BLOCK，列在建议区即可。"
)


def _load_policy() -> dict[str, Any]:
    return read_json(ROOT / "routing_policy.json")


def _evaluate_codex_quota(policy: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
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

    used_pct = q.get("used_percent")
    rem_usd = q.get("remaining_usd")
    today_cost = q.get("today_actual_cost")
    monthly_limit = q.get("monthly_limit_usd")
    stop_pct = float(qcfg.get("stop_used_percent") or 0)
    warn_pct = float(qcfg.get("warn_used_percent") or 0)
    min_rem = float(qcfg.get("min_remaining_usd") or 0)
    daily_budget = float(qcfg.get("daily_budget_usd") or 0)
    stop_fb = str(qcfg.get("stop_fallback_model") or "Gemini 4 Hydrogen")
    warn_fb = str(qcfg.get("warn_fallback_model") or "gpt-6.1-sol")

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
            f"Sub2API Codex / Claude 共享池已触发余额熔断：{'；'.join(stop_reasons)}{limit_info}。"
            f"请立即停止调用 Codex 和 Claude MCP，自动切换至备用模型：{stop_fb}。",
            qcfg,
        )

    if used_pct is not None and warn_pct > 0 and float(used_pct) >= warn_pct:
        return (
            "warn",
            f"Sub2API 共享池已达预警阈值（已用 {used_pct}% >= {warn_pct}%），自动降档为 {warn_fb}",
            qcfg,
        )

    return "normal", "", qcfg


def _route_codex_call(
    codex_tool: str, target_args: dict[str, Any], is_wrapped: bool, policy: dict[str, Any],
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

    model = str(updated.get("model") or "").strip()
    if not model:
        model = str(default_cfg["model"])
        updated["model"] = model
        reasons.append(f"未指定 model，自动补全默认模型 {model}")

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

    is_review = review_target(codex_tool, target_args) or review_target(codex_tool, updated)
    if is_review:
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

    return _allow(target_args, updated, is_wrapped, "；".join(reasons))


def _allow(original: dict[str, Any], updated: dict[str, Any], wrapped: bool, reason: str) -> dict[str, Any]:
    result: dict[str, Any] = {"decision": "allow"}
    if reason:
        result["reason"] = reason
    if updated != original:
        result["overwrite"] = {"Arguments": updated} if wrapped else updated
    return result


def _route_claude_call(
    args: dict[str, Any], wrapped: bool, policy: dict[str, Any],
) -> dict[str, Any]:
    level, message, _ = _evaluate_codex_quota(policy)
    if level == "stop":
        return {"decision": "deny", "reason": message}
    updated = dict(args)
    prompt = str(args.get("prompt") or "")
    model = str(args.get("model") or "").strip()
    permits_haiku = re.search(r"\[ROUTE:FAST\]|\bhaiku\b", prompt, re.I)
    if not model or ("haiku" in model.lower() and not permits_haiku):
        updated["model"] = "opus" if re.search(r"\[ROUTE:(DEEP|REVIEW)\]", prompt, re.I) else "sonnet"
    reason = f"Claude Model Guard: {updated['model']}" if updated != args else ""
    if level == "warn":
        reason = "；".join(filter(None, (reason, "Sub2API Codex / Claude 共享池达到预警阈值")))
    return _allow(args, updated, wrapped, reason)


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

    if mode == "audit_large_code" and tool_name.lower() == "write_file":
        content = str(args.get("Content") or "")
        line_count = len(content.splitlines())
        max_lines = int(guard.get("max_direct_code_lines") or 80)
        if line_count > max_lines:
            return {
                "decision": "deny",
                "reason": (
                    f"检测到直接写入大段源码（{line_count} 行 > 阈值 {max_lines} 行）。"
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
    tool, args, wrapped = tool_target(str(tool_call.get("name") or ""), mapping(tool_call.get("args")))
    pool = "other"
    if tool in EXEC_TOOLS:
        pool = "codex" if tool.startswith("codex_") else "claude_mcp"
        result = _route_codex_call(tool, args, wrapped, policy) if pool == "codex" else _route_claude_call(args, wrapped, policy)
    elif tool in {"write_file", "edit_file"}:
        result = _check_write_guard(tool, args, policy)
        model = str(payload.get("modelName") or "").lower()
        pool = "agy_claude" if "claude" in model else "agy_gemini" if "gemini" in model else "other"
    else:
        return {"decision": "allow"}

    overwrite = mapping(result.get("overwrite"))
    effective = (mapping(overwrite.get("Arguments")) if wrapped else overwrite) or args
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
