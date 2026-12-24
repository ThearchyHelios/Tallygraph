"""Unified Monitoring & Autonomous Attribution REST API (`/api/monitoring`).

Endpoints:
- Single-shot checks (with persistent DB idempotency):
  - `POST /api/monitoring/checks` (`202 + job_id` default, `?background=false` sync)
  - `GET /api/monitoring/checks/{run_id}`
- Continuous watches & versioned config lifecycle:
  - `GET /api/monitoring/watches`
  - `POST /api/monitoring/watches`
  - `GET /api/monitoring/watches/{watch_id}`
  - `PATCH /api/monitoring/watches/{watch_id}`
  - `POST /api/monitoring/watches/{watch_id}/validate`
  - `GET /api/monitoring/watches/{watch_id}/versions`
  - `POST /api/monitoring/watches/{watch_id}/versions`
  - `POST /api/monitoring/watches/{watch_id}/rollback`
  - `POST /api/monitoring/watches/{watch_id}/state`
  - `POST /api/monitoring/watches/{watch_id}/check`
  - `POST /api/monitoring/watches/{watch_id}/replay`
  - `GET /api/monitoring/watches/{watch_id}/observations`
  - `GET /api/monitoring/watches/{watch_id}/health`
- Incident management & audit timeline:
  - `GET /api/monitoring/incidents`
  - `GET /api/monitoring/incidents/{incident_id}`
  - `POST /api/monitoring/incidents/{incident_id}/actions`
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.coded import CodedHTTPException
from app.core.artifact_store import load as load_artifact
from app.core.bg_jobs import PlatformJobContext, platform_jobs
from app.data.semantic_metrics import MetricNotFound, get_metric
from app.db.base import SessionLocal, get_session
from app.db.models import Artifact, DataSource, Run
from app.monitoring.ai_runtime import answer_diagnosis_followup, parse_nl_watch_draft
from app.monitoring.check_sheet import sanitize_report_for_restricted
from app.monitoring.claims import normalize_event_enrichment
from app.monitoring.projection import authorized_report, claim_details, project_incident
from app.monitoring.watch_access import visible_watch, visible_watch_ids
from app.monitoring.watch_definition import watch_definition
from app.monitoring.demo import init_isolated_demo_env, reset_isolated_demo_env
from app.monitoring.diagnose import (
    DiagnosisRequest,
    audit_potentially_affected_reports,
    authorize_diagnosis_access,
    execute_metric_diagnosis,
    reevaluate_diagnosis_report,
    resolve_diagnosis_scope,
)
from app.monitoring.subjects import discover_metric_context, validate_scope_strict
from app.monitoring.episodes import (
    apply_incident_action,
    get_incident_detail,
    list_incidents,
)
from app.monitoring.execution import WatchBindingConflict
from app.monitoring.replay import run_watch_replay
from app.monitoring.runtime_snapshot import runtime_snapshot
from app.monitoring.reporting import (
    build_monitoring_briefing,
    build_weekly_report,
    list_review_records,
)
from app.monitoring.store import (
    MonitoringConflictError,
    MonitoringValidationError,
    _compute_next_check_at,
    build_watch_draft_from_check_run,
    canonical_digest,
    claim_idempotent_request,
    complete_idempotent_request,
    create_watch,
    create_watch_version,
    fail_idempotent_request,
    get_watch_detail,
    get_watch_health,
    list_watch_observations,
    list_watch_versions,
    list_watches,
    rollback_watch_version,
    transition_watch_state,
    update_watch_draft,
    validate_watch_config,
)
from app.monitoring.watch_context import from_check, merge_watch_config
from app.monitoring.worker import execute_watch_check

router = APIRouter(prefix="/api/monitoring", tags=["monitoring"])


def _reset_idempotency_cache() -> None:
    """Backward-compatible helper (idempotency is now persisted in `monitoring_requests`)."""
    return None


def _sanitize_for_restricted(report: dict[str, Any]) -> dict[str, Any]:
    """Strip internal SQL fragments & raw physical table/source identifiers for restricted users."""
    return sanitize_report_for_restricted(report)


async def _idempotency_begin(
    session: AsyncSession,
    *,
    actor: str,
    operation: str,
    idempotency_key: str | None,
    payload: Any,
) -> tuple[str | None, JSONResponse | None]:
    """Claim persistent DB idempotency key; returns `(req_id, cached_response)`."""
    idem_k = (idempotency_key or "").strip()
    if not idem_k:
        return None, None
    digest = canonical_digest(payload)
    try:
        is_new, row = await claim_idempotent_request(
            session,
            actor=actor,
            operation=operation,
            idempotency_key=idem_k,
            body_digest=digest,
        )
    except MonitoringConflictError as exc:
        raise CodedHTTPException(409, str(exc), exc.code) from None
    if not is_new:
        response = dict(row.response_payload or {})
        if operation == "monitoring.checks.create" and response.get("diagnosis_run_id"):
            response = await authorized_report(
                session, run_id=response["diagnosis_run_id"], principal=deps.current_principal()
            )
        return None, JSONResponse(status_code=row.status_code or 200, content=response,
                                  headers={"Cache-Control": "no-store"})
    return row.id, None


# ---------------------------------------------------------------------------
# Request DTOs
# ---------------------------------------------------------------------------


class MonitoringCheckIn(BaseModel):
    metric_key: str = Field(min_length=1, max_length=128)
    scope: dict[str, Any] = Field(default_factory=dict)
    base_period: str = Field(min_length=1, max_length=32)
    target_period: str = Field(min_length=1, max_length=32)
    mode: Literal["check", "diagnose"] = "diagnose"
    time_grain: str | None = None
    timezone: str = "Asia/Shanghai"
    as_of_date: str | None = None
    force_drill: bool = False
    max_object_hops: int = Field(default=2, ge=0, le=3)
    allow_proposed: bool = False
    tolerance_pp: float | int | str | None = 0.01
    expected_values: dict[str, Any] | None = None
    expected_source: str = ""
    reference_metric_key: str | None = None
    reconcile_spec: dict[str, Any] | None = None
    calendar_tags: dict[str, str] | None = None
    base_definition_hash: str | None = None
    require_verified_trust: bool = False
    investigation_mode: Literal["deterministic", "ai_assisted", "autonomous"] = "deterministic"
    budget: dict[str, Any] | None = None

    @field_validator("budget")
    @classmethod
    def check_limits(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        from app.monitoring.policy import validate_budget_limits

        if problems := validate_budget_limits(value or {}):
            raise ValueError(problems[0]["message"])
        return value


class BatchCheckPeriodPairIn(BaseModel):
    base_period: str = Field(min_length=1, max_length=32)
    target_period: str = Field(min_length=1, max_length=32)


class BatchExpectedEntryIn(BaseModel):
    scope: dict[str, Any] = Field(default_factory=dict)
    period: str = Field(min_length=1, max_length=32)
    expected_value: Any
    source: str = ""


class BatchMonitoringCheckIn(BaseModel):
    metric_key: str = Field(min_length=1, max_length=128)
    base_scope: dict[str, Any] = Field(default_factory=dict)
    scopes: list[dict[str, Any]] | None = None
    monitoring_target: dict[str, Any] | None = None
    period_pairs: list[BatchCheckPeriodPairIn] = Field(min_length=1, max_length=60)
    expected_entries: list[BatchExpectedEntryIn] = Field(default_factory=list)
    expected_source: str = ""
    mode: Literal["check", "diagnose"] = "check"
    time_grain: str | None = None
    timezone: str = "Asia/Shanghai"
    as_of_date: str | None = None
    force_drill: bool = True
    tolerance_pp: float | int | str | None = 0.05
    calendar_tags: dict[str, str] | None = None
    reconcile_spec: dict[str, Any] | None = None
    require_verified_trust: bool = False


class WatchCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    metric_key: str = Field(min_length=1, max_length=128)
    description: str = ""
    draft_config: dict[str, Any] = Field(default_factory=dict)
    schedule_id: str | None = None
    from_check_run_id: str | None = None


class WatchDraftPatchIn(BaseModel):
    expected_revision: int = Field(ge=1)
    name: str | None = None
    description: str | None = None
    draft_config: dict[str, Any] | None = None


class WatchValidateIn(BaseModel):
    from_check_run_id: str | None = None
    config: dict[str, Any] | None = None


class WatchVersionCreateIn(BaseModel):
    expected_revision: int = Field(ge=1)
    config: dict[str, Any] | None = None
    note: str = ""


class WatchRollbackIn(BaseModel):
    expected_revision: int = Field(ge=1)
    target_version: int = Field(ge=1)
    reason: str = ""


class WatchStateChangeIn(BaseModel):
    activation_receipt: str | None = Field(default=None, max_length=128)
    expected_revision: int = Field(ge=1)
    state: Literal["draft", "shadow", "active", "paused", "archived"]
    version: int | None = Field(default=None, ge=1)
    reason: str = ""


class WatchManualCheckIn(BaseModel):
    target_period: str | None = None
    run_diagnosis_inline: bool = True


class WatchReplayIn(BaseModel):
    compare_version: int | None = Field(default=None, ge=1)
    expected_active_version: int | None = Field(default=None, ge=1)
    version: int | None = Field(default=None, ge=1)
    start_period: str = Field(min_length=7, max_length=32)
    end_period: str = Field(min_length=7, max_length=32)
    labeled_anomalies: list[str] | None = None
    run_reconciliation: bool = True
    fast_preview: bool = False
    override_rule: dict[str, Any] | None = None
    override_baseline: dict[str, Any] | None = None
    override_target: dict[str, Any] | None = None


class IncidentActionIn(BaseModel):
    expected_revision: int = Field(ge=1)
    action: Literal["ack", "confirm", "reject", "resolve", "reopen", "close"]
    reason: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    root_cause_note: str = ""
    data_issue_flag: bool = False
    improvement_action: str = ""


class WatchParseNLIn(BaseModel):
    prompt: str = Field(min_length=2, max_length=2000)
    preferred_metric_key: str | None = None
    definition_ref: str | None = Field(default=None, min_length=1, max_length=300)


class WatchAdjustmentIn(BaseModel):
    prompt: str = Field(min_length=2, max_length=2000)
    expected_revision: int = Field(ge=1)
    definition_ref: str | None = Field(default=None, min_length=1, max_length=300)


class FollowUpAskIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    allow_live_exploration: bool = False


class ReevaluateReportIn(BaseModel):
    reason: str = ""
    use_current_policy: bool = False


# ---------------------------------------------------------------------------
# Single-Shot Checks (with Persistent DB Idempotency)
# ---------------------------------------------------------------------------


@router.post("/checks", response_model=None)
async def create_monitoring_check(
    payload: MonitoringCheckIn,
    background: bool = Query(default=True, description="后台异步执行并返回 202 + job_id；传 false 同步返回结果"),
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    """Trigger a single-shot metric reconciliation check (`mode=check`) or autonomous diagnosis (`mode=diagnose`)."""
    principal = deps.current_principal()
    actor_name = deps.actor_of(x_actor) or principal.username or "monitoring_user"

    try:
        metric = await get_metric(session, payload.metric_key)
    except MetricNotFound as exc:
        raise CodedHTTPException(404, str(exc), "metric_not_found", field="metric_key") from None

    source = await session.get(DataSource, metric.source_id)
    if source is None or not source.enabled:
        raise CodedHTTPException(422, f"指标「{metric.key}」关联的数据源不存在或未启用", "datasource_inactive")

    try:
        eff_actor, is_restricted, _ = await authorize_diagnosis_access(
            session,
            metric=metric,
            principal=principal,
            require_explicit_when_auth_on=True,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None

    try:
        eff_scope, _ = await validate_scope_strict(
            session,
            metric=metric,
            source=source,
            raw_scope=payload.scope,
            validate_values=True,
        )
    except ValueError as exc:
        raise CodedHTTPException(422, str(exc), "invalid_scope", field="scope") from None

    idem_req_id, cached = await _idempotency_begin(
        session,
        actor=eff_actor or actor_name,
        operation="monitoring.checks.create",
        idempotency_key=idempotency_key,
        payload=payload.model_dump(mode="json"),
    )
    if cached is not None:
        return cached

    from app.monitoring.quality import parse_numeric_reference, parse_tolerance_pp

    try:
        eff_tol = parse_tolerance_pp(payload.tolerance_pp, default=Decimal("0.01"), field="tolerance_pp")
    except ValueError as exc:
        raise CodedHTTPException(422, str(exc), "invalid_tolerance", field="tolerance_pp") from None

    norm_expected_values: dict[str, Any] | None = None
    if payload.expected_values is not None:
        norm_expected_values = {}
        m_unit = str(getattr(metric, "unit", "") or "")
        for ek, ev in payload.expected_values.items():
            try:
                parsed_ev = parse_numeric_reference(ev, unit=m_unit, field=f"expected_values.{ek}")
            except ValueError as exc:
                raise CodedHTTPException(422, str(exc), "invalid_expected_value", field=f"expected_values.{ek}") from None
            if parsed_ev is not None:
                norm_expected_values[str(ek)] = str(parsed_ev)
        if not norm_expected_values:
            norm_expected_values = None

    diag_req = DiagnosisRequest(
        metric_key=metric.key,
        base_period=payload.base_period.strip(),
        target_period=payload.target_period.strip(),
        scope=eff_scope,
        mode=payload.mode,
        time_grain=payload.time_grain,
        timezone=payload.timezone,
        as_of_date=payload.as_of_date,
        force_drill=payload.force_drill,
        max_object_hops=payload.max_object_hops,
        allow_proposed=payload.allow_proposed,
        tolerance_pp=eff_tol,
        expected_values=norm_expected_values,
        expected_source=payload.expected_source,
        reference_metric_key=payload.reference_metric_key,
        reconcile_spec=payload.reconcile_spec,
        calendar_tags=payload.calendar_tags,
        base_definition_hash=payload.base_definition_hash,
        require_verified_trust=payload.require_verified_trust,
        principal=principal,
        origin_kind="monitoring_check",
        strict_scope_keys=True,
        investigation_config=(
            {
                "enabled": True,
                "mode": payload.investigation_mode,
                "budget": dict(payload.budget or {}),
            }
            if payload.budget or (payload.mode == "diagnose" and payload.investigation_mode != "deterministic")
            else None
        ),
    )

    if not background:
        try:
            result = await execute_metric_diagnosis(session, diag_req)
        except PermissionError as exc:
            if idem_req_id:
                await fail_idempotent_request(session, idem_req_id)
            raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
        except ValueError as exc:
            if idem_req_id:
                await fail_idempotent_request(session, idem_req_id)
            raise CodedHTTPException(422, str(exc), "monitoring_invalid") from None
        out = await authorized_report(session, run_id=result["diagnosis_run_id"], principal=principal)
        if idem_req_id:
            await complete_idempotent_request(
                session,
                idem_req_id,
                status_code=200,
                response_payload=out,
                resource_ref=str(out.get("diagnosis_run_id") or ""),
            )
        return out

    owner = principal.username or actor_name
    idem_k = (idempotency_key or "").strip()

    async def _worker(ctx: PlatformJobContext) -> dict[str, Any]:
        ctx.progress("阶段 1/3：执行指标口径核对与数据质量检查…", progress_pct=20)
        async with SessionLocal() as bg_session:
            ctx.check_cancelled()
            ctx.progress("阶段 2/3：执行异常识别、因子拆解与维度下钻…", progress_pct=55)
            res = await execute_metric_diagnosis(bg_session, diag_req)
            ctx.check_cancelled()
            await bg_session.commit()
            clean_res = await authorized_report(bg_session, run_id=res["diagnosis_run_id"], principal=principal)
        run_id = str(clean_res.get("diagnosis_run_id") or "")
        ctx.progress(
            "指标检查与归因分析已完成并封存",
            progress_pct=98,
            meta={"diagnosis_run_id": run_id, "verdict": clean_res.get("verdict"), "status": clean_res.get("status")},
        )
        return {**clean_res, "_phase": "指标检查与归因分析已完成并封存"}

    job = platform_jobs.submit(
        kind="monitoring_check",
        title=f"指标{'核对' if payload.mode == 'check' else '归因诊断'} · {metric.name}",
        worker=_worker,
        owner=owner,
        dedupe_key=f"monitoring_check:{owner}:{idem_k}" if idem_k else None,
        href="/runs",
        initial_phase="已提交后台指标核对与归因队列…",
        meta={
            "metric_key": metric.key,
            "mode": payload.mode,
            "base_period": payload.base_period,
            "target_period": payload.target_period,
            "scope": eff_scope,
        },
    )
    if idem_req_id:
        await complete_idempotent_request(
            session,
            idem_req_id,
            status_code=202,
            response_payload=job,
            resource_ref=str(job.get("job_id") or ""),
        )
    return JSONResponse(status_code=202, content=job)


@router.post("/checks/batch")
async def create_batch_monitoring_check(
    payload: BatchMonitoringCheckIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Execute a bounded multi-object × multi-period check sheet (reusing reconciliation, diagnosis & `subjects.py`)."""
    from app.monitoring.subjects import resolve_monitoring_subjects

    principal = deps.current_principal()
    try:
        metric = await get_metric(session, payload.metric_key)
    except MetricNotFound as exc:
        raise CodedHTTPException(404, str(exc), "metric_not_found", field="metric_key") from None

    source = await session.get(DataSource, metric.source_id)
    if source is None or not source.enabled:
        raise CodedHTTPException(422, f"指标「{metric.key}」关联的数据源不存在或未启用", "datasource_inactive")

    try:
        _, is_restricted, _ = await authorize_diagnosis_access(
            session,
            metric=metric,
            principal=principal,
            require_explicit_when_auth_on=True,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None

    import math
    from app.monitoring.quality import parse_numeric_reference, parse_tolerance_pp

    try:
        eff_tol = parse_tolerance_pp(payload.tolerance_pp, default=Decimal("0.05"), field="tolerance_pp")
    except ValueError as exc:
        raise CodedHTTPException(422, str(exc), "invalid_tolerance", field="tolerance_pp") from None

    clean_pairs: list[tuple[str, str]] = []
    for idx_p, pair in enumerate(payload.period_pairs):
        bp = pair.base_period.strip()
        tp = pair.target_period.strip()
        if not bp or not tp:
            raise CodedHTTPException(
                422,
                f"第 {idx_p + 1} 组对比周期缺少基期或本期，请填写完整日期。",
                "invalid_period_pair",
                field="period_pairs",
            )
        clean_pairs.append((bp, tp))

    def _norm_scope_key(sc: dict[str, Any]) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((str(k), str(v)) for k, v in sc.items() if v not in (None, "")))

    batch_warnings: list[str] = []
    dup_scopes_removed = 0
    target_scopes: list[tuple[dict[str, Any], str]] = []
    seen_scope_keys: set[tuple[tuple[str, str], ...]] = set()

    if payload.scopes is not None:
        if len(payload.scopes) == 0:
            raise CodedHTTPException(422, "请至少提供一个待检查对象作用域", "empty_batch", field="scopes")
        for raw_sc in payload.scopes:
            try:
                eff_sc, sc_lbl = await validate_scope_strict(
                    session, metric=metric, source=source, raw_scope=raw_sc, validate_values=True,
                )
            except ValueError as exc:
                raise CodedHTTPException(422, str(exc), "invalid_scope", field="scopes") from None
            sk = _norm_scope_key(eff_sc)
            if sk in seen_scope_keys:
                dup_scopes_removed += 1
                continue
            seen_scope_keys.add(sk)
            target_scopes.append((eff_sc, sc_lbl or "全量口径"))
        if dup_scopes_removed > 0:
            batch_warnings.append(f"已自动去重合并 {dup_scopes_removed} 个重复提交的对象作用域。")
    elif payload.monitoring_target:
        from app.data.entities import list_entities

        try:
            eff_base, _ = await validate_scope_strict(
                session, metric=metric, source=source, raw_scope=payload.base_scope, validate_values=True,
            )
            all_ents = await list_entities(session)
            res_subs = await resolve_monitoring_subjects(
                session,
                metric=metric,
                source=source,
                base_scope=eff_base,
                target_cfg=payload.monitoring_target,
                entities=all_ents,
                principal=principal,
            )
            subs = list(res_subs.get("subjects") or [])
        except ValueError as exc:
            raise CodedHTTPException(422, str(exc), "invalid_scope", field="monitoring_target") from None
        if res_subs.get("truncated"):
            raise CodedHTTPException(
                422,
                f"当前自动枚举对象数量超过单次解析上限（已解析 {len(subs)} 个且存在截断）。"
                "为防止静默漏检，本次已拒绝执行；请先按上级维度缩小范围后分批检查。",
                "batch_objects_truncated",
                field="monitoring_target",
            )
        for sub in subs:
            sc_dict = dict(sub.scope)
            sk = _norm_scope_key(sc_dict)
            if sk in seen_scope_keys:
                dup_scopes_removed += 1
                continue
            seen_scope_keys.add(sk)
            target_scopes.append((sc_dict, str(sub.scope_label or "全量口径")))
    else:
        try:
            eff_sc, sc_lbl = await validate_scope_strict(
                session, metric=metric, source=source, raw_scope=payload.base_scope, validate_values=True,
            )
        except ValueError as exc:
            raise CodedHTTPException(422, str(exc), "invalid_scope", field="base_scope") from None
        target_scopes.append((eff_sc, sc_lbl or "全量口径"))

    requested_objects = len(target_scopes)
    requested_period_pairs = len(clean_pairs)
    total_cells = requested_objects * requested_period_pairs
    if total_cells == 0:
        raise CodedHTTPException(422, "未解析到任何待检查对象或对比周期", "empty_batch")
    max_batch_cells = 60
    if total_cells > max_batch_cells:
        max_objs_per_batch = max(1, max_batch_cells // requested_period_pairs)
        suggested_batches = math.ceil(requested_objects / max_objs_per_batch)
        raise CodedHTTPException(
            422,
            f"单次批量检查最多支持 {max_batch_cells} 个对象×周期组合（当前共 {requested_objects} 个对象 × "
            f"{requested_period_pairs} 组周期 = {total_cells} 格，超出上限）。为避免静默漏检，本次已拒绝执行；"
            f"请按每批最多 {max_objs_per_batch} 个对象拆分为 {suggested_batches} 批，或按上级维度筛选后分批核对。",
            "batch_limit_exceeded",
        )

    m_unit = str(getattr(metric, "unit", "") or "")
    exp_lookup: dict[tuple[tuple[tuple[str, str], ...], str], tuple[str, str]] = {}
    for idx_e, entry in enumerate(payload.expected_entries):
        try:
            parsed_ev = parse_numeric_reference(
                entry.expected_value,
                unit=m_unit,
                field=f"expected_entries[{idx_e}].expected_value",
            )
        except ValueError as exc:
            raise CodedHTTPException(
                422, str(exc), "invalid_expected_value", field=f"expected_entries[{idx_e}].expected_value"
            ) from None
        if parsed_ev is None:
            continue
        exp_lookup[(_norm_scope_key(entry.scope), entry.period.strip())] = (
            str(parsed_ev),
            entry.source or payload.expected_source,
        )

    rows_out: list[dict[str, Any]] = []
    counts = {
        "requested": total_cells,
        "completed": 0,
        "total": 0,
        "verified": 0,
        "observation_only": 0,
        "blocked_failed": 0,
        "insufficient_data": 0,
        "failed": 0,
        "unprocessed": total_cells,
    }
    for eff_sc, sc_lbl in target_scopes:
        sc_k = _norm_scope_key(eff_sc)
        for bp, tp in clean_pairs:
            cell_exp: dict[str, Any] = {}
            cell_src = payload.expected_source
            for p_item in (bp, tp):
                hit = exp_lookup.get((sc_k, p_item)) or exp_lookup.get(((), p_item))
                if hit is not None:
                    cell_exp[p_item] = hit[0]
                    if hit[1]:
                        cell_src = hit[1]
            res = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=metric.key,
                    base_period=bp,
                    target_period=tp,
                    scope=eff_sc,
                    mode=payload.mode,
                    time_grain=payload.time_grain,
                    timezone=payload.timezone,
                    as_of_date=payload.as_of_date,
                    force_drill=payload.force_drill,
                    tolerance_pp=eff_tol,
                    expected_values=cell_exp or None,
                    expected_source=cell_src,
                    reconcile_spec=payload.reconcile_spec,
                    calendar_tags=payload.calendar_tags,
                    require_verified_trust=payload.require_verified_trust,
                    principal=principal,
                    origin_kind="monitoring_batch_check",
                    strict_scope_keys=True,
                ),
            )
            clean_res = _sanitize_for_restricted(res) if is_restricted else res
            cs = dict(clean_res.get("check_sheet") or {})
            st = str(cs.get("status") or "observation_only")
            counts["total"] += 1
            counts["completed"] += 1
            counts["unprocessed"] = max(0, total_cells - counts["completed"])
            if st in counts:
                counts[st] += 1
            if st in ("blocked_failed", "insufficient_data"):
                counts["failed"] += 1
            rows_out.append({
                "diagnosis_run_id": clean_res.get("diagnosis_run_id"),
                "scope": eff_sc,
                "scope_label": clean_res.get("scope_label") or sc_lbl,
                "base_period": bp,
                "target_period": tp,
                "base_value": clean_res.get("base_value"),
                "target_value": clean_res.get("target_value"),
                "delta": clean_res.get("delta"),
                "unit": clean_res.get("unit") or str(metric.unit or ""),
                "status": clean_res.get("status"),
                "verdict": clean_res.get("verdict"),
                "trust_level": clean_res.get("trust_level"),
                "check_sheet": cs,
                "failure_reasons": cs.get("failure_reasons") or [],
                "link": f"/monitoring/checks/{clean_res.get('diagnosis_run_id')}",
            })
    await session.commit()
    return {
        "ok": True,
        "metric_key": metric.key,
        "metric_name": metric.name,
        "unit": str(metric.unit or ""),
        "mode": payload.mode,
        "tolerance": float(eff_tol),
        "requested_objects": requested_objects,
        "requested_period_pairs": requested_period_pairs,
        "requested_cells": total_cells,
        "completed_cells": counts["completed"],
        "unprocessed_cells": counts["unprocessed"],
        "duplicate_scopes_removed": dup_scopes_removed,
        "truncated": False,
        "warnings": batch_warnings,
        "summary": counts,
        "rows": rows_out,
        "restricted": is_restricted,
    }


