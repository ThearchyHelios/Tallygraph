"""Connect the original runner to a pinned semantic plan. No source data in shared event payloads."""
from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, auth_mode, can_read_run, current_principal
from app.db.models import DataSource, Run

from ..contracts import Json, digest, require
from ..tse.request import Request
from ..workflow import Task, draft
from . import records, reports, service
from .access import authorize, identity, manager, resolve_person
from .cutover import enforce_release_cutover


async def from_result(s: AsyncSession, p: Principal, uid: str, report: bool) -> Json:
    manager(p)
    graph = await records.load(s, p, uid)
    row = graph[uid]
    require(row.kind == "analysis" and row.actor_id == identity(p), "analysis_required", "请选择本人的分析。")
    require(not any(n["kind"] != "reviewed" for n in await records.notices(s, graph)),
            "result_changed", "原件已变更，无法生成草稿。")
    rel = await authorize(s, p, row.release_id, purpose="workflow")
    if report:
        await authorize(s, p, row.release_id, purpose="report")
    q = Request.model_validate(row.body["request"])
    plan = await service.prepare(s, p, q, purpose="workflow")
    require(not plan.choice["missing"], "missing_material", "工作流必须覆盖全部必需项。")
    q = q.model_copy(update={"implementation": plan.choice["key"]})
    name = rel.d.model.name
    return {"name": name + " · 归因分析", "description": "TallyGraph · 结果随本次运行封存，按当前权限打开。",
            "graph": draft(q, name=name, report=report, anchor=uid if hasattr(rel.d, "program") else None)}


async def bind_run(s: AsyncSession, spec: Any, starter: str | None, payload: Json, versions: Json) -> Json:
    p = current_principal()
    require(p.mode == auth_mode() and p.via in ("off", "session")
            and (p.mode == "off" or p.verified and p.username == starter),
            "workflow_identity", "语义节点需要当前工作区的发起人身份。后台监控请使用已批准的监控规则。")
    values = dict(payload)
    for node in spec.nodes:
        if node.type == "input":
            for field in node.config.get("fields") or []:
                if values.get(field.get("name")) in (None, ""):
                    values[field.get("name")] = field.get("default")
    tasks = {}
    for node in spec.nodes:
        if node.type != "tally":
            continue
        task = Task.model_validate(node.config["task"])
        binding: Json = {"task": digest(task.wire())}
        if task.action == "query":
            q = task.bind(values)
            await enforce_release_cutover(s, p, q.release_id, surface="canvas_workflow", purpose="workflow")
            plan = await service.prepare(s, p, q, purpose="workflow")
            require(not plan.choice["missing"], "required_material", "语义节点无法覆盖必需项。")
            if task.anchor:
                await service.fixed_points(s, p, plan, task.anchor)
            pins = {}
            for sid, v in plan.choice["source"]["vector"].items():
                if snapshot := v["snapshot"]:
                    src = await s.get(DataSource, sid)
                    require(sid not in versions or versions[sid].get("snapshot") == snapshot,
                            "snapshot_conflict", "同一运行对同一数据源选择了不同快照。")
                    versions.setdefault(sid, {"name": src.name, "snapshot": snapshot})
                    pins[sid] = snapshot
            binding.update(plan=plan.plan["plan_id"], pins=pins, release=q.release_id,
                           request=digest(q.wire()), manifest=plan.release.row.fingerprint)
        tasks[node.id] = binding
    for node in spec.nodes:
        if node.type == "tally" and (points := Task.model_validate(node.config["task"]).sources):
            releases = {tasks[k]["release"] for k in points}
            require(len(releases) == 1, "mixed_reports", "报告需使用同一发布下的结果。")
            release_id = next(iter(releases))
            await enforce_release_cutover(s, p, release_id, surface="weekly_report", purpose="report")
            await authorize(s, p, release_id, purpose="report")
    return {"actor": identity(p), "mode": p.mode, "nodes": tasks}


async def run(s: AsyncSession, task: Task, *, context: Json, state: Json, run_id: str, node: str) -> tuple[Json, Json]:
    binding = context.get("nodes", {}).get(node)
    require(binding and digest(task.wire()) == binding["task"], "task_mismatch",
            "当前节点没有本次运行的有效绑定，或配置已变。请从主图重新发起。")
    p = await resolve_person(s, uid=context["actor"])
    parent = await s.get(Run, run_id, populate_existing=True)
    require(context["mode"] == p.mode and parent and parent.status == "running"
            and parent.options.get("tally") == context and (p.mode == "off" or parent.started_by == p.username)
            and await can_read_run(p, parent), "run_access", "运行、发起主体或授权发生变化。", status=403)
    key = "canvas/" + digest([run_id, node, binding])
    if task.action == "query":
        q = task.bind(state.get("input") or {})
        require(binding["request"] == digest(q.wire()), "changed_input", "日期与发起时输入不一致。")
        await enforce_release_cutover(s, p, q.release_id, surface="canvas_workflow", purpose="workflow")
        uid = await service.execute(s, p, q, purpose="workflow", plan_id=binding["plan"], key=key,
                                    pins=binding["pins"], run_id=run_id, origin={"kind": "workflow", "node": node, "anchor": task.anchor})
    else:
        ids = []
        releases = set()
        for name in task.sources:
            upstream = (state.get("nodes") or {}).get(name)
            require(isinstance(upstream, dict) and upstream.get("record_id"), "source_missing", "上游未提交原件。")
            original = await records.original(s, upstream["record_id"])
            require(original.run_id == run_id and original.kind == "analysis"
                    and original.body.get("origin", {}).get("node") == name and original.actor_id == identity(p),
                    "wrong_source", "所选语义结果不属于本次运行的指定节点。")
            ids.append(original.id)
            releases.add(original.release_id)
        for release_id in releases:
            await enforce_release_cutover(s, p, release_id, surface="canvas_workflow", purpose="workflow")
            await enforce_release_cutover(s, p, release_id, surface="weekly_report", purpose="report")
        uid = await reports.issue(s, p, reports.Issue(points=ids, key=key), active_run=run_id)
    graph = await records.load(s, p, uid, active_run=run_id)
    root = graph[uid]
    require(root.run_id == run_id, "foreign_run", "结果与当前运行不一致。")
    receipt = {"action": root.action_id, "result": uid,
               "records": {k: v.fingerprint for k, v in graph.items() if v.action_id == root.action_id}}
    return {"record_id": uid, "kind": root.kind, "url": f"/tally/records/{uid}", "tier": root.body["tier"]}, receipt


async def output_grade(s: AsyncSession, record_id: str, *, run_id: str, issuer: str, fields: Json) -> Json:
    user = await resolve_person(s, uid=issuer)
    graph = await records.load(s, user, record_id, active_run=run_id)
    row = graph[record_id]
    require(row.actor_id == issuer and row.kind in ("analysis", "report") and row.run_id == run_id,
            "wrong_result", "成果引用的原件不属于本次运行。")
    tier = row.body["tier"]
    require(fields == {"record_id": row.id, "record_url": f"/tally/records/{row.id}", "tier": tier},
            "changed_fields", "语义成果只允许交付原件引用和真实档位。请将其他成果放入独立出口。")
    data = row.body.get("analysis") or row.body["report"]
    return {"tier": tier, "mode": "tally", "calibers": [], "metrics_checked": len(data["claims"]),
            "missing_required": data["missing"], "missing_expected": data.get("limits", []),
            "unmatched_numbers": [], "matched_numbers": 0, "matched": [],
            "gaps": ["请打开原件核对声明限制"] if tier != "formal" else [], "record_id": row.id}
