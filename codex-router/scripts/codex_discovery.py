"""Live Codex & Sub2API model discovery helper (zero external deps).

Integrates with local ~/.codex/config.toml and antigravity-codex-mcp's
codex_mcp.discovery module without ever exposing API tokens or credentials.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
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
        Path.home() / ".gemini" / "antigravity" / "scratch" / "antigravity-codex-mcp",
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
        if base_url.rstrip("/").endswith("/codex/v1") and suffix == "/v1/models":
            url = base_url[: -len("/codex/v1")] + "/v1/models"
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


def _channel_profile_secrets() -> set[str]:
    profiles_path = Path.home() / ".codex" / "channel_profiles.json"
    if not profiles_path.is_file():
        return set()
    data = read_json(profiles_path)
    found: set[str] = set()
    for prof in data.values():
        if not isinstance(prof, dict):
            continue
        codex_p = mapping(prof.get("codex"))
        claude_p = mapping(prof.get("claude"))
        for token in (
            codex_p.get("experimental_bearer_token"),
            claude_p.get("ANTHROPIC_AUTH_TOKEN"),
            claude_p.get("ANTHROPIC_API_KEY"),
        ):
            if isinstance(token, str) and token.strip():
                found.add(token.strip())
    return found


def configured_secrets(provider_info: dict[str, Any] | None = None) -> set[str]:
    provider = _read_provider_config() if provider_info is None else provider_info
    _, claude_env = _claude_settings()
    secrets = {str(provider.get("_token") or ""), os.environ.get(str(provider.get("_env_key") or ""), "")}
    secrets.update(_channel_profile_secrets())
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
_KEY_PATTERN = r"\b(?:sk-[A-Za-z0-9_-]+|vck_[A-Za-z0-9_-]+)"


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
    candidates.append(Path.home() / ".gemini/antigravity/scratch/antigravity-claude-mcp")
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
    if _host_key(base_url) == "https://ai-gateway.vercel.sh":
        url = "https://ai-gateway.vercel.sh/v1/credits"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.build_opener(_NoRedirect()).open(req, timeout=6) as resp:
                raw = json.loads(resp.read(2_000_000))
            bal = _money(raw.get("balance")) if isinstance(raw, dict) else None
            if bal is None:
                return {}, "invalid vercel credits payload"
            used_total = _money(raw.get("total_used")) or 0.0
            return {
                "planName": "Vercel AI Gateway",
                "provider_kind": "vercel",
                "unit": "USD",
                "remaining": bal,
                "team_total_used_usd": used_total,
                "subscription": {
                    "monthly_limit_usd": None,
                    "monthly_usage_usd": None,
                },
                "usage": {
                    "today": {"actual_cost": 0.0, "requests": 0, "total_tokens": 0},
                    "total": {"actual_cost": 0.0, "requests": 0, "total_tokens": 0},
                },
            }, ""
        except urllib.error.HTTPError as exc:
            exc.close()
            return {}, f"HTTP {exc.code}"
        except (OSError, HTTPException, ValueError, RecursionError):
            return {}, "vercel credits request failed"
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


def _headers_fingerprint(base_url: str, headers: dict[str, str]) -> str:
    auth_items = sorted(
        (k.lower(), str(v))
        for k, v in headers.items()
        if k.lower() != "user-agent" and str(v).strip()
    )
    if not base_url and not auth_items:
        return ""
    payload = json.dumps({"base": base_url, "auth": auth_items}, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _host_key(base_url: str) -> str:
    if not base_url:
        return ""
    try:
        parts = urlsplit(base_url)
        return f"{parts.scheme}://{parts.netloc}".lower()
    except ValueError:
        return base_url.lower()


def _channel_quota(raw: dict[str, Any], error: str, secrets: set[str]) -> dict[str, Any]:
    sub = mapping(raw.get("subscription"))
    limit = _money(sub.get("monthly_limit_usd"))
    used = _money(sub.get("monthly_usage_usd"))
    remaining = _money(raw.get("remaining"))
    uf = _usage_fields(raw)
    is_vercel = raw.get("provider_kind") == "vercel" or raw.get("planName") == "Vercel AI Gateway"
    used_percent = None
    if not is_vercel:
        if limit is not None and limit > 0 and used is not None:
            used_percent = round(100 * used / limit, 2)
        elif remaining is not None and remaining + uf["total_actual_cost"] > 0:
            used_percent = round(100 * uf["total_actual_cost"] / (remaining + uf["total_actual_cost"]), 2)
    return {
        "available": bool(raw),
        "provider_kind": "vercel" if is_vercel else ("sub2api" if raw else ""),
        "plan_name": _public_text(raw.get("planName"), secrets),
        "remaining_usd": remaining,
        "monthly_limit_usd": limit,
        "monthly_usage_usd": used,
        "team_total_used_usd": _money(raw.get("team_total_used_usd")) if is_vercel else None,
        "weekly_usage_usd": _money(sub.get("weekly_usage_usd")),
        "daily_usage_usd": _money(sub.get("daily_usage_usd")),
        "used_percent": used_percent,
        "expires_at": _public_text(sub.get("expires_at"), secrets) or None,
        **uf,
        "error": error or None,
    }


def fetch_sub2api_quota(force: bool = False, cache_ttl_sec: int = 60) -> dict[str, Any]:
    """Query both keys; invalidate cache on key/endpoint fingerprint change."""
    now = time.time()
    codex = _read_provider_config()
    _, env = _claude_settings()
    codex_base = _safe_url(codex.get("base_url"))
    claude_base = _safe_url(env.get("ANTHROPIC_BASE_URL"))
    codex_headers = _build_auth_headers(codex)
    claude_token = str(env.get("ANTHROPIC_AUTH_TOKEN") or "")
    claude_headers = {"User-Agent": "codex-router/2.0"}
    if claude_token:
        claude_headers["Authorization"] = f"Bearer {claude_token}"

    fingerprints = {
        "codex": _headers_fingerprint(codex_base, codex_headers),
        "claude": _headers_fingerprint(claude_base, claude_headers),
    }

    cache = read_json(QUOTA_CACHE_PATH)
    if set(mapping(cache.get("keys"))) != {"codex", "claude"}:
        cache = {}
    cached_fps = mapping(cache.get("fingerprints"))
    # Missing fingerprints in cache are untrusted and invalidated.
    channel_changed = bool(cache) and cached_fps != fingerprints
    if channel_changed:
        cache = {}
    age = now - (_number(cache.get("fetched_at")) or 0)
    if not force and not channel_changed and cache.get("available") and 0 <= age < cache_ttl_sec:
        return redact_payload({**cache, "cached": True, "stale": False})

    # Both requests fit within the synchronous PreToolUse hook timeout.
    with ThreadPoolExecutor(max_workers=2) as pool:
        cf = pool.submit(_query_usage, codex_base, codex_headers)
        af = pool.submit(_query_usage, claude_base, claude_headers)
        responses = {"codex": cf.result(), "claude": af.result()}

    errors = "; ".join(f"{key}: {error}" for key, (_, error) in responses.items() if error)
    live = [raw for raw, _ in responses.values() if raw]
    secrets = configured_secrets(codex)
    if not live and cache.get("available"):
        return redact_payload({**cache, "cached": True, "stale": True, "error": errors}, secrets=secrets)
    if not live and channel_changed:
        return {
            "available": False, "provider_name": "Sub2API", "plan_name": "", "unit": "USD",
            "remaining_usd": None, "monthly_limit_usd": None, "monthly_usage_usd": None,
            "weekly_usage_usd": None, "daily_usage_usd": None, "used_percent": None,
            "expires_at": None, "today_actual_cost": 0.0, "total_actual_cost": 0.0,
            "today_requests": 0, "total_requests": 0, "today_tokens": 0, "total_tokens": 0,
            "fetched_at": now, "cached": False, "stale": False, "channel_changed": True,
            "limit_changed": False, "shared_billing": _host_key(codex_base) == _host_key(claude_base),
            "fingerprints": fingerprints, "error": errors or "new channel quota unavailable",
            "keys": {"codex": _usage_fields({}), "claude": _usage_fields({})},
            "channels": {
                "codex": _channel_quota({}, responses["codex"][1], secrets),
                "claude": _channel_quota({}, responses["claude"][1], secrets),
            },
        }

    codex_raw, _ = responses["codex"]
    claude_raw, _ = responses["claude"]
    codex_sub = mapping(codex_raw.get("subscription"))
    claude_sub = mapping(claude_raw.get("subscription"))
    both_ok = bool(codex_raw) and bool(claude_raw)
    same_host = bool(codex_base) and bool(claude_base) and _host_key(codex_base) == _host_key(claude_base)
    c_lim = _money(codex_sub.get("monthly_limit_usd"))
    a_lim = _money(claude_sub.get("monthly_limit_usd"))
    c_exp = codex_sub.get("expires_at")
    a_exp = claude_sub.get("expires_at")
    c_rem = _money(codex_raw.get("remaining"))
    a_rem = _money(claude_raw.get("remaining"))
    cid_codex = codex_sub.get("id")
    cid_claude = claude_sub.get("id")
    codex_is_vercel = codex_raw.get("provider_kind") == "vercel"
    claude_is_vercel = claude_raw.get("provider_kind") == "vercel"
    if codex_is_vercel or claude_is_vercel:
        same_ledger = (
            both_ok
            and codex_is_vercel
            and claude_is_vercel
            and same_host
            and _headers_fingerprint("", codex_headers) == _headers_fingerprint("", claude_headers)
        )
    elif cid_codex and cid_claude:
        same_ledger = both_ok and same_host and (cid_codex == cid_claude)
    else:
        same_ledger = (
            both_ok
            and same_host
            and not cid_codex
            and not cid_claude
            and c_lim is not None and c_lim == a_lim
            and bool(c_exp) and c_exp == a_exp
            and c_rem is not None and c_rem == a_rem
        )
    shared_billing = same_ledger
    raw = next((r for r in live if mapping(r.get("subscription"))), live[0] if live else {})
    sub = mapping(raw.get("subscription"))
    remaining = min((n for r in live if (n := _money(r.get("remaining"))) is not None), default=None)
    limit = _money(sub.get("monthly_limit_usd"))
    used = _money(sub.get("monthly_usage_usd"))
    keys = {key: _usage_fields(data) for key, (data, _) in responses.items()}
    channels = {key: _channel_quota(data, err, secrets) for key, (data, err) in responses.items()}
    totals = {field: sum(key[field] for key in keys.values()) for field in _usage_fields({})}
    for field in ("today_actual_cost", "total_actual_cost"):
        totals[field] = round(totals[field], 4)
    has_vercel = any(r.get("provider_kind") == "vercel" or r.get("planName") == "Vercel AI Gateway" for r in live)
    all_vercel = bool(live) and all(r.get("provider_kind") == "vercel" or r.get("planName") == "Vercel AI Gateway" for r in live)
    vercel_used_vals = [v for r in live if r.get("provider_kind") == "vercel" and (v := _money(r.get("team_total_used_usd"))) is not None]
    if all_vercel and vercel_used_vals:
        team_total_used = round(vercel_used_vals[0], 4) if (same_ledger or len(vercel_used_vals) == 1) else None
    else:
        team_total_used = vercel_used_vals[0] if len(vercel_used_vals) == 1 else None
    used_percent = None
    if not all_vercel:
        if limit is not None and limit > 0 and used is not None:
            used_percent = round(100 * used / limit, 2)
        elif not has_vercel and remaining is not None and remaining + totals["total_actual_cost"] > 0:
            used_percent = round(100 * totals["total_actual_cost"] / (remaining + totals["total_actual_cost"]), 2)
    prev_limit = _money(cache.get("monthly_limit_usd")) if cache else None
    limit_changed = (
        not channel_changed and prev_limit is not None and limit is not None and prev_limit != limit
    )
    if all_vercel:
        provider_name = "Vercel AI Gateway"
    elif shared_billing is False and len(live) == 2 and has_vercel:
        provider_name = "混合通道 (Codex/Claude)"
    else:
        provider_name = _public_text(codex.get("provider_name"), secrets) if responses["codex"][0] else "Sub2API"
    result = {
        "available": bool(live),
        "provider_name": provider_name,
        "plan_name": _public_text(raw.get("planName"), secrets),
        "unit": _public_text(raw.get("unit"), secrets) or "USD",
        "remaining_usd": remaining,
        "monthly_limit_usd": limit,
        "monthly_usage_usd": used,
        "weekly_usage_usd": _money(sub.get("weekly_usage_usd")),
        "daily_usage_usd": _money(sub.get("daily_usage_usd")),
        "team_total_used_usd": team_total_used,
        "used_percent": used_percent,
        "expires_at": _public_text(sub.get("expires_at"), secrets) or None,
        **totals,
        "fetched_at": now,
        "cached": False,
        "stale": False,
        "channel_changed": channel_changed,
        "limit_changed": limit_changed,
        "shared_billing": shared_billing,
        "fingerprints": fingerprints,
        "error": errors or None,
        "keys": keys,
        "channels": channels,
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
