"""Review and publish business guidance on an authorized, versioned definition."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.auth import audit
from app.chat.definitions import Entry, UNAVAILABLE, directory
from app.core.artifact_store import canonical_json, content_hash
from app.data.metric_governance import metric_consumers
from app.db.models import AuditEvent, Workflow
from app.db.models_metrics import SemanticMetric
from app.ledger import uses
from app.ledger.business_definition import safe_text
from app.modeling.publisher import resolve_modeling_role

FIELDS = ("definition", "owner", "inclusions", "exclusions", "example", "counterexample")
STALE = "口径、建议或影响范围已变化，请重新打开核对。"
KIND = "business_definition"


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    datasource_ids: list[str] = Field(default_factory=list)
    ref: str = Field(max_length=64)
    action: Literal["state", "preview", "publish", "submit", "withdraw", "reject"]
    changes: dict[str, str] = Field(default_factory=dict, max_length=8)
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


async def _lock(session: AsyncSession, entry: Entry, req: Request) -> Entry:
    # SQLite ignores FOR UPDATE. A no-op write also serializes decisions there,
    # without bumping the underlying metric or workflow version/timestamp.
    model, key = ((SemanticMetric, entry.metric.id) if entry.metric is not None
                  else (Workflow, entry.published[0]))
    await session.execute(update(model).where(model.id == key).values(updated_at=model.updated_at))
    session.expire_all()
    return await _resolve(session, req)


async def _impact(session: AsyncSession, entry: Entry) -> dict:
    if deps.restricted():
        return {"scope": "restricted"}
    if entry.metric:
        refs = (await metric_consumers(session, [entry.metric]))[entry.metric.key]
        return dict(scope="metric", watches=len(refs.watches), plans=len(refs.plans),
                    metrics=len(refs.metrics), pinned=len(refs.pinned_versions))
    usage = await uses.version_usage(session, entry.published[0], entry.revision[1])
    return dict(scope="workflow", **{k: usage[k] for k in ("answers", "exports", "schedules", "apps", "truncated")})


def _public(event: AuditEvent, actor: str | None) -> dict:
    return dict(id=event.id, action=event.action.split(".")[-1], actor=event.actor, verified=event.verified,
                at=event.at, mine=event.actor == actor,
                **{k: event.data[k] for k in ("changes", "reason", "delta", "proposal_id", "restore_id", "number",
                                             "edition") if k in event.data})


async def awaiting_review(session: AsyncSession, entries: list[Entry]) -> set[str]:
    if not entries:
        return set()
    principal = deps.current_principal()
    query = select(AuditEvent.id, AuditEvent.action, AuditEvent.data["proposal_id"].as_string(),
                   AuditEvent.data["base"].as_string()).where(
        AuditEvent.subject_kind == KIND, AuditEvent.subject_id.in_([e.subject_id for e in entries]),
        AuditEvent.action.in_(["definition.submit", "definition.publish", "definition.withdraw", "definition.reject"]),
    )
    if resolve_modeling_role(principal) == "business_user":
        query = query.where((AuditEvent.action != "definition.submit") | (AuditEvent.actor == principal.username))
    rows = (await session.execute(query)).all()
    closed = {pid for _, _, pid, _ in rows if pid}
    return {base for eid, action, _, base in rows if action == "definition.submit" and eid not in closed}


async def _events(session: AsyncSession, entry: Entry, actor: str | None, editor: bool) -> tuple[list, dict]:
    rows = await session.scalars(select(AuditEvent).filter_by(subject_kind=KIND, subject_id=entry.subject_id)
                                 .order_by(AuditEvent.at.desc(), AuditEvent.id.desc()))
    history, pending, closed, superseded = [], {}, set(), set()
    for event in rows:
        data = event.data
        if deps.restricted() and data["native_ref"] != entry.native_ref:
            continue
        if not editor and event.action != "definition.publish" and event.actor != actor and data.get("author") != actor:
            continue
        if data.get("proposal_id"):
            closed.add(data["proposal_id"])
        if event.action == "definition.submit" and event.id not in closed and data["base"] == entry.ref:
            pending[event.id] = event
        item = _public(event, actor)
        if event.action == "definition.publish":
            item["can_restore"] = (editor and data["native_ref"] == entry.native_ref
                                   and superseded.isdisjoint(data["delta"]))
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
        new = _prose(raw, 80 if key == "owner" else 500) if raw.strip() else original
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


async def handle(session: AsyncSession, req: Request, actor: str | None) -> dict:
    principal = deps.current_principal()
    editor = resolve_modeling_role(principal) in {"domain_owner", "builder"}
    entry = await _resolve(session, req)
    if req.action in {"publish", "reject"} and not editor:
        raise HTTPException(403, "请由业务负责人审核发布。")
    if req.action not in {"state", "preview"}:
        entry = await _lock(session, entry, req)
    history, pending = await _events(session, entry, actor, editor)
    current = await entry.detail(session)
    if req.action == "state":
        return dict(current=current, can_publish=editor, history=history,
                    pending=[_public(p, actor) for p in pending.values()],
                    restore_id=entry.publication.id if entry.publication and editor else "")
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
        if requested or (req.restore_id and proposal):
            raise HTTPException(422, "审核或撤销时不能同时修改其他内容。")
        if proposal:
            requested, reason = proposal.data["changes"], proposal.data["reason"]
        else:
            target = next((d for d in history if d["id"] == req.restore_id and d.get("can_restore")), None)
            if not target:
                raise HTTPException(409, STALE)
            requested = {key: v["before"] for key, v in target["delta"].items()}

    after, delta = _changes(entry, current, requested)
    if not delta:
        raise HTTPException(422, "没有实际变化，请先修改内容。")
    review = dict(base=entry.ref, native_ref=entry.native_ref, edition=current["edition"],
                  reason=_prose(reason), changes={k: v["after"] for k, v in delta.items()},
                  before=entry.overrides, after=after, delta=delta, impact=await _impact(session, entry),
                  proposal_id=req.proposal_id, restore_id=req.restore_id)
    receipt = content_hash(canonical_json([actor, principal.user_id, editor, review]))
    if req.action == "preview":
        return dict(receipt=receipt, delta=delta, reason=review["reason"], impact=review["impact"])
    if req.receipt != receipt:
        raise HTTPException(409, STALE)
    if req.action == "submit" and any(
        p.actor == actor and p.data["changes"] == review["changes"] and p.data["reason"] == review["reason"]
        for p in pending.values()
    ):
        return {"ref": entry.ref}
    if req.action == "publish":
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
