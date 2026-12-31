"""Adapter for the original publication and fixed-scalar workflow protocols."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, can_read_run
from app.apps import publications
from app.core import artifact_store
from app.data.rls import has_rls_policies
from app.db.models import Artifact, DataSource, Run, Workflow as NativeWorkflow, WorkflowPublication

from ..contracts import Json, Refusal, digest, exact, number, require
from ..tse.planning import Bound, workflow_inputs
from ..tse.reader import Meter, domain, source_identity
from ..tsm.binding import Workflow
from ..tsm.predicates import FLOAT_REMEDY, reject_float


async def publication(session: AsyncSession, p: Workflow, principal: Principal, *, formal: bool) -> Json:
    from app.ledger import querycore

    purpose = querycore.HOST_PURPOSE if formal else querycore.DEFAULT_PURPOSE
    native = await session.get(NativeWorkflow, p.workflow_id, populate_existing=True)
    event = await session.get(WorkflowPublication, p.publication_id)
    require(native and event and event.workflow_id == native.id and event.version == p.version
            and event.manifest == p.manifest, "unknown_event", "无法定位批准的原生发布事件及清单。")
    resolved = await publications.resolve(session, native, version=p.version, purpose=purpose, publication_id=event.id)
    require(resolved and not resolved.row.retired_at and resolved.publication_content
            and not resolved.publication_problems and not resolved.publication_coverage,
            "invalid_publication", "原生发布依据已不可用。")
    try:
        await querycore._require_caliber(session, principal, purpose=purpose, workflow=native, version=p.version)
        content = querycore._verified_manifest(resolved, graph=resolved.row.graph)
        await querycore._judged(session, native, resolved, purpose=purpose, content=content, graph=resolved.row.graph)
    except querycore.QueryCoreRefused as exc:
        raise Refusal("workflow_access", "原生口径授权或发布门禁未通过。", status=403) from exc
    sources, known = querycore.card_sources(resolved.row.graph, p.card_id)
    require(sources and known, "unknown_sources", "工作流不能证明来源与选定卡片的关联。")
    rows = list(await session.scalars(select(DataSource).where(DataSource.name.in_(sources))))
    require(len(rows) == len(sources) and all(r.readonly and r.enabled and r.origin in ("manual", "upload")
                                             and not has_rls_policies(r) for r in rows),
            "workflow_source", "固定口径的来源、只读权限或行权限范围无法核对。")
    return {"publication_id": event.id, "manifest": event.manifest, "graph": event.graph_hash,
            "vector": {s.id: {"name": s.name, "snapshot": s.current_snapshot_id, "source": source_identity(s),
                              "domain": domain(s, principal)} for s in rows}}


async def preview(session: AsyncSession, bound: Bound, p: Workflow, principal: Principal) -> Json:
    from app.ledger import querycore

    formal = bound.purpose != "explore"
    meta = await publication(session, p, principal, formal=formal)
    purpose = querycore.HOST_PURPOSE if formal else querycore.DEFAULT_PURPOSE
    q = bound.request
    by_side = {}
    for side, period in bound.periods.items():
        inputs = workflow_inputs(p, period, q.filters)
        try:
            prepared, _ = await querycore._prepared(
                session, workflow_id=p.workflow_id, card_id=p.card_id, version=p.version, metric_ids=[p.metric_id],
                inputs=inputs, purpose=purpose, actor=principal, budget={"max_queries": q.query_budget},
                timeout_s=q.timeout_s, stages=querycore._Stage(), publication_id=p.publication_id,
                require_all_inputs=True)
        except querycore.QueryCoreRefused as exc:
            raise Refusal("workflow_parameters", "已发布输出无法完整承接日期、筛选或查询预算。") from exc
        require(all(str(prepared.values.get(k)) == str(v) for k, v in inputs.items()),
                "workflow_inputs", "工作流实际解析的参数与请求不一致。")
        by_side[side] = len(prepared.closure.queries)
        require(by_side[side], "missing_queries", "该路径无法提供实际执行的查询依据。")
    return {**meta, "queries": sum(by_side.values()), "queries_by_side": by_side}


async def verify_original(session: AsyncSession, receipt: Json, principal: Principal) -> None:
    run_id = receipt["run_id"]
    run = await session.get(Run, run_id)
    require(receipt["execution_run_id"] == run_id and run and run.status == "succeeded" and await can_read_run(principal, run),
            "run_unavailable", "无权读取这次原生执行或运行未成功。", status=403)
    from app.engine.evidence_reader import read_sealed

    sealed = await read_sealed(run_id)
    require(sealed.trusted, "run_unsealed", "原生执行封存未通过。")
    publication_ref = receipt["publication"]
    origins = [v for _, t, _, v in sealed.events if t == "run.origin" and v.get("service") == "querycore"]
    require(len(origins) == 1 and all(origins[0].get(k) == publication_ref.get(k)
            for k in ("publication_id", "workflow_id", "version", "manifest", "purpose"))
            and origins[0].get("card") == receipt["card"] and origins[0].get("metric_ids") == [receipt["output"]]
            and origins[0].get("trace") == {"tally_action": receipt.get("action_id"), "endpoint": receipt["side"]}
            and all(str(run.input.get(k)) == str(v) for k, v in receipt["inputs"].items()),
            "origin_mismatch", "原生运行的批准事件、输入或输出坐标与所选原件不符。")
    require(sum(1 for _, t, n, _ in sealed.events if t == "node.finished" and n == receipt["card"]) == 1,
            "card_ambiguous", "无法唯一定位工作流口径卡。")
    payload = sealed.payload_of([receipt["card"]])
    metrics = [x for x in (payload or {}).get("metrics", []) if x["id"] == receipt["output"]]
    require(receipt["metric"].get("value_type") in {"integer", "decimal"}, "binary_precision", FLOAT_REMEDY)
    reject_float(receipt["metric"].get("value"))
    if len(metrics) == 1:
        reject_float(metrics[0].get("value"))
    require(len(metrics) == 1 and number(metrics[0].get("value")) == number(receipt["metric"]["value"]),
            "metric_changed", "原始口径卡输出与封存标量不一致。")
    for item in receipt["queries"]:
        owned = await session.get(Artifact, (item["artifact"], run_id))
        require(owned and owned.kind == "query_snapshot" and artifact_store.load(item["artifact"]) is not None,
                "missing_artifact", "所选运行的原始查询工件已不可用。")
        hit = sealed.query_exact(item["artifact"], node_id=item["node_id"], execution_id=item["execution_id"],
                                 attempt=item["attempt"], call_id=item.get("call_id"))
        require(hit and hit.get("source") == item.get("data_source") and hit.get("via") == item.get("via"),
                "coordinate_missing", "查询执行坐标与封存清单不一致。")


async def execute(session: AsyncSession, bound: Bound, p: Workflow, choice: Json, principal: Principal,
                  action_id: str, *, meter: Meter, parent_run_id: str | None = None) -> tuple[Json, list[Json]]:
    from app.ledger import querycore
    from app.tools.datasource import MASK_RESULTS_OPTION

    meta = choice["source"]
    q, m = bound.request, bound.definition.model
    versions = {k: {"snapshot": v["snapshot"], "name": v["name"]}
                for k, v in meta["vector"].items() if v["snapshot"]}
    purpose = querycore.DEFAULT_PURPOSE if bound.purpose == "explore" else querycore.HOST_PURPOSE
    observations, receipts = {}, []
    for side, inputs in choice["inputs"].items():
        ceiling = meta["queries_by_side"][side]
        await meter.begin(side, queries=ceiling, request_hash=digest([p.publication_id, inputs, versions]))
        try:
            outcome = await querycore.execute(
                session, workflow_id=p.workflow_id, card_id=p.card_id, version=p.version, metric_ids=[p.metric_id],
                inputs=inputs, purpose=purpose, actor=principal, budget={"max_queries": ceiling},
                timeout_s=q.timeout_s, publication_id=p.publication_id, require_all_inputs=True,
                trace={"tally_action": action_id, "endpoint": side}, parent_run_id=parent_run_id,
                data_versions=versions, run_options={MASK_RESULTS_OPTION: True})
        except querycore.QueryCoreRefused as exc:
            await meter.received(side, queries=0, rows=0, evidence={"refused": True})
            raise Refusal("native_refused", "原生口径拒绝执行，请核对发布、输入和权限。") from exc
        if outcome.queries and all(r.get("found") and r.get("execution_id") for r in outcome.queries):
            await meter.received(side, queries=len(outcome.queries), rows=sum(r["row_count"] for r in outcome.queries),
                                 evidence={"run_id": outcome.run_id, "ok": outcome.ok,
                                           "executions": [r["execution_id"] for r in outcome.queries]})
        require(outcome.ok and outcome.quality.get("status") == "pass"
                and outcome.publication["publication_id"] == p.publication_id
                and not outcome.parameters["ignored"] and len(outcome.metrics) == 1 and outcome.queries
                and all(not r["truncated"] and r["found"] and r["execution_id"] for r in outcome.queries),
                "workflow_quality", "原生执行未得到完整、可核验的读数。", run_id=outcome.run_id)
        metric = outcome.metrics[0]
        expected = {v["name"]: v["snapshot"] for v in meta["vector"].values()}
        require(all(r["data_source"] in expected and (not expected[r["data_source"]] or
                    r["data_version"] == expected[r["data_source"]]) and not r.get("rebound")
                    and r.get("executed_hash") and r.get("parameters", {}).get("inputs_hash") == r.get("planned_inputs_hash")
                    for r in outcome.queries), "execution_changed", "工作流实际来源、快照或参数与已批准选择不符。")
        reject_float(metric["value"])
        require(metric["value_type"] != "number", "binary_precision", FLOAT_REMEDY)
        require(metric["id"] == p.metric_id and metric.get("unit", "") == m.unit
                and metric["value_type"] in {"integer", "decimal"},
                "workflow_value", "原生标量的输出、单位或精度与批准契约不一致。")
        receipt = {"action_id": action_id, "run_id": outcome.run_id, "execution_run_id": outcome.execution_run_id or outcome.run_id,
                   "queries": list(outcome.queries), "publication": outcome.publication,
                   "quality": outcome.quality, "inputs": inputs, "side": side,
                   "card": p.card_id, "output": p.metric_id, "source": outcome.data, "metric": metric}
        await verify_original(session, receipt, principal)
        receipts.append(receipt)
        observations[side] = {"window": bound.windows[side], "coverage": {"workflow": {"complete": True}},
                              "parent": {"value": exact(number(metric["value"]) / p.divisor)},
                              "parent_origin": "workflow_scalar", "groups": [], "cells": [], "partition": {}}
    return observations, receipts
