"""Host custody for the Phase 4 planner. Only dispatch resolves a business connection."""
from __future__ import annotations

import math
import time
from copy import deepcopy
from datetime import datetime
from typing import Literal

from pydantic import Field, StrictInt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.cluster.mutex import lock
from app.data import engine as data_engine, table_versions
from app.db.base import new_id, utcnow
from app.db.models import DataSource
from app.db.models_tally import TallyAction, TallyEvent, TallyMaterial, TallyRecord

from ..contracts import Contract, Json, Key, Member, Refusal, digest, require
from ..tae.investigation_v4 import InvestigationPlannerV4, build_model_step
from ..tae.mechanisms import draft_hypothesis_from_template
from ..tsm.capabilities import dependencies
from ..tse import reader
from ..tse.executor_v2 import PlanExecutor
from ..tse.log_connector import ReadOnlyLogConnector
from ..v2_contracts import (
    INVESTIGATION_EDITION_V4, BudgetConsumption, HypothesisInstance, InvestigationBudget,
    InvestigationPlanV4, LogSourceBinding, MaterialUpdateRecord, seal_investigation_plan,
)
from . import access, actions, agent, amendments, learning_turn, records, service
from .investigate_agent import AutonomousInvestigationAgent, DualModelInvestigationClient
from .investigate_prompts import AnomalySummary


class InvestigationRequestV4(Contract):
    key: Member
    release_id: Member
    anchor_record_id: Member | None = None
    subject: Member
    window_start: access.KnowledgeInstant
    window_end: access.KnowledgeInstant
    known_at: access.KnowledgeInstant
    bindings: dict[Key, LogSourceBinding] = Field(min_length=1, max_length=32)
    hypotheses: list[HypothesisInstance] = Field(default_factory=list, max_length=16)
    budget: InvestigationBudget = Field(default_factory=InvestigationBudget)
    rounds: StrictInt = Field(default=16, ge=1, le=16)
    consent: agent.Consent | None = None
    anomaly: AnomalySummary | None = None
    metric_kind: Key | None = None
    active_preconditions: list[Member] = Field(default_factory=list, max_length=32)
    affected_record_ids: list[Member] = Field(default_factory=list, max_length=128)
    preserved_record_ids: list[Member] = Field(default_factory=list, max_length=128)
    affected_claim_ids: list[Member] = Field(default_factory=list, max_length=128)
    proposed_patch: Json | None = None
    defect_kind: Literal["qualification_rule", "role_mapping", "entity_relation",
                         "control_binding", "unit_or_formula"] = "qualification_rule"


class AdvanceInvestigationV4(Contract):
    key: Member
    rounds: StrictInt = Field(default=1, ge=1, le=16)
    material_update: MaterialUpdateRecord | None = None
    # A late observation may reopen a previously settled prediction.
    binding_id: Key | None = None
    probe_id: Member | None = None


def _labels(hypotheses):
    for h in hypotheses:
        yield from (h["hypothesis_id"], h["label"], h["proposition"], h["mechanism_template_id"])
        for prediction in h["predictions"]:
            yield from (prediction["prediction_id"], prediction["target_role"])


def _check_text(private, plan, material):
    """Use the same vocabulary gate at seal time and on every later projection."""
    private.update(access.investigation_identifiers(plan, material))
    labels = [plan["subject"], *_labels(plan["hypotheses"]), plan["stopping_explanation"],
              plan["unknown_alternatives_notice"], plan["causal_boundary"]["disclosure"]]
    labels.extend(r["reason"] for r in plan["redirects"] + plan["claim_pauses"])
    labels.extend(d["estimated_impact_summary"] for d in plan["amendment_proposals"])
    labels.extend(u["summary"] for u in plan["material_updates"])
    access.check_investigation_labels(private, labels)


async def _private_names(s, bindings, vector):
    private = await access.catalog_identifiers(s, [
        dict(source_id=b.source_id, table=b.table, snapshot_id=vector[b.source_id]["snapshot"])
        for b in bindings.values()
    ], whole_sources=True)
    private.update(b.source_origin_id for b in bindings.values())
    private.update(v["snapshot"] for v in vector.values())
    return private


async def check_disclosure(s, p, rel, row):
    """Repeat catalog checks on access, including after a schema or child grant change."""
    private, _, _ = await access.investigation_catalog(s, p, rel)
    await s.get(TallyMaterial, row.id, populate_existing=True)
    stored = await records.materials(s, row)
    bindings = {k: LogSourceBinding.model_validate(v) for k, v in stored["bindings"].items()}
    private.update(await _private_names(s, bindings, row.body["vector"]))
    data = row.body["investigation"]
    require(all(h["is_definition_defect"] or h["origin"] != "definition_defect" for h in data["hypotheses"]),
            "contradictory_defect", "定义缺陷与声明暂停标记不符。", status=409)
    _check_text(private, data, stored)
    for update in data["material_updates"]:
        if update["kind"] == "cross_version_restatement":
            await access.authorize(s, p, update["target_release_id"], historical=True)


