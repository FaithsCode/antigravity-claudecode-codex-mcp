"""Locate the Claude CLI and read only allowlisted settings metadata."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit


MODEL_ALIASES = ("sonnet", "opus", "fable", "haiku")
_PACKAGE_EXE = Path("node_modules/@anthropic-ai/claude-code/bin/claude.exe")
_SECRET_KEY = re.compile(r"token|secret|password|credential|api[-_]?key|authorization|^key$", re.I)
_SECRET_VALUE = re.compile(r"\b(?:sk[-_](?:ant[-_])?|gh[pousr]_|github_pat_|AKIA)[a-z0-9_-]{8,}", re.I)
_MODEL_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/@+\-]{0,159}")
_AUTH_KEYS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
_STREAM_TOKEN_END = re.compile(r"(?:sk-ant-[A-Za-z0-9_-]*|(?i:Bearer )[A-Za-z0-9._/~+=-]*)\Z")
_BEARER_BODY = re.compile(r"[A-Za-z0-9._/~+=-]*")
_API_KEY_BODY = re.compile(r"[A-Za-z0-9_-]*")
_TOKEN_SCHEME_LEN = len("Bearer ")  # Both supported schemes are seven characters.
_GENERIC_TOKENS = (
    (re.compile(r"(sk-ant-[A-Za-z0-9_-]{10,})"), _API_KEY_BODY),
    # A Bearer body can consume the letters of a following Bearer scheme.
    (re.compile(r"(?=((?i:Bearer )[A-Za-z0-9._/~+=-]{16,}))"), _BEARER_BODY),
)
_REDACTED = "[REDACTED]"
_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")


def _read_settings(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8-sig") as stream:
        settings = json.load(stream)
    return settings if isinstance(settings, dict) else {}


@lru_cache(maxsize=1)
def _settings_auth_values(path: Path, signature: tuple[int, ...]) -> tuple[str, ...]:
    settings = _read_settings(path)
    return tuple(value for mapping in (settings, settings.get("env")) if isinstance(mapping, dict)
                 for key in _AUTH_KEYS if isinstance(value := mapping.get(key), str) and value.strip())


def _auth_values() -> tuple[str, ...]:
    values = {value for key in _AUTH_KEYS if (value := os.environ.get(key)) and value.strip()}
    try:
        path = Path.home() / ".claude/settings.json"
        info = path.stat()
        values.update(_settings_auth_values(path, (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino)))
    except (OSError, ValueError, RuntimeError):
        pass
    return tuple(sorted(values, key=lambda value: (-len(value), value)))


@lru_cache(maxsize=16)
def _literal_token(value: str) -> re.Pattern[str]:
    return re.compile(f"(?=({re.escape(value)}))")


def redact_secrets(text: str, *, partial: bool = False) -> str:
    """Mask configured credentials before generic tokens, including overlaps."""
    values = _auth_values()
    generic_spans = [match.span(1) for pattern, _ in _GENERIC_TOKENS for match in pattern.finditer(text)]
    return _render_redactions(text, _redaction_spans(text, values, generic_spans, partial=partial))


def redact_payload(value: Any, *, keys: bool = False) -> Any:
    """Redact text leaves before JSON encoding can escape credential characters."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {(redact_secrets(key) if keys else key): redact_payload(item, keys=keys)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact_payload(item, keys=keys) for item in value]
    return value


def strip_watermarks(text: str) -> str:
    return _ZERO_WIDTH.sub("", text)


def _redaction_spans(
    text: str, values: tuple[str, ...], generic_spans: list[tuple[int, int]], *, partial: bool,
) -> list[tuple[int, int]]:
    spans = []
    for value in values:
        if value == _REDACTED:
            continue
        spans.extend(match.span(1) for match in _literal_token(value).finditer(text))
    if partial:
        # A live snapshot can end in the middle of a credential.
        stop = len(text)
        if generic := _STREAM_TOKEN_END.search(text):
            stop = generic.start()
        for prefix in (*values, "sk-ant-", "Bearer "):
            if prefix == _REDACTED:
                continue
            sample = text[-len(prefix):]
            if prefix == "Bearer ":
                sample, prefix = sample.lower(), prefix.lower()
            for size in range(len(sample), len(text) - stop, -1):
                if prefix.startswith(sample[-size:]):
                    stop = len(text) - size
                    break
        if stop < len(text):
            spans.append((stop, len(text)))
    # Generic matches can extend, but never shorten, a literal redaction.
    spans.extend(generic_spans)
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _render_redactions(text: str, spans: list[tuple[int, int]]) -> str:
    parts = []
    cursor = 0
    for start, end in spans:
        parts.extend((text[cursor:start], _REDACTED))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


