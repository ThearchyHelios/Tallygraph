"""Cost reservation, single dispatch, fencing and atomic commit of semantic records."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import AsyncIterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.cluster.mutex import lock
from app.db.base import new_id, utcnow
from app.db.models_tally import TallyAction, TallyMaterial, TallyPin, TallyRecord

from ..contracts import Json, Refusal, digest, require
from .access import Release, event, identity, signer

log = logging.getLogger(__name__)


def dedupe(p: Principal, kind: str, key: str) -> str:
    require(1 <= len(key.strip()) <= 160, "action_key", "操作需要稳定的请求标识。")
    return digest([identity(p), p.key_id, kind, key])


async def existing(s: AsyncSession, p: Principal, kind: str, key: str, intent: str) -> str | None:
    row = await s.scalar(select(TallyAction).where(TallyAction.dedupe == dedupe(p, kind, key))
                         .execution_options(populate_existing=True))
    if not row:
        return None
    require(row.intent == intent, "key_conflict", "请求标识已经用于其他操作。", status=409)
    if row.state == "committed":
        return row.result_id
    if row.state == "reserved" and row.expires_at < utcnow():
        return None
    if row.state == "dispatched" and row.expires_at < utcnow():
        raise Refusal("dispatch_unknown", "已派发但回执未确认。需核对执行记录，不能自动重发。", status=409,
                      action_id=row.id)
    raise Refusal("action_exists", "本次动作已有记录，未重复派发。", status=409,
                  action_id=row.id, state=row.state, failure=row.failure)


async def reserve(s: AsyncSession, p: Principal, rel: Release, *, kind: str, purpose: str, key: str, intent: str,
                  vector: Json, budget: Json) -> TallyAction:
    unique = dedupe(p, kind, key)
    async with lock("tally-action:" + unique):
        done = await existing(s, p, kind, key, intent)
        require(not done, "action_completed", "操作已经完成，请读取原结果。", status=409, result_id=done)
        row = await s.scalar(select(TallyAction).where(TallyAction.dedupe == unique))
        if row:
            row.attempt += 1
        else:
            row = TallyAction(id=new_id(), dedupe=unique, actor_id=identity(p), kind=kind, purpose=purpose,
                              intent=intent, release_id=rel.row.id, attempt=1)
            s.add(row)
        now = utcnow()
        row.state, row.lease, row.reserved = "reserved", new_id(), budget
        row.expires_at = now + timedelta(seconds=budget.get("timeout_s", 60) + 90)
        for sid in {v["snapshot"] for v in vector.values() if v.get("snapshot")}:
            await s.merge(TallyPin(action_id=row.id, snapshot_id=sid,
                                   expires_at=now + timedelta(days=rel.d.binding.retention_days)))
        s.add(event(p, row.id, "reserved", budget=budget, attempt=row.attempt))
        await s.commit()
        return row


def seal(s: AsyncSession, p: Principal, rel: Release, action: TallyAction, *, kind: str, body: Json,
         parents: list[str], uid: str | None = None, material: Json | None = None, run_id: str | None = None,
         ) -> TallyRecord:
    record_id = uid or new_id()
    until = utcnow() + timedelta(days=rel.d.binding.retention_days)
    data = {**body, "id": record_id, "release": rel.row.id, "manifest": rel.row.fingerprint,
            "actor_id": identity(p), "action": action.id, "attempt": action.attempt, "kind": kind,
            "purpose": action.purpose, "parents": parents, "run_id": run_id, "expires_at": until.isoformat()}
    if material is not None:
        fingerprint = digest(material)
        s.add(TallyMaterial(record_id=record_id, content_hash=fingerprint, content=material, expires_at=until))
        data["material_hash"] = fingerprint
    record = TallyRecord(id=record_id, **signer(p), release_id=rel.row.id, action_id=action.id,
                         kind=kind, purpose=action.purpose, parents=parents, body=data, fingerprint=digest(data),
                         expires_at=until, run_id=run_id)
    s.add(record)
    return record


class Dispatch:
    def __init__(self, row: TallyAction):
        self.row, self.result, self.cost = row, None, {}

    def finish(self, result: TallyRecord, **cost: int) -> None:
        self.result = result.id
        self.cost = cost


@asynccontextmanager
async def dispatch(s: AsyncSession, p: Principal, action: TallyAction) -> AsyncIterator[Dispatch]:
    uid, token = action.id, action.lease
    action.state = "dispatched"
    s.add(event(p, uid, "dispatched", attempt=action.attempt))
    await s.commit()
    work = Dispatch(action)
    try:
        async with asyncio.timeout(action.reserved.get("timeout_s", 60)):
            yield work
        require(work.result, "no_result", "本次动作未提交结果。")
        async with lock("tally-fence:" + uid):
            current = await s.get(TallyAction, uid, populate_existing=True)
            require(current and current.lease == token and current.state == "dispatched"
                    and current.expires_at > utcnow(), "lease_lost", "动作执行权已失效。", status=409)
            current.result_id, current.state, current.consumed = work.result, "committed", work.cost
            s.add(event(p, uid, "committed", result=work.result, cost=work.cost))
            await s.commit()
    except BaseException as exc:
        await s.rollback()
        ambiguous = isinstance(exc, (TimeoutError, asyncio.CancelledError))
        if isinstance(exc, Refusal):
            failure = exc
            if exc.code == "workflow_quality":
                ambiguous = True
        elif ambiguous:
            failure = Refusal("dispatch_unknown", "动作已派发，等待核实回执。", status=409)
        else:
            log.exception("TallyGraph dispatch %s failed", uid)
            failure = Refusal("read_failed", "执行未完成，请核对授权、来源状态或执行记录。", status=409)
        async with lock("tally-fence:" + uid):
            current = await s.get(TallyAction, uid, populate_existing=True)
            if current and current.lease == token and current.state == "dispatched":
                current.failure = failure.wire()
                current.state = "unknown" if ambiguous else "failed"
                s.add(event(p, uid, current.state, failure=failure.wire()))
                await s.commit()
        if isinstance(exc, asyncio.CancelledError):
            raise
        failure.details["action_id"] = uid
        raise failure