def _pick(data, *keys):
    return {k: data[k] for k in keys}


def _public_hypothesis(h):
    return {
        **_pick(h, "hypothesis_id", "label", "proposition", "status", "origin", "is_definition_defect",
                "alternative_hypothesis_ids", "mechanism_template_id"),
        "predictions": [{
            **_pick(pred, "prediction_id", "target_role", "expected_outcome", "direction",
                    "distinct_independent_origins", "required_for_hypothesis"),
            "coverage_proof_id": (pred["coverage_proof"] or {}).get("proof_id"),
            "support_refs": [ref["ref_id"] for ref in pred["support_refs"]],
            "refute_refs": [ref["ref_id"] for ref in pred["refute_refs"]],
        } for pred in h["predictions"]],
    }


def present(row: TallyRecord, notices: list[Json]) -> Json:
    """Construct the public view by selection, including all nested citation types."""
    plan = row.body["investigation"]
    public = _pick(plan, "edition", "investigation_id", "plan_revision", "parent_plan_revision",
                   "anchor_record_id", "release_id", "subject", "window_start", "window_end", "known_at",
                   "causal_boundary", "unknown_alternatives_notice", "stopping_reason", "stopping_explanation",
                   "consumed", "budget", "envelope_digest")
    public["hypotheses"] = [_public_hypothesis(h) for h in plan["hypotheses"]]
    public["steps"] = [_pick(step, "round_number", "action_kind", "target_hypothesis_ids",
                             "discriminating_prediction_ids", "probe_result_id") for step in plan["steps"]]
    public["probes"] = [{
        **_pick(probe, "probe_id", "support_count", "refute_count", "overlap_minutes", "elapsed_exposure_only_notice"),
        "coverage_proof": _pick(probe["coverage_proof"], "proof_id", "obligation_proven", "visibility_proven",
                                "closed_watermark_proven", "detection_capability_proven", "absent_refutation_allowed",
                                "gaps", "truncated", "known_at", "watermark_utc"),
    } for probe in plan["probes"]]
    public["redirects"] = [{
        **_pick(r, "redirect_id", "at_round", "from_hypothesis_id", "to_hypothesis_id", "reason",
                "trigger_prediction_id", "trigger_evidence_direction", "trigger_coverage_proof_id"),
        "trigger_evidence_refs": [ref["ref_id"] for ref in r["trigger_evidence_refs"]],
    } for r in plan["redirects"]]
    public["claim_pauses"] = [{
        **_pick(n, "pause_id", "defect_hypothesis_id", "affected_record_ids", "preserved_record_ids", "reason", "status"),
        "counterexample_refs": [ref["ref_id"] for ref in n["counterexample_refs"]],
    } for n in plan["claim_pauses"]]
    public["amendment_proposals"] = [amendments.public_proposal(d) for d in plan["amendment_proposals"]]
    public["material_updates"] = [_pick(u, "kind", "base_release_id", "target_release_id", "prior_known_at",
                                        "new_known_at", "preserves_prior_comparison", "triggers_recomputation")
                                  for u in plan["material_updates"]]
    return dict(id=row.id, kind=row.kind, edition=plan["edition"], release_id=row.release_id,
                created_at=row.created_at.isoformat(), fingerprint=row.fingerprint, investigation=public,
                notices=[_pick(n, "kind", "record_id", "at") for n in notices],
                replay={"available": True, "edition": plan["edition"]})


