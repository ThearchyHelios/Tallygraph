"""Requests are audit trails. Only a separate, confirmed builder action changes a metric."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.semantics.changes import policy
from app.auth import audit
from app.chat.definition_maintenance import STALE, _impact, _prose, lock_asset
from app.chat.definitions import Entry, UNAVAILABLE, directory
from app.core.artifact_store import canonical_json, content_hash
from app.data.metric_governance import metric_consumers
from app.data.metric_maintenance import rule_context
from app.data.semantic_metrics import (
    MetricConflict, MetricInvalid, MetricNotFound, authorized_metric_source_ids, delete_metric, update_metric,
)
from app.db.models import AuditEvent, DataSource
from app.db.models_metrics import SemanticMetric
from app.modeling.publisher import resolve_modeling_role
from app.monitoring.source_identity import source_revision

KIND = "definition_request"
OPEN = {"submit", "approve"}


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["list", "state", "submit", "approve", "withdraw", "reject", "execute"]
    request_id: str = Field(default="", max_length=32)
    ref: str = Field(default="", max_length=64)
    operation: Literal["disable", "delete", "restore"] | None = None
    restore_of: str = Field(default="", max_length=32)
    reason: str = Field(default="", max_length=500)
    receipt: str = Field(default="", max_length=64)


def _action(event: AuditEvent) -> str:
    return event.action.split(".")[-1]


@dataclass
class Case:
    events: list[AuditEvent]
    entry: Entry | None
    mine: bool

    @property
    def original(self):
        return self.events[0].data

    @property
    def status(self):
        return _action(self.events[-1])

    @property
    def current(self):
        entry = self.entry
        return bool(entry and entry.ref == self.original["base"] and (
            not entry.metric or entry.metric.status == self.original["status"]
        ))

    @property
    def restorable(self):
        row = self.entry and self.entry.metric
        return bool(self.status == "execute" and self.original["operation"] == "disable" and row
                    and row.status == "disabled" and row.version == self.events[-1].data["edition"])

    def summary(self):
        first = self.events[0]
        return dict(id=first.subject_id, actor=first.actor, at=first.at, mine=self.mine, status=self.status,
                    stale=self.status in OPEN and not self.current, can_restore=self.restorable,
                    **{k: self.original[k] for k in ("operation", "edition", "name", "caption", "reason", "origin")})


async def _cases(session: AsyncSession, who: str, editor: bool, request_id: str = "") -> dict[str, Case]:
    # A record of a previous grant never grants access to an application or its sources.
    events = select(AuditEvent).filter_by(subject_kind=KIND)
    if request_id:
        events = events.filter_by(subject_id=request_id)
    if not editor:
        events = events.where(AuditEvent.data["applicant"].as_string() == who)
    grouped = {}
    for event in await session.scalars(events.order_by(AuditEvent.at, AuditEvent.id)):
        grouped.setdefault(event.subject_id, []).append(event)
    if not grouped:
        return {}
    targets = [history[0].data for history in grouped.values()]
    active = {entry.subject_id: entry for entry in await directory(session, [])}
    # Disabled items cannot be offered to chat. Resolve just these archived identities,
    # checking the current source grant and the original metric ID, never a name or key.
    sources = {d["source"] for d in targets if d.get("source")}
    if sources:
        sources = set(await session.scalars(select(DataSource.id).where(
            DataSource.id.in_(sources), DataSource.enabled.is_(True))))
        if deps.restricted():
            sources &= await authorized_metric_source_ids(session, deps.current_principal())
    ids = {d["metric"] for d in targets if d.get("source") in sources}
    archived = {row.id: row for row in await session.scalars(select(SemanticMetric).where(
        SemanticMetric.id.in_(ids), SemanticMetric.status == "disabled"))} if ids else {}
    visible = {}
    for key, history in grouped.items():
        target = history[0].data
        entry = active.get(target["subject"])
        if target.get("metric"):
            if target["source"] not in sources:
                continue
            if entry and entry.metric.source_id != target["source"]:
                continue
            row = archived.get(target["metric"])
            if row and row.source_id == target["source"]:
                entry = Entry((row.id, row.version), target["name"], target["caption"], [], "", metric=row)
        elif not entry:
            continue
        visible[key] = Case(history, entry, who == target["applicant"])
    return visible


async def _assess(session: AsyncSession, entry: Entry):
    if not entry.metric:
        impact = await _impact(session, entry)
        return "workflow", "请由搭建者在原工作流核对发布范围，不能单独删除或停用其中一项。", impact, entry.native_ref
    row = entry.metric
    usage = (await metric_consumers(session, [row]))[row.key]
    impact = await _impact(session, entry, usage=usage)
    # Bind the receipt to the actual identities and revisions, even when the reader
    # may not see their names, counts or the configuration of the data source.
    current = await rule_context(session, row)
    source = await session.get(DataSource, row.source_id)
    fingerprint = content_hash(canonical_json([asdict(usage), current, source_revision(source)]))
    if usage.workspace_id:
        return "modeling", "请由搭建者在原建模工作区核验和重新发布，不能单独操作这张指标卡片。", impact, fingerprint
    blocked = "仍有关联使用方，请先由搭建者核对并解除引用。" if usage.in_use else ""
    return "independent", blocked, impact, fingerprint


async def _load(session: AsyncSession, req: Request, who: str, editor: bool):
    if req.action == "submit" and req.operation in {"disable", "delete"} and not req.restore_of and not req.request_id:
        entry = next((e for e in await directory(session, []) if e.ref == req.ref), None)
        if not entry:
            raise HTTPException(409, UNAVAILABLE)
        return entry, None
    restore = req.action == "submit" and req.operation == "restore" and not req.request_id
    key = req.restore_of if restore else req.request_id
    if not key or req.ref or (not restore and (req.operation or req.restore_of or req.action == "submit")):
        raise HTTPException(422, "请从原口径或原申请重新选择操作。")
    record = (await _cases(session, who, editor, key)).get(key)
    if not record:
        raise HTTPException(404, "未找到有权查看的申请。")
    if restore and not record.restorable:
        raise HTTPException(409, "仅可从已执行的停用申请恢复同一版本的指标。")
    return record.entry, record


async def _apply(session: AsyncSession, entry: Entry, operation: str, actor: str | None):
    row = entry.metric
    if operation == "delete":
        await delete_metric(session, row.id)
        return {"result": "deleted", "edition": row.version}
    status = "disabled" if operation == "disable" else "enabled"
    updated, _ = await update_metric(session, row.id, {"status": status, "expected_version": row.version}, actor=actor)
    return {"result": status, "edition": updated.version}


async def handle(session: AsyncSession, req: Request, actor: str | None) -> dict:
    try:
        return await _decide(session, req, actor)
    except (MetricConflict, MetricInvalid, MetricNotFound):
        raise HTTPException(409, STALE) from None


async def _decide(session: AsyncSession, req: Request, actor: str | None):
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    who = content_hash(canonical_json([principal.mode, principal.user_id, actor]))
    editor = role in {"domain_owner", "builder"}
    action = req.action
    if action == "list":
        records = await _cases(session, who, editor)
        return {"items": sorted((r.summary() for r in records.values()), key=lambda r: r["at"], reverse=True)}
    if action in {"approve", "reject"} and not editor:
        raise HTTPException(403, "请由业务负责人审核申请。")
    if action == "execute" and role != "builder":
        raise HTTPException(403, "请由有权搭建者在原指标管理页确认执行。")
    entry, case = await _load(session, req, who, editor)
    if req.receipt and action != "state":
        if not entry:
            raise HTTPException(409, STALE)
        await lock_asset(session, entry)
        entry, case = await _load(session, req, who, editor)
    if entry:
        origin, blocked, impact, fingerprint = await _assess(session, entry)
    else:
        origin, blocked, impact, fingerprint = case.original["origin"], "原指标不可用。", {"scope": "restricted"}, None
    if action == "submit":
        operation = req.operation
        data = dict(base=entry.ref, subject=entry.subject_id, name=entry.name, caption=entry.label, origin=origin,
                    operation=operation, edition=entry.revision[1], reason=_prose(req.reason), restore_of=req.restore_of)
        if entry.metric:
            data.update(metric=entry.metric.id, source=entry.metric.source_id, status=entry.metric.status)
    else:
        operation = case.original["operation"]
        decision = case.events[-1]
        fresh = case.current and origin == case.original["origin"]
        approved = case.status == "approve" and decision.data["fingerprint"] == fingerprint and fresh
        allowed = []
        if case.status in OPEN and entry:
            if case.mine:
                allowed.append("withdraw")
            if editor:
                allowed.append("reject")
                if fresh and not approved:
                    allowed.append("approve")
            if role == "builder" and approved and not blocked:
                allowed.append("execute")
        if action == "state":
            history = [dict(action=_action(e), at=e.at, actor=e.actor, verified=e.verified, edition=e.data.get("edition"),
                            reason=e.data.get("reason"), result=e.data.get("result")) for e in case.events]
            ref = entry.ref if entry and (not entry.metric or entry.metric.status == "enabled") else None
            return dict(**case.summary(), ref=ref, history=history, impact=impact, blocked=blocked, allowed=allowed,
                        changed=case.status == "approve" and not approved, restore_of=case.original["restore_of"])
        if action not in allowed:
            raise HTTPException(409, STALE)
        data = dict(previous=decision.id, reason=_prose(req.reason) if action == "reject" else "")
    data.update(change_policy=policy([], operation=operation), fingerprint=fingerprint, applicant=who if action == "submit" else case.original["applicant"])
    receipt = content_hash(canonical_json([who, role, action, req.request_id, data, blocked, impact]))
    if not req.receipt:
        return dict(receipt=receipt, impact=impact, blocked=blocked, operation=operation, change_policy=data["change_policy"],
                    name=entry.name, caption=entry.label, edition=entry.revision[1])
    if receipt != req.receipt:
        raise HTTPException(409, STALE)
    key = req.request_id
    if action == "submit":
        existing = await _cases(session, who, editor)
        for record in existing.values():
            if (record.mine and record.status in OPEN and record.original["base"] == entry.ref
                    and record.original["operation"] == operation):
                if record.original["reason"] == data["reason"]:
                    return {"id": record.events[0].subject_id}
                raise HTTPException(409, "已有同类申请待处理。需要修改时请先撤回原申请。")
        key = uuid4().hex
    if action == "execute":
        data.update(await _apply(session, entry, operation, actor))
    await audit.record(session, "definition_request." + action, KIND, key, actor=actor, data=data)
    await session.commit()
    return {"id": key}
