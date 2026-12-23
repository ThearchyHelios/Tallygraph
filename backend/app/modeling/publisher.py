"""Role-Gated Atomic Publish, Old-Watch Coexistence & Rollback (`publisher.py`).

Guarantees:
- Role enforcement (`user` cannot publish/rollback/edit physical mappings -> 403; `builder`/`admin` required for publish/rollback).
- Pre-publish validation: unresolved blocking questions on selected candidates, failed verification on critical metrics,
  CAS `expected_revision` (409 on concurrent edits), and idempotency via `UniqueConstraint(workspace_id, request_id)`.
- Atomic transaction with full `previous_live_state` snapshot: failure mid-publish rolls back completely with ZERO
  half-applied or duplicate live configs!
- Old-watch protection: existing active/shadow watches keep running against their frozen approved definitions;
  switching watches requires explicit selection (`selected_watch_ids`) and mints a NEW immutable `MetricWatchVersion`
  while leaving unselected watches untouched and historical evidence intact!
- Rollback creates a new verified rollback snapshot restoring `previous_live_state` with full audit trail.
- Creating a watch from a modeling candidate strictly creates a `draft` watch (NEVER auto-activates or notifies!).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import math
import re
from typing import Any

from sqlalchemy import desc, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.entities import create_entity, get_entity, list_entities, update_entity
from app.data.metric_governance import metric_consumers
from app.data.semantic_metrics import MetricNotFound, create_metric, get_metric, update_published_metric
from app.semantics.windows import settled_cron
from app.db.base import new_id, utcnow
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_ontology import CanonicalEntity
from app.db.models_modeling import (
    ModelingCandidate,
    ModelingPublishSnapshot,
    ModelingQuestion,
    ModelingSourceDoc,
    ModelingWorkspace,
)
from app.modeling.verifier import (
    compute_candidate_verification_hash,
    compute_workspace_source_binding_digest,
)
from app.monitoring.quality import snapshot_metric_definition
from app.db.models_monitoring import MetricIncident, MetricWatch, MetricWatchVersion
from app.monitoring.store import (
    MonitoringConflictError,
    MonitoringValidationError,
    create_watch,
    create_watch_version,
    rollback_watch_version,
)


def resolve_modeling_role(principal: Any) -> str:
    """Map AgentLab Principal into modeling capabilities (`business_user` | `domain_owner` | `builder`)."""
    if principal is None:
        return "builder"
    mode = getattr(principal, "mode", "off")
    if mode == "off":
        return "builder"
    if hasattr(principal, "at_least") and principal.at_least("builder"):
        return "builder"
    groups = {str(g).lower() for g in (getattr(principal, "groups", ()) or ())}
    if "domain_owner" in groups or "caliber_owner" in groups:
        return "domain_owner"
    return "business_user"


def ensure_can_publish_modeling(principal: Any) -> str:
    """Enforce server-side publish/rollback permission (`builder` or `admin` required when auth is enabled)."""
    role = resolve_modeling_role(principal)
    if role != "builder":
        raise PermissionError("发布业务模型、修改物理映射或执行回退需要授权搭建者（builder）或管理员权限；业务人员可提供资料、确认事实与核对试算结果")
    return role


def _normalize_object_key_slug(raw: str, *, fallback_prefix: str = "obj") -> str:
    clean = re.sub(r"[^a-z0-9_]+", "_", str(raw or "").strip().lower()).strip("_") or fallback_prefix
    if not clean[0].isalpha():
        clean = f"{fallback_prefix}_{clean}"
    return clean


async def _allocate_workspace_scoped_key(
    session: AsyncSession,
    *,
    base_key: str,
    workspace_id: str,
    model_cls: type[Any],
    reserved: set[str],
) -> str:
    """Allocate a deterministic <=64-char live key isolated to `workspace_id`."""
    ws_tag = re.sub(r"[^a-z0-9]+", "", str(workspace_id or "").lower())[:8] or "ws"
    clean_base = _normalize_object_key_slug(base_key, fallback_prefix="m" if model_cls is SemanticMetric else "ent")
    # Strip any existing _w<8hex> suffix from base before re-scoping
    clean_base = re.sub(r"_w[a-z0-9]{6,10}(?:_\d+)?$", "", clean_base)
    stem = f"{clean_base[:50]}_w{ws_tag}"
    for idx in range(1, 50):
        cand_k = stem if idx == 1 else f"{stem[:58]}_{idx}"
        if cand_k in reserved:
            continue
        existing = (
            await session.execute(select(model_cls).where(model_cls.key == cand_k))
        ).scalar_one_or_none()
        if existing is None or getattr(existing, "owner_workspace_id", None) == workspace_id:
            reserved.add(cand_k)
            return cand_k
    fallback = f"{stem[:54]}_{new_id()[:6]}"
    reserved.add(fallback)
    return fallback


async def _resolve_publish_targets(
    session: AsyncSession,
    *,
    ws: ModelingWorkspace,
    chosen: Sequence[ModelingCandidate],
    ownership_mode: str = "isolate_workspace",
    explicit_shared_target_keys: Sequence[str] = (),
    isolate_legacy_conflicts: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Resolve live target keys and ownership rules for every chosen entity & metric candidate.

    Default policy (`isolate_workspace`):
    - Free key -> create owned by `ws.id`.
    - Key owned by `ws.id` -> update in place (or versioned coexist when active watch requires).
    - Key owned by ANOTHER workspace -> isolate automatically into `<base>_w<ws8>` (unless caller
      explicitly opted into `share_or_upgrade` or listed the key in `explicit_shared_target_keys`).
    - Key with ambiguous/legacy ownership (`owner_workspace_id is None`):
      * If candidate originated from that exact same-source live row (`origin_live_id == existing.id`),
        treat as deliberate same-source calibration with explicit warning.
      * Otherwise SAFELY REFUSE with `ambiguous_target_ownership` and clear remediation options
        (isolate via `isolate_legacy_conflicts=True` or explicitly share/upgrade).
    """
    shared_set = {str(k).strip().lower() for k in explicit_shared_target_keys if str(k).strip()}
    ws_sids = {str(s).strip() for s in (ws.source_ids or []) if str(s).strip()}
    entity_plan: dict[str, dict[str, Any]] = {}
    metric_plan: dict[str, dict[str, Any]] = {}
    blockers: list[dict[str, Any]] = []
    warnings: list[str] = []
    reserved_ekeys: set[str] = set()
    reserved_mkeys: set[str] = set()

    def _is_explicit_shared(bkey: str, ckey: str) -> bool:
        return ownership_mode == "share_or_upgrade" or bkey.lower() in shared_set or ckey.lower() in shared_set

    # Resolve entities first
    for c in [x for x in chosen if x.kind == "entity" and not x.candidate_key.startswith("new_obj:")]:
        tech = dict((c.payload or {}).get("technical") or {})
        base_k = str(c.target_ref or tech.get("key") or c.candidate_key).strip()
        existing = (
            await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == base_k))
        ).scalar_one_or_none()
        origin_id = str(tech.get("origin_live_id") or "").strip()
        if existing is None:
            reserved_ekeys.add(base_k)
            entity_plan[c.candidate_key] = {
                "candidate_key": c.candidate_key,
                "base_key": base_k,
                "eff_key": base_k,
                "action": "create",
                "existing": None,
            }
        elif getattr(existing, "owner_workspace_id", None) == ws.id:
            reserved_ekeys.add(base_k)
            entity_plan[c.candidate_key] = {
                "candidate_key": c.candidate_key,
                "base_key": base_k,
                "eff_key": base_k,
                "action": "update_own",
                "existing": existing,
            }
        elif getattr(existing, "owner_workspace_id", None) is not None:
            other_ws = str(existing.owner_workspace_id)
            if _is_explicit_shared(base_k, c.candidate_key):
                reserved_ekeys.add(base_k)
                warnings.append(
                    f"显式共享更新：业务实体「{base_k}」原归属工作区 {other_ws}，本次发布将按显式授权更新该共享实体。"
                )
                entity_plan[c.candidate_key] = {
                    "candidate_key": c.candidate_key,
                    "base_key": base_k,
                    "eff_key": base_k,
                    "action": "update_shared",
                    "existing": existing,
                    "previous_owner_workspace_id": other_ws,
                }
            else:
                eff_k = await _allocate_workspace_scoped_key(
                    session, base_key=base_k, workspace_id=ws.id, model_cls=CanonicalEntity, reserved=reserved_ekeys
                )
                warnings.append(
                    f"已自动隔离实体「{c.label}」至独立标识「{eff_k}」，避免覆盖工作区 {other_ws} 的同名实体「{base_k}」。"
                )
                entity_plan[c.candidate_key] = {
                    "candidate_key": c.candidate_key,
                    "base_key": base_k,
                    "eff_key": eff_k,
                    "action": "create_isolated",
                    "existing": None,
                    "collided_owner_workspace_id": other_ws,
                }
        else:
            # Ambiguous / legacy unowned entity (`owner_workspace_id is None`)
            same_source_adopted = bool(origin_id and origin_id == existing.id) or any(
                isinstance(b, Mapping) and str(b.get("source_id") or "").strip() in ws_sids
                for b in (existing.bindings or [])
            )
            if same_source_adopted or _is_explicit_shared(base_k, c.candidate_key):
                reserved_ekeys.add(base_k)
                warnings.append(
                    f"业务实体「{base_k}」为存量未登记归属对象，本次将按同源校准/显式授权更新并保留原有引用。"
                )
                entity_plan[c.candidate_key] = {
                    "candidate_key": c.candidate_key,
                    "base_key": base_k,
                    "eff_key": base_k,
                    "action": "update_shared",
                    "existing": existing,
                    "legacy_unowned": True,
                }
            elif isolate_legacy_conflicts:
                eff_k = await _allocate_workspace_scoped_key(
                    session, base_key=base_k, workspace_id=ws.id, model_cls=CanonicalEntity, reserved=reserved_ekeys
                )
                warnings.append(
                    f"存量实体「{base_k}」归属不明，已按独立隔离策略为当前工作区新建「{eff_k}」并保留原存量实体。"
                )
                entity_plan[c.candidate_key] = {
                    "candidate_key": c.candidate_key,
                    "base_key": base_k,
                    "eff_key": eff_k,
                    "action": "create_isolated",
                    "existing": None,
                }
            else:
                blockers.append({
                    "code": "ambiguous_target_ownership",
                    "candidate_key": c.candidate_key,
                    "target_key": base_k,
                    "target_kind": "entity",
                    "message": (
                        f"线上已存在归属不明的存量业务实体「{base_k}」（owner_workspace_id 为空且来源不同），已安全拒绝覆盖以保护既有引用与历史查询。"
                        "处理办法：设置 isolate_legacy_conflicts=true 为当前空间分配独立实体键，或确认归属后显式选择共享/升级。"
                    ),
                })

    # Resolve metrics (primary + factor children)
    for c in [x for x in chosen if x.kind == "metric"]:
        tech = dict((c.payload or {}).get("technical") or {})
        base_k = str(c.target_ref or tech.get("key") or c.candidate_key).strip()
        existing = (
            await session.execute(select(SemanticMetric).where(SemanticMetric.key == base_k))
        ).scalar_one_or_none()
        origin_id = str(tech.get("origin_live_id") or "").strip()
        if existing is None:
            reserved_mkeys.add(base_k)
            metric_plan[c.candidate_key] = {
                "candidate_key": c.candidate_key,
                "base_key": base_k,
                "eff_key": base_k,
                "action": "create",
                "existing": None,
            }
        elif getattr(existing, "owner_workspace_id", None) == ws.id:
            reserved_mkeys.add(base_k)
            metric_plan[c.candidate_key] = {
                "candidate_key": c.candidate_key,
                "base_key": base_k,
                "eff_key": base_k,
                "action": "update_own",
                "existing": existing,
            }
        elif getattr(existing, "owner_workspace_id", None) is not None:
            other_ws = str(existing.owner_workspace_id)
            if _is_explicit_shared(base_k, c.candidate_key):
                reserved_mkeys.add(base_k)
                warnings.append(
                    f"显式共享更新：指标「{base_k}」原归属工作区 {other_ws}（数据源 {existing.source_id}），本次发布将按显式授权更新该共享指标。"
                )
                metric_plan[c.candidate_key] = {
                    "candidate_key": c.candidate_key,
                    "base_key": base_k,
                    "eff_key": base_k,
                    "action": "update_shared",
                    "existing": existing,
                    "previous_owner_workspace_id": other_ws,
                }
            else:
                eff_k = await _allocate_workspace_scoped_key(
                    session, base_key=base_k, workspace_id=ws.id, model_cls=SemanticMetric, reserved=reserved_mkeys
                )
                warnings.append(
                    f"已自动隔离指标「{c.label}」至独立标识「{eff_k}」，避免覆盖工作区 {other_ws} 的同名指标「{base_k}」。"
                )
                metric_plan[c.candidate_key] = {
                    "candidate_key": c.candidate_key,
                    "base_key": base_k,
                    "eff_key": eff_k,
                    "action": "create_isolated",
                    "existing": None,
                    "collided_owner_workspace_id": other_ws,
                }
        else:
            # Ambiguous / legacy unowned metric (`owner_workspace_id is None`)
            same_source_adopted = bool(origin_id and origin_id == existing.id and str(existing.source_id or "") in ws_sids)
            if same_source_adopted or _is_explicit_shared(base_k, c.candidate_key):
                reserved_mkeys.add(base_k)
                warnings.append(
                    f"指标「{base_k}」为存量未登记归属对象，本次将按同源校准/显式授权更新并保留既有监控与历史证据。"
                )
                metric_plan[c.candidate_key] = {
                    "candidate_key": c.candidate_key,
                    "base_key": base_k,
                    "eff_key": base_k,
                    "action": "update_shared",
                    "existing": existing,
                    "legacy_unowned": True,
                }
            elif isolate_legacy_conflicts:
                eff_k = await _allocate_workspace_scoped_key(
                    session, base_key=base_k, workspace_id=ws.id, model_cls=SemanticMetric, reserved=reserved_mkeys
                )
                warnings.append(
                    f"存量指标「{base_k}」归属不明，已按独立隔离策略为当前工作区新建「{eff_k}」并保留原存量指标与历史查询。"
                )
                metric_plan[c.candidate_key] = {
                    "candidate_key": c.candidate_key,
                    "base_key": base_k,
                    "eff_key": eff_k,
                    "action": "create_isolated",
                    "existing": None,
                }
            else:
                blockers.append({
                    "code": "ambiguous_target_ownership",
                    "candidate_key": c.candidate_key,
                    "target_key": base_k,
                    "target_kind": "metric",
                    "message": (
                        f"线上已存在归属不明的存量指标「{base_k}」（owner_workspace_id 为空且来源不同），已安全拒绝覆盖以保护既有引用与历史查询。"
                        "处理办法：设置 isolate_legacy_conflicts=true 为当前空间分配独立指标键，或确认归属后显式选择共享/升级。"
                    ),
                })

    return entity_plan, metric_plan, blockers, warnings