async def _sources(s, p, bindings, fact_sources):
    """Bind read-only catalog entries to the host executor, never a caller URL.

    Only a source-side watermark in the pinned table catalog can close a
    missing-event observation. Neither the client nor the model supplies it.
    """
    sources, vector, marks, origins = {}, {}, {}, {}
    for key, b in bindings.items():
        sid = b.source_id
        require(key == b.binding_id and origins.setdefault(sid, b.source_origin_id) == b.source_origin_id,
                "binding_mismatch", "同一来源须使用一致的来源标识。")
        require(not b.independent_of_fact_sources or sid not in fact_sources,
                "shared_origin", "与指标共用来源的日志不能标为独立来源。")
        if sid not in sources:
            src = await s.get(DataSource, sid, populate_existing=True)
            require(src and src.enabled and src.readonly and src.origin in ("manual", "upload"),
                    "source_unavailable", "需使用已授权的只读日志来源。", status=403)
            try:
                source = sources[sid] = await table_versions.resolve_source(s, src, b.snapshot_id)
            except table_versions.SnapshotMissing:
                raise Refusal("snapshot_expired", "日志快照已不可用。", status=409) from None
            vector[sid] = dict(snapshot=getattr(source, "snapshot_id", None), sha=getattr(source, "expected_sha256", None),
                               source=reader.source_identity(src), domain=reader.domain(src, p))
        source = sources[sid]
        require(not b.snapshot_id or b.snapshot_id == vector[sid]["snapshot"],
                "snapshot_mismatch", "同一来源不能混用快照。")
        catalog = source.schema_cache or {}
        meta = catalog.get("tables", {}).get(b.table)
        require(meta and not catalog.get("failed"), "missing_table", "请核对已授权的日志目录。")
        hidden = {c.split(".")[-1].casefold() for c in data_engine.masked_columns(source.options)}
        visible = {c["name"] for c in meta.get("columns", []) if c["name"].casefold() not in hidden}
        require(all(value in visible for field, value in b.wire().items() if field.endswith("_column") and value),
                "masked_input", "日志绑定含不可见字段。", status=403)
        if mark := meta.get("watermark_utc"):
            stamp = access.checked_instant(datetime.fromisoformat(mark))
            require(stamp <= utcnow(), "invalid_watermark", "来源闭合水位不能晚于当前时点。")
            marks[key] = stamp
    return sources, vector, marks


async def _scope(s, p, rel, request, uid):
    require("provenance" not in (request.proposed_patch or {}), "immutable_proof", "不能修订封存依据。")
    affected = request.affected_record_ids or [request.anchor_record_id or uid]
    preserved = request.preserved_record_ids
    require(len(set(affected + preserved)) == len(affected + preserved),
            "overlap", "受影响与保留原件不得重复或重叠。")
    ids = set(affected + preserved)
    if request.anchor_record_id:
        ids.add(request.anchor_record_id)
    selected = set(request.affected_claim_ids)
    require(len(selected) == len(request.affected_claim_ids), "wrong_claim", "受影响声明不能重复。")
    claim_ids, operations = set(), {}
    for key in ids - {uid}:
        graph = await records.load(s, p, key)
        record = graph[key]
        require(record.release_id == rel.row.id and record.actor_id == access.identity(p),
                "wrong_scope", "暂停范围必须属于本人在同一发布下的原件。", status=403)
        if key == request.anchor_record_id:
            require(record.kind in {"analysis", "observation", "analysis_v2"}
                    and not any(n["kind"] != "reviewed" for n in await records.notices(s, graph, p=p)),
                    "invalid_anchor", "请使用有效的观测或分析原件。")
        if selected and key in affected:
            claims = record.body.get("claims") or record.body.get("analysis", {}).get("claims", [])
            direct = {c["kind"] for c in claims if c["id"] in selected}
            require(direct, "wrong_claim", "请为每份受影响的原件指定对应声明。")
            claim_ids.update(c["id"] for c in claims if c["id"] in selected)
            model = getattr(rel.d, "model", rel.d)
            operations[key] = sorted({c["kind"] for c in claims if dependencies(model, c["kind"]) & direct})
    require(selected == claim_ids, "wrong_claim", "请选择受影响原件内的声明。")
    scope = dict(pause_affected_records=affected, pause_preserved_records=preserved,
                 pause_affected_claims=request.affected_claim_ids or None, amendment_target_object_id=rel.row.object_id,
                 amendment_proposed_patch=request.proposed_patch, amendment_defect_kind=request.defect_kind)
    return scope, operations


class _Planner(InvestigationPlannerV4):
    """Both autonomous and manual steps use the same authorized impact set."""
    def __init__(self, scope):
        self.scope = scope
        self.last = None

    def advance(self, plan, **kwargs):
        self.last = super().advance(plan, **kwargs, **self.scope)
        return self.last