@router.get("/checks/{run_id}")
async def get_monitoring_check(
    run_id: str,
    revision: int | None = Query(default=None, ge=1),
    session: AsyncSession = Depends(get_session),
):
    result = await authorized_report(session, run_id=run_id, principal=deps.current_principal(), revision=revision)
    return JSONResponse(_sanitize_legacy_lift_on_read(result), headers={"Cache-Control": "no-store"})


@router.get("/checks/{run_id}/claims/{claim_id}")
async def get_claim(
    run_id: str, claim_id: str,
    revision: int | None = Query(default=None, ge=1),
    session: AsyncSession = Depends(get_session),
):
    result = await claim_details(session, run_id=run_id, claim_id=claim_id, principal=deps.current_principal(),
                                 revision=revision)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Continuous Metric Watches Lifecycle & Replay API
# ---------------------------------------------------------------------------


def _watch_view(value: Any) -> Any:
    """Technical mappings stay on the server for business users."""
    if isinstance(value, list):
        return [_watch_view(v) for v in value]
    if not isinstance(value, dict):
        return value
    hidden = {"_check_origin", "_source_access", "_question_origin"}
    if deps.restricted():
        hidden.update(("reconcile_spec", "event_policy", "event_policy_meta", "sql", "sql_template",
                       "sql_expression", "filter_sql", "valid_filter_sql", "dependency_payload",
                       "quality_summary", "last_error", "rule_eval", "source_id", "execution_principal_ref"))
    result = {k: _watch_view(v) for k, v in value.items() if k not in hidden}
    if deps.restricted() and isinstance(result.get("notifications"), list):
        result["notifications"] = [{"kind": "managed"} for _ in result["notifications"]]
    return result


