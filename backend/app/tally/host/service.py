"""Host coordination. The planner hand-off is deliberately acyclic."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.base import new_id, utcnow
from app.db.models_tally import TallyRecord
from app.engine.issuance import decide_tier

from ..contracts import AnalysisOptions, Json, Refusal, Request, digest, exact, number, require
from ..tae.analysis import METHODS, analyze
from ..tae.requirements import requirements
from ..tse import aggregate, facts, planning, reader
from ..tsm.binding import Tables
from . import actions, governance, native, records
from .access import Release, authorize, current_sources, identity


@dataclass(frozen=True)
class Planned:
    release: Release
    bound: planning.Bound
    plan: Json

    @property
    def choice(self) -> Json:
        require(self.plan["selected"], "no_path", "没有满足全部必需条件的执行路径。")
        return next(c for c in self.plan["choices"] if c["key"] == self.plan["selected"])


def options_of(q: Request) -> AnalysisOptions:
    return AnalysisOptions.model_validate(q.model_dump(include=set(AnalysisOptions.model_fields)))


def check_enabled(r: Release, operations: set[str]) -> None:
    require(not operations.intersection(r.head.disabled), "operation_disabled",
            "所需操作已暂停。历史结果仍可按原权限阅读。", status=409)


async def prepare(s: AsyncSession, p: Principal, q: Request, *, purpose: str = "explore",
                  pins: dict[str, str] | None = None) -> Planned:
    rel = await authorize(s, p, q.release_id, purpose=purpose)
    d = rel.d
    require(not q.as_of or q.as_of <= utcnow(), "future_cutoff", "不能使用未来的知识时点。")
    bound = planning.bind(d, q, purpose)
    needs = requirements(d.model, q, q.reference is not None)
    check_enabled(rel, {n["operation"] for n in needs})
    meta = {}
    for impl in d.binding.implementations:
        try:
            if isinstance(impl, Tables):
                await governance.check_native(s, impl, publishing=False)
                detail = await reader.describe_tables(s, impl, p, pins=pins)
            else:
                detail = await native.preview(s, bound, impl, p)
            require(governance.pin_metadata(detail) == rel.row.manifest["contracts"]["paths"][impl.key],
                    "binding_drift", "批准的物理来源、字段或清单已变化，请重新审核绑定。")
            meta[impl.key] = detail
        except Refusal as exc:
            meta[impl.key] = {"error": exc.message, "code": exc.code}
    result = planning.plan(bound, needs, meta, context={**rel.context, "principal": digest(
        [identity(p), p.key_id, p.mode, p.role, sorted(p.groups)])})
    return Planned(rel, bound, result)


def reference_of(rel: Release, target: Json, approval: Json | None) -> Json | None:
    if not approval:
        return None
    return {"id": digest([rel.row.id, approval]), "kind": approval["kind"], "approval": approval,
            "parent": {"value": exact(number(approval["value"]))}, "scope": target["scope"], "release": rel.row.id}


def _read_tables(planned: Planned, path: Tables, raw: dict[str, list[Json]]) -> tuple[Json, Json]:
    b, choice = planned.bound, planned.choice
    d, q = b.definition, b.request
    blocks = {k: facts.materialize(d.model, k, link, raw[k], d.binding.calendar,
                                    as_of=q.as_of, windows=b.windows, filters=q.filters, groups=choice["groups"])
              for k, link in path.facts.items()}
    endpoints, materials = {}, {}
    for side, window in b.windows.items():
        rows = {k: v[side] for k, v in blocks.items()}
        endpoints[side] = aggregate.aggregate(d.model, rows, window, choice["groups"])
        materials[side] = {"facts": rows, "clock": window}
    return endpoints, materials


def _scope(planned: Planned) -> str:
    b, choice = planned.bound, planned.choice
    return digest([planned.release.row.id, choice["key"], planning.scope(b.request.filters),
                   {sid: v["domain"] for sid, v in choice["source"]["vector"].items()}])


def store_analysis(s: AsyncSession, p: Principal, planned: Planned, dispatch: actions.Dispatch,
                   points: dict[str, Json], *, run_id: str | None, origin: Json | None = None) -> TallyRecord:
    q, rel = planned.bound.request, planned.release
    target = points["target"]
    ref = points.get("reference") or reference_of(rel, target, planned.bound.approval)
    result = analyze(rel.d.model, options_of(q), target, ref)
    tier = decide_tier(missing_required=result["missing"], missing_expected=[
        c["operation"] for c in result["checks"] if c["state"] != "satisfied"
        and c["operation"] in q.preferred], unmatched=[], strict=True)
    body = {"plan": planned.plan, "request": q.wire(), "analysis": result, "origin": origin or {},
            "endpoints": {k: v["id"] for k, v in points.items()}, "approval": planned.bound.approval, "tier": tier}
    return actions.seal(s, p, rel, dispatch.row, kind="analysis", body=body,
                        parents=[v["id"] for v in points.values()], run_id=run_id)


async def execute(s: AsyncSession, p: Principal, q: Request, *, plan_id: str, key: str, purpose: str = "explore",
                  allow_partial: bool = False, run_id: str | None = None, origin: Json | None = None,
                  pins: dict[str, str] | None = None) -> str:
    intent = digest([q.wire(), purpose, plan_id, allow_partial, run_id, origin, pins])
    kind = (origin or {}).get("kind", "query")
    if prior := await actions.existing(s, p, kind, key, intent):
        return prior
    planned = await prepare(s, p, q, purpose=purpose, pins=pins)
    require(planned.plan["plan_id"] == plan_id, "stale_plan", "发布、输入、权限或快照发生变化，请重新预览。", status=409)
    rel, choice = planned.release, planned.choice
    require(not choice["missing"] or allow_partial, "partial_consent", "部分必需操作缺少材料，请确认是否只取可用结果。")
    selected = next(path for path in rel.d.binding.implementations if path.key == choice["key"])
    vector = choice["source"]["vector"]
    action = await actions.reserve(s, p, rel, kind=kind, purpose=purpose, key=key, intent=intent, vector=vector,
                                   budget={"queries": choice["queries"], "rows": q.row_budget, "timeout_s": q.timeout_s})
    async with actions.dispatch(s, p, action) as work:
        if isinstance(selected, Tables):
            raw, receipts = await reader.read(s, selected.facts, vector, p, periods=planned.bound.periods.values(),
                                              row_budget=q.row_budget, timeout=q.timeout_s, action=action.id,
                                              attempt=action.attempt)
            endpoints, materials = await asyncio.to_thread(_read_tables, planned, selected, raw)
            cost = {"queries": len(receipts), "rows": sum(r["row_count"] for r in receipts)}
        else:
            endpoints, receipts = await native.execute(s, planned.bound, selected, choice, p, action.id,
                                                       parent_run_id=run_id)
            materials = {}
            cost = {"queries": sum(len(r["queries"]) for r in receipts),
                    "rows": sum(qr["row_count"] for r in receipts for qr in r["queries"])}
            require(cost["rows"] <= q.row_budget, "row_budget", "工作流实际返回行数超出批准范围。")
        await current_sources(s, p, vector)
        current = await authorize(s, p, q.release_id, purpose=purpose)
        require(current.head.generation == planned.plan["context"]["generation"], "approval_changed",
                "执行期间启用配置已改变，未提交本次观测。", status=409)
        for side, ep in endpoints.items():
            if kind == "supplement":
                original = await records.original(s, origin["observations"][side])
                first = original.body["endpoint"]
                require(first["scope"] == _scope(planned) and first["window"] == ep["window"]
                        and first["parent"]["value"] == ep["parent"]["value"]
                        and first["parent"]["states"] == ep["parent"]["states"]
                        and first["coverage"] == ep["coverage"], "different_parent",
                        "同版补证未能重建原始观测，未将新材料并入原报。")
            uid = new_id()
            ep.update(id=uid, release=rel.row.id, kind="actual", scope=_scope(planned), side=side,
                      coordinate={"execution": action.id, "attempt": action.attempt, "path": choice["key"],
                                  "side": side, "output": rel.d.model.output, "cell": "parent"})
            body = {"vector": vector, "path": choice["key"], "endpoint": ep, "request": q.wire(),
                    "plan_id": plan_id, "origin": origin or {}}
            if isinstance(selected, Tables):
                body["receipts"] = receipts
            else:
                wf = next(r for r in receipts if r["side"] == side)
                body.update(workflow=wf, receipts=wf["queries"])
            actions.seal(s, p, rel, action, kind="observation", body=body, parents=[], uid=uid,
                         material=materials.get(side), run_id=run_id)
        result = store_analysis(s, p, planned, work, endpoints, run_id=run_id, origin=origin)
        work.finish(result, **cost)
    return result.id


async def verify(s: AsyncSession, p: Principal, uid: str, *, active_run: str | None = None) -> Json:
    """No SQL reruns. Rebuild states from retained effective facts, then check frozen method output."""
    graph = await records.load(s, p, uid, active_run=active_run)
    row = graph[uid]
    data = row.body
    rel = await authorize(s, p, row.release_id, historical=True)
    require(row.kind in {"analysis", "observation"}, "not_observation", "请选择原始观测或分析。")
    verified = []
    for record in graph.values():
        if record.kind != "observation":
            continue
        point = record.body["endpoint"]
        if record.body.get("workflow"):
            receipt = record.body["workflow"]
            path = next(f for f in rel.d.binding.implementations if f.key == record.body["path"])
            require(number(receipt["metric"]["value"]) / path.divisor == number(point["parent"]["value"]),
                    "workflow_mismatch", "原生标量与观测不一致。")
        else:
            original = await records.materials(s, record)
            rebuilt = await asyncio.to_thread(aggregate.aggregate, rel.d.model, original["facts"],
                                               original["clock"], point["groups"])
            require(all(point.get(k) == v for k, v in rebuilt.items()), "state_mismatch", "有效事实与封存状态不符。")
        verified.append({"id": record.id, "coordinate": point["coordinate"], "verified": True})
    if row.kind == "analysis":
        result = data["analysis"]
        replay = METHODS.get(result["edition"])
        require(replay, "method_unavailable", "历史方法未安装，只能查看原件。")
        points = {side: graph[k].body["endpoint"] for side, k in data["endpoints"].items()}
        ref = points.get("reference") or reference_of(rel, points["target"], data["approval"])
        replayed = await asyncio.to_thread(replay, rel.d.model, AnalysisOptions.model_validate(result["options"]),
                                           points["target"], ref)
        require(replayed == result, "analysis_mismatch", "逐项重算与封存分析不一致。")
    return {"id": uid, "verified": True, "endpoints": verified, "edition": data.get("analysis", {}).get("edition"),
            "scope": "sealed_effective_facts", "notices": await records.notices(s, graph)}
