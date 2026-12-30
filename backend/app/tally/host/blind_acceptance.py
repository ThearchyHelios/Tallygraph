"""Chapter 12 frozen-core snapshots and offline, tenant-scoped acceptance receipts."""
from __future__ import annotations

import hashlib
import os
import stat
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import PureWindowsPath

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.base import new_id, utcnow
from app.db.models_tally_v5 import TallyAuditEvent, TallyBlindReceipt, TallyExchangeRecord, TallyTenantPolicy
from app.tally.contracts import Json, Refusal, digest, require
from app.tally.v2_contracts.phase5_platform import (
    AuditMetricEvent, BlindAcceptanceReceipt, BlindEnterpriseCaseSpec, FrozenCoreFileHash,
    FrozenCoreManifest, TenantWorkspacePolicy, _require_canonical_relpath, seal_audit_event, seal_frozen_manifest,
)

from . import access


def _snapshot_files(repo_root: str, roots: list[str]) -> list[FrozenCoreFileHash]:
    """Open each component relative to its pinned parent, never following a symlink."""
    files: dict[str, FrozenCoreFileHash] = {}
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

    def visit(parent: int, name: str, path: str) -> None:
        if path in files:
            return
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
        require(not stat.S_ISLNK(mode), "invalid_core_path", "冻结范围不能包含符号链接。")
        if "__pycache__" in path.split("/"):
            return
        if stat.S_ISDIR(mode):
            require(len(path) <= 256, "invalid_core_path", "冻结路径过长。")
            directory = os.open(name, flags | os.O_DIRECTORY, dir_fd=parent)
            try:
                for child in sorted(os.listdir(directory)):
                    visit(directory, child, path + "/" + child)
            finally:
                os.close(directory)
        elif stat.S_ISREG(mode) and name != ".DS_Store" and not name.endswith((".pyc", ".pyo")):
            require(len(files) < 2000, "invalid_core_snapshot", "冻结文件数量超过限制。")
            with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
                require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "invalid_core_path", "冻结文件类型已变更。")
                sha = hashlib.sha256()
                size = 0
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    sha.update(chunk)
            files[path] = FrozenCoreFileHash(relative_path=path, sha256=sha.hexdigest(), byte_size=size)

    with ExitStack() as stack:
        repo = os.open(repo_root, flags | os.O_DIRECTORY)
        stack.callback(os.close, repo)
        for root in roots:
            parts = root.split("/")
            with ExitStack() as parents:
                parent = repo
                for part in parts[:-1]:
                    parent = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
                    parents.callback(os.close, parent)
                visit(parent, parts[-1], root)
    return [files[path] for path in sorted(files)]