async def _admit(s, p, q, hypotheses, private):
    require(hypotheses, "empty_plan", "尚无可验证的假设。")
    access.check_investigation_labels(private, list(_labels([h.wire() for h in hypotheses])))
    templates = {}
    if any(h.mechanism_template_id for h in hypotheses):
        require(q.metric_kind, "unmatched_template", "请选择适用的指标类型和前提。")
        templates = {t.template_id: t for t in await amendments.match_mechanism_templates(
            s, p, q.metric_kind, q.active_preconditions)}
    for h in hypotheses:
        require((h.origin != "definition_defect" or h.is_definition_defect)
                and h.status == "active" and h.preconditions_met and h.metric_release_id == q.release_id
                and h.subject == q.subject and all(
                    pred.direction == "unobserved" and not pred.support_refs and not pred.refute_refs
                    and pred.coverage_proof is None and pred.log_binding_id in q.bindings
                    and pred.expected_outcome in ("present", "absent") for pred in h.predictions),
                "seed_evidence", "初始假设只能包含授权范围内尚未观测的日志预测。")
        if h.mechanism_template_id:
            template = templates.get(h.mechanism_template_id)
            require(template and h.origin == "mechanism_template", "unmatched_template", "模板前提不满足。")
            draft = draft_hypothesis_from_template(
                template, metric_kind=q.metric_kind, active_preconditions=q.active_preconditions,
                hypothesis_id=h.hypothesis_id, metric_release_id=q.release_id, subject=q.subject,
                predictions=h.predictions, proposition=h.proposition, label=h.label,
            )
            require(h.required_prerequisites == draft.required_prerequisites,
                    "unmatched_template", "不得省略模板前提。")


def _model_steps(plan, receipts):
    """W3 reserves the final step indices. Replace its transport receipts with
    the replayable W1 meter at those same indices before sealing the record.
    """
    pending = iter(receipts)
    return [
        build_model_step(step_index=step.step_index, round_number=step.round_number,
                         target_hypothesis_ids=step.target_hypothesis_ids,
                         known_at=plan.known_at, receipt=next(pending))
        if step.action_kind == "llm_propose" else step
        for step in plan.steps
    ]


async def _autonomous(agent_runner, planner, connector, plan, bindings):
    result = await agent_runner.run_autonomous_loop(plan, bindings=bindings, connector=connector, planner=planner)
    receipts = agent_runner.agent_trace["model_call_receipts"]
    steps = _model_steps(result, receipts)
    # A transport stop (e.g. no more model calls) does not make a
    # planner decision. Keep a resumable plan if deterministic work remains.
    last = planner.last or plan
    require(result.probes == last.probes, "deadline", "超时回执不能成为机制结论。", status=409)
    if last.stopping_reason:
        result = result.model_copy(update={"stopping_reason": last.stopping_reason,
                                           "stopping_explanation": last.stopping_explanation})
    elif result.stopping_reason in ("budget_exhausted", "evidence_unavailable"):
        c, b = result.consumed, result.budget
        if (c.rounds_used < b.max_rounds and c.queries_used < b.max_queries and c.rows_read < b.max_rows
                and c.wall_ms < b.max_wall_ms):
            result = result.model_copy(update={"stopping_reason": None, "stopping_explanation": ""})
    return seal_investigation_plan({**result.wire(), "steps": steps}), receipts


async def _rounds(planner, connector, plan, bindings, rounds, update=None, binding_id=None):
    for _ in range(rounds):
        cutoff = update.new_known_at if update else plan.known_at
        if not binding_id:
            step = planner.select_next_action(plan)
            if step is None:
                break
            pid = step.discriminating_prediction_ids[0]
            binding_id = next(pred.log_binding_id for h in plan.hypotheses for pred in h.predictions
                              if pred.prediction_id == pid)
        start = time.monotonic()
        probe = await connector.probe(
            bindings[binding_id], subject=plan.subject, window_start=plan.window_start,
            window_end=plan.window_end, known_at=cutoff, row_budget=plan.budget.max_rows - plan.consumed.rows_read,
        )
        elapsed = math.ceil(1000 * (time.monotonic() - start))
        plan = planner.advance(plan, probe_result=probe, material_update=update, wall_ms_delta=elapsed)
        binding_id = update = None
        if plan.stopping_reason:
            break
    return plan


def _check_probe(probe, binding):
    proof = probe.coverage_proof
    require(ReadOnlyLogConnector.verify_coverage(proof) and proof.source_id == binding.source_id
            and proof.source_origin_id == binding.source_origin_id
            and proof.independent_of_fact_sources == binding.independent_of_fact_sources
            and proof.obligation_proven == binding.obligation_attested
            and proof.visibility_proven == (binding.visibility_attested and not proof.truncated)
            and proof.detection_capability_proven == binding.detection_capability_attested
            and proof.late_minutes == binding.late_minutes,
            "coverage_mismatch", "覆盖条件与授权日志不一致。", status=409)
    roles = {value: role for role in ("support", "refute", "window", "response")
             for value in getattr(binding, role + "_statuses")}
    stream = digest([binding.source_id, binding.table, binding.event_id_column])
    require(all(e.role == roles.get(e.status, "neutral") and e.stream_digest == stream for e in probe.events),
            "role_mismatch", "事件角色与原授权映射不一致。", status=409)


