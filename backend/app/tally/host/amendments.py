"""Selective claim holds, review-only modeling handoff and conditional templates."""
from __future__ import annotations

from copy import deepcopy
from typing import Literal

from pydantic import Field, StrictBool
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.cluster.mutex import lock
from app.db.base import new_id, utcnow
from app.db.models import DataSource, SourceSnapshot
from app.db.models_tally import (
    TallyAmendmentProposal, TallyDependencyEdge, TallyEvent, TallyMechanismTemplate,
    TallyRecord, TallyStudy,
)

from ..contracts import Contract, Json, Member, Refusal, digest, require
from ..tae.mechanisms import MechanismTemplateRegistry
from ..tsm.diff_v4 import preview_amendment_impact
from ..tsm.graph import Scoped
from ..v2_contracts import (
    INVESTIGATION_EDITION_V4, InvestigationPlanV4, KnowledgeDiffChange, KnowledgeDiffPreview,
    MechanismTemplate, ModelingAmendmentProposal, compute_knowledge_diff_digest,
)
from . import access, learn_eligibility, learn_signing, learning, learning_turn, records
from .learn_registration import edge


class SubmitAmendment(Contract):
    approved: StrictBool
    diff_digest: str = Field(min_length=64, max_length=64)
    study_id: Member | None = None


class _Handoff(Contract):
    """An approved correction supplement with no provider, retrieval or trial."""
    revision: int
    request_id: Member
    issue_id: str
    response: str
    scope: str
    answer_kind: Literal["correction"] = "correction"
    selection: None = None


def _attachment(row, preview):
    return dict(proposal=row.draft, record_id=row.record_id, diff_digest=preview.diff_digest,
                preview=preview.wire())


def _hold(s, p, kind, cause, ids, operations):
    for uid in ids:
        s.add(access.event(p, uid, kind, "定义缺陷待建模复核，暂停使用相关声明。",
                           cause=cause, operations=operations[uid] if operations else []))
        edge(s, "claim", cause, "record", uid, "invalidates")


def persist(s, p, record: TallyRecord, plan: InvestigationPlanV4, operations):
    """Called inside the investigation commit, never in a second transaction."""
    pauses = {pause.pause_id: pause for pause in plan.claim_pauses}
    for pause in pauses.values():
        _hold(s, p, "claim_paused", pause.pause_id, pause.affected_record_ids, operations)
    for draft in plan.amendment_proposals:
        s.add(TallyAmendmentProposal(
            proposal_id=draft.proposal_id, record_id=record.id, actor_id=record.actor_id,
            source_release_id=record.release_id, draft=draft.wire(),
            pause_id=draft.pause_id, pause=pauses[draft.pause_id].wire(),
        ))


async def _check_hold(s, record, kind, cause, ids, operations):
    links = list(await s.scalars(select(TallyDependencyEdge.downstream_id).where(
        TallyDependencyEdge.upstream_kind == "claim", TallyDependencyEdge.upstream_id == cause,
        TallyDependencyEdge.downstream_kind == "record", TallyDependencyEdge.relation == "invalidates")))
    # The cause is in JSON. Restrict the lookup to the sealed subjects and compare
    # both ledgers, without relying on a dialect-specific JSON operator.
    entries = await s.scalars(select(TallyEvent).where(
        TallyEvent.subject_id.in_(ids), TallyEvent.kind == kind).execution_options(populate_existing=True))
    actual = []
    for entry in entries:
        if entry.details.get("cause") != cause:
            continue
        expected = operations[entry.subject_id] if operations else []
        require(entry.actor_id == record.actor_id and entry.details == {"cause": cause, "operations": expected},
                "pause_mismatch", "声明暂停的操作范围与封存依据不符。", status=409)
        actual.append(entry.subject_id)
    require(sorted(actual) == sorted(links) == sorted(ids),
            "pause_mismatch", "声明暂停或失效记录与原件不符。", status=409)


