"""AgentLab 主平台决策适配层入口：将平台端口实现注入独立决策内核。"""
from __future__ import annotations

from agentlab_harness.decision.ports import DecisionPorts, set_default_decision_ports
from app.decision.adapters import (
    PlatformApprovalPort,
    PlatformCatalogPort,
    PlatformFactSource,
    PlatformJobRunner,
    PlatformLLMPort,
    build_platform_ports,
    platform_net_resolver,
)

_INSTALLED = False


def install_platform_decision_ports(*, force: bool = False) -> DecisionPorts:
    """向 `agentlab_harness.decision` 注册主平台端口实现（幂等）。"""
    global _INSTALLED
    ports = build_platform_ports()
    if force or not _INSTALLED:
        set_default_decision_ports(ports)
        _INSTALLED = True
    return ports


__all__ = [
    "PlatformApprovalPort",
    "PlatformCatalogPort",
    "PlatformFactSource",
    "PlatformJobRunner",
    "PlatformLLMPort",
    "build_platform_ports",
    "install_platform_decision_ports",
    "platform_net_resolver",
]
