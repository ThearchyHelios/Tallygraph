"""AgentLab Full Harness Runtime (`agentlab_harness`).

全功能、可嵌入外部项目的 Agent Harness 框架，面向「数据来源可依；语义、追溯可查」：
- `config`      : 工作区声明式配置（`agentlab.json` 与 `.agentlab/{calibers,catalog,ontology,workflows}` 双向同步）
- `bus`         : 类型化实时事件总线（Pub/Sub + 历史回放 + 本地回调监听）
- `permission`  : 统一 `allow / ask / deny` 权限策略、通配符匹配与跨会话隔离交互门禁
- `diagnostics` : 认知与语义 LSP（7 类目录 SQL 检查、空区间假 0 探测、口径等价证明、数字回指与三档出具自愈）
- `tool`        : 五大领域工具集（数据源、数据目录、口径账本、确定性分析、工作流编排、对象本体与四步归因）
- `agent`       : 多模式主循环（`explore / governed / architect / decision`）与专职核查子 Agent
- `session`     : 持久会话状态机、实时证据台账（`Q / A / M / AT / T`）、压缩、导出导入、分叉续跑与一键固化受管 DAG 工作流
- `snapshot`    : SHA-256 内容寻址封存、标准 RunEvent 原生桥接、事件清单防篡改核验与离线 WebCrypto 验真包
- `webhooks`    : 出站事件 Webhook 注册中心与 HMAC-SHA256 签名重试投递器
- `plugin`      : 自定义 Python/HTTP 工具与生命周期 Hook 中间件扩展机制
- `runtime`     : 顶层嵌入式 `Harness` 门面、`create_harness_app()` 与 `mount_harness()`
- `decision`    : 企业决策智能（DI）7 阶段无头治理内核、有界模拟层、资源预占、TTL/TOCTOU 差量门禁、Shadow 回放与事件触发
- `server` / `cli` : Headless Daemon（REST + SSE + OpenAI 兼容网关 + MCP + A2A）与全功能命令行入口

采用延迟按需导入（PEP 562 `__getattr__`），支持在未安装主平台 `agentlab-backend` 时独立导入运行。
"""
from __future__ import annotations

import importlib
from typing import Any

__version__ = "0.2.0"

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "HarnessBus": ("agentlab_harness.bus", "HarnessBus"),
    "HarnessEvent": ("agentlab_harness.bus", "HarnessEvent"),
    "harness_bus": ("agentlab_harness.bus", "harness_bus"),
    "HarnessConfig": ("agentlab_harness.config", "HarnessConfig"),
    "HarnessModelConfig": ("agentlab_harness.config", "HarnessModelConfig"),
    "WebhookSpec": ("agentlab_harness.config", "WebhookSpec"),
    "DecisionEngine": ("agentlab_harness.decision", "DecisionEngine"),
    "DecisionExecutionRequest": ("agentlab_harness.decision", "DecisionExecutionRequest"),
    "DecisionExecutionResult": ("agentlab_harness.decision", "DecisionExecutionResult"),
    "DecisionMethodRegistry": ("agentlab_harness.decision", "DecisionMethodRegistry"),
    "DecisionOutput": ("agentlab_harness.decision", "DecisionOutput"),
    "DecisionRequest": ("agentlab_harness.decision", "DecisionRequest"),
    "decision_engine": ("agentlab_harness.decision", "decision_engine"),
    "PermissionBroker": ("agentlab_harness.permission", "PermissionBroker"),
    "PermissionDeniedError": ("agentlab_harness.permission", "PermissionDeniedError"),
    "permission_broker": ("agentlab_harness.permission", "permission_broker"),
    "HookRegistry": ("agentlab_harness.plugin", "HookRegistry"),
    "RegisteredTool": ("agentlab_harness.plugin", "RegisteredTool"),
    "ToolRegistry": ("agentlab_harness.plugin", "ToolRegistry"),
    "hook_registry": ("agentlab_harness.plugin", "hook_registry"),
    "tool_registry": ("agentlab_harness.plugin", "tool_registry"),
    "Harness": ("agentlab_harness.runtime", "Harness"),
    "create_harness_app": ("agentlab_harness.runtime", "create_harness_app"),
    "mount_harness": ("agentlab_harness.runtime", "mount_harness"),
    "HarnessSessionManager": ("agentlab_harness.session", "HarnessSessionManager"),
    "session_manager": ("agentlab_harness.session", "session_manager"),
    "WebhookManager": ("agentlab_harness.webhooks", "WebhookManager"),
    "sign_webhook_payload": ("agentlab_harness.webhooks", "sign_webhook_payload"),
    "verify_webhook_signature": ("agentlab_harness.webhooks", "verify_webhook_signature"),
    "webhook_manager": ("agentlab_harness.webhooks", "webhook_manager"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val


__all__ = [
    "__version__",
    *_LAZY_EXPORTS.keys(),
]