async def preview_publish_impact(
    session: AsyncSession,
    *,
    workspace_id: str,
    selected_candidate_keys: Sequence[str] | None = None,
    ownership_mode: str = "isolate_workspace",
    explicit_shared_target_keys: Sequence[str] = (),
    isolate_legacy_conflicts: bool = False,
) -> dict[str, Any]:
    """Compute exact impact preview before publishing (affected metrics, entities, watches, ownership & source gates)."""
    from app.modeling.analyzer import normalize_business_settings

    ws = await session.get(ModelingWorkspace, workspace_id)
    if ws is None:
        raise ValueError(f"找不到建模工作区「{workspace_id}」")

    cands = list(
        (
            await session.execute(
                select(ModelingCandidate).where(ModelingCandidate.workspace_id == workspace_id)
            )
        ).scalars().all()
    )
    open_qs = list(
        (
            await session.execute(
                select(ModelingQuestion).where(
                    ModelingQuestion.workspace_id == workspace_id,
                    ModelingQuestion.status.in_(("open", "delegated")),
                )
            )
        ).scalars().all()
    )

    ws_docs = list(
        (
            await session.execute(
                select(ModelingSourceDoc).where(ModelingSourceDoc.workspace_id == workspace_id)
            )
        ).scalars().all()
    )

    sel_set = set(selected_candidate_keys) if selected_candidate_keys else {
        c.candidate_key for c in cands if c.status not in ("rejected", "deferred")
    }
    chosen = [c for c in cands if c.candidate_key in sel_set]

    blockers: list[dict[str, Any]] = []
    warnings: list[str] = []
    metric_keys_touched: set[str] = set()
    chosen_verified_metric_keys: set[str] = set()
    chosen_entity_keys: set[str] = set()

    # Unified workspace datasource binding gate (empty source can NEVER publish!)
    src_binding = await compute_workspace_source_binding_digest(session, ws)
    linked_source_ids = list(src_binding["source_ids"])
    linked_source_set = set(linked_source_ids)
    if not linked_source_ids:
        blockers.append({
            "code": "no_datasource_linked",
            "candidate_key": "__workspace__",
            "message": "当前工作区未关联任何业务数据源，禁止发布或沿用历史对账结果；请先关联可用数据源并重新试算对账。",
        })

    # Validate workspace business_settings (reject invalid timezone/calendar even if mutated outside PATCH)
    effective_bs: dict[str, Any] = {}
    try:
        effective_bs = normalize_business_settings((ws.last_analysis_summary or {}).get("business_settings"))
    except MonitoringValidationError as exc:
        blockers.append({
            "code": exc.code or "invalid_business_settings",
            "candidate_key": "__workspace__",
            "message": str(exc),
        })

    # Resolve target keys & ownership plan (shared with publish so preview == publish!)
    entity_plan, metric_plan, owner_blockers, owner_warnings = await _resolve_publish_targets(
        session,
        ws=ws,
        chosen=chosen,
        ownership_mode=ownership_mode,
        explicit_shared_target_keys=explicit_shared_target_keys,
        isolate_legacy_conflicts=isolate_legacy_conflicts,
    )
    blockers.extend(owner_blockers)
    warnings.extend(owner_warnings)

    # Load live enabled metrics & live entities for dependency-closure validation
    # In `isolate_workspace` mode, NEVER satisfy a factor dependency using another workspace's private metric!
    live_metric_rows = (
        await session.execute(
            select(SemanticMetric.key, SemanticMetric.owner_workspace_id).where(SemanticMetric.status == "enabled")
        )
    ).all()
    live_enabled_metrics = {
        str(r[0])
        for r in live_metric_rows
        if r
        and r[0]
        and (
            ownership_mode != "isolate_workspace"
            or r[1] in (None, "", workspace_id)
        )
    }
    live_entity_keys = {
        str(r[0])
        for r in (await session.execute(select(CanonicalEntity.key))).all()
        if r and r[0]
    }

    factor_child_keys_ws = {
        str(fk)
        for fc_c in cands
        if fc_c.kind == "factor_link"
        for fk in ((fc_c.payload or {}).get("factor_metric_keys") or [])
        if str(fk).strip()
    }
    primary_metrics_ready: list[str] = []

    for c in chosen:
        # Check open questions blocking this candidate
        for q in open_qs:
            if c.candidate_key in (q.blocks_candidate_keys or []):
                blockers.append({
                    "code": "unresolved_question",
                    "candidate_key": c.candidate_key,
                    "question_id": q.id,
                    "message": f"候选「{c.label}」受未解决的待确认问题「{q.title}」阻断",
                })
        if (c.payload or {}).get("requires_reanalysis"):
            blockers.append({"code": "requires_reanalysis", "candidate_key": c.candidate_key,
                             "message": "行业包或字段映射已修改，请重新分析并核验。"})
        # ANY unmapped confirmed business rule is a HARD publish blocker!
        c_unmapped = [str(x).strip() for x in ((c.payload or {}).get("unmapped_rules") or []) if str(x).strip()]
        if c_unmapped:
            blockers.append({
                "code": "unmapped_business_rule",
                "candidate_key": c.candidate_key,
                "unmapped_rules": c_unmapped,
                "message": f"候选「{c.label}」存在尚未映射到底层物理表的已确认业务规则（{'；'.join(c_unmapped[:2])}），请先完成底层映射或调整规则后再发布",
            })
        if c.kind == "entity":
            etech = dict((c.payload or {}).get("technical") or {})
            ek = str(
                (entity_plan.get(c.candidate_key) or {}).get("eff_key")
                or c.target_ref
                or etech.get("key")
                or (c.payload or {}).get("parent_entity_key")
                or c.candidate_key
            )
            chosen_entity_keys.add(ek)
            chosen_entity_keys.add(str(c.target_ref or etech.get("key") or c.candidate_key))
            chosen_entity_keys.add(c.candidate_key)
        if c.kind == "metric":
            cur_hash = compute_candidate_verification_hash(
                c, ws_docs, workspace=ws, source_binding=src_binding
            )
            rep_hash = str((c.verification_report or {}).get("input_hash") or "")
            is_factor_child_metric = c.candidate_key in factor_child_keys_ws
            has_verified_subscope = bool(
                (c.applicable_scope or {}).get("verified_scopes")
                or (c.applicable_scope or {}).get("rollup_verified")
            )
            metric_ok = True
            if c.verification_status == "failed":
                metric_ok = False
                blockers.append({
                    "code": "verification_failed",
                    "candidate_key": c.candidate_key,
                    "message": f"关键指标「{c.label}」并排试算对账失败（存在超差、冲突、缺失或未映射规则），禁止发布为正式告警口径",
                })
            elif c.verification_status == "verified_restricted" and is_factor_child_metric and has_verified_subscope:
                if not rep_hash or rep_hash != cur_hash:
                    metric_ok = False
                    blockers.append({
                        "code": "verification_stale",
                        "candidate_key": c.candidate_key,
                        "message": f"构成因子指标「{c.label}」的定义、数据源绑定或参考资料在最近一次对账后已发生变化，请重新执行试算核验后再发布",
                    })
            elif c.verification_status != "verified" or c.blocks_formal_alert:
                metric_ok = False
                blockers.append({
                    "code": "verification_unverified",
                    "candidate_key": c.candidate_key,
                    "message": f"关键指标「{c.label}」尚未通过当前数据源的独立参考答案或分子分母独立复算核验，禁止发布为正式告警依据",
                })
            elif not rep_hash or rep_hash != cur_hash:
                metric_ok = False
                blockers.append({
                    "code": "verification_stale",
                    "candidate_key": c.candidate_key,
                    "message": f"关键指标「{c.label}」的定义、数据源绑定或参考资料在最近一次对账后已发生变化，请重新执行试算核验后再发布",
                })
            tech = dict((c.payload or {}).get("technical") or {})
            m_plan = metric_plan.get(c.candidate_key) or {}
            eff_mk = str(m_plan.get("eff_key") or c.target_ref or tech.get("key") or c.candidate_key)
            # Only count touched watches for metrics that are ACTUALLY updated/shared (isolated creates touch 0 other-ws watches!)
            if m_plan.get("action") in ("update_own", "update_shared"):
                metric_keys_touched.add(eff_mk)
            source_id = str(tech.get("source_id") or "").strip()
            if linked_source_set and (not source_id or source_id not in linked_source_set):
                metric_ok = False
                blockers.append({
                    "code": "datasource_binding_mismatch",
                    "candidate_key": c.candidate_key,
                    "message": f"指标「{c.label}」仍指向已解绑或旧数据源，禁止沿用旧绑定发布；请重新试算核验后再发布。",
                })
            elif source_id:
                ds = await session.get(DataSource, source_id)
                if ds is None or not ds.enabled:
                    metric_ok = False
                    blockers.append({
                        "code": "datasource_unavailable",
                        "candidate_key": c.candidate_key,
                        "message": f"指标「{c.label}」关联的数据源不存在或未启用",
                    })
            if metric_ok and not c_unmapped:
                chosen_verified_metric_keys.add(c.candidate_key)
                chosen_verified_metric_keys.add(eff_mk)
                chosen_verified_metric_keys.add(str(c.target_ref or tech.get("key") or c.candidate_key))
                if not is_factor_child_metric:
                    primary_metrics_ready.append(c.candidate_key)

    # Second pass: enforce publish dependency closure for `factor_link` & `event_binding` (ZERO dangling links!)
    all_cands_by_key = {c.candidate_key: c for c in cands}
    for c in chosen:
        if c.kind == "factor_link":
            fp = dict(c.payload or {})
            if c.verification_status == "failed":
                blockers.append({
                    "code": "factor_closure_failed",
                    "candidate_key": c.candidate_key,
                    "message": f"因子关系「{c.label}」未通过数学闭合校验，禁止发布为正式构成因子（可取消勾选该因子关系后先单独发布已验证主指标）",
                })
            elif c.verification_status not in ("verified", "verified_restricted"):
                blockers.append({
                    "code": "factor_unverified",
                    "candidate_key": c.candidate_key,
                    "message": f"因子关系「{c.label}」尚未完成闭合核验，禁止发布为通用构成因子（可取消勾选后单独发布主指标）",
                })
            parent_k = str(fp.get("parent_metric_key") or "").strip()
            if parent_k and parent_k not in chosen_verified_metric_keys and parent_k not in live_enabled_metrics:
                blockers.append({
                    "code": "missing_factor_dependency",
                    "candidate_key": c.candidate_key,
                    "missing_metric_key": parent_k,
                    "message": f"因子关系「{c.label}」引用的主指标「{parent_k}」未启用且未随本次发布一起核验通过",
                })
            for fk in fp.get("factor_metric_keys") or []:
                fks = str(fk).strip()
                if not fks:
                    continue
                target_cand = all_cands_by_key.get(fks)
                target_live_ref = str(target_cand.target_ref or fks) if target_cand else fks
                if (
                    fks not in chosen_verified_metric_keys
                    and target_live_ref not in chosen_verified_metric_keys
                    and fks not in live_enabled_metrics
                    and target_live_ref not in live_enabled_metrics
                ):
                    extra_reason = (
                        f"（当前核验状态：{target_cand.verification_status}）"
                        if target_cand is not None
                        else "（未找到对应子指标定义）"
                    )
                    blockers.append({
                        "code": "missing_factor_dependency",
                        "candidate_key": c.candidate_key,
                        "missing_metric_key": fks,
                        "message": f"因子关系「{c.label}」依赖的子因子指标「{fks}」未随本次发布一并核验启用{extra_reason}，禁止产生悬空因子链接",
                    })
        elif c.kind == "event_binding":
            ep = dict(c.payload or {})
            etech = dict(ep.get("technical") or {})
            ek = str(ep.get("entity_key") or "").strip()
            eb_src_id = str(etech.get("source_id") or "").strip()
            if linked_source_set and eb_src_id and eb_src_id not in linked_source_set:
                blockers.append({
                    "code": "datasource_binding_mismatch",
                    "candidate_key": c.candidate_key,
                    "message": f"事件流绑定「{c.label}」仍指向已解绑或旧数据源，请重新关联并复核后再发布。",
                })
            elif c.verification_status == "unverified" and (c.verification_report or {}).get("invalidated_reason") == "datasource_changed":
                blockers.append({
                    "code": "datasource_changed_reverify_required",
                    "candidate_key": c.candidate_key,
                    "message": f"工作区数据源已变更，事件流「{c.label}」尚未针对新数据源重新核验，请先重新试算对账后再发布。",
                })
            # Check consistency between confirmed workspace business_settings lag and event_binding lag
            bs_lag = effective_bs.get("event_window_lag_periods")
            eb_lag = ep.get("event_window_lag_periods")
            if eb_lag is None:
                eb_lag = etech.get("event_window_lag_periods")
            if bs_lag is not None and eb_lag is not None and int(bs_lag) != int(eb_lag):
                blockers.append({
                    "code": "business_rule_mismatch",
                    "candidate_key": c.candidate_key,
                    "message": (
                        f"事件流「{c.label}」的事件回溯期数（lag={eb_lag}）与工作区日历设置（lag={bs_lag}）不一致，"
                        "请在「2. 待我确认」重新保存日历规则或确认事件窗口问题后再发布。"
                    ),
                })
            if ek and ek not in chosen_entity_keys and ek not in live_entity_keys:
                blockers.append({
                    "code": "missing_entity_dependency",
                    "candidate_key": c.candidate_key,
                    "missing_entity_key": ek,
                    "message": f"事件流绑定「{c.label}」依赖的业务实体「{ek}」未随本次发布一起发布且现网不存在",
                })
            # Only track live metrics referencing this entity if we are ACTUALLY updating an existing entity (not isolated create!)
            e_plan_for_eb = next((v for v in entity_plan.values() if v["base_key"] == ek or v["candidate_key"] == ek), None)
            if ek and (e_plan_for_eb is None or e_plan_for_eb.get("action") in ("update_own", "update_shared")):
                eff_ek_check = str((e_plan_for_eb or {}).get("eff_key") or ek)
                all_live_m_rows = list((await session.execute(select(SemanticMetric).where(SemanticMetric.status == "enabled"))).scalars().all())
                for lm in all_live_m_rows:
                    if any(isinstance(d, Mapping) and str(d.get("entity_key") or "").strip().lower() == eff_ek_check.lower() for d in (lm.dimensions or [])):
                        metric_keys_touched.add(lm.key)

    # Workspace-level Metric Readiness Gate:
    # If the workspace defines metric candidates but NONE are selected AND NONE are verified/live on the current
    # datasource binding (e.g., after swapping datasource or uploading an amended reference report that invalidated
    # all metric candidates), block publishing orphaned entities / event_bindings / rules until re-verified!
    ws_active_metrics = [c for c in cands if c.kind == "metric" and c.status != "rejected"]
    chosen_has_metric = any(c.kind == "metric" for c in chosen)
    if ws_active_metrics and not chosen_has_metric and linked_source_set:
        has_valid_current_metric = False
        for wm in ws_active_metrics:
            wm_tech = dict((wm.payload or {}).get("technical") or {})
            wm_sid = str(wm_tech.get("source_id") or "").strip()
            if wm.verification_status in ("verified", "verified_restricted") and wm_sid in linked_source_set:
                wm_cur_h = compute_candidate_verification_hash(
                    wm, ws_docs, workspace=ws, source_binding=src_binding
                )
                if str((wm.verification_report or {}).get("input_hash") or "") == wm_cur_h:
                    has_valid_current_metric = True
                    break
        if not has_valid_current_metric:
            owned_live_on_cur_src = (
                await session.execute(
                    select(SemanticMetric.id).where(
                        SemanticMetric.owner_workspace_id == ws.id,
                        SemanticMetric.status == "enabled",
                        SemanticMetric.source_id.in_(linked_source_set),
                    )
                )
            ).first()
            has_valid_current_metric = owned_live_on_cur_src is not None
        if not has_valid_current_metric:
            was_src_changed = any(
                (wm.verification_report or {}).get("invalidated_reason") == "datasource_changed"
                for wm in ws_active_metrics
            )
            blockers.append({
                "code": "datasource_changed_reverify_required" if was_src_changed else "reconciliation_pending",
                "candidate_key": "__workspace__",
                "message": (
                    "工作区数据源已变更，原试算核验已自动失效；禁止跳过未核验的核心指标直接发布关联实体或事件流，请先执行「全量试算与对账」。"
                    if was_src_changed
                    else "工作区核心指标尚未通过当前资料与数据源的独立试算对账，禁止跳过未核验指标直接发布关联实体或事件流。"
                ),
            })

    # Find ALL watches & open incidents affected by touched metrics!
    affected_watches: list[dict[str, Any]] = []
    affected_incidents_count = 0
    pinned_metrics: list[str] = []
    plan_ids: set[str] = set()
    dependent_ids: set[str] = set()
    if metric_keys_touched:
        live = list(await session.scalars(select(SemanticMetric).where(SemanticMetric.key.in_(metric_keys_touched))))
        consumers = await metric_consumers(session, live)
        for key, usage in consumers.items():
            plan_ids.update(usage.plans)
            dependent_ids.update(usage.metrics)
            if usage.plans or usage.metrics:
                pinned_metrics.append(key)
        w_rows = list(
            (
                await session.execute(
                    select(MetricWatch).where(MetricWatch.metric_key.in_(metric_keys_touched), MetricWatch.state != "archived")
                )
            ).scalars().all()
        )
        for w in w_rows:
            affected_watches.append({
                "watch_id": w.id,
                "name": w.name,
                "metric_key": w.metric_key,
                "state": w.state,
                "active_version": w.active_version,
                "revision": w.revision,
                "drift_risk": w.state in ("shadow", "active", "paused"),
                "protection_note": "发布新口径前该监控继续按原核准定义运行；若不勾选迁移则保持旧版不受影响，勾选迁移将为其生成新不可变版本。",
            })
        # The draft may already point elsewhere while the active watch still pins this key.
        for key, usage in consumers.items():
            if usage.watches.keys() - {w.id for w in w_rows if w.metric_key == key} and key not in pinned_metrics:
                pinned_metrics.append(key)
        inc_rows = list(
            (
                await session.execute(
                    select(MetricIncident).where(MetricIncident.metric_key.in_(metric_keys_touched))
                )
            ).scalars().all()
        )
        affected_incidents_count = len(inc_rows)

    factor_blocker_keys = {
        b["candidate_key"]
        for b in blockers
        if b.get("code") in ("factor_closure_failed", "factor_unverified", "missing_factor_dependency")
    }
    non_factor_blockers = [
        b for b in blockers if b.get("candidate_key") not in factor_blocker_keys
    ]
    can_publish_primary_only = bool(primary_metrics_ready) and len(non_factor_blockers) == 0 and bool(factor_blocker_keys)
    suggested_without_failed_factors = [
        c.candidate_key
        for c in chosen
        if c.candidate_key not in factor_blocker_keys
        and not (c.kind == "metric" and c.candidate_key in factor_child_keys_ws and c.verification_status not in ("verified", "verified_restricted"))
    ]

    return {
        "ok": True,
        "workspace_id": workspace_id,
        "workspace_revision": ws.revision,
        "can_publish": len(blockers) == 0 and len(chosen) > 0,
        "can_publish_primary_without_factors": can_publish_primary_only,
        "primary_metrics_ready": primary_metrics_ready,
        "suggested_candidate_keys_without_failed_factors": suggested_without_failed_factors if can_publish_primary_only else [],
        "selected_count": len(chosen),
        "selected_candidates": [
            {
                "candidate_key": c.candidate_key,
                "kind": c.kind,
                "label": c.label,
                "status": c.status,
                "verification_status": c.verification_status,
                "applicable_scope": copy.deepcopy(dict(c.applicable_scope or {})) if c.applicable_scope else None,
            }
            for c in chosen
        ],
        "blockers": blockers,
        "warnings": warnings,
        "ownership_mode": ownership_mode,
        "source_binding_digest": src_binding["digest"],
        "effective_business_settings": effective_bs,
        "planned_targets": {
            "metrics": {
                ck: {"base_key": v["base_key"], "target_key": v["eff_key"], "action": v["action"]}
                for ck, v in metric_plan.items()
            },
            "entities": {
                ck: {"base_key": v["base_key"], "target_key": v["eff_key"], "action": v["action"]}
                for ck, v in entity_plan.items()
            },
        },
        "affected_metrics": sorted(metric_keys_touched),
        "pinned_metric_keys": sorted(pinned_metrics),
        "affected_watches": affected_watches,
        "affected_incidents_count": affected_incidents_count,
        "affected_surfaces": [
            *([f"{len(plan_ids)} 个归因方案将继续使用原口径"] if plan_ids else []),
            *([f"{len(dependent_ids)} 个关联指标将继续使用原口径"] if dependent_ids else []),
            *([f"{len(affected_watches)} 个持续监控任务"] if affected_watches else []),
            *([f"{affected_incidents_count} 条历史异常记录（历史证据永久不可篡改）"] if affected_incidents_count else []),
            "经营简报与分析周报（仅按所选切换生效）",
        ],
    }


