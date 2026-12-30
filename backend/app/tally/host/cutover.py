"""One versioned writer per tenant, space, object and purpose.

Registry updates and their audit receipts share a transaction. The router flushes
into its caller's session. HTTP commands commit at the host boundary.
"""
from __future__ import annotations

import json
from typing import Annotated

from pydantic import Field, StrictBool, StrictInt, StringConstraints, ValidationError
from sqlalchemy import LargeBinary, Text, cast, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import SessionTransactionOrigin

from app.api.deps import Principal, current_principal
from app.db.base import new_id, utcnow
from app.db.models_tally import TallyHead, TallyRecord, TallyRelease
from app.db.models_tally_v5 import TallyAuditEvent, TallyCutoverRoute, TallyTenantPolicy

from ..contracts import Contract, Json, Key, Refusal, require
from ..v2_contracts.phase5_platform import (
    CutoverPurpose,
    CutoverRegistryEntry,
    CutoverRouteDecision,
    CutoverSurface,
    FallbackRefusalCode,
    LegacyFallbackRefusal,
    TenantWorkspacePolicy,
    WriterAuthority,
    compute_cutover_decision_digest,
    compute_cutover_entry_digest,
    seal_audit_event,
    seal_cutover_decision,
    seal_cutover_entry,
)
from ..v2_contracts.tsm_ir import DefinitionGraph
from . import access


class _Scope(Contract):
    tenant_id: Key
    space_id: Key
    object_id: Key
    purpose: CutoverPurpose


class _Request(_Scope):
    surface: CutoverSurface
    authorized: StrictBool = True
    unmapped_filters: list[Annotated[Key, StringConstraints(strict=True, strip_whitespace=False)]] | None = Field(
        default=None, max_length=32
    )

    @classmethod
    def parse(cls, data: Json) -> _Request:
        try:
            return cls.model_validate(data)
        except ValidationError:
            raise Refusal("invalid_request", "请核对路由请求范围、入口和未映射的筛选键。", status=422) from None


class _Rollback(_Scope):
    expected_revision: StrictInt | None = None
    revision: StrictInt | None = None
    entry_id: Key | None = None


_REASONS: dict[FallbackRefusalCode, str] = {
    "unmapped_filter_dropped": "存在未映射的显式筛选条件，无法按原范围执行。",
    "unauthorized_cutover_object": "当前主体无权使用此对象或用途。",
    "tenant_mismatch": "租户与请求范围不一致。",
    "cutover_active": "当前入口、写入方或发布与已登记的路由不一致，禁止回退。",
    "release_unavailable": "路由指定的发布不存在、已切换或已暂停。",
}


def _denied(code: FallbackRefusalCode, **details) -> Refusal:
    status = 403 if code in ("unauthorized_cutover_object", "tenant_mismatch") else 409
    return Refusal(code, _REASONS[code], status=status, fallback_blocked=True, **details)


def _conflict() -> Refusal:
    return Refusal("cutover_revision_conflict", "路由修订或原写入方不一致，请刷新后重试。", status=409)


def _columns(entry: CutoverRegistryEntry) -> Json:
    return dict(entry_id=entry.entry_id, tenant_id=entry.tenant_id, space_id=entry.space_id,
                object_id=entry.object_id, purpose=entry.purpose, writer_authority=entry.writer_authority,
                release_id=entry.release_id, revision=entry.revision, actor_id=entry.updated_by,
                entry_digest=entry.entry_digest)


def _corrupt() -> Refusal:
    return Refusal("cutover_corrupt", "路由登记内容或摘要不一致，已阻止执行。", status=409, fallback_blocked=True)


def _verified(indexed: Json, body: object) -> CutoverRegistryEntry:
    if not isinstance(body, dict):
        raise _corrupt()
    try:
        entry = CutoverRegistryEntry.model_validate(body)
    except (ValueError, TypeError):
        raise _corrupt() from None
    if body != entry.wire() or indexed != _columns(entry):
        raise _corrupt()
    return entry


