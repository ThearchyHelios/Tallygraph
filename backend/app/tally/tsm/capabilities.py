"""Operation dependencies are independent of a particular source or UI."""
from __future__ import annotations

from collections.abc import Iterable

from ..v2_contracts.phase3_planning import MetricDagBundle
from .evaluation import Model, ratio_of


def dependencies(model: Model, operation: str, *, bundle: MetricDagBundle | None = None) -> set[str]:
    result = {operation, "C01"}
    if operation in {"C03", "C05", "C06", "C08"}:
        result.add("C02")
    if operation in {"C05", "C06", "C07", "C08"}:
        result.add("C04")
    if operation == "C08":
        # This edition ranks exact global contributions. A future discovery-only
        # method would have a different contract.
        result.add("C06" if ratio_of(model, bundle=bundle) else "C05")
    return result


def restriction(model: Model, operation: str, disabled: Iterable[str] = (), *,
                bundle: MetricDagBundle | None = None) -> str:
    required = dependencies(model, operation, bundle=bundle)
    if denied := sorted(required.difference(model.policy.allowed)):
        return "发布策略未开放所需操作 " + "、".join(denied) + "。"
    if paused := sorted(required.intersection(disabled)):
        return "所需操作 " + "、".join(paused) + " 已暂停，仍可按原权限阅读历史结果。"
    if bundle and "C02" in required and any(
        "C02" not in r.definition.policy.allowed for r in bundle.resolved_releases.values()
    ):
        return "引用指标的发布策略未开放分组。"
    return ""
