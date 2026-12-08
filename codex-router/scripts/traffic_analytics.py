"""Collect a read-only traffic snapshot from local router and model logs."""

from datetime import datetime, timedelta
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from codex_discovery import configured_secrets, redact_payload, redact_secrets
from router_runtime import (
    LIVE_PATH, REVIEW_PATH, TERMINAL, TRACE_PATH, epoch, expires, mapping,
    read_json, read_records, tagged_verdict, telemetry_path,
)

_POOLS = ("agy_gemini", "agy_claude", "codex", "claude_mcp", "other")
_TOKEN_FIELDS = ("input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens", "total_tokens")
_POOL_FIELDS = (*_TOKEN_FIELDS, "billable_tokens", "steps", "cost_usd", "estimated_cost_usd")
# Equivalent USD per 1M tokens for Codex models when upstream does not emit actual cost_usd.
_CODEX_RATES_PER_M = {
    "gpt-6.2-sol": (1.50, 0.15, 6.00),
    "gpt-6.2-astra": (2.50, 0.25, 10.00),
    "gpt-6.1-sol": (1.00, 0.10, 4.00),
}


_STREAM_FIELDS = ("reasoning_stream", "output_stream", "command_stream")
_POOL_LABELS = {
    "agy_gemini": "AGY Gemini 池",
    "agy_claude": "AGY Claude 池",
    "codex": "Codex MCP",
    "claude_mcp": "Claude MCP",
    "other": "其他",
}
_ROUTE_PREFIX_RE = re.compile(r"\[(?:ROUTE:[^\]]+|REVIEW_CONTRACT)\]\s*", re.I)
_XML_TAG_RE = re.compile(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|SYSTEM_MESSAGE)[^>]*>", re.I)


