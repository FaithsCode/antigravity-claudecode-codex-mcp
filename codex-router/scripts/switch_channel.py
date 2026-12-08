"""Instant dual-channel switcher between Sub2API and Vercel AI Gateway.

Manages ~/.codex/config.toml and ~/.claude/settings.json using profiles
stored in ~/.codex/channel_profiles.json without ever printing or returning
raw credentials.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import tomllib
from typing import Any, Iterator
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit

_SCRIPT_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SCRIPT_DIR.parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from codex_discovery import (  # noqa: E402
    _build_auth_headers, _query_usage, _safe_url, redact_payload,
)
from router_runtime import mapping, read_json  # noqa: E402

PROFILES_PATH = Path.home() / ".codex" / "channel_profiles.json"
CODEX_CONFIG_PATH = Path.home() / ".codex" / "config.toml"
CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
QUOTA_CACHE_PATH = _PLUGIN_ROOT / "quota_cache.json"

_CHANNEL_ENV_KEYS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)


def _write_temp_bytes(target_dir: Path, prefix: str, data: bytes) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_dir,
            prefix=prefix + ".",
            delete=False,
        ) as stream:
            tmp = Path(stream.name)
            stream.write(data)
            stream.flush()
        return tmp
    except Exception:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise


def _replace_file(src: Path, dst: Path) -> None:
    os.replace(src, dst)


@contextmanager
def _switch_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _toml_str(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        pairs = ", ".join(f"{_toml_str(str(k))} = {_toml_literal(v)}" for k, v in value.items())
        return "{ " + pairs + " }"
    return _toml_str(str(value))


def _sanitize_endpoint_url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        parts = urlsplit(value.strip())
        host = parts.hostname
        if parts.scheme not in {"http", "https"} or not host:
            return ""
        host = f"[{host}]" if ":" in host else host
        authority = f"{host}:{parts.port}" if parts.port is not None else host
        return urlunsplit((parts.scheme, authority, parts.path.rstrip("/"), "", ""))
    except ValueError:
        return ""


def _read_json_object_strict(path: Path) -> dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8-sig")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return parsed


def _load_profiles(profiles_path: Path = PROFILES_PATH) -> dict[str, Any]:
    if not profiles_path.is_file():
        raise FileNotFoundError(f"Channel profiles not found: {profiles_path}")
    data = _read_json_object_strict(profiles_path)
    if not data:
        raise ValueError(f"Channel profiles empty: {profiles_path}")
    return data


def _classify_codex_channel(provider_key: str, base_url: str) -> str:
    low_url = base_url.lower()
    if "ai-gateway.vercel.sh" in low_url or provider_key == "vercel":
        return "vercel"
    if "psydo.top" in low_url or provider_key == "custom":
        return "sub2api"
    return provider_key or "custom"


def _classify_claude_channel(base_url: str) -> str:
    low_url = base_url.lower()
    if "ai-gateway.vercel.sh" in low_url:
        return "vercel"
    if "psydo.top" in low_url:
        return "sub2api"
    return "custom" if low_url else "unset"


def get_channel_status(
    *,
    profiles_path: Path = PROFILES_PATH,
    codex_config_path: Path = CODEX_CONFIG_PATH,
    claude_settings_path: Path = CLAUDE_SETTINGS_PATH,
) -> dict[str, Any]:
    """Return active channel metadata without exposing any credentials."""
    codex_info: dict[str, Any] = {
        "channel": "unset",
        "provider_key": "",
        "base_url": "",
        "default_model": "",
    }
    if codex_config_path.is_file():
        try:
            cfg = tomllib.loads(codex_config_path.read_text(encoding="utf-8"))
            pkey = str(cfg.get("model_provider") or "").strip()
            pcfg = mapping(mapping(cfg.get("model_providers")).get(pkey))
            burl = _sanitize_endpoint_url(pcfg.get("base_url"))
            codex_info = {
                "channel": _classify_codex_channel(pkey, burl),
                "provider_key": pkey,
                "base_url": burl,
                "default_model": str(cfg.get("model") or "").strip(),
            }
        except Exception:
            pass

    claude_info: dict[str, Any] = {
        "channel": "unset",
        "base_url": "",
        "sonnet_model": "",
        "opus_model": "",
    }
    if claude_settings_path.is_file():
        settings = read_json(claude_settings_path)
        env = mapping(settings.get("env"))
        burl = _sanitize_endpoint_url(env.get("ANTHROPIC_BASE_URL"))
        claude_info = {
            "channel": _classify_claude_channel(burl),
            "base_url": burl,
            "sonnet_model": str(env.get("ANTHROPIC_DEFAULT_SONNET_MODEL") or "").strip(),
            "opus_model": str(env.get("ANTHROPIC_DEFAULT_OPUS_MODEL") or "").strip(),
        }

    profiles_raw = read_json(profiles_path)
    available = [
        {
            "id": pid,
            "label": str(mapping(p).get("label") or pid),
            "codex_base_url": _sanitize_endpoint_url(mapping(mapping(p).get("codex")).get("base_url")),
            "claude_base_url": _sanitize_endpoint_url(mapping(mapping(p).get("claude")).get("ANTHROPIC_BASE_URL")),
        }
        for pid, p in profiles_raw.items()
        if isinstance(p, dict)
    ]
    return {
        "codex": codex_info,
        "claude": claude_info,
        "available_profiles": available,
    }


def _render_provider_section(provider_key: str, cprof: dict[str, Any]) -> str:
    lines = [
        f"[model_providers.{provider_key}]",
        f"name = {_toml_str(str(cprof.get('name') or provider_key))}",
        f"base_url = {_toml_str(str(cprof.get('base_url') or ''))}",
        f"wire_api = {_toml_str(str(cprof.get('wire_api') or 'responses'))}",
        f"requires_openai_auth = {_toml_literal(bool(cprof.get('requires_openai_auth', False)))}",
    ]
    headers = mapping(cprof.get("http_headers"))
    if headers:
        lines.append(f"http_headers = {_toml_literal(headers)}")
    token = str(cprof.get("experimental_bearer_token") or "")
    if token:
        lines.append(f"experimental_bearer_token = {_toml_str(token)}")
    return "\n".join(lines) + "\n"


def _upsert_top_level_key(top_block: str, key: str, value: str | None) -> str:
    pattern = re.compile(rf"(?m)^[ \t]*{re.escape(key)}[ \t]*=[^\n]*\r?\n?")
    cleaned = pattern.sub("", top_block)
    if value is None:
        return cleaned
    line = f"{key} = {_toml_str(value)}\n"
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    return cleaned + line


def _upsert_section_key(section_body: str, key: str, value_literal: str | None) -> str:
    pattern = re.compile(rf"(?m)^[ \t]*{re.escape(key)}[ \t]*=[^\n]*\r?\n?")
    cleaned = pattern.sub("", section_body)
    if value_literal is None:
        return cleaned
    line = f"{key} = {value_literal}\n"
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    return cleaned + line


def _toml_table_header(line: str) -> str | None:
    """Return normalized table header path (without brackets/trailing comment) for a single non-string line."""
    stripped = line.lstrip(" \t")
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    in_quote: str | None = None
    escaped = False
    for idx in range(1, len(stripped)):
        ch = stripped[idx]
        if in_quote == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = None
        elif in_quote == "'":
            if ch == "'":
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "]":
                rest = stripped[idx + 1 :].strip()
                if not rest or rest.startswith("#"):
                    return stripped[1:idx].strip()
                return None
    return None


def _advance_multiline_state(line: str, state: str | None) -> str | None:
    """Track TOML triple-quoted multiline string state across lines."""
    i = 0
    n = len(line)
    while i < n:
        if state is None:
            if line[i] == "#":
                break
            if line.startswith('"""', i):
                state = '"""'
                i += 3
                continue
            if line.startswith("'''", i):
                state = "'''"
                i += 3
                continue
            if line[i] == '"':
                i += 1
                while i < n:
                    if line[i] == "\\":
                        i += 2
                        continue
                    if line[i] == '"':
                        i += 1
                        break
                    i += 1
                continue
            if line[i] == "'":
                i += 1
                while i < n and line[i] != "'":
                    i += 1
                i += 1
                continue
            i += 1
        elif state == '"""':
            if line[i] == "\\":
                i += 2
                continue
            if line.startswith('"""', i):
                state = None
                i += 3
                continue
            i += 1
        else:  # state == "'''"
            if line.startswith("'''", i):
                state = None
                i += 3
                continue
            i += 1
    return state


