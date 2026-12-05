"""Lightweight Claude Code MCP integration."""

from .__version__ import __version__
from .client import ClaudeCodeClient
from .discovery import find_claude_exe, read_claude_settings
from .git_audit import compute_git_delta, get_git_status_map
from .telemetry import TelemetryStore

__all__ = [
    "__version__", "ClaudeCodeClient", "TelemetryStore", "find_claude_exe",
    "read_claude_settings", "get_git_status_map", "compute_git_delta",
]