class FrozenCoreBlindRunner:
    def snapshot_frozen_core(
        self, repo_root: str, *, git_commit: str, core_roots: list[str], captured_at: datetime | None = None
    ) -> FrozenCoreManifest:
        try:
            require(isinstance(core_roots, list) and len(core_roots) <= 16,
                    "invalid_core_path", "冻结范围必须是至多 16 个相对路径。")
            for root in core_roots:
                require(isinstance(root, str) and len(root) <= 256 and not PureWindowsPath(root).drive,
                        "invalid_core_path", "冻结范围必须是仓库内的相对路径。")
                _require_canonical_relpath(root, "core_roots")
            require(len(set(core_roots)) == len(core_roots), "invalid_core_path", "冻结路径不能重复。")
            roots = sorted(core_roots)
            files = _snapshot_files(repo_root, roots)
            require(files, "empty_core_snapshot", "冻结范围内没有可用文件。")
            return seal_frozen_manifest(git_commit=git_commit, captured_at=captured_at or utcnow(),
                                        core_roots=roots, files=files)
        except FileNotFoundError as exc:
            raise Refusal("empty_core_snapshot", "冻结范围不存在或文件已移除。") from exc
        except (OSError, ValueError, TypeError) as exc:
            raise Refusal("invalid_core_snapshot", "无法读取或核对冻结范围、时间与提交版本。") from exc

    def verify_receipt_offline(
        self, receipt: BlindAcceptanceReceipt | Json, *, spec: BlindEnterpriseCaseSpec,
        manifest_before: FrozenCoreManifest, manifest_after: FrozenCoreManifest,
    ) -> BlindAcceptanceReceipt:
        """Revalidate both nested instances and raw wires. No file, source or model access."""
        try:
            before = FrozenCoreManifest.model_validate(manifest_before)
            after = FrozenCoreManifest.model_validate(manifest_after)
            case = BlindEnterpriseCaseSpec.model_validate(spec)
            result = BlindAcceptanceReceipt.model_validate(receipt)
        except (ValueError, TypeError, OverflowError) as exc:
            raise _mismatch() from exc
        # Reject edits hidden by coercion, trimming or the restoration of default fields.
        for raw, model in ((manifest_before, before), (manifest_after, after), (spec, case), (receipt, result)):
            if raw != (model.wire() if isinstance(raw, dict) else model):
                raise _mismatch()
        if (after.captured_at.astimezone(UTC) <= before.captured_at.astimezone(UTC)
                or after.manifest_digest == before.manifest_digest):
            raise Refusal("blind_receipt_mismatch", "执行前后的冻结核心快照必须具有严格递增的采集时间与独立快照摘要。", status=409)
        if (
            result.case_id != case.case_id or result.tenant_id != case.tenant_id or result.space_id != case.space_id
            or before.core_digest != case.frozen_core_digest
            or result.frozen_core_digest_before != before.core_digest
            or result.frozen_core_digest_after != after.core_digest
            or result.frozen_manifest_digest_before != before.manifest_digest
            or result.frozen_manifest_digest_after != after.manifest_digest
            or not set(case.required_stages).issubset(stage.stage for stage in result.stages)
        ):
            raise _mismatch()
        # The sealed contract already requires parity, a zero floor and all four
        # guards on every accepted stage. The case also binds the required sets.
        if result.accepted and (
            not set(case.database_dialects).issubset(result.database_dialects_verified)
            or not set(case.expected_refusal_controls).issubset(result.refusal_controls_verified)
        ):
            raise _mismatch()
        return result


def _mismatch() -> Refusal:
    return Refusal("blind_receipt_mismatch", "盲验回执、用例或冻结清单不匹配。", status=409)


def _verify_bundle(data: Json) -> BlindAcceptanceReceipt:
    if not isinstance(data, dict) or set(data) != {"receipt", "spec", "manifest_before", "manifest_after"}:
        raise _mismatch()
    result = FrozenCoreBlindRunner().verify_receipt_offline(
        data["receipt"], spec=data["spec"], manifest_before=data["manifest_before"], manifest_after=data["manifest_after"]
    )
    access.check_labels((), [stage.detail for stage in result.stages] + result.historical_tags_replayed
                        + [uid for stage in result.stages for uid in stage.record_ids])
    return result


def session_tenant(s: AsyncSession, tenant_id: str | None) -> str | None:
    """A host-bound tenant also constrains unfiltered lists and administrator access."""
    if "tenant_id" not in s.info:
        return tenant_id
    bound = s.info["tenant_id"]
    require(isinstance(bound, str) and bound and tenant_id in (None, bound),
            "tenant_mismatch", "请求租户与当前会话不匹配。", status=403)
    return bound


def scope_allows(p: Principal, policy: TallyTenantPolicy | None, *, owner: str | None = None) -> bool:
    """Unconfigured scopes cannot expose one actor's stored artifacts to another."""
    if p.at_least("admin"):
        return True
    actor = access.identity(p)
    if policy is None:
        return owner is None or actor == owner
    try:
        rule = TenantWorkspacePolicy.model_validate(policy.body)
    except ValueError as exc:
        raise Refusal("tenant_policy_corrupt", "租户策略无法验真。", status=409) from exc
    require(policy.body == rule.wire() and (rule.tenant_id, rule.space_id, rule.revision, rule.policy_digest) ==
            (policy.tenant_id, policy.space_id, policy.revision, policy.policy_digest),
            "tenant_policy_corrupt", "租户策略归属或摘要不一致。", status=409)
    return actor in rule.allowed_actor_ids