def _snapshot_live_metric(m: Any) -> dict[str, Any]:
    return {
        "key": m.key,
        "name": m.name,
        "aliases": list(m.aliases or []),
        "description": m.description,
        "unit": m.unit,
        "source_id": m.source_id,
        "calc_mode": m.calc_mode,
        "table_name": m.table_name,
        "sql_expression": m.sql_expression,
        "sql_template": m.sql_template,
        "date_column": m.date_column,
        "filter_sql": m.filter_sql,
        "dimensions": copy.deepcopy(list(m.dimensions or [])),
        "links": copy.deepcopy(list(m.links or [])),
        "default_time_grain": m.default_time_grain,
        "status": m.status,
        "owner_workspace_id": getattr(m, "owner_workspace_id", None),
        "version": int(m.version or 1),
    }


def _snapshot_live_entity(e: Any) -> dict[str, Any]:
    return {
        "key": e.key,
        "label": e.label,
        "description": e.description,
        "aliases": list(e.aliases or []),
        "members": copy.deepcopy(list(e.members or [])),
        "bindings": copy.deepcopy(list(e.bindings or [])),
        "relations": copy.deepcopy(list(e.relations or [])),
        "event_bindings": copy.deepcopy(list(e.event_bindings or [])),
        "owner_workspace_id": getattr(e, "owner_workspace_id", None),
        "version": int(e.version or 1),
    }


async def _allocate_versioned_metric_key(
    session: AsyncSession,
    *,
    base_key: str,
    requested_suffix: str = "",
    start_version: int = 2,
) -> str:
    """Allocate a clean, non-colliding immutable SemanticMetric key so old watches never drift."""
    clean_base = re.sub(r"_v\d+$", "", base_key.strip().lower())
    clean_base = re.sub(r"[^a-z0-9_]+", "_", clean_base).strip("_") or "metric"
    if not clean_base[0].isalpha():
        clean_base = f"m_{clean_base}"
    if requested_suffix.strip():
        suf = re.sub(r"[^a-z0-9_]+", "_", requested_suffix.strip().lower()).strip("_")
        if suf:
            cand_k = f"{clean_base[: max(1, 63 - len(suf))]}_{suf}"
            exists = (
                await session.execute(select(SemanticMetric.id).where(SemanticMetric.key == cand_k))
            ).scalar_one_or_none()
            if exists is None:
                return cand_k
    n = max(2, int(start_version))
    while True:
        suf = f"v{n}"
        cand_k = f"{clean_base[: max(1, 63 - len(suf))]}_{suf}"
        exists = (
            await session.execute(select(SemanticMetric.id).where(SemanticMetric.key == cand_k))
        ).scalar_one_or_none()
        if exists is None:
            return cand_k
        n += 1


