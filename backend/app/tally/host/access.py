"""Identity and current-use checks. Never trust a principal, purpose or source hash from a request."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.auth import current_mode
from app.db.models import DataSource
from app.db.models_tally import TallyEvent, TallyHead, TallyRelease

from ..contracts import Json, Refusal, digest, require
from ..tse.reader import domain
from ..tsm.binding import Definition
from ..tsm import graph
from ..tsm.capabilities import restriction
from . import execution_view


def identity(p: Principal) -> str:
    require(p.mode == current_mode(), "identity_changed", "登录方式已经切换，请重新认证。", status=401)
    if p.mode == "off":
        return "off"
    require(p.verified and p.user_id and p.username, "login_required", "登录后使用语义服务。", status=401)
    return str(p.user_id)


async def validate_actor(s: AsyncSession, p: Principal) -> None:
    """Revalidate the actor between external reads and before releasing results."""
    from app.auth import keys, personal_keys_enabled
    from app.auth.sessions import groups_of
    from app.db.models_identity import AccessKey, User

    uid = identity(p)
    if p.mode == "off":
        return
    user = await s.get(User, uid, populate_existing=True)
    require(user and not user.disabled and user.username == p.username
            and set(p.groups) == set(await groups_of(s, user.id)),
            "identity_changed", "账号或群组权限已变化，请重新规划。", status=403)
    if p.via == "key":
        key = await s.get(AccessKey, p.key_id, populate_existing=True)
        require(key and key.owner_user_id == user.id and keys.state_of(key, user) == "active"
                and (user.kind == keys.SERVICE_KIND or personal_keys_enabled())
                and keys.principal_for_key(key, user, p.groups, p.mode) == p,
                "key_changed", "密钥权限已经变化。", status=403)
    else:
        require(p.via == "session" and p.role == user.role and user.kind == "person",
                "identity_changed", "当前身份不再适用于本次操作。", status=403)


def signer(p: Principal) -> Json:
    return {"actor": p.username or "本地工作区", "actor_id": identity(p), "verified": p.verified and p.mode != "off"}


def event(p: Principal, subject_id: str, kind: str, reason: str = "", **details: Any) -> TallyEvent:
    return TallyEvent(**signer(p), subject_id=subject_id, kind=kind, reason=reason, details=details)


def manager(p: Principal, *, admin: bool = False) -> None:
    identity(p)
    require(p.via != "key" and p.at_least("admin" if admin else "builder"), "manage_required",
            "需要管理员权限。" if admin else "需要搭建者权限。", status=403)


def audience(p: Principal, d: Definition) -> bool:
    identity(p)
    if p.via == "key" and p.app_ids is not None:
        return False
    return p.at_least("builder") or p.username in d.binding.readers or bool(set(p.groups) & set(d.binding.reader_groups))


def definition(row: TallyRelease) -> Definition:
    require(row and digest(row.manifest) == row.fingerprint and row.id == row.manifest["release_id"]
            and row.family == row.manifest["family"] and row.version == row.manifest["version"],
            "manifest_mismatch", "发布清单内容或身份不一致，已阻止使用。", status=409)
    return graph.decode(row.manifest["definition"])


@dataclass(frozen=True)
class Release:
    row: TallyRelease
    head: TallyHead
    d: Definition

    @property
    def context(self) -> Json:
        return {"release_id": self.row.id, "manifest": self.row.fingerprint, "version": self.row.version,
                "generation": self.head.generation, "model_revision": self.row.manifest["model_revision"],
                "binding_revision": self.row.manifest["binding_revision"],
                "evidence_revision": self.row.manifest.get("evidence_revision"), "disabled": self.head.disabled}


async def authorize(s: AsyncSession, p: Principal, release_id: str, *, purpose: str | None = None,
                    historical: bool = False) -> Release:
    row = await s.get(TallyRelease, release_id)
    require(row, "unavailable", "所选发布不存在或无权访问。", status=404)
    d = definition(row)
    head = await s.get(TallyHead, row.family, populate_existing=True)
    require(head and audience(p, d), "unavailable", "所选发布不存在或无权访问。", status=404)
    if head.release_id != row.id:
        current = definition(await s.get(TallyRelease, head.release_id))
        require(audience(p, current), "permission_changed", "当前已无权访问该口径。", status=403)
        require(historical or purpose == "restate", "superseded", "当前版本已切换，请重新选择。", status=409)
    if not historical:
        require(not head.paused, "paused", "此绑定已暂停新执行。", status=409)
    if purpose:
        require(purpose in d.binding.uses, "use_denied", "此发布未批准指定用途。", status=403)
    return Release(row, head, d)


async def current_sources(s: AsyncSession, p: Principal, vector: Json) -> None:
    for sid, expected in vector.items():
        source = await s.get(DataSource, sid, populate_existing=True)
        require(source and source.enabled and source.readonly and domain(source, p) == expected["domain"],
                "scope_changed", "原始来源当前不可用，或读者的可见范围与原件不同。", status=403)


def descriptor(release: Release, p: Principal) -> Json:
    d, row, head = release.d, release.row, release.head
    m, b = d.model, d.binding
    description, population = execution_view.describe(d)
    item = {**release.context, "learned": isinstance(d, graph.Scoped),
            "needs_types": isinstance(d, graph.Scoped) and not d.program.domains, "active": head.release_id == row.id, "paused": head.paused, "space_id": row.space_id,
            "object_id": m.object_id, "binding_key": b.key, "name": m.name, "aliases": m.aliases,
            "description": description, "population": population, "owner": m.owner, "unit": m.unit,
            "format": m.format, "digits": m.digits, "output": m.output, "basis": m.basis,
            "dimensions": {k: dim.wire() for k, dim in m.dimensions.items()},
            "calendar": b.calendar.wire(), "created_at": row.created_at.isoformat(), "uses": b.uses,
            "operations": [op for op in m.policy.allowed if not restriction(m, op, head.disabled)],
            "references": {k: {"kind": r.kind, "label": r.label, "period": r.period.wire()}
                           for k, r in b.references.items()},
            "hypotheses": {k: {"label": h.label, "subject": h.subject, "alternative": h.alternative,
                               "category": h.category, "signal": h.signal, "mode": h.mode,
                               "limit": h.evidence_limit} for k, h in m.hypotheses.items() if k in b.evidence},
            "inquiry_scopes": {k: case.wire() for k, case in b.inquiry_scopes.items()}
            if not restriction(m, "C09", head.disabled) and "investigation" in b.uses else {},
            "paths": [{"key": path.key, "kind": path.kind} for path in b.implementations],
            "scalar": m.scalar, "ratio": m.ratio, "additive": m.additive(m.output), "formula": bool(m.formulas),
            "comparison": m.policy.compare, "direction": m.policy.direction,
            "measures": {k: v.wire() for k, v in m.measures.items()},
            "formulas": {k: v.wire() for k, v in m.formulas.items()}}
    if p.at_least("builder"):
        item.update(approved_by=row.actor, verified=row.verified, binding_basis=b.basis)
    return item


async def resolve_person(s: AsyncSession, *, uid: str | None = None, name: str | None = None) -> Principal:
    """Rebuild today's human principal for scheduled or addressed operations."""
    from app.auth.sessions import principal_of
    from app.db.models import User

    mode = current_mode()
    if mode == "off":
        require(uid == "off" and not name, "identity_changed", "未开启登录，不能解析实名收件人或代为运行。", status=403)
        return Principal(username=None, mode="off", via="off")
    require(uid != "off" and bool(uid) != bool(name), "identity_changed", "登录模式或主体发生变化。", status=403)
    user = await s.scalar(select(User).where(User.id == uid if uid else User.username == name)
                          .execution_options(populate_existing=True))
    require(user and not user.disabled and user.kind == "person", "person_unavailable", "无法使用指定账号。", status=403)
    return await principal_of(s, user, mode)