async def _scan_routes(s: AsyncSession, *targets: dict[str, str]) -> list[CutoverRegistryEntry]:
    """Match each complete target against either copy, then verify both copies of every candidate."""
    def matches(fields: Json) -> bool:
        return any(all(fields.get(k) == v for k, v in target.items()) for target in targets)

    # SQLite can store invalid UTF-8 as TEXT. Defer decoding until inside the per-row guard.
    r = TallyCutoverRoute
    columns = (r.id, r.entry_id, r.tenant_id, r.space_id, r.object_id, r.purpose,
               r.writer_authority, r.release_id, r.actor_id, r.entry_digest, r.revision)
    sqlite = s.get_bind(mapper=r).dialect.name == "sqlite"
    if sqlite:
        columns = tuple(cast(col, LargeBinary).label(col.key) for col in columns)
    query = select(*columns, cast(r.body, LargeBinary if sqlite else Text).label("raw_body"))
    entries = []
    for row in (await s.execute(query)).mappings():
        indexed = dict(row)
        damaged = False
        # Keep the remaining coordinates and the sealed copy usable for matching.
        for key, value in indexed.items():
            if isinstance(value, (bytes, bytearray, memoryview)):
                try:
                    decoded = bytes(value).decode("utf-8")
                    indexed[key] = int(decoded) if key == "revision" else decoded
                    if key == "revision" and str(indexed[key]) != decoded:
                        raise ValueError
                except (UnicodeDecodeError, ValueError, TypeError):
                    indexed[key] = None
                    damaged = True
        indexed.pop("id")
        try:
            body = json.loads(indexed.pop("raw_body"))
        except (ValueError, TypeError, RecursionError):
            body = None
        if matches(indexed) or (isinstance(body, dict) and matches(body)):
            if damaged:
                raise _corrupt()
            entries.append(_verified(indexed, body))
    return entries


def _guard_originals(s: AsyncSession) -> None:
    # An implicit flush during lookup must never turn a routing command into a write to an original.
    require(not any(isinstance(row, TallyRecord) for row in (*s.new, *s.dirty, *s.deleted)),
            "cutover_record_mutation", "切换只能更改路由，不能更改原件。", status=409)


async def _commit_command(s: AsyncSession) -> None:
    """Leave an explicit transaction or savepoint under its caller's control."""
    transaction = s.get_transaction()
    if (transaction and not s.in_nested_transaction()
            and transaction.sync_transaction.origin is SessionTransactionOrigin.AUTOBEGIN):
        await s.commit()


def _object_scope(space_id: str, object_id: str, purpose: CutoverPurpose):
    return (TallyCutoverRoute.space_id == space_id, TallyCutoverRoute.object_id == object_id,
            TallyCutoverRoute.purpose == purpose)


def _in_scope(s: AsyncSession, tenant_id: str, space_id: str) -> bool:
    return (s.info.get("tenant_id", tenant_id) == tenant_id and s.info.get("space_id", space_id) == space_id)


async def _actor_allowed(s: AsyncSession, actor_id: str, tenant_id: str, space_id: str) -> bool:
    """Honor a configured workspace allowlist independently of a client's authorization flag."""
    row = await s.scalar(select(TallyTenantPolicy).where(
        TallyTenantPolicy.tenant_id == tenant_id, TallyTenantPolicy.space_id == space_id
    ).execution_options(populate_existing=True))
    if row is None:
        return True
    try:
        policy = TenantWorkspacePolicy.model_validate(row.body)
    except ValidationError:
        return False
    return (policy.tenant_id == tenant_id and policy.space_id == space_id
            and policy.policy_digest == row.policy_digest and policy.revision == row.revision
            and actor_id in policy.allowed_actor_ids)


