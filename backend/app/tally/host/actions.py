"""Cost reservation, single dispatch, fencing and atomic commit of semantic records."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from typing import AsyncIterator

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.cluster import fence
from app.cluster.mutex import lock
from app.data import table_versions
from app.db.base import SessionLocal, new_id, utcnow
from app.db.models import SourceSnapshot
from app.db.models_tally import TallyAction, TallyEvent, TallyHead, TallyMaterial, TallyPin, TallyRecord, TallyWindow

from .. import editions
from ..contracts import Json, Refusal, digest, require
from ..v2_contracts import INVESTIGATION_EDITION_V4
from .access import Release, event, grant_generation, identity, require_active_registration, signer, validate_actor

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
    snapshots = {sid: v for sid, v in vector.items() if v.get("snapshot")}
    async with lock("tally-action:" + unique), (table_versions.pin_lock() if snapshots else nullcontext()):
        fence.check()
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
        row.state, row.lease = "reserved", new_id()
        row.reserved = {**budget, "family": rel.row.family, "generation": rel.head.generation}
        row.expires_at = now + timedelta(seconds=budget.get("timeout_s", 60) + 90)
        for sid, version in snapshots.items():
            snap = await s.get(SourceSnapshot, version["snapshot"], populate_existing=True)
            require(snap and not snap.retired_at and snap.source_id == sid and snap.db_sha256
                    and version.get("sha", snap.db_sha256) == snap.db_sha256,
                    "snapshot_lost", "预览中的快照已失效，请重新规划。", status=409)
            await s.merge(TallyPin(action_id=row.id, snapshot_id=snap.id,
                                   expires_at=now + timedelta(days=getattr(rel.d.binding, "retention_days", 365))))
        s.add(event(p, row.id, "reserved", budget=budget, attempt=row.attempt))
        await s.commit()
        return row


def method_manifest(kind, body, scoped=False, unified=False):
    """Use the frozen Phase 1 registry for its original editions only."""
    from ..tae.analysis import EDITION_V2_2, EDITION_V3
    manifest = editions.active(kind, scoped, unified=unified)
    if kind == "investigation" and body.get("edition") == INVESTIGATION_EDITION_V4:
        manifest.update(edition=INVESTIGATION_EDITION_V4, fingerprint=INVESTIGATION_EDITION_V4, sources={})
    edition = body.get("analysis", {}).get("edition")
    if unified and kind == "analysis_v2" and edition in (EDITION_V2_2, EDITION_V3):
        manifest.update(edition=edition, fingerprint=edition)
    if unified and kind == "version" and body.get("bitemporal"):
        edition = "tae.bitemporal/3.0.0" if any("dag" in r for r in body.get("results", {}).values()) else "tae.bitemporal/2.2.0"
        manifest.update(edition=edition, fingerprint=edition)
    return manifest


def check_graph_method(data):
    sealed = data.get("method_manifest", {})
    expected = method_manifest(data["kind"], {**data, "analysis": {"edition": sealed.get("edition")}}, unified=True)
    require(data.get("unified") is True and not data.get("scoped") and sealed == expected,
            "method_unavailable", "原始计算方法或依赖版本未安装。", status=409)


def seal(s: AsyncSession, p: Principal, rel: Release, action: TallyAction, *, kind: str, body: Json,
         parents: list[str], uid: str | None = None, material: Json | None = None, run_id: str | None = None,
         ) -> TallyRecord:
    record_id = uid or new_id()
    until = utcnow() + timedelta(days=getattr(rel.d.binding, "retention_days", 365))
    unified = kind == "analysis_v2" or (kind == "version" and action.kind == "bitemporal")
    scoped = not unified and hasattr(rel.d, "program")
    data = {**body, "id": record_id, "release": rel.row.id, "manifest": rel.row.fingerprint,
            **({"unified": True} if unified else {"scoped": True} if scoped else {}),
            "method_manifest": method_manifest(kind, body, scoped, unified),
            "actor_id": identity(p), "action": action.id, "attempt": action.attempt, "kind": kind,
            "purpose": action.purpose, "parents": parents, "run_id": run_id, "expires_at": until.isoformat()}
    if action.reserved.get("full_results"):
        from .records import result_digest
        data["committed_result_digest"] = result_digest(data["results"])
    if material is not None:
        fingerprint = digest(material)
        s.add(TallyMaterial(record_id=record_id, content_hash=fingerprint, content=material, expires_at=until))
        data["material_hash"] = fingerprint
    record = TallyRecord(id=record_id, **signer(p), release_id=rel.row.id, action_id=action.id,
                         kind=kind, purpose=action.purpose, parents=parents, body=data, fingerprint=digest(data),
                         expires_at=until, run_id=run_id)
    s.add(record)
    from .learn_registration import edge
    edge(s, "release", rel.row.id, "record", record_id)
    if kind in ("investigation", "probe"):
        edge(s, "release", rel.row.id, "investigation", record_id)
    return record


async def execution_seal(s, action, results):
    """Reconcile both ordered execution transcripts with durable physical reads."""
    rows = list(await s.scalars(select(TallyEvent).where(
        TallyEvent.subject_id == action.id, TallyEvent.kind == "read_received")
        .execution_options(populate_existing=True)))
    rows.sort(key=lambda e: e.details["sequence"])
    statements = []
    for i, row in enumerate(rows):
        data = row.details
        group = data["evidence"]["statements"]
        require(row.actor_id == action.actor_id and data["attempt"] == action.attempt and data["sequence"] == i
                and data["queries"] == len(group) and data["rows"] == sum(q["rows"] for q in group),
                "receipt_gap", "读取回执与动作或实收消耗不一致。")
        statements.extend(group)
    from .records import result_digest, statements_of
    reused = action.reserved.get("reused", {})
    actual = [q for side in ("target", "reference", "00", "01", "10", "11")
              if side in results and side not in reused for q in statements_of(results[side])]
    require((statements or set(reused) == set(results)) and digest(statements) == digest(actual),
            "receipt_gap", "读取顺序或执行语句与回执不符。")
    seal = {"sides": {side: digest(value) for side, value in results.items()},
            "reads": digest([[row.id, row.details] for row in rows])}
    if action.reserved.get("full_results"):
        seal.update(committed_result_digest=result_digest(results), reused=reused)
    return seal


async def verify_execution(s, action, results, cost):
    """The independent commit event and the action must attest the same receipts."""
    seal = await execution_seal(s, action, results)
    if action.reserved.get("full_results"):
        record = await s.get(TallyRecord, action.result_id)
        require(record, "record_unavailable", "原件已不可用。", status=409)
        seal["record_fingerprint"] = record.fingerprint
    commits = list(await s.scalars(select(TallyEvent).where(
        TallyEvent.subject_id == action.id, TallyEvent.kind == "committed").execution_options(populate_existing=True)))
    require(len(commits) == 1 and commits[0].actor_id == action.actor_id
            and commits[0].details.get("result") == action.result_id
            and digest(commits[0].details["cost"]) == digest(action.consumed) == digest(dict(cost, execution=seal)),
            "action_mismatch", "原操作、执行回执或消耗与提交事件不一致。")


class Dispatch:
    """The only owner of query charges, including work discarded before sealing."""
    def __init__(self, row: TallyAction, session: AsyncSession, principal: Principal):
        self.row, self.session, self.principal = row, session, principal
        self.uid, self.token = row.id, row.lease
        self.budget = dict(row.reserved)
        self.result: str | None = None
        self.cost: Json = {"queries": 0, "rows": 0}
        self.pending: Json | None = None
        self.sequence = 0

    async def guard(self) -> None:
        await validate_actor(self.session, self.principal)
        if self.row.kind in ("query_v2", "bitemporal"):
            require(await grant_generation(self.session, self.principal) == self.budget["grant_generation"],
                    "stale_plan", "执行授权已变化，请重新预览。", status=409)
            for uid in self.budget["registrations"]:
                controls = self.budget.get("control_digests", {}).get(uid)
                await require_active_registration(self.session, uid, controls_digest=controls)
        for family, generation in self.budget.get("dependency_heads", {}).items():
            child = await self.session.get(TallyHead, family, populate_existing=True)
            require(child and not child.paused and child.generation == generation,
                    "approval_changed", "依赖发布或允许操作已变化。", status=409)
        head = await self.session.get(TallyHead, self.budget["family"], populate_existing=True)
        require(head and not head.paused and head.generation == self.budget["generation"],
                "approval_changed", "执行期间生效版本或允许操作已变更。", status=409)

    async def _checkpoint(self, kind: str, details: Json) -> None:
        # Each dispatch/receipt is durable before the next external read.
        s = self.session
        async with lock("tally-fence:" + self.uid):
            fence.check()
            if kind == "read_dispatched":
                await self.guard()
            current = await s.get(TallyAction, self.uid, populate_existing=True)
            require(current and current.lease == self.token and current.state == "dispatched"
                    and current.expires_at > utcnow(), "lease_lost", "本次读取的执行权已失效。", status=409)
            current.consumed = dict(self.cost, pending=self.pending)
            s.add(event(self.principal, self.uid, kind, attempt=current.attempt, **details))
            await s.commit()

    async def begin(self, coordinate: str, *, queries: int, request_hash: str) -> None:
        require(not self.pending and 0 < queries <= self.budget["queries"] - self.cost["queries"]
                and (self.row.kind in ("query_v2", "bitemporal") or self.cost["rows"] < self.budget["rows"]),
                "budget_exhausted", "没有剩余查询或行数额度。")
        self.pending = {"coordinate": coordinate, "queries": queries, "request_hash": request_hash}
        await self._checkpoint("read_dispatched", self.pending)

    async def received(self, coordinate: str, *, queries: int, rows: int, evidence: Json) -> None:
        require(self.pending and self.pending["coordinate"] == coordinate and queries >= 0 and rows >= 0,
                "wrong_receipt", "回执与派发的读取不一致。")
        ceiling = self.pending["queries"]
        self.cost["queries"] += queries
        self.cost["rows"] += rows
        self.pending = None
        await self._checkpoint("read_received", {"coordinate": coordinate, "queries": queries,
                                                  "rows": rows, "evidence": evidence, "sequence": self.sequence})
        self.sequence += 1
        require(queries <= ceiling and (self.row.kind in ("query_v2", "bitemporal") or self.cost["rows"] <= self.budget["rows"]),
                "budget_exceeded", "实际读取超过批准额度。")

    def finish(self, result: TallyRecord, **cost: int) -> None:
        require(not self.pending and cost.get("queries", 0) == self.cost["queries"]
                and cost.get("rows", 0) == self.cost["rows"],
                "receipt_gap", "已确认的消耗与提交结果不一致。")
        require(all(0 <= v <= self.budget[k] for k, v in cost.items() if k in self.budget),
                "budget_exceeded", "实际消耗超过批准额度。")
        self.result = result.id
        self.cost.update(cost)


@asynccontextmanager
async def dispatch(s: AsyncSession, p: Principal, action: TallyAction) -> AsyncIterator[Dispatch]:
    uid, token = action.id, action.lease
    async with lock("tally-action:" + action.dedupe):
        fence.check()
        action = await s.get(TallyAction, uid, populate_existing=True)
        require(action and action.lease == token and action.state == "reserved" and action.expires_at > utcnow(),
                "lease_lost", "本次预留已过期或失效。", status=409)
        action.state = "dispatched"
        s.add(event(p, uid, "dispatched", attempt=action.attempt))
        await s.commit()
    work = Dispatch(action, s, p)
    try:
        async with asyncio.timeout(action.reserved.get("timeout_s", 60)):
            yield work
        require(work.result, "no_result", "本次动作未提交结果。")
        # Finalize a pause and the last report eligibility check under the same
        # lock as delivery. Never hold it across a model call or a business read.
        distribution = lock("tally-distribution") if action.kind in ("report", "investigation_v4") else nullcontext()
        async with distribution, lock("tally-release:" + work.budget["family"]), lock("tally-fence:" + uid):
            fence.check()
            await work.guard()
            current = await s.get(TallyAction, uid, populate_existing=True)
            require(current and current.lease == token and current.state == "dispatched"
                    and current.expires_at > utcnow(), "lease_lost", "动作执行权已失效。", status=409)
            await s.flush()
            result = await s.get(TallyRecord, work.result)
            require(result and result.action_id == uid, "bad_result", "动作和结果的坐标不符。")
            if current.kind == "report":
                from .records import ensure_unpaused
                await ensure_unpaused(s, result.parents)
            if current.kind == "investigation_v4":
                work.cost["record_fingerprint"] = result.fingerprint
            if current.kind in ("query_v2", "bitemporal"):
                work.cost["execution"] = await execution_seal(s, current, result.body["results"])
                if current.reserved.get("full_results"):
                    work.cost["execution"]["record_fingerprint"] = result.fingerprint
            await s.execute(update(TallyPin).where(TallyPin.action_id == uid).values(expires_at=result.expires_at))
            current.result_id, current.state, current.consumed = work.result, "committed", work.cost
            s.add(event(p, uid, "committed", result=work.result, cost=work.cost))
            await s.commit()
    except BaseException as exc:
        await s.rollback()
        if isinstance(exc, fence.Fenced):
            raise
        ambiguous = bool(work.pending) or isinstance(exc, (TimeoutError, asyncio.CancelledError))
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
                current.consumed = {**current.consumed, **work.cost, "pending": work.pending,
                                    "settlement": "unconfirmed" if ambiguous else "failed"}
                current.failure = failure.wire()
                current.state = "unknown" if ambiguous else "failed"
                s.add(event(p, uid, current.state, failure=failure.wire()))
                await s.commit()
        if isinstance(exc, asyncio.CancelledError):
            raise
        failure.details["action_id"] = uid
        raise failure


async def settle(s: AsyncSession, p: Principal, uid: str, reason: str) -> Json:
    """Fence an unresolved read. This never fabricates a receipt or marks a result successful."""
    async with lock("tally-fence:" + uid):
        row = await s.get(TallyAction, uid, populate_existing=True)
        require(row and row.actor_id == identity(p) and p.via != "key", "missing_action", "操作不可用。", status=404)
        require(row.state == "unknown" or row.state in {"reserved", "dispatched"} and row.expires_at < utcnow(),
                "not_pending", "仅能核销超时或回执不明的动作。", status=409)
        require(not row.result_id and not await s.scalar(select(TallyRecord.id).where(TallyRecord.action_id == uid)),
                "existing_record", "存在已落库原件，不能核销。", status=409)
        s.add(event(p, uid, "abandoned", reason, previous=row.state, attempt=row.attempt, cost=row.consumed))
        ceiling = row.state != "reserved" and (row.consumed.get("pending") or not row.consumed)
        if ceiling:
            row.consumed = {**row.consumed, "settlement": "reserved_ceiling",
                            "charged": {k: v for k, v in row.reserved.items() if k in ("queries", "rows")}}
        else:
            row.consumed = {**row.consumed, "settlement": "not_sent" if row.state == "reserved" else "confirmed"}
        row.state, row.lease = "abandoned", new_id()
        await s.commit()
        return {"id": uid, "state": row.state, "consumed": row.consumed}


_last_cleanup: datetime | None = None


async def maintenance(now: datetime) -> None:
    """Logical expiry is checked synchronously on reads, deletion is batched."""
    global _last_cleanup
    if _last_cleanup and timedelta() <= now - _last_cleanup < timedelta(hours=1):
        return
    async with lock("tally-retention"), SessionLocal() as s:
        fence.check()
        expired = list(await s.scalars(select(TallyRecord).where(TallyRecord.expires_at <= now).limit(200)))
        if expired:
            ids = [r.id for r in expired]
            for record in expired:
                s.add(TallyEvent(subject_id=record.id, kind="expired", actor="系统留存策略", actor_id="system",
                                 details={"fingerprint": record.fingerprint, "action": record.action_id,
                                          "kind": record.kind, "expires_at": record.expires_at.isoformat()}))
            await s.execute(update(TallyWindow).where(TallyWindow.record_id.in_(ids)).values(decision={"expired": True}))
            await s.execute(delete(TallyRecord).where(TallyRecord.id.in_(ids)))
        await s.execute(delete(TallyMaterial).where(TallyMaterial.expires_at <= now))
        await s.execute(delete(TallyPin).where(TallyPin.expires_at <= now))
        await s.commit()
        if len(expired) < 200:
            _last_cleanup = now
