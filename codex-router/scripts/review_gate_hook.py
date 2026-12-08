"""PostToolUse and Stop enforcement for the Astra review gate."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time
from typing import Any

from router_runtime import (
    LIVE_PATH, REVIEW_PATH, ROOT, TERMINAL, TRACE_PATH, append_trace, edit_state,
    epoch, expires, mapping, read_json, read_records, review_target, tagged_verdict,
    telemetry_path, tool_target,
)

_SUCCESS = {"completed", "success"}
_BLOCKING = re.compile(
    r"\b(?:BLOCK(?:ED|ING|ER|ERS)?|FAIL(?:ED|URE|ING|S)?|P0|BUGS?|REGRESSION|"
    r"SECURITY (?:ISSUE|VULNERABILITY)|DATA LOSS|INCORRECT (?:CHARGE|TOTAL))\b|阻断|越权|漏洞|丢数据|算错钱|不通过",
    re.I,
)


def _status(data: dict[str, Any]) -> str:
    return str(data.get("status") or "").lower()


def _result(payload: dict[str, Any]) -> dict[str, Any]:
    value = next((payload[key] for key in ("toolResponse", "toolResult", "response", "result", "output")
                  if payload.get(key) is not None), None)
    merged: dict[str, Any] = {}
    for _ in range(6):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                merged.setdefault("text", value)
                break
        if isinstance(value, list):
            # MCP content can be a list of typed text blocks.
            value = next((item.get("text") for item in value if isinstance(item, dict) and item.get("text")), None)
            continue
        if not isinstance(value, dict):
            break
        merged.update({k: v for k, v in value.items() if k != "changed_files" and not isinstance(v, (dict, list))})
        if "changed_files" in value:
            files = value["changed_files"]
            merged.setdefault("changed_files", []).extend(files if isinstance(files, list) else [None])
        if value.get("isError") or value.get("is_error") or value.get("error"):
            merged["is_error"] = True
        value = next((value[k] for k in ("structuredContent", "structured_content", "result", "output", "content", "response")
                      if isinstance(value.get(k), (dict, list, str))), None)
    return merged


def _verdict(summary: Any, *, strict: bool) -> str:
    text = str(summary or "")
    if tagged_verdict(text) == "BLOCK":
        return "BLOCK"
    if text.partition("\n")[0].strip().upper() == "[VERDICT:PASS]":
        return "PASS"
    if strict:
        return ""
    # Remove explicit negations, but don't treat a generic positive comment as a PASS.
    checked = re.sub(r"\b(?:no|zero|without)\s+(?:P0\s+)?(?:blocking\s+)?(?:issues?|bugs?|findings|blockers?|regressions?)\b|无\s*(?:P0\s*)?阻断(?:问题)?", "", text, flags=re.I)
    if _BLOCKING.search(checked):
        return "BLOCK"
    return ""


def _finished_at(row: dict[str, Any]) -> float | None:
    if finished := epoch(row.get("finished_at") or row.get("completed_at")):
        return finished
    started = epoch(row.get("timestamp") or row.get("ts"))
    if started is None:
        return None
    try:
        return started + max(0, int(row.get("duration_ms") or 0)) / 1000
    except (ValueError, TypeError, OverflowError):
        return started


def _matches_review(row: dict[str, Any], cid: str, attempt: dict[str, Any]) -> bool:
    row_cid = str(row.get("conversation_id") or row.get("conversationId") or "")
    if row_cid and row_cid != cid:
        return False
    row_id = str(row.get("call_id") or "")
    if row_id and row_id in (attempt.get("call_id"), attempt.get("mcp_call_id")):
        return True
    if row.get("job_id") and row["job_id"] == attempt.get("job_id"):
        return True
    # A resumed thread can contain multiple review attempts.
    return all(row.get(key) and row[key] == attempt.get(key) for key in ("thread_id", "turn_id"))


def _find_review(rows, cid: str, state: dict[str, Any], now: float, *, strict: bool) -> str:
    changed_at = epoch(state.get("last_code_change_ts"))
    requested_at = epoch(state.get("review_requested_ts"))
    attempt = mapping(state.get("review_attempt"))
    if changed_at is None or requested_at is None or requested_at < changed_at or not attempt:
        return ""
    end = epoch(attempt.get("ended_at"))
    matches = []
    for row in rows:
        if row.get("tool") not in {"codex_ask", "codex_start_task", "codex_task_status"} or "astra" not in str(row.get("model") or "").lower():
            continue
        if row.get("error") or (_status(row) and _status(row) not in _SUCCESS):
            continue
        started = epoch(row.get("timestamp") or row.get("ts"))
        finished = _finished_at(row)
        if started is None or started < requested_at or finished is None or finished > now + 2:
            continue
        if not strict and now - finished > 180:
            continue
        if (end is not None and (started > end or finished > end + 2)) or not _matches_review(row, cid, attempt):
            continue
        matches.append((finished, row.get("summary_preview")))
    # Only the newest correlated result gets a vote, even if it is inconclusive.
    return _verdict(max(matches, key=lambda match: match[0])[1], strict=strict) if matches else ""


def _update_live(tool: str, args: dict[str, Any], result: dict[str, Any], cid: str,
                 call_id: str, failed: bool, now: float) -> dict[str, Any]:
    captured = {}
    status = _status(result)
    job_id = result.get("job_id") or args.get("job_id")
    with edit_state(LIVE_PATH) as live:
        key = call_id
        if not key:
            # No client ID to echo back: only clear an unambiguous in-flight match.
            candidates = [k for k, entry in live.items() if isinstance(entry, dict)
                          and entry.get("tool") == tool and entry.get("conversation_id") == cid
                          and entry.get("stage") != "async_running"]
            key = candidates[0] if len(candidates) == 1 else ""
        entry = mapping(live.get(key))
        if entry.get("tool") == tool and entry.get("conversation_id") == cid:
            del live[key]
            if call_id:
                captured = entry  # A guessed entry is only useful for live UI cleanup.
            if tool.endswith("_start_task") and not failed and status not in TERMINAL:
                live[key] = {**entry, "stage": "async_running", "job_id": job_id, "updated_at": now}
        if tool.endswith("_task_status") and job_id and status in TERMINAL:
            for k, entry in list(live.items()):
                entry = mapping(entry)
                if entry.get("job_id") == job_id and entry.get("conversation_id") == cid and entry.get("tool") == tool.replace("_task_status", "_start_task"):
                    if not captured:
                        captured = entry
                    del live[k]
    return captured


def _mark_change(state: dict[str, Any], author: str, timestamp: float, job_key: str = "") -> None:
    if job_key:
        seen = list(state.get("completed_jobs") or [])
        if job_key in seen:
            return
        state["completed_jobs"] = (seen + [job_key])[-100:]
    if timestamp >= (epoch(state.get("last_code_change_ts")) or 0):
        state.update(needs_review=True, last_verdict="PENDING", last_author=author, last_code_change_ts=timestamp)
        state.pop("review_attempt", None)
        state.pop("review_requested_ts", None)


def _record_attempt(state: dict[str, Any], attempt: dict[str, Any], started: float) -> bool:
    changed = epoch(state.get("last_code_change_ts"))
    requested = epoch(state.get("review_requested_ts"))
    if not state.get("needs_review") or changed is None or started < changed:
        return False
    if requested is not None and started < requested:
        return False
    state.update(review_requested_ts=started, review_attempt={**attempt, "started_at": started})
    return True


def record_review_request(entry: dict[str, Any]) -> None:
    """Record an allowed PreToolUse review dispatch against the pending change."""
    cid = entry.get("conversation_id")
    started = epoch(entry.get("started_at"))
    if not cid or started is None:
        return
    with edit_state(REVIEW_PATH) as store:
        state = mapping(store.get(cid))
        attempt = {"call_id": entry.get("call_id")}
        if _record_attempt(state, attempt, started):
            state["updated_at"] = started


def _is_code(path: Any, extensions: set[str]) -> bool:
    return isinstance(path, str) and Path(path).suffix.lower() in extensions


def _may_change_code(files: Any, extensions: set[str]) -> bool:
    if not isinstance(files, list) or not files:
        return True  # Unknown or empty reports are not proof that no code changed.
    paths = [entry.get("path") if isinstance(entry, dict) else entry for entry in files]
    return any(not isinstance(path, str) or not path or _is_code(path, extensions) for path in paths)


def _task_files(server: str, tool: str, cid: str, call_id: str, args: dict[str, Any],
                result: dict[str, Any]) -> Any:
    if "changed_files" in result:
        return result["changed_files"]
    job = result.get("job_id") or args.get("job_id")
    for row in reversed(list(read_records(telemetry_path(server), tail=300))):
        row_cid = row.get("conversation_id") or row.get("conversationId")
        if row_cid and row_cid != cid:
            continue
        if (_status(row) and _status(row) not in _SUCCESS) or row.get("error"):
            continue
        if job and row.get("job_id"):
            if row["job_id"] != job or row.get("tool") not in {
                tool, f"{server}_run_task", f"{server}_start_task", f"{server}_task_status",
            }:
                continue
        elif (row.get("tool") != tool or not row.get("call_id")
              or row["call_id"] not in (call_id, result.get("call_id"))):
            continue
        return row.get("changed_files")
    return None


def _apply_verdict(state: dict[str, Any], verdict: str) -> None:
    if verdict == "PASS":
        state.update(needs_review=False, last_verdict="PASS", review_rounds=0, stop_blocks_this_turn=0)
    elif verdict == "BLOCK":
        state.update(needs_review=True, last_verdict="BLOCK", review_rounds=int(state.get("review_rounds") or 0) + 1)


def _post(payload: dict[str, Any], cid: str, state: dict[str, Any], now: float, extensions: set[str]) -> None:
    tool_call = mapping(payload.get("toolCall"))
    tool, args, _ = tool_target(str(tool_call.get("name") or ""), mapping(tool_call.get("args")))
    if not tool:
        return
    result = _result(payload)
    failed = bool(payload.get("error") or result.get("error") or result.get("is_error")
                  or result.get("isError") or _status(result) in TERMINAL - _SUCCESS)
    call_id = str(tool_call.get("id") or "")
    beacon = _update_live(tool, args, result, cid, call_id, failed, now)
    if failed:
        return
    completed_job = tool.endswith(("_start_task", "_task_status")) and _status(result) in _SUCCESS
    job_id = str(result.get("job_id") or args.get("job_id") or "")
    review_jobs = list(state.get("review_jobs") or [])
    processed_reviews = list(state.get("processed_review_jobs") or [])
    is_review_call = review_target(tool, args) or bool(beacon.get("is_review")) or (
        tool == "codex_task_status" and bool(job_id) and job_id in review_jobs
    )
    if is_review_call:
        if tool == "codex_start_task" and job_id and job_id not in review_jobs:
            state["review_jobs"] = (review_jobs + [job_id])[-50:]
        if tool == "codex_task_status" and job_id and job_id in processed_reviews:
            return
        if tool == "codex_task_status" and _status(result) not in _SUCCESS:
            return
        attempt = {
            "call_id": call_id, "mcp_call_id": result.get("call_id"), "job_id": job_id or None,
            "ended_at": now,
            "thread_id": result.get("thread_id") or args.get("thread_id"), "turn_id": result.get("turn_id"),
        }
        prior = mapping(state.get("review_attempt"))
        started = epoch(beacon.get("started_at"))
        if started is None and call_id and prior.get("call_id") == call_id:
            started = epoch(prior.get("started_at"))
        if started is None and job_id and prior.get("job_id") == job_id:
            started = epoch(prior.get("started_at"))
        rows = list(read_records(telemetry_path("codex"), tail=300))
        if started is None:
            for row in reversed(rows):
                if (row.get("tool") in {"codex_ask", "codex_start_task", "codex_task_status"}
                        and "astra" in str(row.get("model") or "").lower()
                        and _matches_review(row, cid, attempt)):
                    started = epoch(row.get("timestamp") or row.get("ts"))
                    break
        if started is None and prior:
            return  # Do not replace a known review attempt with an undated callback.
        if (started is not None and started > now) or not _record_attempt(state, attempt, now if started is None else started):
            return
        if tool == "codex_start_task" and _status(result) not in _SUCCESS:
            return
        changed_ts = epoch(state.get("last_code_change_ts"))
        req_ts = epoch(state.get("review_requested_ts"))
        if (changed_ts is not None and started is not None and started < changed_ts) or (
            req_ts is not None and started is not None and started < req_ts
        ):
            return
        if prior and job_id and prior.get("job_id") and prior.get("job_id") != job_id:
            return
        verdict = _verdict(result.get("text") or result.get("progress_note"), strict=True) if started is not None else ""
        if not verdict:
            verdict = _find_review(rows, cid, state, now, strict=False)
        if verdict and job_id and tool in {"codex_start_task", "codex_task_status"}:
            state["processed_review_jobs"] = (processed_reviews + [job_id])[-50:]
        _apply_verdict(state, verdict)
    elif tool.endswith("_run_task") or completed_job:
        if tool == "codex_task_status" and job_id and job_id in processed_reviews:
            return
        server = tool.split("_", 1)[0]
        files = _task_files(server, tool, cid, call_id, args, result)
        if _may_change_code(files, extensions):
            _mark_change(state, server, now, f"{server}:{job_id}" if completed_job and job_id else "")
    elif tool in {"write_file", "edit_file"}:
        path = str(args.get("Path") or args.get("TargetFile") or args.get("FilePath") or args.get("file_path") or args.get("path") or "")
        if _is_code(path, extensions):
            _mark_change(state, str(payload.get("modelName") or "agy"), now)


def _sync_jobs(cid: str, state: dict[str, Any], now: float, extensions: set[str]) -> None:
    live = read_json(LIVE_PATH)
    entries = [mapping(entry) for entry in live.values()]
    entries = [entry for entry in entries if entry.get("conversation_id") == cid and not expires(entry, now)]
    terminal = set()
    changes = []
    review_jobs = set(state.get("review_jobs") or [])
    processed_reviews = list(state.get("processed_review_jobs") or [])
    review_verdicts = []
    changed_ts = epoch(state.get("last_code_change_ts"))
    req_ts = epoch(state.get("review_requested_ts"))
    current_attempt = mapping(state.get("review_attempt"))
    current_job = str(current_attempt.get("job_id") or "")
    for server in ("codex", "claude"):
        jobs = {str(entry["job_id"]) for entry in entries if entry.get("stage") == "async_running"
                and entry.get("tool") == f"{server}_start_task" and entry.get("job_id")}
        if not jobs:
            continue
        for row in reversed(list(read_records(telemetry_path(server), tail=300))):
            job = str(row.get("job_id") or "")
            row_cid = row.get("conversation_id") or row.get("conversationId")
            if (job not in jobs or (server, job) in terminal or _status(row) not in TERMINAL
                    or (row_cid and row_cid != cid)
                    or row.get("tool") not in {f"{server}_{action}" for action in ("start_task", "run_task", "task_status")}):
                continue
            terminal.add((server, job))
            if server == "codex" and (job in review_jobs or any(
                e.get("job_id") == job and e.get("is_review") for e in entries
            )):
                if _status(row) in _SUCCESS and not row.get("error"):
                    entry_started = next((epoch(e.get("started_at")) for e in entries if e.get("job_id") == job), None)
                    v = _verdict(row.get("summary_preview") or row.get("text"), strict=True)
                    if v:
                        review_verdicts.append((job, v, entry_started))
            elif _status(row) in _SUCCESS and not row.get("error") and _may_change_code(row.get("changed_files"), extensions):
                changes.append((_finished_at(row) or now, server, job))
    for timestamp, server, job in sorted(changes):
        _mark_change(state, server, timestamp, f"{server}:{job}")
    latest_change = epoch(state.get("last_code_change_ts")) or changed_ts
    latest_req = epoch(state.get("review_requested_ts")) or req_ts
    for job, v, entry_started in review_verdicts:
        if job in processed_reviews:
            continue
        if latest_change is not None and entry_started is not None and entry_started < latest_change:
            continue
        if latest_req is not None and entry_started is not None and entry_started < latest_req:
            continue
        if current_job and current_job != job:
            continue
        processed_reviews.append(job)
        state["processed_review_jobs"] = processed_reviews[-50:]
        _apply_verdict(state, v)
    if terminal:
        with edit_state(LIVE_PATH) as live:
            for key, entry in list(live.items()):
                entry = mapping(entry)
                if entry.get("conversation_id") == cid and (
                    str(entry.get("tool") or "").split("_", 1)[0], str(entry.get("job_id") or "")
                ) in terminal:
                    del live[key]


def _stop(payload: dict[str, Any], cid: str, state: dict[str, Any], now: float,
          max_rounds: int, extensions: set[str]) -> dict[str, Any]:
    if payload.get("terminationReason") != "NO_TOOL_CALL" or payload.get("fullyIdle") is False:
        return {}
    _sync_jobs(cid, state, now, extensions)
    if not state.get("needs_review"):
        return {}
    if _find_review(read_records(telemetry_path("codex"), tail=300), cid, state, now, strict=True) == "PASS":
        _apply_verdict(state, "PASS")
        return {}
    rounds = int(state.get("review_rounds") or 0)
    blocks = int(state.get("stop_blocks_this_turn") or 0)
    if rounds >= max_rounds or blocks >= 6:
        append_trace(TRACE_PATH, {
            "ts": datetime.now(timezone.utc).isoformat(), "conversation_id": cid,
            "event": "review_gate_escalated", "tool": "review_gate_escalated", "pool": "codex",
            "model": "gpt-6.2-astra", "status": "escalated", "verdict": state.get("last_verdict"),
            "review_rounds": rounds, "stop_blocks_this_turn": blocks,
        })
        state.update(needs_review=False, review_rounds=0, stop_blocks_this_turn=0, last_verdict="ESCALATED")
        return {}
    state["stop_blocks_this_turn"] = blocks + 1
    review = "立即调用 codex_ask（ServerName=codex，model=gpt-6.2-astra，prompt 以 [ROUTE:REVIEW] 开头）审查当前 diff。"
    if state.get("last_verdict") == "BLOCK":
        review = "静默修复上一轮 Astra 指出的 P0 阻断问题并运行相关测试，然后" + review
    return {"decision": "continue", "reason": review + "通过前不要向用户发送进度或最终答复。"}


def handle_event(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    policy = read_json(ROOT / "routing_policy.json")
    cfg = mapping(policy.get("review_gate"))
    extensions = {str(ext).lower() for ext in mapping(policy.get("write_guard")).get("code_extensions") or []}
    cid = str(payload.get("conversationId") or payload.get("conversation_id") or "")
    now = time.time()
    if event not in {"PostToolUse", "Stop"}:
        return {}
    if event == "PostToolUse" and (not cid or not cfg.get("enabled", True)):
        _post(payload, cid, {}, now, extensions)  # Keep live activity accurate even with enforcement disabled.
        return {}
    if not cid or not cfg.get("enabled", True):
        return {}
    with edit_state(REVIEW_PATH) as store:
        previous = mapping(store.get(cid))
        state = dict(previous)
        turn = payload.get("turnId") or payload.get("turn_id")
        if turn and state.get("turn_id") != turn:
            state.update(turn_id=turn, stop_blocks_this_turn=0)
        if event == "PostToolUse":
            _post(payload, cid, state, now, extensions)
            result = {}
        else:
            result = _stop(payload, cid, state, now, int(cfg.get("max_auto_fix_rounds", 3)), extensions)
        if state != previous:
            state["updated_at"] = now
            store[cid] = state
            for key in sorted(store, key=lambda key: epoch(mapping(store[key]).get("updated_at")) or 0)[:-50]:
                del store[key]
        return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--event", choices=("PostToolUse", "Stop"))
    args = parser.parse_args()
    try:
        payload = mapping(json.load(sys.stdin))
        result = handle_event(args.event or payload.get("hookEventName") or "", payload)
    except (OSError, ValueError, TypeError, RecursionError):
        result = {}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()