async def _verify_commit(s, row, plan, prior):
    """Compare the independent durable dispatch receipts with just this revision's delta."""
    action = await s.get(TallyAction, row.action_id)
    events = list(await s.scalars(select(TallyEvent).where(
        TallyEvent.subject_id == row.action_id, TallyEvent.kind.in_(("read_received", "committed")))
        .execution_options(populate_existing=True)))
    committed = [e for e in events if e.kind == "committed"]
    reads = sorted((e for e in events if e.kind == "read_received"), key=lambda e: e.details["sequence"])
    delta = plan.probes[len(prior["probes"]) if prior else 0:]
    before = BudgetConsumption.model_validate(prior["consumed"]) if prior else BudgetConsumption()
    actual = plan.consumed
    rows = sum(probe.coverage_proof.scanned_rows + int(probe.coverage_proof.truncated) for probe in delta)
    cost = dict(queries=len(delta), rows=rows, rounds=actual.rounds_used - before.rounds_used,
                model_calls=actual.model_calls_used - before.model_calls_used,
                wall_ms=actual.wall_ms - before.wall_ms, record_fingerprint=row.fingerprint)
    require(len(committed) == 1 and all(e.actor_id == row.actor_id for e in events)
            and committed[0].details == {"result": row.id, "cost": cost}
            and digest(cost) == digest(action.consumed) and len(reads) == len(delta),
            "commit_mismatch", "调查提交和计量回执不一致。", status=409)
    for index, (probe, event) in enumerate(zip(delta, reads, strict=True)):
        proof = probe.coverage_proof
        receipt = event.details
        require(receipt["attempt"] == action.attempt and receipt["sequence"] == index
                and receipt["queries"] == 1 and receipt["rows"] == proof.scanned_rows + int(proof.truncated)
                and receipt["evidence"]["statements"] == [dict(
                    source_id=proof.source_id, statement_digest=proof.statement_digest,
                    nodes=[probe.binding_id], rows=receipt["rows"])],
                "receipt_mismatch", "读取回执与日志探测不符。", status=409)


async def _check_material(s, plan, update, *, actor_id, principal=None):
    """Check partition references both on intake and in metadata-only replay."""
    require(update.base_release_id == plan.release_id, "wrong_material", "材料不属于本次调查。")
    if update.prior_known_at is not None and update.new_known_at is not None:
        require(update.prior_known_at < update.new_known_at, "wrong_material", "新截止时点必须晚于原时点。")
    if update.kind != "same_version_partition_completion":
        return
    base = update.base_record_id or plan.anchor_record_id
    require(not update.new_record_id or update.new_record_id != base,
            "wrong_material", "分区补证必须引用不同的原件。")
    require(not plan.anchor_record_id or base == plan.anchor_record_id,
            "wrong_material", "补证依据与调查锚点不一致。")
    for ref in (base, update.new_record_id):
        if ref:
            item = ((await records.load(s, principal, ref))[ref] if principal is not None
                    else await records.original(s, ref))
            require(item.kind in ("analysis", "analysis_v2", "observation")
                    and item.release_id == plan.release_id and item.actor_id == actor_id,
                    "wrong_material", "分区补证须引用同版观测或分析原件。")