async def verify_pauses(s, record, plan, material):
    operations = material.get("claim_operations", {})
    scope = material["scope"]
    selected = scope["pause_affected_claims"]
    expected = set(scope["pause_affected_records"]) if selected else set()
    require(set(operations) == expected and all(operations.values()),
            "pause_mismatch", "声明范围与授权不一致。", status=409)
    drafts = {d.proposal_id: d for d in plan.amendment_proposals}
    pauses = {pause.pause_id: pause for pause in plan.claim_pauses}
    rows = list(await s.scalars(select(TallyAmendmentProposal).where(
        TallyAmendmentProposal.record_id == record.id).execution_options(populate_existing=True)))
    require(drafts.keys() == {r.proposal_id for r in rows}, "pause_mismatch", "修订提案不完整。", status=409)
    for pause in pauses.values():
        require(pause.affected_record_ids == scope["pause_affected_records"]
                and pause.preserved_record_ids == scope["pause_preserved_records"]
                and pause.affected_claim_ids == (selected or [pause.defect_hypothesis_id]),
                "pause_mismatch", "受影响的声明与授权不一致。", status=409)
        await _check_hold(s, record, "claim_paused", pause.pause_id, pause.affected_record_ids, operations)
    for row in rows:
        draft = drafts[row.proposal_id]
        require(row.source_release_id == record.release_id and row.actor_id == record.actor_id
                and row.pause_id == draft.pause_id and digest(row.draft) == digest(draft.wire())
                and digest(row.pause) == digest(pauses[row.pause_id].wire()),
                "pause_mismatch", "暂停与修订依据已变化。", status=409)
        sent = list(await s.scalars(select(TallyEvent).where(
            TallyEvent.subject_id == row.proposal_id, TallyEvent.kind == "submitted_to_study")
            .execution_options(populate_existing=True)))
        require(len(sent) == int(row.status == "submitted_to_study"), "pause_mismatch", "修订状态不符。", status=409)
        if sent:
            preview = KnowledgeDiffPreview.model_validate(sent[0].details["preview"])
            study = await s.get(TallyStudy, row.linked_study_id, populate_existing=True)
            require(sent[0].actor_id == row.actor_id and sent[0].details["study_id"] == row.linked_study_id
                    and preview.proposal_id == row.proposal_id and preview.base_release_id == row.source_release_id
                    and set(preview.invalidated_record_ids) <= set(row.pause["affected_record_ids"])
                    and set(preview.preserved_record_ids) <= set(row.pause["preserved_record_ids"])
                    and study and study.actor_id == row.actor_id and study.revision >= sent[0].details["study_revision"]
                    and study.state.get("amendment") == _attachment(row, preview),
                    "pause_mismatch", "修订复核记录不完整。", status=409)
            await _check_hold(s, record, "claim_invalidated", row.proposal_id,
                              preview.invalidated_record_ids, operations)


def public_proposal(draft: Json) -> Json:
    # A patch, rule or counterexample can name physical inputs. Return opaque citations.
    return {**{k: draft[k] for k in ("proposal_id", "investigation_id", "source_release_id", "pause_id",
                                    "status", "defect_kind", "linked_study_id", "estimated_impact_summary")},
            "counterexample_refs": [r["ref_id"] for r in draft["counterexample_refs"]]}


def _view(row):
    return dict(public_proposal(row.draft), record_id=row.record_id, status=row.status,
                linked_study_id=row.linked_study_id, affected_record_ids=row.pause["affected_record_ids"],
                preserved_record_ids=row.pause["preserved_record_ids"])


async def _review(s, p, proposal_id):
    from .investigation_v4 import verify_investigation_v4
    row = await s.get(TallyAmendmentProposal, proposal_id, populate_existing=True)
    require(row and row.actor_id == access.identity(p), "proposal_missing", "修订提案不可用。", status=404)
    await verify_investigation_v4(s, p, row.record_id)
    return row


