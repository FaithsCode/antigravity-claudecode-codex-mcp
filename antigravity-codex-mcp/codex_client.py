"""Backward-compatible facade re-exporting the modular `codex_mcp` package."""

from __future__ import annotations

import subprocess  # noqa: F401 - kept for backward-compatible test monkeypatching

from codex_mcp import (
    CodexAppServerClient,
    TelemetryStore,
    __version__,
    compute_git_delta,
    find_codex_exe,
    get_git_status_map,
    read_codex_defaults,
)
from codex_mcp.discovery import (
    _extract_windowsapps_root_from_config,
    _parse_version_tuple,
    _query_appx_install_location,
)
from codex_mcp.git_audit import _file_fingerprint, _git_root, _run_git
from codex_mcp.telemetry import _normalize_token_usage

__all__ = [
    "__version__",
    "CodexAppServerClient",
    "TelemetryStore",
    "find_codex_exe",
    "read_codex_defaults",
    "get_git_status_map",
    "compute_git_delta",
]