async def _replay(s, row, graph):
    require(row.kind == "investigation" and row.body.get("edition") == INVESTIGATION_EDITION_V4,
            "wrong_edition", "请选择第四版调查原件。", status=409)
    stored = await records.materials(s, row)
    wire = deepcopy(row.body["investigation"])
    require(set(stored["events"]) == {pr["probe_id"] for pr in wire["probes"]},
            "material_mismatch", "事件清单与探测不符。", status=409)
    for receipt in wire["probes"]:
        receipt["events"] = stored["events"][receipt["probe_id"]]
        probe = ReadOnlyLogConnector.verify_probe_offline(receipt)
        _check_probe(probe, LogSourceBinding.model_validate(stored["bindings"][probe.binding_id]))
    plan = InvestigationPlannerV4.verify_envelope_offline(wire)
    for update in plan.material_updates:
        await _check_material(s, plan, update, actor_id=row.actor_id)
    require(plan.release_id == row.release_id and plan.investigation_id in graph
            and row.body["method_manifest"] == actions.method_manifest("investigation", row.body)
            and plan.consumed.queries_used == len(plan.probes)
            and plan.consumed.rows_read == sum(pr.coverage_proof.scanned_rows for pr in plan.probes)
            and len(stored["model_call_receipts"]) == plan.consumed.model_calls_used
            == sum(step.action_kind == "llm_propose" for step in plan.steps),
            "scope_mismatch", "调查发布、方法或用量不一致。", status=409)
    root = graph[plan.investigation_id].body["investigation"]
    original_cutoff = datetime.fromisoformat(root["known_at"])
    require(plan.steps == _model_steps(plan.model_copy(update={"known_at": original_cutoff}),
                                       stored["model_call_receipts"]),
            "model_receipt_mismatch", "模型回执不完整。", status=409)
    parent = graph[row.parents[0]] if row.parents else None
    prior = None
    if row.id != plan.investigation_id:
        prior = parent.body["investigation"]
        require(prior["investigation_id"] == plan.investigation_id and prior["plan_revision"] < plan.plan_revision
                and prior["budget"] == wire["budget"] and prior["probes"] == row.body["investigation"]["probes"][:len(prior["probes"])]
                and prior["steps"] == wire["steps"][:len(prior["steps"])],
                "parent_mismatch", "调查未保留上版依据。", status=409)
    anchor = graph[plan.anchor_record_id] if plan.anchor_record_id else None
    require(row.body["parent_fingerprint"] == (parent.fingerprint if parent else None)
            and row.body["comparison_digest"] == (digest(anchor.body.get("analysis", {}).get("comparison"))
                                                  if anchor else None),
            "comparison_mismatch", "原件或数学比较与调查依据不符。", status=409)
    await _verify_commit(s, row, plan, prior)
    await amendments.verify_pauses(s, row, plan, stored)
    return plan, stored


async def _verified(s, p, uid):
    try:
        graph = await records.load(s, p, uid)
        plan, stored = await _replay(s, graph[uid], graph)
        return plan, stored, graph
    except Refusal as exc:
        if exc.status in (401, 403, 404, 409, 410):
            raise
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, RuntimeError):
        pass
    raise Refusal("investigation_mismatch", "调查封存内容、证据或改向无法复核。", status=409)


async def verify_investigation_v4(s: AsyncSession, p: Principal, uid: str) -> Json:
    plan, _, _ = await _verified(s, p, uid)
    return dict(id=uid, verified=True, scope="offline", edition=plan.edition, envelope_digest=plan.envelope_digest,
                probes=len(plan.probes), checks=["identity", "material_hash", "coverage", "roles",
                                               "receipts", "redirects", "pauses", "comparison", "meter"])


async def get_investigation_v4(s, p, uid):
    result = await records.present(s, p, uid)
    require(result.get("edition") == INVESTIGATION_EDITION_V4, "wrong_edition", "请选择第四版调查原件。")
    return result


async def _start(s, p, q, planner, connector, uid, private):
    runner = None
    hypotheses = q.hypotheses
    if q.consent:
        provider = await learning_turn.check_destination(s, q.consent)
        require(q.budget.max_model_calls > 0 and q.rounds >= q.budget.max_rounds,
                "invalid_budget", "自主模式按完整调查预算执行，须授权模型调用。")
        # Only the public menu, never source IDs or private table/column metadata.
        labels = [v for k, b in q.bindings.items() for v in (
            k, *b.support_statuses, *b.refute_statuses, *b.window_statuses, *b.response_statuses)]
        if q.anomaly:
            labels.extend([q.anomaly.metric_name, *q.anomaly.public_labels])
        access.check_investigation_labels(private, labels)
        runner = AutonomousInvestigationAgent(DualModelInvestigationClient.from_provider(provider))
        if q.anomaly:
            require(q.anomaly.subject == q.subject and q.anomaly.window_start == q.window_start
                    and q.anomaly.window_end == q.window_end, "wrong_scope", "异常摘要不属于本次调查。")
            hypotheses = await runner.propose_initial_hypotheses(
                anomaly=q.anomaly, release_id=q.release_id, bindings=q.bindings, budget=q.budget,
            )
    await _admit(s, p, q, hypotheses, private)
    plan = planner.initialize(investigation_id=uid, release_id=q.release_id, anchor_record_id=q.anchor_record_id,
                              subject=q.subject, window_start=q.window_start, window_end=q.window_end,
                              known_at=q.known_at, budget=q.budget, hypotheses=hypotheses)
    if runner:
        result = await _autonomous(runner, planner, connector, plan, q.bindings)
        await learning_turn.check_destination(s, q.consent)
        return result
    return await _rounds(planner, connector, plan, q.bindings, q.rounds), []