async def audit_dangling_metric_links(session: AsyncSession) -> list[dict[str, Any]]:
    """Read-only integrity check reporting any SemanticMetric factor/upstream link targeting a missing or disabled metric."""
    rows = list((await session.execute(select(SemanticMetric))).scalars().all())
    enabled_keys = {m.key for m in rows if m.status == "enabled"}
    dangling: list[dict[str, Any]] = []
    for m in rows:
        if m.status != "enabled":
            continue
        for lk in m.links or []:
            if not isinstance(lk, Mapping):
                continue
            tk = str(lk.get("target_metric_key") or "").strip()
            if tk and tk not in enabled_keys:
                dangling.append({
                    "parent_metric_key": m.key,
                    "target_metric_key": tk,
                    "kind": str(lk.get("kind") or "factor"),
                    "status": str(lk.get("status") or ""),
                })
    return dangling


async def _complete_pending_watch_migrations(
    session: AsyncSession,
    *,
    snap: ModelingPublishSnapshot,
    actor: str,
    principal: Any = None,
) -> dict[str, Any]:
    """Execute or resume pending watch migrations idempotently; flips snapshot to `committed` ONLY when ALL succeed.

    Dependency-closure guarantee:
    - Each pending watch carries a deterministic `migration_key` (`mig:<snap_id>:<watch_id>:<target_mk>`).
    - Before calling `create_watch_version`, checks persisted `created_version` AND queries `MetricWatchVersion`
      for any existing version carrying that `migration_key` in `note`; reuses it instead of minting duplicate v3!
    - Persists `created_version` checkpoint before `transition_watch_state`, and skips `transition_watch_state`
      if the watch is already activated at `new_ver_num`.
    """
    from app.monitoring.store import transition_watch_state

    snap_id = snap.id
    snap_ver = int(snap.snapshot_version)
    applied = copy.deepcopy(dict(snap.applied_summary or {}))
    pending = list(applied.get("pending_watch_migrations") or [])
    migrated = list(applied.get("watches_migrated") or [])

    try:
        for item in pending:
            if item.get("done"):
                continue
            wid = str(item["watch_id"])
            target_mk = str(item["target_metric_key"])
            w = await session.get(MetricWatch, wid)
            if w is None or w.state == "archived":
                item["done"] = True
                continue
            w_id = w.id
            w_state = str(item.get("previous_state") or w.state)
            w_prev_mk = str(item.get("previous_metric_key") or w.metric_key)
            prev_ver = int(item.get("previous_version") or w.active_version or w.latest_version or 1)
            mig_key = str(item.get("migration_key") or f"mig:{snap_id}:{w_id}:{target_mk}")
            item["migration_key"] = mig_key

            # 1) Idempotent version lookup: NEVER mint a duplicate version on crash-recovery retry!
            existing_ver_num: int | None = (
                int(item["created_version"]) if item.get("created_version") else None
            )
            if existing_ver_num is None:
                ver_rows = list(
                    (
                        await session.execute(
                            select(MetricWatchVersion)
                            .where(MetricWatchVersion.watch_id == w_id)
                            .order_by(MetricWatchVersion.version.desc())
                        )
                    ).scalars().all()
                )
                for vr in ver_rows:
                    if mig_key in str(vr.note or ""):
                        existing_ver_num = int(vr.version)
                        break

            if existing_ver_num is not None:
                new_ver_num = existing_ver_num
            else:
                new_cfg = dict(w.draft_config or {})
                new_cfg["metric_key"] = target_mk
                v_res = await create_watch_version(
                    session,
                    watch_id=w_id,
                    expected_revision=int(w.revision),
                    config=new_cfg,
                    actor=actor,
                    note=f"业务建模快照 v{snap_ver} 显式切换指标版本（{target_mk}） [{mig_key}]",
                    principal=principal,
                )
                new_ver_num = int(v_res["version"])

            # Checkpoint created_version durably BEFORE attempting state activation (deepcopy so SQLAlchemy marks JSON dirty!)
            if item.get("created_version") != new_ver_num:
                item["created_version"] = new_ver_num
                applied["pending_watch_migrations"] = copy.deepcopy(pending)
                snap_cp = await session.get(ModelingPublishSnapshot, snap_id)
                if snap_cp is not None:
                    snap_cp.applied_summary = copy.deepcopy(applied)
                    await session.commit()

            # 2) Idempotent activation: reload fresh watch revision and skip if already active at new_ver_num
            w_now = await session.get(MetricWatch, w_id)
            if w_now is not None and w_state in ("shadow", "active"):
                already_active = (w_now.state == w_state and int(w_now.active_version or 0) == new_ver_num)
                if not already_active:
                    await transition_watch_state(
                        session,
                        watch_id=w_id,
                        expected_revision=int(w_now.revision),
                        target_state=w_state,
                        version=new_ver_num,
                        reason=f"显式切换至业务建模发布快照 v{snap_ver} [{mig_key}]",
                        principal=principal,
                    )

            item["done"] = True
            item["new_version"] = new_ver_num
            if not any(str(m.get("watch_id")) == w_id and int(m.get("new_version") or 0) == new_ver_num for m in migrated):
                migrated.append({
                    "watch_id": w_id,
                    "previous_version": prev_ver,
                    "previous_metric_key": w_prev_mk,
                    "previous_state": w_state,
                    "new_version": new_ver_num,
                    "metric_key": target_mk,
                    "migration_key": mig_key,
                })
            applied["pending_watch_migrations"] = copy.deepcopy(pending)
            applied["watches_migrated"] = copy.deepcopy(migrated)
            snap_row = await session.get(ModelingPublishSnapshot, snap_id)
            if snap_row is not None:
                snap_row.applied_summary = copy.deepcopy(applied)
                await session.commit()
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        snap_row = await session.get(ModelingPublishSnapshot, snap_id)
        if snap_row is not None:
            applied["pending_watch_migrations"] = copy.deepcopy(pending)
            applied["watches_migrated"] = copy.deepcopy(migrated)
            applied["last_migration_error"] = str(exc)
            snap_row.status = "migration_incomplete"
            snap_row.applied_summary = copy.deepcopy(applied)
            await session.commit()
        raise

    applied["pending_watch_migrations"] = copy.deepcopy(pending)
    applied["watches_migrated"] = copy.deepcopy(migrated)
    applied.pop("last_migration_error", None)
    snap_row = await session.get(ModelingPublishSnapshot, snap_id)
    if snap_row is not None:
        snap_row.status = "committed"
        snap_row.applied_summary = copy.deepcopy(applied)
        await session.commit()
    return applied


