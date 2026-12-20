"""Thin CLI wrapper around agentRelay.bridges.gemini_browser."""

import sys

from agentRelay.bridges.gemini_browser import (
    extract_via_cdp,
    main,
    parse_devtools_port,
    refresh_session,
)

__all__ = ["extract_via_cdp", "main", "parse_devtools_port", "refresh_session"]

if __name__ == "__main__":
    sys.exit(main())