async def _dispatch(s, p, rel, q, intent, uid, parent, bindings, scope, claim_operations, previous=None, stored=None):
    update = q.material_update if previous else None
    reading = not update or update.kind == "late_arriving_evidence"
    budget = previous.budget if previous else q.budget
    used = previous.consumed if previous else BudgetConsumption()
    private, facts, heads = await access.investigation_catalog(s, p, rel, historical=not reading)
    if reading:
        require(used.rows_read < budget.max_rows and used.rounds_used < budget.max_rounds
                and used.queries_used < budget.max_queries and used.wall_ms < budget.max_wall_ms,
                "budget_exhausted", "调查已达到预算上限。", status=409)
        sources, vector, marks = await _sources(s, p, bindings, facts)
    else:
        vector = parent.body["vector"]
    private.update(await _private_names(s, bindings, vector))
    if previous:
        private.update(access.investigation_identifiers(parent.body["investigation"], stored))
    access.check_investigation_labels(private, [previous.subject if previous else q.subject,
                                                update.summary if update else None])
    timeout = max(1, math.ceil((budget.max_wall_ms - used.wall_ms) / 1000))
    # The connector inspects a single extra row to prove truncation. Its charge
    # stays in the physical ledger, outside the admitted evidence row count.
    reserve = dict(queries=budget.max_queries - used.queries_used if reading else 0,
                   rows=budget.max_rows - used.rows_read + 1 if reading else 0,
                   model_calls=budget.max_model_calls - used.model_calls_used,
                   rounds=budget.max_rounds - used.rounds_used, wall_ms=budget.max_wall_ms - used.wall_ms,
                   dependency_heads=heads if reading else {},
                   timeout_s=(budget.max_wall_ms - used.wall_ms) / 1000 if reading else timeout)
    action = await actions.reserve(s, p, rel, kind="investigation_v4", purpose="investigation",
                                   key=q.key, intent=intent, vector=vector, budget=reserve)
    async with actions.dispatch(s, p, action) as work:
        planner = _Planner(scope)
        if reading:
            executor = PlanExecutor(sources, principal=p, timeout_s=timeout, meter=work)
            connector = ReadOnlyLogConnector(executor, calendar=rel.d.binding.calendar, watermark_utc=marks)
        if previous is None:
            plan, receipts = await _start(s, p, q, planner, connector, uid, private)
        else:
            receipts = stored["model_call_receipts"]
            if reading:
                binding_id = (q.binding_id or previous.probes[0].binding_id) if update else None
                plan = await _rounds(planner, connector, previous, bindings, q.rounds, update, binding_id)
            else:
                plan = planner.advance(previous, material_update=update)
        wire = plan.wire()
        InvestigationPlannerV4.verify_envelope_offline(wire)
        delta = plan.probes[len(previous.probes) if previous else 0:]
        for probe in delta:
            _check_probe(ReadOnlyLogConnector.verify_probe_offline(probe), bindings[probe.binding_id])
        await access.current_sources(s, p, vector)
        await access.authorize(s, p, rel.row.id, purpose="investigation", historical=not reading)
        events = {probe["probe_id"]: probe.pop("events") for probe in wire["probes"]}
        material = dict(events=events, bindings={k: v.wire() for k, v in bindings.items()},
                        model_call_receipts=receipts, scope=scope, claim_operations=claim_operations)
        _check_text(private, wire, material)
        comparison = None
        if parent:
            comparison = (parent.body["comparison_digest"] if previous
                          else digest(parent.body.get("analysis", {}).get("comparison")))
        body = dict(edition=INVESTIGATION_EDITION_V4, investigation=wire, vector=vector,
                    comparison_digest=comparison, parent_fingerprint=parent.fingerprint if parent else None)
        row = actions.seal(s, p, rel, action, kind="investigation", uid=uid, body=body, material=material,
                           parents=[parent.id] if parent else [])
        amendments.persist(s, p, row, plan, claim_operations)
        if previous:
            s.add(access.event(p, parent.id, "investigation_advanced", record_id=uid))
        work.finish(row, queries=len(delta), rows=sum(
            probe.coverage_proof.scanned_rows + int(probe.coverage_proof.truncated) for probe in delta),
            model_calls=plan.consumed.model_calls_used - used.model_calls_used,
            rounds=plan.consumed.rounds_used - used.rounds_used, wall_ms=plan.consumed.wall_ms - used.wall_ms)
    return await get_investigation_v4(s, p, uid)