def _split_toml_top_and_tables(raw_norm: str) -> tuple[str, list[tuple[str | None, list[str]]]]:
    """Split normalized TOML text into top-level block and (table_header, lines) sections, respecting multiline strings."""
    lines = raw_norm.splitlines(keepends=True)
    top_lines: list[str] = []
    sections: list[tuple[str | None, list[str]]] = []
    cur_header: str | None = None
    cur_lines: list[str] = []
    ml_state: str | None = None

    for line in lines:
        if ml_state is None:
            hdr = _toml_table_header(line)
            if hdr is not None:
                if cur_header is not None:
                    sections.append((cur_header, cur_lines))
                cur_header = hdr
                cur_lines = [line]
                continue
        ml_state = _advance_multiline_state(line, ml_state)
        if cur_header is None:
            top_lines.append(line)
        else:
            cur_lines.append(line)
    if cur_header is not None:
        sections.append((cur_header, cur_lines))
    return "".join(top_lines), sections


def _upsert_provider_section(rest_block: str, provider_key: str, cprof: dict[str, Any]) -> str:
    _, sections = _split_toml_top_and_tables(rest_block)
    target_hdr = f"model_providers.{provider_key}"
    sub_hdr = f"model_providers.{provider_key}.http_headers"
    # Remove any real [model_providers.<key>.http_headers] subtable (even with trailing # comment).
    sections = [(h, ls) for (h, ls) in sections if h != sub_hdr]

    found_idx = next((i for i, (h, _) in enumerate(sections) if h == target_hdr), None)
    if found_idx is None:
        new_lines = _render_provider_section(provider_key, cprof).splitlines(keepends=True)
        desktop_idx = next((i for i, (h, _) in enumerate(sections) if h == "desktop"), None)
        if desktop_idx is not None:
            sections.insert(desktop_idx, (target_hdr, new_lines))
        else:
            sections.append((target_hdr, new_lines))
    else:
        hdr, sec_lines = sections[found_idx]
        header_line = sec_lines[0]
        body = "".join(sec_lines[1:])
        body = _upsert_section_key(body, "name", _toml_str(str(cprof.get("name") or provider_key)))
        body = _upsert_section_key(body, "base_url", _toml_str(str(cprof.get("base_url") or "")))
        body = _upsert_section_key(body, "wire_api", _toml_str(str(cprof.get("wire_api") or "responses")))
        body = _upsert_section_key(body, "requires_openai_auth", _toml_literal(bool(cprof.get("requires_openai_auth", False))))
        headers = mapping(cprof.get("http_headers"))
        body = _upsert_section_key(body, "http_headers", _toml_literal(headers) if headers else None)
        token = str(cprof.get("experimental_bearer_token") or "")
        body = _upsert_section_key(body, "experimental_bearer_token", _toml_str(token) if token else None)
        updated_block = header_line + body.rstrip() + "\n\n"
        sections[found_idx] = (hdr, updated_block.splitlines(keepends=True))

    out_chunks: list[str] = []
    for _, ls in sections:
        chunk = "".join(ls).rstrip() + "\n\n"
        out_chunks.append(chunk)
    return "".join(out_chunks)


