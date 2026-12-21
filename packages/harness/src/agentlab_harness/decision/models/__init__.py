"""企业内置受管决策模型包（纯内核，零 `app.*` 依赖）。"""
from agentlab_harness.decision.models.builtin import (
    get_builtin_model,
    list_builtin_models,
)

__all__ = ["get_builtin_model", "list_builtin_models"]
