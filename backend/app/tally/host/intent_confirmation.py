"""One-use server challenges for the question owner, backed by immutable Tally events."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from secrets import token_hex
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.base import utcnow
from app.db.models import DataSource, SnapshotActivation
from app.db.models_identity import AuditEvent, GroupMember, User
from app.db.models_tally import TallyEvent

from .. import editions
from ..contracts import Contract, Refusal, digest, require
from ..tse import calendar, planning, reader
from ..tsm.binding import Tables
from ..tsm.graph import Scoped
from ..tsm.predicates import conjunction
from . import governance, native
from .access import authorize, event, identity, validate_actor


class Confirmation(Contract):
    model_config = ConfigDict(str_strip_whitespace=False, strict=True)
    token: str = Field(min_length=64, max_length=64)
    decision: Literal["accept", "reject"]
    segment_ids: list[str] = Field(default_factory=list, max_length=40)
    execution_id: str | None = Field(default=None, min_length=64, max_length=64)

    @model_validator(mode="after")
    def explicit(self):
        if self.decision == "accept":
            if not self.execution_id or not self.segment_ids or len(set(self.segment_ids)) != len(self.segment_ids):
                raise ValueError("请逐段核对并确认最终执行含义。")
        elif self.execution_id is not None or self.segment_ids:
            raise ValueError("拒绝确认时不能同时签认。")
        return self


async def person(s, p):
    require(p.mode != "off" and p.via == "session" and p.verified, "question_owner",
            "请由已登录的本人核对问数含义。", status=403)
    await validate_actor(s, p)
    return identity(p)


def today(rel):
    return utcnow().astimezone(ZoneInfo(rel.d.binding.calendar.zone)).date().isoformat()


def _clock(rel):
    cal = rel.d.binding.calendar
    now = utcnow()
    civil = now.astimezone(ZoneInfo(cal.zone)).date()
    business = civil - timedelta(days=int(now < calendar.cut(civil, cal)))
    shift = calendar.shift(business, now, cal) if cal.shifts else None
    return dict(civil=civil.isoformat(), business=business.isoformat(), shift=shift)


async def _metadata(s, p, rel, source_ids, bound=None):
    """The same metadata checks as planning, never a data query or a workflow run."""
    paths = {}
    approved = rel.row.manifest.get("contracts", {}).get("paths", {})
    for path in rel.d.binding.implementations:
        try:
            if isinstance(path, Tables):
                await governance.check_native(s, path, publishing=False)
                detail = (await reader.describe_sources(s, rel.d.program.links(), p)
                          if isinstance(rel.d, Scoped) else await reader.describe_tables(s, path, p))
            elif bound is None:
                detail = await native.publication(s, path, p, formal=False)
            else:
                detail = await native.preview(s, bound, path, p)
            require(detail["vector"] and (not source_ids or detail["vector"].keys() <= set(source_ids)),
                    "source_scope", "该路径超出选定来源。")
            require(governance.pin_metadata(detail) == approved.get(path.key),
                    "binding_drift", "来源或列契约已变化。")
            paths[path.key] = detail
        except Refusal as exc:
            paths[path.key] = {"error": exc.message, "code": exc.code}
    require(any("vector" in path for path in paths.values()), "no_metric_path",
            "当前授权范围内没有可核实的来源路径。", status=409)
    return paths


async def catalog_stamp(s, p, rel, source_ids):
    meta = await _metadata(s, p, rel, source_ids)
    sources = sorted({sid for path in meta.values() for sid in path.get("vector", {})})
    return digest([meta, rel.context, rel.head.updated_at.isoformat(), _clock(rel), await _access(s, p, sources)])


async def options(s, p, body, previous):
    from .gateway import catalog

    result = {}
    selected = body.source_ids or (previous.source_ids if previous else [])
    for item in (await catalog(s, p))["releases"]:
        uid = item["release_id"]
        if (item["paused"] or item["needs_types"] or "explore" not in item["uses"]
                or "C01" not in item["operations"] or (body.release_id and body.release_id != uid)
                or (previous and previous.release_id != uid)):
            continue
        try:
            rel = await authorize(s, p, uid, purpose="explore")
            stamp = await catalog_stamp(s, p, rel, selected)
        except Refusal:
            continue
        result["M" + str(len(result)+1)] = (rel, today(rel), stamp)
        require(len(result) <= 50, "no_metric", "请缩小本次目录范围。")
    require(result, "no_metric", "请核对已发布定义、授权来源和允许用途。")
    return result


async def _access(s, p, sources):
    """Include change history: granting access again must not revive an old answer."""
    uid = await person(s, p)
    user_version = await s.scalar(select(User.updated_at).where(User.id == uid))
    groups = (await s.execute(select(GroupMember.id, GroupMember.group_id)
                              .where(GroupMember.user_id == uid))).all()
    events = await s.scalars(select(AuditEvent.id).where(AuditEvent.subject_id.in_(
        {uid, *sources, *(g.group_id for g in groups)})))
    pins = await s.scalars(select(SnapshotActivation.id).where(SnapshotActivation.source_id.in_(sources)))
    versions = (await s.execute(select(DataSource.id, DataSource.updated_at, DataSource.current_snapshot_id)
                                .where(DataSource.id.in_(sources)))).all()
    require(user_version and len(versions) == len(sources), "scope_changed", "账号或来源已变化。", status=403)
    return digest([uid, p.username, p.mode, p.role, sorted(p.groups), user_version.isoformat(),
                   sorted((g.id, g.group_id) for g in groups), sorted(events), sorted(pins),
                   sorted((r.id, r.updated_at.isoformat(), r.current_snapshot_id) for r in versions)])


def execution_bound(bound, logic):
    """For planning only, after bind and exact recovery of all question clauses.

    The manual wire can carry only a list, which facts.match executes as
    all leaves in order. Materials require the explicit tree for a multi-leaf
    question. No change to the wire, no inference from an unbound question.
    """
    q = bound.request
    if isinstance(bound.definition, Scoped) or not q.question or len(q.filters) < 2:
        return bound
    expected = conjunction(list(range(len(q.filters))))
    require(q.logic is None and digest(logic) == digest(expected), "unsupported_logic",
            "该手工定义只能原序执行已明确的共同限定。")
    return replace(bound, request=q.model_copy(update={"logic": expected}))


async def binding(s, p, rel, q, logic):
    from .service import check_enabled, demands

    bound = execution_bound(planning.bind(rel.d, q, "explore"), logic)
    needs = demands(bound)
    required = sorted(n["operation"] for n in needs if n["required"])
    check_enabled(rel, set(required))
    meta = await _metadata(s, p, rel, q.source_ids, bound)
    plan = planning.plan(bound, needs, meta, context=rel.context)
    require(plan["status"] == "ready", "question_unavailable", "没有完整承接所有约束与目标的获准路径。")
    chosen = next(c for c in plan["choices"] if c["key"] == plan["selected"])
    sources = sorted(chosen["source"]["vector"])
    access = await _access(s, p, sources)
    methods = [editions.active(kind, isinstance(rel.d, Scoped)) for kind in ("observation", "analysis")]
    stamp = digest([access, rel.context, rel.head.updated_at.isoformat(), methods, plan["plan_id"]])
    return dict(path=chosen["key"], sources=sources, required=required, stamp=stamp,
                windows=bound.windows, clock=_clock(rel))


def _preview_id(uid, key):
    return digest(["question_preview", uid, key])[:32]


def _resolution_id(preview_id):
    # Acceptance and refusal contend for one existing primary key, also on SQLite.
    return digest(["question_resolution", preview_id])[:32]


def input_hash(body):
    return digest(body.model_dump(mode="json", exclude={"confirmation"}))


def _valid(offer):
    require(offer and offer.kind == "question_preview" and offer.verified
            and isinstance(offer.details, dict) and isinstance(offer.details.get("proposal"), dict)
            and offer.details.get("seal") == digest([offer.id, offer.actor_id, offer.subject_id,
                                                     offer.created_at.isoformat(), offer.details.get("proposal")]),
            "invalid_confirmation", "原始预览不存在或已变化。", status=409)
    require(offer.created_at <= utcnow() < offer.created_at + timedelta(minutes=10),
            "expired_confirmation", "问数确认已过期，请重新核对。", status=409)


async def _latest(s, uid, subject):
    return await s.scalar(select(TallyEvent).where(
        TallyEvent.subject_id == subject, TallyEvent.actor_id == uid,
        TallyEvent.kind.in_(("question_preview", "bound_question", "question_rejected")))
        .order_by(TallyEvent.created_at.desc(), TallyEvent.id.desc()).limit(1)
        .execution_options(populate_existing=True))


async def offer(s, p, subject, proposal):
    uid = await person(s, p)
    key = token_hex(32)
    row = event(p, subject, "question_preview", proposal=proposal)
    row.created_at = utcnow()
    row.id = _preview_id(uid, key)
    row.details["seal"] = digest([row.id, uid, subject, row.created_at.isoformat(), proposal])
    preview = proposal["preview"]
    result = dict(preview=preview, confirmation=dict(token=key, execution_id=digest(preview),
                  expires_at=(row.created_at + timedelta(minutes=10)).isoformat()))
    s.add(row)
    await s.commit()
    return result


async def pending(s, p, body):
    uid = await person(s, p)
    row = await s.get(TallyEvent, _preview_id(uid, body.confirmation.token),
                      populate_existing=True, with_for_update=True)
    _valid(row)
    require(row.actor_id == uid and row.details["proposal"]["input_hash"] == input_hash(body),
            "invalid_confirmation", "确认主体或问数输入已变化。", status=409)
    require((await _latest(s, uid, row.subject_id)).id == row.id
            and not await s.get(TallyEvent, _resolution_id(row.id)),
            "used_confirmation", "此预览已作答或已有更新，请重新核对。", status=409)
    return row


def receipt(row, choice):
    preview = row.details["proposal"]["preview"]
    require(choice.segment_ids == [item["id"] for item in preview["segments"]]
            and choice.execution_id == digest(preview),
            "invalid_confirmation", "请逐一确认当前版本的分段及执行含义。", status=409)
    return dict(preview_id=row.id, event_id=_resolution_id(row.id), issued_at=row.created_at.isoformat(),
                confirmed_at=utcnow().isoformat(), actor=digest(row.actor_id), decision="accept",
                segment_ids=choice.segment_ids, execution_id=choice.execution_id,
                proposal_hash=digest(row.details["proposal"]))


async def settle(s, p, row, details=None):
    uid = await person(s, p)
    _valid(row)
    require(row.actor_id == uid and (await _latest(s, uid, row.subject_id)).id == row.id,
            "used_confirmation", "问数预览已失效。", status=409)
    if details is None:
        action = event(p, row.subject_id, "question_rejected", preview_id=row.id)
    else:
        action = event(p, row.subject_id, "bound_question", **details)
        action.created_at = datetime.fromisoformat(details["confirmation"]["confirmed_at"])
    action.id = _resolution_id(row.id)
    s.add(action)
    try:
        await s.commit()
    except IntegrityError as exc:
        await s.rollback()
        raise Refusal("used_confirmation", "本次预览已有处置。", status=409) from exc


def verify_receipt(trace):
    proof = trace["confirmation"]
    preview = trace["preview"]
    issued = datetime.fromisoformat(proof["issued_at"])
    confirmed = datetime.fromisoformat(proof["confirmed_at"])
    require(issued.utcoffset() is not None and confirmed.utcoffset() is not None
            and isinstance(proof["actor"], str) and len(proof["actor"]) == 64
            and proof["decision"] == "accept" and proof["event_id"] == _resolution_id(proof["preview_id"])
            and proof["proposal_hash"] == digest({k: v for k, v in trace.items() if k != "confirmation"})
            and proof["segment_ids"] == [item["id"] for item in preview["segments"]]
            and proof["execution_id"] == digest(preview)
            and issued <= confirmed < issued + timedelta(minutes=10),
            "intent_drift", "分段、执行含义或原确认回执不符。")


async def accepted(s, p, subject):
    uid = await person(s, p)
    row = await _latest(s, uid, subject)
    require(row and row.kind == "bound_question" and row.verified
            and isinstance(row.details, dict) and row.details.get("schema") == 4,
            "unbound_question", "请先由本人确认本次问数解释。", status=409)
    result = row.details
    proof = result.get("confirmation") or {}
    require(isinstance(proof, dict) and proof.get("event_id") == row.id and proof.get("actor") == digest(uid)
            and isinstance(proof.get("preview_id"), str) and proof.get("confirmed_at") == row.created_at.isoformat()
            and row.created_at <= utcnow(),
            "invalid_confirmation", "不能核实原确认身份。", status=409)
    original = await s.get(TallyEvent, proof["preview_id"], populate_existing=True)
    _valid(original)
    require(original.subject_id == subject and original.actor_id == uid
            and original.created_at.isoformat() == proof.get("issued_at")
            and original.details["proposal"] == {k: v for k, v in result.items() if k != "confirmation"},
            "invalid_confirmation", "原预览与问数回执不一致。", status=409)
    return result
