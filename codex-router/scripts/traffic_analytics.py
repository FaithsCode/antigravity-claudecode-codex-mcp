"""Collect a read-only traffic snapshot from local router and model logs."""

from datetime import datetime, timedelta
import heapq
import math
import os
from pathlib import Path
from typing import Any

from codex_discovery import configured_secrets, redact_payload, redact_secrets
from router_runtime import (
    LIVE_PATH, REVIEW_PATH, TERMINAL, TRACE_PATH, epoch, expires, mapping,
    read_json, read_records, tagged_verdict, telemetry_path,
)

_POOLS = ("agy_gemini", "agy_claude", "codex", "claude_mcp", "other")
_TOKEN_FIELDS = ("input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens", "total_tokens")
_POOL_FIELDS = (*_TOKEN_FIELDS, "billable_tokens", "steps", "cost_usd")


def _classify_pool(model_name: str) -> str:
    name = model_name.lower()
    if "gemini" in name:
        return "agy_gemini"
    if "claude" in name:
        return "agy_claude"
    if name.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "codex"
    return "other"


def _recent_transcripts(brain: Path) -> list[tuple[float, Path, str]]:
    transcripts: dict[str, tuple[float, Path, str]] = {}
    for pattern in ("*/transcript.jsonl", "*/.system_generated/logs/transcript.jsonl"):
        for path in brain.glob(pattern):
            cid = path.relative_to(brain).parts[0]
            try:
                modified = path.stat().st_mtime
            except OSError:
                continue
            if cid not in transcripts or modified > transcripts[cid][0]:
                transcripts[cid] = (modified, path, cid)
    return sorted(transcripts.values(), reverse=True)


