"""TSE bind → host supplies TAE requirements → plan. Pure, including candidate rejection."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from ..contracts import Constraint, Json, Period, condition, digest, require
from .request import Request, tree
from ..tsm.binding import Definition, Tables, Workflow
from ..tsm.capabilities import restriction
from .calendar import resolve


def scope(filters: list[Constraint]) -> list[Json]:
    return sorted(({"dimension": c.dimension, "op": c.op, "members": sorted(set(c.members))}
                   for c in filters), key=lambda item: (item["dimension"], item["op"], item["members"]))


@dataclass(frozen=True)
class Bound:
    definition: Definition
    request: Request
    purpose: str
    periods: dict[str, Period]
    windows: dict[str, Json]
    approval: Json | None


def bind(d: Definition, q: Request, purpose: str) -> Bound:
    m, b = d.model, d.binding
    require(purpose in b.uses, "use_denied", "该版本尚未批准用于此次操作。", status=403)
    require(not q.implementation or any(p.key == q.implementation for p in b.implementations),
            "unknown_implementation", "所选路径不属于这一次发布。")
    require(set(q.groups) <= m.dimensions.keys() and all(f.dimension in m.dimensions for f in q.filters),
            "unknown_role", "该版本没有对应的角色或维度。请明确业务范围。")
    if hasattr(d, "program"):
        require(d.program.domains, "untyped_release", "旧学习发布缺少类型约定。请从原定义修订并重新试算。")
        tree(q)
        from ..tsm.knowledge import Test
        from ..tsm.predicates import literals
        for atom in q.filters:
            col = d.program.roles[atom.dimension]
            literals(Test(field=col, op="in", values=atom.members), d.program.domains[col])
    else:
        require(getattr(q, "logic", None) is None, "unsupported_logic", "该历史格式不能承载条件树。")
    for key, dim in m.dimensions.items():
        selected = [set(f.members) for f in q.filters if f.dimension == key and f.op == "in"]
        excluded = {k for f in q.filters if f.dimension == key and f.op == "exclude" for k in f.members}
        require(not dim.required_filter or selected, "missing_scope", f"请先指定{dim.label}。")
        if selected and getattr(q, "logic", None) is None:
            require(set.intersection(*selected) - excluded, "empty_scope", f"{dim.label}的条件互相冲突。")
    ref = q.reference
    periods = {"target": q.period}
    approval = None
    if ref and ref.kind == "actual":
        period = q.period.previous() if ref.previous else ref.period
        require(period and period != q.period, "same_period", "请选择不同的实际参照期间。")
        periods["reference"] = period
    elif ref:
        approved = b.references.get(ref.approved_id)
        require(approved and approved.kind == ref.kind, "unknown_reference", "参照未获本次发布批准。")
        require(approved.period == q.period and scope(approved.filters) == scope(q.filters),
                "reference_scope", "所选参照的期间或适用范围与本次请求不一致。")
        require(not q.as_of or not approved.generated_at or approved.generated_at <= q.as_of,
                "future_reference", "参照产生时间晚于本次可见时点。")
        approval = {"id": ref.approved_id, **approved.wire()}
    if b.valid:
        require(all(b.valid.start <= p.start and p.end <= b.valid.end for p in periods.values()),
                "invalid_period", "有期间超出该绑定的适用范围。")
    return Bound(d, q, purpose, periods, {k: resolve(p, b.calendar) for k, p in periods.items()}, approval)


def workflow_inputs(path: Workflow, period: Period, filters: list[Constraint]) -> Json:
    require(path.end_input or period.days == 1, "daily_only", "该工作流只接受单个业务日。")
    inputs = {**path.inputs, path.start_input: period.start.isoformat()}
    if path.end_input:
        inputs[path.end_input] = (period.end - timedelta(days=int(path.end_inclusive))).isoformat()
    for f in filters:
        param = path.filters.get(f.dimension)
        require(param and param not in inputs and f.op == "in" and len(f.members) == 1,
                "filter_unbound", "工作流无法完整承接这项筛选。")
        inputs[param] = f.members[0]
    return inputs


def capability(bound: Bound, path: Tables | Workflow, op: str, groups: list[str]) -> str:
    """An empty string means eligible for verification, never a claim of observed coverage."""
    m, b = bound.definition.model, bound.definition.binding
    q = bound.request
    if message := restriction(m, op):
        return message
    if op == "C09":
        if not b.evidence or "investigation" not in b.uses:
            return "缺少获批的业务假设、取证来源或调查用途。"
        return "调查须在选定观测、对象与时间后单独授权。"
    if op == "C10":
        return "请基于两份已封存的原报发起跨版求值。"
    if op in ("C04", "C05", "C06", "C07", "C08"):
        if not q.reference:
            return "请先明确唯一参照。"
        if "reference" in bound.periods and q.period.days != bound.periods["reference"].days:
            return "实际期间业务日数不同，不能按等长窗口比较。"
        if op != "C04" and bound.approval:
            return "批准参照仅有总量，不能推断分项构成。"
        if op != "C04" and m.policy.compare == "relative":
            return "相对变化只开放总量比较。"
    if op in ("C01", "C04"):
        return ""
    if isinstance(path, Workflow):
        return "固定工作流只证明精确总值，未提供可合并的基础量。"
    if op == "C03" and any(v.state == "latest" for v in m.measures.values()):
        return "时点状态未获跨成员合并授权。"
    if op in ("C02", "C03", "C05", "C06", "C08"):
        if not groups and op in ("C02", "C05", "C06") and hasattr(bound.definition, "program") and (
            {"C05", "C06"} & set(q.operations)) and m.dimensions:
            # Defer only the partition choice, never a required scope predicate.
            groups = list(m.dimensions)
        if not groups:
            return "请选择要分析的维度。"
        if any(not set(groups) <= f.roles.keys() for f in path.facts.values()):
            return "部分事实没有所选维度，不能把总量摊到明细。"
        if op != "C02" and any(m.dimensions[g].membership != "exclusive" for g in groups):
            return "成员可能重叠，不能证明互斥分区。"
    if op == "C05" and not m.additive(m.output):
        return "当前输出不是可加量。"
    if op == "C06" and not m.ratio:
        return "没有可核对的分子、分母及比率等价依据。"
    if op == "C07" and m.output not in m.formulas:
        return "没有可用的有序公式。"
    if op == "C08" and (len(groups) < 2 or not (m.ratio or m.additive(m.output))):
        return "联合排查需要至少两个维度及可核算的贡献基准。"
    return ""


def candidate(bound: Bound, path: Tables | Workflow, needs: list[Json], source: Json,
              disabled: tuple[str, ...] = ()) -> Json:
    from ..contracts import Refusal

    q = bound.request
    checks, routes = [], []
    error = source.get("error")
    inputs = {}
    if q.implementation and q.implementation != path.key:
        error = "请求已固定其他实现。"
    elif q.source_ids and not set(source.get("vector", {})) <= set(q.source_ids):
        error = "该路径需要使用已选范围以外的数据源，未获准读取。"
    elif isinstance(path, Workflow):
        try:
            require(not q.as_of, "unsupported_as_of", "固定工作流不支持指定知识时点。")
            inputs = {k: workflow_inputs(path, p, q.filters) for k, p in bound.periods.items()}
        except Refusal as exc:
            error = exc.message
    else:
        if q.as_of and not all(link.known_at for link in path.facts.values()):
            error = "部分来源没有知识时点，无法按指定时点复原。"
    for side in bound.periods:
        for fact in path.facts if isinstance(path, Tables) else ["workflow"]:
            for index, f in enumerate(q.filters):
                field = path.filters.get(f.dimension) if isinstance(path, Workflow) else (
                    f.dimension if f.dimension in path.facts[fact].roles else None)
                if not field:
                    error = "有必需条件无法落实到所有基础量，已停止该路径。"
                routes.append({"side": side, "fact": fact, "constraint": f.wire(),
                               **({"leaf": index, "logic": tree(q)} if hasattr(bound.definition, "program") else {}), "applied_to": field,
                               "stage": "input" if isinstance(path, Workflow) else "effective_member"})
            if isinstance(path, Tables):
                for role, members in bound.definition.model.facts[fact].population.items():
                    routes.append({"side": side, "fact": fact, "constraint": {"dimension": role, "members": members,
                                   "op": "in"}, "applied_to": role, "stage": "fixed_population"})
    cost = source.get("queries", 0)
    if cost > q.query_budget:
        error = "所需查询数超过本次预算。"
    for need in needs:
        op = need["operation"]
        problem = error or restriction(bound.definition.model, op, disabled) or capability(bound, path, op, q.groups)
        checks.append(condition(op, "path_materials", "violated" if problem else "unknown",
                                problem or "定义可满足，须用实际执行和原件验证。", subject=path.key,
                                limit="未通过前不出具该项声明"))
    problems = {c["operation"] for c in checks if c["state"] == "violated"}
    missing = [n["operation"] for n in needs if n["operation"] in problems and n["required"]]
    return {"key": path.key, "kind": path.kind, "can_read": "C01" not in problems,
            "missing": missing, "checks": checks, "routes": routes, "inputs": inputs,
            "groups": q.groups if "C02" not in problems else [], "source": source, "queries": cost}


def plan(bound: Bound, needs: list[Json], metadata: dict[str, Json], *, context: Json) -> Json:
    disabled = tuple(context.get("disabled", []))
    choices = [candidate(bound, p, needs, metadata[p.key], disabled) for p in bound.definition.binding.implementations]
    ranked = sorted((c for c in choices if c["can_read"]),
                    key=lambda c: (len(c["missing"]), sum(s["state"] == "violated" for s in c["checks"]),
                                   c["queries"]))
    choice = ranked[0] if ranked else None
    plan_data = {"context": context, "purpose": bound.purpose, "request": bound.request.wire(),
                 "windows": bound.windows, "reference": bound.approval, "needs": needs, "choices": choices,
                 "selected": choice["key"] if choice else None,
                 "status": "blocked" if not choice else "partial" if choice["missing"] else "ready",
                 "steps": ["authorize", "pin_sources", "eligible_revisions", "resolve_facts",
                           "calendar", "scope", "aggregate_per_fact", "align", "evaluate", "seal"]
                 if choice and choice["kind"] == "tables" else ["authorize", "pin_publication", "execute_card", "seal"]}
    return {"plan_id": digest(plan_data), **plan_data}
