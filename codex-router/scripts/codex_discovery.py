"""Live Codex & Sub2API model discovery helper (zero external deps).

Integrates with local ~/.codex/config.toml and antigravity-codex-mcp's
codex_mcp.discovery module without ever exposing API tokens or credentials.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time
import tomllib
from typing import Any
import urllib.request
from urllib.parse import quote, unquote, unquote_plus, urlsplit, urlunsplit

from router_runtime import atomic_write, mapping, read_json

QUOTA_CACHE_PATH = Path(__file__).resolve().parent.parent / "quota_cache.json"


def _import_codex_mcp_discovery() -> Any | None:
    repo = os.environ.get("CODEX_MCP_REPO", "").strip()
    candidates = [
        Path(repo) if repo else None,
        Path(__file__).resolve().parents[2] / "antigravity-codex-mcp",
        Path.home() / ".gemini" / "antigravity" / "antigravity-codex-mcp",
    ]
    for path in candidates:
        if path and (path / "codex_mcp" / "discovery.py").is_file():
            if str(path) not in sys.path:
                sys.path.insert(0, str(path))
            try:
                from codex_mcp import discovery as codex_discovery  # type: ignore

                return codex_discovery
            except Exception:
                return None
    return None


def _read_provider_config() -> dict[str, Any]:
    cfg_path = Path.home() / ".codex" / "config.toml"
    if not cfg_path.is_file():
        return {"exists": False}
    try:
        cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"exists": True, "error": str(exc)}

    provider_key = str(cfg.get("model_provider") or "").strip()
    providers = cfg.get("model_providers") or {}
    provider_cfg = mapping(mapping(providers).get(provider_key))
    env_http_headers = {
        header: value
        for header, env_var in mapping(provider_cfg.get("env_http_headers")).items()
        if isinstance(env_var, str) and (value := os.environ.get(env_var))
    }
    return {
        "exists": True,
        "provider_key": provider_key or "openai",
        "provider_name": str(provider_cfg.get("name") or provider_key or "OpenAI"),
        "base_url": str(provider_cfg.get("base_url") or ""),
        "wire_api": str(provider_cfg.get("wire_api") or ""),
        "default_model": str(cfg.get("model") or ""),
        "default_reasoning_effort": str(cfg.get("model_reasoning_effort") or ""),
        "_token": str(provider_cfg.get("experimental_bearer_token") or ""),
        "_env_key": str(provider_cfg.get("env_key") or ""),
        "_http_headers": dict(mapping(provider_cfg.get("http_headers"))),
        "_env_http_headers": env_http_headers,
    }


def _fetch_provider_models(provider_info: dict[str, Any]) -> tuple[list[str], str | None]:
    base_url = _safe_url(provider_info.get("base_url"))
    if not base_url:
        return [], "No custom base_url configured in ~/.codex/config.toml"

    headers = _build_auth_headers(provider_info)
    opener = urllib.request.build_opener(_NoRedirect())
    last_err: str | None = None
    for suffix in ("/v1/models", "/models"):
        url = base_url + suffix
        try:
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            raw_list = data.get("data", data) if isinstance(data, dict) else data
            if isinstance(raw_list, list):
                ids = [
                    str(item.get("id") if isinstance(item, dict) else item).strip()
                    for item in raw_list
                ]
                ids = [m for m in ids if m]
                if ids:
                    return ids, None
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            exc.close()
        except Exception as exc:
            last_err = str(exc)
    return [], last_err


def discover_codex_models() -> dict[str, Any]:
    """Return sanitized provider info, detected codex binary, and live model list."""
    pinfo = _read_provider_config()
    live_models, fetch_err = _fetch_provider_models(pinfo)

    codex_exe: str | None = None
    codex_defaults: dict[str, Any] = {}
    disc = _import_codex_mcp_discovery()
    if disc is not None:
        try:
            codex_exe = disc.find_codex_exe()
        except Exception:
            codex_exe = None
        try:
            codex_defaults = disc.read_codex_defaults()
        except Exception:
            codex_defaults = {}

    recommended = [m for m in live_models if not m.startswith(("gpt-5.", "gpt-4"))]
    legacy = [m for m in live_models if m not in recommended]

    result = {
        "provider_name": pinfo.get("provider_name", "Unknown"),
        "provider_key": pinfo.get("provider_key", ""),
        "base_url": _safe_url(pinfo.get("base_url")),
        "wire_api": pinfo.get("wire_api", ""),
        "codex_exe": codex_exe,
        "codex_mcp_linked": disc is not None,
        "default_model": pinfo.get("default_model") or codex_defaults.get("default_model") or "",
        "default_reasoning_effort": pinfo.get("default_reasoning_effort") or codex_defaults.get("default_reasoning_effort") or "",
        "live_models": live_models,
        "recommended_models": recommended,
        "legacy_models": legacy,
        "fetch_error": fetch_err,
    }
    return redact_payload(result, secrets=configured_secrets(pinfo))


def _build_auth_headers(provider_info: dict[str, Any]) -> dict[str, str]:
    token = str(provider_info.get("_token") or "")
    if not token and provider_info.get("_env_key"):
        token = os.environ.get(str(provider_info["_env_key"]), "")
    headers = {"User-Agent": "codex-router/2.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for k, v in (provider_info.get("_http_headers") or {}).items():
        headers[str(k)] = str(v)
    headers.update(mapping(provider_info.get("_env_http_headers")))
    return headers


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Do not forward credentials to a redirect target.


def _safe_url(value: Any) -> str:
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value:
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname
        if parts.scheme not in {"http", "https"} or not host:
            return ""
        host = f"[{host}]" if ":" in host else host
        authority = f"{host}:{parts.port}" if parts.port is not None else host
        return urlunsplit((parts.scheme, authority, parts.path.rstrip("/"), "", ""))
    except ValueError:
        return ""


def _claude_settings() -> tuple[dict[str, Any], dict[str, Any]]:
    settings = read_json(Path.home() / ".claude/settings.json")
    return settings, mapping(settings.get("env"))


def configured_secrets(provider_info: dict[str, Any] | None = None) -> set[str]:
    provider = _read_provider_config() if provider_info is None else provider_info
    _, claude_env = _claude_settings()
    secrets = {str(provider.get("_token") or ""), os.environ.get(str(provider.get("_env_key") or ""), "")}
    for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
        secrets.update((str(claude_env.get(key) or ""), os.environ.get(key, "")))
    for key, value in (*mapping(provider.get("_http_headers")).items(),
                       *mapping(provider.get("_env_http_headers")).items()):
        value = str(value)
        stripped = value.strip()
        secrets.update((value, stripped))
        if match := re.match(r"(?:Bearer|Basic|Token)[ \t]+(.+)", stripped, re.IGNORECASE):
            secrets.add(match[1])
        if "cookie" in key.lower():
            for pair in value.split(";"):
                _, sep, cookie = pair.partition("=")
                if sep:
                    cookie = cookie.strip().strip('"')
                    secrets.update((cookie, unquote(cookie), unquote_plus(cookie)))
    return {secret for secret in secrets if secret}


_BEARER_PATTERN = r"\bbearer[ \t]+[A-Za-z0-9._~+/%=-]+"
_KEY_PATTERN = r"\bsk-[A-Za-z0-9_-]+"


def redact_secrets(text: str, *, secrets: set[str] | None = None) -> str:
    if not text:
        return text
    if secrets is None:
        secrets = configured_secrets()
    variants = secrets | {quote(secret, safe="") for secret in secrets}
    pattern = "|".join([_BEARER_PATTERN, *(re.escape(s) for s in sorted(variants, key=len, reverse=True) if s), _KEY_PATTERN])
    redacted = re.sub(pattern, "[REDACTED]", text, flags=re.I)
    if "%" in redacted:
        decoded = unquote(redacted)
        clean = re.sub(pattern, "[REDACTED]", decoded, flags=re.I)
        if clean != decoded:
            return clean
    return redacted


def redact_payload(value: Any, *, secrets: set[str] | None = None) -> Any:
    if secrets is None:
        secrets = configured_secrets()
    if isinstance(value, str):
        return redact_secrets(value, secrets=secrets)
    if isinstance(value, list):
        return [redact_payload(item, secrets=secrets) for item in value]
    if isinstance(value, dict):
        return {key: redact_payload(item, secrets=secrets) for key, item in value.items()}
    return value


def _public_text(value: Any, secrets: set[str]) -> str:
    if not isinstance(value, str):
        return ""
    decoded = unquote(value)
    return "" if any(secret in value or secret in decoded for secret in secrets if secret) else value


def discover_claude_models() -> dict[str, Any]:
    """Return only allowlisted Claude metadata; never return settings or auth headers."""
    settings, env = _claude_settings()
    secrets = {str(env.get("ANTHROPIC_AUTH_TOKEN") or ""), os.environ.get("ANTHROPIC_AUTH_TOKEN", "")}

    def model_value(value: Any) -> str:
        value = _public_text(value, secrets).strip()
        return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._:/@+\-]{0,159}", value) else ""

    aliases = {}
    for alias in ("sonnet", "opus", "fable", "haiku"):
        prefix = f"ANTHROPIC_DEFAULT_{alias.upper()}_MODEL"
        aliases[alias] = {"name": model_value(env.get(prefix + "_NAME")), "model": model_value(env.get(prefix))}

    repo = os.environ.get("CLAUDE_MCP_REPO", "").strip()
    candidates = [Path(repo).expanduser()] if repo else []
    candidates.extend([
        Path(__file__).resolve().parents[2] / "antigravity-claude-mcp",
        Path.home() / ".gemini/antigravity/antigravity-claude-mcp",
    ])
    linked = False
    claude_exe = None
    for path in candidates:
        if not (path / "claude_mcp/discovery.py").is_file():
            continue
        linked = True
        sys.path.insert(0, str(path))
        try:
            from claude_mcp.discovery import find_claude_exe

            claude_exe = find_claude_exe()
        except Exception:
            pass
        finally:
            sys.path.remove(str(path))
        if claude_exe:
            break
    if not claude_exe:
        npm = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "npm"
        for path in (npm / "node_modules/@anthropic-ai/claude-code/bin/claude.exe", npm / "claude.cmd"):
            if path.is_file():
                claude_exe = str(path.resolve())
                break
        claude_exe = claude_exe or shutil.which("claude")

    return {
        "base_url": _public_text(_safe_url(env.get("ANTHROPIC_BASE_URL")), secrets),
        "top_model": model_value(settings.get("model") or env.get("ANTHROPIC_MODEL")),
        "aliases": aliases,
        "claude_exe": _public_text(claude_exe, secrets) or None,
        "claude_mcp_linked": linked,
    }


def _number(value: Any) -> float | None:
    try:
        n = float(value)
        return n if not isinstance(value, bool) and math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _money(value: Any) -> float | None:
    n = _number(value)
    return None if n is None else round(n, 4)


def _usage_fields(raw: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for period in ("today", "total"):
        usage = mapping(mapping(raw.get("usage")).get(period))
        result[f"{period}_actual_cost"] = _money(usage.get("actual_cost")) or 0.0
        result[f"{period}_requests"] = int(_number(usage.get("requests")) or 0)
        result[f"{period}_tokens"] = int(_number(usage.get("total_tokens")) or 0)
    return result


def _query_usage(base_url: str, headers: dict[str, str]) -> tuple[dict[str, Any], str]:
    if not base_url or not any(value.strip() for name, value in headers.items() if name.lower() != "user-agent"):
        return {}, "missing endpoint or key"
    url = base_url + ("/usage" if base_url.endswith("/v1") else "/v1/usage")
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=6) as resp:
            raw = json.loads(resp.read(2_000_000))
        if not isinstance(raw, dict) or not any(key in raw for key in ("remaining", "subscription", "usage")):
            return {}, "invalid usage payload"
        return raw, ""
    except urllib.error.HTTPError as exc:
        exc.close()
        return {}, f"HTTP {exc.code}"
    except (OSError, HTTPException, ValueError, RecursionError):
        return {}, "usage request failed"


def fetch_sub2api_quota(force: bool = False, cache_ttl_sec: int = 60) -> dict[str, Any]:
    """Query both keys; sum key counters without double-counting the subscription."""
    now = time.time()
    cache = read_json(QUOTA_CACHE_PATH)
    # Ignore the old single-key cache format on upgrade.
    if set(mapping(cache.get("keys"))) != {"codex", "claude"}:
        cache = {}
    age = now - (_number(cache.get("fetched_at")) or 0)
    if not force and cache.get("available") and 0 <= age < cache_ttl_sec:
        return redact_payload({**cache, "cached": True})

    codex = _read_provider_config()
    _, env = _claude_settings()
    claude_token = str(env.get("ANTHROPIC_AUTH_TOKEN") or "")
    codex_headers = _build_auth_headers(codex)
    claude_headers = {"User-Agent": "codex-router/2.0"}
    if claude_token:
        claude_headers["Authorization"] = f"Bearer {claude_token}"
    # Both requests fit within the synchronous PreToolUse hook timeout.
    with ThreadPoolExecutor(max_workers=2) as pool:
        cf = pool.submit(_query_usage, _safe_url(codex.get("base_url")), codex_headers)
        af = pool.submit(_query_usage, _safe_url(env.get("ANTHROPIC_BASE_URL")), claude_headers)
        responses = {"codex": cf.result(), "claude": af.result()}

    errors = "; ".join(f"{key}: {error}" for key, (_, error) in responses.items() if error)
    live = [raw for raw, _ in responses.values() if raw]
    secrets = configured_secrets(codex)
    if not live and cache.get("available"):
        return redact_payload({**cache, "cached": True, "error": errors}, secrets=secrets)

    # Prefer the key with a subscription; use the lowest observed balance for the fuse.
    raw = next((r for r in live if mapping(r.get("subscription"))), live[0] if live else {})
    sub = mapping(raw.get("subscription"))
    remaining = min((n for r in live if (n := _money(r.get("remaining"))) is not None), default=None)
    limit = _money(sub.get("monthly_limit_usd"))
    used = _money(sub.get("monthly_usage_usd"))
    keys = {key: _usage_fields(data) for key, (data, _) in responses.items()}
    totals = {field: sum(key[field] for key in keys.values()) for field in _usage_fields({})}
    for field in ("today_actual_cost", "total_actual_cost"):
        totals[field] = round(totals[field], 4)
    used_percent = None
    if limit is not None and limit > 0 and used is not None:
        used_percent = round(100 * used / limit, 2)
    elif remaining is not None and remaining + totals["total_actual_cost"] > 0:
        used_percent = round(100 * totals["total_actual_cost"] / (remaining + totals["total_actual_cost"]), 2)
    result = {
        "available": bool(live),
        "provider_name": _public_text(codex.get("provider_name"), secrets) if responses["codex"][0] else "CLI Provider",
        "plan_name": _public_text(raw.get("planName"), secrets),
        "unit": _public_text(raw.get("unit"), secrets) or "USD",
        "remaining_usd": remaining,
        "monthly_limit_usd": limit,
        "monthly_usage_usd": used,
        "weekly_usage_usd": _money(sub.get("weekly_usage_usd")),
        "daily_usage_usd": _money(sub.get("daily_usage_usd")),
        "used_percent": used_percent,
        "expires_at": _public_text(sub.get("expires_at"), secrets) or None,
        **totals,
        "fetched_at": now,
        "cached": False,
        "error": errors or None,
        "keys": keys,
    }
    if live:
        try:
            atomic_write(QUOTA_CACHE_PATH, result)
        except OSError:
            pass
    return result


def fetch_codex_quota(force: bool = False, cache_ttl_sec: int = 60) -> dict[str, Any]:
    """Backward-compatible name for the shared Sub2API quota."""
    return fetch_sub2api_quota(force=force, cache_ttl_sec=cache_ttl_sec)
