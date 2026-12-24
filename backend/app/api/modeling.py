"""Unified AI Business Modeling & Daily Maintenance REST API (`/api/modeling`).

Strict Role Separation (reusing AgentLab `deps.current_principal()`):
- Business User (`user`): upload business docs, inspect business-friendly candidates/questions/trial summaries
  (NO raw SQL, NO table/column mappings, NO unauthorized detail rows), answer factual questions, withdraw/defer,
  view review case memory. Blocked (403) from publishing, rolling back, or editing technical mappings!
- Domain Owner (`domain_owner` group or `builder`/`admin`): confirm caliber rules & resolve business conflicts.
- Authorized Builder (`builder` / `admin`): edit physical mappings, run atomic publish, migrate watches, rollback.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.coded import CodedHTTPException
from app.data import entity_docs
from app.data.metric_governance import metric_workspaces
from app.db.models_metrics import SemanticMetric
from app.db.base import get_session, utcnow
from app.db.models_modeling import ModelingCandidate, ModelingWorkspace
from app.semantics.measures import MetricGrain, MetricKind
from app.modeling.analyzer import (
    add_source_document,
    create_workspace,
    get_workspace_detail,
    list_workspaces,
    run_workspace_analysis,
    save_workspace_field_mappings,
    serialize_candidate,
    update_workspace_settings,
)
from app.modeling.samples import build_sample_file, list_sample_packs
from app.modeling.maintenance import (
    apply_v2_diff_decisions,
    import_revised_spec_and_diff,
    retrieve_review_case_memory,
    scan_maintenance_drift,
)
from app.modeling.publisher import (
    create_watch_draft_from_modeling,
    ensure_can_publish_modeling,
    preview_publish_impact,
    publish_workspace_candidates,
    resolve_modeling_role,
    rollback_publish_snapshot,
)
from app.cluster.workloads import admit
from app.modeling.questions import resolve_modeling_question
from app.modeling.transactions import sqlite_busy
from app.modeling.verifier import verify_workspace_candidates
from app.monitoring.store import MonitoringConflictError, MonitoringValidationError


async def _modeling_errors() -> AsyncIterator[None]:
    try:
        yield
    except MonitoringConflictError as exc:
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None
    except OperationalError as exc:
        if not sqlite_busy(exc):
            raise
        raise CodedHTTPException(
            503, "建模应用库正在处理其他写入。请稍后刷新，确认保存状态后重试。", "modeling_database_busy",
        ) from None


async def _model_capacity() -> AsyncIterator[None]:
    # Queue before opening the session or taking a workspace write lock.
    async with admit("model"):
        yield


router = APIRouter(prefix="/api/modeling", tags=["modeling"], dependencies=[Depends(_modeling_errors)])


# ---------------------------------------------------------------------------
# Request DTOs
# ---------------------------------------------------------------------------


class WorkspaceCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    save_description_as_spec: bool = False
    domain_label: str = ""
    source_ids: list[str] = Field(default_factory=list)


class SourceDocAddIn(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    doc_role: Literal["business_spec", "reference_answer", "data_dictionary", "supplement"] = "business_spec"
    version_label: str = "v1"
    doc_group_key: str = ""
    raw_text: str = ""
    filename: str = ""
    kb_document_id: str | None = None
    structured_tables: list[dict[str, Any]] | None = None


class VerifyCandidatesIn(BaseModel):
    candidate_keys: list[str] | None = None
    sample_periods: list[str] | None = None
    scope: dict[str, Any] | None = None
    tolerance_pp: float = Field(default=0.05, ge=0.0, le=100.0)


class QuestionResolveIn(BaseModel):
    expected_revision: int = Field(ge=1)
    action: Literal["answer", "defer", "delegate", "reject", "withdraw"]
    selected_option: str | None = None
    custom_answer: str = ""
    reason: str = ""


class CandidatePatchIn(BaseModel):
    expected_revision: int = Field(ge=1)
    label: str | None = None
    business_summary: str | None = None
    unit: str | None = None
    status: Literal["proposed", "confirmed", "rejected", "deferred"] | None = None
    decision_reason: str | None = None
    technical: dict[str, Any] | None = None


class ImpactPreviewIn(BaseModel):
    selected_candidate_keys: list[str] | None = None
    ownership_mode: Literal["isolate_workspace", "share_or_upgrade"] = "isolate_workspace"
    explicit_shared_target_keys: list[str] = Field(default_factory=list)
    isolate_legacy_conflicts: bool = False


class PublishIn(BaseModel):
    expected_revision: int = Field(ge=1)
    selected_candidate_keys: list[str] = Field(min_length=1)
    request_id: str = Field(min_length=1, max_length=128)
    watch_migration_mode: Literal["keep_old_pinned", "versioned_coexist", "migrate_selected"] = "keep_old_pinned"
    selected_watch_ids: list[str] = Field(default_factory=list)
    versioned_metric_suffix: str = ""
    ownership_mode: Literal["isolate_workspace", "share_or_upgrade"] = "isolate_workspace"
    explicit_shared_target_keys: list[str] = Field(default_factory=list)
    isolate_legacy_conflicts: bool = False
    reason: str = ""


class RollbackIn(BaseModel):
    expected_revision: int = Field(ge=1)
    target_snapshot_version: int = Field(ge=1)
    request_id: str = Field(default="", max_length=128)
    reason: str = ""


class WatchDraftFromModelingIn(BaseModel):
    candidate_key: str = Field(min_length=1)
    name: str = ""
    scope: dict[str, Any] = Field(default_factory=dict)
    explicit_all_scope: bool = False
    monitoring_target: dict[str, Any] = Field(default_factory=lambda: {"mode": "overall", "split_by": []})
    rule: dict[str, Any] | None = None
    baseline: dict[str, Any] | None = None
    schedule: dict[str, Any] | None = None


class ReimportV2In(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    version_label: str = "v2"
    doc_group_key: str = ""
    raw_text: str = Field(min_length=1)
    filename: str = ""
    candidate_key: str | None = None
    proposed_field_overrides: dict[str, Any] | None = None


class V2DiffApplyIn(BaseModel):
    review_ref: str | None = Field(default=None, min_length=1, max_length=128)
    candidate_key: str = Field(min_length=1)
    accept_fields: list[str] = Field(default_factory=list)
    reject_fields: list[str] = Field(default_factory=list)


class MaintenanceScanIn(BaseModel):
    known_event_codes: list[str] = Field(default_factory=list)


class WorkspacePatchIn(BaseModel):
    source_ids: list[str] | None = None
    business_settings: dict[str, Any] | None = None
    draft_checkpoint: dict[str, Any] | None = None


class FieldMappingsIn(BaseModel):
    metric_kind: MetricKind = "ratio"
    metric_unit: str = Field(default="", max_length=32)
    metric_grain: MetricGrain = "day"
    fact_table_name: str = ""
    start_ts_column: str = ""
    end_ts_column: str = ""
    denominator_day_column: str = ""
    calendar_table: str = ""
    calendar_date_column: str = ""
    calendar_period_column: str = ""
    calendar_scope_columns: dict[str, str] = Field(default_factory=dict)
    date_column: str = ""
    numerator_column: str = ""
    denominator_column: str = ""
    intermediate_column: str = ""
    parent_object_column: str = ""
    object_column: str = ""
    subgrain_column: str = ""
    dimension_columns: list[str] = Field(default_factory=list)
    event_table_name: str = ""
    event_entity_column: str = ""
    event_timestamp_column: str = ""
    event_type_column: str = ""
    event_parent_columns: dict[str, str] = Field(default_factory=dict)
    ratio_policy: Literal["unbounded", "share"] | None = None
    denominator_is_capacity_ceiling: bool | None = None
    reanalyze: bool = True


# ---------------------------------------------------------------------------
# Workspace CRUD & Document Upload
# ---------------------------------------------------------------------------


@router.get("/workspaces")
async def api_list_modeling_workspaces(
    limit: int = Query(default=50, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    items = await list_workspaces(session, limit=limit)
    return {
        "items": items,
        "caller_role": role,
        "can_publish": role == "builder",
        "can_view_technical": role == "builder",
    }


@router.post("/workspaces", status_code=201)
async def api_create_modeling_workspace(
    payload: WorkspaceCreateIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        return await create_workspace(
            session,
            name=payload.name,
            description=payload.description,
            save_description_as_spec=payload.save_description_as_spec,
            domain_label=payload.domain_label,
            source_ids=payload.source_ids,
            owner=actor,
            principal=principal,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "modeling_forbidden") from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None


@router.get("/samples")
async def api_list_modeling_samples() -> dict[str, Any]:
    """List downloadable pure synthetic sample packs & blank-input guide (read-only, zero DB writes)."""
    return {
        "packs": list_sample_packs(),
        "isolation_note": "全部样例文件均为纯合成演练数据（不含真实客户数据）；下载不会改动任何正式建模空间。",
    }


@router.get("/samples/{pack_id}/download/{file_key}")
async def api_download_modeling_sample(pack_id: str, file_key: str) -> Response:
    """Download a deterministic pure synthetic sample file (`.xlsx` / `.docx` / `.md`)."""
    from urllib.parse import quote

    try:
        filename, media_type, content = build_sample_file(pack_id, file_key)
    except KeyError as exc:
        raise CodedHTTPException(404, str(exc), "sample_not_found") from None
    ascii_fallback = "".join(ch if ch.isascii() and ch not in '";\\' else "_" for ch in filename) or "sample.bin"
    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store",
    }
    return Response(content=content, media_type=media_type, headers=headers)


@router.patch("/workspaces/{workspace_id}")
async def api_patch_modeling_workspace(
    workspace_id: str,
    payload: WorkspacePatchIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        detail = await update_workspace_settings(
            session,
            workspace_id,
            source_ids=payload.source_ids,
            business_settings=payload.business_settings,
            draft_checkpoint=payload.draft_checkpoint,
            principal=principal,
            actor=actor,
            is_builder=(role == "builder"),
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "modeling_forbidden") from None
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None
    detail["caller_role"] = role
    detail["can_publish"] = role == "builder"
    detail["can_view_technical"] = role == "builder"
    return detail


def _target_conflict() -> CodedHTTPException:
    return CodedHTTPException(409, "指标版本、归属或维护目标已变化，请回到指标卡片重新选择。", "modeling_target_changed")


async def _metric_target(
    workspace_id: str,
    session: AsyncSession = Depends(get_session),
    metric: str | None = None,
    version: int | None = None,
) -> str | None:
    """Resolve a card link against the current publication on every targeted operation."""
    if metric is None and version is None:
        return None
    if resolve_modeling_role(deps.current_principal()) != "builder":
        raise CodedHTTPException(403, "请由有构建权限的人员从指标卡片维护。", "modeling_target_forbidden")
    if not metric or not version:
        raise _target_conflict()
    row = await session.scalar(select(SemanticMetric).where(
        SemanticMetric.key == metric, SemanticMetric.version == version, SemanticMetric.status == "enabled",
    ))
    workspace = await session.get(ModelingWorkspace, workspace_id)
    if row is None or not workspace or row.source_id not in (workspace.source_ids or []):
        raise _target_conflict()
    owner = (await metric_workspaces(session, [row]))[metric]
    if owner != workspace_id:
        raise _target_conflict()
    candidates = list(await session.scalars(select(ModelingCandidate).where(
        ModelingCandidate.workspace_id == workspace_id, ModelingCandidate.kind == "metric",
        ModelingCandidate.target_ref == metric,
    ).limit(2)))
    if len(candidates) != 1:
        raise _target_conflict()
    candidate = candidates[0]
    source = (candidate.payload.get("technical") or {}).get("source_id") or candidate.payload.get("source_id")
    if source and source != row.source_id:
        raise _target_conflict()
    return candidate.candidate_key


def _check_target(target: str | None, keys: list[str] | None) -> None:
    if target is not None and keys != [target]:
        raise _target_conflict()


@router.get("/workspaces/{workspace_id}")
async def api_get_modeling_workspace(
    workspace_id: str,
    session: AsyncSession = Depends(get_session),
    target: str | None = Depends(_metric_target),
) -> dict[str, Any]:
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    include_tech = role == "builder"
    detail = await get_workspace_detail(session, workspace_id, include_technical=include_tech)
    if detail is None:
        raise CodedHTTPException(404, f"找不到建模工作区「{workspace_id}」", "workspace_not_found")
    detail["caller_role"] = role
    detail["can_publish"] = include_tech
    detail["can_view_technical"] = include_tech
    if target is not None:
        detail["target_candidate"] = target
    return detail


@router.post("/workspaces/{workspace_id}/documents", status_code=201, dependencies=[Depends(_model_capacity)])
async def api_add_modeling_document(
    workspace_id: str,
    payload: SourceDocAddIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        return await add_source_document(
            session,
            workspace_id=workspace_id,
            title=payload.title,
            doc_role=payload.doc_role,
            version_label=payload.version_label,
            doc_group_key=payload.doc_group_key,
            raw_text=payload.raw_text,
            filename=payload.filename,
            kb_document_id=payload.kb_document_id,
            structured_tables=payload.structured_tables,
            actor=actor,
        )
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code) from None


@router.post("/workspaces/{workspace_id}/documents/upload", status_code=201, dependencies=[Depends(_model_capacity)])
async def api_upload_modeling_document(
    workspace_id: str,
    file: UploadFile = File(...),
    title: str = Form(default=""),
    doc_role: str = Form(default="business_spec"),
    version_label: str = Form(default="v1"),
    doc_group_key: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        raw_bytes = await entity_docs.read_upload_limited(file)
        return await add_source_document(
            session,
            workspace_id=workspace_id,
            title=title or (file.filename or "业务文档"),
            doc_role=doc_role,
            version_label=version_label,
            doc_group_key=doc_group_key,
            raw_bytes=raw_bytes,
            filename=file.filename or "document.txt",
            mime=file.content_type or "",
            actor=actor,
        )
    except entity_docs.AttachmentTooLarge as exc:
        raise CodedHTTPException(413, str(exc), "attachment_too_large") from None
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code) from None


# ---------------------------------------------------------------------------
# Analysis, Verification, Confirmation Queue & Candidate Editing
# ---------------------------------------------------------------------------


@router.post("/workspaces/{workspace_id}/analyze", dependencies=[Depends(_model_capacity)])
async def api_analyze_modeling_workspace(
    workspace_id: str,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        detail = await run_workspace_analysis(session, workspace_id, principal=principal, actor=actor)
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None
    if role != "builder":
        detail = await get_workspace_detail(session, workspace_id, include_technical=False) or detail
    detail["caller_role"] = role
    detail["can_publish"] = role == "builder"
    detail["can_view_technical"] = role == "builder"
    return detail


@router.put("/workspaces/{workspace_id}/field-mappings", dependencies=[Depends(_model_capacity)])
async def api_save_modeling_field_mappings(
    workspace_id: str,
    payload: FieldMappingsIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    if role != "builder":
        raise CodedHTTPException(403, "确认或修改物理字段映射需要授权搭建者（builder）或管理员权限", "modeling_forbidden")
    actor = deps.actor_of(x_actor) or principal.username or "modeling_builder"
    roles_dict = payload.model_dump(exclude={"reanalyze"}, exclude_none=True)
    try:
        detail = await save_workspace_field_mappings(
            session,
            workspace_id,
            column_roles=roles_dict,
            principal=principal,
            actor=actor,
            reanalyze=payload.reanalyze,
        )
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code) from None
    detail["caller_role"] = role
    detail["can_publish"] = True
    detail["can_view_technical"] = True
    return detail


@router.post("/workspaces/{workspace_id}/verify", dependencies=[Depends(_model_capacity)])
async def api_verify_modeling_workspace(
    workspace_id: str,
    payload: VerifyCandidatesIn,
    session: AsyncSession = Depends(get_session),
    target: str | None = Depends(_metric_target),
) -> dict[str, Any]:
    _check_target(target, payload.candidate_keys)
    try:
        return await verify_workspace_candidates(
            session,
            workspace_id,
            candidate_keys=payload.candidate_keys,
            sample_periods=payload.sample_periods,
            scope=payload.scope,
            tolerance_pp=payload.tolerance_pp,
        )
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None


@router.post("/workspaces/{workspace_id}/questions/{question_id}/resolve", dependencies=[Depends(_model_capacity)])
async def api_resolve_modeling_question(
    workspace_id: str,
    question_id: str,
    payload: QuestionResolveIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        return await resolve_modeling_question(
            session,
            workspace_id=workspace_id,
            question_id=question_id,
            action=payload.action,
            expected_revision=payload.expected_revision,
            actor=actor,
            actor_role=role,
            selected_option=payload.selected_option,
            custom_answer=payload.custom_answer,
            reason=payload.reason,
        )
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "question_not_found") from None
    except MonitoringConflictError as exc:
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None


@router.patch("/workspaces/{workspace_id}/candidates/{candidate_id}")
async def api_patch_modeling_candidate(
    workspace_id: str,
    candidate_id: str,
    payload: CandidatePatchIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    if payload.technical is not None and role != "builder":
        raise CodedHTTPException(403, "普通业务人员不能修改底层 SQL 或物理映射，请联系技术人员处理", "modeling_forbidden")

    cand = await session.get(ModelingCandidate, candidate_id)
    if cand is None or cand.workspace_id != workspace_id:
        raise CodedHTTPException(404, f"找不到建模候选「{candidate_id}」", "candidate_not_found")
    if cand.revision != payload.expected_revision:
        raise CodedHTTPException(409, "候选配置已被并发修改，请刷新后重试", "revision_conflict", extra={"current_revision": cand.revision})

    cur_p = dict(cand.payload or {})
    overrides = list(cand.local_override_fields or [])
    if payload.label is not None:
        cand.label = payload.label.strip()
        if "label" not in overrides:
            overrides.append("label")
    if payload.business_summary is not None:
        cur_p["business_summary"] = payload.business_summary.strip()
        if "business_summary" not in overrides:
            overrides.append("business_summary")
    if payload.unit is not None:
        cur_p["unit"] = payload.unit.strip()
        if "unit" not in overrides:
            overrides.append("unit")
    if payload.technical is not None:
        cur_t = dict(cur_p.get("technical") or {})
        for tk, tv in payload.technical.items():
            cur_t[tk] = tv
            if f"technical.{tk}" not in overrides:
                overrides.append(f"technical.{tk}")
        cur_p["technical"] = cur_t
    if payload.status is not None:
        cand.status = payload.status
    if payload.decision_reason is not None:
        cand.decision_reason = payload.decision_reason.strip()

    cand.payload = cur_p
    cand.local_override_fields = overrides
    if cand.kind == "metric" and (payload.technical is not None or payload.unit is not None):
        cand.verification_status = "unverified"
        cand.blocks_formal_alert = True
        if cand.status == "verified":
            cand.status = "confirmed"
    cand.decided_by = actor
    cand.decided_at = utcnow()
    cand.revision = payload.expected_revision + 1
    cand.updated_at = utcnow()
    await session.commit()
    await session.refresh(cand)
    return serialize_candidate(cand, include_technical=(role == "builder"))


# ---------------------------------------------------------------------------
# Impact Preview, Atomic Publish, Rollback & Draft Watch Creation
# ---------------------------------------------------------------------------


@router.post("/workspaces/{workspace_id}/impact-preview", dependencies=[Depends(_model_capacity)])
async def api_preview_modeling_impact(
    workspace_id: str,
    payload: ImpactPreviewIn,
    session: AsyncSession = Depends(get_session),
    target: str | None = Depends(_metric_target),
) -> dict[str, Any]:
    _check_target(target, payload.selected_candidate_keys)
    try:
        return await preview_publish_impact(
            session,
            workspace_id=workspace_id,
            selected_candidate_keys=payload.selected_candidate_keys,
            ownership_mode=payload.ownership_mode,
            explicit_shared_target_keys=payload.explicit_shared_target_keys,
            isolate_legacy_conflicts=payload.isolate_legacy_conflicts,
        )
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None


@router.post("/workspaces/{workspace_id}/publish", dependencies=[Depends(_model_capacity)])
async def api_publish_modeling_workspace(
    workspace_id: str,
    payload: PublishIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    target: str | None = Depends(_metric_target),
) -> dict[str, Any]:
    _check_target(target, payload.selected_candidate_keys)
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "modeling_builder"
    try:
        return await publish_workspace_candidates(
            session,
            workspace_id=workspace_id,
            selected_candidate_keys=payload.selected_candidate_keys,
            expected_revision=payload.expected_revision,
            request_id=payload.request_id,
            actor=actor,
            principal=principal,
            watch_migration_mode=payload.watch_migration_mode,
            selected_watch_ids=payload.selected_watch_ids,
            versioned_metric_suffix=payload.versioned_metric_suffix,
            ownership_mode=payload.ownership_mode,
            explicit_shared_target_keys=payload.explicit_shared_target_keys,
            isolate_legacy_conflicts=payload.isolate_legacy_conflicts,
            reason=payload.reason,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "modeling_publish_forbidden") from None
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None
    except MonitoringConflictError as exc:
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None


@router.post("/workspaces/{workspace_id}/rollback")
async def api_rollback_modeling_snapshot(
    workspace_id: str,
    payload: RollbackIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "modeling_builder"
    try:
        return await rollback_publish_snapshot(
            session,
            workspace_id=workspace_id,
            target_snapshot_version=payload.target_snapshot_version,
            expected_revision=payload.expected_revision,
            request_id=payload.request_id,
            actor=actor,
            principal=principal,
            reason=payload.reason,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "modeling_rollback_forbidden") from None
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "snapshot_not_found") from None
    except MonitoringConflictError as exc:
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None


@router.post("/workspaces/{workspace_id}/watch-draft", status_code=201)
async def api_create_watch_draft_from_modeling(
    workspace_id: str,
    payload: WatchDraftFromModelingIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    target: str | None = Depends(_metric_target),
) -> dict[str, Any]:
    _check_target(target, [payload.candidate_key])
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        return await create_watch_draft_from_modeling(
            session,
            workspace_id=workspace_id,
            candidate_key=payload.candidate_key,
            name=payload.name,
            scope=payload.scope,
            explicit_all_scope=payload.explicit_all_scope,
            monitoring_target=payload.monitoring_target,
            rule=payload.rule,
            baseline=payload.baseline,
            schedule=payload.schedule,
            actor=actor,
            principal=principal,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "candidate_not_found") from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None


# ---------------------------------------------------------------------------
# Continuous Maintenance: v2 Three-Way Diff, New Objects/Codes & Review Memory
# ---------------------------------------------------------------------------


@router.post("/workspaces/{workspace_id}/reimport-v2", dependencies=[Depends(_model_capacity)])
async def api_reimport_v2_spec(
    workspace_id: str,
    payload: ReimportV2In,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    target: str | None = Depends(_metric_target),
) -> dict[str, Any]:
    _check_target(target, [payload.candidate_key] if payload.candidate_key else None)
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        return await import_revised_spec_and_diff(
            session,
            workspace_id=workspace_id,
            title=payload.title,
            version_label=payload.version_label,
            doc_group_key=payload.doc_group_key,
            raw_text=payload.raw_text,
            filename=payload.filename,
            candidate_key=payload.candidate_key,
            proposed_field_overrides=payload.proposed_field_overrides,
            actor=actor,
        )
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code) from None


@router.post("/workspaces/{workspace_id}/v2-diff/apply", dependencies=[Depends(_model_capacity)])
async def api_apply_v2_diff(
    workspace_id: str,
    payload: V2DiffApplyIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    target: str | None = Depends(_metric_target),
) -> dict[str, Any]:
    _check_target(target, [payload.candidate_key])
    if not payload.review_ref:
        raise CodedHTTPException(409, "请重新打开规范对比，核对最新内容后再确认。", "modeling_review_changed")
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "modeling_user"
    try:
        return await apply_v2_diff_decisions(
            session,
            workspace_id=workspace_id,
            candidate_key=payload.candidate_key,
            accept_fields=payload.accept_fields,
            reject_fields=payload.reject_fields,
            review_ref=payload.review_ref,
            actor=actor,
        )
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "candidate_not_found") from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code) from None


@router.post("/workspaces/{workspace_id}/maintenance/scan", dependencies=[Depends(_model_capacity)])
async def api_scan_maintenance_drift(
    workspace_id: str,
    payload: MaintenanceScanIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    try:
        return await scan_maintenance_drift(
            session,
            workspace_id=workspace_id,
            known_event_codes=payload.known_event_codes,
            principal=principal,
        )
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "workspace_not_found") from None


@router.get("/review-memory")
async def api_get_review_case_memory(
    metric_key: str = Query(min_length=1),
    scope_token: str | None = Query(default=None),
    limit: int = Query(default=5, ge=1, le=20),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    scope = {"q": scope_token} if scope_token else None
    cases = await retrieve_review_case_memory(
        session,
        metric_key=metric_key,
        scope=scope,
        principal=principal,
        limit=limit,
    )
    return {"items": cases, "total": len(cases)}


@router.post("/demo/seed", dependencies=[Depends(_model_capacity)])
async def api_seed_modeling_demo_workspace(
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    """Seed an isolated `[合成演示]` Modeling Workspace linked to isolated demo datasources (builder/admin only)."""
    principal = deps.current_principal()
    try:
        ensure_can_publish_modeling(principal)
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "modeling_demo_forbidden") from None

    from app.db.models import DataSource
    from app.monitoring.demo import DEMO_SLA_SOURCE_NAME, DEMO_TEEP_SOURCE_NAME, init_isolated_demo_env

    actor = deps.actor_of(x_actor) or principal.username or "demo_admin"
    teep_ds = (await session.execute(select(DataSource).where(DataSource.name == DEMO_TEEP_SOURCE_NAME))).scalar_one_or_none()
    sla_ds = (await session.execute(select(DataSource).where(DataSource.name == DEMO_SLA_SOURCE_NAME))).scalar_one_or_none()
    if teep_ds is None or sla_ds is None:
        await init_isolated_demo_env(session, actor=actor)
        teep_ds = (await session.execute(select(DataSource).where(DataSource.name == DEMO_TEEP_SOURCE_NAME))).scalar_one()
        sla_ds = (await session.execute(select(DataSource).where(DataSource.name == DEMO_SLA_SOURCE_NAME))).scalar_one()

    # Create or reuse isolated TEEP modeling workspace with 2 conflicting specs + independent reference answer
    ws_teep = await create_workspace(
        session,
        name="[合成演示] 制造业产线 TEEP 业务建模",
        description="演示双文档冲突识别、业务确认、并排试算对账、逐线监控创建与新版规范增量更新。",
        domain_label="制造业产线效能",
        source_ids=[teep_ds.id],
        owner=actor,
        principal=principal,
    )
    await add_source_document(
        session,
        workspace_id=ws_teep["id"],
        title="发泡线 TEEP 计算规范（生产部 v1）",
        doc_role="business_spec",
        version_label="v1",
        doc_group_key="teep_spec",
        raw_text=(
            "# 发泡线 TEEP 计算规范（生产部 v1）\n"
            "1. 夜班跨零点归入开班日（20:00 至次日 08:00 计入开班所在生产日）。\n"
            "2. 报废按生产发生日归属，严格限定统计期，避免次日报废混入当日分子。\n"
            "3. 同一产线一天存在白班和夜班多条记录时，必须按产线×日期×班次预聚合，每个班次仅计本班理论产能，不重复计算全天产能。\n"
            "4. TEEP = 设备计划利用率 × OEE（在统一模架口径下支持单班及跨线汇总闭合）。\n"
            "5. 排产调减与设备停机事件关联至产线与当日时间窗，作为排查线索，最终根因须现场核实。\n"
        ),
        actor=actor,
    )
    await add_source_document(
        session,
        workspace_id=ws_teep["id"],
        title="工厂日报汇总口径说明（财务/计划旧稿）",
        doc_role="supplement",
        version_label="v1",
        doc_group_key="teep_old_memo",
        raw_text=(
            "# 工厂日报汇总口径说明（旧稿）\n"
            "1. 夜班跨零点归入结束日（按交班次日统计）。\n"
            "2. 报废按财务登记日统一扣减，历史报表未限定日期范围。\n"
            "3. 原口径直接求和全天理论产能。\n"
        ),
        actor=actor,
    )
    await add_source_document(
        session,
        workspace_id=ws_teep["id"],
        title="独立人工复核参考答案（L01 两期 TEEP）",
        doc_role="reference_answer",
        version_label="v1",
        doc_group_key="teep_ref",
        structured_tables=[
            {
                "sheet": "L01_TEEP_核对表",
                "headers": ["metric_key", "period", "factory_code", "object_id", "expected_value"],
                "rows": [
                    {"metric_key": "demo_mon_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L01", "expected_value": 72.0},
                    {"metric_key": "demo_mon_teep", "period": "2026-11-30", "factory_code": "F01", "object_id": "L01", "expected_value": 63.0},
                ],
            }
        ],
        raw_text="L01 独立复核两期参考值：2026-11-23=72.00%，2026-11-30=63.00%。",
        actor=actor,
    )
    detail_teep = await run_workspace_analysis(session, ws_teep["id"], principal=principal, actor=actor)

    # Also seed Scenario B: Logistics Order Fulfillment SLA modeling workspace!
    ws_sla = await create_workspace(
        session,
        name="[合成演示] 仓配订单准时履约率业务建模",
        description="跨行业复用验证：同一套 AI 业务建模中心支撑物流仓库履约率、承运商事件与逐仓监控。",
        domain_label="供应链物流履约",
        source_ids=[sla_ds.id],
        owner=actor,
        principal=principal,
    )
    await add_source_document(
        session,
        workspace_id=ws_sla["id"],
        title="仓配订单履约率口径规范（物流部 v1）",
        doc_role="business_spec",
        version_label="v1",
        doc_group_key="sla_spec",
        raw_text=(
            "# 仓配订单履约率口径规范（v1）\n"
            "1. 跨零点截单按发货日/开班日归属统计日期。\n"
            "2. 订单准时履约率 = 准时出库率 × 干线准时送达率（统一按订单总数通分闭合）。\n"
            "3. 承运商干线中断事件按仓库编码与当日时间窗关联，仅作为证据线索，需现场核实。\n"
        ),
        actor=actor,
    )
    await add_source_document(
        session,
        workspace_id=ws_sla["id"],
        title="履约率独立参考核对表（WH01 两期）",
        doc_role="reference_answer",
        version_label="v1",
        doc_group_key="sla_ref",
        structured_tables=[
            {
                "sheet": "WH01_SLA_核对表",
                "headers": ["metric_key", "period", "region_code", "warehouse_code", "expected_value"],
                "rows": [
                    {"metric_key": "demo_mon_order_sla", "period": "2026-12-04", "region_code": "EAST", "warehouse_code": "WH01", "expected_value": 89.78},
                    {"metric_key": "demo_mon_order_sla", "period": "2026-12-11", "region_code": "EAST", "warehouse_code": "WH01", "expected_value": 76.24},
                ],
            }
        ],
        raw_text="WH01 独立复核两期参考值：2026-12-04 与 2026-12-11。",
        actor=actor,
    )
    detail_sla = await run_workspace_analysis(session, ws_sla["id"], principal=principal, actor=actor)
    return {
        "ok": True,
        "teep_workspace_id": detail_teep["id"],
        "sla_workspace_id": detail_sla["id"],
        "message": "已初始化隔离的双行业 AI 业务建模演示空间（[合成演示]），未改动任何真实客户配置。",
    }