async def require_scope(s: AsyncSession, p: Principal, tenant_id: str, space_id: str) -> None:
    session_tenant(s, tenant_id)
    policy = await s.scalar(select(TallyTenantPolicy).where(
        TallyTenantPolicy.tenant_id == tenant_id, TallyTenantPolicy.space_id == space_id
    ).execution_options(populate_existing=True))
    require(scope_allows(p, policy), "tenant_denied", "无权访问此租户空间。", status=403)


def artifact_query(s: AsyncSession, model: type[TallyBlindReceipt] | type[TallyExchangeRecord],
                   tenant_id: str | None, space_id: str | None):
    tenant_id = session_tenant(s, tenant_id)
    stmt = select(model, TallyTenantPolicy).outerjoin(TallyTenantPolicy, and_(
        TallyTenantPolicy.tenant_id == model.tenant_id, TallyTenantPolicy.space_id == model.space_id,
    ))
    if tenant_id is not None:
        stmt = stmt.where(model.tenant_id == tenant_id)
    if space_id is not None:
        stmt = stmt.where(model.space_id == space_id)
    return stmt.order_by(model.created_at.desc(), model.id.desc()).execution_options(populate_existing=True)


async def read_artifacts(s: AsyncSession, stmt, mismatch: Refusal):
    """Translate corrupt stored JSON/text while preserving unrelated database failures."""
    try:
        return await s.execute(stmt)
    except OperationalError as exc:
        # sqlite3 decodes TEXT before the ORM can validate the signed document.
        if s.get_bind().dialect.name != "sqlite" or "decode to UTF-8" not in str(exc.orig):
            raise
        raise mismatch from exc
    except (ValueError, RecursionError) as exc:
        raise mismatch from exc


async def save_blind_receipt(s: AsyncSession, p: Principal, data: Json) -> Json:
    await access.validate_actor(s, p)
    access.manager(p)
    receipt = _verify_bundle(data)
    await require_scope(s, p, receipt.tenant_id, receipt.space_id)
    actor = access.identity(p)
    uid = new_id()
    # The receipt seals both manifests, but not the declared case. Bind the
    # entire accepted input to an independent append-only event in the same commit.
    body = {key: value if isinstance(value, dict) else value.wire() for key, value in data.items()}
    audit = seal_audit_event(
        event_id="blind." + uid, tenant_id=receipt.tenant_id, space_id=receipt.space_id, actor_id=actor,
        surface="harness_diagnostics", category="blind_acceptance", action="save_blind_receipt",
        outcome="succeeded", recorded_at=utcnow().replace(microsecond=0),
        metadata={"receipt_digest": receipt.receipt_digest, "body_digest": digest(body)},
    )
    s.add(TallyBlindReceipt(
        id=uid, receipt_id=receipt.receipt_id, case_id=receipt.case_id, tenant_id=receipt.tenant_id,
        space_id=receipt.space_id, actor_id=actor, frozen_core_digest=receipt.frozen_core_digest_before,
        frozen_manifest_digest=receipt.frozen_manifest_digest_before, accepted=receipt.accepted,
        body=body, receipt_digest=receipt.receipt_digest,
    ))
    s.add(TallyAuditEvent(
        id=uid, event_id=audit.event_id, tenant_id=audit.tenant_id, space_id=audit.space_id, actor_id=actor,
        surface=audit.surface, category=audit.category, action=audit.action, outcome=audit.outcome,
        recorded_at=audit.recorded_at, body=audit.wire(), event_digest=audit.event_digest,
    ))
    try:
        await s.commit()
    except IntegrityError as exc:
        await s.rollback()
        raise Refusal("blind_receipt_conflict", "盲验回执编号已存在。", status=409) from exc
    return receipt.wire()