def _strip_noise(value: Any) -> str:
    txt = str(value or "")
    txt = _XML_TAG_RE.sub(" ", txt)
    txt = _ROUTE_PREFIX_RE.sub("", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _short_brief(prompt: Any, summary: Any = "", limit: int = 45) -> str:
    txt = _strip_noise(prompt) or _strip_noise(summary)
    if not txt:
        return "（无摘要）"
    return txt if len(txt) <= limit else txt[: limit - 1] + "…"


def _project_name(cwd: Any) -> str:
    raw = str(cwd or "").strip().rstrip("\\/")
    if not raw:
        return "Global"
    name = Path(raw).name.strip()
    return name or "Global"


def _classify_task_short(pool: str, model: str, tool: str, prompt: Any, verdict: str = "") -> str:
    p = str(prompt or "").lower()
    t = str(tool or "").lower()
    m = str(model or "").lower()
    if verdict in ("PASS", "BLOCK") or "astra" in m or "[route:review]" in p or "[route:audit]" in p or "[route:deep]" in p:
        if any(k in p for k in ("裁决", "双盲", "proposal")):
            return "终审裁决"
        return "代码审查"
    if pool == "claude_mcp":
        if any(k in p for k in ("双盲", "方案 b", "提案", "定稿")):
            return "提案比较"
        if any(k in p for k in ("前端", "ui", "视觉", "样式", "canvas", "文案")):
            return "前端/文案"
        return "主控规划" if "opus" in m else "编码实现"
    if pool == "codex":
        if any(k in p for k in ("测试", "pytest", "unittest", "vitest", "回归")):
            return "测试验证"
        if any(k in p for k in ("修复", "fix", "bug", "debug", "排查")):
            return "调试修复"
        return "编码实现"
    if pool == "agy_gemini":
        if any(k in t for k in ("search_web", "read_file", "run_command")) and "codex" not in t and "claude" not in t:
            return "信息检索"
        if any(k in t for k in ("codex_", "claude_")):
            return "路由指派"
        return "主控规划"
    return "其他"


def collect_live_delta(cursors: dict[str, Any] | None = None, *, max_chunk: int = 16000) -> dict[str, Any]:
    """Hot-path incremental live stream reader (redacts full text, opaque hash anchor cursor)."""
    secrets = configured_secrets()
    now = datetime.now().astimezone().timestamp()
    cur = mapping(cursors)
    config = Path.home() / ".gemini" / "config"
    live_info = _live_activity(config, now, None, [], secrets)
    calls_delta: list[dict[str, Any]] = []
    remaining_bytes = 350_000
    for call in live_info["active_calls"]:
        cid = call["call_id"] or f"{call['pool']}-{call['tool']}"
        streams_delta: dict[str, Any] = {}
        for field in _STREAM_FIELDS:
            full = redact_secrets(str(call.get(field) or ""), secrets=secrets)
            key = f"{cid}:{field}"
            raw_cursor = cur.get(key)
            prev_len = 0
            prev_hash = ""
            prev_win = 0
            if isinstance(raw_cursor, dict):
                try:
                    prev_len = max(0, int(raw_cursor.get("len") or 0))
                    prev_win = max(0, int(raw_cursor.get("win") or 0))
                except (TypeError, ValueError):
                    prev_len, prev_win = 0, 0
                prev_hash = str(raw_cursor.get("h") or "")
            else:
                try:
                    prev_len = max(0, int(raw_cursor or 0))
                except (TypeError, ValueError):
                    prev_len = 0

            total_len = len(full)
            reset = False
            if total_len < prev_len:
                start = 0
                reset = True
            elif not prev_hash or prev_win <= 0:
                start = prev_len
            else:
                seg = full[max(0, prev_len - prev_win) : prev_len]
                if len(seg) == prev_win and hashlib.sha256(seg.encode("utf-8")).hexdigest()[:16] == prev_hash:
                    start = prev_len
                else:
                    # Search rolling window for matching hash anchor without exposing raw text in cursor.
                    matched_end = -1
                    for pos in range(total_len, prev_win - 1, -1):
                        cand = full[pos - prev_win : pos]
                        if hashlib.sha256(cand.encode("utf-8")).hexdigest()[:16] == prev_hash:
                            matched_end = pos
                            break
                    if matched_end >= 0:
                        start = matched_end
                    else:
                        start = 0
                        reset = True

            chunk = full[start : start + max_chunk]
            if remaining_bytes <= 0:
                chunk = ""
            else:
                ser_len = len(json.dumps(chunk, ensure_ascii=False).encode("utf-8"))
                if ser_len > remaining_bytes:
                    lo, hi = 0, len(chunk)
                    while lo < hi:
                        mid = (lo + hi + 1) // 2
                        if len(json.dumps(chunk[:mid], ensure_ascii=False).encode("utf-8")) <= remaining_bytes:
                            lo = mid
                        else:
                            hi = mid - 1
                    chunk = chunk[:lo]
                    ser_len = len(json.dumps(chunk, ensure_ascii=False).encode("utf-8"))
                remaining_bytes = max(0, remaining_bytes - ser_len)
            end_pos = start + len(chunk)
            win = min(64, end_pos)
            tail_hash = hashlib.sha256(full[end_pos - win : end_pos].encode("utf-8")).hexdigest()[:16] if win > 0 else ""
            streams_delta[field] = {
                "delta": chunk,
                "reset": reset,
                "cursor": {"len": end_pos, "win": win, "h": tail_hash},
                "has_more": end_pos < total_len,
            }
        calls_delta.append({
            "call_id": cid,
            "pool": call["pool"],
            "tool": call["tool"],
            "model": call["model"],
            "effort": call["effort"],
            "stage": call["stage"],
            "progress_note": call["progress_note"],
            "elapsed_ms": call["elapsed_ms"],
            "steps": call["steps"],
            "live_tokens": call["live_tokens"],
            "prompt_preview": call["prompt_preview"],
            "streams": streams_delta,
        })
    return {
        "active": live_info["active"],
        "active_calls": calls_delta,
        "review_gate": live_info["review_gate"],
        "server_ts": now,
    }


def _estimate_codex_cost(model: str, input_tokens: int, cache_read: int, output_tokens: int) -> float:
    low = model.lower().removeprefix("openai/")
    rates = next((v for k, v in _CODEX_RATES_PER_M.items() if k in low), (1.50, 0.15, 6.00))
    return (input_tokens * rates[0] + cache_read * rates[1] + output_tokens * rates[2]) / 1_000_000.0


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
    model_name = str(obj.get("model") or obj.get("target_model") or obj.get("agy_model") or "unknown")
    raw_cost = obj.get("cost_usd") if obj.get("cost_usd") is not None else usage.get("cost_usd")
    cost_usd = _cost(raw_cost)
    estimated_cost_usd = cost_usd
    cost_source = "actual" if raw_cost is not None and cost_usd > 0 else "unknown"
    if pool == "codex" and cost_usd == 0.0 and (input_tokens or cache_read or output):
        estimated_cost_usd = _estimate_codex_cost(model_name, input_tokens, cache_read, output)
        cost_source = "estimated"
    return {
        "ts": ts if isinstance(ts, str) else local.isoformat(),
        "ts_local": local.isoformat(), "pool": pool, "source": source,
        "model": model_name,
        "tool": str(obj.get("tool") or obj.get("event") or ""),
        "cwd": str(obj.get("cwd") or ""),
        "conversation_id": str(obj.get("conversation_id") or obj.get("conversationId") or ""),
        "prompt_preview": _preview(obj.get("prompt_preview"), 240, secrets),
        "summary": _preview(summary, 600, secrets),
        "duration_ms": _integer(obj.get("duration_ms")),
        "input_tokens": input_tokens, "cache_read_tokens": cache_read, "cache_creation_tokens": cache_create,
        **claude_cache,
        "output_tokens": output, "total_tokens": _integer(usage.get("total_tokens")) or input_tokens + cache_read + cache_create + output,
        "cost_usd": cost_usd, "estimated_cost_usd": estimated_cost_usd, "cost_source": cost_source,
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


def _recent_agy_live_call(brain: Path, now: float, secrets: set[str]) -> dict[str, Any] | None:
    if (os.environ.get("CODEX_ACTIVE_FILE") or os.environ.get("CLAUDE_ACTIVE_FILE")) and not os.environ.get("AGY_BRAIN_DIR"):
        return None
    override = os.environ.get("AGY_BRAIN_DIR", "").strip()
    target_brain = Path(override).expanduser() if override else brain
    transcripts = _recent_transcripts(target_brain)
    if not transcripts:
        return None
    modified, path, cid = transcripts[0]
    if now - modified > 12:
        return None
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 16384))
            tail_text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    last_model = ""
    last_prompt = ""
    last_ts = modified
    for line in tail_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") == "USER_INPUT" and obj.get("content"):
            last_prompt = _preview(obj.get("content"), 180, secrets)
        elif obj.get("type") == "PLANNER_RESPONSE" and isinstance(obj.get("model"), str) and obj.get("model"):
            last_model = str(obj["model"])
            st = epoch(obj.get("created_at") or obj.get("timestamp") or obj.get("ts"))
            if st is not None:
                last_ts = st
    if not last_model:
        return None
    pool = _classify_pool(last_model)
    if pool not in ("agy_gemini", "agy_claude"):
        return None
    return {
        "call_id": f"agy-live:{cid}",
        "pool": pool,
        "tool": "planner",
        "model": last_model,
        "effort": "",
        "stage": "running",
        "progress_note": "主控编排与执行中…",
        "elapsed_ms": max(0, int((now - last_ts) * 1000)),
        "steps": [],
        "reasoning_stream": "",
        "output_stream": "",
        "command_stream": "",
        "live_tokens": None,
        "prompt_preview": last_prompt,
    }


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
    if not active_calls:
        agy_live = _recent_agy_live_call(Path.home() / ".gemini" / "antigravity" / "brain", now, secrets)
        if agy_live is not None:
            active_calls.append(agy_live)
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
            for field in (*_TOKEN_FIELDS, "cost_usd", "estimated_cost_usd"):
                counts[field] += row[field]
        keep(work, local, row)

    gemini_home = Path.home() / ".gemini"
    transcripts = _recent_transcripts(gemini_home / "antigravity/brain")
    selected_id = conversation_id if any(cid == conversation_id for _, _, cid in transcripts) else transcripts[0][2] if transcripts else ""
    conversations = []
    conv_titles: dict[str, str] = {}
    conv_turns: dict[str, list[dict[str, Any]]] = {}
    for modified, path, cid in transcripts:
        steps = 0
        models: set[str] = set()
        prompt = ""
        title = ""
        turns_for_conv: list[dict[str, Any]] = []
        current_turn: dict[str, Any] | None = None
        for obj in read_records(path):
            ts = obj.get("created_at") or obj.get("timestamp") or obj.get("ts")
            local = matching_time(ts)
            if local is None:
                continue
            steps += 1
            if obj.get("type") == "USER_INPUT":
                prompt = _preview(obj.get("content"), 240, secrets)
                clean_title = _strip_noise(prompt)
                if not title and clean_title:
                    title = clean_title if len(clean_title) <= 22 else clean_title[:21] + "…"
                current_turn = {
                    "ts": local.timestamp(),
                    "ts_local": local.isoformat(),
                    "conversation_id": cid,
                    "user_prompt": prompt,
                    "agy_calls": [],
                    "mcp_calls": [],
                }
                turns_for_conv.append(current_turn)
                continue
            model = obj.get("model")
            if obj.get("type") != "PLANNER_RESPONSE" or not isinstance(model, str) or not model:
                continue
            models.add(model)
            tools = [str(call["name"]) for call in obj.get("tool_calls") or [] if isinstance(call, dict) and call.get("name")] if isinstance(obj.get("tool_calls"), list) else []
            row = _work(obj, "agy", _classify_pool(model), ts, local, secrets)
            row["tool"] = row["tool"] or ", ".join(tools)
            row["prompt_preview"] = row["prompt_preview"] or prompt
            row["conversation_id"] = cid
            add_step(row, local)
            if current_turn is not None:
                current_turn["agy_calls"].append(row)
            if cid == selected_id:
                keep(trace, local, {
                    **row, "step_index": obj.get("step_index"), "has_thinking": bool(obj.get("thinking")),
                    "thinking_preview": _preview(obj.get("thinking"), 140, secrets), "tools": tools,
                })
        if title:
            conv_titles[cid] = title
        if turns_for_conv:
            conv_turns[cid] = turns_for_conv
        if steps and len(conversations) < 15:
            conversations.append({"id": cid, "updated_at": datetime.fromtimestamp(modified).astimezone().isoformat(),
                                  "steps": steps, "models": sorted(models), "title": title or "未命名会话"})

    mcp_counts = {"codex": 0, "claude_mcp": 0}
    recent_finished = []
    unlinked_mcp: list[dict[str, Any]] = []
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
            row_cid = row["conversation_id"]
            if row_cid and row_cid in conv_turns:
                matched_turn = None
                call_ts = local.timestamp()
                for t in conv_turns[row_cid]:
                    if t["ts"] <= call_ts + 2:
                        matched_turn = t
                if matched_turn is not None:
                    matched_turn["mcp_calls"].append(row)
                else:
                    unlinked_mcp.append(row)
            else:
                unlinked_mcp.append(row)

    turn_records: list[dict[str, Any]] = []
    for cid, turns in conv_turns.items():
        ctitle = conv_titles.get(cid, "未命名会话")
        for t in turns:
            all_calls = [*t["agy_calls"], *t["mcp_calls"]]
            if not all_calls:
                continue
            ordered_pools: list[str] = []
            ordered_models: list[str] = []
            cwds: list[str] = []
            verdict = ""
            for c in all_calls:
                if c["pool"] not in ordered_pools:
                    ordered_pools.append(c["pool"])
                if c["model"] and c["model"] not in ordered_models:
                    ordered_models.append(c["model"])
                if c.get("cwd"):
                    cwds.append(c["cwd"])
                if c.get("verdict") in ("PASS", "BLOCK"):
                    verdict = c["verdict"]
            focus_call = t["mcp_calls"][-1] if t["mcp_calls"] else t["agy_calls"][-1]
            turn_records.append({
                "ts_local": t["ts_local"],
                "project_name": _project_name(cwds[0] if cwds else ""),
                "conversation_id": cid,
                "conversation_title": ctitle,
                "pools": ordered_pools,
                "pool_display": " → ".join(_POOL_LABELS.get(p, p) for p in ordered_pools),
                "models": ordered_models,
                "primary_model": ordered_models[0] if ordered_models else "unknown",
                "extra_model_count": max(0, len(ordered_models) - 1),
                "task_short": _classify_task_short(
                    focus_call["pool"], focus_call["model"], focus_call["tool"], focus_call["prompt_preview"], verdict,
                ),
                "brief": _short_brief(t["user_prompt"], focus_call.get("summary")),
                "verdict": verdict,
                "unlinked": False,
                "total_tokens": sum(c["total_tokens"] for c in all_calls),
                "duration_ms": sum(c["duration_ms"] for c in all_calls),
                "cost_usd": round(sum(c["cost_usd"] for c in all_calls), 8),
                "estimated_cost_usd": round(sum(c.get("estimated_cost_usd", c["cost_usd"]) for c in all_calls), 8),
                "details": [
                    {
                        "ts_local": c["ts_local"], "pool": c["pool"], "model": c["model"],
                        "tool": c["tool"], "verdict": c["verdict"], "total_tokens": c["total_tokens"],
                        "duration_ms": c["duration_ms"], "cost_usd": c["cost_usd"],
                        "estimated_cost_usd": c.get("estimated_cost_usd", c["cost_usd"]),
                        "brief": _short_brief(c["prompt_preview"], c["summary"]),
                    }
                    for c in all_calls
                ],
            })
    for row in unlinked_mcp:
        cid = row.get("conversation_id") or ""
        turn_records.append({
            "ts_local": row["ts_local"],
            "project_name": _project_name(row.get("cwd")),
            "conversation_id": cid,
            "conversation_title": conv_titles.get(cid, "未关联会话"),
            "pools": [row["pool"]],
            "pool_display": _POOL_LABELS.get(row["pool"], row["pool"]),
            "models": [row["model"]],
            "primary_model": row["model"],
            "extra_model_count": 0,
            "task_short": _classify_task_short(row["pool"], row["model"], row["tool"], row["prompt_preview"], row["verdict"]),
            "brief": _short_brief(row["prompt_preview"], row["summary"]),
            "verdict": row["verdict"],
            "unlinked": True,
            "total_tokens": row["total_tokens"],
            "duration_ms": row["duration_ms"],
            "cost_usd": row["cost_usd"],
            "estimated_cost_usd": row.get("estimated_cost_usd", row["cost_usd"]),
            "details": [{
                "ts_local": row["ts_local"], "pool": row["pool"], "model": row["model"],
                "tool": row["tool"], "verdict": row["verdict"], "total_tokens": row["total_tokens"],
                "duration_ms": row["duration_ms"], "cost_usd": row["cost_usd"],
                "estimated_cost_usd": row.get("estimated_cost_usd", row["cost_usd"]),
                "brief": _short_brief(row["prompt_preview"], row["summary"]),
            }],
        })
    turn_records.sort(key=lambda r: r["ts_local"], reverse=True)
    if cap:
        turn_records = turn_records[:cap]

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
        row["estimated_cost_usd"] = round(row["estimated_cost_usd"], 8)
    result = {
        "range_key": range_key, "conversations": conversations, "selected_conversation_id": selected_id,
        "by_model": by_model, "by_pool": by_pool,
        "summary": {
            **{field: sum(pool[field] for pool in by_pool.values()) for field in ("total_tokens", "billable_tokens", "output_tokens")},
            "total_steps": sum(pool["steps"] for pool in by_pool.values()),
            "cost_usd": round(sum(pool["cost_usd"] for pool in by_pool.values()), 8),
            "estimated_cost_usd": round(sum(pool["estimated_cost_usd"] for pool in by_pool.values()), 8),
            "codex_calls": mcp_counts["codex"], "claude_mcp_calls": mcp_counts["claude_mcp"],
            "hook_events_count": len(hook_events),
        },
        "trace": [row for _, _, row in sorted(trace, reverse=True)], "hook_events": hook_events,
        "work_records": [row for _, _, row in sorted(work, reverse=True)],
        "turn_records": turn_records,
        "live_activity": _live_activity(gemini_home / "config", now, conversation_id, recent_finished, secrets),
    }
    return redact_payload(result, secrets=secrets)
