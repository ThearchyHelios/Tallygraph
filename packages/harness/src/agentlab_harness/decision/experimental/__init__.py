"""实验性决策扩展子系统（默认关闭，仅在 `AGENTLAB_DECISION_EXPERIMENTAL=1` 时启用）。

隔离尚未接入真实外部执行系统的探索性能力，避免空转子系统占用主路径与主界面：
- `contention`：跨决策资源软预占账本
- `triggers`：事件驱动主动决策触发器
- `policies`：策略版本注册表
- `replay`：历史决策策略回放与自动校准提案
- `writeback`：多步外部能力写回与逆序补偿回滚
- `remote_solver`：远程运筹优化微服务适配器
"""
from __future__ import annotations

import os


def is_experimental_enabled() -> bool:
    return os.environ.get("AGENTLAB_DECISION_EXPERIMENTAL", "").strip().lower() in ("1", "true", "yes", "on")


__all__ = ["is_experimental_enabled"]
