"""TallyGraph. The HTTP transport does not calculate claims or select a service identity."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import ConfigDict
from pydantic import Field, StrictInt
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, current_principal
from app.cluster.mutex import lock
from app.db.base import get_session, utcnow
from app.db.models import DataSource, SemanticMetric
from app.db.models_tally import (
    TallyAction, TallyDelivery, TallyDraft, TallyEvent, TallyHead, TallyRecord,
)
from app.db.models_tally_v5 import TallyExchangeRecord
from app.tally.contracts import (
    AnalysisOptions, Contract, Json, Key, Label, Member, Operation, Refusal, Search, require,
)
from app.tally.host import learn_completeness, learn_library, learn_preflight, learn_registration
from app.tally.host import access, blind_acceptance
from app.tally.v2_contracts.phase5_platform import ExchangeFormat, SemanticExchangeEnvelope, compute_exchange_digest
from app.tally.v2_contracts import (
    INVESTIGATION_EDITION_V4, AnalysisGoal, BiTemporalAttributionResult, KnowledgeDiffPreview, MechanismTemplate,
)
from app.tally.v2_contracts.host_storage import RegistrationCommandV2
from app.tally.host import (
    actions, followup, gateway, governance, investigation, monitor, questions, records, reports, service, versions,
)
from app.tally.host import agent, amendments, intent, investigation_v4, learning, probing, revision, trials
from app.tally.v2_contracts.tsm_ir import DefinitionGraph
from app.tally.v2_contracts.tse_plan import ExecutionRequestV2
from app.tally.host.access import (
    KnowledgeInstant, authorize, describe, event, identity, manager, presented_descriptor,
)
from app.tally.tae.search import selection
from app.tally.tsm.binding import Definition
from app.tally.tse.request import Request
from app.tally.tsm.importer import native

router = APIRouter(prefix="/api/tally", tags=["TallyGraph 1.0"])
Session = Annotated[AsyncSession, Depends(get_session)]
Actor = Annotated[Principal, Depends(current_principal)]


OperationKey = Annotated[Member | None, Header(alias="Idempotency-Key")]


def with_key(body, key):
    """Both transports name the same user action. Never silently prefer a competing key."""
    if key is None:
        return body
    require(key.strip() == key and (body.request_id is None or key == body.request_id),
            "request_conflict", "送审操作标识不一致。", status=409)
    return body.model_copy(update={"request_id": key})


class Submit(Contract):
    request_id: Member | None = None
    definition: Definition
    previous: Member | None = None


class Review(Contract):
    step: Literal["model", "binding", "reject"]
    reason: Label
    fingerprint: Member


class Activation(Contract):
    generation: int
    reason: Label
    paused: bool = False
    disabled: list[Operation] = Field(default_factory=list)


class Reanalyze(Contract):
    request: followup.Reuse
    key: Member


class QueryV2(ExecutionRequestV2):
    as_of: KnowledgeInstant | None = None


class QueryInput(Request):
    as_of: KnowledgeInstant | None = None


class QueryExecution(gateway.Execute):
    request: QueryInput


class WatchRule(monitor.Rule):
    request: QueryInput


class WatchRegistration(monitor.Registration):
    rule: WatchRule


class PlanAnalysis(Contract):
    request: QueryV2
    goal: AnalysisGoal
    reuse_record_ids: list[Member] = Field(default_factory=list, max_length=8)


class ExecuteV2(Contract):
    request: QueryV2
    goal: AnalysisGoal | None = None
    reuse_record_ids: list[Member] = Field(default_factory=list, max_length=8)
    search: Search | None = None
    cancellation_budget: StrictInt = Field(default=1, ge=1, le=512)
    key: Member
    plan_id: Member | None = None


class Supplement(Contract):
    options: AnalysisOptions
    plan_id: Member
    key: Member


class Investigation(Contract):
    request: investigation.Inquiry
    plan_id: Member
    key: Member


class Annotation(Contract):
    reason: Label


class VersionRun(Contract):
    request: versions.VersionRequest
    key: Member


class Selection(Contract):
    ids: list[Member] = Field(min_length=1, max_length=100)


@router.get("/catalog")
async def catalog(s: Session, p: Actor, history: bool = False) -> Json:
    result = await gateway.catalog(s, p, history=history)
    visible = []
    for item in result["releases"]:
        if item.get("composite"):
            try:
                rel = await authorize(s, p, item["release_id"], historical=True)
                item = await presented_descriptor(s, p, rel)
            except Refusal:
                # A stale dependency cannot disclose vocabulary or hide unrelated releases.
                continue
        visible.append(item)
    return {**result, "releases": visible}


@router.get("/releases/{uid}")
async def release(uid: str, s: Session, p: Actor) -> Json:
    rel = await authorize(s, p, uid, historical=True)
    public = await presented_descriptor(s, p, rel)
    return {**public, **({"manifest_data": rel.row.manifest} if p.at_least("builder") else {})}


@router.post("/releases/{uid}/activate")
async def activate(uid: str, body: Activation, s: Session, p: Actor) -> Json:
    rel = await governance.activate(s, p, uid, **body.wire())
    return await presented_descriptor(s, p, rel)


@router.get("/sources")
async def sources(s: Session, p: Actor) -> Json:
    manager(p)
    from app.ledger.descriptor import list_calibers

    metrics = await s.scalars(select(SemanticMetric).where(SemanticMetric.status == "enabled")
                              .order_by(SemanticMetric.name))
    dbs = await s.scalars(select(DataSource).where(DataSource.enabled.is_(True), DataSource.readonly.is_(True)))
    return {"metrics": [{"id": m.id, "name": m.name, "key": m.key, "date": m.date_column, "mode": m.calc_mode}
                        for m in metrics],
            "workflows": [{k: c[k] for k in ("workflow_id", "workflow_name", "version", "card", "publication",
                                            "entry_schema", "metrics")} for c in await list_calibers(s)
                          if c.get("publication")],
            "sources": [{"id": db.id, "name": db.name, "kind": db.kind, "snapshot": db.current_snapshot_id,
                         "tables": {k: [{"name": col.get("name"), "type": col.get("type")} for col in v.get("columns", [])]
                                    for k, v in (db.schema_cache or {}).get("tables", {}).items()}}
                        for db in dbs if db.origin in ("manual", "upload")]}


@router.get("/import/metrics/{uid}")
async def import_metric(uid: str, s: Session, p: Actor) -> Json:
    manager(p)
    metric = await s.get(SemanticMetric, uid)
    require(metric and metric.status == "enabled", "metric_not_found", "找不到已启用的指标。")
    db = await s.get(DataSource, metric.source_id)
    require(db and db.enabled and db.readonly, "missing_source", "需要已启用的只读来源。")
    return native(metric, db.kind, owner=p.username or "本地工作区")


@router.get("/schema")
async def model_schema(p: Actor) -> Json:
    manager(p)
    return Definition.model_json_schema()


@router.get("/templates/{uid}")
async def model_template(uid: str, s: Session, p: Actor) -> Json:
    manager(p)
    rel = await authorize(s, p, uid, historical=True)
    if isinstance(rel.d, DefinitionGraph):
        return {"format": rel.d.format, "model": rel.d.wire()}
    if hasattr(rel.d, "program"):
        pg = rel.d.program
        return {"format": rel.row.manifest["format"], "model": rel.d.model.wire(),
                "program": pg.model_dump(mode="json", include={"rule", "fact", "roster", "roles", "domains", "control"})}
    return {"model": rel.d.model.wire()}


@router.post("/impact")
async def preview_impact(body: Definition, s: Session, p: Actor) -> Json:
    return await governance.impact(s, body, p)


async def draft_view(s: AsyncSession, draft: TallyDraft, *, full: bool = True) -> Json:
    rendered = {}
    if full and draft.definition.get("format") == "tallygraph/2":
        definition, population = describe(DefinitionGraph.model_validate(draft.definition))
        rendered.update(rendered_definition=definition, rendered_population=population)
    return {**rendered, "id": draft.id, "author": draft.actor, "created_at": draft.created_at.isoformat(),
            "trust_label": (draft.definition.get("provenance", {}).get("evidence", {}).get("trust_label")
                            or learn_completeness.label("L1")),
            "name": draft.definition.get("model", draft.definition)["name"], "impact": draft.impact, "fingerprint": draft.fingerprint,
            "reviews": await governance.reviews(s, draft.id), "model_revision": draft.model_revision,
            "binding_revision": draft.binding_revision, **({"definition": draft.definition} if full else {})}


@router.post("/drafts")
async def draft(body: Submit, s: Session, p: Actor, key: OperationKey = None) -> Json:
    body = with_key(body, key)
    operation = governance.submission(p, "definition", body)
    row = await governance.submit(s, body.definition, p, expected=body.previous, operation=operation)
    return await draft_view(s, row)


@router.get("/drafts")
async def drafts(s: Session, p: Actor, limit: int = Query(80, ge=1, le=250)) -> Json:
    manager(p)
    rows = await s.scalars(select(TallyDraft).order_by(TallyDraft.created_at.desc()).limit(limit))
    return {"drafts": [await draft_view(s, item, full=False) for item in rows]}


@router.get("/drafts/{uid}")
async def get_draft(uid: str, s: Session, p: Actor) -> Json:
    manager(p)
    row = await s.get(TallyDraft, uid)
    require(row, "missing_draft", "草案不存在。", status=404)
    await governance.approval_copy(s, p, row)
    return await draft_view(s, row)


@router.post("/drafts/{uid}/review")
async def review(uid: str, body: Review, s: Session, p: Actor) -> Json:
    return await governance.review(s, p, uid, **body.wire())


@router.post("/drafts/{uid}/publish")
async def publish(uid: str, s: Session, p: Actor) -> Json:
    rel = await governance.publish(s, p, uid)
    return await presented_descriptor(s, p, rel)


@router.post("/examples/factory")
async def factory(s: Session, p: Actor) -> Json:
    """Explicit administrator action. Never run on server startup or against an existing source."""
    manager(p, admin=True)
    async with lock("tally-example-factory"):
        previous = await s.scalar(select(TallyEvent).where(TallyEvent.kind == "example_factory")
                                  .order_by(TallyEvent.created_at.desc()).limit(1))
        if previous:
            rel = await authorize(s, p, previous.subject_id, historical=True)
            current = await authorize(s, p, rel.head.release_id, historical=True)
            return await presented_descriptor(s, p, current)
        from app.tally.host import example

        definition = example.factory(await example.upload(s, "示例 · 1050", example.production()))
        require(not await s.get(TallyHead, governance.family(definition)), "occupied",
                "示例口径标识已被占用，未替换现有版本。", status=409)
        row = await governance.submit(s, definition, p, expected=None)
        for step in ("model", "binding"):
            await governance.review(s, p, row.id, step=step, fingerprint=row.fingerprint, reason="管理员选用合成工厂示例")
        rel = await governance.publish(s, p, row.id)
        s.add(event(p, rel.row.id, "example_factory"))
        await s.commit()
        return await presented_descriptor(s, p, rel)


@router.post("/resolve")
async def resolve_question(body: questions.Question, s: Session, p: Actor) -> Json:
    return await questions.resolve(s, p, body)


async def _checked_v2(call):
    """Keep invalid internal coordinates out of driver errors and Pydantic input echoes."""
    try:
        return await call
    except (ValueError, OverflowError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise Refusal("invalid_coordinates", "无法核对请求的发布、时间、维度或分析坐标。") from exc


@router.post("/v2/plan-analysis", tags=["TallyGraph 3.0"])
async def plan_analysis(body: PlanAnalysis, s: Session, p: Actor) -> Json:
    return await _checked_v2(service.plan_analysis(s, p, body.request, body.goal,
                                                  reuse_record_ids=body.reuse_record_ids))


@router.post("/v2/discover", tags=["TallyGraph 3.0"])
async def discover(body: ExecuteV2, s: Session, p: Actor) -> Json:
    goal = body.goal or AnalysisGoal(goal="multi_dim_discover", comparing=True, groups=body.request.groups)
    return await _checked_v2(service.execute_v2(
        s, p, body.request, key=body.key, plan_id=body.plan_id, goal=goal, discover=True,
        reuse_record_ids=body.reuse_record_ids, search=body.search, cancellation_budget=body.cancellation_budget))


@router.post("/v2/plan", tags=["TallyGraph 2.0"])
async def plan_v2(body: QueryV2, s: Session, p: Actor) -> Json:
    return await _checked_v2(service.plan_v2(s, p, body))


@router.post("/v2/execute", tags=["TallyGraph 2.0"])
async def execute_v2(body: ExecuteV2, s: Session, p: Actor) -> Json:
    return await _checked_v2(service.execute_v2(
        s, p, body.request, key=body.key, plan_id=body.plan_id, goal=body.goal,
        reuse_record_ids=body.reuse_record_ids, search=body.search, cancellation_budget=body.cancellation_budget))


@router.post("/v2/restate", tags=["TallyGraph 2.2"])
async def restate_bitemporal(body: versions.BiTemporalRequest, s: Session, p: Actor,
                            key: OperationKey = None) -> BiTemporalAttributionResult:
    return await _checked_v2(versions.restate_bitemporal(s, p, body, key=key))


@router.post("/v2/records/{uid}/verify", tags=["TallyGraph 2.0"])
async def verify_v2(uid: str, s: Session, p: Actor) -> Json:
    return await _checked_v2(service.verify_v2(s, p, uid))


@router.post("/v2/investigations/v4", tags=["TallyGraph 4.0"])
async def investigate_v4(body: investigation_v4.InvestigationRequestV4, s: Session, p: Actor) -> Json:
    return await _checked_v2(investigation_v4.investigate_v4(s, p, body))


@router.get("/v2/investigations/v4/{uid}", tags=["TallyGraph 4.0"])
async def investigation_record_v4(uid: str, s: Session, p: Actor) -> Json:
    return await _checked_v2(investigation_v4.get_investigation_v4(s, p, uid))


@router.post("/v2/investigations/v4/{uid}/advance", tags=["TallyGraph 4.0"])
async def advance_investigation_v4(uid: str, body: investigation_v4.AdvanceInvestigationV4,
                                   s: Session, p: Actor) -> Json:
    return await _checked_v2(investigation_v4.advance_investigation_v4(s, p, uid, body))


@router.post("/v2/investigations/v4/{uid}/verify", tags=["TallyGraph 4.0"])
async def verify_investigation_v4(uid: str, s: Session, p: Actor) -> Json:
    return await investigation_v4.verify_investigation_v4(s, p, uid)


@router.get("/v2/amendments", tags=["TallyGraph 4.0"])
async def list_amendments(s: Session, p: Actor) -> Json:
    return {"amendments": await _checked_v2(amendments.list_amendments(s, p))}


@router.post("/v2/amendments/{proposal_id}/preview-diff", tags=["TallyGraph 4.0"])
async def preview_amendment_diff(proposal_id: str, s: Session, p: Actor) -> KnowledgeDiffPreview:
    return await _checked_v2(amendments.preview_amendment_diff(s, p, proposal_id))


@router.post("/v2/amendments/{proposal_id}/submit", tags=["TallyGraph 4.0"])
async def submit_amendment(proposal_id: str, body: amendments.SubmitAmendment, s: Session, p: Actor) -> Json:
    return await _checked_v2(amendments.submit_amendment(s, p, proposal_id, body))


@router.get("/v2/mechanisms", tags=["TallyGraph 4.0"])
async def list_mechanism_templates(s: Session, p: Actor, metric_kind: Key | None = None,
                                   active_preconditions: list[Member] = Query(default_factory=list, max_length=32)) -> Json:
    require(metric_kind or not active_preconditions, "metric_required", "匹配模板时须选择指标类型。")
    items = await _checked_v2(amendments.match_mechanism_templates(s, p, metric_kind, active_preconditions)
                              if metric_kind else amendments.list_mechanism_templates(s, p))
    return {"templates": [item.model_dump(mode="json", exclude={"origin_investigation_id", "approved_by"})
                          for item in items]}


class RegisterTemplate(MechanismTemplate):
    # Compatibility with complete template wires. The host stamps the actual signer and time.
    approved_by: Member = "pending"
    approved_at: KnowledgeInstant = Field(default_factory=utcnow)


@router.post("/v2/mechanisms", tags=["TallyGraph 4.0"])
async def register_mechanism_template(body: RegisterTemplate, s: Session, p: Actor) -> MechanismTemplate:
    return await _checked_v2(amendments.register_mechanism_template(s, p, body))


@router.post("/plan")
async def plan(body: QueryInput, s: Session, p: Actor) -> Json:
    return await gateway.plan(s, p, body)


@router.post("/execute")
async def execute(body: QueryExecution, s: Session, p: Actor) -> Json:
    return await gateway.execute(s, p, body)


@router.get("/records")
async def history(s: Session, p: Actor, limit: int = Query(80, ge=1, le=300), release_id: str | None = None,
                  run_id: str | None = None, kind: str | None = None, before: str | None = None) -> Json:
    actor_id = identity(p)
    delivered = select(TallyDelivery.record_id).where(TallyDelivery.recipient == actor_id)
    query = select(TallyRecord).where(or_(TallyRecord.actor_id == actor_id, TallyRecord.id.in_(delivered)))
    if release_id:
        query = query.where(TallyRecord.release_id == release_id)
    if run_id:
        query = query.where(TallyRecord.run_id == run_id)
    if kind:
        query = query.where(TallyRecord.kind == kind)
    else:
        query = query.where(TallyRecord.kind != "observation")
    if before:
        anchor = await s.get(TallyRecord, before)
        require(anchor and anchor.actor_id == actor_id, "unknown_page", "无法定位历史分页。")
        query = query.where(TallyRecord.created_at < anchor.created_at)
    rows = await s.scalars(query.order_by(TallyRecord.created_at.desc(), TallyRecord.id.desc()).limit(limit))
    result = []
    for row in rows:
        try:
            graph = await records.load(s, p, row.id)
            rel = await authorize(s, p, row.release_id, historical=True)
            data = row.body
            changes = await records.notices(s, graph)
            result.append({"id": row.id, "kind": row.kind, "created_at": row.created_at.isoformat(),
                           **({"edition": INVESTIGATION_EDITION_V4} if data.get("edition") == INVESTIGATION_EDITION_V4 else {}),
                           "release_id": row.release_id, "name": rel.d.name if isinstance(rel.d, DefinitionGraph) else rel.d.model.name, "version": rel.row.version,
                           "period": data.get("endpoint", {}).get("window") or data.get("request", {}).get("period"),
                           "comparison": data.get("analysis", {}).get("comparison"), "purpose": row.purpose,
                           "owned": row.actor_id == actor_id, "updated": any(c["kind"] != "reviewed" for c in changes)})
        except Refusal:
            continue
    return {"records": result}


@router.get("/records/{uid}")
async def read(uid: str, s: Session, p: Actor) -> Json:
    return await records.present(s, p, uid)


@router.get("/records/{uid}/workflow")
async def workflow_draft(uid: str, s: Session, p: Actor, report: bool = False) -> Json:
    from app.tally.host.canvas import from_result

    return await from_result(s, p, uid, report)


@router.post("/records/{uid}/verify")
async def verify(uid: str, s: Session, p: Actor) -> Json:
    return await gateway.verify(s, p, uid)


@router.post("/reanalyze")
async def reanalyze(body: Reanalyze, s: Session, p: Actor) -> Json:
    return await records.present(s, p, await followup.reanalyze(s, p, body.request, body.key))


@router.post("/records/{uid}/supplement/plan")
async def plan_supplement(uid: str, body: AnalysisOptions, s: Session, p: Actor) -> Json:
    planned, _, _ = await followup.supplement_plan(s, p, uid, body)
    return records.public_plan(planned.plan, builder=p.at_least("builder"), definition=planned.release.d)


@router.post("/records/{uid}/supplement")
async def supplement(uid: str, body: Supplement, s: Session, p: Actor) -> Json:
    planned, pins, origin = await followup.supplement_plan(s, p, uid, body.options)
    result = await service.execute(s, p, planned.bound.request, plan_id=body.plan_id,
                                   pins=pins, origin=origin, key=body.key)
    return await records.present(s, p, result)


@router.post("/records/{uid}/overlap")
async def overlap(uid: str, body: Selection, s: Session, p: Actor) -> Json:
    from app.tally import editions
    graph = await records.load(s, p, uid)
    row = graph[uid]
    await records.ensure_usable(s, graph, {"C08"})
    editions.check(row.body)
    service.check_enabled(await authorize(s, p, row.release_id, purpose="explore"), {"C08"})
    views = row.body.get("analysis", {}).get("views", {})
    require("C08" in views, "missing_search", "此次分析没有联合排查结果。")
    table = views.get("C05") or views.get("C06") or views["C08"]["basis_table"]
    return selection(views["C08"], body.ids, table)


@router.get("/records/{uid}/investigations")
async def leads(uid: str, s: Session, p: Actor) -> Json:
    return await investigation.leads(s, p, uid)


@router.post("/investigations/plan")
async def plan_investigation(body: investigation.Inquiry, s: Session, p: Actor) -> Json:
    proposal = await investigation.plan(s, p, body)
    proposal["queries"] = proposal["source"]["queries"]
    if not p.at_least("builder"):
        proposal.pop("source")
    return proposal


@router.post("/investigations")
async def investigate(body: Investigation, s: Session, p: Actor) -> Json:
    uid = await investigation.investigate(s, p, body.request, plan_id=body.plan_id, key=body.key)
    return await records.present(s, p, uid)


@router.post("/investigations/{uid}/review")
async def annotate(uid: str, body: Annotation, s: Session, p: Actor) -> Json:
    return await investigation.annotate(s, p, uid, body.reason)


@router.post("/versions")
async def cross_version(body: VersionRun, s: Session, p: Actor) -> Json:
    uid = await versions.run(s, p, body.request, body.key)
    return await records.present(s, p, uid)


@router.get("/actions")
async def action_history(s: Session, p: Actor, limit: int = Query(50, ge=1, le=200)) -> Json:
    query = select(TallyAction).where(TallyAction.actor_id == identity(p)).order_by(
        TallyAction.created_at.desc()).limit(limit)
    return {"actions": [{"id": a.id, "kind": a.kind, "state": a.state, "purpose": a.purpose,
                         "reserved": a.reserved, "consumed": a.consumed, "attempt": a.attempt,
                         "failure": {k: v for k, v in a.failure.items() if k in ("code", "message")},
                         "result": a.result_id, "expires_at": a.expires_at.isoformat(),
                         "created_at": a.created_at.isoformat()}
                        for a in await s.scalars(query)]}


@router.post("/reports")
async def report(body: reports.Issue, s: Session, p: Actor) -> Json:
    return await records.present(s, p, await reports.issue(s, p, body))


@router.post("/reports/{uid}/deliver")
async def deliver(uid: str, body: reports.Delivery, s: Session, p: Actor) -> Json:
    return await reports.deliver(s, p, uid, body)


@router.get("/deliveries")
async def deliveries(s: Session, p: Actor, limit: int = Query(80, ge=1, le=200)) -> Json:
    return {"deliveries": await reports.deliveries(s, p, limit)}


@router.post("/records/{uid}/correct")
async def correct(uid: str, body: reports.Change, s: Session, p: Actor) -> Json:
    return await reports.correct(s, p, uid, body)


@router.post("/actions/{uid}/settle")
async def settle(uid: str, body: Annotation, s: Session, p: Actor) -> Json:
    return await actions.settle(s, p, uid, body.reason)


@router.post("/watches/preview")
async def monitor_preview(body: WatchRule, s: Session, p: Actor) -> Json:
    return await monitor.preview(s, p, body)


@router.post("/watches")
async def register_watch(body: WatchRegistration, s: Session, p: Actor) -> Json:
    return await monitor.register(s, p, body)


@router.get("/watches")
async def watches(s: Session, p: Actor) -> Json:
    from app.scheduler import scheduler_enabled

    return {"watches": await monitor.list_watches(s, p), "scheduler": scheduler_enabled()}


@router.get("/watches/{uid}")
async def watch(uid: str, s: Session, p: Actor) -> Json:
    return (await monitor.list_watches(s, p, uid))[0]


@router.post("/watches/{uid}/control")
async def control_watch(uid: str, body: monitor.Control, s: Session, p: Actor) -> Json:
    return await monitor.control(s, p, uid, body)


@router.post("/watches/{uid}/run")
async def run_watch(uid: str, s: Session, p: Actor) -> Json:
    row = await monitor.owned(s, p, uid)
    revision = row.revision
    await s.commit()
    done = await monitor.run_one(uid, revision)
    require(done, "not_due", "当前没有已到期且可执行的窗口。", status=409)
    return done


@router.post("/signals/{uid}/handle")
async def handle_signal(uid: str, body: monitor.Handling, s: Session, p: Actor) -> Json:
    return await monitor.handle(s, p, uid, body)


@router.get("/learning")
async def learning_index(s: Session, p: Actor) -> Json:
    manager(p)
    from app.db.models_tally import TallyStudy

    tasks = await s.scalars(select(TallyStudy).where(TallyStudy.actor_id == identity(p))
                            .order_by(TallyStudy.updated_at.desc()).limit(50))
    visible = []
    for task in tasks:
        try:
            await learning.check_scope(s, p, task.state)
        except Refusal:
            continue
        visible.append({"id": task.id, "name": (task.state.get("proposal") or {}).get("name", "待澄清"),
                        "revision": task.revision})
    return {"providers": await agent.choices(s), "tasks": visible,
            "actions": await learning.learning_turn.actions(s, p)}


@router.post("/learning/preflight")
async def preflight_learning(body: learn_preflight.Request, p: Actor) -> Json:
    """Inspect supplied inputs only. Never load a task or change its state."""
    manager(p)
    return learn_preflight.inspect(body)


@router.post("/learning")
async def start_learning(s: Session, p: Actor, body: learning.Begin) -> Json:
    return await trials.project_study(s, p, await learning.begin(s, p, body))


@router.post("/learning/manual")
async def start_manual_study(s: Session, p: Actor, body: learning.ManualStudy) -> Json:
    return await trials.project_study(s, p, await learning.begin_manual(s, p, body))


@router.get("/learning/{uid}")
async def get_learning(uid: str, s: Session, p: Actor) -> Json:
    task = await learning.study(s, p, uid)
    return await trials.project_study(s, p, learning.view(task), task)


@router.post("/learning/{uid}/reuse")
async def reuse_registration(uid: str, s: Session, p: Actor, body: learn_library.Reuse) -> Json:
    return await trials.project_study(s, p, await learn_library.reuse(s, p, uid, body))


@router.post("/learning/{uid}/answer")
async def respond_learning(uid: str, s: Session, p: Actor, body: learning.Continue) -> Json:
    if body.selection:
        task = await learning.study(s, p, uid)
        if trials.has_formula(task.state.get("proposal")):
            return await trials.project_study(s, p, await trials.composite_turn(s, p, task, body))
    return await trials.project_study(s, p, await learning.respond(s, p, uid, body))



@router.post("/learning/{uid}/review-packet")
async def build_review_packet(uid: str, body: learn_registration.PacketRequest, s: Session, p: Actor) -> learn_registration.ReviewPacketV2:
    return await learn_registration.build_review_packet(s, p, uid, body)


@router.post("/learning/{uid}/register-v2")
async def register_v2(uid: str, body: RegistrationCommandV2, s: Session, p: Actor) -> Json:
    require(uid == body.study_id, "wrong_study", "审核包与指定任务不符。")
    return await trials.project_study(s, p, await learn_registration.register_v2(s, p, body))


@router.post("/learning/{uid}/trial")
async def trial_rule(uid: str, body: trials.Trial, s: Session, p: Actor) -> Json:
    return await trials.project_study(s, p, await trials.trial(s, p, uid, body))


@router.post("/learning/{uid}/impact")
async def learned_impact(uid: str, body: trials.Decision, s: Session, p: Actor) -> Json:
    return await trials.decide(s, p, uid, body, preview=True)


@router.post("/learning/{uid}/draft")
async def learned_draft(uid: str, body: trials.Decision, s: Session, p: Actor, key: OperationKey = None) -> Json:
    body = with_key(body, key)
    return await draft_view(s, await trials.decide(s, p, uid, body))



@router.get("/models")
async def semantic_models(s: Session, p: Actor) -> Json:
    identity(p)
    return {"providers": await agent.choices(s)}


@router.post("/understand")
async def interpret_question(body: intent.Question, s: Session, p: Actor) -> Json:
    return await intent.understand(s, p, body)



@router.get("/records/{uid}/probe")
async def probe_context(uid: str, s: Session, p: Actor) -> Json:
    return (await probing.inspect(s, p, uid))[0]


@router.post("/records/{uid}/probe")
async def probe_record(uid: str, body: probing.ProbeRequest, s: Session, p: Actor) -> Json:
    return await probing.run(s, p, uid, body)



@router.get("/records/{uid}/probe/verify")
async def verify_probes(uid: str, s: Session, p: Actor) -> Json:
    return await probing.verify(s, p, uid)



@router.post("/releases/{uid}/revise")
async def revise_learned(uid: str, body: revision.Revise, s: Session, p: Actor) -> Json:
    return await trials.project_study(s, p, await revision.fork(s, p, uid, body))


@router.post("/records/{uid}/restate")
async def restate_learned(uid: str, body: revision.Restatement, s: Session, p: Actor) -> Json:
    return await revision.restate(s, p, uid, body)


# Phase 5. Resolve the three independent services only when their routes are used.
def _p5_cutover():
    from app.tally.host import cutover

    return cutover


def _p5_platform():
    from app.tally.host import platform_v5

    return platform_v5


def _p5_exchange():
    from app.tally.tsm import exchange_v5

    return exchange_v5


async def _p5_actor(s: Session, p: Actor) -> Principal:
    with s.no_autoflush:
        await access.validate_actor(s, p)
    return p


PlatformActor = Annotated[Principal, Depends(_p5_actor)]


async def _p5_manager(p: PlatformActor) -> Principal:
    access.manager(p)
    return p


PlatformManager = Annotated[Principal, Depends(_p5_manager)]


@router.get("/v2/platform/cutover", tags=["TallyGraph 5.0"])
async def list_cutover_routes(s: Session, p: PlatformActor, tenant_id: Key | None = None,
                              space_id: Key | None = None) -> Json:
    routes = await _p5_cutover().list_cutover_routes(s, p, tenant_id=tenant_id, space_id=space_id)
    return {"routes": routes}


@router.post("/v2/platform/cutover", tags=["TallyGraph 5.0"])
async def set_cutover_route(body: Json, s: Session, p: PlatformManager) -> Json:
    return await _checked_v2(_p5_cutover().set_cutover_route(s, p, body))


@router.post("/v2/platform/cutover/resolve", tags=["TallyGraph 5.0"])
async def resolve_cutover_route(body: Json, s: Session, p: PlatformActor) -> Json:
    return await _checked_v2(_p5_cutover().resolve_cutover_route(s, p, body))


@router.post("/v2/platform/cutover/rollback", tags=["TallyGraph 5.0"])
async def rollback_cutover_route(body: Json, s: Session, p: PlatformManager) -> Json:
    return await _checked_v2(_p5_cutover().rollback_cutover_route(s, p, body))


@router.get("/v2/platform/tenants/policies", tags=["TallyGraph 5.0"])
async def list_tenant_policies(s: Session, p: PlatformActor, tenant_id: Key | None = None,
                               space_id: Key | None = None) -> Json:
    tenant_id = blind_acceptance.session_tenant(s, tenant_id)
    policies = await _p5_platform().list_tenant_policies(s, p, tenant_id=tenant_id, space_id=space_id)
    return {"policies": policies}


@router.post("/v2/platform/tenants/policies", tags=["TallyGraph 5.0"])
async def upsert_tenant_policy(body: Json, s: Session, p: PlatformManager) -> Json:
    blind_acceptance.session_tenant(s, body.get("tenant_id"))
    return await _checked_v2(_p5_platform().upsert_tenant_policy(s, p, body))


@router.post("/v2/platform/tenants/quota-check", tags=["TallyGraph 5.0"])
async def check_tenant_quota(body: Json, s: Session, p: PlatformActor) -> Json:
    blind_acceptance.session_tenant(s, body.get("tenant_id"))
    return await _checked_v2(_p5_platform().check_tenant_quota(s, p, body))


@router.post("/v2/platform/jobs/reserve", tags=["TallyGraph 5.0"])
async def reserve_platform_job(body: Json, s: Session, p: PlatformManager) -> Json:
    blind_acceptance.session_tenant(s, body.get("tenant_id"))
    return await _checked_v2(_p5_platform().reserve_platform_job(s, p, body))


@router.post("/v2/platform/jobs/{job_id}/cancel", tags=["TallyGraph 5.0"])
async def cancel_platform_job(job_id: Key, body: Json, s: Session, p: PlatformManager) -> Json:
    blind_acceptance.session_tenant(s, body.get("tenant_id"))
    return await _checked_v2(_p5_platform().cancel_platform_job(s, p, job_id, body))


@router.get("/v2/platform/audit", tags=["TallyGraph 5.0"])
async def list_platform_audit(s: Session, p: PlatformActor, tenant_id: Key, space_id: Key,
                              limit: int = Query(100, ge=1, le=200)) -> Json:
    blind_acceptance.session_tenant(s, tenant_id)
    events = await _p5_platform().list_platform_audit(s, p, tenant_id=tenant_id, space_id=space_id, limit=limit)
    return {"events": events}


class ExchangeRequest(Contract):
    # External payload keys, including whitespace, must survive transport verbatim.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    exchange_id: Key
    tenant_id: Key
    space_id: Key
    format: ExchangeFormat


class ExportExchange(ExchangeRequest):
    definition: Json


class ImportExchange(ExchangeRequest):
    payload: Json


def _screen_exchange(envelope: SemanticExchangeEnvelope) -> None:
    def text_fields(value):
        if isinstance(value, dict):
            for key, child in value.items():
                yield key + "="
                yield from text_fields(child)
        elif isinstance(value, list):
            for child in value:
                yield from text_fields(child)
        elif isinstance(value, str):
            yield value

    access.check_labels((), text_fields(envelope.payload))
    access.check_labels((), [envelope.format_version] +
                        [text for loss in envelope.losses for text in (loss.element_path, loss.feature, loss.reason)])


async def _save_exchange(s: AsyncSession, p: Principal, request: ExportExchange | ImportExchange) -> Json:
    await blind_acceptance.require_scope(s, p, request.tenant_id, request.space_id)
    adapter = _p5_exchange()
    options = dict(exchange_id=request.exchange_id, tenant_id=request.tenant_id, space_id=request.space_id)
    try:
        if isinstance(request, ExportExchange):
            direction = "export"
            result = adapter.export_semantic_definition(request.format, request.definition, **options)
        else:
            direction = "import"
            result = adapter.import_semantic_payload(request.format, request.payload, **options)
        envelope = SemanticExchangeEnvelope.model_validate(result)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise Refusal("invalid_exchange", "无法核对交换格式或定义。") from exc
    require(envelope.format == request.format and envelope.direction == direction and not envelope.auto_published
            and all(getattr(envelope, key) == value for key, value in options.items()),
            "exchange_mismatch", "语义交换归属或治理状态不匹配。", status=409)
    _screen_exchange(envelope)
    s.add(TallyExchangeRecord(
        **options, format=request.format, actor_id=identity(p), direction=direction, equivalence=envelope.equivalence,
        executable_in_tse=envelope.executable_in_tse, source_definition_digest=envelope.source_definition_digest,
        body=envelope.wire(), envelope_digest=envelope.envelope_digest,
    ))
    try:
        await s.commit()
    except IntegrityError as exc:
        await s.rollback()
        raise Refusal("exchange_conflict", "语义交换编号已存在。", status=409) from exc
    return envelope.wire()


@router.post("/v2/exchange/export", tags=["TallyGraph 5.0"])
async def export_semantic_exchange(body: ExportExchange, s: Session, p: PlatformManager) -> Json:
    return await _save_exchange(s, p, body)


@router.post("/v2/exchange/import", tags=["TallyGraph 5.0"])
async def import_semantic_exchange(body: ImportExchange, s: Session, p: PlatformManager) -> Json:
    return await _save_exchange(s, p, body)


def _exchange_mismatch() -> Refusal:
    return Refusal("exchange_mismatch", "语义交换信封或摘要不一致。", status=409)


def _verify_exchange(raw: Json, row: TallyExchangeRecord | None = None) -> SemanticExchangeEnvelope:
    try:
        envelope = SemanticExchangeEnvelope.model_validate(raw)
        if compute_exchange_digest(raw) != envelope.envelope_digest:
            raise ValueError
        if row is not None and any(getattr(row, key) != getattr(envelope, key) for key in (
            "exchange_id", "tenant_id", "space_id", "format", "direction", "equivalence", "executable_in_tse",
            "source_definition_digest", "envelope_digest",
        )):
            raise ValueError
        if _p5_exchange().verify_exchange_offline(envelope) != envelope:
            raise ValueError
        _screen_exchange(envelope)
        return envelope
    except (Refusal, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise _exchange_mismatch() from exc


@router.post("/v2/exchange/verify", tags=["TallyGraph 5.0"])
async def verify_semantic_exchange(body: Json, s: Session, p: PlatformActor) -> Json:
    if set(body) == {"exchange_id"}:
        require(isinstance(body["exchange_id"], str), "invalid_exchange", "请提供交换编号。")
        stmt = blind_acceptance.artifact_query(s, TallyExchangeRecord, None, None)
        stmt = stmt.where(TallyExchangeRecord.exchange_id == body["exchange_id"])
        match = (await blind_acceptance.read_artifacts(s, stmt, _exchange_mismatch())).one_or_none()
        require(match and match[0].exchange_id == body["exchange_id"]
                and blind_acceptance.scope_allows(p, match[1], owner=match[0].actor_id),
                "exchange_not_found", "找不到可访问的语义交换。", status=404)
        envelope = _verify_exchange(match[0].body, match[0])
    else:
        envelope = _verify_exchange(body["envelope"] if set(body) == {"envelope"} else body)
        await blind_acceptance.require_scope(s, p, envelope.tenant_id, envelope.space_id)
    return {"verified": True, "scope": "offline", "exchange_id": envelope.exchange_id,
            "envelope_digest": envelope.envelope_digest, "auto_published": envelope.auto_published}


def _exchange_physical_names(payload: Json) -> set[str]:
    """Imported traces and exports retain physical references even after a source is retired."""
    source = (json.loads(payload["source_payload_json"]) if "source_payload_json" in payload
              else payload.get("source_payload", payload))
    if not isinstance(source, dict):
        raise ValueError("Invalid exchange source")

    def rows(value):
        return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()

    references = []
    for model in (*rows(source.get("models")), *rows(source.get("semantic_models"))):
        references.extend((model.get("sourceId"), model.get("model")))
        for field in ("tableReference", "node_relation"):
            relation = model.get(field)
            if isinstance(relation, dict):
                references.extend(relation.values())
        for field in ("columns", "entities", "dimensions", "measures"):
            expr = "expression" if field == "columns" else "expr"
            references.extend(col.get(expr, col.get("name")) for col in rows(model.get(field)))
    names = {part for ref in references if isinstance(ref, str) for part in ref.split(".")}
    companion = source.get("tsm")
    if isinstance(companion, dict) and "definition" in companion:
        names.update(access._physical_names(DefinitionGraph.model_validate(companion["definition"])))
    return names


def _exchange_preview(envelope: SemanticExchangeEnvelope, catalog: set[str]) -> Json:
    record = envelope.model_dump(mode="json", exclude={"payload"})
    if not envelope.losses:
        return record
    try:
        private = catalog | _exchange_physical_names(envelope.payload)
    except (ValueError, TypeError, KeyError):
        # Unsupported definitions can still be sealed. Only show structural paths in that case.
        private = None
    for index, loss in enumerate(record["losses"]):
        if private is not None:
            try:
                access.check_labels(private, [loss["element_path"]])
                continue
            except Refusal:
                pass
        loss["element_path"] = f"losses[{index}]"
    return record


@router.get("/v2/exchange/records", tags=["TallyGraph 5.0"])
async def list_exchange_records(s: Session, p: PlatformActor, tenant_id: Key | None = None,
                                space_id: Key | None = None) -> Json:
    if tenant_id is not None and space_id is not None:
        await blind_acceptance.require_scope(s, p, tenant_id, space_id)
    stmt = blind_acceptance.artifact_query(s, TallyExchangeRecord, tenant_id, space_id)
    rows = await blind_acceptance.read_artifacts(s, stmt, _exchange_mismatch())
    envelopes = [_verify_exchange(row.body, row) for row, policy in rows
                 if blind_acceptance.scope_allows(p, policy, owner=row.actor_id)]
    # A public alias can collide with a different source or a later catalog entry.
    identifiers = set()
    if any(envelope.losses for envelope in envelopes):
        for source_id, schema in await s.execute(select(DataSource.id, DataSource.schema_cache)):
            identifiers.add(source_id)
            tables = (schema or {}).get("tables", {})
            identifiers.update(tables)
            for table in tables.values():
                identifiers.update(column["name"] for column in table.get("columns", ()))
    return {"records": [_exchange_preview(envelope, identifiers) for envelope in envelopes]}


_P5_REPO_ROOT = Path(__file__).resolve().parents[3]


@router.post("/v2/blind-acceptance/snapshot", tags=["TallyGraph 5.0"])
async def snapshot_frozen_core(body: Json, p: PlatformManager) -> Json:
    require(set(body) <= {"git_commit", "core_roots"} and "git_commit" in body,
            "invalid_core_snapshot", "只能指定提交版本和仓库内的冻结路径。")
    manifest = await run_in_threadpool(
        blind_acceptance.FrozenCoreBlindRunner().snapshot_frozen_core, str(_P5_REPO_ROOT),
        git_commit=body["git_commit"], core_roots=body.get("core_roots", ["backend/app/tally"]),
    )
    return manifest.wire()


@router.post("/v2/blind-acceptance/receipts", tags=["TallyGraph 5.0"])
async def save_blind_receipt(body: Json, s: Session, p: Actor) -> Json:
    return await blind_acceptance.save_blind_receipt(s, p, body)


@router.get("/v2/blind-acceptance/receipts", tags=["TallyGraph 5.0"])
async def list_blind_receipts(s: Session, p: Actor, tenant_id: Key | None = None,
                              space_id: Key | None = None) -> Json:
    return {"receipts": await blind_acceptance.list_blind_receipts(s, p, tenant_id=tenant_id, space_id=space_id)}


@router.post("/v2/blind-acceptance/receipts/{receipt_id}/verify", tags=["TallyGraph 5.0"])
async def verify_blind_receipt(receipt_id: Key, s: Session, p: Actor) -> Json:
    return await blind_acceptance.verify_stored_blind_receipt_offline(s, p, receipt_id)


def _batch_modeling():
    from app.tally.host import batch_modeling

    return batch_modeling


@router.get("/v2/batch-modeling/catalog", tags=["TallyGraph Batch"])
async def batch_catalog(s: Session, p: PlatformManager) -> Json:
    return await _batch_modeling().catalog_overview(s, p)


@router.post("/v2/batch-modeling/retrieve", tags=["TallyGraph Batch"])
async def batch_retrieve(body: Json, s: Session, p: PlatformManager) -> Json:
    return await _checked_v2(_batch_modeling().retrieve_tables(s, p, body))


@router.post("/v2/batch-modeling/batches", tags=["TallyGraph Batch"])
async def batch_create(body: Json, s: Session, p: PlatformManager) -> Json:
    return await _checked_v2(_batch_modeling().create_batch(s, p, body))


@router.get("/v2/batch-modeling/batches", tags=["TallyGraph Batch"])
async def batch_list(s: Session, p: PlatformManager) -> Json:
    return await _batch_modeling().list_batches(s, p)


@router.get("/v2/batch-modeling/batches/{batch_id}", tags=["TallyGraph Batch"])
async def batch_detail(batch_id: str, s: Session, p: PlatformManager) -> Json:
    return await _batch_modeling().get_batch(s, p, batch_id)


@router.patch("/v2/batch-modeling/batches/{batch_id}/items/{item_id}", tags=["TallyGraph Batch"])
async def batch_edit(batch_id: str, item_id: str, body: Json, s: Session, p: PlatformManager) -> Json:
    return await _checked_v2(_batch_modeling().update_item(s, p, batch_id, item_id, body))


@router.post("/v2/batch-modeling/batches/{batch_id}/items/{item_id}/link-release", tags=["TallyGraph Batch"])
async def batch_link(batch_id: str, item_id: str, body: Json, s: Session, p: PlatformManager) -> Json:
    return await _checked_v2(_batch_modeling().link_release(s, p, batch_id, item_id, body))


@router.post("/v2/batch-modeling/batches/{batch_id}/launch", tags=["TallyGraph Batch"])
async def batch_launch(batch_id: str, body: Json, s: Session, p: PlatformManager) -> Json:
    return await _checked_v2(_batch_modeling().launch_wave(s, p, batch_id, body))