def _verify_release_coordinates(release: TallyRelease) -> None:
    if not isinstance(release.manifest, dict) or "definition" not in release.manifest:
        return
    try:
        d = access.definition(release)
        if isinstance(d, DefinitionGraph):
            signed = (d.space_id, d.object_id)
        else:
            signed = (d.binding.space_id, d.model.object_id)
    except (Refusal, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
        raise Refusal("cutover_corrupt", "发布清单或坐标不一致，已阻止执行。",
                      status=409, fallback_blocked=True) from None
    require((release.space_id, release.object_id) == signed,
            "cutover_corrupt", "发布清单空间或对象标识与索引不一致，已阻止执行。",
            status=409, fallback_blocked=True)


async def _release_refusal(s: AsyncSession, entry: CutoverRegistryEntry) -> FallbackRefusalCode | None:
    pair = (await s.execute(select(TallyRelease, TallyHead).join(
        TallyHead, TallyHead.family == TallyRelease.family
    ).where(TallyRelease.id == entry.release_id).execution_options(populate_existing=True))).one_or_none()
    if pair is None:
        return "release_unavailable"
    release, head = pair
    _verify_release_coordinates(release)
    if (not isinstance(release.manifest, dict) or release.id != entry.release_id or head.family != release.family
            or head.release_id != release.id or head.paused):
        return "release_unavailable"
    if release.space_id != entry.space_id or release.manifest.get("tenant_id", entry.tenant_id) != entry.tenant_id:
        return "tenant_mismatch"
    if release.object_id != entry.object_id:
        return "unauthorized_cutover_object"
    return None


async def _access_refusal(s: AsyncSession, p: Principal, entry: CutoverRegistryEntry) -> FallbackRefusalCode | None:
    purpose = entry.purpose if entry.purpose in ("workflow", "monitor", "report", "investigation") else "explore"
    try:
        await access.authorize(s, p, entry.release_id, purpose=purpose)
    except Refusal as exc:
        if exc.code in ("paused", "superseded", "manifest_mismatch", "registration_changed"):
            return "release_unavailable"
        return "unauthorized_cutover_object"
    except (ValidationError, KeyError, TypeError):
        # An unreadable stored definition must not cause a broader retry.
        return "release_unavailable"
    return None


def _audit(s: AsyncSession, actor_id: str, receipt: CutoverRegistryEntry | CutoverRouteDecision) -> None:
    # No request payload, filters, release manifest, or business values in telemetry.
    if isinstance(receipt, CutoverRegistryEntry):
        surface, action, outcome, code = receipt.enabled_surfaces[0], "set_cutover_route", "succeeded", None
        metadata = dict(entry_digest=receipt.entry_digest, revision=receipt.revision,
                        writer_authority=receipt.writer_authority)
    else:
        surface, action = receipt.surface, "resolve_cutover_route"
        outcome = "allowed" if receipt.allowed else "refused"
        code = receipt.refusal.code if receipt.refusal else None
        metadata = dict(decision_digest=receipt.decision_digest, revision=receipt.registry_revision,
                        writer_authority=receipt.resolved_authority)
    # Seal at the index precision so MySQL DATETIME(0) cannot round into the next second.
    event = seal_audit_event(event_id="evt_" + new_id(), tenant_id=receipt.tenant_id, space_id=receipt.space_id,
                             actor_id=actor_id, surface=surface, category="cutover", action=action, outcome=outcome,
                             refusal_code=code, metadata=dict(metadata, purpose=receipt.purpose),
                             recorded_at=utcnow().replace(microsecond=0))
    s.add(TallyAuditEvent(event_id=event.event_id, tenant_id=event.tenant_id, space_id=event.space_id,
                          actor_id=event.actor_id, surface=event.surface, category=event.category, action=event.action,
                          outcome=event.outcome, recorded_at=event.recorded_at, event_digest=event.event_digest,
                          body=event.wire()))


class SqlCutoverRouter:
    def __init__(self, session: AsyncSession, *, verify_release: bool = True, principal: Principal | None = None):
        self.session = session
        self.verify_release = verify_release
        self.principal = principal

    async def get_entry(
        self, tenant_id: str, space_id: str, object_id: str, purpose: CutoverPurpose
    ) -> CutoverRegistryEntry | None:
        if not _in_scope(self.session, tenant_id, space_id):
            raise _denied("tenant_mismatch")
        scope = dict(tenant_id=tenant_id, space_id=space_id, object_id=object_id, purpose=purpose)
        entries = await _scan_routes(self.session, scope)
        if len(entries) > 1:
            raise _corrupt()
        return entries[0] if entries else None

    async def set_entry(self, entry: CutoverRegistryEntry) -> CutoverRegistryEntry:
        _guard_originals(self.session)
        entry = CutoverRegistryEntry.model_validate(entry)
        s = self.session
        if not _in_scope(s, entry.tenant_id, entry.space_id):
            raise _denied("tenant_mismatch")
        if self.principal and not await _actor_allowed(s, access.identity(self.principal), entry.tenant_id, entry.space_id):
            raise _denied("unauthorized_cutover_object")
        existing = await self.get_entry(entry.tenant_id, entry.space_id, entry.object_id, entry.purpose)
        if (entry.revision != (existing.revision + 1 if existing else 1)
                or entry.previous_authority != (existing.writer_authority if existing else None)):
            raise _conflict()
        if entry.writer_authority == "tsm2" and self.verify_release:
            if code := await _release_refusal(s, entry):
                raise _denied(code)

        values = dict(_columns(entry), body=entry.wire())
        try:
            if existing is None:
                # The unique scope index arbitrates simultaneous first registrations.
                s.add(TallyCutoverRoute(**values))
            else:
                # Compare-and-swap also fences two writers that read the same revision on SQLite.
                result = await s.execute(update(TallyCutoverRoute).where(
                    TallyCutoverRoute.tenant_id == entry.tenant_id,
                    *_object_scope(entry.space_id, entry.object_id, entry.purpose),
                    TallyCutoverRoute.revision == existing.revision,
                    TallyCutoverRoute.entry_digest == existing.entry_digest,
                    TallyCutoverRoute.writer_authority == existing.writer_authority,
                ).values(**values))
                if result.rowcount != 1:
                    raise _conflict()
            _audit(s, entry.updated_by, entry)
            await s.flush()
        except IntegrityError:
            await s.rollback()
            raise _conflict() from None
        return entry

    async def resolve_route(
        self, *, surface: CutoverSurface, tenant_id: str, space_id: str, object_id: str, purpose: CutoverPurpose,
        authorized: bool = True, unmapped_filters: list[str] | None = None,
    ) -> CutoverRouteDecision:
        request = _Request.parse(dict(surface=surface, tenant_id=tenant_id, space_id=space_id, object_id=object_id,
                                      purpose=purpose, authorized=authorized, unmapped_filters=unmapped_filters))
        return await self._resolve(request)

    async def _resolve(self, q: _Request, *, expected_authority: WriterAuthority | None = None,
                       expected_release_id: str | None = None, actor_id: str | None = None) -> CutoverRouteDecision:
        s, p = self.session, self.principal
        _guard_originals(s)
        if p:
            identity = access.identity(p)
            if actor_id is not None and actor_id != identity:
                raise _denied("unauthorized_cutover_object")
            actor_id = identity
        filters = list(dict.fromkeys(q.unmapped_filters or []))
        code: FallbackRefusalCode | None = None
        entry = None
        # Check the audit destination before any user-controlled refusal or route lookup.
        if not _in_scope(s, q.tenant_id, q.space_id):
            code = "tenant_mismatch"
        elif actor_id is not None and not await _actor_allowed(s, actor_id, q.tenant_id, q.space_id):
            raise _denied("unauthorized_cutover_object")
        elif filters:
            code = "unmapped_filter_dropped"
        elif not q.authorized:
            code = "unauthorized_cutover_object"
        else:
            entry = await self.get_entry(q.tenant_id, q.space_id, q.object_id, q.purpose)
            if entry is None:
                # A different tenant's active binding cannot authorize a local legacy fallback.
                scope = dict(space_id=q.space_id, object_id=q.object_id, purpose=q.purpose)
                entries = await _scan_routes(s, scope)
                if any(e.tenant_id != q.tenant_id and e.writer_authority == "tsm2" for e in entries):
                    code = "tenant_mismatch"
            elif entry.writer_authority == "tsm2":
                if q.surface not in entry.enabled_surfaces:
                    code = "cutover_active"
                elif self.verify_release:
                    code = await _release_refusal(s, entry)
        authority = entry.writer_authority if entry else "legacy"
        release_id = entry.release_id if authority == "tsm2" else None
        if not code and ((expected_authority and authority != expected_authority)
                         or (expected_release_id and release_id != expected_release_id)):
            code = "cutover_active"
        if not code and p and entry and authority == "tsm2":
            code = await _access_refusal(s, p, entry)
        if code == "tenant_mismatch" and actor_id is not None:
            raise _denied(code)

        scope = dict(surface=q.surface, space_id=q.space_id, object_id=q.object_id, purpose=q.purpose)
        refusal = None
        if code:
            refusal = LegacyFallbackRefusal(**scope, code=code, reason=_REASONS[code], unmapped_filters=filters)
        decision = seal_cutover_decision(
            **scope, decision_id="dec_" + new_id(), tenant_id=q.tenant_id, resolved_authority=authority,
            release_id=release_id if not code else None, registry_revision=entry.revision if entry else 0,
            allowed=not code, refusal=refusal, decided_at=utcnow(),
        )
        if code != "tenant_mismatch":
            _audit(s, actor_id or "system", decision)
            await s.flush()
        return decision


async def set_cutover_route(s: AsyncSession, p: Principal, data: Json) -> Json:
    _guard_originals(s)
    await access.validate_actor(s, p)
    access.manager(p)
    try:
        if "entry_digest" in data:
            entry = CutoverRegistryEntry.model_validate(data)
            require(entry.updated_by == access.identity(p), "cutover_actor_mismatch", "路由签署人与当前主体不一致。",
                    status=403)
        else:
            fields = {"entry_id": "cut_" + new_id(), **data, "updated_at": utcnow(), "updated_by": access.identity(p)}
            entry = seal_cutover_entry(**fields)
    except ValidationError:
        raise Refusal("invalid_cutover_entry", "请核对路由登记字段和摘要。") from None
    result = await SqlCutoverRouter(s, principal=p).set_entry(entry)
    await _commit_command(s)
    return result.wire()


async def list_cutover_routes(
    s: AsyncSession, p: Principal, *, tenant_id: str | None = None, space_id: str | None = None
) -> list[Json]:
    await access.validate_actor(s, p)
    if "tenant_id" in s.info:
        if tenant_id is not None and tenant_id != s.info["tenant_id"]:
            raise _denied("tenant_mismatch")
        tenant_id = s.info["tenant_id"]
    if "space_id" in s.info:
        if space_id is not None and space_id != s.info["space_id"]:
            raise _denied("tenant_mismatch")
        space_id = s.info["space_id"]
    scope = {}
    if tenant_id is not None:
        scope["tenant_id"] = tenant_id
    if space_id is not None:
        scope["space_id"] = space_id
    entries = await _scan_routes(s, scope)
    entries.sort(key=lambda e: (e.tenant_id, e.space_id, e.object_id, e.purpose))
    result = []
    permissions = {}
    for entry in entries:
        workspace = (entry.tenant_id, entry.space_id)
        if workspace not in permissions:
            permissions[workspace] = await _actor_allowed(s, access.identity(p), *workspace)
        if not permissions[workspace]:
            continue
        if not p.at_least("builder") and (entry.writer_authority == "legacy" or await _access_refusal(s, p, entry)):
            continue
        result.append(entry.wire())
    return result


async def resolve_cutover_route(s: AsyncSession, p: Principal, data: Json) -> Json:
    _guard_originals(s)
    await access.validate_actor(s, p)
    decision = await SqlCutoverRouter(s, principal=p)._resolve(_Request.parse(data))
    await _commit_command(s)
    return decision.wire()


async def rollback_cutover_route(s: AsyncSession, p: Principal, data: Json) -> Json:
    _guard_originals(s)
    await access.validate_actor(s, p)
    access.manager(p)
    try:
        q = _Rollback.model_validate(data)
    except ValidationError:
        raise Refusal("invalid_cutover_request", "请核对回退范围和当前修订。") from None
    router = SqlCutoverRouter(s, principal=p)
    current = await router.get_entry(q.tenant_id, q.space_id, q.object_id, q.purpose)
    if (not current or current.writer_authority != "tsm2" or q.entry_id not in (None, current.entry_id)
            or q.expected_revision not in (None, current.revision) or q.revision not in (None, current.revision)):
        raise _conflict()
    rollback = seal_cutover_entry(**dict(
        current.wire(), revision=current.revision + 1, previous_authority="tsm2", writer_authority="legacy",
        release_id=None, rollback_routing_only=True, updated_at=utcnow(), updated_by=access.identity(p),
    ))
    result = await router.set_entry(rollback)
    await _commit_command(s)
    return result.wire()


async def enforce_surface_cutover(
    s: AsyncSession, *, surface: CutoverSurface, tenant_id: str, space_id: str, object_id: str,
    purpose: CutoverPurpose, authorized: bool = True, unmapped_filters: list[str] | None = None,
    expected_authority: WriterAuthority | None = None, expected_release_id: str | None = None,
    p: Principal | None = None, actor_id: str | None = None,
) -> CutoverRouteDecision:
    """Enforce a verified principal or an actor ID supplied by a trusted host adapter."""
    _guard_originals(s)
    request = _Request.parse(dict(surface=surface, tenant_id=tenant_id, space_id=space_id, object_id=object_id,
                                  purpose=purpose, authorized=authorized, unmapped_filters=unmapped_filters))
    if p is None:
        caller = current_principal()
        # A host-supplied identifier cannot override an authenticated request.
        if actor_id is None or caller.mode != "off":
            p = caller
    if p is not None:
        await access.validate_actor(s, p)
    elif not actor_id or not actor_id.strip():
        raise _denied("unauthorized_cutover_object")
    decision = await SqlCutoverRouter(s, principal=p)._resolve(
        request, expected_authority=expected_authority, expected_release_id=expected_release_id, actor_id=actor_id,
    )
    # Persist local refusals before callers unwind the execution or roll back a watch window.
    await _commit_command(s)
    if not decision.allowed:
        raise _denied(decision.refusal.code, unmapped_filters=decision.refusal.unmapped_filters)
    return decision


async def verified_object_routes(
    s: AsyncSession, *, object_id: str, purpose: CutoverPurpose,
) -> list[CutoverRegistryEntry]:
    """An altered index must not hide a sealed writer from a legacy caller."""
    return await _scan_routes(s, dict(object_id=object_id, purpose=purpose))


async def enforce_object_cutover_any_scope(
    s: AsyncSession, *, surface: CutoverSurface, object_id: str, purpose: CutoverPurpose,
    tenant_id: str | None = None, space_id: str | None = None, unmapped_filters: list[str] | None = None,
    p: Principal | None = None,
) -> CutoverRouteDecision | None:
    """Legacy metrics may lack both scope columns. Never infer permission from a missing default route."""
    entries = await verified_object_routes(s, object_id=object_id, purpose=purpose)
    if tenant_id is None or space_id is None:
        active = [entry for entry in entries if entry.writer_authority == "tsm2"]
        if len(active) > 1:
            # No unambiguous owner for an audit event. None of these writers permits a legacy query.
            raise _denied("cutover_active")
        if active:
            owner = active[0]
            if tenant_id not in (None, owner.tenant_id) or space_id not in (None, owner.space_id):
                raise _denied("tenant_mismatch")
            tenant_id, space_id = owner.tenant_id, owner.space_id
        elif not unmapped_filters:
            return None
    return await enforce_surface_cutover(
        s, surface=surface, tenant_id=tenant_id or s.info.get("tenant_id", "default"),
        space_id=space_id or s.info.get("space_id", "default"), object_id=object_id, purpose=purpose,
        unmapped_filters=unmapped_filters, expected_authority="legacy", p=p,
    )


async def enforce_release_cutover(
    s: AsyncSession, p: Principal, release_id: str, *, surface: CutoverSurface, purpose: CutoverPurpose,
) -> CutoverRouteDecision | None:
    """Guard a Tally writer using the release's actual scope, never caller-supplied object coordinates."""
    release = await s.get(TallyRelease, release_id, populate_existing=True)
    targets = [dict(release_id=release_id)]
    if release is not None:
        _verify_release_coordinates(release)
        targets.append(dict(space_id=release.space_id, object_id=release.object_id, purpose=purpose))
    # Verify release links before filtering by purpose, since purpose itself may have changed.
    entries = await _scan_routes(s, *targets)
    scopes = {(e.tenant_id, e.space_id, e.object_id) for e in entries if e.purpose == purpose}
    if not scopes:
        return None
    # Older releases have no tenant column. An unscoped request can only resolve an unambiguous binding.
    tenant_id = s.info.get("tenant_id")
    if tenant_id is None and release and isinstance(release.manifest, dict):
        tenant_id = release.manifest.get("tenant_id")
    if tenant_id is not None:
        scopes = {scope for scope in scopes if scope[0] == tenant_id}
    if len(scopes) != 1:
        raise _denied("tenant_mismatch")
    tenant_id, space_id, object_id = scopes.pop()
    return await enforce_surface_cutover(
        s, p=p, tenant_id=tenant_id, space_id=space_id, object_id=object_id,
        surface=surface, purpose=purpose, expected_authority="tsm2", expected_release_id=release_id,
    )


def verify_cutover_receipts_offline(entries: list[Json], decisions: list[Json]) -> bool:
    """Check the exact wires and all available routing links without opening a session."""
    if not isinstance(entries, list) or not isinstance(decisions, list):
        return False
    revisions = {}
    try:
        for raw in entries:
            entry = CutoverRegistryEntry.model_validate(raw)
            if raw != entry.wire() or entry.entry_digest != compute_cutover_entry_digest(raw):
                return False
            key = (entry.tenant_id, entry.space_id, entry.object_id, entry.purpose, entry.revision)
            if revisions.setdefault(key, entry) != entry:
                return False
        for (*scope, revision), entry in revisions.items():
            previous = revisions.get((*scope, revision - 1))
            if previous and entry.previous_authority != previous.writer_authority:
                return False
        for raw in decisions:
            decision = CutoverRouteDecision.model_validate(raw)
            if raw != decision.wire() or decision.decision_digest != compute_cutover_decision_digest(raw):
                return False
            key = (decision.tenant_id, decision.space_id, decision.object_id, decision.purpose, decision.registry_revision)
            entry = revisions.get(key)
            if entry and decision.resolved_authority != entry.writer_authority:
                return False
            if entry and decision.allowed and entry.writer_authority == "tsm2":
                if decision.release_id != entry.release_id or decision.surface not in entry.enabled_surfaces:
                    return False
    except (ValueError, TypeError):
        return False
    return True
