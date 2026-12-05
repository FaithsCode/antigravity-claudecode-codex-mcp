"""Allow launching via `python -m codex_mcp`."""

import sys

from run_server import main

if __name__ == "__main__":
    sys.exit(main())
