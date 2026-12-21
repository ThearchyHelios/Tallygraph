"""内置受管决策模型总表（单一数据源，按行业聚合）。"""
from __future__ import annotations

from agentlab_harness.decision.model import DecisionModel
from agentlab_harness.decision.models.builtin.commerce import builtin_commerce_models
from agentlab_harness.decision.models.builtin.general import builtin_general_models
from agentlab_harness.decision.models.builtin.manufacturing import builtin_manufacturing_models

_MODEL_ALIASES: dict[str, str] = {
    "bp_venue_event_ops": "venue-event-ops",
    "venue_event_ops": "venue-event-ops",
    "bp_saas_pricing_retention": "saas-pricing-retention",
    "saas_pricing_retention": "saas-pricing-retention",
    "bp_channel_budget_alloc": "universal-resource-allocation",
    "channel_budget_alloc": "universal-resource-allocation",
    "bp_service_capacity_sla": "service-capacity-sla",
    "service_capacity_sla": "service-capacity-sla",
}


def list_builtin_models() -> list[DecisionModel]:
    """返回全部 9 套内置受管决策模型（3 通用 + 3 制造供应链 + 3 商业运营）。"""
    return [
        *builtin_general_models(),
        *builtin_manufacturing_models(),
        *builtin_commerce_models(),
    ]


def get_builtin_model(model_id_or_domain: str) -> DecisionModel | None:
    needle = str(model_id_or_domain or "").strip()
    if not needle:
        return None
    base = needle.split("@", 1)[0]
    canonical = _MODEL_ALIASES.get(base, base)
    for m in list_builtin_models():
        if m.model_id == canonical or m.versioned_id == needle or m.decision_domain == needle:
            return m
    return None


__all__ = ["get_builtin_model", "list_builtin_models"]