async def publish_workspace_candidates(
    session: AsyncSession,
    *,
    workspace_id: str,
    selected_candidate_keys: Sequence[str],
    expected_revision: int,
    request_id: str,
    actor: str,
    principal: Any = None,
    watch_migration_mode: str = "keep_old_pinned",
    selected_watch_ids: Sequence[str] = (),
    versioned_metric_suffix: str = "",
    ownership_mode: str = "isolate_workspace",
    explicit_shared_target_keys: Sequence[str] = (),
    isolate_legacy_conflicts: bool = False,
    reason: str = "",
    _simulate_failure_after_step: int | None = None,
) -> dict[str, Any]:
    """Atomically publish approved modeling candidates into authoritative SemanticMetric / CanonicalEntity tables."""
    actor_role = ensure_can_publish_modeling(principal)
    req_key = (request_id or "").strip()
    if not req_key:
        raise MonitoringValidationError("发布操作必须提供幂等请求号 request_id", code="missing_request_id")

    # 1. Idempotency & crash-recovery check (resume incomplete migrations on retry of same request_id!)
    dup_snap = (
        await session.execute(
            select(ModelingPublishSnapshot).where(
                ModelingPublishSnapshot.workspace_id == workspace_id,
                ModelingPublishSnapshot.request_id == req_key,
            )
        )
    ).scalar_one_or_none()
    if dup_snap is not None:
        if dup_snap.status == "committed":
            return {
                "ok": True,
                "deduplicated": True,
                "idempotent_replay": True,
                "snapshot_id": dup_snap.id,
                "snapshot_version": dup_snap.snapshot_version,
                "status": dup_snap.status,
                "applied_summary": dict(dup_snap.applied_summary or {}),
            }
        if dup_snap.status in ("migrating", "migration_incomplete"):
            recovered_applied = await _complete_pending_watch_migrations(
                session, snap=dup_snap, actor=actor, principal=principal
            )
            ws_now = await session.get(ModelingWorkspace, workspace_id)
            return {
                "ok": True,
                "deduplicated": False,
                "idempotent_replay": False,
                "recovered_from_interruption": True,
                "snapshot_id": dup_snap.id,
                "snapshot_version": dup_snap.snapshot_version,
                "workspace_revision": ws_now.revision if ws_now else expected_revision + 1,
                "status": "committed",
                "applied_summary": recovered_applied,
            }

    max_attempts = 2 if ownership_mode == "isolate_workspace" else 1
    snap_id = ""
    next_snap_ver = 0
    pending_migs: list[dict[str, Any]] = []
    applied: dict[str, Any] = {}

    for attempt in range(max_attempts):
        ws = await session.get(ModelingWorkspace, workspace_id)
        if ws is None:
            raise ValueError(f"找不到建模工作区「{workspace_id}」")
        if ws.revision != expected_revision:
            raise MonitoringConflictError(
                "建模工作区已被并发修改，请刷新影响预览后重试发布",
                code="revision_conflict",
                current_revision=ws.revision,
            )

        impact = await preview_publish_impact(
            session,
            workspace_id=workspace_id,
            selected_candidate_keys=selected_candidate_keys,
            ownership_mode=ownership_mode,
            explicit_shared_target_keys=explicit_shared_target_keys,
            isolate_legacy_conflicts=isolate_legacy_conflicts,
        )
        if not impact["can_publish"]:
            first_msg = impact["blockers"][0]["message"] if impact["blockers"] else "请至少选择一个有效候选进行发布"
            raise MonitoringValidationError(first_msg, code="publish_blocked", issues=impact["blockers"])

        sel_watch_set = {str(w).strip() for w in selected_watch_ids if str(w).strip()}
        active_watches = [w for w in impact["affected_watches"] if w["drift_risk"]]
        unselected_active = [w for w in active_watches if w["watch_id"] not in sel_watch_set]
        if active_watches and watch_migration_mode == "overwrite_in_place_unchecked":
            raise MonitoringValidationError("禁止不经影响评估直接覆盖运行中的监控指标", code="watch_drift_blocked")

        cands = list(
            (
                await session.execute(
                    select(ModelingCandidate).where(
                        ModelingCandidate.workspace_id == workspace_id,
                        ModelingCandidate.candidate_key.in_(list(selected_candidate_keys)),
                    )
                )
            ).scalars().all()
        )
        cand_by_key = {c.candidate_key: c for c in cands}
        entity_plan, metric_plan, owner_blockers_rt, _ = await _resolve_publish_targets(
            session,
            ws=ws,
            chosen=cands,
            ownership_mode=ownership_mode,
            explicit_shared_target_keys=explicit_shared_target_keys,
            isolate_legacy_conflicts=isolate_legacy_conflicts,
        )
        if owner_blockers_rt:
            raise MonitoringValidationError(
                owner_blockers_rt[0]["message"], code="publish_blocked", issues=owner_blockers_rt
            )

        # Build complete key-remap maps so isolated workspaces keep 100% self-consistent cross-references
        entity_key_remap: dict[str, str] = {}
        for ck, ep_item in entity_plan.items():
            entity_key_remap[ck] = ep_item["eff_key"]
            entity_key_remap[ep_item["base_key"]] = ep_item["eff_key"]
        metric_key_remap: dict[str, str] = {}
        for ck, mp_item in metric_plan.items():
            metric_key_remap[ck] = mp_item["eff_key"]
            metric_key_remap[mp_item["base_key"]] = mp_item["eff_key"]

        from app.modeling.analyzer import normalize_business_settings

        ws_bs = normalize_business_settings((ws.last_analysis_summary or {}).get("business_settings"))
        all_entities = await list_entities(session)

        next_snap_ver = int(ws.active_snapshot_version or 0) + 1
        prev_live: dict[str, Any] = {
            "metrics": {},
            "entities": {},
            "created_metric_keys": [],
            "created_entity_keys": [],
            "created_metrics_meta": {},
            "updated_metrics_meta": {},
            "created_entities_meta": {},
            "updated_entities_meta": {},
            "migrated_watches": [],
        }
        applied = {
            "effective_business_settings": copy.deepcopy(ws_bs),
            "metrics_created": [],
            "metrics_updated": [],
            "published_metric_map": {},
            "published_entity_map": {},
            "versioned_metrics_map": {},
            "entities_created": [],
            "entities_updated": [],
            "watches_migrated": [],
            "watches_untouched": [w["watch_id"] for w in unselected_active],
            "pending_watch_migrations": [],
            "ownership_mode": ownership_mode,
            "source_binding_digest": impact.get("source_binding_digest", ""),
        }
        base_to_eff_metric: dict[str, str] = {}
        pending_migs = []

        step_no = 0
        try:
            # Step A: Entities first (supports BOTH full entity updates AND new member additions!)
            for c in [x for x in cands if x.kind == "entity"]:
                step_no += 1
                p = dict(c.payload or {})
                tech = dict(p.get("technical") or {})
                parent_ekey_raw = str(p.get("parent_entity_key") or tech.get("entity_key") or "").strip()
                parent_ekey = entity_key_remap.get(parent_ekey_raw, parent_ekey_raw)
                new_member_val = str(p.get("new_member_value") or tech.get("value") or "").strip()
                if parent_ekey and new_member_val and c.candidate_key.startswith("new_obj:"):
                    parent_e = (
                        await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == parent_ekey))
                    ).scalar_one_or_none()
                    if parent_e is None:
                        raise ValueError(f"找不到父业务实体「{parent_ekey}」，无法登记新成员「{new_member_val}」")
                    if parent_ekey not in prev_live["entities"]:
                        prev_live["entities"][parent_ekey] = _snapshot_live_entity(parent_e)
                    if p.get("approved_for_monitoring", True) is not False:
                        members_list = copy.deepcopy(list(parent_e.members or []))
                        exists_m = any(
                            isinstance(m, Mapping) and str(m.get("value") or "").strip() == new_member_val
                            for m in members_list
                        )
                        if not exists_m:
                            members_list.append({
                                "value": new_member_val,
                                "label": str(p.get("member_label") or f"{parent_e.label} {new_member_val}"),
                                "aliases": list(p.get("aliases") or []),
                                "group": str(p.get("group") or ""),
                                "approved_for_monitoring": True,
                            })
                            upd_pe = await update_entity(session, parent_e.id, {"members": members_list}, actor=actor)
                            prev_live["updated_entities_meta"][parent_ekey] = {
                                "id": parent_e.id,
                                "key": parent_ekey,
                                "owner_workspace_id": getattr(upd_pe, "owner_workspace_id", None),
                                "version_before": int(prev_live["entities"][parent_ekey]["version"]),
                                "version_after": int(upd_pe.version or 1),
                            }
                        if parent_ekey not in applied["entities_updated"]:
                            applied["entities_updated"].append(parent_ekey)
                    c.target_ref = parent_ekey
                    c.baseline_payload = copy.deepcopy(dict(c.payload or {}))
                    c.status = "published"
                    c.decided_by = actor
                    c.decided_at = utcnow()
                    if _simulate_failure_after_step is not None and step_no >= _simulate_failure_after_step:
                        raise RuntimeError("simulated_mid_publish_failure")
                    continue

                def _compile_eb_item(ebc: ModelingCandidate, target_ekey: str) -> dict[str, Any]:
                    ebp = dict(ebc.payload or {})
                    eb_item = copy.deepcopy(dict(ebp.get("technical") or {}))
                    eb_item["status"] = "confirmed"
                    eb_item["id"] = f"eb_{target_ekey}"
                    eb_item["owner_workspace_id"] = workspace_id
                    if ws.source_ids and str(eb_item.get("source_id") or "") not in set(ws.source_ids):
                        eb_item["source_id"] = str(ws.source_ids[0])
                    # Always preserve confirmed business-rule settings (explicit 0 is valid!)
                    if ebp.get("event_window_lag_periods") is not None:
                        eb_item["event_window_lag_periods"] = int(ebp["event_window_lag_periods"])
                    elif eb_item.get("event_window_lag_periods") is not None:
                        eb_item["event_window_lag_periods"] = int(eb_item["event_window_lag_periods"])
                    elif ws_bs.get("event_window_lag_periods") is not None:
                        eb_item["event_window_lag_periods"] = int(ws_bs["event_window_lag_periods"])
                    if ebp.get("require_onsite_confirmation") is not None:
                        eb_item["require_onsite_confirmation"] = bool(ebp["require_onsite_confirmation"])
                    elif eb_item.get("require_onsite_confirmation") is None:
                        eb_item["require_onsite_confirmation"] = True
                    # Inherit workspace business calendar/timezone/shift/non-working defaults when not explicitly overridden on candidate
                    for bsk in (
                        "timezone",
                        "stored_timezone",
                        "timestamp_kind",
                        "calendar_ref",
                        "shift_mode",
                        "non_working_days",
                        "non_working_dates",
                        "business_day_cutoff_hour",
                    ):
                        if ebp.get(bsk) is not None and ebp.get(bsk) != "" and ebp.get(bsk) != [] and ebp.get(bsk) != {}:
                            eb_item[bsk] = copy.deepcopy(ebp[bsk])
                        elif bsk == "business_day_cutoff_hour" and ebp.get(bsk) == 0:
                            eb_item[bsk] = 0
                        elif ws_bs.get(bsk) is not None and (bsk == "business_day_cutoff_hour" or ws_bs.get(bsk) != ""):
                            eb_item[bsk] = copy.deepcopy(ws_bs[bsk])
                    for fk in (
                        "scope_columns",
                        "parent_scope_columns",
                        "record_id_column",
                        "cross_day_attribution",
                        "filter_sql",
                        "rule_source",
                    ):
                        if ebp.get(fk) is not None and ebp.get(fk) != "" and ebp.get(fk) != {}:
                            eb_item[fk] = copy.deepcopy(ebp[fk])
                    q_ver = str(eb_item.get("rule_version") or ebp.get("rule_version") or "").strip()
                    snap_tag = f"ws:{workspace_id}:snap:v{next_snap_ver}"
                    eb_item["rule_version"] = f"{snap_tag}({q_ver})" if q_ver and not q_ver.startswith("ws:") else snap_tag
                    return eb_item

                def _upsert_event_bindings(existing_list: Sequence[Any], incoming_list: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
                    merged: list[dict[str, Any]] = [copy.deepcopy(dict(x)) for x in (existing_list or []) if isinstance(x, Mapping)]
                    for eb_new in incoming_list:
                        new_src = str(eb_new.get("source_id") or eb_new.get("source_name") or "").strip().lower()
                        new_tbl = str(eb_new.get("table_name") or "").strip().lower()
                        new_ecol = str(eb_new.get("entity_column") or "").strip().lower()
                        new_tcol = str(eb_new.get("event_type_column") or "").strip().lower()
                        new_id_v = str(eb_new.get("id") or "").strip()
                        replaced = False
                        for idx, cur in enumerate(merged):
                            cur_src = str(cur.get("source_id") or cur.get("source_name") or "").strip().lower()
                            cur_tbl = str(cur.get("table_name") or "").strip().lower()
                            cur_ecol = str(cur.get("entity_column") or "").strip().lower()
                            cur_tcol = str(cur.get("event_type_column") or "").strip().lower()
                            cur_id_v = str(cur.get("id") or "").strip()
                            same_channel = (
                                cur_tbl == new_tbl
                                and (not new_src or not cur_src or cur_src == new_src)
                                and (not new_ecol or cur_ecol == new_ecol)
                                and (not new_tcol or cur_tcol == new_tcol)
                            )
                            if (new_id_v and cur_id_v == new_id_v) or same_channel:
                                merged[idx] = copy.deepcopy(dict(eb_new))
                                replaced = True
                                break
                        if not replaced:
                            merged.append(copy.deepcopy(dict(eb_new)))
                    return merged

                ep_plan = entity_plan.get(c.candidate_key) or {}
                base_ekey = str(ep_plan.get("base_key") or c.target_ref or tech.get("key") or c.candidate_key)
                ekey = str(ep_plan.get("eff_key") or base_ekey)
                existing_e = ep_plan.get("existing")
                if existing_e is None and ep_plan.get("action") != "create_isolated":
                    existing_e = (
                        await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == ekey))
                    ).scalar_one_or_none()
                eb_to_write: list[dict[str, Any]] = []
                for ebc in [x for x in cands if x.kind == "event_binding"]:
                    ebp = dict(ebc.payload or {})
                    eb_ek = str(ebp.get("entity_key") or "")
                    if eb_ek in (base_ekey, ekey, c.candidate_key) and isinstance(ebp.get("technical"), Mapping):
                        eb_to_write.append(_compile_eb_item(ebc, ekey))
                bindings_to_write = [copy.deepcopy(dict(b)) for b in (tech.get("bindings") or []) if isinstance(b, Mapping)]
                for b_idx, b_item in enumerate(bindings_to_write):
                    b_item["id"] = f"b_{ekey}" if b_idx == 0 else f"b_{ekey}_{b_idx + 1}"
                if existing_e is None:
                    ent_payload = {
                        "key": ekey,
                        "label": c.label,
                        "description": str(p.get("business_summary") or ""),
                        "aliases": list(p.get("aliases") or []),
                        "members": list(tech.get("members") or []),
                        "bindings": bindings_to_write,
                        "event_bindings": eb_to_write or list(tech.get("event_bindings") or []),
                        "owner_workspace_id": workspace_id,
                    }
                    created_e = await create_entity(session, ent_payload, actor=actor)
                    prev_live["created_entity_keys"].append(ekey)
                    prev_live["created_entities_meta"][ekey] = {
                        "id": created_e.id,
                        "key": ekey,
                        "owner_workspace_id": workspace_id,
                        "version_after": int(created_e.version or 1),
                    }
                    applied["entities_created"].append(ekey)
                else:
                    if ekey not in prev_live["entities"]:
                        prev_live["entities"][ekey] = _snapshot_live_entity(existing_e)
                    merged_ebs = _upsert_event_bindings(existing_e.event_bindings or [], eb_to_write)
                    upd_e = await update_entity(
                        session,
                        existing_e.id,
                        {
                            "label": c.label,
                            "description": str(p.get("business_summary") or existing_e.description),
                            "aliases": list(p.get("aliases") or existing_e.aliases or []),
                            "members": list(tech.get("members") or existing_e.members or []),
                            "bindings": bindings_to_write or existing_e.bindings or [],
                            "event_bindings": merged_ebs,
                            "owner_workspace_id": (
                                existing_e.owner_workspace_id
                                if existing_e.owner_workspace_id is not None
                                else (workspace_id if ep_plan.get("action") == "update_own" else None)
                            ),
                        },
                        actor=actor,
                    )
                    prev_live["updated_entities_meta"][ekey] = {
                        "id": existing_e.id,
                        "key": ekey,
                        "owner_workspace_id": getattr(upd_e, "owner_workspace_id", None),
                        "version_before": int(prev_live["entities"][ekey]["version"]),
                        "version_after": int(upd_e.version or 1),
                        "shared_upgrade": ep_plan.get("action") == "update_shared",
                    }
                    if ekey not in applied["entities_updated"]:
                        applied["entities_updated"].append(ekey)
                applied["published_entity_map"][c.candidate_key] = ekey
                c.target_ref = ekey
                c.baseline_payload = copy.deepcopy(dict(c.payload or {}))
                c.status = "published"
                c.decided_by = actor
                c.decided_at = utcnow()
                if _simulate_failure_after_step is not None and step_no >= _simulate_failure_after_step:
                    raise RuntimeError("simulated_mid_publish_failure")

            # Standalone `event_binding` updates (e.g. user modified event time window & republished ONLY event_binding!)
            published_entity_keys = {
                str(x.target_ref or (x.payload or {}).get("technical", {}).get("key") or x.candidate_key)
                for x in cands
                if x.kind == "entity" and not x.candidate_key.startswith("new_obj:")
            }
            for ebc in [x for x in cands if x.kind == "event_binding"]:
                ebp = dict(ebc.payload or {})
                ek_raw = str(ebp.get("entity_key") or "").strip()
                ek = entity_key_remap.get(ek_raw, ek_raw)
                if not ek or ek in published_entity_keys or not isinstance(ebp.get("technical"), Mapping):
                    continue
                step_no += 1
                live_e = (
                    await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == ek))
                ).scalar_one_or_none()
                if live_e is None:
                    raise ValueError(f"找不到事件流依赖的业务实体「{ek}」")
                if ek not in prev_live["entities"]:
                    prev_live["entities"][ek] = _snapshot_live_entity(live_e)
                eb_item = copy.deepcopy(dict(ebp["technical"]))
                eb_item["status"] = "confirmed"
                eb_item["owner_workspace_id"] = workspace_id
                if ebp.get("event_window_lag_periods") is not None:
                    eb_item["event_window_lag_periods"] = int(ebp["event_window_lag_periods"])
                elif ws_bs.get("event_window_lag_periods") is not None:
                    eb_item["event_window_lag_periods"] = int(ws_bs["event_window_lag_periods"])
                if ebp.get("require_onsite_confirmation") is not None:
                    eb_item["require_onsite_confirmation"] = bool(ebp["require_onsite_confirmation"])
                for fk in (
                    "scope_columns",
                    "parent_scope_columns",
                    "record_id_column",
                    "timezone",
                    "stored_timezone",
                    "timestamp_kind",
                    "calendar_ref",
                    "shift_mode",
                    "non_working_days",
                    "non_working_dates",
                    "business_day_cutoff_hour",
                    "cross_day_attribution",
                    "filter_sql",
                    "rule_source",
                ):
                    if ebp.get(fk) is not None and ebp.get(fk) != "" and ebp.get(fk) != [] and ebp.get(fk) != {}:
                        eb_item[fk] = copy.deepcopy(ebp[fk])
                    elif fk == "business_day_cutoff_hour" and ebp.get(fk) == 0:
                        eb_item[fk] = 0
                    elif fk in ws_bs and ws_bs.get(fk) is not None and (fk == "business_day_cutoff_hour" or ws_bs.get(fk) != ""):
                        eb_item[fk] = copy.deepcopy(ws_bs[fk])
                q_ver = str(eb_item.get("rule_version") or ebp.get("rule_version") or "").strip()
                snap_tag = f"ws:{workspace_id}:snap:v{next_snap_ver}"
                eb_item["rule_version"] = f"{snap_tag}({q_ver})" if q_ver and not q_ver.startswith("ws:") else snap_tag
                merged_ebs: list[dict[str, Any]] = [
                    copy.deepcopy(dict(x)) for x in (live_e.event_bindings or []) if isinstance(x, Mapping)
                ]
                new_src = str(eb_item.get("source_id") or eb_item.get("source_name") or "").strip().lower()
                new_tbl = str(eb_item.get("table_name") or "").strip().lower()
                new_ecol = str(eb_item.get("entity_column") or "").strip().lower()
                new_tcol = str(eb_item.get("event_type_column") or "").strip().lower()
                new_id_v = str(eb_item.get("id") or "").strip()
                replaced = False
                for idx, cur in enumerate(merged_ebs):
                    cur_src = str(cur.get("source_id") or cur.get("source_name") or "").strip().lower()
                    cur_tbl = str(cur.get("table_name") or "").strip().lower()
                    cur_ecol = str(cur.get("entity_column") or "").strip().lower()
                    cur_tcol = str(cur.get("event_type_column") or "").strip().lower()
                    same_channel = (
                        cur_tbl == new_tbl
                        and (not new_src or not cur_src or cur_src == new_src)
                        and (not new_ecol or cur_ecol == new_ecol)
                        and (not new_tcol or cur_tcol == new_tcol)
                    )
                    if (new_id_v and str(cur.get("id") or "").strip() == new_id_v) or same_channel:
                        merged_ebs[idx] = eb_item
                        replaced = True
                        break
                if not replaced:
                    merged_ebs.append(eb_item)
                upd_e2 = await update_entity(session, live_e.id, {"event_bindings": merged_ebs}, actor=actor)
                prev_live["updated_entities_meta"][ek] = {
                    "id": live_e.id,
                    "key": ek,
                    "owner_workspace_id": getattr(upd_e2, "owner_workspace_id", None),
                    "version_before": int(prev_live["entities"][ek]["version"]),
                    "version_after": int(upd_e2.version or 1),
                }
                if ek not in applied["entities_updated"]:
                    applied["entities_updated"].append(ek)
                if _simulate_failure_after_step is not None and step_no >= _simulate_failure_after_step:
                    raise RuntimeError("simulated_mid_publish_failure")

            # Metrics — publish factor CHILDREN before factor PARENTS so every parent `links`
            # entry resolves to the exact finalized child `SemanticMetric.key` (including isolated & versioned keys)!
            factor_parent_keys = {
                str((fc.payload or {}).get("parent_metric_key") or "")
                for fc in cands
                if fc.kind == "factor_link"
            }
            metric_cands_ordered = sorted(
                [x for x in cands if x.kind == "metric"],
                key=lambda x: (1 if (x.candidate_key in factor_parent_keys or str(x.target_ref or "") in factor_parent_keys) else 0, x.candidate_key),
            )
            all_entities = await list_entities(session)
            for c in metric_cands_ordered:
                step_no += 1
                p = dict(c.payload or {})
                tech = dict(p.get("technical") or {})
                mp_plan = metric_plan.get(c.candidate_key) or {}
                base_mkey = str(mp_plan.get("base_key") or c.target_ref or tech.get("key") or c.candidate_key)
                planned_mkey = str(mp_plan.get("eff_key") or base_mkey)

                existing_m = mp_plan.get("existing")
                if existing_m is None and mp_plan.get("action") != "create_isolated":
                    try:
                        existing_m = await get_metric(session, planned_mkey)
                    except MetricNotFound:
                        existing_m = None

                links_to_write: list[dict[str, Any]] = []
                for fc in [x for x in cands if x.kind == "factor_link"]:
                    fp = dict(fc.payload or {})
                    if str(fp.get("parent_metric_key") or "") in (c.candidate_key, base_mkey, planned_mkey):
                        fc_app_scope = copy.deepcopy(dict(fc.applicable_scope or {}))
                        for fk in fp.get("factor_metric_keys") or []:
                            fks = str(fk)
                            target_mc = cand_by_key.get(fks)
                            t_ref = (
                                base_to_eff_metric.get(fks)
                                or metric_key_remap.get(fks)
                                or (str(target_mc.target_ref or fks) if target_mc else fks)
                            )
                            links_to_write.append({
                                "kind": "factor",
                                "target_metric_key": t_ref,
                                "role": str(fp.get("role") or "multiplier"),
                                "status": "confirmed" if fc.verification_status in ("verified", "verified_restricted") else "proposed",
                                "reason": str(fc_app_scope.get("scope_restriction") or "业务建模确认并通过闭合校验")[:300],
                                "applicable_scope": fc_app_scope,
                            })

                # Rewrite dimension `entity_key` references to this workspace's resolved entity keys,
                # and auto-link dimension columns to this workspace's published entities for strict L3 isolation!
                col_to_ws_ekey: dict[str, str] = {}
                for ec in [x for x in cands if x.kind == "entity"]:
                    ep_t = dict((ec.payload or {}).get("technical") or {})
                    eff_ek = entity_key_remap.get(str(ep_t.get("key") or ec.candidate_key), str(ep_t.get("key") or ec.candidate_key))
                    for b_item in list(ep_t.get("bindings") or []):
                        if isinstance(b_item, Mapping) and b_item.get("column_name"):
                            col_to_ws_ekey[str(b_item["column_name"]).strip().lower()] = eff_ek
                remapped_dims: list[dict[str, Any]] = []
                for dim in list(tech.get("dimensions") or []):
                    if isinstance(dim, Mapping):
                        d_copy = copy.deepcopy(dict(dim))
                        dek = str(d_copy.get("entity_key") or "").strip()
                        if dek and dek in entity_key_remap:
                            d_copy["entity_key"] = entity_key_remap[dek]
                        elif not dek:
                            d_col_l = str(d_copy.get("column") or d_copy.get("key") or "").rsplit(".", 1)[-1].strip().lower()
                            if d_col_l in col_to_ws_ekey:
                                d_copy["entity_key"] = col_to_ws_ekey[d_col_l]
                        remapped_dims.append(d_copy)
                    else:
                        remapped_dims.append(dim)

                eff_source_id = str(tech.get("source_id") or "").strip()
                if not eff_source_id or (ws.source_ids and eff_source_id not in set(ws.source_ids)):
                    raise MonitoringValidationError(
                        f"指标「{c.label}」未绑定至当前工作区关联数据源", code="datasource_binding_mismatch"
                    )

                m_payload: dict[str, Any] = {
                    "key": planned_mkey,
                    "name": c.label,
                    "description": str(p.get("business_summary") or ""),
                    "unit": str(p.get("unit") or "%"),
                    "source_id": eff_source_id,
                    "calc_mode": str(tech.get("calc_mode") or ("sql_template" if tech.get("sql_template") else "expression")),
                    "table_name": str(tech.get("table_name") or ""),
                    "sql_expression": str(tech.get("sql_expression") or c.label),
                    "sql_template": str(tech.get("sql_template") or ""),
                    "date_column": str(tech.get("date_column") or ""),
                    "filter_sql": str(tech.get("filter_sql") or ""),
                    "dimensions": remapped_dims,
                    "default_time_grain": str(p.get("default_time_grain") or "day"),
                    "status": "enabled",
                    "source": "human",
                    "owner_workspace_id": (
                        existing_m.owner_workspace_id
                        if (existing_m is not None and existing_m.owner_workspace_id is not None)
                        else (None if (existing_m is not None and mp_plan.get("legacy_unowned")) else workspace_id)
                    ),
                }
                if links_to_write:
                    m_payload["links"] = links_to_write
                elif existing_m is not None and existing_m.links:
                    m_payload["links"] = list(existing_m.links)

                def_changed = False
                if existing_m is not None:
                    old_snap = snapshot_metric_definition(existing_m, entities=all_entities)

                    class _TmpM:
                        pass

                    tm: Any = _TmpM()
                    for k, v in m_payload.items():
                        setattr(tm, k, v)
                    tm.version = int(existing_m.version or 1)
                    tm.links = m_payload.get("links") or []
                    new_snap = snapshot_metric_definition(tm, entities=all_entities)
                    def_changed = old_snap.definition_hash != new_snap.definition_hash

                metric_active_watches = [w for w in active_watches if w["metric_key"] == planned_mkey]
                must_coexist = existing_m is not None and (
                    watch_migration_mode == "versioned_coexist"
                    or planned_mkey in impact["pinned_metric_keys"]
                    or (def_changed and bool(metric_active_watches))
                    or (bool(versioned_metric_suffix.strip()) and bool(metric_active_watches))
                )

                if must_coexist and existing_m is not None:
                    eff_mkey = await _allocate_versioned_metric_key(
                        session,
                        base_key=planned_mkey,
                        requested_suffix=versioned_metric_suffix,
                        start_version=int(existing_m.version or 1) + 1,
                    )
                    m_payload["key"] = eff_mkey
                    m_payload["name"] = f"{c.label} ({eff_mkey.rsplit('_', 1)[-1]})"
                    m_payload["owner_workspace_id"] = workspace_id
                    created_m, _ = await create_metric(session, m_payload, actor=actor)
                    prev_live["created_metric_keys"].append(eff_mkey)
                    prev_live["created_metrics_meta"][eff_mkey] = {
                        "id": created_m.id,
                        "key": eff_mkey,
                        "owner_workspace_id": workspace_id,
                        "version_after": int(created_m.version or 1),
                    }
                    applied["metrics_created"].append(eff_mkey)
                    applied["versioned_metrics_map"][planned_mkey] = eff_mkey
                    base_to_eff_metric[c.candidate_key] = eff_mkey
                    base_to_eff_metric[planned_mkey] = eff_mkey
                    new_p = copy.deepcopy(p)
                    new_tech = dict(new_p.get("technical") or {})
                    new_tech.setdefault("live_metric_key", planned_mkey)
                    new_tech["key"] = eff_mkey
                    new_p["technical"] = new_tech
                    c.payload = new_p
                elif existing_m is None:
                    eff_mkey = planned_mkey
                    m_payload["owner_workspace_id"] = workspace_id
                    created_m, _ = await create_metric(session, m_payload, actor=actor)
                    prev_live["created_metric_keys"].append(eff_mkey)
                    prev_live["created_metrics_meta"][eff_mkey] = {
                        "id": created_m.id,
                        "key": eff_mkey,
                        "owner_workspace_id": workspace_id,
                        "version_after": int(created_m.version or 1),
                    }
                    applied["metrics_created"].append(eff_mkey)
                    base_to_eff_metric[c.candidate_key] = eff_mkey
                    base_to_eff_metric[planned_mkey] = eff_mkey
                else:
                    eff_mkey = planned_mkey
                    prev_live["metrics"][eff_mkey] = _snapshot_live_metric(existing_m)
                    await update_published_metric(session, existing_m, m_payload, actor=actor)
                    prev_live["updated_metrics_meta"][eff_mkey] = {
                        "id": existing_m.id,
                        "key": eff_mkey,
                        "owner_workspace_id": getattr(existing_m, "owner_workspace_id", None),
                        "version_before": int(prev_live["metrics"][eff_mkey]["version"]),
                        "version_after": int(existing_m.version or 1),
                        "shared_upgrade": mp_plan.get("action") == "update_shared",
                    }
                    applied["metrics_updated"].append(eff_mkey)
                    base_to_eff_metric[c.candidate_key] = eff_mkey
                    base_to_eff_metric[planned_mkey] = eff_mkey

                applied["published_metric_map"][c.candidate_key] = eff_mkey
                c.target_ref = eff_mkey
                c.baseline_payload = copy.deepcopy(dict(c.payload or {}))
                c.status = "published"
                c.decided_by = actor
                c.decided_at = utcnow()
                if _simulate_failure_after_step is not None and step_no >= _simulate_failure_after_step:
                    raise RuntimeError("simulated_mid_publish_failure")

            for c in cands:
                if c.kind not in ("metric", "entity"):
                    c.baseline_payload = copy.deepcopy(dict(c.payload or {}))
                    c.status = "published"
                    c.decided_by = actor
                    c.decided_at = utcnow()

            if watch_migration_mode == "migrate_selected" and sel_watch_set:
                for wid in sorted(sel_watch_set):
                    w = await session.get(MetricWatch, wid)
                    if w is None or w.state == "archived":
                        continue
                    w_mk = str(w.metric_key)
                    target_mk = base_to_eff_metric.get(w_mk)
                    if not target_mk:
                        for c in cands:
                            if c.kind == "metric":
                                t_live = str((c.payload or {}).get("technical", {}).get("live_metric_key") or "")
                                if w_mk in (c.candidate_key, c.target_ref, t_live):
                                    target_mk = c.target_ref
                                    break
                    if target_mk:
                        pending_migs.append({
                            "watch_id": w.id,
                            "previous_metric_key": w_mk,
                            "previous_version": int(w.active_version or w.latest_version or 1),
                            "previous_state": str(w.state),
                            "target_metric_key": target_mk,
                            "done": False,
                        })
            applied["pending_watch_migrations"] = pending_migs

            # CAS bump on workspace + persist snapshot (`migrating` if watches pending, else `committed`)!
            upd_ws = await session.execute(
                update(ModelingWorkspace)
                .where(ModelingWorkspace.id == workspace_id, ModelingWorkspace.revision == expected_revision)
                .values(
                    status="published",
                    active_snapshot_version=next_snap_ver,
                    revision=expected_revision + 1,
                    updated_at=utcnow(),
                )
                .execution_options(synchronize_session=False)
            )
            if upd_ws.rowcount != 1:
                raise MonitoringConflictError("建模工作区在发布期间发生并发修改，已自动回滚", code="revision_conflict")

            snap = ModelingPublishSnapshot(
                id=new_id(),
                workspace_id=workspace_id,
                snapshot_version=next_snap_ver,
                action="publish",
                request_id=req_key,
                status="migrating" if pending_migs else "committed",
                selected_candidate_keys=list(selected_candidate_keys),
                previous_live_state=prev_live,
                applied_summary=applied,
                reason=reason.strip() or "业务建模审核确认发布",
                actor=actor,
                actor_role=actor_role,
            )
            session.add(snap)
            await session.commit()
            snap_id = snap.id
            break
        except MonitoringConflictError:
            await session.rollback()
            raise
        except IntegrityError:
            await session.rollback()
            dup = (
                await session.execute(
                    select(ModelingPublishSnapshot).where(
                        ModelingPublishSnapshot.workspace_id == workspace_id,
                        ModelingPublishSnapshot.request_id == req_key,
                    )
                )
            ).scalar_one_or_none()
            if dup is not None and dup.status == "committed":
                return {
                    "ok": True,
                    "deduplicated": True,
                    "idempotent_replay": True,
                    "snapshot_id": dup.id,
                    "snapshot_version": dup.snapshot_version,
                    "status": dup.status,
                    "applied_summary": dict(dup.applied_summary or {}),
                }
            # Cross-workspace concurrent key collision: retry once so _resolve_publish_targets isolates automatically!
            if attempt + 1 < max_attempts:
                session.expire_all()
                continue
            raise
        except MonitoringValidationError:
            await session.rollback()
            raise
        except Exception as exc:  # noqa: BLE001
            await session.rollback()
            raise MonitoringValidationError(
                f"发布中断并已完整回滚，现网配置未受半生效污染（原因：{exc}），修复后可安全重试",
                code="publish_aborted_rolled_back",
            ) from None

    if pending_migs:
        snap_fresh = await session.get(ModelingPublishSnapshot, snap_id)
        assert snap_fresh is not None
        applied = await _complete_pending_watch_migrations(
            session, snap=snap_fresh, actor=actor, principal=principal
        )

    return {
        "ok": True,
        "deduplicated": False,
        "idempotent_replay": False,
        "snapshot_id": snap_id,
        "snapshot_version": next_snap_ver,
        "workspace_revision": expected_revision + 1,
        "status": "committed",
        "applied_summary": applied,
    }


