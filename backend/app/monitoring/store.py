"""Persistent idempotency, versioned MetricWatch store, validation & health queries.

SQLite + PostgreSQL portable:
- Uses `app.db.portable.insert_ignore` for atomic idempotency claims across processes.
- Uses optimistic CAS (`WHERE id = :id AND revision = :expected_revision`) for all watch & incident mutations.
- Reuses `app.scheduler.cron` for cron expression validation & `next_check_at` scheduling (zero duplicated cron engine).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
import hashlib
import json
from typing import Any

from sqlalchemy import case, delete, desc, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.monitoring.execution import WatchBindingConflict, bind_watch, calculation_dependencies, matches_definition
from app.monitoring.watch_access import BOUNDARY, freeze_access
from app.data.entities import list_entities
from app.data.semantic_metrics import MetricNotFound, get_metric
from app.semantics.windows import period_lag, settled_cron
from app.db.base import new_id, utcnow
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import (
    MetricIncident,
    MetricObservation,
    MetricScheduleProgress,
    MetricWatch,
    MetricWatchVersion,
    MonitoringRequest,
    WATCH_STATES,
)
from app.monitoring.incident_status import active_condition, followup_condition, review_condition
from app.db.portable import insert_ignore
from app.monitoring.diagnose import authorize_diagnosis_access, resolve_diagnosis_scope
from app.monitoring.evaluator import opt_float, opt_int
from app.monitoring.observation_history import content_digest
from app.monitoring.watch_context import from_check, merge_watch_config, published_watch_context
from app.monitoring.policy import validate_policy_config
from app.monitoring.quality import (
    _canonical_sha256,
    inspect_sql_template_risks,
    snapshot_metric_definition,
)
from app.monitoring.subjects import (
    extract_monitoring_target,
    resolve_monitoring_subjects,
    validate_monitoring_target,
    validate_scope_strict,
)
from app.scheduler import cron as sched_cron


class MonitoringConflictError(Exception):
    """Raised on CAS revision mismatch or Idempotency-Key body conflict (HTTP 409)."""

    def __init__(self, message: str, *, code: str = "conflict", current_revision: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.current_revision = current_revision


class MonitoringValidationError(Exception):
    """Raised on invalid watch config or illegal state transition (HTTP 422)."""

    def __init__(self, message: str, *, code: str = "validation_failed", issues: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.issues = issues or []


def canonical_digest(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def scope_hash_of(scope: Mapping[str, Any] | None) -> str:
    norm: dict[str, Any] = {}
    for k, v in sorted((scope or {}).items()):
        if v is None or v == "" or v == []:
            continue
        if isinstance(v, (list, tuple, set)):
            norm[str(k)] = sorted(str(x) for x in v)
        else:
            norm[str(k)] = str(v)
    return _canonical_sha256(norm)


# ---------------------------------------------------------------------------
# Persistent DB Idempotency (SQLite & PostgreSQL safe)
# ---------------------------------------------------------------------------


async def claim_idempotent_request(
    session: AsyncSession,
    *,
    actor: str,
    operation: str,
    idempotency_key: str,
    body_digest: str,
    lease_seconds: int = 300,
) -> tuple[bool, MonitoringRequest]:
    """Atomically claim `(actor, operation, idempotency_key)` in `monitoring_requests`.

    Returns `(is_new_claim, row)`.
    - If existing row has a DIFFERENT `body_digest`, raises `MonitoringConflictError(409)`.
    - If existing row has the SAME `body_digest` and is completed (or still leased), returns `(False, row)`.
    - If existing row failed or its pending lease expired (crash recovery!), atomically re-claims it.
    """
    now = utcnow()
    lease_until = now + timedelta(seconds=lease_seconds)
    req_id = new_id()

    stmt = (
        insert_ignore(session, MonitoringRequest.__table__)
        .values(
            id=req_id,
            actor=actor[:120],
            operation=operation[:64],
            idempotency_key=idempotency_key[:200],
            body_digest=body_digest,
            state="pending",
            status_code=202,
            resource_ref=None,
            response_payload={},
            lease_until=lease_until,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["actor", "operation", "idempotency_key"])
    )
    res = await session.execute(stmt)
    await session.flush()

    row = (
        await session.execute(
            select(MonitoringRequest).where(
                MonitoringRequest.actor == actor[:120],
                MonitoringRequest.operation == operation[:64],
                MonitoringRequest.idempotency_key == idempotency_key[:200],
            )
        )
    ).scalar_one()

    if res.rowcount == 1:
        await session.commit()
        return True, row

    if row.body_digest != body_digest:
        raise MonitoringConflictError(
            "相同的 Idempotency-Key 不能用于不同请求体",
            code="idempotency_conflict",
        )

    # Crash recovery: failed or expired pending lease can be safely re-claimed
    if row.state == "failed" or (row.state == "pending" and row.lease_until is not None and row.lease_until < now):
        upd = await session.execute(
            update(MonitoringRequest)
            .where(
                MonitoringRequest.id == row.id,
                MonitoringRequest.state == row.state,
            )
            .values(state="pending", lease_until=lease_until, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        if upd.rowcount == 1:
            await session.refresh(row)
            return True, row

    return False, row


async def complete_idempotent_request(
    session: AsyncSession,
    req_id: str,
    *,
    status_code: int,
    response_payload: dict[str, Any],
    resource_ref: str | None = None,
) -> None:
    await session.execute(
        update(MonitoringRequest)
        .where(MonitoringRequest.id == req_id)
        .values(
            state="completed",
            status_code=status_code,
            resource_ref=resource_ref,
            response_payload=response_payload,
            lease_until=None,
            updated_at=utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()


async def fail_idempotent_request(session: AsyncSession, req_id: str) -> None:
    await session.execute(
        update(MonitoringRequest)
        .where(MonitoringRequest.id == req_id)
        .values(state="failed", lease_until=None, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    await session.commit()


# ---------------------------------------------------------------------------
# Watch Validation & Serialization
# ---------------------------------------------------------------------------


def serialize_version(v: MetricWatchVersion) -> dict[str, Any]:
    rule_clean = {
        k: val
        for k, val in (v.rule_config or {}).items()
        if k not in ("monitoring_target", "_frozen_event_policy", "_frozen_event_policy_meta", BOUNDARY)
    }
    target_cfg = extract_monitoring_target(rule_config=v.rule_config or {})
    event_policy = dict((v.rule_config or {}).get("_frozen_event_policy") or {})
    event_policy_meta = dict((v.rule_config or {}).get("_frozen_event_policy_meta") or {})
    return {
        "id": v.id,
        "watch_id": v.watch_id,
        "version": v.version,
        "metric_key": v.metric_key,
        "metric_version": v.metric_version,
        "source_id": v.source_id,
        "definition_hash": v.definition_hash,
        "dependency_hash": v.dependency_hash,
        "grain": v.grain,
        "timezone": v.timezone,
        "scope": dict(v.scope or {}),
        "scope_hash": v.scope_hash,
        "monitoring_target": target_cfg,
        "event_policy": event_policy,
        "event_policy_meta": event_policy_meta or None,
        "calendar_ref": v.calendar_ref,
        "calendar_tags": dict(v.calendar_tags or {}),
        "baseline": dict(v.baseline_config or {}),
        "rule": rule_clean,
        "budget": dict(v.budget_config or {}),
        "reconcile_spec": dict(v.reconcile_spec) if isinstance(v.reconcile_spec, dict) else None,
        "schedule": dict(v.schedule_config or {}),
        "schedule_id": v.schedule_id,
        "execution_principal_ref": v.execution_principal_ref,
        "notifications": list(v.notifications or []),
        "require_verified_trust": bool(v.require_verified_trust),
        "rolled_back_from_version": v.rolled_back_from_version,
        "note": v.note,
        "created_by": v.created_by,
        "created_at": v.created_at.isoformat() if v.created_at else None,
    }


def allowed_actions_for_watch(watch: MetricWatch) -> list[str]:
    if watch.state == "draft":
        acts = ["edit_draft", "validate", "save_version", "archive"]
        if watch.latest_version > 0:
            acts.extend(["replay", "enter_shadow"])
        return acts
    if watch.state == "shadow":
        return ["save_version", "replay", "check_now", "activate", "pause", "rollback", "archive"]
    if watch.state == "active":
        return ["save_version", "replay", "check_now", "pause", "rollback", "archive"]
    if watch.state == "paused":
        return ["edit_draft", "save_version", "replay", "check_now", "resume_shadow", "activate", "rollback", "archive"]
    return ["replay"]  # archived


def serialize_watch(
    watch: MetricWatch,
    *,
    active_ver: MetricWatchVersion | None = None,
    latest_ver: MetricWatchVersion | None = None,
) -> dict[str, Any]:
    return {
        "id": watch.id,
        "owner": watch.owner,
        "name": watch.name,
        "description": watch.description,
        "metric_key": watch.metric_key,
        "state": watch.state,
        "active_version": watch.active_version,
        "active_revision": watch.active_version,
        "latest_version": watch.latest_version,
        "schedule_id": watch.schedule_id,
        "next_check_at": watch.next_check_at.isoformat() if watch.next_check_at else None,
        "last_checked_at": watch.last_checked_at.isoformat() if watch.last_checked_at else None,
        "watermark_period": watch.watermark_period,
        "draft_config": {k: v for k, v in (watch.draft_config or {}).items() if k != BOUNDARY},
        "revision": watch.revision,
        "last_error": watch.last_error,
        "allowed_actions": allowed_actions_for_watch(watch),
        "active_version_detail": serialize_version(active_ver) if active_ver else None,
        "latest_version_detail": serialize_version(latest_ver) if latest_ver else None,
        "created_at": watch.created_at.isoformat() if watch.created_at else None,
        "updated_at": watch.updated_at.isoformat() if watch.updated_at else None,
    }


def _compute_next_check_at(
    schedule_cfg: Mapping[str, Any] | None,
    tz_name: str,
    now: datetime | None = None,
    *,
    rule_config: Mapping[str, Any] | None = None,
    baseline_config: Mapping[str, Any] | None = None,
    calendar_ref: str = "",
    calendar_tags: Mapping[str, str] | None = None,
) -> datetime | None:
    cfg = dict(schedule_cfg or {})
    cron_expr = str(cfg.get("cron") or "").strip()
    if not cron_expr:
        return None
    spec = sched_cron.parse(cron_expr)
    eff_tz = str(cfg.get("timezone") or tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    zone = sched_cron.zone(eff_tz)
    from app.monitoring.evaluator import extract_full_calendar_policy, is_explicitly_skipped_period

    cal_pol = extract_full_calendar_policy(
        rule_config,
        baseline_config,
        calendar_ref=calendar_ref,
        calendar_tags=calendar_tags,
    )
    has_skips = bool(
        cal_pol["skip_weekends"]
        or cal_pol["non_working_days"]
        or cal_pol["non_working_dates"]
        or (cal_pol["skip_calendar_tags"] and calendar_tags)
    )
    cursor = now or utcnow()
    for _ in range(400):
        cand = sched_cron.next_fire(spec, zone, cursor)
        if cand is None:
            return None
        if not has_skips:
            return cand
        local_dt = cand.astimezone(zone)
        local_day = local_dt.date().isoformat()
        if not is_explicitly_skipped_period(
            local_day,
            grain="day",
            calendar_tags=calendar_tags,
            skip_calendar_tags=cal_pol["skip_calendar_tags"],
            skip_weekends=cal_pol["skip_weekends"],
            non_working_days=cal_pol["non_working_days"],
            non_working_dates=cal_pol["non_working_dates"],
            calendar_ref=cal_pol["calendar_ref"],
        ):
            return cand
        # Skip the entire excluded date even for per-minute schedules.
        cursor = datetime.combine(local_dt.date() + timedelta(days=1), datetime.min.time(), zone) - timedelta(seconds=1)
    raise MonitoringValidationError("排期与业务日历没有可用的检查日", code="invalid_schedule")


async def validate_watch_config(
    session: AsyncSession,
    *,
    config: Mapping[str, Any],
    principal: Any = None,
    resolved: dict[str, Any] | None = None,
    inherit_publication: bool = True,
    watch_id: str | None = None,
) -> dict[str, Any]:
    """Validate watch configuration, checking metric, source auth, scope, policy rules, cron & SQL hygiene."""
    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    metric_key = str(config.get("metric_key") or "").strip()
    if not metric_key:
        issues.append({"code": "missing_metric_key", "field": "metric_key", "blocking": True, "message": "缺少必填指标键 metric_key"})
        return {"valid": False, "issues": issues, "warnings": warnings}

    try:
        metric = await get_metric(session, metric_key)
    except MetricNotFound:
        issues.append({"code": "metric_not_found", "field": "metric_key", "blocking": True, "message": f"找不到受管语义指标「{metric_key}」"})
        return {"valid": False, "issues": issues, "warnings": warnings}

    if str(metric.status or "enabled") != "enabled":
        issues.append({"code": "metric_not_enabled", "field": "metric_key", "blocking": True, "message": f"指标「{metric_key}」未启用（status={metric.status}）"})

    source = await session.get(DataSource, metric.source_id)
    if source is None or not source.enabled:
        issues.append({"code": "datasource_inactive", "field": "metric_key", "blocking": True, "message": f"指标「{metric_key}」所属数据源不可用"})
        return {"valid": False, "issues": issues, "warnings": warnings}

    # Verify principal authorization on root metric
    try:
        actor_label, is_restricted, permitted_source_ids = await authorize_diagnosis_access(
            session,
            metric=metric,
            principal=principal,
            require_explicit_when_auth_on=False,
        )
    except PermissionError as exc:
        issues.append({"code": "monitoring_forbidden", "field": "execution_principal_ref", "blocking": True, "message": str(exc)})
        return {"valid": False, "issues": issues, "warnings": warnings}

    if inherit_publication:
        config = merge_watch_config(await published_watch_context(session, metric), config)
    if resolved is not None:
        resolved.update(config)
    all_entities = await list_entities(session)

    # Validate scope strictly (reject arrays, bad JSON shapes, unknown dims, nonexistent object codes!)
    eff_scope: dict[str, Any] = {}
    scope_label = ""
    raw_scope = config.get("scope")
    try:
        eff_scope, scope_label = await validate_scope_strict(
            session,
            metric=metric,
            source=source,
            raw_scope=raw_scope,
            entities=all_entities,
            validate_values=True,
        )
    except ValueError as exc:
        issues.append({"code": "invalid_scope", "field": "scope", "blocking": True, "message": str(exc)})

    # Validate monitoring_target (overall | per_object | both)
    raw_target = config.get("monitoring_target")
    if raw_target is None and isinstance(config.get("rule"), Mapping):
        raw_target = config["rule"].get("monitoring_target")
    issues.extend(validate_monitoring_target(raw_target, metric=metric))
    norm_target = extract_monitoring_target(config)

    # Validate baseline, rule & budget
    issues.extend(
        validate_policy_config(
            baseline_config=config.get("baseline") or {},
            rule_config=config.get("rule") or {},
            budget_config=config.get("budget") or {},
            unit=str(metric.unit or ""),
        )
    )

    if any(i.get("code") == "invalid_budget" for i in issues):
        return {"valid": False, "issues": issues, "warnings": warnings}

    # Validate optional cron & timezone
    tz_name = str(config.get("timezone") or "Asia/Shanghai")
    try:
        sched_cron.zone(tz_name)
    except sched_cron.TimezoneError as exc:
        issues.append({"code": "invalid_timezone", "field": "timezone", "blocking": True, "message": str(exc)})

    sched_cfg = dict(config.get("schedule") or {})
    if sched_cfg.get("cron"):
        try:
            sched_cron.parse(str(sched_cfg["cron"]))
        except sched_cron.CronError as exc:
            issues.append({"code": "invalid_cron", "field": "schedule.cron", "blocking": True, "message": str(exc)})

    # Surface static SQL template risks as warnings
    if metric.sql_template:
        for r in inspect_sql_template_risks(
            str(metric.sql_template),
            date_column=str(metric.date_column or ""),
            dialect=source.kind,
            unit=str(metric.unit or ""),
        ):
            warnings.append(r.to_dict())

    spec = config.get("reconcile_spec")
    if not isinstance(spec, Mapping) or not spec.get("fact_table"):
        warnings.append({
            "code": "no_reconcile_spec",
            "message": "未配置独立复算规则，运行时将标记为「未独立复算（观测级）」。",
        })

    snap = snapshot_metric_definition(metric, entities=all_entities, timezone_name=tz_name)

    bud_raw = config.get("budget") if isinstance(config.get("budget"), Mapping) else {}
    max_llm_calls = max(0, opt_int(bud_raw, "max_llm_calls", 3))
    total_limit = opt_int(bud_raw, "max_source_requests", 0) if bud_raw.get("max_source_requests") is not None else None
    if total_limit is not None and total_limit < 2:
        warnings.append({"code": "limited_source_budget",
                         "message": "总请求上限可能不足以完成两期核验。到达上限时将停止诊断并标记预算不足。"})
    raw_inv_mode = str(
        (bud_raw or {}).get("investigation_mode")
        or config.get("investigation_mode")
        or ("deterministic" if max_llm_calls == 0 else "ai_assisted")
    ).strip().lower()
    if raw_inv_mode not in ("deterministic", "ai_assisted", "autonomous"):
        raw_inv_mode = "deterministic" if max_llm_calls == 0 else "ai_assisted"
    if max_llm_calls == 0:
        raw_inv_mode = "deterministic"

    # Compute target subject preview (object count, sample roster, checks per run & budget estimate)
    target_preview: dict[str, Any] | None = {
        "mode": norm_target["mode"],
        "split_dims": list(norm_target["split_by"]),
        "object_count": 1,
        "sample_labels": [scope_label or "整体汇总"],
        "estimated_checks_per_run": 1,
        "snapshot_objects": [eff_scope] if eff_scope else [],
    }
    if norm_target["mode"] in ("per_object", "both"):
        target_preview = None
    if target_preview is None and not any(i.get("blocking", True) for i in issues):
        from app.monitoring.roster import RosterInvalid, inherit_roster, validate_roster

        try:
            review = norm_target["new_object_policy"] == "require_approval"
            if inherit_publication and (review or norm_target["object_snapshot"]):
                existing = await inherit_roster(session, watch_id, metric, eff_scope, norm_target, raw_target,
                                                snap.definition_hash)
            else:
                existing = set()
            subj_res = await resolve_monitoring_subjects(
                session,
                metric=metric,
                source=source,
                base_scope=eff_scope,
                target_cfg=norm_target,
                entities=all_entities,
                principal=principal,
            )
            if inherit_publication:
                validate_roster(norm_target, existing, subj_res)
            obj_subjs = [s for s in subj_res["subjects"] if not s.is_overall or not subj_res["split_dims"]]
            target_preview = {
                "mode": subj_res["mode"],
                "split_dims": subj_res["split_dims"],
                "object_count": subj_res["object_count"],
                "sample_labels": [s.scope_label for s in obj_subjs[:10]],
                "snapshot_labels": [s.scope_label for s in obj_subjs],
                "roster_missing": bool(review and not norm_target["object_snapshot"] and subj_res["split_dims"]),
                "object_snapshot_version": norm_target["object_snapshot_version"],
                "estimated_checks_per_run": len(subj_res["subjects"]),
                "snapshot_objects": subj_res["snapshot_objects"],
                "truncated": subj_res["truncated"],
                "pending_new_objects": subj_res["pending_new_objects"],
            }
            if not subj_res["object_count"]:
                target_preview = None
                issues.append(dict(code="no_objects", field="monitoring_target", blocking=True,
                                   message="当前范围没有可跟踪的对象，请核对筛选条件和数据。"))
        except RosterInvalid as exc:
            target_preview = None
            issues.append(dict(code="invalid_roster", field="monitoring_target", blocking=True, message=str(exc)))
        except Exception:  # A failed roster lookup is never an overall watch.
            target_preview = None
            issues.append(dict(code="roster_unavailable", field="monitoring_target", blocking=True,
                               message="暂时无法核对对象名单，请检查来源和权限后重试。"))

    return {
        "valid": not any(i.get("blocking", True) for i in issues),
        "issues": issues,
        "warnings": warnings,
        "resolved_scope": eff_scope,
        "scope_label": scope_label or "全量口径",
        "scope_hash": scope_hash_of(eff_scope),
        "monitoring_target": norm_target,
        "target_preview": target_preview,
        "metric_snapshot": snap.to_dict(),
        "has_reconcile_spec": isinstance(spec, Mapping) and bool(spec.get("fact_table")),
        "calendar_ref": str(config.get("calendar") or config.get("calendar_ref") or ""),
        "actor": actor_label,
        "restricted": is_restricted,
        "permitted_source_count": len(permitted_source_ids) if permitted_source_ids is not None else None,
        "budget_preview": {
            "max_source_requests": total_limit,
            "max_queries": max(1, opt_int(bud_raw, "max_queries", 12)),
            "max_depth": max(0, opt_int(bud_raw, "max_depth", 2)),
            "max_hops": max(0, opt_int(bud_raw, "max_hops", 1)),
            "max_seconds": max(5, int(opt_float(bud_raw, "max_seconds", 60.0))),
            "max_llm_calls": max_llm_calls,
            "investigation_mode": raw_inv_mode,
        },
    }


# ---------------------------------------------------------------------------
# Watch CRUD, Versioning, Rollback & Lifecycle Transitions
# ---------------------------------------------------------------------------


async def create_watch(
    session: AsyncSession,
    *,
    name: str,
    metric_key: str,
    owner: str,
    description: str = "",
    draft_config: Mapping[str, Any] | None = None,
    schedule_id: str | None = None,
    principal: Any = None,
) -> dict[str, Any]:
    """Create a new MetricWatch in `draft` state (never auto-activated)."""
    cfg = dict(draft_config or {})
    cfg.setdefault("metric_key", metric_key)
    if not all(k in cfg for k in ("grain", "rule")):
        try:
            metric = await get_metric(session, metric_key)
        except MetricNotFound:
            raise MonitoringValidationError("找不到指定指标。", code="metric_not_found") from None
        cfg.setdefault("grain", metric.default_time_grain or "day")
        if "%" not in (metric.unit or ""):
            cfg.setdefault("rule", {"direction": "down", "change_unit": "abs", "threshold_delta": 3.0,
                                    "consecutive": 2, "recover_abs": 1.0, "recover_periods": 2})
    if cfg["grain"] != "day":
        cfg.setdefault("schedule", {"cron": settled_cron(cfg["grain"]), "on_data_update": False})
        cfg.setdefault("baseline", {"kind": "previous_period"})
    cfg.setdefault("timezone", "Asia/Shanghai")
    cfg.setdefault("scope", {})
    cfg.setdefault("baseline", {"kind": "same_weekday_median", "lookback_weeks": 8, "min_points": 4})
    cfg.setdefault("rule", {"direction": "down", "drop_pp": 3.0, "change_unit": "pp", "consecutive": 2, "recover_pp": 1.0, "recover_periods": 2})
    cfg.setdefault("budget", {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 3})
    cfg.setdefault("notifications", [])

    val = await validate_watch_config(session, config=cfg, principal=principal)
    blocking_create_codes = (
        "invalid_budget",
        "metric_not_found",
        "datasource_inactive",
        "monitoring_forbidden",
        "invalid_scope",
        "invalid_monitoring_target",
        "invalid_monitor_mode",
        "missing_split_by",
        "unknown_split_dimension",
        "invalid_new_object_policy", "invalid_roster",
    )
    bad = [i for i in val["issues"] if i.get("code") in blocking_create_codes]
    if bad:
        first = bad[0]
        if first["code"] == "monitoring_forbidden":
            raise PermissionError(first["message"])
        raise MonitoringValidationError(first["message"], code=first["code"], issues=val["issues"])
    if val.get("resolved_scope") is not None:
        cfg["scope"] = dict(val["resolved_scope"])
    if val.get("monitoring_target"):
        cfg["monitoring_target"] = dict(val["monitoring_target"])

    cfg[BOUNDARY] = await freeze_access(session, metric_key.strip(), principal)
    watch = MetricWatch(
        id=new_id(),
        owner=owner,
        name=name.strip(),
        description=description.strip(),
        metric_key=metric_key.strip(),
        state="draft",
        active_version=None,
        latest_version=0,
        schedule_id=schedule_id,
        draft_config=cfg,
        revision=1,
    )
    session.add(watch)
    await session.commit()
    await session.refresh(watch)
    out = serialize_watch(watch)
    out["validation"] = val
    return out


async def get_watch_detail(session: AsyncSession, watch_id: str) -> dict[str, Any] | None:
    watch = await session.get(MetricWatch, watch_id)
    if watch is None:
        return None
    active_ver = None
    latest_ver = None
    if watch.active_version is not None:
        active_ver = (
            await session.execute(
                select(MetricWatchVersion).where(
                    MetricWatchVersion.watch_id == watch.id,
                    MetricWatchVersion.version == watch.active_version,
                )
            )
        ).scalar_one_or_none()
    if watch.latest_version > 0:
        if active_ver is not None and watch.latest_version == active_ver.version:
            latest_ver = active_ver
        else:
            latest_ver = (
                await session.execute(
                    select(MetricWatchVersion).where(
                        MetricWatchVersion.watch_id == watch.id,
                        MetricWatchVersion.version == watch.latest_version,
                    )
                )
            ).scalar_one_or_none()
    return serialize_watch(watch, active_ver=active_ver, latest_ver=latest_ver)


async def list_watches(
    session: AsyncSession,
    *,
    metric_key: str | None = None,
    state: str | None = None,
    owner: str | None = None,
    visible_ids: list[str] | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    stmt = select(MetricWatch)
    if visible_ids is not None:
        stmt = stmt.where(MetricWatch.id.in_(visible_ids))
    if metric_key:
        stmt = stmt.where(MetricWatch.metric_key == metric_key)
    if state:
        stmt = stmt.where(MetricWatch.state == state)
    if owner:
        stmt = stmt.where(MetricWatch.owner == owner)
    if cursor:
        anchor = await session.scalar(stmt.with_only_columns(MetricWatch.created_at).where(MetricWatch.id == cursor))
        if anchor is None:
            return {"items": [], "next_cursor": None, "has_more": False}
        stmt = stmt.where((MetricWatch.created_at < anchor) |
                          ((MetricWatch.created_at == anchor) & (MetricWatch.id < cursor)))
    stmt = stmt.order_by(desc(MetricWatch.created_at), desc(MetricWatch.id)).limit(max(1, min(limit, 200)) + 1)
    rows = list((await session.execute(stmt)).scalars().all())
    has_more = len(rows) > limit
    items = rows[:limit]
    return {
        "items": [serialize_watch(w) for w in items],
        "next_cursor": items[-1].id if has_more and items else None,
        "has_more": has_more,
    }


async def update_watch_draft(
    session: AsyncSession,
    *,
    watch_id: str,
    expected_revision: int,
    name: str | None = None,
    description: str | None = None,
    draft_config: Mapping[str, Any] | None = None,
    principal: Any = None,
) -> dict[str, Any]:
    watch = await session.get(MetricWatch, watch_id)
    if watch is None:
        raise ValueError(f"找不到监控任务「{watch_id}」")
    if watch.state == "archived":
        raise MonitoringValidationError("已归档的监控任务不可编辑草稿", code="watch_archived")

    updates: dict[str, Any] = {"revision": expected_revision + 1, "updated_at": utcnow()}
    if name is not None:
        updates["name"] = name.strip()
    if description is not None:
        updates["description"] = description.strip()
    if draft_config is not None:
        merged = merge_watch_config(watch.draft_config or {}, draft_config)
        merged["metric_key"] = str(merged.get("metric_key") or watch.metric_key)
        val = await validate_watch_config(session, config=merged, principal=principal, watch_id=watch_id)
        bad_patch = [
            i
            for i in val["issues"]
            if i.get("code") in (
                "invalid_budget", "monitoring_forbidden", "metric_not_found", "datasource_inactive",
                "invalid_scope",
                "invalid_monitoring_target",
                "invalid_monitor_mode",
                "missing_split_by",
                "unknown_split_dimension", "invalid_new_object_policy", "invalid_roster",
            )
        ]
        if bad_patch:
            raise MonitoringValidationError(bad_patch[0]["message"], code=bad_patch[0]["code"], issues=val["issues"])
        merged["scope"] = dict(val["resolved_scope"])
        if val.get("monitoring_target"):
            merged["monitoring_target"] = dict(val["monitoring_target"])
        merged[BOUNDARY] = await freeze_access(session, merged["metric_key"], principal)
        updates["draft_config"] = merged
        updates["metric_key"] = merged["metric_key"]

    res = await session.execute(
        update(MetricWatch)
        .where(MetricWatch.id == watch_id, MetricWatch.revision == expected_revision)
        .values(**updates)
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        await session.rollback()
        fresh = await session.get(MetricWatch, watch_id)
        raise MonitoringConflictError(
            "监控任务已被其他操作修改，请刷新修订号后重试",
            code="revision_conflict",
            current_revision=fresh.revision if fresh else None,
        )
    await session.commit()
    session.expire(watch)
    detail = await get_watch_detail(session, watch_id)
    assert detail is not None
    return detail


def _snapshot_frozen_event_policy_bundle(
    metric: Any,
    entities: Sequence[Any],
    *,
    max_hops: int = 2,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Freeze the COMPLETE authoritative set of confirmed event channels (non-credential) for a MetricWatchVersion.

    Captures referenced entities on `metric.dimensions` plus 1..max_hops confirmed related entities,
    keyed by unique channel identity so multi-channel same-table and cross-source same-table bindings
    never overwrite each other and newly added or edited bindings never leak into older versions.
    """
    from app.data.entities import confirmed_event_bindings, confirmed_relations, event_binding_channel_key

    ent_by_key = {
        str(getattr(ent, "key", "") or "").strip().lower(): ent
        for ent in (entities or ())
        if str(getattr(ent, "key", "") or "").strip()
    }
    seed_ekeys: set[str] = {
        str(d.get("entity_key") or "").strip().lower()
        for d in (getattr(metric, "dimensions", None) or [])
        if isinstance(d, Mapping) and str(d.get("entity_key") or "").strip()
    }
    # Fallback matching by physical binding column when entity_key is omitted on dimension
    if not seed_ekeys and metric is not None:
        m_tbl = str(getattr(metric, "table_name", "") or "").strip().lower()
        m_cols = {
            str(d.get("column") or d.get("key") or "").rsplit(".", 1)[-1].strip().lower()
            for d in (getattr(metric, "dimensions", None) or [])
            if isinstance(d, Mapping)
        }
        for ekey, ent in ent_by_key.items():
            for b in getattr(ent, "bindings", None) or []:
                if not isinstance(b, Mapping):
                    continue
                if str(b.get("table_name") or "").strip().lower() == m_tbl and str(b.get("column_name") or "").strip().lower() in m_cols:
                    seed_ekeys.add(ekey)
                    break

    # Expand 1..max_hops along confirmed relations so multi-hop event channels are also frozen
    captured_ekeys: set[str] = set(seed_ekeys) if seed_ekeys else set(ent_by_key.keys())
    frontier = set(captured_ekeys)
    for _ in range(max(0, int(max_hops))):
        nxt: set[str] = set()
        for ek in frontier:
            ent = ent_by_key.get(ek)
            if ent is None:
                continue
            for rel in confirmed_relations(ent, include_proposed=False):
                tk = str(rel.get("target_entity_key") or "").strip().lower()
                if tk and tk in ent_by_key and tk not in captured_ekeys:
                    captured_ekeys.add(tk)
                    nxt.add(tk)
        frontier = nxt
        if not frontier:
            break

    frozen_ts = utcnow().isoformat()
    policy: dict[str, dict[str, Any]] = {}
    for ekey in sorted(captured_ekeys):
        ent = ent_by_key.get(ekey)
        if ent is None:
            continue
        for eb in confirmed_event_bindings(ent, include_proposed=False):
            tbl = str(eb.get("table_name") or "").strip()
            if not tbl:
                continue
            base_pkey = event_binding_channel_key(ekey, eb)
            pkey = base_pkey
            if pkey in policy:
                bid = str(eb.get("id") or eb.get("key") or "").strip().lower()
                suffix = bid if bid and f"{base_pkey}::{bid}" not in policy else f"ch{len(policy) + 1}"
                pkey = f"{base_pkey}::{suffix}"
            raw_lag = eb.get("event_window_lag_periods")
            policy[pkey] = {
                "snapshot_schema_version": 2,
                "binding_id": str(eb.get("id") or ""),
                "channel_key": pkey,
                "key": str(eb.get("key") or ""),
                "name": str(eb.get("name") or tbl),
                "entity_key": ekey,
                "source_id": str(eb.get("source_id") or ""),
                "source_name": str(eb.get("source_name") or ""),
                "table_name": tbl,
                "entity_column": str(eb.get("entity_column") or ""),
                "timestamp_column": str(eb.get("timestamp_column") or ""),
                "timestamp_kind": str(eb.get("timestamp_kind") or ""),
                "event_type_column": str(eb.get("event_type_column") or ""),
                "severity_column": str(eb.get("severity_column") or ""),
                "detail_columns": list(eb.get("detail_columns") or []),
                "record_id_column": str(eb.get("record_id_column") or ""),
                "scope_columns": dict(eb.get("scope_columns") or {}),
                "parent_scope_columns": dict(eb.get("parent_scope_columns") or {}),
                "filter_sql": str(eb.get("filter_sql") or ""),
                "status": str(eb.get("status") or "confirmed"),
                "event_window_lag_periods": (int(raw_lag) if raw_lag is not None else None),
                "require_onsite_confirmation": (
                    bool(eb.get("require_onsite_confirmation"))
                    if eb.get("require_onsite_confirmation") is not None
                    else True
                ),
                "rule_version": str(eb.get("rule_version") or ""),
                "rule_source": str(eb.get("rule_source") or ""),
                "timezone": str(eb.get("timezone") or ""),
                "stored_timezone": str(eb.get("stored_timezone") or ""),
                "calendar_ref": str(eb.get("calendar_ref") or ""),
                "shift_mode": str(eb.get("shift_mode") or ""),
                "non_working_days": list(eb.get("non_working_days") or []),
                "non_working_dates": list(eb.get("non_working_dates") or []),
                "owner_workspace_id": eb.get("owner_workspace_id"),
                "business_day_cutoff_hour": (
                    int(eb["business_day_cutoff_hour"])
                    if eb.get("business_day_cutoff_hour") is not None
                    else None
                ),
                "cross_day_attribution": str(eb.get("cross_day_attribution") or ""),
                "frozen_at": frozen_ts,
            }
    meta = {
        "snapshot_schema_version": 2,
        "authoritative": True,
        "captured_entities": sorted(captured_ekeys),
        "calculation_dependencies": calculation_dependencies(metric, entities),
        "binding_count": len(policy),
        "frozen_at": frozen_ts,
    }
    return policy, meta