def _stored_receipt(row: TallyBlindReceipt, event: TallyAuditEvent | None) -> BlindAcceptanceReceipt:
    try:
        result = _verify_bundle(row.body)
        if event is None:
            raise _mismatch()
        audit = AuditMetricEvent.model_validate(event.body)
        if (
            (row.tenant_id, row.space_id, row.receipt_id, row.case_id, row.accepted, row.receipt_digest)
            != (result.tenant_id, result.space_id, result.receipt_id, result.case_id, result.accepted, result.receipt_digest)
            or row.frozen_core_digest != result.frozen_core_digest_before
            or row.frozen_manifest_digest != result.frozen_manifest_digest_before
            or (audit.tenant_id, audit.space_id, audit.actor_id) != (row.tenant_id, row.space_id, row.actor_id)
            or (audit.surface, audit.category, audit.action, audit.outcome)
            != ("harness_diagnostics", "blind_acceptance", "save_blind_receipt", "succeeded")
            or audit.refusal_code is not None
            or event.body != audit.wire() or audit.event_id != "blind." + row.id
            or any(getattr(audit, key) != getattr(event, key) for key in (
                "event_id", "event_digest", "tenant_id", "space_id", "actor_id", "surface",
                "category", "action", "outcome", "recorded_at",
            ))
            or audit.metadata != {"receipt_digest": row.receipt_digest, "body_digest": digest(row.body)}
        ):
            raise _mismatch()
        return result
    except (Refusal, ValueError, TypeError) as exc:
        if isinstance(exc, Refusal) and exc.code == "blind_receipt_mismatch":
            raise
        raise _mismatch() from exc


async def _read_receipts(s: AsyncSession, p: Principal, tenant_id: str | None, space_id: str | None,
                         receipt_id: str | None = None) -> list[BlindAcceptanceReceipt]:
    await access.validate_actor(s, p)
    if tenant_id is not None and space_id is not None:
        await require_scope(s, p, tenant_id, space_id)
    stmt = artifact_query(s, TallyBlindReceipt, tenant_id, space_id).add_columns(TallyAuditEvent).outerjoin(
        TallyAuditEvent, TallyAuditEvent.id == TallyBlindReceipt.id)
    if receipt_id is not None:
        stmt = stmt.where(TallyBlindReceipt.receipt_id == receipt_id)
    rows = await read_artifacts(s, stmt, _mismatch())
    return [_stored_receipt(row, event) for row, policy, event in rows
            if scope_allows(p, policy, owner=row.actor_id)]


async def list_blind_receipts(s: AsyncSession, p: Principal, *, tenant_id: str | None = None,
                              space_id: str | None = None) -> list[Json]:
    try:
        return [item.wire() for item in await _read_receipts(s, p, tenant_id, space_id)]
    except Refusal as exc:
        if exc.code != "blind_receipt_mismatch":
            raise
        raise Refusal("blind_receipt_corrupt", "已保存的盲验回执无法验真。", status=409) from exc


async def verify_stored_blind_receipt_offline(s: AsyncSession, p: Principal, receipt_id: str) -> Json:
    matches = await _read_receipts(s, p, None, None, receipt_id)
    require(matches, "blind_receipt_not_found", "找不到可访问的盲验回执。", status=404)
    receipt = matches[0]
    return {
        "verified": True, "scope": "offline", "receipt_id": receipt.receipt_id, "case_id": receipt.case_id,
        "accepted": receipt.accepted, "generality_zero_core_edits": receipt.generality_zero_core_edits,
        "frozen_core_digest": receipt.frozen_core_digest_before, "receipt_digest": receipt.receipt_digest,
    }
