"""Bridge package exposing `packages/harness`, `packages/sdk-py`, and `packages/tui` inside `backend/app`."""
from __future__ import annotations

from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _pkg_src in (
    _REPO_ROOT / "packages" / "harness" / "src",
    _REPO_ROOT / "packages" / "sdk-py" / "src",
    _REPO_ROOT / "packages" / "tui" / "src",
):
    _p = str(_pkg_src)
    if _pkg_src.is_dir() and _p not in sys.path:
        sys.path.insert(0, _p)

from app.decision import install_platform_decision_ports  # noqa: E402

install_platform_decision_ports()

from agentlab_harness.server import (  # noqa: E402
    dispatch_mcp_harness_tool,
    mcp_harness_tool_definitions,
    router,
)
from agentlab_harness.server.openai_compat import openai_router  # noqa: E402

__all__ = ["dispatch_mcp_harness_tool", "mcp_harness_tool_definitions", "openai_router", "router"]