async def _require_watch_access(watch_id: str, session: AsyncSession = Depends(get_session)) -> None:
    from app.db.models_monitoring import MetricWatch

    watch = await session.get(MetricWatch, watch_id)
    if not watch and not deps.restricted():
        raise CodedHTTPException(404, "找不到监控任务", "watch_not_found")
    if not await visible_watch(session, watch, deps.current_principal()):
        raise CodedHTTPException(403, "当前没有该任务的指标数据权限", "watch_forbidden")


async def _authorized_check_for_watch(
    session: AsyncSession, run_id: str, metric_key: str | None = None,
) -> dict[str, Any]:
    from app.monitoring.quality import snapshot_metric_definition

    run = await session.get(Run, run_id)
    if run is None:
        raise CodedHTTPException(404, f"找不到诊断运行「{run_id}」", "check_not_found")
    principal = deps.current_principal()
    if not await deps.can_read_run(principal, run):
        raise CodedHTTPException(403, "没有权限读取该检查单", "check_forbidden")
    view = await authorized_report(session, run_id=run_id, principal=principal)
    if not view["supersession"]["current"]:
        raise CodedHTTPException(409, "该检查已进入历史记录，请重新检查后建立跟踪。", "check_definition_changed")
    art = (
        await session.execute(
            select(Artifact)
            .where(Artifact.run_id == run_id, Artifact.kind == "diagnosis_report")
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalars().first()
    if art is None:
        raise CodedHTTPException(404, "该运行缺少封存诊断工件", "artifact_not_found")
    loaded = load_artifact(art.id)
    if not isinstance(loaded, dict):
        raise CodedHTTPException(404, "诊断工件无法读取", "artifact_unreadable")
    if loaded.get("diagnosis_run_id") != run_id or not loaded.get("metric_key"):
        raise CodedHTTPException(409, "检查单来源与运行不匹配", "check_origin_mismatch")
    if metric_key and loaded["metric_key"] != metric_key:
        raise CodedHTTPException(422, "已切换指标，请重新选择检查单或独立建任务。", "check_metric_mismatch")
    try:
        metric = await get_metric(session, loaded["metric_key"])
        await authorize_diagnosis_access(session, metric=metric, principal=principal)
    except (PermissionError, MetricNotFound):
        raise CodedHTTPException(403, "当前没有检查单对应的数据权限", "check_forbidden") from None
    context = loaded.get("verification_context") or {}
    snapshot = snapshot_metric_definition(
        metric, timezone_name=context.get("timezone") or loaded.get("timezone") or "Asia/Shanghai",
    )
    fingerprint = context.get("definition_hash") or loaded.get("definition_hash")
    if (not fingerprint or fingerprint != snapshot.definition_hash
            or context.get("source_id", metric.source_id) != metric.source_id):
        raise CodedHTTPException(409, "检查后指标定义或来源已变，请重新检查。", "check_definition_changed")
    return loaded


async def _watch_config(
    session: AsyncSession, config: dict[str, Any] | None, *, run_id: str | None = None, key: str | None = None,
    existing: dict[str, Any] | None = None, first_version: bool = False,
) -> dict[str, Any]:
    from app.notify.monitoring import selected

    cfg = dict(config or {})
    actor = deps.current_principal()
    if actor.mode != "off" and cfg.get("execution_principal_ref") not in (None, "", actor.username):
        raise CodedHTTPException(403, "不能使用其他账号运行监控。", "monitoring_forbidden")
    if "notifications" in cfg:
        channels = cfg["notifications"]
        previous = (existing or {}).get("notifications") or []
        if channels != previous:
            deps.ensure_role("builder")
            if channels != [] and not await selected(session, channels):
                raise CodedHTTPException(422, "通知渠道未授权或已变更，请重新选择。", "invalid_notification_channel")
    cfg.pop("_check_origin", None)
    cfg.pop("_question_origin", None)
    cfg.pop("question_labels", None)
    origin = (existing or {}).get("_question_origin") if first_version else None
    if "from_question" in cfg or origin:
        from app.monitoring.watch_question import apply_selection

        if run_id or existing is not None and not origin:
            raise CodedHTTPException(409, "请只从本次问数结果创建新监控。", "watch_question_changed")
        cfg = await apply_selection(session, cfg, key=key, selection=cfg.pop("from_question", origin),
                                    existing=existing)
    if "definition_ref" in cfg:
        await watch_definition(session, cfg.pop("definition_ref"), key=key or cfg.get("metric_key") or "")
    if deps.restricted():
        cfg.pop("reconcile_spec", None)
    if key and cfg.get("metric_key", key) != key:
        raise CodedHTTPException(422, "任务指标与草稿指标不同，请重新选择。", "check_metric_mismatch")
    if run_id:
        report = await _authorized_check_for_watch(session, run_id, key or cfg.get("metric_key"))
        cfg = from_check(report, cfg)
        cfg["_check_origin"] = run_id
    return cfg


@router.get("/questions/{turn_id}/watch-draft")
async def api_watch_draft_from_question(turn_id: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Load a verified selection and links to existing watches without starting a new watch."""
    from app.monitoring.watch_question import draft

    return await draft(session, turn_id)


@router.get("/checks/{run_id}/watch-draft")
async def api_watch_draft_from_check(
    run_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Generate a pre-filled editable watch draft + affected-object preview directly from a check run."""
    loaded = await _authorized_check_for_watch(session, run_id)
    principal = deps.current_principal()
    return await build_watch_draft_from_check_run(
        session,
        report=loaded,
        run_id=run_id,
        principal=principal,
        redact_technical=deps.restricted(),
    )


@router.post("/watches/preview-draft")
async def api_preview_watch_draft(
    payload: WatchValidateIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Validate an unsaved watch draft and preview affected objects, checks per run & next fire time."""
    cfg = await _watch_config(session, payload.config, run_id=payload.from_check_run_id)
    return await _preview_watch_config(session, cfg)


async def _preview_watch_config(session: AsyncSession, cfg: dict[str, Any], watch_id: str | None = None) -> dict[str, Any]:
    val = await validate_watch_config(session, config=cfg, principal=deps.current_principal(), resolved=cfg, watch_id=watch_id)
    sched_cfg = dict(cfg.get("schedule") or {})
    tz_name = str(cfg.get("timezone") or "Asia/Shanghai")
    next_preview = None
    if val.get("valid") and sched_cfg.get("cron"):
        try:
            dt = _compute_next_check_at(
                sched_cfg,
                tz_name,
                rule_config=cfg.get("rule") if isinstance(cfg.get("rule"), dict) else None,
                baseline_config=cfg.get("baseline") if isinstance(cfg.get("baseline"), dict) else None,
                calendar_ref=str(cfg.get("calendar") or cfg.get("calendar_ref") or ""),
                calendar_tags=cfg.get("calendar_tags") if isinstance(cfg.get("calendar_tags"), dict) else None,
            )
            next_preview = dt.isoformat() if dt else None
        except Exception:  # noqa: BLE001
            next_preview = None
    val["next_check_at_preview"] = next_preview
    return _watch_view(val)


@router.get("/watches")
async def api_list_watches(
    metric_key: str | None = Query(default=None),
    state: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    owner_filter = principal.username if deps.restricted() else None
    result = await list_watches(
        session,
        metric_key=metric_key,
        state=state,
        owner=owner_filter,
        visible_ids=await visible_watch_ids(session, principal),
        limit=limit,
        cursor=cursor,
    )
    return _watch_view(result)


@router.post("/watches", status_code=201)
async def api_create_watch(
    payload: WatchCreateIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "monitoring_user"

    draft_cfg = await _watch_config(
        session, payload.draft_config, run_id=payload.from_check_run_id, key=payload.metric_key,
    )
    idem_req_id, cached = await _idempotency_begin(
        session,
        actor=actor,
        operation="monitoring.watches.create",
        idempotency_key=idempotency_key,
        payload=payload.model_dump(mode="json"),
    )
    if cached is not None:
        return cached

    try:
        out = await create_watch(
            session,
            name=payload.name,
            metric_key=payload.metric_key,
            owner=actor,
            description=payload.description,
            draft_config=draft_cfg,
            schedule_id=payload.schedule_id,
            principal=principal,
        )
    except PermissionError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
    except MonitoringValidationError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        status = 404 if exc.code == "metric_not_found" else 422
        raise CodedHTTPException(status, str(exc), exc.code, extra={"issues": exc.issues}) from None

    out = _watch_view(out)
    if idem_req_id:
        await complete_idempotent_request(
            session,
            idem_req_id,
            status_code=201,
            response_payload=out,
            resource_ref=out["id"],
        )
    return JSONResponse(status_code=201, content=out)


@router.get("/watches/{watch_id}", dependencies=[Depends(_require_watch_access)])
async def api_get_watch(
    watch_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    detail = await get_watch_detail(session, watch_id)
    if detail is None:
        raise CodedHTTPException(404, f"找不到监控任务「{watch_id}」", "watch_not_found")
    if deps.restricted() and detail.get("owner") != deps.current_principal().username:
        raise CodedHTTPException(403, "没有权限查看该监控任务", "watch_forbidden")
    return _watch_view(detail)


@router.post("/watches/{watch_id}/suggest", dependencies=[Depends(_require_watch_access)])
async def suggest_watch_adjustments(
    watch_id: str, payload: WatchAdjustmentIn, session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    from app.db.models_metrics import SemanticMetric
    from app.monitoring.watch_adjustment import suggest_adjustments

    async def current_watch():
        detail = await api_get_watch(watch_id, session)
        if detail["revision"] != payload.expected_revision or "save_version" not in detail["allowed_actions"]:
            raise CodedHTTPException(409, "监控已变更，请重新打开并核对当前规则。", "watch_changed")
        if payload.definition_ref:
            choice = await watch_definition(session, payload.definition_ref, key=detail["metric_key"])
            version = detail.get("latest_version_detail")
            if version and version["metric_version"] != choice["edition"]:
                raise CodedHTTPException(409, "口径版本与监控不一致，请重新核对。", "watch_definition_changed")
        return detail

    detail = await current_watch()
    unit = await session.scalar(select(SemanticMetric.unit).where(SemanticMetric.key == detail["metric_key"]))
    config = detail.get("draft_config") or detail.get("latest_version_detail") or {}
    # Release the read transaction while waiting for inference. Validate again before disclosing suggestions.
    await session.rollback()
    result = await suggest_adjustments(session, prompt=payload.prompt, config=config, unit=unit or "")
    await session.rollback()
    await _require_watch_access(watch_id, session)
    await current_watch()
    return result


@router.patch("/watches/{watch_id}", dependencies=[Depends(_require_watch_access)])
async def api_patch_watch_draft(
    watch_id: str,
    payload: WatchDraftPatchIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    try:
        config = payload.draft_config
        detail = await get_watch_detail(session, watch_id) if config else None
        key = detail["metric_key"] if detail and "definition_ref" in config else None
        draft = await _watch_config(session, config, key=key, existing=(detail or {}).get("draft_config"),
                                    first_version=not (detail or {}).get("latest_version")) if config else config
        updated = await update_watch_draft(
            session,
            watch_id=watch_id,
            expected_revision=payload.expected_revision,
            name=payload.name,
            description=payload.description,
            draft_config=draft,
            principal=deps.current_principal(),
        )
        return _watch_view(updated)
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "watch_not_found") from None
    except MonitoringConflictError as exc:
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None
    except MonitoringValidationError as exc:
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None


async def _saved_watch_edits(
    session: AsyncSession, detail: dict[str, Any], config: dict[str, Any] | None,
) -> dict[str, Any]:
    existing = detail.get("draft_config") or {}
    key = detail["metric_key"] if config and "definition_ref" in config else None
    edits = await _watch_config(session, config, key=key, existing=existing,
                                first_version=not detail.get("latest_version"))
    if origin := existing.get("_check_origin"):
        return await _watch_config(session, merge_watch_config(existing, edits), run_id=origin, existing=existing)
    return edits


@router.post("/watches/{watch_id}/validate", dependencies=[Depends(_require_watch_access)])
async def api_validate_watch(
    watch_id: str,
    payload: WatchValidateIn | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    detail = await get_watch_detail(session, watch_id)
    if detail is None:
        raise CodedHTTPException(404, f"找不到监控任务「{watch_id}」", "watch_not_found")
    edits = await _saved_watch_edits(session, detail, payload.config if payload else None)
    cfg = merge_watch_config(detail.get("draft_config") or {}, edits)
    cfg.setdefault("metric_key", detail["metric_key"])
    return await _preview_watch_config(session, cfg, watch_id)


@router.get("/watches/{watch_id}/versions", dependencies=[Depends(_require_watch_access)])
async def api_list_watch_versions(
    watch_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    detail = await get_watch_detail(session, watch_id)
    if detail is None:
        raise CodedHTTPException(404, f"找不到监控任务「{watch_id}」", "watch_not_found")
    return _watch_view({"watch_id": watch_id, "items": await list_watch_versions(session, watch_id)})


@router.post("/watches/{watch_id}/versions", status_code=201, dependencies=[Depends(_require_watch_access)])
async def api_create_watch_version(
    watch_id: str,
    payload: WatchVersionCreateIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "monitoring_user"
    detail = await get_watch_detail(session, watch_id)
    if not detail:
        raise CodedHTTPException(404, "找不到监控任务", "watch_not_found")
    edits = await _saved_watch_edits(session, detail, payload.config)
    idem_req_id, cached = await _idempotency_begin(
        session,
        actor=actor,
        operation=f"monitoring.watches.{watch_id}.versions",
        idempotency_key=idempotency_key,
        payload=payload.model_dump(mode="json"),
    )
    if cached is not None:
        return cached
    try:
        out = await create_watch_version(
            session,
            watch_id=watch_id,
            expected_revision=payload.expected_revision,
            config=edits,
            actor=actor,
            note=payload.note,
            principal=principal,
        )
    except ValueError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(404, str(exc), "watch_not_found") from None
    except PermissionError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
    except MonitoringConflictError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None
    except MonitoringValidationError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None

    out = _watch_view(out)
    if idem_req_id:
        await complete_idempotent_request(
            session,
            idem_req_id,
            status_code=201,
            response_payload=out,
            resource_ref=f"{watch_id}:v{out['version']}",
        )
    return JSONResponse(status_code=201, content=out)


@router.post("/watches/{watch_id}/rollback", status_code=201, dependencies=[Depends(_require_watch_access)])
async def api_rollback_watch(
    watch_id: str,
    payload: WatchRollbackIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "monitoring_user"
    idem_req_id, cached = await _idempotency_begin(
        session,
        actor=actor,
        operation=f"monitoring.watches.{watch_id}.rollback",
        idempotency_key=idempotency_key,
        payload=payload.model_dump(mode="json"),
    )
    if cached is not None:
        return cached
    try:
        out = await rollback_watch_version(
            session,
            watch_id=watch_id,
            expected_revision=payload.expected_revision,
            target_version=payload.target_version,
            actor=actor,
            reason=payload.reason,
            principal=principal,
        )
    except ValueError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(404, str(exc), "version_not_found") from None
    except MonitoringConflictError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None
    except MonitoringValidationError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None

    out = _watch_view(out)
    if idem_req_id:
        await complete_idempotent_request(
            session,
            idem_req_id,
            status_code=201,
            response_payload=out,
            resource_ref=f"{watch_id}:v{out['version']}",
        )
    return JSONResponse(status_code=201, content=out)


@router.get("/watches/{watch_id}/activation", dependencies=[Depends(_require_watch_access)])
async def preview_activation(watch_id: str, version: int = Query(ge=1), session: AsyncSession = Depends(get_session)):
    from app.db.base import utcnow
    from app.monitoring.activation import assess_activation

    try:
        return await assess_activation(session, watch_id, version, deps.current_principal(), utcnow())
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
    except WatchBindingConflict as exc:
        raise CodedHTTPException(409, str(exc), exc.code) from None
    except ValueError:
        raise CodedHTTPException(422, "无法核对最近已结束周期，请检查版本、日历和数据来源。", "activation_unavailable") from None


@router.post("/watches/{watch_id}/state", dependencies=[Depends(_require_watch_access)])
async def api_transition_watch_state(
    watch_id: str,
    payload: WatchStateChangeIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "monitoring_user"
    idem_req_id, cached = await _idempotency_begin(
        session,
        actor=actor,
        operation=f"monitoring.watches.{watch_id}.state",
        idempotency_key=idempotency_key,
        payload=payload.model_dump(mode="json"),
    )
    if cached is not None:
        return cached
    try:
        out = await transition_watch_state(
            session,
            watch_id=watch_id,
            expected_revision=payload.expected_revision,
            target_state=payload.state,
            activation_receipt=payload.activation_receipt,
            version=payload.version,
            reason=payload.reason,
            principal=principal,
        )
    except ValueError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(404, str(exc), "watch_not_found") from None
    except PermissionError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
    except MonitoringConflictError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None
    except MonitoringValidationError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None

    out = _watch_view(out)
    if idem_req_id:
        await complete_idempotent_request(
            session,
            idem_req_id,
            status_code=200,
            response_payload=out,
            resource_ref=f"{watch_id}:{out['state']}",
        )
    return out


async def _manual_check_view(session, result, principal):
    # Retain the observation envelope. Only return an inline diagnosis when
    # the worker actually produced one and it is still readable at delivery.
    out = _watch_view(result)
    if result.get("diagnosis_report") is not None:
        rid = result.get("diagnosis_run_id")
        out["diagnosis_report"] = (
            await authorized_report(session, run_id=rid, principal=principal) if rid else None
        )
    return out


@router.post("/watches/{watch_id}/check", response_model=None, dependencies=[Depends(_require_watch_access)])
async def api_manual_watch_check(
    watch_id: str,
    payload: WatchManualCheckIn | None = None,
    background: bool = Query(default=False, description="传 true 异步执行并返回 202 + job_id"),
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> Any:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "monitoring_user"
    req_body = payload or WatchManualCheckIn()

    detail = await get_watch_detail(session, watch_id)
    if detail is None:
        raise CodedHTTPException(404, f"找不到监控任务「{watch_id}」", "watch_not_found")

    if not background:
        try:
            result = await execute_watch_check(
                session,
                watch_id=watch_id,
                target_period=req_body.target_period,
                trigger_kind="manual",
                trigger_ref=f"manual:{actor}",
                principal=principal,
                run_diagnosis_inline=req_body.run_diagnosis_inline,
            )
            return await _manual_check_view(session, result, principal)
        except PermissionError as exc:
            raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
        except ValueError as exc:
            raise CodedHTTPException(422, str(exc), "watch_check_invalid") from None

    async def _worker(ctx: PlatformJobContext) -> dict[str, Any]:
        ctx.progress("正在执行指标监控检查…", progress_pct=25)
        async with SessionLocal() as bg_session:
            res = await execute_watch_check(
                bg_session,
                watch_id=watch_id,
                target_period=req_body.target_period,
                trigger_kind="manual",
                trigger_ref=f"manual:{actor}",
                principal=principal,
                run_diagnosis_inline=req_body.run_diagnosis_inline,
            )
            await bg_session.commit()
            res = await _manual_check_view(bg_session, res, principal)
        ctx.progress("监控检查已完成", progress_pct=100)
        return res

    job = platform_jobs.submit(
        kind="monitoring_watch_check",
        title=f"手动监控检查 · {detail['name']}",
        worker=_worker,
        owner=actor,
        href="/monitoring",
        initial_phase="已提交手动监控检查队列…",
        meta={"watch_id": watch_id, "target_period": req_body.target_period},
    )
    return JSONResponse(status_code=202, content=job)


@router.post("/watches/{watch_id}/replay", response_model=None, dependencies=[Depends(_require_watch_access)])
async def api_replay_watch(
    watch_id: str,
    payload: WatchReplayIn,
    background: bool = Query(default=False, description="传 true 异步执行并返回 202 + job_id"),
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> Any:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "monitoring_user"
    detail = await get_watch_detail(session, watch_id)
    if detail is None:
        raise CodedHTTPException(404, f"找不到监控任务「{watch_id}」", "watch_not_found")

    options = payload.model_dump()
    if not background:
        try:
            result = await run_watch_replay(
                session,
                watch_id=watch_id,
                **options,
                principal=principal,
            )
            return _watch_view(result)
        except PermissionError as exc:
            raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
        except WatchBindingConflict as exc:
            raise CodedHTTPException(409, str(exc), exc.code) from None
        except ValueError as exc:
            raise CodedHTTPException(422, str(exc), "replay_invalid") from None

    async def _worker(ctx: PlatformJobContext) -> dict[str, Any]:
        ctx.progress("正在执行只读历史回放…", progress_pct=30)
        async with SessionLocal() as bg_session:
            res = await run_watch_replay(
                bg_session,
                watch_id=watch_id,
                **options,
                principal=principal,
            )
        ctx.progress("历史回放已完成", progress_pct=100)
        return _watch_view(res)

    job = platform_jobs.submit(
        kind="monitoring_watch_replay",
        title=f"监控历史回放 · {detail['name']}",
        worker=_worker,
        owner=actor,
        href="/monitoring",
        initial_phase="已提交只读历史回放任务…",
        meta={"watch_id": watch_id, "start_period": payload.start_period, "end_period": payload.end_period},
    )
    return JSONResponse(status_code=202, content=job)


@router.get("/watches/{watch_id}/observations", dependencies=[Depends(_require_watch_access)])
async def api_list_watch_observations(
    watch_id: str,
    include_superseded: bool = Query(default=False),
    gate_status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    detail = await get_watch_detail(session, watch_id)
    if detail is None:
        raise CodedHTTPException(404, f"找不到监控任务「{watch_id}」", "watch_not_found")
    result = await list_watch_observations(
        session,
        watch_id=watch_id,
        include_superseded=include_superseded,
        gate_status=gate_status,
        limit=limit,
        cursor=cursor,
    )
    return _watch_view(result)


@router.get("/watches/{watch_id}/health", dependencies=[Depends(_require_watch_access)])
async def api_watch_health(
    watch_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    try:
        return await get_watch_health(session, watch_id)
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "watch_not_found") from None


# ---------------------------------------------------------------------------
# Incident Management & Audit Timeline API
# ---------------------------------------------------------------------------


@router.get("/incidents")
async def api_list_incidents(
    watch_id: str | None = Query(default=None),
    state: str | None = Query(default=None),
    metric_key: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    resolution_state: str | None = Query(default=None),
    metric_recovered: bool | None = Query(default=None),
    scope_query: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    owner_filter = principal.username if deps.restricted() else None
    listing = await list_incidents(
        session,
        watch_id=watch_id,
        state=state,
        metric_key=metric_key,
        severity=severity,
        resolution_state=resolution_state,
        metric_recovered=metric_recovered,
        scope_query=scope_query,
        date_from=date_from,
        date_to=date_to,
        owner_filter=owner_filter,
        visible_ids=await visible_watch_ids(session, principal),
        limit=limit,
        cursor=cursor,
    )
    for item in listing["items"]:
        await project_incident(session, item, principal)
    return listing


async def _require_incident_access(incident_id: str, session: AsyncSession = Depends(get_session)):
    from app.db.models_monitoring import MetricIncident

    inc = await session.get(MetricIncident, incident_id)
    if inc is None:
        raise CodedHTTPException(404, "找不到异常事件", "incident_not_found")
    await _require_watch_access(inc.watch_id, session)
    if deps.restricted() and inc.latest_diagnosis_run_id:
        await authorized_report(session, run_id=inc.latest_diagnosis_run_id, principal=deps.current_principal())


@router.get("/incidents/{incident_id}", dependencies=[Depends(_require_incident_access)])
async def api_get_incident(
    incident_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    detail = await get_incident_detail(session, incident_id)
    if detail is None:
        raise CodedHTTPException(404, f"找不到异常事件「{incident_id}」", "incident_not_found")
    if deps.restricted() and detail.get("watch_owner") and detail.get("watch_owner") != deps.current_principal().username:
        raise CodedHTTPException(403, "没有权限查看该异常事件", "incident_forbidden")
    return await project_incident(session, detail, deps.current_principal())


@router.post("/incidents/{incident_id}/actions", dependencies=[Depends(_require_incident_access)])
async def api_incident_action(
    incident_id: str,
    payload: IncidentActionIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "monitoring_user"
    idem_req_id, cached = await _idempotency_begin(
        session,
        actor=actor,
        operation=f"monitoring.incidents.{incident_id}.actions",
        idempotency_key=idempotency_key,
        payload=payload.model_dump(mode="json"),
    )
    if cached is not None:
        return await project_incident(session, dict(cached), principal)
    try:
        out = await apply_incident_action(
            session,
            incident_id=incident_id,
            expected_revision=payload.expected_revision,
            action=payload.action,
            actor=actor,
            reason=payload.reason,
            evidence_refs=payload.evidence_refs,
            root_cause_note=payload.root_cause_note,
            data_issue_flag=payload.data_issue_flag,
            improvement_action=payload.improvement_action,
            request_id=idempotency_key,
        )
    except ValueError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(404, str(exc), "incident_not_found") from None
    except MonitoringConflictError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(409, str(exc), exc.code, extra={"current_revision": exc.current_revision}) from None
    except MonitoringValidationError as exc:
        if idem_req_id:
            await fail_idempotent_request(session, idem_req_id)
        raise CodedHTTPException(422, str(exc), exc.code, extra={"issues": exc.issues}) from None

    if idem_req_id:
        await complete_idempotent_request(
            session,
            idem_req_id,
            status_code=200,
            response_payload=out,
            resource_ref=f"{incident_id}:{out['state']}",
        )
    return await project_incident(session, dict(out), principal)


# ---------------------------------------------------------------------------
# Product APIs: Briefing, NL Watch Draft, Contextual Follow-Up, Reviews, Weekly Report & Demo
# ---------------------------------------------------------------------------


async def _snapshot_window(request: Request) -> None:
    # Reject duplicate or coercible decimals before request validation can
    # echo the raw input in an error. Keep the integer OpenAPI schema intact.
    values = request.query_params.getlist("days")
    if values and (len(values) != 1 or not values[0].isascii() or not values[0].isdigit()
                   or len(values[0]) > 2 or not 1 <= int(values[0]) <= 30):
        raise HTTPException(422, "请选择 1 到 30 天的整数窗口。", headers={"Cache-Control": "no-store"})


@router.get("/runtime-snapshot", dependencies=[deps.require_role("admin"), Depends(_snapshot_window)])
async def api_runtime_snapshot(
    days: int = Query(default=7, ge=1, le=30),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    """Instance-wide operational counters for offline review, with no source queries."""
    snapshot = await runtime_snapshot(session, days)
    return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})


@router.get("/briefing")
async def api_monitoring_briefing(
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    owner_filter = principal.username if deps.restricted() else None
    return await build_monitoring_briefing(session, owner_filter=owner_filter, principal=principal)


@router.post("/watches/parse-nl")
async def api_parse_nl_watch(
    payload: WatchParseNLIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    metric = payload.preferred_metric_key
    if payload.definition_ref:
        selection = await watch_definition(session, payload.definition_ref, key=metric)
        metric = selection["metric_key"]
    try:
        proposal = await parse_nl_watch_draft(
            session,
            prompt=payload.prompt,
            preferred_metric_key=metric,
            principal=principal,
        )
    except ValueError as exc:
        raise CodedHTTPException(422, str(exc), "nl_parse_invalid") from None
    if payload.definition_ref:
        await session.rollback()
        await watch_definition(session, payload.definition_ref, key=proposal["metric_key"])
    return proposal


async def _load_authorized_diagnosis_report(
    session: AsyncSession,
    *,
    run_id: str,
    principal: Any,
) -> dict[str, Any]:
    return await authorized_report(session, run_id=run_id, principal=principal)


@router.post("/checks/{run_id}/ask")
async def api_ask_check_followup(
    run_id: str,
    payload: FollowUpAskIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    report = await _load_authorized_diagnosis_report(session, run_id=run_id, principal=principal)
    try:
        ans = await answer_diagnosis_followup(
            session,
            report=report,
            question=payload.question,
            allow_live_exploration=payload.allow_live_exploration,
            principal=principal,
        )
    except ValueError as exc:
        raise CodedHTTPException(422, str(exc), "followup_invalid") from None
    return _sanitize_for_restricted(ans) if deps.restricted() else ans


@router.post("/incidents/{incident_id}/ask", dependencies=[Depends(_require_incident_access)])
async def api_ask_incident_followup(
    incident_id: str,
    payload: FollowUpAskIn,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    principal = deps.current_principal()
    detail = await get_incident_detail(session, incident_id)
    if detail is None:
        raise CodedHTTPException(404, f"找不到异常事件「{incident_id}」", "incident_not_found")
    if deps.restricted() and detail.get("watch_owner") and detail.get("watch_owner") != principal.username:
        raise CodedHTTPException(403, "没有权限追问该异常事件", "incident_forbidden")
    run_id = str(detail.get("latest_diagnosis_run_id") or "")
    if run_id:
        report = await _load_authorized_diagnosis_report(session, run_id=run_id, principal=principal)
    else:
        report = {
            "metric_key": detail["metric_key"],
            "metric_name": detail["metric_key"],
            "base_period": detail["first_period"],
            "target_period": detail["latest_period"],
            "scope": {},
            "delta": detail.get("latest_delta"),
            "fact_card": detail.get("summary_fact_card") or {},
            "conclusions": {"verified_facts": [], "quantified_contributions": [], "evidenced_associations": [], "pending_verification": []},
            "factor_decomposition": {},
            "dimension_breakdowns": [],
            "evidence_refs": [],
        }
    try:
        ans = await answer_diagnosis_followup(
            session,
            report=report,
            question=payload.question,
            allow_live_exploration=payload.allow_live_exploration,
            principal=principal,
        )
    except ValueError as exc:
        raise CodedHTTPException(422, str(exc), "followup_invalid") from None
    return _sanitize_for_restricted(ans) if deps.restricted() else ans


@router.get("/reviews")
async def api_list_reviews(
    action: str | None = Query(default=None),
    metric_key: str | None = Query(default=None),
    data_issue_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await list_review_records(
        session,
        action=action,
        metric_key=metric_key,
        data_issue_only=data_issue_only,
        owner_filter=deps.current_principal().username if deps.restricted() else None,
        principal=deps.current_principal(),
        limit=limit,
    )


@router.get("/reports/affected-audit")
async def api_audit_affected_reports(
    metric_key: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Read-only identification of sealed historical reports potentially affected by legacy event/factor rules."""
    principal = deps.current_principal()
    return await audit_potentially_affected_reports(
        session,
        metric_key=metric_key,
        principal=principal,
        limit=limit,
    )


@router.post("/checks/{run_id}/reevaluate")
async def api_reevaluate_check_report(
    run_id: str,
    payload: ReevaluateReportIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    """Re-evaluate a sealed historical diagnosis report under frozen watch version without mutating original artifact."""
    principal = deps.current_principal()
    actor = deps.actor_of(x_actor) or principal.username or "monitoring_user"
    await authorized_report(session, run_id=run_id, principal=principal)
    try:
        res = await reevaluate_diagnosis_report(
            session,
            original_run_id=run_id,
            principal=principal,
            actor=actor,
            reason=payload.reason,
            use_current_policy=payload.use_current_policy,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "run_not_found") from None
    await session.commit()
    return await authorized_report(session, run_id=res["diagnosis_run_id"], principal=principal)


@router.get("/reports/weekly", response_model=None)
async def api_weekly_report(
    days: int = Query(default=7, ge=1, le=90),
    metric_key: str | None = Query(default=None),
    start_period: date | None = Query(default=None),
    end_period: date | None = Query(default=None),
    format: Literal["json", "markdown"] = Query(default="json"),
    session: AsyncSession = Depends(get_session),
) -> Any:
    window = None
    if start_period is not None or end_period is not None:
        if not start_period or not end_period or not 0 <= (end_period - start_period).days < 90:
            raise HTTPException(422, "请提供完整且顺序正确的统计起止日期，最多 90 天。")
        window = (start_period, end_period)
    principal = deps.current_principal()
    owner_filter = principal.username if deps.restricted() else None
    rep = await build_weekly_report(
        session,
        days=days,
        window=window,
        metric_key=metric_key,
        owner_filter=owner_filter,
        principal=principal,
        restricted=deps.restricted(),
    )
    if format == "markdown":
        fname = f"agentlab-weekly-report-{rep['period_from']}-to-{rep['period_to']}.md"
        return PlainTextResponse(
            content=rep["markdown"],
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )
    return rep


def _sanitize_legacy_lift_on_read(report: dict[str, Any]) -> dict[str, Any]:
    """Read-time defensive normalization for legacy sealed reports with 0/0 fake 100x lift (zero DB mutation)."""
    if not isinstance(report, dict):
        return report
    out = dict(report)
    conc = out.get("conclusions")
    if isinstance(conc, dict) and isinstance(conc.get("evidenced_associations"), list):
        new_assocs: list[Any] = []
        changed = False
        for item in conc["evidenced_associations"]:
            if isinstance(item, dict) and item.get("kind") == "enriched_event":
                ne = normalize_event_enrichment(item)
                if item.get("lift") != ne["lift"] or "lift_status" not in item:
                    changed = True
                    patched = {
                        **item,
                        "lift": ne["lift"],
                        "lift_status": ne["lift_status"],
                        "lift_note": ne["lift_note"],
                    }
                    if ne["lift"] is None and "100" in str(patched.get("claim") or ""):
                        patched["claim"] = (
                            f"关联事件「{patched.get('event_type')}」（第 {patched.get('hop', 0)} 跳，对象「{patched.get('entity_label')}」）"
                            f"{ne['claim_clause']}；属有记录支持的关联线索，待现场核实。"
                        )
                    new_assocs.append(patched)
                    continue
            new_assocs.append(item)
        if changed:
            out["conclusions"] = {**conc, "evidenced_associations": new_assocs}
    return out


@router.get("/metrics/definition")
async def api_watch_definition(ref: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    return await watch_definition(session, ref)


@router.get("/metrics")
async def api_list_monitoring_metrics(
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List enabled semantic metrics visible to the current principal (RBAC-filtered & redacted for restricted users)."""
    from app.data.semantic_metrics import authorized_metric_source_ids
    from app.db.models_metrics import SemanticMetric

    principal = deps.current_principal()
    is_restricted = deps.restricted()
    stmt = select(SemanticMetric).where(SemanticMetric.status == "enabled").order_by(SemanticMetric.name.asc(), SemanticMetric.key.asc())
    rows = list((await session.execute(stmt)).scalars().all())
    if is_restricted:
        allowed_src_ids = await authorized_metric_source_ids(session, principal)
        rows = [m for m in rows if m.source_id in allowed_src_ids]

    items: list[dict[str, Any]] = []
    for m in rows:
        dims_out = []
        for d in list(m.dimensions or []):
            if not isinstance(d, dict) or not d.get("key"):
                continue
            if is_restricted:
                dims_out.append({"key": str(d["key"]), "label": str(d.get("label") or d["key"])})
            else:
                dims_out.append({
                    "key": str(d["key"]),
                    "label": str(d.get("label") or d["key"]),
                    "column": str(d.get("column") or d["key"]),
                    "entity_key": d.get("entity_key"),
                })
        item: dict[str, Any] = {
            "id": m.id,
            "key": m.key,
            "name": m.name,
            "unit": str(m.unit or ""),
            "description": str(m.description or ""),
            "status": str(m.status or "enabled"),
            "default_time_grain": str(m.default_time_grain or "day"),
            "dimensions": dims_out,
        }
        if not is_restricted:
            item["source_id"] = m.source_id
        items.append(item)
    return {"items": items, "total": len(items), "restricted": is_restricted}


@router.get("/metrics/{metric_key}/context")
async def api_metric_monitoring_context(
    metric_key: str,
    search: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Dynamically return settled date range, watermark, and searchable authorized business objects."""
    principal = deps.current_principal()
    try:
        return await discover_metric_context(
            session,
            metric_key=metric_key,
            principal=principal,
            search=search,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "metric_not_found") from None


@router.get("/watches/{watch_id}/context", dependencies=[Depends(_require_watch_access)])
async def api_watch_monitoring_context(
    watch_id: str,
    search: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return dynamic date range & object catalog anchored to a specific watch's metric & watermark."""
    from app.db.models_monitoring import MetricWatch as _MW

    principal = deps.current_principal()
    watch = await session.get(_MW, watch_id)
    if watch is None:
        raise CodedHTTPException(404, f"找不到监控任务「{watch_id}」", "watch_not_found")
    try:
        return await discover_metric_context(
            session,
            metric_key=watch.metric_key,
            principal=principal,
            watch=watch,
            search=search,
        )
    except PermissionError as exc:
        raise CodedHTTPException(403, str(exc), "monitoring_forbidden") from None
    except ValueError as exc:
        raise CodedHTTPException(404, str(exc), "metric_not_found") from None


@router.post("/demo/init")
async def api_init_demo_env(
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    principal = deps.current_principal()
    if deps.restricted():
        raise CodedHTTPException(403, "仅搭建者或管理员可初始化隔离合成演示环境", "demo_forbidden")
    actor = deps.actor_of(x_actor) or principal.username or "demo_admin"
    return await init_isolated_demo_env(session, actor=actor)


@router.post("/demo/reset")
async def api_reset_demo_env(
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if deps.restricted():
        raise CodedHTTPException(403, "仅搭建者或管理员可重置隔离合成演示环境", "demo_forbidden")
    return await reset_isolated_demo_env(session)