def _prepare_codex_config(
    codex_config_path: Path,
    profile: dict[str, Any],
    all_profiles: dict[str, Any],
) -> tuple[bytes | None, bytes]:
    existed = codex_config_path.is_file()
    raw_bytes = codex_config_path.read_bytes() if existed else b""
    raw = raw_bytes.decode("utf-8") if existed else ""
    if existed:
        tomllib.loads(raw)  # Refuse to overwrite a corrupt TOML file.
    line_sep = "\r\n" if "\r\n" in raw else "\n"
    raw_norm = raw.replace("\r\n", "\n")

    top_block, sections = _split_toml_top_and_tables(raw_norm)
    rest_block = "".join("".join(ls) for _, ls in sections)

    cprof = mapping(profile.get("codex"))
    pkey = str(cprof.get("provider_key") or "custom").strip()
    dmodel = str(cprof.get("default_model") or "gpt-6.2-sol").strip()
    catalog = str(cprof.get("model_catalog_json") or "").strip()

    top_block = _upsert_top_level_key(top_block, "model_provider", pkey)
    top_block = _upsert_top_level_key(top_block, "model", dmodel)
    top_block = _upsert_top_level_key(top_block, "model_catalog_json", catalog or None)
    if top_block and not top_block.endswith("\n\n") and rest_block:
        top_block = top_block.rstrip("\n") + "\n\n"

    for pid, prof in all_profiles.items():
        if not isinstance(prof, dict):
            continue
        pc = mapping(prof.get("codex"))
        pk = str(pc.get("provider_key") or pid).strip()
        if pk and pc.get("base_url"):
            rest_block = _upsert_provider_section(rest_block, pk, pc)

    rendered = (top_block + rest_block).rstrip() + "\n"
    tomllib.loads(rendered)  # Validate TOML before any write.
    if line_sep == "\r\n":
        rendered = rendered.replace("\n", "\r\n")
    return (raw_bytes if existed else None), rendered.encode("utf-8")


