"""Bridge package exposing `packages/harness`, `packages/sdk-py`, and `packages/tui` inside `backend/app`."""
from __future__ import annotations

import app.harness_path  # noqa: F401  # Make the monorepo packages available first.

from app.decision import install_platform_decision_ports  # noqa: E402

install_platform_decision_ports()

from agentlab_harness.server import (  # noqa: E402
    dispatch_mcp_harness_tool,
    mcp_harness_tool_definitions,
    router,
)
from agentlab_harness.server.openai_compat import openai_router  # noqa: E402

__all__ = ["dispatch_mcp_harness_tool", "mcp_harness_tool_definitions", "openai_router", "router"]