async def rollback_publish_snapshot(
    session: AsyncSession,
    *,
    workspace_id: str,
    target_snapshot_version: int,
    expected_revision: int,
    request_id: str,
    actor: str,
    principal: Any = None,
    reason: str = "",
) -> dict[str, Any]:
    """Safely roll back a committed publish snapshot by restoring `previous_live_state` & minting a new rollback snapshot."""
    actor_role = ensure_can_publish_modeling(principal)
    ws = await session.get(ModelingWorkspace, workspace_id)
    if ws is None:
        raise ValueError(f"找不到建模工作区「{workspace_id}」")
    if ws.revision != expected_revision:
        raise MonitoringConflictError("工作区修订号冲突，请刷新后重试回退", code="revision_conflict", current_revision=ws.revision)

    target_snap = (
        await session.execute(
            select(ModelingPublishSnapshot).where(
                ModelingPublishSnapshot.workspace_id == workspace_id,
                ModelingPublishSnapshot.snapshot_version == target_snapshot_version,
            )
        )
    ).scalar_one_or_none()
    if target_snap is None:
        raise ValueError(f"找不到发布快照 v{target_snapshot_version}")

    prev_live = dict(target_snap.previous_live_state or {})
    created_m_meta = dict(prev_live.get("created_metrics_meta") or {})
    updated_m_meta = dict(prev_live.get("updated_metrics_meta") or {})
    created_e_meta = dict(prev_live.get("created_entities_meta") or {})
    updated_e_meta = dict(prev_live.get("updated_entities_meta") or {})

    # Atomic Pre-Validation: verify object identity, workspace ownership & current version BEFORE mutating anything!
    for mkey, snap_m in (prev_live.get("metrics") or {}).items():
        try:
            live_m = await get_metric(session, mkey)
        except MetricNotFound:
            continue
        meta = updated_m_meta.get(mkey) or {}
        if meta.get("id") and live_m.id != meta["id"]:
            raise MonitoringConflictError(
                f"指标「{mkey}」的对象身份已变更，已安全拒绝回退以防影响其他工作区。",
                code="rollback_identity_conflict",
                current_revision=ws.revision,
            )
        if live_m.owner_workspace_id is not None and live_m.owner_workspace_id != workspace_id and not meta.get("shared_upgrade"):
            raise MonitoringConflictError(
                f"指标「{mkey}」当前归属工作区 {live_m.owner_workspace_id}，禁止由工作区 {workspace_id} 回退覆盖。",
                code="rollback_ownership_conflict",
                current_revision=ws.revision,
            )
        if meta.get("version_after") is not None and int(live_m.version or 1) != int(meta["version_after"]):
            raise MonitoringConflictError(
                f"指标「{mkey}」已发生后续更新（快照版本 v{meta['version_after']}，现网版本 v{live_m.version}），请先回退更新的发布快照。",
                code="rollback_version_conflict",
                current_revision=ws.revision,
            )

    for mkey in prev_live.get("created_metric_keys") or []:
        try:
            live_m = await get_metric(session, mkey)
        except MetricNotFound:
            continue
        meta = created_m_meta.get(mkey) or {}
        if meta.get("id") and live_m.id != meta["id"]:
            raise MonitoringConflictError(
                f"指标「{mkey}」的对象身份与快照记录不一致，已拒绝停用。",
                code="rollback_identity_conflict",
                current_revision=ws.revision,
            )
        if live_m.owner_workspace_id is not None and live_m.owner_workspace_id != workspace_id:
            raise MonitoringConflictError(
                f"指标「{mkey}」现归属工作区 {live_m.owner_workspace_id}，禁止由工作区 {workspace_id} 停用。",
                code="rollback_ownership_conflict",
                current_revision=ws.revision,
            )
        if meta.get("version_after") is not None and int(live_m.version or 1) != int(meta["version_after"]):
            raise MonitoringConflictError(
                f"指标「{mkey}」在快照 v{target_snapshot_version} 之后已升版至 v{live_m.version}，请先回退最新快照再执行本次回退。",
                code="rollback_version_conflict",
                current_revision=ws.revision,
            )

    for ekey, snap_e in (prev_live.get("entities") or {}).items():
        live_e = (
            await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == ekey))
        ).scalar_one_or_none()
        if live_e is None:
            continue
        meta = updated_e_meta.get(ekey) or {}
        if meta.get("id") and live_e.id != meta["id"]:
            raise MonitoringConflictError(
                f"业务实体「{ekey}」对象身份已变更，已安全拒绝回退。",
                code="rollback_identity_conflict",
                current_revision=ws.revision,
            )
        if live_e.owner_workspace_id is not None and live_e.owner_workspace_id != workspace_id and not meta.get("shared_upgrade"):
            raise MonitoringConflictError(
                f"业务实体「{ekey}」归属工作区 {live_e.owner_workspace_id}，禁止跨空间回退覆盖。",
                code="rollback_ownership_conflict",
                current_revision=ws.revision,
            )
        if meta.get("version_after") is not None and int(live_e.version or 1) != int(meta["version_after"]):
            raise MonitoringConflictError(
                f"业务实体「{ekey}」在快照 v{target_snapshot_version} 之后已更新至 v{live_e.version}，请先回退最新快照。",
                code="rollback_version_conflict",
                current_revision=ws.revision,
            )

    for ekey in prev_live.get("created_entity_keys") or []:
        live_e = (
            await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == ekey))
        ).scalar_one_or_none()
        if live_e is None:
            continue
        meta = created_e_meta.get(ekey) or {}
        if live_e.owner_workspace_id is not None and live_e.owner_workspace_id != workspace_id:
            raise MonitoringConflictError(
                f"业务实体「{ekey}」归属其他工作区，禁止由本工作区回退。",
                code="rollback_ownership_conflict",
                current_revision=ws.revision,
            )
        if meta.get("version_after") is not None and int(live_e.version or 1) != int(meta["version_after"]):
            raise MonitoringConflictError(
                f"业务实体「{ekey}」已升版至 v{live_e.version}，请先回退最新快照。",
                code="rollback_version_conflict",
                current_revision=ws.revision,
            )

    # A use created after publication is outside this snapshot's rollback. Only
    # dependencies restored together in this transaction can be removed safely.
    created = set(prev_live.get("created_metric_keys") or [])
    changed = created | set(prev_live.get("metrics") or {})
    if changed:
        live_rows = list(await session.scalars(select(SemanticMetric).where(SemanticMetric.key.in_(changed))))
        reverting = {m.id for m in live_rows}
        migrated = (target_snap.applied_summary or {}).get("watches_migrated") or []
        untouched = set((target_snap.applied_summary or {}).get("watches_untouched") or [])
        for key, usage in (await metric_consumers(session, live_rows)).items():
            restored = {item["watch_id"] for item in migrated if item.get("previous_version") and item.get("metric_key") == key}
            if key not in created:
                restored.update(untouched)
            if usage.plans or usage.watches.keys() - restored or usage.metrics.keys() - reverting:
                raise MonitoringConflictError(
                    f"指标「{key}」仍被监控、归因方案或其他指标引用，请先迁移引用再回退。",
                    code="rollback_metric_in_use", current_revision=ws.revision,
                )

    restored_metrics: list[str] = []
    disabled_metrics: list[str] = []
    restored_entities: list[str] = []
    deactivated_entity_bindings: list[str] = []

    # 1. Restore updated metrics to their exact pre-publish definition
    for mkey, snap_m in (prev_live.get("metrics") or {}).items():
        try:
            live_m = await get_metric(session, mkey)
        except MetricNotFound:
            continue
        await update_published_metric(
            session,
            live_m,
            {k: v for k, v in snap_m.items() if k != "version"},
            actor=actor,
        )
        restored_metrics.append(mkey)

    # 2. Safely disable metrics newly created in that snapshot (never hard-delete so historical runs stay traceable!)
    for mkey in prev_live.get("created_metric_keys") or []:
        try:
            live_m = await get_metric(session, mkey)
            await update_published_metric(session, live_m, {"status": "disabled"}, actor=actor)
            disabled_metrics.append(mkey)
        except MetricNotFound:
            continue

    # 3. Restore updated entities & safely deactivate newly created entities' workspace-owned event bindings
    for ekey, snap_e in (prev_live.get("entities") or {}).items():
        live_e = (
            await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == ekey))
        ).scalar_one_or_none()
        if live_e is not None:
            await update_entity(
                session,
                live_e.id,
                {k: v for k, v in snap_e.items() if k != "version"},
                actor=actor,
            )
            restored_entities.append(ekey)

    for ekey in prev_live.get("created_entity_keys") or []:
        live_e = (
            await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == ekey))
        ).scalar_one_or_none()
        if live_e is not None and live_e.event_bindings:
            next_ebs = []
            changed_eb = False
            for eb in live_e.event_bindings:
                if isinstance(eb, Mapping):
                    eb_c = copy.deepcopy(dict(eb))
                    if eb_c.get("owner_workspace_id") in (workspace_id, None):
                        eb_c["status"] = "rejected"
                        changed_eb = True
                    next_ebs.append(eb_c)
            if changed_eb:
                await update_entity(session, live_e.id, {"event_bindings": next_ebs}, actor=actor)
                deactivated_entity_bindings.append(ekey)

    # 4. Roll back any watches that were migrated in that snapshot (mint rollback WatchVersion AND re-activate!)
    from app.monitoring.store import transition_watch_state

    rolled_back_watches: list[dict[str, Any]] = []
    for wm in (target_snap.applied_summary or {}).get("watches_migrated") or []:
        wid = wm.get("watch_id")
        pver = wm.get("previous_version")
        w = await session.get(MetricWatch, wid) if wid else None
        if w is not None and pver:
            w_id = w.id
            w_rev = int(w.revision)
            w_state = str(w.state)
            rb = await rollback_watch_version(
                session,
                watch_id=w_id,
                expected_revision=w_rev,
                target_version=int(pver),
                actor=actor,
                reason=reason.strip() or f"跟随建模快照 v{target_snapshot_version} 回退",
                principal=principal,
                _model_rollback=frozenset(restored_metrics),
            )
            rb_ver_num = int(rb["version"])
            if w_state in ("shadow", "active"):
                next_w_rev = int(rb.get("watch_revision") or (w_rev + 1))
                await transition_watch_state(
                    session,
                    watch_id=w_id,
                    expected_revision=next_w_rev,
                    target_state=w_state,
                    version=rb_ver_num,
                    reason=f"跟随建模快照 v{target_snapshot_version} 切换回原版本",
                    principal=principal,
                    _defer_commit=True,
                )
            rolled_back_watches.append({"watch_id": w_id, "new_version": rb_ver_num, "restored_from": pver})

    next_ver = int(ws.active_snapshot_version or 0) + 1
    rb_snap = ModelingPublishSnapshot(
        id=new_id(),
        workspace_id=workspace_id,
        snapshot_version=next_ver,
        action="rollback",
        request_id=(request_id or f"rb:{workspace_id}:{target_snapshot_version}:{new_id()[:8]}")[:128],
        status="committed",
        selected_candidate_keys=list(target_snap.selected_candidate_keys or []),
        previous_live_state={},
        applied_summary={
            "restored_metrics": restored_metrics,
            "disabled_metrics": disabled_metrics,
            "restored_entities": restored_entities,
            "rolled_back_watches": rolled_back_watches,
        },
        rolled_back_from_version=target_snapshot_version,
        reason=reason.strip() or f"安全回退发布快照 v{target_snapshot_version}",
        actor=actor,
        actor_role=actor_role,
    )
    target_snap.status = "rolled_back"
    ws.active_snapshot_version = next_ver
    ws.revision = expected_revision + 1
    ws.updated_at = utcnow()
    session.add(rb_snap)
    await session.commit()

    return {
        "ok": True,
        "action": "rollback",
        "snapshot_id": rb_snap.id,
        "snapshot_version": next_ver,
        "rolled_back_from_version": target_snapshot_version,
        "workspace_revision": ws.revision,
        "applied_summary": rb_snap.applied_summary,
    }


