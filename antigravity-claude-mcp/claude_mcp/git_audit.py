"""Best-effort Git status snapshots and task-local change reporting."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys

from .discovery import redact_secrets


_HASH_LIMIT = 2 * 1024 * 1024
_SENSITIVE_STAT = "[REDACTED] (diff stat omitted for sensitive paths)"


def _git(cwd: str, *args: str) -> bytes | None:
    try:
        result = subprocess.run(
            ["git", "--literal-pathspecs", "-c", "core.fsmonitor=false",
             "-c", "core.quotePath=false", "-C", cwd, *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _root(cwd: str) -> str | None:
    result = _git(cwd, "rev-parse", "--show-toplevel")
    return os.fsdecode(result.removesuffix(b"\n")) if result else None


def _fingerprint(path: Path) -> str:
    try:
        info = path.lstat()
        digest = ""
        if stat.S_ISLNK(info.st_mode):
            digest = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
        elif stat.S_ISREG(info.st_mode) and info.st_size <= _HASH_LIMIT:
            with path.open("rb") as stream:
                digest = hashlib.sha256(stream.read(_HASH_LIMIT + 1)).hexdigest()
        return f"{info.st_mode}:{info.st_size}:{info.st_mtime_ns}:{digest}"
    except (OSError, ValueError):
        return ""


def get_git_status_map(cwd: str) -> dict[str, str] | None:
    """Return repo-relative paths mapped to opaque status/fingerprint strings."""
    root = _root(cwd)
    raw = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all") if root else None
    if raw is None:
        return None
    result = {}
    entries = iter(raw.split(b"\0"))
    for line in entries:
        if len(line) < 4:
            continue
        code = line[:2].decode("ascii", errors="replace")
        path = os.fsdecode(line[3:])
        source = os.fsdecode(next(entries, b"")) if "R" in code or "C" in code else ""
        result[path] = f"{code}\0{source}\0{_fingerprint(Path(root) / path)}"
    return result


def _format_numstat(raw: bytes) -> str:
    if not raw or not raw.endswith(b"\0"):
        return ""
    entries = iter(raw[:-1].split(b"\0"))
    lines = []
    for entry in entries:
        fields = entry.split(b"\t", 2)
        if len(fields) != 3:
            return ""
        adds, dels, path = fields
        # An empty path field introduces two separate NUL-terminated paths.
        raw_paths = (path,) if path else (next(entries, b""), next(entries, b""))
        paths = [os.fsdecode(p) for p in raw_paths]
        if any(not p or redact_secrets(p) != p for p in paths):
            return ""
        if adds == dels == b"-":
            counts = "binary"
        elif adds.isdigit() and dels.isdigit():
            counts = f"+{adds.decode('ascii')} -{dels.decode('ascii')}"
        else:
            return ""
        label = " => ".join(p if p.isprintable() else repr(p) for p in paths)
        lines.append(f"{label} | {counts}")
    return "\n".join(lines)


def compute_git_delta(
    before: dict[str, str] | None, after: dict[str, str] | None, cwd: str,
) -> tuple[list[dict[str, str]], str]:
    if before is None or after is None:
        return [], "(git audit unavailable)"
    changed = []
    tracked = set()
    for path in sorted(before.keys() | after.keys()):
        current = after.get(path)
        if before.get(path) == current:
            continue
        raw_status = current.split("\0", 1)[0] if current is not None else "reverted_or_committed"
        changed.append({"path": redact_secrets(path), "status": redact_secrets(raw_status).strip()})
        if current is not None and raw_status.strip() != "??":
            tracked.add(path)
            fields = current.split("\0", 2)
            if len(fields) == 3 and fields[1]:
                tracked.add(fields[1])
    if not tracked:
        return changed, ""
    # Check raw paths before Git can quote or abbreviate them, including
    # unchanged descendants and rename sources not shown in the file list.
    for snapshot in (before, after):
        for path, state in snapshot.items():
            _, _, source_and_fingerprint = state.partition("\0")
            source = source_and_fingerprint.partition("\0")[0]
            if redact_secrets(path) != path or (source and redact_secrets(source) != source):
                return changed, _SENSITIVE_STAT
    root = _root(cwd)
    if not root:
        return changed, "(git diff-stat unavailable)"
    args = ("diff", "--no-ext-diff", "--no-textconv", "-z", "--numstat")
    paths = ("--", *sorted(tracked))
    unavailable = "(git diff-stat unavailable)"
    if _git(root, "rev-parse", "--verify", "HEAD"):
        scopes = (("HEAD",),)
    else:
        # A failed verification alone could mean a timeout or repository error.
        branch_status = _git(root, "status", "--porcelain=v2", "--branch", "--untracked-files=no")
        if not branch_status or b"# branch.oid (initial)" not in branch_status.split(b"\n"):
            return changed, unavailable
        scopes = (("--cached",), ())
    outputs = []
    for scope in scopes:
        output = _git(root, *args, *scope, *paths)
        if output is None:
            return changed, unavailable
        # A pathspec can include descendants absent from the snapshots.
        if output:
            summary = _format_numstat(output)
            if not summary:
                return changed, ""
            outputs.append(summary)
    diff_stat = "\n".join(outputs)
    return changed, "" if redact_secrets(diff_stat) != diff_stat else diff_stat