def _snapshot_frozen_event_policy(metric: Any, entities: Sequence[Any]) -> dict[str, Any]:
    """Compatibility wrapper returning the complete v2 frozen event policy map."""
    policy, _ = _snapshot_frozen_event_policy_bundle(metric, entities)
    return policy


async def create_watch_version(
    session: AsyncSession,
    *,
    watch_id: str,
    expected_revision: int,
    config: Mapping[str, Any] | None,
    actor: str,
    note: str = "",
    principal: Any = None,
    _restore: MetricWatchVersion | None = None,
    _model_rollback: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Validate and freeze an immutable `MetricWatchVersion` without auto-activating it."""
    watch = await session.get(MetricWatch, watch_id)
    if watch is None:
        raise ValueError(f"找不到监控任务「{watch_id}」")
    if watch.state == "archived":
        raise MonitoringValidationError("已归档的监控任务不可新增版本", code="watch_archived")

    # A restored snapshot is a complete configuration, including empty fields.
    # Recheck current access and availability without borrowing newer defaults.
    if _restore is not None and _restore.watch_id != watch_id:
        raise ValueError("回退版本不属于此任务")
    merged_cfg = dict(config or {}) if _restore is not None else merge_watch_config(watch.draft_config or {}, config or {})
    merged_cfg["metric_key"] = str(merged_cfg.get("metric_key") or watch.metric_key)
    from app.notify.monitoring import managed, require_manager

    if managed(merged_cfg.get("notifications")):
        require_manager(principal)
    execution_actor = str(merged_cfg.get("execution_principal_ref") or actor)
    if getattr(principal, "mode", "off") != "off":
        # Only an authenticated administrator restoring an immutable version can
        # preserve the original service identity. A draft cannot delegate access.
        if _restore is None or not principal.at_least("admin"):
            execution_actor = principal.username
            merged_cfg.pop("execution_principal_ref", None)

    val = await validate_watch_config(
        session, config=merged_cfg, principal=principal, resolved=merged_cfg, inherit_publication=_restore is None,
        watch_id=watch_id,
    )
    if not val["valid"]:
        raise MonitoringValidationError(
            val["issues"][0]["message"],
            code=val["issues"][0]["code"],
            issues=val["issues"],
        )

    if (val.get("target_preview") or {}).get("roster_missing"):
        raise MonitoringValidationError("请核对并选定跟踪的对象，再保存版本。", code="roster_missing")
    roster = val.get("monitoring_target") or {}
    if roster.get("new_object_policy") == "require_approval" and roster.get("mode") != "overall":
        merged_cfg["monitoring_target"] = dict(roster)
    snap = val["metric_snapshot"]
    compared_hash = snap["definition_hash"]
    if _restore is not None and _model_rollback and _restore.metric_key in _model_rollback:
        # The model publisher restores the original definition via update_metric,
        # which advances the revision. Compare every field under the old number,
        # then pin the new, actual revision on the freshly minted watch.
        restored = await get_metric(session, _restore.metric_key)
        payload = {col.key: getattr(restored, col.key) for col in restored.__table__.columns}
        payload["version"] = _restore.metric_version
        compared_hash = snapshot_metric_definition(payload, timezone_name=_restore.timezone).definition_hash
    if _restore is not None and _restore.definition_hash != compared_hash:
        raise MonitoringConflictError(
            "该版本的指标定义或来源已变化，请重新核验并保存新版本。",
            code="rollback_definition_changed", current_revision=watch.revision,
        )
    # The initial freeze has resolved the authorized run. Later versions use
    # their own stored configuration, independent of historical run access.
    merged_cfg.pop("_check_origin", None)
    next_ver = int(watch.latest_version or 0) + 1
    eff_scope = val["resolved_scope"]
    tz_name = str(merged_cfg.get("timezone") or "Asia/Shanghai")
    sched_cfg = dict(merged_cfg.get("schedule") or {})
    sched_id = merged_cfg.get("schedule_id", watch.schedule_id)

    merged_cfg[BOUNDARY] = await freeze_access(session, snap["metric_key"], principal)

    # Optimistic CAS bump on parent watch
    res = await session.execute(
        update(MetricWatch)
        .where(MetricWatch.id == watch_id, MetricWatch.revision == expected_revision)
        .values(
            metric_key=merged_cfg["metric_key"],
            latest_version=next_ver,
            draft_config=merged_cfg,
            schedule_id=sched_id,
            revision=expected_revision + 1,
            updated_at=utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        await session.rollback()
        fresh = await session.get(MetricWatch, watch_id)
        raise MonitoringConflictError(
            "监控任务修订号已变化，无法保存新版本",
            code="revision_conflict",
            current_revision=fresh.revision if fresh else None,
        )

    norm_target = dict(val.get("monitoring_target") or extract_monitoring_target(merged_cfg))
    if _restore is None and norm_target["mode"] in ("per_object", "both") and not norm_target.get("object_snapshot"):
        # Freeze known object roster snapshot at version creation time (for missing_data & new_object tracking)
        snap_objs = (val.get("target_preview") or {}).get("snapshot_objects") or []
        if snap_objs:
            norm_target["object_snapshot"] = list(snap_objs)
    rule_to_store = {
        k: v
        for k, v in (merged_cfg.get("rule") or {}).items()
        if k not in ("monitoring_target", "_frozen_event_policy", "_frozen_event_policy_meta", BOUNDARY)
    }
    if norm_target["mode"] != "overall" or norm_target.get("split_by"):
        rule_to_store["monitoring_target"] = norm_target

    # Freeze COMPLETE authoritative event-binding policy onto this immutable watch version so future
    # additions, edits, filter changes, or deletions NEVER silently rewrite old versions!
    explicit_frozen_ev = (merged_cfg.get("rule") or {}).get("_frozen_event_policy")
    explicit_frozen_meta = (merged_cfg.get("rule") or {}).get("_frozen_event_policy_meta")
    if _restore is not None:
        if not isinstance(explicit_frozen_ev, Mapping):
            raise MonitoringValidationError("旧版本缺少事件绑定快照，请重新核准配置。", code="rollback_policy_missing")
        frozen_ev_policy = dict(explicit_frozen_ev)
        if isinstance(explicit_frozen_meta, Mapping):
            frozen_ev_meta = dict(explicit_frozen_meta)
        else:
            has_v2 = any(
                isinstance(v, Mapping) and int(v.get("snapshot_schema_version") or 0) >= 2
                for v in frozen_ev_policy.values()
            )
            frozen_ev_meta = (
                {
                    "snapshot_schema_version": 2,
                    "authoritative": True,
                    "binding_count": len(frozen_ev_policy),
                    "frozen_at": utcnow().isoformat(),
                }
                if has_v2
                else {}
            )
    else:
        metric_obj = await get_metric(session, snap["metric_key"])
        ents_for_freeze = await list_entities(session)
        frozen_ev_policy, frozen_ev_meta = _snapshot_frozen_event_policy_bundle(metric_obj, ents_for_freeze)
        # Honor explicit watch-level event_window_lag_periods override (preserving legitimate 0!)
        raw_ev_lag = rule_to_store.get("event_window_lag_periods")
        if raw_ev_lag is not None and str(raw_ev_lag).strip() != "":
            try:
                lag_int = max(0, min(14, int(raw_ev_lag)))
                for ch_val in frozen_ev_policy.values():
                    if isinstance(ch_val, dict):
                        ch_val["event_window_lag_periods"] = lag_int
                        ch_val["rule_source"] = f"watch_override:lag={lag_int}"
            except (TypeError, ValueError):
                pass
    # Always write BOTH keys (even when 0 bindings!) so authoritative-empty is distinguished from legacy-missing!
    rule_to_store[BOUNDARY] = merged_cfg[BOUNDARY]
    rule_to_store["_frozen_event_policy"] = frozen_ev_policy
    if frozen_ev_meta:
        rule_to_store["_frozen_event_policy_meta"] = frozen_ev_meta

    eff_reconcile_spec = merged_cfg.get("reconcile_spec") if val["has_reconcile_spec"] else None

    ver_row = MetricWatchVersion(
        id=new_id(),
        watch_id=watch_id,
        version=next_ver,
        metric_key=snap["metric_key"],
        metric_version=int(snap["metric_version"]),
        source_id=str(snap["source_id"]),
        definition_hash=str(snap["definition_hash"]),
        dependency_hash=str(snap["dependency_hash"]),
        grain=str(merged_cfg.get("grain") or snap["default_time_grain"] or "day"),
        timezone=tz_name,
        scope=eff_scope,
        scope_hash=val["scope_hash"],
        calendar_ref=str(merged_cfg.get("calendar") or merged_cfg.get("calendar_ref") or ""),
        calendar_tags=dict(merged_cfg.get("calendar_tags") or {}),
        baseline_config=dict(merged_cfg.get("baseline") or {}),
        rule_config=rule_to_store,
        budget_config=dict(val["budget_preview"]),
        reconcile_spec=eff_reconcile_spec,
        schedule_config=sched_cfg,
        schedule_id=sched_id,
        execution_principal_ref=execution_actor,
        notifications=list(merged_cfg.get("notifications") or []),
        require_verified_trust=bool(merged_cfg.get("require_verified_trust", False)),
        rolled_back_from_version=_restore.version if _restore is not None else None,
        note=note.strip(),
        created_by=actor,
    )
    session.add(ver_row)
    if _model_rollback is None:
        await session.commit()
    else:
        await session.flush()
    session.expire(watch)
    await session.refresh(ver_row)

    out = serialize_version(ver_row)
    out["watch_revision"] = expected_revision + 1
    out["warnings"] = val["warnings"]
    return out


async def rollback_watch_version(
    session: AsyncSession,
    *,
    watch_id: str,
    expected_revision: int,
    target_version: int,
    actor: str,
    reason: str = "",
    principal: Any = None,
    _model_rollback: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Roll back safely by minting a NEW immutable version from `target_version` (old history untouched)."""
    old = (
        await session.execute(
            select(MetricWatchVersion).where(
                MetricWatchVersion.watch_id == watch_id,
                MetricWatchVersion.version == target_version,
            )
        )
    ).scalar_one_or_none()
    if old is None:
        raise ValueError(f"监控任务「{watch_id}」不存在版本 v{target_version}")

    old_target = extract_monitoring_target(rule_config=old.rule_config or {})
    cfg = {
        "metric_key": old.metric_key,
        "grain": old.grain,
        "timezone": old.timezone,
        "scope": dict(old.scope or {}),
        "monitoring_target": old_target,
        "calendar_ref": old.calendar_ref,
        "calendar_tags": dict(old.calendar_tags or {}),
        "baseline": dict(old.baseline_config or {}),
        "rule": {k: v for k, v in (old.rule_config or {}).items() if k != "monitoring_target"},
        "budget": dict(old.budget_config or {}),
        "reconcile_spec": dict(old.reconcile_spec) if isinstance(old.reconcile_spec, dict) else None,
        "schedule": dict(old.schedule_config or {}),
        "schedule_id": old.schedule_id,
        "execution_principal_ref": old.execution_principal_ref,
        "notifications": list(old.notifications or []),
        "require_verified_trust": bool(old.require_verified_trust),
    }
    return await create_watch_version(
        session,
        watch_id=watch_id,
        expected_revision=expected_revision,
        config=cfg,
        actor=actor,
        note=reason.strip() or f"回退自版本 v{target_version}",
        principal=principal,
        _restore=old,
        _model_rollback=_model_rollback,
    )


_VALID_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"shadow", "archived"},
    "shadow": {"active", "paused", "archived", "shadow"},
    "active": {"paused", "shadow", "archived", "active"},
    "paused": {"shadow", "active", "archived"},
    "archived": set(),
}