async def list_amendments(s, p):
    await access.validate_actor(s, p)
    ids = list(await s.scalars(select(TallyAmendmentProposal.proposal_id).where(
        TallyAmendmentProposal.actor_id == access.identity(p)).order_by(TallyAmendmentProposal.created_at.desc())))
    visible = []
    for uid in ids:
        try:
            visible.append(_view(await _review(s, p, uid)))
        except Refusal as exc:
            if exc.status not in (403, 404, 410):
                raise
    return visible


def _reseal(preview: KnowledgeDiffPreview, **overrides) -> KnowledgeDiffPreview:
    fields = preview.model_dump(exclude={"diff_digest", "has_conflicts", "changes"})
    fields["changes"] = preview.changes
    fields.update(overrides)
    return KnowledgeDiffPreview(**fields, has_conflicts=preview.has_conflicts,
                                diff_digest=compute_knowledge_diff_digest(**fields))


def _masked_preview(preview: KnowledgeDiffPreview) -> KnowledgeDiffPreview:
    """Seal a separate reader view, preserving value equality and conflict semantics."""
    def opaque(value):
        return None if value is None else digest(value)

    changes = [KnowledgeDiffChange(path=f"规则 {i}", change_kind=c.change_kind, conflict_reason=c.conflict_reason,
                                   base_value=opaque(c.base_value), local_value=opaque(c.local_value),
                                   proposed_value=opaque(c.proposed_value))
               for i, c in enumerate(preview.changes, 1)]
    return _reseal(preview, changes=changes, local_exceptions_preserved=[
        f"本地例外 {i + 1}" for i in range(len(preview.local_exceptions_preserved))])


async def _preview(s, p, row):
    base = await access.authorize(s, p, row.source_release_id, historical=True)
    local = await access.authorize(s, p, base.head.release_id, historical=True)
    await access.investigation_catalog(s, p, local)
    draft = ModelingAmendmentProposal.model_validate(row.draft)
    require(base.row.family == local.row.family and draft.target_object_id == base.row.object_id,
            "proposal_mismatch", "修订提案与定义不匹配。", status=409)
    # Provenance is the nested learning transcript and signed execution
    # receipts. It is neither amendable knowledge nor a local rule exception.
    def definition(release):
        return {k: v for k, v in release.row.manifest["definition"].items() if k != "provenance"}

    require("provenance" not in draft.proposed_patch, "immutable_proof", "不能修订封存依据。")
    preview = preview_amendment_impact(
        preview_id=digest([row.proposal_id, base.row.fingerprint, local.row.fingerprint, local.head.generation]),
        base_release_id=base.row.id, local_release_id=local.row.id, base_definition=definition(base),
        local_definition=definition(local), proposal=draft,
        dependent_release_ids=[base.row.id], dependent_record_ids=row.pause["affected_record_ids"],
        unaffected_record_ids=row.pause["preserved_record_ids"],
    )
    # A no-op has no additional invalidations. It cannot clear an active hold.
    paused = await records.paused_ids(s, preview.preserved_record_ids)
    if paused:
        return _reseal(preview, preserved_record_ids=[uid for uid in preview.preserved_record_ids if uid not in paused])
    return preview


async def preview_amendment_diff(s, p, proposal_id: str) -> KnowledgeDiffPreview:
    preview = await _preview(s, p, await _review(s, p, proposal_id))
    return preview if p.at_least("builder") and p.via != "key" else _masked_preview(preview)