def _prepare_claude_settings(claude_settings_path: Path, profile: dict[str, Any]) -> bytes:
    if claude_settings_path.is_file():
        current = _read_json_object_strict(claude_settings_path)
    else:
        current = {}
    env = dict(mapping(current.get("env")))
    for key in _CHANNEL_ENV_KEYS:
        env.pop(key, None)
    new_claude_env = mapping(profile.get("claude"))
    for key, val in new_claude_env.items():
        if isinstance(val, str):
            env[key] = val
    current["env"] = env
    return (json.dumps(current, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _refresh_ls_mcp(server_names: list[str]) -> dict[str, bool]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    results: dict[str, bool] = {}
    if not addr or not csrf:
        return {name: False for name in server_names}
    url = f"http://{addr}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
    for name in server_names:
        try:
            body = json.dumps({"serverName": name}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json", "x-codeium-csrf-token": csrf},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                results[name] = 200 <= resp.status < 300
        except Exception:
            results[name] = False
    return results


def switch_channels(
    *,
    codex: str | None = None,
    claude: str | None = None,
    refresh_mcp: bool = True,
    refresh_router: bool = True,
    profiles_path: Path = PROFILES_PATH,
    codex_config_path: Path = CODEX_CONFIG_PATH,
    claude_settings_path: Path = CLAUDE_SETTINGS_PATH,
    quota_cache_path: Path = QUOTA_CACHE_PATH,
) -> dict[str, Any]:
    """Switch Codex and/or Claude channels atomically and return sanitized status."""
    profiles = _load_profiles(profiles_path)
    targets = [t for t in (codex, claude) if t is not None]
    if not targets:
        raise ValueError("Specify at least one of codex or claude channel.")
    for name in targets:
        if name not in profiles:
            valid = ", ".join(sorted(profiles.keys()))
            raise ValueError(f"Unknown channel '{name}'. Available: {valid}")

    lock_path = codex_config_path.with_suffix(".switch.lock")
    with _switch_lock(lock_path):
        # Phase 1: prepare, validate, and stage ALL temp files (including rollback backup) before replacing targets.
        codex_prev_bytes: bytes | None = None
        codex_existed = codex_config_path.is_file()
        codex_tmp: Path | None = None
        codex_bak_tmp: Path | None = None
        claude_tmp: Path | None = None
        try:
            if codex is not None:
                codex_prev_bytes, codex_next_bytes = _prepare_codex_config(
                    codex_config_path, mapping(profiles[codex]), profiles
                )
                codex_tmp = _write_temp_bytes(codex_config_path.parent, codex_config_path.name, codex_next_bytes)
                if codex_existed and codex_prev_bytes is not None and claude is not None:
                    codex_bak_tmp = _write_temp_bytes(
                        codex_config_path.parent, codex_config_path.name + ".rbk", codex_prev_bytes
                    )
            if claude is not None:
                claude_next_bytes = _prepare_claude_settings(claude_settings_path, mapping(profiles[claude]))
                claude_tmp = _write_temp_bytes(claude_settings_path.parent, claude_settings_path.name, claude_next_bytes)

            # Phase 2: atomic pointer swaps only (rollback uses pre-staged backup via os.replace, no new writes).
            if codex_tmp is not None:
                _replace_file(codex_tmp, codex_config_path)
                codex_tmp = None
            if claude_tmp is not None:
                try:
                    _replace_file(claude_tmp, claude_settings_path)
                    claude_tmp = None
                except Exception as commit_exc:
                    if codex is not None:
                        if codex_bak_tmp is not None:
                            try:
                                _replace_file(codex_bak_tmp, codex_config_path)
                                codex_bak_tmp = None
                            except Exception as rb_exc:
                                preserved = codex_bak_tmp
                                codex_bak_tmp = None
                                raise RuntimeError(
                                    f"双端状态不一致：Claude 写入失败 ({commit_exc}) 且 Codex 回滚失败 ({rb_exc})；"
                                    f"已保留原 Codex 备份文件：{preserved}"
                                ) from commit_exc
                        elif not codex_existed:
                            try:
                                codex_config_path.unlink(missing_ok=True)
                            except Exception as ul_exc:
                                raise RuntimeError(
                                    f"双端状态不一致：Claude 写入失败 ({commit_exc}) 且新建 Codex 删除失败 ({ul_exc})；"
                                    f"需手动清理文件：{codex_config_path}"
                                ) from commit_exc
                    raise
        finally:
            for leftover in (codex_tmp, codex_bak_tmp, claude_tmp):
                if leftover is not None:
                    try:
                        leftover.unlink(missing_ok=True)
                    except OSError:
                        pass

    try:
        quota_cache_path.unlink(missing_ok=True)
    except OSError:
        pass

    refreshed: dict[str, bool] = {}
    if refresh_mcp:
        servers: list[str] = []
        if codex is not None:
            servers.append("codex")
        if refresh_router:
            servers.append("codex-router_router")
        if servers:
            refreshed = _refresh_ls_mcp(servers)

    status = get_channel_status(
        profiles_path=profiles_path,
        codex_config_path=codex_config_path,
        claude_settings_path=claude_settings_path,
    )
    return {
        "switched": True,
        "requested": {"codex": codex, "claude": claude},
        "codex_mcp_refreshed": refreshed.get("codex", False),
        "router_mcp_refreshed": refreshed.get("codex-router_router", False),
        "status": status,
    }


def _probe_single_channel(kind: str, base_url: str, headers: dict[str, str], channel_id: str) -> dict[str, Any]:
    started = time.perf_counter()
    raw, err = _query_usage(base_url, headers)
    latency_ms = int(round((time.perf_counter() - started) * 1000))
    ok = bool(raw) and not err
    remaining = raw.get("remaining") if isinstance(raw, dict) else None
    provider_name = str(raw.get("planName") or "") if isinstance(raw, dict) else ""
    if not provider_name:
        provider_name = "Vercel AI Gateway" if channel_id == "vercel" else ("Sub2API" if channel_id == "sub2api" else channel_id)
    return {
        "kind": kind,
        "channel": channel_id,
        "provider_name": provider_name,
        "base_url": _sanitize_endpoint_url(base_url),
        "ok": ok,
        "latency_ms": latency_ms,
        "remaining_usd": remaining,
        "error": err or None,
    }


def _read_codex_provider_from_path(codex_config_path: Path) -> dict[str, Any]:
    if not codex_config_path.is_file():
        return {"exists": False}
    try:
        cfg = tomllib.loads(codex_config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"exists": True, "error": str(exc)}
    pkey = str(cfg.get("model_provider") or "").strip()
    pcfg = mapping(mapping(cfg.get("model_providers")).get(pkey))
    env_http_headers = {
        header: value
        for header, env_var in mapping(pcfg.get("env_http_headers")).items()
        if isinstance(env_var, str) and (value := os.environ.get(env_var))
    }
    return {
        "exists": True,
        "provider_key": pkey or "openai",
        "provider_name": str(pcfg.get("name") or pkey or "OpenAI"),
        "base_url": str(pcfg.get("base_url") or ""),
        "wire_api": str(pcfg.get("wire_api") or ""),
        "_token": str(pcfg.get("experimental_bearer_token") or ""),
        "_env_key": str(pcfg.get("env_key") or ""),
        "_http_headers": dict(mapping(pcfg.get("http_headers"))),
        "_env_http_headers": env_http_headers,
    }


def _read_claude_env_from_path(claude_settings_path: Path) -> dict[str, Any]:
    if not claude_settings_path.is_file():
        return {}
    return mapping(read_json(claude_settings_path).get("env"))


def _collect_secrets_from_paths(
    codex_cfg: dict[str, Any],
    claude_env: dict[str, Any],
    profiles_path: Path,
) -> set[str]:
    secrets: set[str] = set()
    for val in (
        codex_cfg.get("_token"),
        os.environ.get(str(codex_cfg.get("_env_key") or ""), ""),
        claude_env.get("ANTHROPIC_AUTH_TOKEN"),
        claude_env.get("ANTHROPIC_API_KEY"),
        os.environ.get("ANTHROPIC_AUTH_TOKEN", ""),
        os.environ.get("ANTHROPIC_API_KEY", ""),
    ):
        if isinstance(val, str) and val.strip():
            secrets.add(val.strip())
    for val in (*mapping(codex_cfg.get("_http_headers")).values(), *mapping(codex_cfg.get("_env_http_headers")).values()):
        if isinstance(val, str) and val.strip():
            secrets.add(val.strip())
    for prof in read_json(profiles_path).values():
        if not isinstance(prof, dict):
            continue
        cx_p = mapping(prof.get("codex"))
        cl_p = mapping(prof.get("claude"))
        for val in (cx_p.get("experimental_bearer_token"), cl_p.get("ANTHROPIC_AUTH_TOKEN"), cl_p.get("ANTHROPIC_API_KEY")):
            if isinstance(val, str) and val.strip():
                secrets.add(val.strip())
    return secrets


def test_channels(
    *,
    profiles_path: Path = PROFILES_PATH,
    codex_config_path: Path = CODEX_CONFIG_PATH,
    claude_settings_path: Path = CLAUDE_SETTINGS_PATH,
) -> dict[str, Any]:
    """Zero-token connectivity probe for currently active Codex and Claude channels."""
    status = get_channel_status(
        profiles_path=profiles_path,
        codex_config_path=codex_config_path,
        claude_settings_path=claude_settings_path,
    )
    codex_cfg = _read_codex_provider_from_path(codex_config_path)
    claude_env = _read_claude_env_from_path(claude_settings_path)
    codex_base = _safe_url(codex_cfg.get("base_url"))
    claude_base = _safe_url(claude_env.get("ANTHROPIC_BASE_URL"))
    codex_headers = _build_auth_headers(codex_cfg)
    claude_token = str(claude_env.get("ANTHROPIC_AUTH_TOKEN") or "")
    claude_headers = {"User-Agent": "codex-router/2.0"}
    if claude_token:
        claude_headers["Authorization"] = f"Bearer {claude_token}"

    secrets = _collect_secrets_from_paths(codex_cfg, claude_env, profiles_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        cf = pool.submit(_probe_single_channel, "codex", codex_base, codex_headers, status["codex"]["channel"])
        af = pool.submit(_probe_single_channel, "claude", claude_base, claude_headers, status["claude"]["channel"])
        codex_res = cf.result()
        claude_res = af.result()

    return redact_payload(
        {"codex": codex_res, "claude": claude_res, "status": status},
        secrets=secrets,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Switch Codex/Claude between Sub2API and Vercel AI Gateway.")
    parser.add_argument("target", nargs="?", help="status | sub2api | vercel")
    parser.add_argument("--codex", help="Switch Codex channel only")
    parser.add_argument("--claude", help="Switch Claude channel only")
    parser.add_argument("--no-refresh", action="store_true", help="Skip LanguageServer MCP refresh")
    args = parser.parse_args(argv)

    if args.target == "status" or (not args.target and not args.codex and not args.claude):
        out = get_channel_status()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    codex_target = args.codex or args.target
    claude_target = args.claude or args.target
    res = switch_channels(
        codex=codex_target,
        claude=claude_target,
        refresh_mcp=not args.no_refresh,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