def _check_draft_rule(rule: Mapping[str, Any], percent: bool) -> None:
    """Reject explicit invalid user input before the monitoring policy applies legacy defaults."""
    if "direction" in rule and rule["direction"] not in ("up", "down", "both"):
        raise MonitoringValidationError("请选择上升、下降或双向变化。", code="invalid_rule_direction")
    if "change_unit" in rule and rule["change_unit"] not in ("pp", "pct", "abs"):
        raise MonitoringValidationError("请明确变化单位。", code="invalid_change_unit")
    if not percent and (rule.get("change_unit") == "pp" or any(k in rule for k in ("drop_pp", "rise_pp", "recover_pp"))):
        raise MonitoringValidationError("只有百分数指标才可按百分点比较。", code="invalid_change_unit")
    for key in ("consecutive", "recover_periods"):
        if key in rule and not re.fullmatch(r"(?:[1-9]|[12][0-9]|30)", str(rule[key])):
            raise MonitoringValidationError("连续异常和恢复期数都应填写 1 至 30 的整数。", code="invalid_period_count")
    for key in ("threshold_delta", "drop_pp", "rise_pp", "drop_pct", "rise_pct", "recover_abs", "recover_pp", "recover_pct"):
        if key not in rule:
            continue
        try:
            value = float(str(rule[key]))
        except (TypeError, ValueError, OverflowError):
            value = math.nan
        if not math.isfinite(value) or value < 0 or (value == 0 and not key.startswith("recover_")):
            raise MonitoringValidationError("变化阈值须为正数，恢复阈值须为非负数。", code="invalid_watch_threshold")