async def _study_state(s, p, local, row):
    """Start a normal, signed revision interview. Never apply the patch to the local rule."""
    meta = local.row.manifest["definition"].get("provenance", {})
    sources = dict(meta.get("sources", {}))
    proposal = meta.get("proposal", {})
    base = {k: v for k, v in proposal.items() if k not in ("variants", "question", "unresolved")}
    if proposal.get("variants"):
        base["rule"] = proposal["variants"][0]
    if isinstance(local.d, Scoped):
        program, model = local.d.program, local.d.model
        sources = {tag: ref.wire() for tag, ref in program.sources.items()}
        control = program.evidence.get("control", {})
        if batch := control.get("batch"):
            sources[control.get("batch_tag", control["tag"])] = dict(
                source_id=batch["source_id"], table=batch["control_table"])
        base = dict(name=model.name, unit=model.unit, fact=program.fact.wire(),
                    roster=program.roster.wire() if program.roster else None,
                    types={col: spec.kind for col, spec in program.domains.items()
                           if col not in (*program.fact.keys, program.fact.day)},
                    axes={col: model.dimensions[key].label for key, col in program.roles.items()},
                    rule=program.rule.wire())
    tables = {}
    for tag, ref in sources.items():
        choice = learning.Source(source_id=ref["source_id"], table=ref["table"])
        table = (await learning.tables(s, [choice], p))["T1"]
        require(not ref.get("snapshot_id") or table["snapshot_id"] == ref["snapshot_id"],
                "snapshot_expired", "原快照已切换，请先复核当前批次。", status=409)
        tables[tag] = table
    state = dict(
        object=local.row.object_id, space_id=local.row.space_id, previous=local.row.id,
        zone=local.d.binding.calendar.zone, tables=tables, readers=local.d.binding.readers,
        base=base, materials=row.draft["estimated_impact_summary"],
        question="请复核反例与修订建议，明确本地例外及冲突的处理方式。",
    )
    if meta.get("published_metrics"):
        state["published_metrics"] = await learning.published_metrics(
            s, p, meta["published_metrics"], zone=state["zone"], object_id=state["object"], previous=local.row.id)
    return state


async def _reserve_handoff(s, p, uid, local, row, preview):
    async with learn_eligibility.reservation(uid):
        task = await learning.study(s, p, uid)
        learning._require_current(task)
        require(task.state.get("object") == local.row.object_id and task.state.get("previous") == local.row.id
                and task.state.get("origin") == "revision" and not task.in_flight
                and not any(task.state.get(key) for key in ("amendment", "mandate", "trial")),
                "wrong_study", "请选择对应现行版本且尚未登记或接收提案的修订任务。", status=409)
        prior = learn_signing.projection(task)
        command = _Handoff(revision=task.revision, request_id=new_id(), issue_id=learn_signing.issue_of(prior),
                           response=row.draft["estimated_impact_summary"],
                           scope=digest([row.proposal_id, preview.diff_digest]))
        state = deepcopy(task.state)
        turn = learning_turn.Turn(s, p, state, task, command, "answer")
        require(await turn.reserve() is None, "busy_study", "建模任务已有更新。", status=409)
        return task, state, turn, prior


async def submit_amendment(s, p, proposal_id: str, request: SubmitAmendment):
    access.manager(p)
    require(request.approved is True, "approval_required", "须明确批准将草案交给建模复核。", status=409)
    row = await _review(s, p, proposal_id)
    base = await access.authorize(s, p, row.source_release_id, historical=True)
    async with lock("tally-distribution"), lock("tally-release:" + base.row.family):
        row = await _review(s, p, proposal_id)
        require(row.status == "draft_proposal", "already_submitted", "草案已提交。", status=409)
        preview = await _preview(s, p, row)
        require(request.diff_digest == preview.diff_digest, "stale_diff", "差异已变化，请重新复核。", status=409)
        local = await access.authorize(s, p, preview.local_release_id)
        material = await records.materials(s, await records.original(s, row.record_id))
        task = turn = None
        if request.study_id:
            # The existing journal reserves its next revision before any business state changes.
            task, state, turn, prior = await _reserve_handoff(s, p, request.study_id, local, row, preview)
        else:
            state = await _study_state(s, p, local, row)
        try:
            state["amendment"] = _attachment(row, preview)
            if turn:
                turn.attach_answer(state, prior)
                state.update(progress={"status": "material"}, interview_open=False)
                state = await turn.finish(state)
            row.status = "submitted_to_study"
            row.linked_study_id = request.study_id or new_id()
            _hold(s, p, "claim_invalidated", proposal_id, preview.invalidated_record_ids,
                  material.get("claim_operations", {}))
            s.add(access.event(p, proposal_id, row.status, study_id=row.linked_study_id,
                               study_revision=turn.revision if turn else 1, preview=preview.wire()))
            # The signed revision, proposal status and selective holds commit together.
            await learning.save(s, p, task, state, turn=turn, reuse_id=row.linked_study_id)
        except BaseException as exc:
            if turn:
                await turn.abort(exc)
            else:
                await s.rollback()
            raise
        return _view(row)