@dataclass(repr=False)
class StreamBuffer:
    # Keep a contiguous raw suffix for matching. Only discarded text goes into
    # the redacted display prefix, which is never used for future matching.
    raw: str = ""
    _prefix: str = ""
    _leading_mask: int = 0
    _token_body: re.Pattern[str] | None = None

    def _generic_tokens(self, text: str) -> list[tuple[int, int, re.Pattern[str]]]:
        tokens = []
        if self._token_body is not None:
            if match := self._token_body.match(text):
                if match.end():
                    # The original scheme is entirely before the raw suffix.
                    tokens.append((-_TOKEN_SCHEME_LEN, match.end(), self._token_body))
        for pattern, body in _GENERIC_TOKENS:
            tokens.extend((*match.span(1), body) for match in pattern.finditer(text))
        return tokens

    def _spans(
        self, text: str, values: tuple[str, ...], tokens: list[tuple[int, int, re.Pattern[str]]], *, partial: bool,
    ) -> list[tuple[int, int]]:
        spans = [(max(0, start), end) for start, end, _ in tokens]
        if self._leading_mask:
            spans.append((0, self._leading_mask))
        return _redaction_spans(text, values, spans, partial=partial)

    def append(self, chunk: str, raw_limit: int, tail_limit: int) -> None:
        raw_buf = self.raw + chunk
        if len(raw_buf) > raw_limit:
            values = _auth_values()
            longest = max(map(len, values), default=0)
            # This lookbehind preserves every configured prefix still waiting
            # for more input, even when it overlaps a generic token.
            cut = len(raw_buf) - max(raw_limit, longest + tail_limit)
            if cut > 0:
                tokens = self._generic_tokens(raw_buf)
                # Retain both characters and matcher context where a generic
                # credential crosses the cut. Bearer includes the API-key body
                # alphabet, so its continuation covers both if they overlap.
                for start, end, _ in sorted(tokens, key=lambda token: token[0], reverse=True):
                    if start < cut < min(end, start + _TOKEN_SCHEME_LEN):
                        cut = start
                if cut > 0:
                    token_body = None
                    for start, end, body in tokens:
                        if start < cut < end and (token_body is None or body is _BEARER_BODY):
                            token_body = body
                    stable_spans = []
                    prefix_end = cut
                    leading_mask = 0
                    for start, end in self._spans(raw_buf, values, tokens, partial=False):
                        if start >= cut:
                            break
                        if end > cut:
                            # Render this span with the raw suffix so later
                            # matches can still overlap it without two markers.
                            prefix_end = start
                            leading_mask = end - cut
                            break
                        stable_spans.append((start, end))
                    prefix = _render_redactions(raw_buf[:prefix_end], stable_spans)
                    self._prefix = (self._prefix + prefix)[-tail_limit:]
                    self._leading_mask = leading_mask
                    self._token_body = token_body
                    raw_buf = raw_buf[cut:]
        self.raw = raw_buf

    def tail(self, limit: int) -> str:
        values = _auth_values()
        spans = self._spans(self.raw, values, self._generic_tokens(self.raw), partial=True)
        safe = self._prefix + _render_redactions(self.raw, spans)
        display = strip_watermarks(safe)
        if display != safe:
            # Removing watermarks can also expose a match absent in the raw text.
            display = redact_secrets(display, partial=True)
        return display[-limit:]


def find_claude_exe() -> str | None:
    return _discover_claude_exe()[0]


def _discover_claude_exe() -> tuple[str | None, str | None]:
    """Return the executable and its raw override, when the override was used."""
    raw_override = os.environ.get("CLAUDE_BIN", "")
    override = raw_override.strip().strip('"')
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return str(candidate.resolve()), raw_override
        if found := shutil.which(override):
            return found, raw_override
    native = Path.home() / "AppData/Roaming/npm" / _PACKAGE_EXE
    if native.is_file():
        return str(native), None
    if found := shutil.which("claude.exe"):
        return found, None
    for shim in ("claude.ps1", "claude.cmd"):
        if found := shutil.which(shim):
            sibling = Path(found).parent / _PACKAGE_EXE
            if sibling.is_file():
                return str(sibling), None
    return shutil.which("claude"), None


def _secret_values(mapping: dict[str, Any]) -> set[str]:
    values = set()
    pending = [(mapping, False)]
    while pending:
        item, sensitive = pending.pop()
        if isinstance(item, dict):
            pending.extend((v, sensitive or bool(_SECRET_KEY.search(k))) for k, v in item.items())
        elif isinstance(item, list):
            pending.extend((v, sensitive) for v in item)
        elif sensitive and isinstance(item, str) and item.strip():
            values.add(item.strip())
    return values


def _contains_secret(value: str, secrets: set[str]) -> bool:
    return bool(_SECRET_VALUE.search(value)) or any(
        secret == value or (len(secret) >= 4 and secret in value) for secret in secrets
    )


def _safe_url(raw: Any, secrets: set[str]) -> str | None:
    if (not isinstance(raw, str) or redact_secrets(raw) != raw
            or any(c.isspace() or ord(c) < 32 for c in raw)):
        return None
    decoded = unquote(raw)
    if redact_secrets(decoded) != decoded:
        return None
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        if parts.scheme not in {"http", "https"} or not host or "\\" in raw:
            return None
        authority = f"[{host}]" if ":" in host else host
        if parts.port is not None:
            authority += f":{parts.port}"
        url = urlunsplit((parts.scheme, authority, parts.path, "", ""))
    except ValueError:
        return None
    return None if _contains_secret(unquote(url), secrets) else url


def read_claude_settings() -> dict[str, Any]:
    try:
        settings = _read_settings(Path.home() / ".claude/settings.json")
    except (OSError, ValueError, RuntimeError):
        settings = {}
    env = settings.get("env")
    if not isinstance(env, dict):
        env = {}
    secrets = _secret_values(settings) | _secret_values(dict(os.environ))

    def safe_model(raw: Any) -> str | None:
        if isinstance(raw, str):
            if redact_secrets(raw) != raw:
                return None
            value = raw.strip()
            if _MODEL_VALUE.fullmatch(value) and not _contains_secret(value, secrets):
                return value
        return None

    aliases = {}
    for alias in MODEL_ALIASES:
        prefix = f"ANTHROPIC_DEFAULT_{alias.upper()}_MODEL"
        name, model = safe_model(env.get(f"{prefix}_NAME")), safe_model(env.get(prefix))
        if name or model:
            aliases[alias] = {"name": name, "model": model}
    return {
        "base_url": _safe_url(env.get("ANTHROPIC_BASE_URL"), secrets),
        "top_model": safe_model(settings.get("model")),
        "subagent_model": safe_model(env.get("CLAUDE_CODE_SUBAGENT_MODEL")),
        "aliases": aliases,
    }
