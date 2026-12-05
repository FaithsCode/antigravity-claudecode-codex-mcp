"""Zero-dependency official OpenAI Codex MCP server package."""

from codex_mcp.__version__ import __version__
from codex_mcp.client import CodexAppServerClient, _PendingRequest
from codex_mcp.discovery import (
    _extract_windowsapps_root_from_config,
    _parse_version_tuple,
    _query_appx_install_location,
    find_codex_exe,
    read_codex_defaults,
)
from codex_mcp.git_audit import (
    _file_fingerprint,
    _git_root,
    _run_git,
    compute_git_delta,
    get_git_status_map,
)
from codex_mcp.telemetry import TelemetryStore, _normalize_token_usage

__all__ = [
    "__version__",
    "CodexAppServerClient",
    "TelemetryStore",
    "find_codex_exe",
    "read_codex_defaults",
    "get_git_status_map",
    "compute_git_delta",
]