async def create_watch_draft_from_modeling(
    session: AsyncSession,
    *,
    workspace_id: str,
    candidate_key: str,
    name: str,
    scope: Mapping[str, Any] | None = None,
    explicit_all_scope: bool = False,
    monitoring_target: Mapping[str, Any] | None = None,
    rule: Mapping[str, Any] | None = None,
    baseline: Mapping[str, Any] | None = None,
    schedule: Mapping[str, Any] | None = None,
    actor: str = "modeling_user",
    principal: Any = None,
) -> dict[str, Any]:
    """Generate a `draft` MetricWatch directly from a verified published modeling candidate (NEVER auto-activates!)."""
    from app.modeling.analyzer import normalize_business_settings

    ws = await session.get(ModelingWorkspace, workspace_id)
    if ws is None:
        raise ValueError(f"找不到建模工作区「{workspace_id}」")
    if not (ws.source_ids or []):
        raise MonitoringValidationError("当前工作区未关联任何可用数据源，禁止生成监控草稿", code="no_datasource_linked")

    cand = (
        await session.execute(
            select(ModelingCandidate).where(
                ModelingCandidate.workspace_id == workspace_id,
                ModelingCandidate.kind == "metric",
                ModelingCandidate.candidate_key == candidate_key,
            )
        )
    ).scalar_one_or_none()
    if cand is None:
        raise ValueError(f"找不到指标候选「{candidate_key}」")
    if cand.blocks_formal_alert or cand.verification_status != "verified":
        raise MonitoringValidationError("尚未通过独立对账核验或对账失败的关键指标不可用于生成正式监控任务", code="metric_verification_failed")
    unmapped_rules = [str(x).strip() for x in ((cand.payload or {}).get("unmapped_rules") or []) if str(x).strip()]
    if unmapped_rules:
        raise MonitoringValidationError(
            f"指标「{cand.label}」存在未完成物理映射的已确认业务规则（{'；'.join(unmapped_rules[:2])}），禁止生成正式监控任务",
            code="unmapped_business_rule",
        )
    ws_docs = list(
        (
            await session.execute(
                select(ModelingSourceDoc).where(ModelingSourceDoc.workspace_id == workspace_id)
            )
        ).scalars().all()
    )
    src_binding = await compute_workspace_source_binding_digest(session, ws)
    tech = dict((cand.payload or {}).get("technical") or {})
    cand_src_id = str(tech.get("source_id") or "").strip()
    if not cand_src_id or cand_src_id not in set(src_binding["source_ids"]):
        raise MonitoringValidationError(
            "候选指标仍指向已解绑或旧数据源，请重新对账核验后再生成监控草稿",
            code="datasource_binding_mismatch",
        )
    if str((cand.verification_report or {}).get("input_hash") or "") != compute_candidate_verification_hash(
        cand, ws_docs, workspace=ws, source_binding=src_binding
    ):
        raise MonitoringValidationError("候选指标、数据源绑定或参考资料在最近一次对账后已变更，请重新试算核验后再生成监控", code="verification_stale")

    metric_key = str(cand.target_ref or tech.get("key") or cand.candidate_key)
    eff_scope = dict(scope or {})
    if not eff_scope and not explicit_all_scope:
        raise MonitoringValidationError("请明确选择业务范围，或显式勾选全量范围后再生成监控草稿", code="explicit_scope_required")

    # Inherit workspace timezone, business calendar, shift cutoff, non_working_days & non_working_dates!
    ws_bs = normalize_business_settings((ws.last_analysis_summary or {}).get("business_settings"))
    eff_tz = str(ws_bs.get("timezone") or "Asia/Shanghai")
    eff_cal_ref = str(ws_bs.get("calendar_ref") or "standard_daily")
    eff_nwd = list(ws_bs.get("non_working_days") or [])
    eff_nw_dates = list(ws_bs.get("non_working_dates") or [])
    eff_cutoff = int(ws_bs.get("business_day_cutoff_hour") or 0)
    eff_shift = str(ws_bs.get("shift_mode") or "none")
    skip_weekends = eff_cal_ref == "workdays_mon_fri" or {"sat", "sun"}.issubset({d.lower() for d in eff_nwd})
    eff_cal_tags = {dt_s: "non_working_day" for dt_s in eff_nw_dates}

    percent = "%" in str((cand.payload or {}).get("unit") or "")
    grain = (cand.payload or {}).get("default_time_grain") or "day"
    if rule is not None:
        _check_draft_rule(rule, percent)
    merged_rule = dict(rule if rule is not None else {
        "direction": "down", "consecutive": 2, "recover_periods": 2,
        **({"change_unit": "pp", "drop_pp": 3.0, "recover_pp": 1.0} if percent else
           {"change_unit": "abs", "threshold_delta": 3.0, "recover_abs": 1.0}),
    })
    merged_rule.setdefault("skip_weekends", skip_weekends)
    merged_rule.setdefault("non_working_days", eff_nwd)
    merged_rule.setdefault("non_working_dates", eff_nw_dates)
    merged_rule.setdefault("skip_calendar_tags", ["non_working_day", "holiday", "planned_shutdown"])
    merged_rule.setdefault("business_day_cutoff_hour", eff_cutoff)
    merged_rule.setdefault("shift_mode", eff_shift)

    default_fire_hour = eff_cutoff if eff_cutoff > 0 else 8
    merged_sched = dict(schedule or {"cron": settled_cron(grain, default_fire_hour), "on_data_update": False})
    merged_sched.setdefault("timezone", eff_tz)

    draft_cfg: dict[str, Any] = {
        "metric_key": metric_key,
        "grain": str((cand.payload or {}).get("default_time_grain") or "day"),
        "timezone": eff_tz,
        "calendar_ref": eff_cal_ref,
        "calendar_tags": eff_cal_tags,
        "scope": eff_scope,
        "explicit_all_scope": explicit_all_scope,
        "monitoring_target": dict(monitoring_target or {"mode": "overall", "split_by": []}),
        "baseline": dict(baseline or {"kind": "same_weekday_prev_week" if grain == "day" else "previous_period"}),
        "rule": merged_rule,
        "budget": {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 3, "investigation_mode": "ai_assisted"},
        "schedule": merged_sched,
        "notifications": [],
        "require_verified_trust": bool(tech.get("reconcile_spec")),
    }
    if isinstance(tech.get("reconcile_spec"), Mapping):
        draft_cfg["reconcile_spec"] = dict(tech["reconcile_spec"])

    watch = await create_watch(
        session,
        name=name.strip() or f"{cand.label} 持续追踪",
        metric_key=metric_key,
        owner=actor,
        description="由业务建模工作区生成（仍处于草稿态，已保存 v1 配置快照可供立即执行历史回放，未启用调度或通知）",
        draft_config=draft_cfg,
        principal=principal,
    )
    # Persist immutable v1 snapshot immediately so users can run 60-day historical replay right away,
    # while watch remains strictly in `draft` state (`auto_activated=False`, `notifications_enabled=False`)!
    ver_res = await create_watch_version(
        session,
        watch_id=watch["id"],
        expected_revision=int(watch["revision"]),
        actor=actor,
        config=None,
        principal=principal,
    )
    w_fresh = await session.get(MetricWatch, watch["id"])
    watch_out = dict(watch)
    if w_fresh is not None:
        watch_out["revision"] = int(w_fresh.revision)
        watch_out["active_version"] = w_fresh.active_version
        watch_out["state"] = w_fresh.state
    return {"ok": True, "watch": watch_out, "version": ver_res.get("version"), "auto_activated": False, "notifications_enabled": False}