def _integer(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _cost(value: Any) -> float:
    try:
        cost = float(value or 0)
        return cost if math.isfinite(cost) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _text(value: Any, limit: int = 600) -> str:
    return str(value or "")[:limit]


def _preview(value: Any, limit: int, secrets: set[str]) -> str:
    return redact_secrets(str(value or ""), secrets=secrets)[:limit]


def _work(obj: dict[str, Any], source: str, pool: str, ts: Any, local: datetime,
          secrets: set[str]) -> dict[str, Any]:
    usage = {**obj, **mapping(obj.get("token_usage") or obj.get("usage"))}
    input_tokens = _integer(usage.get("input_tokens"))
    cache_read = _integer(usage.get("cache_read_input_tokens") or usage.get("cached_input_tokens") or usage.get("cache_read_tokens"))
    cache_create = _integer(usage.get("cache_creation_input_tokens") or usage.get("cache_creation_tokens"))
    output = _integer(usage.get("output_tokens"))
    if source == "codex":  # Codex counts cached input inside input_tokens.
        input_tokens = max(0, input_tokens - cache_read)
    summary = obj.get("summary_preview") or obj.get("summary") or obj.get("content") or obj.get("reason") or obj.get("error")
    verdict = tagged_verdict(summary) or str(obj.get("verdict") or "")
    claude_cache = {"cache_read_input_tokens": cache_read, "cache_creation_input_tokens": cache_create} if pool == "claude_mcp" else {}
    return {
        "ts": ts if isinstance(ts, str) else local.isoformat(),
        "ts_local": local.isoformat(), "pool": pool, "source": source,
        "model": str(obj.get("model") or obj.get("target_model") or obj.get("agy_model") or "unknown"),
        "tool": str(obj.get("tool") or obj.get("event") or ""),
        "prompt_preview": _preview(obj.get("prompt_preview"), 240, secrets),
        "summary": _preview(summary, 600, secrets),
        "duration_ms": _integer(obj.get("duration_ms")),
        "input_tokens": input_tokens, "cache_read_tokens": cache_read, "cache_creation_tokens": cache_create,
        **claude_cache,
        "output_tokens": output, "total_tokens": _integer(usage.get("total_tokens")) or input_tokens + cache_read + cache_create + output,
        "cost_usd": _cost(obj.get("cost_usd") if obj.get("cost_usd") is not None else usage.get("cost_usd")),
        "verdict": verdict,
        "status": str(obj.get("status") or obj.get("decision") or ("failed" if obj.get("error") else "completed")),
    }


def _active_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    for field in ("active_calls", "active", "calls"):
        if isinstance(data.get(field), (dict, list)):
            entries = data[field]
            break
    else:
        entries = data
    if isinstance(entries, list):
        return [entry for entry in entries if isinstance(entry, dict)]
    return [{**entry, "call_id": entry.get("call_id") or key} for key, entry in entries.items() if isinstance(entry, dict)]


def _same_call(left: dict[str, Any], right: dict[str, Any], *, heuristic: bool) -> bool:
    if left.get("pool") != right.get("pool"):
        return False
    if left.get("call_id") and left["call_id"] == right.get("call_id"):
        return True
    if left.get("job_id") and right.get("job_id"):
        return left["job_id"] == right["job_id"]
    if not heuristic or left.get("tool") != right.get("tool"):
        return False
    if left.get("cwd") and right.get("cwd") and left["cwd"] != right["cwd"]:
        return False
    a, b = (_text(row.get("prompt_preview"), 240) for row in (left, right))
    t1, t2 = (epoch(row.get("started_at") or row.get("timestamp") or row.get("ts")) for row in (left, right))
    return bool(a and b and (a.startswith(b) or b.startswith(a)) and t1 is not None and t2 is not None and abs(t1 - t2) <= 15)


def _live_activity(config: Path, now: float, conversation_id: str | None,
                   recent_finished: list[dict[str, Any]], secrets: set[str]) -> dict[str, Any]:
    rows = []
    for server, pool in (("codex", "codex"), ("claude", "claude_mcp")):
        override = os.environ.get(f"{server.upper()}_ACTIVE_FILE", "").strip()
        path = Path(override).expanduser() if override else config / f"{server}-mcp-active.json"
        data = read_json(path)
        for row in _active_rows(data):
            if not (row.get("updated_at") or row.get("timestamp") or row.get("started_at") or row.get("ts")):
                row = {**row, "updated_at": data.get("updated_at")}
            if not expires(row, now) and str(row.get("status") or "").lower() not in TERMINAL:
                rows.append({**row, "pool": pool})

    merged = list(rows)
    claimed: set[int] = set()
    for beacon in _active_rows(read_json(LIVE_PATH)):
        if expires(beacon, now):
            continue
        if not beacon.get("pool"):
            tool = str(beacon.get("tool") or "")
            beacon["pool"] = "codex" if tool.startswith("codex_") else "claude_mcp" if tool.startswith("claude_") else "other"
        matches = [i for i, row in enumerate(rows) if i not in claimed and _same_call(beacon, row, heuristic=False)]
        if not matches:
            matches = [i for i, row in enumerate(rows) if i not in claimed and _same_call(beacon, row, heuristic=True)]
        if len(matches) == 1:
            index = matches[0]
            claimed.add(index)
            rich = rows[index]
            merged[index] = {**beacon, **{key: value for key, value in rich.items() if value is not None},
                             "stage": rich.get("stage") or rich.get("status") or "running"}
        elif not any(_same_call(beacon, row, heuristic=True) for row in recent_finished):
            merged.append(beacon)

    active_calls = []
    for row in merged:
        started = epoch(row.get("started_at") or row.get("timestamp") or row.get("ts"))
        age = int((now - started) * 1000) if started is not None else 0
        active_calls.append({
            "call_id": str(row.get("call_id") or ""), "pool": row.get("pool") or "other",
            "tool": str(row.get("tool") or ""), "model": str(row.get("model") or row.get("target_model") or ""),
            "effort": row.get("effort") or row.get("reasoning_effort") or row.get("target_effort") or "",
            "stage": row.get("stage") or row.get("status") or "running",
            "progress_note": row.get("progress_note") or "",
            "elapsed_ms": max(age, _integer(row.get("elapsed_ms"))),
            "steps": row["steps"] if isinstance(row.get("steps"), list) else [],
            "reasoning_stream": row.get("reasoning_stream") or "", "output_stream": row.get("output_stream") or "",
            "command_stream": row.get("command_stream") or "", "live_tokens": row.get("live_tokens"),
            "prompt_preview": _preview(row.get("prompt_preview"), 240, secrets),
        })
    active_calls.sort(key=lambda row: row["elapsed_ms"], reverse=True)
    states = read_json(REVIEW_PATH)
    cid = conversation_id or max(states, key=lambda key: epoch(mapping(states[key]).get("updated_at")) or 0, default="")
    state = mapping(states.get(cid))
    review_gate = {
        "conversation_id": cid, "needs_review": bool(state.get("needs_review")),
        "last_verdict": state.get("last_verdict") or "", "last_author": state.get("last_author") or "",
        "last_code_change_ts": state.get("last_code_change_ts"),
        "review_rounds": _integer(state.get("review_rounds")),
        "stop_blocks_this_turn": _integer(state.get("stop_blocks_this_turn")),
    }
    return {"active": bool(active_calls), "active_calls": active_calls, "review_gate": review_gate}


def collect_traffic_snapshot(
    range_key: str = "7d", conversation_id: str | None = None, max_trace_steps: int = 120,
) -> dict[str, Any]:
    """Return local usage, unified history, and live execution/review state."""
    if range_key not in {"today", "7d", "all"}:
        range_key = "7d"
    local_now = datetime.now().astimezone()
    now = local_now.timestamp()
    cutoff = local_now - timedelta(days=7)
    secrets = configured_secrets()

    def matching_time(timestamp: Any) -> datetime | None:
        stamp = epoch(timestamp)
        if stamp is None:
            return None
        try:
            local = datetime.fromtimestamp(stamp).astimezone()
        except (ValueError, OverflowError, OSError):
            return None
        if range_key == "today" and local.date() != local_now.date():
            return None
        return None if range_key == "7d" and local < cutoff else local

    model_totals: dict[tuple[str, str], dict[str, Any]] = {}
    by_pool = {pool: dict.fromkeys(_POOL_FIELDS, 0) for pool in _POOLS}
    cap = max(0, max_trace_steps)
    sequence = 0
    trace: list[tuple[float, int, dict[str, Any]]] = []
    work: list[tuple[float, int, dict[str, Any]]] = []

    def keep(ordered: list, local: datetime, row: dict[str, Any]) -> None:
        nonlocal sequence
        if cap:
            sequence += 1
            item = (local.timestamp(), sequence, row)
            if len(ordered) < cap:
                heapq.heappush(ordered, item)
            else:
                heapq.heappushpop(ordered, item)

    def add_step(row: dict[str, Any], local: datetime) -> None:
        pool, model = row["pool"], row["model"]
        totals = model_totals.setdefault((pool, model), {
            "model": model, "pool": pool, "source": row["source"], **dict.fromkeys(_POOL_FIELDS, 0),
        })
        for counts in (totals, by_pool[pool]):
            counts["steps"] += 1
            counts["billable_tokens"] += row["input_tokens"] + row["cache_creation_tokens"] + row["output_tokens"]
            for field in (*_TOKEN_FIELDS, "cost_usd"):
                counts[field] += row[field]
        keep(work, local, row)

    gemini_home = Path.home() / ".gemini"
    transcripts = _recent_transcripts(gemini_home / "antigravity/brain")
    selected_id = conversation_id if any(cid == conversation_id for _, _, cid in transcripts) else transcripts[0][2] if transcripts else ""
    conversations = []
    for modified, path, cid in transcripts:
        steps = 0
        models: set[str] = set()
        prompt = ""
        for obj in read_records(path):
            ts = obj.get("created_at") or obj.get("timestamp") or obj.get("ts")
            local = matching_time(ts)
            if local is None:
                continue
            steps += 1
            if obj.get("type") == "USER_INPUT":
                prompt = _preview(obj.get("content"), 240, secrets)
            model = obj.get("model")
            if obj.get("type") != "PLANNER_RESPONSE" or not isinstance(model, str) or not model:
                continue
            models.add(model)
            tools = [str(call["name"]) for call in obj.get("tool_calls") or [] if isinstance(call, dict) and call.get("name")] if isinstance(obj.get("tool_calls"), list) else []
            row = _work(obj, "agy", _classify_pool(model), ts, local, secrets)
            row["tool"] = row["tool"] or ", ".join(tools)
            row["prompt_preview"] = row["prompt_preview"] or prompt
            add_step(row, local)
            if cid == selected_id:
                keep(trace, local, {
                    **row, "step_index": obj.get("step_index"), "has_thinking": bool(obj.get("thinking")),
                    "thinking_preview": _preview(obj.get("thinking"), 140, secrets), "tools": tools,
                })
        if steps and len(conversations) < 15:
            conversations.append({"id": cid, "updated_at": datetime.fromtimestamp(modified).astimezone().isoformat(),
                                  "steps": steps, "models": sorted(models)})

    mcp_counts = {"codex": 0, "claude_mcp": 0}
    recent_finished = []
    for server, pool in (("codex", "codex"), ("claude", "claude_mcp")):
        for obj in read_records(telemetry_path(server)):
            ts = obj.get("timestamp") or obj.get("ts")
            stamp = epoch(ts)
            if stamp is not None and now - stamp <= 1200 and str(obj.get("status") or "").lower() in TERMINAL:
                recent_finished.append({**obj, "pool": pool})
            local = matching_time(ts)
            if local is None:
                continue
            row = _work(obj, pool, pool, ts, local, secrets)
            add_step(row, local)
            mcp_counts[pool] += 1
            keep(trace, local, {**row, "reasoning_effort": obj.get("reasoning_effort") or obj.get("effort") or "",
                                "thread_id": obj.get("thread_id") or obj.get("session_id") or ""})

    audit = []
    for obj in read_records(TRACE_PATH, tail=max(100, cap)):
        ts = obj.get("ts") or obj.get("timestamp")
        local = matching_time(ts)
        if local is not None:
            audit.append((local, obj))
            tool = str(obj.get("tool") or "")
            pool = obj.get("pool") or ("codex" if tool.startswith("codex_") else "claude_mcp" if tool.startswith("claude_")
                                       else _classify_pool(str(obj.get("agy_model") or "")))
            keep(work, local, _work(obj, "hook", pool if pool in _POOLS else "other", ts, local, secrets))
    hook_events = [obj for _, obj in sorted(reversed(audit), key=lambda event: event[0], reverse=True)[:50]]
    by_model = sorted(model_totals.values(), key=lambda row: row["total_tokens"], reverse=True)
    for row in (*by_model, *by_pool.values()):
        row["cost_usd"] = round(row["cost_usd"], 8)
    result = {
        "range_key": range_key, "conversations": conversations, "selected_conversation_id": selected_id,
        "by_model": by_model, "by_pool": by_pool,
        "summary": {
            **{field: sum(pool[field] for pool in by_pool.values()) for field in ("total_tokens", "billable_tokens", "output_tokens")},
            "total_steps": sum(pool["steps"] for pool in by_pool.values()),
            "cost_usd": round(sum(pool["cost_usd"] for pool in by_pool.values()), 8),
            "codex_calls": mcp_counts["codex"], "claude_mcp_calls": mcp_counts["claude_mcp"],
            "hook_events_count": len(hook_events),
        },
        "trace": [row for _, _, row in sorted(trace, reverse=True)], "hook_events": hook_events,
        "work_records": [row for _, _, row in sorted(work, reverse=True)],
        "live_activity": _live_activity(gemini_home / "config", now, conversation_id, recent_finished, secrets),
    }
    return redact_payload(result, secrets=secrets)