async def _template_identifiers(s):
    # Templates are workspace-wide. Include historical snapshot-only columns too.
    private = set()
    for model in (DataSource, SourceSnapshot):
        for uid, schema in await s.execute(select(model.id, model.schema_cache)):
            private.add(uid)
            for name, meta in ((schema or {}).get("tables") or {}).items():
                private.add(name)
                private.update(c["name"] for c in meta.get("columns", []))
    return private


def _check_template(template, private):
    access.check_investigation_labels(private, [
        template.template_id, template.name, *template.applicable_metric_kinds, *template.preconditions,
        *template.discriminating_predictions, *template.failure_conditions, *template.counterexample_patterns,
    ])


async def _origin_identifiers(s, original):
    require(original.body.get("edition") == INVESTIGATION_EDITION_V4, "wrong_origin", "请选择调查原件。")
    plan = original.body["investigation"]
    private = access.investigation_identifiers(plan, await records.materials(s, original))
    private.update([original.id, original.release_id, plan["subject"]])
    return private


async def register_mechanism_template(s, p, template: MechanismTemplate):
    await access.validate_actor(s, p)
    access.manager(p)
    private = await _template_identifiers(s)
    if template.origin_investigation_id:
        uid = template.origin_investigation_id
        original = (await records.load(s, p, uid))[uid]
        private.update(await _origin_identifiers(s, original))
    approved = MechanismTemplateRegistry().register(template.model_copy(update={
        "approved_by": access.identity(p), "approved_at": utcnow(),
    }))
    _check_template(approved, private)
    s.add(TallyMechanismTemplate(**access.signer(p), template_id=approved.template_id, body=approved.wire(),
                                 fingerprint=digest(approved.wire())))
    try:
        await s.commit()
    except IntegrityError:
        await s.rollback()
        raise Refusal("duplicate_template", "该模板已登记。", status=409) from None
    return approved


async def _registry(s, p):
    await access.validate_actor(s, p)
    private = await _template_identifiers(s)
    origins = {}
    registry = MechanismTemplateRegistry()
    for row in await s.scalars(select(TallyMechanismTemplate).execution_options(populate_existing=True)):
        template = MechanismTemplate.model_validate(row.body)
        require(template.template_id == row.template_id and row.actor_id == template.approved_by
                and digest(row.body) == row.fingerprint, "template_mismatch", "模板校验失败。", status=409)
        # Shared templates grant no access to the originating investigation.
        # Only compare tokens against its verified host material.
        uid = template.origin_investigation_id
        if uid and uid not in origins:
            origins[uid] = await _origin_identifiers(s, await records.original(s, uid))
        _check_template(template, private | origins[uid] if uid else private)
        registry.register(template)
    return registry


async def list_mechanism_templates(s, p):
    return (await _registry(s, p)).list_templates()


async def match_mechanism_templates(s, p, metric_kind: str, active_preconditions: list[str]):
    return (await _registry(s, p)).match_templates(metric_kind, active_preconditions)
