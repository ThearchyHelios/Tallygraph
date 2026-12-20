"""决策求解器包（纯内核，零 `app.*` 依赖）。"""
from __future__ import annotations

from typing import Any

from agentlab_harness.decision.solvers.lp import solve_linear_program
from agentlab_harness.decision.solvers.registry import (
    SOLVER_REGISTRY,
    SolverBundle,
    get_solver,
    list_solvers,
    register_solver,
)


class RemoteSolverAdapter:
    """外部运筹优化微服务适配基类（第 4 阶段将迁入 experimental，此处保留过渡导出）。"""

    def __init__(self, endpoint_url: str, *, timeout_s: float = 30.0, allow_intranet: bool = False) -> None:
        self.endpoint_url = str(endpoint_url or "").strip()
        self.timeout_s = max(1.0, float(timeout_s))
        self.allow_intranet = bool(allow_intranet)

    async def solve(self, facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
        import asyncio
        from urllib.parse import urlparse
        import httpx

        from agentlab_harness._io import pinned_transport_standalone, resolve_safe_url_standalone
        from agentlab_harness.decision.ports import get_decision_ports

        ports = get_decision_ports()
        if ports.net_resolver is not None:
            safe_url, transport = await ports.net_resolver(self.endpoint_url, self.allow_intranet)
        else:
            pins: dict[str, str] = {}
            safe_url, pinned_ip = await asyncio.to_thread(
                resolve_safe_url_standalone, self.endpoint_url, allow_private=self.allow_intranet
            )
            host = (urlparse(safe_url).hostname or "").split("%", 1)[0].strip().lower()
            if host and pinned_ip:
                pins[host] = pinned_ip
            transport = pinned_transport_standalone(pins)

        async with httpx.AsyncClient(
            timeout=self.timeout_s,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            resp = await client.post(
                safe_url,
                json={"facts": facts, "policy": policy, "assumptions": assumptions},
                headers={"Content-Type": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("options"), list):
            raise ValueError("远程求解器返回格式非法：必须包含 `options` 列表")
        return data


__all__ = [
    "RemoteSolverAdapter",
    "SOLVER_REGISTRY",
    "SolverBundle",
    "get_solver",
    "list_solvers",
    "register_solver",
    "solve_linear_program",
]