async def transition_watch_state(
    session: AsyncSession,
    *,
    watch_id: str,
    expected_revision: int,
    target_state: str,
    version: int | None = None,
    reason: str = "",
    principal: Any = None,
    now: datetime | None = None,
    _defer_commit: bool = False,
    activation_receipt: str | None = None,
) -> dict[str, Any]:
    """Transition watch lifecycle state (`draft -> shadow -> active`, `paused`, `archived`) with CAS."""
    watch = await session.get(MetricWatch, watch_id)
    if watch is None:
        raise ValueError(f"找不到监控任务「{watch_id}」")

    t_state = str(target_state or "").strip().lower()
    if t_state not in WATCH_STATES:
        raise MonitoringValidationError(f"非法状态「{t_state}」", code="invalid_state")

    allowed = _VALID_TRANSITIONS.get(watch.state, set())
    if t_state not in allowed:
        raise MonitoringValidationError(
            f"监控任务当前处于「{watch.state}」，不允许直接切换至「{t_state}」（须先进入 shadow 静默观察）",
            code="illegal_state_transition",
        )

    eff_ver_num = version if version is not None else (watch.active_version or watch.latest_version)
    ver_row: MetricWatchVersion | None = None
    next_check: datetime | None = None

    activation = None
    if t_state in ("shadow", "active"):
        if not eff_ver_num:
            raise MonitoringValidationError("启用监控前必须先保存至少一个不可变配置版本", code="no_version_saved")
        ver_row = (
            await session.execute(
                select(MetricWatchVersion).where(
                    MetricWatchVersion.watch_id == watch_id,
                    MetricWatchVersion.version == eff_ver_num,
                )
            )
        ).scalar_one_or_none()
        if ver_row is None:
            raise MonitoringValidationError(f"指定的配置版本 v{eff_ver_num} 不存在", code="version_not_found")

        try:
            if t_state == "active" and (watch.state != "active" or watch.active_version != eff_ver_num):
                from app.monitoring.activation import assess_activation

                activation = await assess_activation(session, watch_id, eff_ver_num, principal, now or utcnow())
                if activation["notification_eligible"] and not activation_receipt:
                    raise MonitoringConflictError("请先核对通知渠道并确认启用。", code="activation_changed",
                                                  current_revision=watch.revision)
                if activation_receipt is not None and activation["receipt"] != activation_receipt:
                    raise MonitoringConflictError("数据或设置已变化，请重新检查后再启用。", code="activation_changed",
                                                  current_revision=watch.revision)
                if not activation["allowed"]:
                    raise MonitoringValidationError(
                        f'{activation["period"]} 未通过启用检查。{activation["message"]}',
                        code="activation_not_ready", issues=[activation])
            else:
                await bind_watch(session, ver_row, principal)
        except WatchBindingConflict as exc:
            raise MonitoringValidationError(str(exc), code=exc.code) from None
        except ValueError:
            raise MonitoringValidationError("无法核对最近已结束周期，请检查数据来源和日历后重试。",
                                            code="activation_unavailable") from None
        next_check = _compute_next_check_at(
            ver_row.schedule_config,
            ver_row.timezone,
            now=now,
            rule_config=ver_row.rule_config,
            baseline_config=ver_row.baseline_config,
            calendar_ref=ver_row.calendar_ref or "",
            calendar_tags=ver_row.calendar_tags or {},
        )
    else:
        eff_ver_num = watch.active_version
        next_check = None

    continuing = (
        watch.state in ("active", "shadow") and t_state in ("active", "shadow")
        and watch.active_version == eff_ver_num
    )
    if continuing:
        next_check = watch.next_check_at
    res = await session.execute(
        update(MetricWatch)
        .where(MetricWatch.id == watch_id, MetricWatch.revision == expected_revision)
        .values(
            state=t_state,
            active_version=eff_ver_num,
            next_check_at=next_check,
            last_error=None if t_state in ("shadow", "active") else watch.last_error,
            revision=expected_revision + 1,
            updated_at=utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        await session.rollback()
        fresh = await session.get(MetricWatch, watch_id)
        raise MonitoringConflictError(
            "监控任务修订号已变化，状态切换失败",
            code="revision_conflict",
            current_revision=fresh.revision if fresh else None,
        )
    if not continuing:
        # Pausing or switching version terminates this schedule and invalidates
        # stale workers. The immutable per-object coverage ledger is retained.
        await session.execute(delete(MetricScheduleProgress).where(MetricScheduleProgress.watch_id == watch_id))
    elif watch.state == t_state:
        # Reconfirming the same state and version explicitly retries a stopped
        # schedule. Leave its original due time and any live worker untouched.
        from app.monitoring.schedule_coverage import MAX_FAILURES

        await session.execute(update(MetricScheduleProgress).where(
            MetricScheduleProgress.watch_id == watch_id,
            MetricScheduleProgress.version == eff_ver_num,
            MetricScheduleProgress.attempts >= MAX_FAILURES,
            MetricScheduleProgress.token == "",
        ).values(attempts=0, lease_until=None, error=""))
    if activation:
        from app.auth import audit

        await audit.record(session, "watch.activate", "metric_watch", watch_id, data=activation,
                           actor=getattr(principal, "username", None),
                           verified=getattr(principal, "verified", None))
    if _defer_commit:
        await session.flush()
    else:
        await session.commit()
    session.expire(watch)
    detail = await get_watch_detail(session, watch_id)
    assert detail is not None
    if activation:
        detail["activation"] = activation
    detail["transition_reason"] = reason
    return detail


async def list_watch_versions(session: AsyncSession, watch_id: str) -> list[dict[str, Any]]:
    rows = list(
        (
            await session.execute(
                select(MetricWatchVersion)
                .where(MetricWatchVersion.watch_id == watch_id)
                .order_by(desc(MetricWatchVersion.version))
            )
        ).scalars().all()
    )
    return [serialize_version(r) for r in rows]


def serialize_observation(obs: MetricObservation) -> dict[str, Any]:
    return {
        "id": obs.id,
        "watch_id": obs.watch_id,
        "version": obs.version,
        "scope_hash": obs.scope_hash,
        "scope": dict(obs.scope_payload or {}),
        "period_start": obs.period_start,
        "period_end": obs.period_end,
        "base_period": obs.base_period,
        "input_digest": obs.input_digest,
        "content_digest": content_digest(obs),
        "data_version_ref": obs.data_version_ref,
        "run_id": obs.run_id,
        "diagnosis_run_id": obs.diagnosis_run_id,
        "trigger_kind": obs.trigger_kind,
        "trigger_ref": obs.trigger_ref,
        "metric_value": obs.metric_value,
        "base_value": obs.base_value,
        "expected_value": obs.expected_value,
        "actual_base_value": obs.actual_base_value,
        "delta_vs_expected": obs.delta_vs_expected,
        "delta_vs_actual_base": obs.delta_vs_actual_base,
        "pct_change_vs_expected": obs.pct_change_vs_expected,
        "unit": obs.unit,
        "quality_status": obs.quality_status,
        "trust_level": obs.trust_level,
        "gate_status": obs.gate_status,
        "breached": bool(obs.breached),
        "consecutive_breach_count": obs.consecutive_breach_count,
        "consecutive_recover_count": obs.consecutive_recover_count,
        "diagnosis_status": obs.diagnosis_status,
        "attempts": obs.attempts,
        "supersedes_id": obs.supersedes_id,
        "is_superseded": bool(obs.is_superseded),
        "superseded_reason": obs.superseded_reason,
        "is_replay": bool(obs.is_replay),
        "rule_eval": dict(obs.rule_eval or {}),
        "quality_summary": dict(obs.quality_summary or {}),
        "last_error": obs.last_error,
        "observed_at": obs.observed_at.isoformat() if obs.observed_at else None,
    }


async def list_watch_observations(
    session: AsyncSession,
    *,
    watch_id: str,
    include_superseded: bool = False,
    include_replays: bool = False,
    gate_status: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    stmt = select(MetricObservation).where(MetricObservation.watch_id == watch_id)
    if not include_superseded:
        stmt = stmt.where(MetricObservation.is_superseded.is_(False))
    if not include_replays:
        stmt = stmt.where(MetricObservation.is_replay.is_(False))
    if gate_status:
        stmt = stmt.where(MetricObservation.gate_status == gate_status)
    if cursor:
        stmt = stmt.where(MetricObservation.period_end < cursor)
    stmt = stmt.order_by(desc(MetricObservation.period_end), desc(MetricObservation.observed_at)).limit(max(1, min(limit, 200)) + 1)
    rows = list((await session.execute(stmt)).scalars().all())
    has_more = len(rows) > limit
    items = rows[:limit]
    return {
        "items": [serialize_observation(o) for o in items],
        "next_cursor": items[-1].period_end if has_more and items else None,
        "has_more": has_more,
    }


async def get_watch_health(session: AsyncSession, watch_id: str) -> dict[str, Any]:
    """Compute operational health summary for a watch (drift, quality pass rate, pending/failed jobs, active incidents)."""
    results = await get_watches_health(session, [watch_id])
    if watch_id not in results:
        raise ValueError(f"找不到监控任务「{watch_id}」")
    return results[watch_id]


async def get_watches_health(session: AsyncSession, watch_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Read only the selected page, using active versions even when a newer draft exists."""
    from app.monitoring.schedule_coverage import schedule_health_many

    if not watch_ids:
        return {}
    watches = list(await session.scalars(select(MetricWatch).where(MetricWatch.id.in_(watch_ids))))
    selected = [(w.id, w.active_version or w.latest_version) for w in watches]
    obs = MetricObservation
    dimensions = (obs.watch_id, obs.gate_status, obs.diagnosis_status, obs.trust_level)
    by_watch: dict[str, list] = {}
    for wid, *counts in await session.execute(select(*dimensions, func.count()).where(
        tuple_(obs.watch_id, obs.version).in_(selected),
        obs.is_replay.is_(False), obs.is_superseded.is_(False),
    ).group_by(*dimensions)):
        by_watch.setdefault(wid, []).append(counts)
    incident = MetricIncident
    incidents = {row[0]: row[1:] for row in await session.execute(
        select(incident.watch_id, *(func.count(case((condition(), 1))) for condition in (
            active_condition, review_condition, followup_condition,
        ))).where(tuple_(incident.watch_id, incident.watch_version).in_(selected)).group_by(incident.watch_id)
    )}
    version = MetricWatchVersion
    versions = {v.watch_id: v for v in await session.scalars(select(version).where(
        tuple_(version.watch_id, version.version).in_([(wid, n) for wid, n in selected if n])))}
    drifted = await _drifted_watches(session, versions)
    coverage = await schedule_health_many(session, watches, versions)
    return {
        w.id: _health_summary(w, by_watch.get(w.id, []), incidents.get(w.id, (0, 0, 0)),
                              w.id in drifted, coverage[w.id])
        for w in watches
    }


async def _drifted_watches(session: AsyncSession, versions: dict[str, MetricWatchVersion]) -> set[str]:
    if not versions:
        return set()
    # The version stores the canonical metric key. A missing metric cannot be
    # substituted with a similarly named one. Reuse each timezone-specific snapshot.
    keys = {v.metric_key for v in versions.values()}
    metrics = {m.key: m for m in await session.scalars(select(SemanticMetric).where(SemanticMetric.key.in_(keys)))}
    entities = await list_entities(session)
    hashes: dict[tuple[str, str], Any] = {}
    drifted = set()
    for wid, ver in versions.items():
        key = (ver.metric_key, ver.timezone)
        if key not in hashes:
            try:
                snapshot = snapshot_metric_definition(metrics[ver.metric_key], entities=entities, timezone_name=ver.timezone)
                hashes[key] = snapshot, calculation_dependencies(metrics[ver.metric_key], entities)
            except Exception:  # A missing or no longer interpretable definition only affects this metric.
                hashes[key] = None
        if hashes[key] is None or not matches_definition(metrics[ver.metric_key], hashes[key][0], ver, hashes[key][1]):
            drifted.add(wid)
    return drifted


def _health_summary(watch: MetricWatch, counts: list, incidents: tuple, definition_drifted: bool,
                    coverage: dict[str, Any]) -> dict[str, Any]:
    total = 0
    by_gate: dict[str, int] = {}
    by_diag: dict[str, int] = {}
    by_trust: dict[str, int] = {}
    for gate, diagnosis, trust, count in counts:
        total += count
        by_gate[gate] = by_gate.get(gate, 0) + count
        by_diag[diagnosis] = by_diag.get(diagnosis, 0) + count
        by_trust[trust] = by_trust.get(trust, 0) + count

    active_inc_cnt, review_cnt, followup_cnt = incidents
    quality_blocked_cnt = (
        by_gate.get("data_quality_blocked", 0)
        + by_gate.get("missing_data", 0)
        + by_gate.get("delayed_data", 0)
        + by_gate.get("source_unavailable", 0)
        + by_gate.get("permission_revoked", 0)
    )
    healthy = (
        not definition_drifted
        and not watch.last_error
        and by_diag.get("failed", 0) == 0
        and quality_blocked_cnt == 0
        and coverage["state"] not in ("pending", "checking", "incomplete", "failed")
    )

    return {
        "watch_id": watch.id,
        "name": watch.name,
        "state": watch.state,
        "active_version": watch.active_version,
        "watermark_period": watch.watermark_period,
        "next_check_at": watch.next_check_at.isoformat() if watch.next_check_at else None,
        "last_checked_at": watch.last_checked_at.isoformat() if watch.last_checked_at else None,
        "healthy": healthy,
        "schedule_coverage": coverage,
        "definition_drifted": definition_drifted,
        "last_error": watch.last_error,
        "total_observations": total,
        "quality_blocked_count": quality_blocked_cnt,
        "by_gate_status": by_gate,
        "by_diagnosis_status": by_diag,
        "by_trust_level": by_trust,
        "open_incident_count": active_inc_cnt,
        "pending_review_count": review_cnt,
        "followup_count": followup_cnt,
    }


async def build_watch_draft_from_check_run(
    session: AsyncSession,
    *,
    report: Mapping[str, Any],
    run_id: str,
    principal: Any = None,
    redact_technical: bool = False,
) -> dict[str, Any]:
    """Derive a complete editable MetricWatch draft & affected-object preview from a sealed check report."""
    from datetime import date as _date

    metric_key = str(report.get("metric_key") or "").strip()
    metric_name = str(report.get("metric_name") or metric_key)
    unit = str(report.get("unit") or "")
    scope = dict(report.get("scope") or {}) if isinstance(report.get("scope"), Mapping) else {}
    scope_label = str(report.get("scope_label") or ("全量口径" if not scope else " · ".join(f"{k}={v}" for k, v in scope.items())))
    grain = str(report.get("time_grain") or "day")
    vctx = dict(report.get("verification_context") or {}) if isinstance(report.get("verification_context"), Mapping) else {}
    tz_name = str(vctx.get("timezone") or report.get("timezone") or "Asia/Shanghai")

    # Infer comparison baseline from check's base_period & target_period
    bp = str(report.get("base_period") or "")[:10]
    tp = str(report.get("target_period") or "")[:10]
    baseline_cfg: dict[str, Any] = {"kind": "same_weekday_prev_week"}
    try:
        if bp and tp:
            gap = (_date.fromisoformat(tp) - _date.fromisoformat(bp)).days
            if gap == 1:
                baseline_cfg = {"kind": "period_over_period", "lag_periods": 1}
            elif gap in (7, 14, 21, 28):
                baseline_cfg = {"kind": "same_weekday_prev_week"}
            elif gap >= 350:
                baseline_cfg = {"kind": "yoy_same_period"}
    except ValueError:
        pass

    if grain in ("week", "month"):
        lag = max(1, period_lag(bp, tp, grain)) if bp and tp else 1
        baseline_cfg = {"kind": "previous_period", "lag_periods": lag}
    delta_v = report.get("delta")
    direction = "up" if (isinstance(delta_v, (int, float)) and float(delta_v) > 0) else "down"
    change_unit = "pp" if "%" in unit else "abs"
    default_thresh = 3.0 if change_unit == "pp" else max(1.0, round(abs(float(delta_v or 3.0)) * 0.5, 2))

    # Extract event_window_lag_periods from sealed L3 evidence window or published entity binding
    ev_lag: int | None = None
    l3_wins = ((((report.get("attribution_tree") or {}).get("stages") or {}).get("l3_topology_events") or {}).get("event_windows_checked") or [])
    if isinstance(l3_wins, list) and l3_wins and isinstance(l3_wins[0], Mapping) and l3_wins[0].get("lag_periods") is not None:
        try:
            ev_lag = max(0, int(l3_wins[0]["lag_periods"]))
        except (TypeError, ValueError):
            ev_lag = None
    if ev_lag is None and metric_key:
        try:
            m_obj = await get_metric(session, metric_key)
            ents = await list_entities(session)
            f_pol, _ = _snapshot_frozen_event_policy_bundle(m_obj, ents)
            for ch in f_pol.values():
                if isinstance(ch, Mapping) and ch.get("event_window_lag_periods") is not None:
                    ev_lag = max(0, int(ch["event_window_lag_periods"]))
                    break
        except Exception:  # noqa: BLE001
            pass

    rule_cfg: dict[str, Any] = {
        "direction": direction,
        "change_unit": change_unit,
        "consecutive": 2,
        "recover_periods": 2,
    }
    if change_unit == "pp":
        rule_cfg["drop_pp" if direction == "down" else "rise_pp"] = default_thresh
        rule_cfg["recover_pp"] = 1.0
    else:
        rule_cfg["threshold_delta"] = default_thresh
        rule_cfg["recover_abs"] = max(0.5, round(default_thresh * 0.35, 2))
    if ev_lag is not None:
        rule_cfg["event_window_lag_periods"] = ev_lag

    monitoring_target: dict[str, Any] = {
        "mode": "overall",
        "split_by": [],
        "include_parent_dims": True,
        "new_object_policy": "auto_include_authorized",
    }
    if not scope and metric_key:
        try:
            m_obj = await get_metric(session, metric_key)
            ent_dim = next(
                (str(d.get("key")) for d in (m_obj.dimensions or []) if isinstance(d, Mapping) and d.get("entity_key")),
                None,
            )
            if ent_dim:
                monitoring_target = {
                    "mode": "per_object",
                    "split_by": [ent_dim],
                    "include_parent_dims": True,
                    "new_object_policy": "auto_include_authorized",
                }
        except Exception:  # noqa: BLE001
            pass

    draft_cfg: dict[str, Any] = {
        "metric_key": metric_key,
        "grain": grain,
        "timezone": tz_name,
        "scope": scope,
        "explicit_all_scope": bool(not scope),
        "monitoring_target": monitoring_target,
        "calendar_tags": dict(vctx.get("calendar_tags") or {}),
        "baseline": baseline_cfg,
        "rule": rule_cfg,
        "budget": {
            "max_queries": 12,
            "max_depth": 2,
            "max_hops": 1,
            "max_seconds": 60,
            "max_llm_calls": 3,
            "investigation_mode": "ai_assisted",
        },
        "schedule": {"cron": settled_cron(grain), "on_data_update": True},
        "notifications": [],
        "require_verified_trust": bool(vctx.get("require_verified_trust", False)),
    }
    draft_cfg = from_check(report, draft_cfg)
    val = await validate_watch_config(session, config=draft_cfg, principal=principal, resolved=draft_cfg)
    if redact_technical:
        draft_cfg.pop("reconcile_spec", None)
    next_preview = _compute_next_check_at(
        draft_cfg["schedule"], tz_name, rule_config=draft_cfg["rule"], baseline_config=draft_cfg["baseline"],
        calendar_ref=draft_cfg.get("calendar_ref") or "", calendar_tags=draft_cfg["calendar_tags"],
    )
    return {
        "from_check_run_id": run_id,
        "name": f"{metric_name}（{scope_label}）持续跟踪"[:180],
        "description": f"基于检查单 {run_id[:10]}（{bp} → {tp}）生成的持续跟踪配置草稿；默认不自动启用且关闭外部通知。",
        "metric_key": metric_key,
        "metric_name": metric_name,
        "unit": unit,
        "source_check": {
            "run_id": run_id,
            "base_period": bp,
            "target_period": tp,
            "base_value": report.get("base_value"),
            "target_value": report.get("target_value"),
            "delta": delta_v,
            "scope_label": scope_label,
            "trust_level": report.get("trust_level"),
        },
        "draft_config": draft_cfg,
        "target_preview": val.get("target_preview"),
        "validation": {
            "valid": val.get("valid"),
            "issues": val.get("issues"),
            "warnings": val.get("warnings"),
            "has_reconcile_spec": val.get("has_reconcile_spec"),
            "calendar_ref": val.get("calendar_ref"),
            "budget_preview": val.get("budget_preview"),
        },
        "next_check_at_preview": next_preview.isoformat() if next_preview else None,
        "auto_activated": False,
        "notifications_enabled": False,
    }