async def investigate_v4(s: AsyncSession, p: Principal, q: InvestigationRequestV4) -> Json:
    await access.validate_actor(s, p)
    # Constructing a physical binding and attesting its coverage are builder
    # operations. Reader projections and replay never take physical input.
    access.manager(p)
    # Resolve omitted flags before deduplication. An explicit contradiction
    # must never reserve an action or read a log.
    seeds = []
    for h in q.hypotheses:
        if h.origin == "definition_defect" and not h.is_definition_defect:
            require("is_definition_defect" not in h.model_fields_set, "contradictory_defect",
                    "定义缺陷假设不能关闭声明暂停。")
            h = h.model_copy(update={"is_definition_defect": True})
        seeds.append(h)
    q = q.model_copy(update={"hypotheses": seeds})
    intent = digest(q.wire())
    if done := await actions.existing(s, p, "investigation_v4", q.key, intent):
        return await get_investigation_v4(s, p, done)
    rel = await access.authorize(s, p, q.release_id, purpose="investigation")
    service.check_enabled(rel, {"C09"})
    require(q.window_start < q.window_end and q.window_start <= q.known_at <= utcnow(),
            "outside_window", "调查发生窗口或知识截止时点无效。")
    require(bool(q.hypotheses) != bool(q.anomaly) and (q.hypotheses or q.consent),
            "invalid_seed", "请提供候选假设，或明确授权模型根据异常摘要提出假设。")
    uid = new_id()
    scope, operations = await _scope(s, p, rel, q, uid)
    parent = await s.get(TallyRecord, q.anchor_record_id) if q.anchor_record_id else None
    return await _dispatch(s, p, rel, q, intent, uid, parent, q.bindings, scope, operations)


async def advance_investigation_v4(s: AsyncSession, p: Principal, uid: str, q: AdvanceInvestigationV4) -> Json:
    await access.validate_actor(s, p)
    access.manager(p)
    intent = digest([uid, q.wire()])
    async with lock("tally-investigation:" + digest(uid)):
        if done := await actions.existing(s, p, "investigation_v4", q.key, intent):
            return await get_investigation_v4(s, p, done)
        plan, stored, graph = await _verified(s, p, uid)
        parent = graph[uid]
        await records.ensure_unpaused(s, [uid])
        require(not any(n["kind"] != "reviewed" for n in await records.notices(s, graph, p=p)),
                "closed_revision", "原件已经更正或撤回。", status=409)
        require(not plan.claim_pauses and not await s.scalar(select(TallyEvent.id).where(
            TallyEvent.subject_id == uid, TallyEvent.kind == "investigation_advanced")),
            "closed_revision", "本版已暂停或已有后续版本。", status=409)
        update = q.material_update
        cross = bool(update and update.kind == "cross_version_restatement")
        rel = await access.authorize(s, p, plan.release_id, purpose="investigation", historical=cross)
        service.check_enabled(rel, {"C09"})
        require(not (q.binding_id or q.probe_id) or (update and update.kind == "late_arriving_evidence"),
                "wrong_material", "仅迟到证据可指定重查预测。")
        if update:
            await _check_material(s, plan, update, actor_id=access.identity(p), principal=p)
            if update.kind != "same_version_partition_completion":
                require(update.base_record_id in (None, uid, plan.anchor_record_id),
                        "wrong_material", "材料不属于本次调查。")
                if update.new_record_id:
                    new = (await records.load(s, p, update.new_record_id))[update.new_record_id]
                    require(new.release_id == update.target_release_id, "wrong_material", "材料来源发布不匹配。")
            if cross:
                target = await access.authorize(s, p, update.target_release_id, purpose="restate")
                require(target.row.family == rel.row.family and target.head.release_id == target.row.id,
                        "wrong_release", "重述必须指向同一指标的现行版本。")
            elif update.kind == "late_arriving_evidence":
                if q.probe_id:
                    probe = next((pr for pr in plan.probes if pr.probe_id == q.probe_id), None)
                    require(probe and not q.binding_id, "wrong_material", "请选择本次调查中一项已核验的日志探测。")
                    q = q.model_copy(update={"binding_id": probe.binding_id})
                require(update.prior_known_at == plan.known_at and update.new_known_at <= utcnow()
                        and plan.probes and (not q.binding_id or any(pr.binding_id == q.binding_id for pr in plan.probes)),
                        "wrong_material", "迟到证据须从上版截止时点推进并重查已授权的预测。")
        else:
            require(not plan.stopping_reason, "investigation_stopped", "请提交新的有效材料后再核验。", status=409)
        bindings = {k: LogSourceBinding.model_validate(v) for k, v in stored["bindings"].items()}
        return await _dispatch(s, p, rel, q, intent, new_id(), parent, bindings, stored["scope"],
                               stored.get("claim_operations", {}), plan, stored)
