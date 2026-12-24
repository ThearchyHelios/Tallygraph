"""Review and publish business guidance on an authorized, versioned definition."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.auth import audit
from app.chat import answer_definitions
from app.cluster.workloads import admit
from app.semantics.evidence import assess
from app.semantics.changes import dependency_review, policy
from app.semantics.directory import Entry, UNAVAILABLE, directory, impact as _impact
from app.core.artifact_store import canonical_json, content_hash
from app.data import metric_maintenance
from app.data.semantic_metrics import MetricConflict, MetricInvalid
from app.db.models import AuditEvent, Workflow
from app.db.models_metrics import SemanticMetric
from app.ledger.business_definition import safe_text
from app.modeling.publisher import resolve_modeling_role

FIELDS = ("definition", "owner", "inclusions", "exclusions", "example", "counterexample")
RULES = {"population", "aggregation"}
STALE = "口径、建议或影响范围已变化，请重新打开核对。"
KIND = "business_definition"


class Trial(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    date_from: str | None = Field(default=None, max_length=10)
    date_to: str | None = Field(default=None, max_length=10)
    expected_value: str | float | int


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    datasource_ids: list[str] = Field(default_factory=list)
    answer: answer_definitions.Answer | None = None
    trial: Trial | None = None
    simulate_watch_id: str = Field(default="", max_length=64)
    samples: list[Trial] = Field(default_factory=list, max_length=11)
    ref: str = Field(max_length=64)
    action: Literal["state", "suggest", "preview", "publish", "submit", "withdraw", "reject"]
    changes: dict[str, str] = Field(default_factory=dict, max_length=8)
    message: str = Field(default="", max_length=4000)
    suggestion_id: str = Field(default="", max_length=32)
    adopted: list[str] = Field(default_factory=list, max_length=8)
    reason: str = Field(default="", max_length=500)
    receipt: str = Field(default="", max_length=64)
    proposal_id: str = Field(default="", max_length=32)
    restore_id: str = Field(default="", max_length=32)


def _prose(text: str, limit: int = 500) -> str:
    clean = safe_text(text)
    if not clean or len(clean) > limit or any(ord(c) < 32 and c not in "\r\n" for c in clean):
        raise HTTPException(422, f"请填写 {limit} 字以内的业务用语，勿包含公式、技术字段或敏感信息。")
    return clean


async def _resolve(session: AsyncSession, req: Request) -> Entry:
    for entry in await directory(session, req.datasource_ids):
        if entry.ref == req.ref:
            return entry
    raise HTTPException(409, UNAVAILABLE)


async def lock_asset(session: AsyncSession, entry: Entry) -> None:
    # SQLite ignores FOR UPDATE. A no-op write also serializes decisions there,
    # without bumping the underlying metric or workflow version/timestamp.
    model, key = ((SemanticMetric, entry.metric.id) if entry.metric is not None
                  else (Workflow, entry.published[0]))
    await session.execute(update(model).where(model.id == key).values(updated_at=model.updated_at))
    session.expire_all()


async def _lock(session: AsyncSession, entry: Entry, req: Request) -> Entry:
    await lock_asset(session, entry)
    return await _resolve(session, req)


def _public(event: AuditEvent, actor: str | None) -> dict:
    return dict(id=event.id, action=event.action.split(".")[-1], actor=event.actor, verified=event.verified,
                at=event.at, mine=event.actor == actor,
                **answer_definitions.summary(event.data),
                **{k: event.data[k] for k in ("changes", "reason", "delta", "proposal_id", "restore_id", "number",
                                             "edition", "ai", "change_policy") if k in event.data})


async def awaiting_review(session: AsyncSession, entries: list[Entry]) -> set[str]:
    if not entries:
        return set()
    principal = deps.current_principal()
    query = select(AuditEvent.id, AuditEvent.action, AuditEvent.data["proposal_id"].as_string(),
                   AuditEvent.subject_id, AuditEvent.data["native_ref"].as_string()).where(
        AuditEvent.subject_kind == KIND, AuditEvent.subject_id.in_([e.subject_id for e in entries]),
        AuditEvent.action.in_(["definition.submit", "definition.publish", "definition.withdraw", "definition.reject"]),
    )
    if resolve_modeling_role(principal) == "business_user":
        query = query.where((AuditEvent.action != "definition.submit") | (AuditEvent.actor == principal.username))
    rows = (await session.execute(query)).all()
    closed = {pid for _, _, pid, _, _ in rows if pid}
    index = {entry.subject_id: entry for entry in entries}
    return {index[key].ref for eid, action, _, key, native in rows if action == "definition.submit"
            and eid not in closed and (not deps.restricted() or index[key].native_ref == native)}


async def _events(session: AsyncSession, entry: Entry, actor: str | None, editor: bool) -> tuple[list, dict]:
    rows = await session.scalars(select(AuditEvent).filter_by(subject_kind=KIND, subject_id=entry.subject_id)
                                 .order_by(AuditEvent.at.desc(), AuditEvent.id.desc()))
    history, pending, closed, superseded = [], {}, set(), set()
    # Follow the exact parent chain. Undo pairs cancel out for earlier changes.
    # Never cross a revision made outside this maintenance workflow.
    cursor, context = entry.ref, None
    reverted: set[str] = set()
    later_fields: set[str] = set()
    for event in rows:
        data = event.data
        if deps.restricted() and data["native_ref"] != entry.native_ref:
            continue
        if not editor and event.action != "definition.publish" and event.actor != actor and data.get("author") != actor:
            continue
        if data.get("proposal_id"):
            closed.add(data["proposal_id"])
        if event.action == "definition.submit" and event.id not in closed:
            pending[event.id] = event
        item = _public(event, actor)
        if event.action == "definition.publish":
            if "trial" in data and not deps.restricted():
                item["trial"] = data["trial"]
                if "watch_trial" in data:
                    item["watch_trial"] = data["watch_trial"]
            revision = (entry.revision[0], int(data["edition"]))
            linked = cursor == content_hash(canonical_json([revision, event.id]))
            cursor = data["base"] if linked else None
            active = event.id not in reverted
            item["can_restore"] = (editor and linked and active
                                   and ("trial" not in data or not deps.restricted())
                                   and (not data.get("restore_id") or later_fields.isdisjoint(data["delta"]))
                                   and superseded.isdisjoint(data["delta"])
                                   and RULES.isdisjoint(superseded)
                                   and ("trial" not in data or not superseded - {"owner"}))
            if item["can_restore"] and "trial" in data:
                if context is None:
                    context = await metric_maintenance.rule_context(session, entry.metric)
                if context != data["rule_context"]:
                    item.update(can_restore=False, blocked="计算依据已变化，请先核对数据目录，不能直接撤销。")
            later_fields.update(data["delta"])
            if active and data.get("restore_id"):
                reverted.add(data["restore_id"])
            elif active:
                superseded.update(data["delta"])
        history.append(item)
    return history, pending


def _changes(entry: Entry, current: dict, requested: dict[str, str]) -> tuple[dict, dict]:
    after = dict(entry.overrides)
    delta = {}
    for key, raw in requested.items():
        if key not in FIELDS:
            raise HTTPException(422, "只能编辑业务说明，无法在此改写统计规则。")
        old = current.get(key, "")
        original = current.get("original_" + key, old if key not in after else "")
        # Returning to an already approved source description must work even
        # when it predates the current input length limit.
        new = original if not raw.strip() or raw == original else _prose(raw, 80 if key == "owner" else 500)
        if new == old:
            continue
        if new == original:
            after.pop(key, None)
        else:
            after[key] = new
        delta[key] = {"before": old, "after": new}
    for a, b in (("example", "counterexample"), ("inclusions", "exclusions")):
        if after.get(a) and after[a] == after.get(b):
            raise HTTPException(422, "计入与排除、正例与反例需要明确区分。")
    return after, delta


async def _trial(session: AsyncSession, entry: Entry, req: Request, rules: dict, delta: dict) -> dict:
    if not rules:
        if req.trial or req.samples:
            raise HTTPException(422, "业务说明无需试算，请重新核对修改内容。")
        return {}
    if deps.restricted():
        raise HTTPException(403, "计算变更需要指标维护权限。")
    if not entry.metric or req.action == "submit":
        raise HTTPException(422, "仅支持直接维护已核实的独立指标。")
    if not req.trial or isinstance(req.trial.expected_value, bool):
        raise HTTPException(422, "请先填写独立业务台账中的核对值。")
    context = await metric_maintenance.rule_context(session, entry.metric)
    choices = await metric_maintenance.options(session, entry.metric)
    inverse = {}
    for key, value in rules.items():
        options = choices.get(key, [])
        old = next((o for o in options if o["current"]), None)
        new = next((o for o in options if o["value"] == value and not o["current"]), None)
        if not old or not new:
            raise HTTPException(409, "此规则已生效或不再可用，请重新核对。")
        delta[key] = {"before": old["label"], "after": new["label"]}
        inverse[key] = old["value"]
    periods = [req.trial, *req.samples]
    windows = {(t.date_from, t.date_to) for t in periods}
    if len(windows) != len(periods) or (req.samples and not entry.metric.date_column):
        raise HTTPException(422, "请勿重复核对同一期间，无业务日期的指标只核对一次。")
    evidence, receipts = [], []
    for index, sample in enumerate(periods, 1):
        values = sample.model_dump()
        try:
            result = await metric_maintenance.preview(session, entry.metric, rules, values)
        except MetricInvalid as exc:
            if not req.samples:
                raise
            message = exc.message if exc.field == "expected_value" else "请核对日期范围和数据。"
            raise HTTPException(422, f"第 {index} 份台账核对失败。{message}") from None
        receipts.append(result["review_id"])
        evidence.append({**values, "previous_value": result["previous_value"], "new_value": result["new_value"]})
    primary = evidence[0]
    if req.samples:
        primary["samples"] = evidence[1:]
    # The existing metric update validates the primary receipt again. The outer
    # receipt covers every sample, including its dependencies and source version.
    return dict(rule_context=context, inverse=inverse, review_id=receipts[0], trial=primary,
                **({"sample_receipts": receipts[1:]} if req.samples else {}))


async def handle(session: AsyncSession, req: Request, actor: str | None) -> dict:
    try:
        if req.simulate_watch_id and req.action not in {"preview", "publish"}:
            raise HTTPException(422, "只能在核对计算变更时试算提醒。")
        async with admit("replay" if req.simulate_watch_id else None):
            return await _decide(session, req, actor)
    except MetricConflict:
        raise HTTPException(409, STALE) from None
    except MetricInvalid as exc:
        # Lower layers can include physical table/column names. Only show known trial diagnostics.
        message = exc.message if exc.field == "expected_value" else "无法试算，请核对日期范围、数据和指标设置。"
        raise HTTPException(422, message) from None


async def _decide(session: AsyncSession, req: Request, actor: str | None) -> dict:
    principal = deps.current_principal()
    editor = resolve_modeling_role(principal) in {"domain_owner", "builder"}
    if req.answer and (req.action not in {"preview", "submit", "publish"} or req.proposal_id or req.restore_id):
        raise HTTPException(422, "只能从问数结果发起新的修改，审核时沿用原建议的来源。")
    if (deps.restricted() and not deps.user_can_chat()
            and (req.action == "suggest" or req.suggestion_id or req.adopted)):
        raise HTTPException(403, "当前未开放问数助手，可以人工审核和维护业务说明。")
    entry = await _resolve(session, req)
    if req.action == "suggest":
        from app.chat.definition_suggestions import recommend
        return await recommend(session, entry, req.datasource_ids, actor, req.message)
    if req.action in {"publish", "reject"} and not editor:
        raise HTTPException(403, "请由业务负责人审核发布。")
    if req.action not in {"state", "preview"}:
        entry = await _lock(session, entry, req)
    history, pending = await _events(session, entry, actor, editor)
    current = await entry.detail(session)
    if req.action == "state":
        options = await metric_maintenance.options(session, entry.metric) if entry.metric else {}
        restore = next((d["id"] for d in history if d.get("can_restore") and entry.publication
                        and d["id"] == entry.publication.id), "")
        return dict(current=current, can_publish=editor, history=history, options=options,
                    dated=bool(entry.metric and entry.metric.date_column),
                    pending=[dict(**_public(p, actor), stale=p.data["base"] != entry.ref) for p in pending.values()], restore_id=restore)
    proposal = pending.get(req.proposal_id)
    if req.proposal_id and not proposal:
        raise HTTPException(409, STALE)
    if req.action in {"withdraw", "reject"}:
        if not proposal or req.changes or req.restore_id:
            raise HTTPException(422, "请先选择一条待审核建议。")
        if req.action == "withdraw" and proposal.actor != actor:
            raise HTTPException(403, "只能撤回本人提交的建议。")
        data = dict(native_ref=entry.native_ref, proposal_id=proposal.id, author=proposal.actor,
                    reason=_prose(req.reason) if req.action == "reject" else "提议人撤回")
        await audit.record(session, "definition." + req.action, KIND, entry.subject_id, actor=actor, data=data)
        await session.commit()
        return {"ref": entry.ref}

    requested, reason = req.changes, req.reason
    if req.restore_id or proposal:
        if not editor or req.action == "submit":
            raise HTTPException(403, "请由业务负责人审核。")
        if requested or req.suggestion_id or req.adopted or (req.restore_id and proposal):
            raise HTTPException(422, "审核或撤销时不能同时修改其他内容。")
        if proposal:
            if proposal.data["base"] != entry.ref:
                raise HTTPException(409, STALE)
            requested, reason = proposal.data["changes"], proposal.data["reason"]
        else:
            target = next((d for d in history if d["id"] == req.restore_id and d.get("can_restore")), None)
            if not target:
                raise HTTPException(409, STALE)
            requested = {key: v["before"] for key, v in target["delta"].items() if key in FIELDS}
            if "trial" in target:
                event = await session.get(AuditEvent, target["id"])
                requested.update(event.data["inverse"])

    rules = {k: v for k, v in requested.items() if k in RULES}
    notes = {k: v for k, v in requested.items() if k not in RULES}
    if rules and not req.restore_id:
        # Do not silently transplant usage restrictions onto a new calculation.
        for field in entry.overrides:
            if field != "owner":
                notes.setdefault(field, "")
    after, delta = _changes(entry, current, notes)
    if proposal:
        provenance = {k: proposal.data[k] for k in ("ai", "answer_origin") if k in proposal.data}
    else:
        from app.chat.definition_suggestions import evidence
        provenance = await evidence(session, entry.ref, actor, req.suggestion_id, req.adopted,
                                    {**{k: v["after"] for k, v in delta.items()}, **rules})
        if req.answer:
            provenance["answer_origin"] = await answer_definitions.origin(
                session, req.answer, entry, commit=req.action != "preview")
    trial = await _trial(session, entry, req, rules, delta)
    if not delta:
        raise HTTPException(422, "没有实际变化，请先修改内容。")
    impact, dependency_ref, related = await dependency_review(session, entry, req.datasource_ids)
    review = dict(base=entry.ref, native_ref=entry.native_ref, edition=current["edition"],
                  reason=_prose(reason), changes={k: v["after"] for k, v in delta.items()},
                  before=entry.overrides, after=after, delta=delta, impact=impact,
                  dependency_ref=dependency_ref, change_policy=policy(delta),
                  proposal_id=req.proposal_id, restore_id=req.restore_id, **trial, **provenance)
    if trial:
        review["assessment"] = assess("trial", calculated=True, traceable=bool(trial["review_id"]),
                                      independent=True)
    if req.simulate_watch_id:
        from app.monitoring.definition_trial import simulate

        watch = next((w for w in (related or {}).get("watches", [])
                      if w["id"] == req.simulate_watch_id and w["active_edition"]), None)
        if not (watch and trial and entry.metric and entry.metric.date_column and editor):
            raise HTTPException(409, STALE)
        candidate = await metric_maintenance.trial_definition(session, entry.metric, rules)
        effect, inputs = await simulate(session, watch, entry.metric, candidate, trial["trial"], principal)
        review.update(watch_trial=effect, watch_id=watch["id"], watch_inputs=inputs)
    receipt = content_hash(canonical_json([actor, principal.user_id, editor, review, related]))
    if req.action == "preview":
        return dict(receipt=receipt, delta=delta, reason=review["reason"], impact=review["impact"],
                    assessment=review.get("assessment"), change_policy=review["change_policy"], **({"related": related} if related else {}),
                    trial=trial.get("trial"), **({"watch_trial": review["watch_trial"]} if "watch_trial" in review else {}),
                    **({"ai": review["ai"]} if "ai" in review else {}), **answer_definitions.summary(review))
    if req.receipt != receipt:
        raise HTTPException(409, STALE)
    if req.action == "submit":
        for item in pending.values():
            if (item.actor == actor and item.data["base"] == entry.ref
                    and item.data.get("answer_origin") == review.get("answer_origin")
                    and item.data["changes"] == review["changes"] and item.data["reason"] == review["reason"]):
                if item.data.get("ai") != review.get("ai"):
                    raise HTTPException(409, "相同建议已有不同的修改依据，请先撤回旧建议。")
                return {"ref": entry.ref}
    if req.action == "publish":
        if rules:
            updated = await metric_maintenance.apply(
                session, entry.metric, rules, {**req.trial.model_dump(), "review_id": trial["review_id"]}, actor=actor,
            )
            entry.revision = (updated.id, updated.version)
            review.update(native_ref=entry.native_ref, edition=str(updated.version))
        review["number"] = 1 + max((e.get("number", 0) for e in history), default=0)
    await audit.record(session, "definition." + req.action, KIND, entry.subject_id, actor=actor, data=review)
    await session.flush()
    if req.action == "publish":
        entry.publication = await session.scalar(select(AuditEvent).filter_by(
            subject_kind=KIND, subject_id=entry.subject_id, action="definition.publish"
        ).order_by(AuditEvent.at.desc(), AuditEvent.id.desc()).limit(1))
    ref = entry.ref
    await session.commit()
    return {"ref": ref}
