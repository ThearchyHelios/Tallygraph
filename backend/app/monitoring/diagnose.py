"""Chat-independent, explicit-principal autonomous attribution & diagnosis orchestrator.

Modularized into focused responsibilities:
- `app.monitoring.quality` + `reconcile`: trusted calculation, SQL-risk corroboration & quality gates
- `app.monitoring.drilldown`: L1 closed-form factor verification & L2 unlocked dimension drill-downs
- `app.monitoring.claims`: Four-tier conclusions, 5-field Fact Card & deterministic Claim Guard
- `app.monitoring.diagnose`: Orchestrator, explicit-principal authorization & sealed Run/Artifact lifecycle
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

import app.harness  # noqa: F401
from app.cluster.workloads import admit
from app.data.engine import QueryLimits, run_query
from app.data.request_budget import SourceRequestLimitExceeded
from app.data.entities import SourceCode, list_entities
from app.data.semantic_metrics import (
    MetricNotFound,
    authorized_metric_source_ids,
    compile_metric_sql,
    get_metric,
)
from app.db.models_metrics import SemanticMetric
from app.monitoring.budget import DiagnosisLedger, InvestigationBudget
from app.monitoring.check_sheet import build_diagnosis_check_sheet
from app.monitoring.claims import (
    _build_four_tier_conclusions,
    _r2,
    _r4,
    _render_fact_card_markdown,
    _sign_dir,
    collect_allowed_ground_truth_numbers,
    validate_narrative_claims,
)
from app.monitoring.narrative import project_proposal
from app.semantics.execution import RECEIPT, MetricBinding, MetricUnavailable, execution_access, live_metrics, require_source
from app.semantics.identity import fingerprint
from app.semantics.publication import check_calendars, published_context as published_watch_context, published_contexts
from app.monitoring.ai_runtime import generate_ai_assisted_narrative, resolve_monitoring_llm
from app.providers.usage import Meter
from app.monitoring.drilldown import (
    _ratio_drilldown_via_spec,
    resolve_diagnosis_scope,
    run_dimension_drilldowns,
    verify_factor_decomposition,
)
from app.monitoring.quality import (
    DEFAULT_TOLERANCE_PP,
    ReconciliationReport,
    ReconciliationSpec,
    _parse_period_span,
    snapshot_metric_definition,
)
from app.monitoring.reconcile import reconcile_metric_periods

__all__ = [
    "DiagnosisRequest",
    "audit_potentially_affected_reports",
    "authorize_diagnosis_access",
    "execute_metric_diagnosis",
    "reevaluate_diagnosis_report",
    "resolve_diagnosis_scope",
    "run_dimension_drilldowns",
    "validate_narrative_claims",
    "verify_factor_decomposition",
]


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class DiagnosisRequest:
    """Explicit-principal request for a single-shot check or autonomous diagnosis."""

    metric_key: str
    base_period: str | None = None
    target_period: str | None = None
    scope: dict[str, Any] = field(default_factory=dict)
    mode: Literal["check", "diagnose"] = "diagnose"
    time_grain: str | None = None
    timezone: str = "Asia/Shanghai"
    as_of_date: date | str | None = None
    force_drill: bool = False
    #: Internal trusted gate passed by automated watch runner when watch policy already breached
    trusted_watch_gate: dict[str, Any] | None = None
    max_object_hops: int = 2
    allow_proposed: bool = False
    tolerance_pp: Decimal = DEFAULT_TOLERANCE_PP
    expected_values: dict[str, Any] | None = None
    expected_source: str = ""
    reference_metric_key: str | None = None
    reconcile_spec: ReconciliationSpec | Mapping[str, Any] | None = None
    calendar_tags: dict[str, str] | None = None
    base_definition_hash: str | None = None
    require_verified_trust: bool = False
    # A pinned calendar, even if empty, also pins the absence of a verification spec.
    frozen_calendar: dict[str, Any] | None = None
    #: Optional frozen event-window & object-scope policy (pinned on MetricWatchVersion or historical re-eval)
    frozen_event_policy: dict[str, Any] | None = None
    frozen_event_policy_meta: dict[str, Any] | None = None
    #: Preserve original reconcile_spec_source label & block when historical verification context cannot be recovered
    reconcile_spec_source_override: str | None = None
    unrecoverable_verification_note: str | None = None
    principal: Any = None
    origin_kind: str = "monitoring_check"
    session_id: str | None = None
    turn_id: str | None = None
    question: str | None = None
    strict_scope_keys: bool = True
    narrative_fn: Callable[[dict[str, Any]], Awaitable[str] | str] | None = None
    #: Optional autonomous investigation options (`enabled`, `budget`, `planner_fn`)
    investigation_config: dict[str, Any] | None = None
    # For an answer handoff, compare the sealed selection again after admission.
    expected_binding: dict[str, Any] | None = None
    # Labels from the sealed answer. Only these names should appear in a reader's report.
    business_scope: dict[str, str] | None = None
    answer_scope_ref: str | None = None


def _answer_codes(metric, source, entities, names):
    """Seal the correspondence without putting private source codes in the public report."""
    codes = dict(names)
    if codes:
        _, matches = compile_metric_sql(metric, source=source, entities=entities, filters=names, local_filter_codes=True)
        codes.update({m["dimension"]: m["resolved_code"] for m in matches})
    columns = {d["key"]: d["column"] for d in metric.dimensions or () if d.get("key") in codes}
    ref = fingerprint(dict(metric=metric.id, source=source.id, columns=columns, codes=codes))
    return {k: SourceCode(v, source.name) for k, v in codes.items()}, ref


async def authorize_diagnosis_access(
    session: AsyncSession,
    *,
    metric: SemanticMetric,
    principal: Any,
    require_explicit_when_auth_on: bool = True,
) -> tuple[str, bool, set[str] | None]:
    """Enforce explicit-principal authorization on the root metric and derive permitted source IDs."""
    access = await execution_access(session, principal, require_explicit=require_explicit_when_auth_on,
                                    source_grants=authorized_metric_source_ids)
    require_source(metric, access[2])
    return access


async def execute_metric_diagnosis(
    session: AsyncSession,
    req: DiagnosisRequest,
) -> dict[str, Any]:
    """Execute the full single-shot check or autonomous attribution and seal an auditable Run."""
    async with admit("check" if req.mode == "check" else "diagnosis"):
        return await _diagnose(session, req)


async def _diagnose(session: AsyncSession, req: DiagnosisRequest) -> dict[str, Any]:
    from agentlab_harness.agent import _render_governed_attribution_draft
    from agentlab_harness.attribution import HISTORY_PERIODS, run_autonomous_attribution
    from agentlab_harness.config import load_config
    from agentlab_harness.diagnostics import diagnose_response
    from agentlab_harness.snapshot import persist_and_seal_harness_run
    from agentlab_harness.tool import HarnessToolContext
    from app.core.artifact_store import put_json
    from app.semantics.directory import metric_references

    # Start one clock before loading the definition and authorization context.
    inv_cfg_raw = dict(req.investigation_config or {}) if isinstance(req.investigation_config, Mapping) else {}
    inv_budget_cfg = dict(inv_cfg_raw.get("budget") or {}) if isinstance(inv_cfg_raw.get("budget"), Mapping) else {}
    budget = InvestigationBudget.from_mapping(inv_budget_cfg)
    ledger = DiagnosisLedger(budget, enabled=bool(inv_cfg_raw.get("enabled") or inv_budget_cfg))
    inv_mode = str(inv_cfg_raw.get("mode") or inv_budget_cfg.get("investigation_mode") or "deterministic").strip().lower()
    if inv_mode not in ("deterministic", "ai_assisted", "autonomous") or budget.max_llm_calls == 0:
        inv_mode = "deterministic"

    actor_label, is_restricted, permitted_source_ids = await execution_access(
        session, req.principal, require_explicit=req.origin_kind != "chat_turn",
        source_grants=authorized_metric_source_ids,
    )
    keys = [req.metric_key]
    if req.reference_metric_key:
        keys.append(req.reference_metric_key)
    bindings = await live_metrics(session, keys, permitted_source_ids=permitted_source_ids)
    root = bindings[req.metric_key]
    metric, source = root.metric, root.source
    reference = bindings.get(req.reference_metric_key)
    ref_metric = reference.metric if reference else None
    ref_source = reference.source if reference else None

    eff_scope, scope_label = resolve_diagnosis_scope(
        metric,
        source_name=source.name,
        dialect=source.kind,
        raw_scope=req.scope,
        strict=req.strict_scope_keys,
    )
    eff_grain = (req.time_grain or metric.default_time_grain or "day").strip().lower()
    if eff_grain in ("", "none", "hour", "year"):
        eff_grain = "day"

    all_entities = await list_entities(session)
    published = (
        await published_watch_context(session, metric)
        if req.frozen_calendar is None
        else {"calendar_ref": req.frozen_calendar.get("calendar_ref"), "rule": req.frozen_calendar.get("rule"),
              "timezone": req.timezone}
    )
    refs = await metric_references(session, [metric])
    verified = replace(root, definition_ref=refs[metric.key], context=published).receipt()
    if req.expected_binding is not None and req.expected_binding != verified:
        raise MetricUnavailable("原口径、业务日历或数据来源已变化，请重新问数后再分析。")
    # Receipt-bound answers use a half-open end for text dates that may include times.
    include_text_timestamps = req.expected_binding is not None or req.answer_scope_ref is not None
    shown_scope = eff_scope
    answer_scope_ref = None
    if req.business_scope is not None or req.answer_scope_ref is not None:
        from agentlab_harness.attribution.diagnostics import format_scope_label

        if req.business_scope is not None:
            if req.expected_binding is None:
                raise MetricUnavailable("无法核对原问数的口径。")
            shown_scope = req.business_scope
        if eff_scope != req.scope or set(eff_scope) != set(shown_scope):
            raise MetricUnavailable("归因范围与本次问数不一致，请重新核对。")
        scope_label = format_scope_label(metric, shown_scope)
        eff_scope, answer_scope_ref = _answer_codes(metric, source, all_entities, shown_scope)
        if ((req.business_scope is not None and eff_scope != req.scope)
                or (req.answer_scope_ref is not None and answer_scope_ref != req.answer_scope_ref)):
            raise MetricUnavailable("筛选对象已变化，请重新问数后再分析。")
    if req.origin_kind == "chat_turn" and req.frozen_calendar is None:
        req = replace(req, timezone=published.get("timezone", req.timezone))
    calendar_tags = req.calendar_tags if req.calendar_tags is not None else published.get("calendar_tags")
    spec_obj: ReconciliationSpec | None = None
    reconcile_spec_source = "none"
    if isinstance(req.reconcile_spec, ReconciliationSpec):
        spec_obj = req.reconcile_spec
        reconcile_spec_source = req.reconcile_spec_source_override or "request"
    elif isinstance(req.reconcile_spec, Mapping) and req.reconcile_spec.get("fact_table"):
        spec_obj = ReconciliationSpec.from_mapping(req.reconcile_spec)
        reconcile_spec_source = req.reconcile_spec_source_override or "request"
    elif published.get("reconcile_spec"):
        spec_obj = ReconciliationSpec.from_mapping(published["reconcile_spec"])
        reconcile_spec_source = "published_model"

    if ref_metric:
        check_calendars([published, await published_watch_context(session, ref_metric)])

    cfg, _, _ = load_config()
    eff_mode = "explore" if req.allow_proposed else "governed"
    as_of_utc = _utc_iso()
    run_id = uuid.uuid4().hex
    eff_session_id = req.session_id or f"monitoring_{run_id[:12]}"
    eff_turn_id = req.turn_id or f"check_{run_id[:12]}"
    ctx = HarnessToolContext(
        session_id=eff_session_id,
        turn_id=eff_turn_id,
        run_id=run_id,
        mode=eff_mode,
        config=cfg,
        interactive_permissions=False,
    )

    # -----------------------------------------------------------------------
    # Steps 1 & 2: Reconciliation & Data Quality Gate
    # -----------------------------------------------------------------------
    diag_meter = Meter()
    reconciliation: ReconciliationReport | None = None
    if req.base_period and req.target_period:
        try:
            reconciliation = await ledger.run(
                "reconciliation", reconcile_metric_periods,
                session,
                metric=metric,
                include_text_timestamps=include_text_timestamps,
                source=source,
                base_period=req.base_period,
                target_period=req.target_period,
                scope=eff_scope,
                time_grain=eff_grain,
                timezone_name=req.timezone,
                as_of_date=req.as_of_date,
                tolerance_pp=req.tolerance_pp,
                expected_values=req.expected_values,
                expected_source=req.expected_source,
                reference_metric=ref_metric,
                reference_source=ref_source,
                reconcile_spec=spec_obj,
                calendar_tags=calendar_tags,
                base_definition_hash=req.base_definition_hash,
                entities=all_entities,
            )
        except SourceRequestLimitExceeded:
            # Partial probes cannot establish trust or a business failure.
            reconciliation = None

    blocked_by_trust = bool(
        reconciliation is not None
        and req.require_verified_trust
        and reconciliation.trust_level != "verified_trusted"
    )
    blocked_by_unrecoverable_ctx = bool(req.unrecoverable_verification_note)
    should_stop_early = reconciliation is not None and (
        reconciliation.blocks_attribution or blocked_by_trust or blocked_by_unrecoverable_ctx or req.mode == "check"
    )
    verification_context_snap: dict[str, Any] = {
        RECEIPT: verified,
        "schema_version": 1,
        "mode": req.mode,
        "reconcile_spec_source": reconcile_spec_source,
        "reconcile_spec": spec_obj.to_dict() if spec_obj is not None else None,
        "require_verified_trust": bool(req.require_verified_trust),
        "tolerance_pp": str(req.tolerance_pp),
        "expected_values": (
            {str(k): str(v) for k, v in req.expected_values.items() if v is not None and str(v).strip() != ""}
            if isinstance(req.expected_values, Mapping)
            else None
        ),
        "expected_source": str(req.expected_source or ""),
        "calendar_tags": dict(calendar_tags) if calendar_tags else None,
        "calendar_ref": published.get("calendar_ref"),
        "calendar_rule": published.get("rule"),
        "source_id": metric.source_id,
        "as_of_date": str(req.as_of_date) if req.as_of_date is not None else None,
        "timezone": str(req.timezone or "Asia/Shanghai"),
        "time_grain": eff_grain,
        "reference_metric_key": req.reference_metric_key,
        "base_definition_hash": req.base_definition_hash,
        "metric_version": (
            reconciliation.definition_snapshot.metric_version
            if reconciliation is not None
            else int(getattr(metric, "version", 1) or 1)
        ),
        "definition_hash": (
            reconciliation.definition_snapshot.definition_hash
            if reconciliation is not None
            else ""
        ),
        "scope": dict(shown_scope),
        **({"answer_scope_ref": answer_scope_ref} if answer_scope_ref else {}),
        "published_workspace_id": str(getattr(metric, "owner_workspace_id", "") or "") or None,
        "published_candidate_ref": metric.key if reconcile_spec_source == "published_model" else None,
    }

    async def finish_report(report: dict[str, Any]) -> dict[str, Any]:
        from app.monitoring.fact_bundle import seal_facts

        from app.monitoring.claim_policy import present

        if answer_scope_ref and report.get("reconciliation"):
            report["reconciliation"]["scope"] = dict(shown_scope)
        bundle = await seal_facts(
            session, report, tool_context=ctx, gate=req.trusted_watch_gate or {}, actor=actor_label,
            as_of_utc=as_of_utc, budget=ledger.snapshot(ctx.evidence_catalog)["budget"] if ledger.enabled else None,
            reference_source=ref_source, principal=req.principal,
        )
        present(report, bundle)
        # The reevaluation path publishes only after adding the comparison audit.
        if req.origin_kind != "monitoring_reevaluation":
            report["report_artifact"] = await put_json(
                report, kind="diagnosis_report", run_id=run_id, node_id="agent1",
                meta={"metric_key": metric.key, "status": report["status"], "verdict": report["verdict"]},
            )
        return report

    async def seal_without_attribution() -> dict[str, Any]:
        limited = ledger.refusal
        base_period = reconciliation.base_period if reconciliation else str(req.base_period or "")
        target_period = reconciliation.target_period if reconciliation else str(req.target_period or "")
        definition = (
            reconciliation.definition_snapshot
            if reconciliation is not None
            else snapshot_metric_definition(metric, entities=all_entities, timezone_name=req.timezone)
        )
        is_blocked = bool(limited or (reconciliation and reconciliation.blocks_attribution)
                          or blocked_by_trust or blocked_by_unrecoverable_ctx)
        status_code = "blocked_by_data_quality" if is_blocked else "checked"
        if limited:
            status_code = "budget_limited"
            verdict_code = limited
        elif reconciliation is None:
            raise RuntimeError("缺少核验结果，无法封存检查报告。")
        elif reconciliation.blocks_attribution:
            verdict_code = "blocked_by_data_quality"
        elif blocked_by_unrecoverable_ctx:
            verdict_code = "unrecoverable_verification_context"
        elif blocked_by_trust:
            verdict_code = "blocked_by_unverified_trust"
        else:
            verdict_code = "check_passed_with_warnings" if reconciliation.quality_status == "passed_with_warnings" else "check_passed"
        evidence_refs = [f"reconcile:{run_id[:12]}"] if reconciliation else []
        conclusions, fact_card = _build_four_tier_conclusions(
            metric=metric,
            reconciliation=reconciliation,
            tree=None,
            factor_decomp={"performed": False, "status": "not_run", "closure_verified": False, "factors": []},
            dimension_breakdowns=[],
            l0_baseline_status="not_run",
            unauthorized_skipped=0,
            evidence_refs=evidence_refs,
            restricted=is_restricted,
        )
        note = ""
        if limited:
            limit_label = {
                "budget_source_requests_exhausted": "诊断总请求预算",
                "budget_queries_exhausted": "归因查询预算",
                "budget_timeout": "诊断时间预算",
            }.get(limited, "诊断预算")
            stage = "独立核验" if ledger.stage == "reconciliation" else "归因取证"
            note = f"{limit_label}已用尽，{stage}未完成。尚无法判断是否存在关联事件或业务原因。"
            action = f"请提高{limit_label}后重新执行。"
            conclusions["pending_verification"] = [{
                "kind": "budget_limited",
                "code": limited,
                "status_label": "预算不足",
                "evidence_status": "blocked",
                "claim": note,
                "action": action,
            }]
            fact_card.update(
                evidence_strength=note, next_verification_action=action,
                top_contributor="未完成取证", concentrated_object="未完成取证",
                investigation_stop_reason=limited, investigation_queries_used=ledger.queries_used,
            )
            if reconciliation is None:
                fact_card["anomaly_magnitude"] = "未完成核验"
            # The normal renderer assumes an event search was completed. A
            # budget refusal must never be described as a negative search.
            summary_md = "\n\n".join([
                f"### 指标「{metric.name}」 · 预算不足",
                note,
                *(item["claim"] for item in conclusions["verified_facts"]),
                action,
            ])
        else:
            summary_md = _render_fact_card_markdown(
                metric=metric,
                scope_label=scope_label,
                base_period=base_period,
                target_period=target_period,
                status=status_code,
                conclusions=conclusions,
                fact_card=fact_card,
            )
        rep = diagnose_response(
            raw_text=summary_md,
            evidence_catalog=ctx.evidence_catalog,
            mode="explore",
            sql_reports=ctx.sql_reports,
            masked_columns=ctx.masked_columns,
            run_id=run_id,
            cfg=cfg.diagnostics,
        )
        title_scope = f" · {scope_label}" if scope_label else ""
        seal = await persist_and_seal_harness_run(
            run_id=run_id,
            session_id=eff_session_id,
            turn_id=eff_turn_id,
            title=f"指标核对检查 · {metric.name}{title_scope}",
            mode=eff_mode,
            question=req.question or f"检查指标 {metric.name}（{base_period} → {target_period}）",
            raw_answer=summary_md,
            compiled_markdown=summary_md,
            report_doc=rep.doc,
            tier=rep.tier,
            evidence_catalog=ctx.evidence_catalog,
            diagnostics=[d.to_dict() for d in rep.diagnostics],
            caliber_matches=rep.caliber_matches,
            usage={"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "model": "deterministic/monitoring-check"},
            started_by=actor_label,
            monitoring=True,
        )
        early_base_v = float(reconciliation.base.value) if reconciliation and reconciliation.base.value is not None else None
        early_target_v = float(reconciliation.target.value) if reconciliation and reconciliation.target.value is not None else None
        early_delta_v = (
            float(reconciliation.delta)
            if reconciliation and reconciliation.delta is not None
            else (
                (early_target_v - early_base_v)
                if (early_base_v is not None and early_target_v is not None)
                else None
            )
        )
        early_check_sheet = build_diagnosis_check_sheet(
            metric=metric,
            reconciliation=reconciliation,
            base_period=base_period,
            target_period=target_period,
            base_value=early_base_v,
            target_value=early_target_v,
            tolerance_pp=req.tolerance_pp,
            expected_values=req.expected_values,
            expected_source=req.expected_source,
            scope=shown_scope,
            scope_label=scope_label or "全量口径",
            calendar_tags=calendar_tags,
            blocked_by_trust=blocked_by_trust,
            reconcile_spec_source=reconcile_spec_source,
            unrecoverable_verification_note=req.unrecoverable_verification_note,
        )
        if limited:
            early_check_sheet["attribution_allowed"] = False
            early_check_sheet["failure_reasons"].append({
                "code": limited, "period": None, "category": "budget_limited",
                "message": note, "next_action": fact_card["next_verification_action"],
            })
            if reconciliation is None:
                early_check_sheet.update(
                    status="budget_limited", verification_basis="blocked",
                    observation_only=False, observation_boundary_note=None,
                )
                for period in early_check_sheet["periods"]:
                    period["status"] = "not_checked"
        if req.unrecoverable_verification_note:
            conclusions["pending_verification"].insert(
                0,
                {
                    "kind": "verification_context_unrecoverable",
                    "code": "unrecoverable_verification_context",
                    "status_label": "历史核验条件不可恢复",
                    "evidence_status": "blocked",
                    "claim": req.unrecoverable_verification_note,
                    "action": "请显式选择「按当前已发布规则重评」或重新提交完整复算规则后再归因。",
                },
            )
        fact_card["check_sheet_status"] = early_check_sheet["status"]
        fact_card["observation_only"] = early_check_sheet["observation_only"]
        fact_card["base_value"] = early_check_sheet["period_delta"]["base_value"]
        fact_card["target_value"] = early_check_sheet["period_delta"]["target_value"]
        fact_card["delta"] = early_check_sheet["period_delta"]["delta"]
        fact_card["unit"] = str(getattr(metric, "unit", "") or "")
        fact_card["trust_level"] = early_check_sheet["trust_level"]
        fact_card["failure_reasons"] = [r["message"] for r in early_check_sheet["failure_reasons"]]

        report_payload = {
            "ok": True,
            "mode": req.mode,
            "status": status_code,
            "verdict": verdict_code,
            "diagnosis_run_id": run_id,
            "attribution_run_id": run_id,
            "manifest_hash": seal["manifest_hash"],
            "tier": rep.tier,
            "metric_key": metric.key,
            "metric_name": metric.name,
            "metric_version": definition.metric_version,
            "definition_hash": definition.definition_hash,
            "trust_level": early_check_sheet["trust_level"],
            "independently_verified": early_check_sheet["independently_verified"],
            "scope": shown_scope,
            "scope_label": scope_label or "全量口径",
            "base_period": base_period,
            "target_period": target_period,
            "base_value": _r4(early_base_v) if early_base_v is not None else None,
            "target_value": _r4(early_target_v) if early_target_v is not None else None,
            "delta": _r4(early_delta_v) if early_delta_v is not None else None,
            "unit": str(getattr(metric, "unit", "") or ""),
            "time_grain": eff_grain,
            "timezone": req.timezone,
            "comparison_kind": "blocked" if is_blocked else "reconciliation_only",
            "l0_baseline_status": "not_run",
            "check_sheet": early_check_sheet,
            "verification_context": {**verification_context_snap, "definition_hash": definition.definition_hash},
            "reconciliation": reconciliation.to_dict() if reconciliation else None,
            "attribution_tree": None,
            "factor_decomposition": {"performed": False, "status": "not_run", "closure_verified": False, "factors": []},
            "dimension_breakdowns": [],
            "investigation": (
                ledger.stopped_summary(verdict_code, inv_mode, ctx.evidence_catalog, note)
                if ledger.enabled else None
            ),
            "ai_usage": diag_meter.summary(),
            "conclusions": conclusions,
            "fact_card": fact_card,
            "narrative_mode": "deterministic_fact_card",
            "narrative_guard_violations": [],
            "summary_markdown": summary_md,
            "evidence_refs": evidence_refs,
            "restricted": is_restricted,
        }
        return await finish_report(report_payload)

    if should_stop_early or ledger.refusal:
        return await seal_without_attribution()

    # -----------------------------------------------------------------------
    # Step 3: L0 Anomaly Gate & Harness Four-Step Attribution (L0–L3)
    # -----------------------------------------------------------------------
    try:
        l0_baseline_status = "evaluated"
        has_trusted_gate = bool(req.trusted_watch_gate and req.trusted_watch_gate.get("breached"))
        effective_force_drill = bool(req.force_drill or has_trusted_gate)
        comparison_kind = (
            "watch_rule_triggered"
            if has_trusted_gate
            else ("forced_comparison" if req.force_drill else "baseline_gated")
        )

        # Older reports may be opened after subsequent periods have arrived.
        # Count history through the target only. Reverse comparisons still
        # need the explicitly requested later base in the evidence series.
        target_start, cutoff = _parse_period_span(req.target_period or "", eff_grain)
        base_start, base_end = _parse_period_span(req.base_period or "", eff_grain)
        evidence_end = max(cutoff, base_end) if cutoff and base_end else cutoff
        evidence_start = None
        if answer_scope_ref and target_start and base_start:
            # A chronological LIMIT on a long-lived source otherwise discards both requested rows.
            from app.semantics.windows import history_start

            try:
                evidence_start = history_start(max(target_start, base_start), eff_grain,
                                               days=HISTORY_PERIODS - 1, lookback=HISTORY_PERIODS - 1)
            except (OverflowError, ValueError):
                evidence_start = date.min
        if req.base_period and req.target_period:
            probe_sql, _ = compile_metric_sql(
                metric,
                source=source,
                include_text_timestamps=include_text_timestamps,
                entities=all_entities,
                date_from=evidence_start.isoformat() if evidence_start else None,
                date_to=cutoff.isoformat() if cutoff else None,
                group_by_date=True,
                time_grain=eff_grain,
                filters=eff_scope or None,
                limit=30,
            )
            probe_res = await ledger.run(
                "initial_probe", run_query, source, probe_sql, limits=QueryLimits(timeout_seconds=10, max_rows=30),
            )
            valid_pts = [r for r in (probe_res.rows or []) if r and r[0] is not None and r[-1] is not None]
            if len(valid_pts) < 7:
                l0_baseline_status = "insufficient_history"
                effective_force_drill = True
                if not has_trusted_gate:
                    comparison_kind = "designated_comparison"

        async def validate_inputs(db, ontology):
            # The harness opens its own session after reconciliation. Authorize this exact graph
            # before the first source query, including its auxiliary event and factor sources.
            _, _, refreshed = await execution_access(
                db, req.principal, require_explicit=req.origin_kind != "chat_turn",
                source_grants=authorized_metric_source_ids,
            )
            if refreshed is not None and not set(ontology.sources_by_id).issubset(refreshed):
                raise PermissionError("数据来源授权已变化，请重新核对。")
            current = ontology.metrics_by_key.get(req.metric_key)
            if current is None or current.source_id not in ontology.sources_by_id:
                raise MetricUnavailable("归因口径或数据来源已失效，请重新选择。")
            references = await metric_references(db, [current])
            current_calendar = published if req.frozen_calendar is not None else await published_watch_context(db, current)
            actual = MetricBinding(current, ontology.sources_by_id[current.source_id],
                                   references[current.key], current_calendar)
            if actual.receipt() != verified:
                raise MetricUnavailable("归因口径或数据来源已变化，请重新核对。")
            if answer_scope_ref:
                _, refreshed_scope = _answer_codes(current, actual.source, list(ontology.entities_by_key.values()), shown_scope)
                if refreshed_scope != answer_scope_ref:
                    raise MetricUnavailable("筛选对象已变化，请重新问数后再分析。")
            # The analysis follows two levels of factors. An unauthorized child stays absent.
            visited, pending = {current.key}, {current.key}
            for _ in range(2):
                pending = {
                    link["target_metric_key"] for key in pending for link in ontology.metric_links.get(key, ())
                    if link.get("kind") in {"factor", "upstream_driver"}
                    and link.get("target_metric_key") in ontology.metrics_by_key
                } - visited
                visited.update(pending)
            if len(visited) > 1:
                children = [ontology.metrics_by_key[key] for key in visited if key != current.key]
                calendars = await published_contexts(db, children)
                # A same-source operand with no calendar is queried on its parent's exact dates.
                # A separately published calendar (or a different source) needs an explicit match.
                declared = [calendars[m.key] for m in children if m.source_id != current.source_id
                            or any(k in calendars[m.key] for k in ("timezone", "calendar_ref", "rule"))]
                if declared:
                    check_calendars([current_calendar, *declared])

        factor_queries: dict[tuple[str, str, str], dict[str, float]] = {}
        tree = await ledger.run(
            "attribution", run_autonomous_attribution,
            ctx,
            metric_key=metric.key,
            target_period=req.target_period,
            base_period=req.base_period,
            date_from=evidence_start.isoformat() if evidence_start else None,
            date_to=evidence_end.isoformat() if evidence_end else None,
            time_grain=eff_grain,
            max_object_hops=max(0, min(int(req.max_object_hops), 3, budget.max_hops if ledger.enabled else 3)),
            on_stage=ledger.enter_stage,
            validate_inputs=validate_inputs,
            factor_queries=factor_queries,
            physical_bounds=spec_obj.physical_bounds if spec_obj else None,
            force_drill=effective_force_drill,
            filters=eff_scope or None,
            display_filters=shown_scope if answer_scope_ref else None,
            include_text_timestamps=include_text_timestamps,
            allowed_source_ids=permitted_source_ids,
            respect_partial_halt=(reconciliation is None or req.as_of_date is None),
            frozen_event_policy=req.frozen_event_policy,
            frozen_event_policy_meta=req.frozen_event_policy_meta,
            timezone_name=req.timezone,
            restricted=is_restricted,
        )

        l0 = (tree.get("stages") or {}).get("l0_gate") or {}
        eff_base = str(l0.get("base_period") or req.base_period or "")
        eff_target = str(l0.get("target_period") or req.target_period or "")
        base_val_f = float(l0["base_value"]) if l0.get("base_value") is not None else 0.0
        target_val_f = float(l0["target_value"]) if l0.get("target_value") is not None else 0.0

        def_snap = (
            reconciliation.definition_snapshot
            if reconciliation is not None
            else snapshot_metric_definition(metric, entities=all_entities, timezone_name=req.timezone)
        )

        if l0_baseline_status == "insufficient_history":
            l0["baseline_model_status"] = "insufficient_history"
            l0["comparison_kind"] = comparison_kind
            if tree.get("verdict") == "normal_fluctuation":
                tree["verdict"] = "designated_comparison"

        if has_trusted_gate:
            l0["trusted_watch_gate"] = dict(req.trusted_watch_gate or {})

        # -----------------------------------------------------------------------
        # Steps 4 & 5: Closed-Form L1 Factor Verification, L2 Drill-Down & Optional Autonomous Investigation
        # -----------------------------------------------------------------------
        tree_halted = tree.get("verdict") in ("normal_fluctuation", "partial_target_halted")
        investigation_summary: dict[str, Any] | None = None
        if tree_halted:
            factor_decomp: dict[str, Any] = {
                "performed": False,
                "status": f"halted_{tree.get('verdict')}",
                "closure_verified": False,
                "factors": [],
                "offset_items": [],
                "residual": None,
                "unauthorized_skipped": 0,
            }
            dimension_breakdowns: list[dict[str, Any]] = []
        else:
            factor_decomp = await ledger.run(
                "factor_verification", verify_factor_decomposition,
                session,
                metric=metric,
                include_text_timestamps=include_text_timestamps,
                source=source,
                base_period=eff_base,
                target_period=eff_target,
                base_value=base_val_f,
                target_value=target_val_f,
                scope=eff_scope,
                time_grain=eff_grain,
                entities=all_entities,
                permitted_source_ids=permitted_source_ids,
                allow_proposed=req.allow_proposed,
                factor_queries=factor_queries,
                tolerance_pp=req.tolerance_pp,
            )
            dimension_breakdowns = await ledger.run(
                "dimension_drilldown", run_dimension_drilldowns,
                metric=metric,
                include_text_timestamps=include_text_timestamps,
                source=source,
                base_period=eff_base,
                target_period=eff_target,
                parent_base=base_val_f,
                parent_target=target_val_f,
                scope=eff_scope,
                time_grain=eff_grain,
                entities=all_entities,
                reconcile_spec=spec_obj,
            )
            if inv_cfg_raw.get("enabled"):
                from app.monitoring.investigator import run_autonomous_investigation

                investigation_summary = await run_autonomous_investigation(
                    session,
                    metric=metric,
                    source=source,
                    base_period=eff_base,
                    target_period=eff_target,
                    base_value=base_val_f,
                    target_value=target_val_f,
                    scope=eff_scope,
                    time_grain=eff_grain,
                    entities=all_entities,
                    reconcile_spec=spec_obj,
                    factor_decomp=factor_decomp,
                    initial_breakdowns=dimension_breakdowns,
                    tree=tree,
                    permitted_source_ids=permitted_source_ids,
                    ledger=ledger,
                    investigation_mode=inv_mode,
                    planner_fn=inv_cfg_raw.get("planner_fn"),
                    model_spec=inv_cfg_raw.get("model_spec"),
                    injected_model=inv_cfg_raw.get("injected_model"),
                    meter=diag_meter,
                )
                if investigation_summary.get("additional_breakdowns"):
                    seen_dims = {b["dimension_key"] for b in dimension_breakdowns}
                    for extra_bd in investigation_summary["additional_breakdowns"]:
                        if extra_bd["dimension_key"] not in seen_dims:
                            dimension_breakdowns.append(extra_bd)
                            seen_dims.add(extra_bd["dimension_key"])
    except SourceRequestLimitExceeded:
        return await seal_without_attribution()

    if ledger.enabled and investigation_summary is None:
        investigation_summary = ledger.stopped_summary(
            str(tree.get("verdict") or "not_requested"), inv_mode, ctx.evidence_catalog,
        )

    # -----------------------------------------------------------------------
    # Steps 6, 7 & 8: Four-Tier Conclusions, Claim Guard & Governed Report Sealing
    # -----------------------------------------------------------------------
    unauthorized_total = int(tree.get("unauthorized_source_count") or 0) + int(
        factor_decomp.get("unauthorized_skipped") or 0
    )
    conclusions, fact_card = _build_four_tier_conclusions(
        metric=metric,
        reconciliation=reconciliation,
        tree=tree,
        factor_decomp=factor_decomp,
        dimension_breakdowns=dimension_breakdowns,
        l0_baseline_status=l0_baseline_status,
        unauthorized_skipped=unauthorized_total,
        evidence_refs=list(tree.get("evidence_refs") or []),
        restricted=is_restricted,
    )

    if investigation_summary is not None:
        if investigation_summary.get("unexplained_notes"):
            for note in investigation_summary["unexplained_notes"]:
                conclusions["pending_verification"].append(
                    {
                        "kind": "investigation_gap",
                        "code": "unexplained_residual_or_gap",
                        "evidence_status": "pending_verification",
                        "claim": note,
                        "action": "请结合现场记录进一步排查尚未解释的变化部分。",
                    }
                )
        fact_card["investigation_stop_reason"] = investigation_summary.get("stop_reason")
        fact_card["investigation_queries_used"] = investigation_summary.get("queries_used", 0)

    raw_draft = _render_governed_attribution_draft(tree, ctx)
    rep = diagnose_response(
        raw_text=raw_draft,
        evidence_catalog=ctx.evidence_catalog,
        mode=eff_mode,
        sql_reports=ctx.sql_reports,
        masked_columns=ctx.masked_columns,
        run_id=run_id,
        cfg=cfg.diagnostics,
    )

    det_fact_md = _render_fact_card_markdown(
        metric=metric,
        scope_label=scope_label,
        base_period=eff_base,
        target_period=eff_target,
        status=str(tree.get("verdict") or "diagnosed"),
        conclusions=conclusions,
        fact_card=fact_card,
    )
    narrative_mode = "deterministic_fact_card"
    narrative_guard_violations: list[dict[str, str]] = []
    ai_narrative_structured: dict[str, Any] | None = None
    ai_runtime_info: dict[str, Any] = dict((investigation_summary or {}).get("ai_runtime") or {
        "mode": inv_mode,
        "provider_kind": "deterministic_only",
        "is_real_llm": False,
    })
    final_narrative_md = det_fact_md
    pct_change_val = (
        ((target_val_f - base_val_f) * 100.0 / abs(base_val_f))
        if abs(base_val_f) > 1e-12
        else None
    )
    allowed_periods = [p for p in (eff_base, eff_target) if p]
    allowed_refs = list(tree.get("evidence_refs") or [])
    allowed_nums = collect_allowed_ground_truth_numbers(
        base_value=base_val_f,
        target_value=target_val_f,
        delta=target_val_f - base_val_f,
        pct_change=pct_change_val,
        factor_decomp=factor_decomp,
        dimension_breakdowns=dimension_breakdowns,
        conclusions=conclusions,
        investigation=investigation_summary,
        reconciliation=reconciliation,
    )

    can_narrate = ledger.llm_calls_used < budget.max_llm_calls and not ledger.source_limit()
    if req.narrative_fn is not None and can_narrate:
        try:
            cand = await ledger.run(
                "narrative", req.narrative_fn,
                {
                    "metric_key": metric.key,
                    "metric_name": metric.name,
                    "base_period": eff_base,
                    "target_period": eff_target,
                    "delta": target_val_f - base_val_f,
                    "conclusions": conclusions,
                    "fact_card": fact_card,
                },
                model_call=True,
            )
            cand_str = str(cand or "").strip()
            viols = validate_narrative_claims(
                cand_str,
                metric_name=metric.name,
                metric_key=metric.key,
                unit=str(getattr(metric, "unit", "") or ""),
                delta=target_val_f - base_val_f,
                pct_change=pct_change_val,
                has_field_confirmed_cause=False,
                allowed_numbers=allowed_nums,
                allowed_periods=allowed_periods,
                allowed_evidence_refs=allowed_refs,
                dimension_labels=[str(d.get("dimension_label") or d.get("dimension_key") or "")
                                  for d in dimension_breakdowns],
                closure_verified=bool(factor_decomp.get("closure_verified")) if factor_decomp.get("performed") else None,
            )
            approved, relation_errors, structured_out = project_proposal(
                text=cand_str, references=None, conclusions=conclusions, metric_name=metric.name,
                metric_key=metric.key, unit=str(metric.unit or ""), base_period=eff_base, target_period=eff_target,
                base_value=base_val_f, target_value=target_val_f, dimension_breakdowns=dimension_breakdowns,
                factor_decomp=factor_decomp,
            )
            if viols or relation_errors:
                narrative_guard_violations = [
                    {"code": v["code"], "message": "模型提议未通过事实核验，已显示系统事实卡。"}
                    for v in [*viols, *relation_errors]
                ]
                narrative_mode = "fact_card_fallback"
                final_narrative_md = det_fact_md
            else:
                narrative_mode = "validated_narrative"
                ai_narrative_structured = structured_out
                final_narrative_md = str(approved or det_fact_md)
        except Exception as exc:  # noqa: BLE001
            narrative_guard_violations = [
                {"code": "narrative_unavailable", "message": f"模型摘要不可用（{type(exc).__name__}），已自动回退确定性事实卡。"}
            ]
            narrative_mode = "fact_card_fallback"
            final_narrative_md = det_fact_md
    elif inv_mode in ("ai_assisted", "autonomous") and can_narrate:
        try:
            chat_model, model_meta = await resolve_monitoring_llm(
                session,
                model_spec=inv_cfg_raw.get("model_spec"),
                injected_model=inv_cfg_raw.get("injected_model"),
                max_retries=0,  # A hidden provider retry would bypass the shared model budget.
            )
            ai_runtime_info.update(model_meta)
            if investigation_summary is not None:
                investigation_summary["ai_runtime"] = dict(ai_runtime_info)
            if chat_model is not None:
                ai_md, viols, structured_out = await ledger.run(
                    "narrative", generate_ai_assisted_narrative,
                    chat_model,
                    meter=diag_meter,
                    context={"base_period": eff_base, "target_period": eff_target, "fact_card": fact_card},
                    metric_name=metric.name,
                    metric_key=metric.key,
                    unit=str(getattr(metric, "unit", "") or ""),
                    base_value=base_val_f,
                    target_value=target_val_f,
                    delta=target_val_f - base_val_f,
                    pct_change=pct_change_val,
                    allowed_periods=allowed_periods,
                    allowed_evidence_refs=allowed_refs,
                    factor_decomp=factor_decomp,
                    dimension_breakdowns=dimension_breakdowns,
                    conclusions=conclusions,
                    investigation=investigation_summary,
                    model_call=True,
                )
                ai_narrative_structured = structured_out
                if ai_md and not viols:
                    narrative_mode = "ai_validated_narrative"
                    final_narrative_md = ai_md
                else:
                    narrative_guard_violations = viols
                    narrative_mode = "fact_card_fallback"
                    final_narrative_md = det_fact_md

        except SourceRequestLimitExceeded:
            narrative_mode = "fact_card_fallback"
            narrative_guard_violations = [{
                "code": str(ledger.refusal), "message": "摘要预算已用尽，保留确定性事实卡。",
            }]

    usage_summary = diag_meter.summary()
    if investigation_summary is not None:
        investigation_summary.update(ledger.snapshot(ctx.evidence_catalog))
        investigation_summary["ai_usage"] = usage_summary
        if ledger.refusal:
            investigation_summary["stop_reason"] = ledger.refusal
            fact_card["investigation_stop_reason"] = ledger.refusal
    seal_usage = {
        "input_tokens": int(usage_summary.get("input_tokens") or 0),
        "output_tokens": int(usage_summary.get("output_tokens") or 0),
        "cost_usd": float(usage_summary.get("cost_usd") or 0.0),
        "model": str(ai_runtime_info.get("model_name") or "deterministic/attribution-funnel"),
    }

    title_prefix = "问数据异动归因" if req.origin_kind == "chat_turn" else "指标自主归因诊断"
    title_scope = f" · {scope_label}" if scope_label else ""
    seal = await persist_and_seal_harness_run(
        run_id=run_id,
        session_id=eff_session_id,
        turn_id=eff_turn_id,
        title=f"{title_prefix} · {metric.name}{title_scope}",
        mode=eff_mode,
        question=req.question or f"归因指标 {metric.name}（{eff_base} → {eff_target}）",
        raw_answer=raw_draft,
        compiled_markdown=rep.markdown,
        report_doc=rep.doc,
        tier=rep.tier,
        evidence_catalog=ctx.evidence_catalog,
        diagnostics=[d.to_dict() for d in rep.diagnostics],
        caliber_matches=rep.caliber_matches,
        usage=seal_usage,
        started_by=actor_label,
        monitoring=True,
    )

    enriched_tree = {
        **tree,
        "attribution_run_id": run_id,
        "manifest_hash": seal["manifest_hash"],
        "tier": rep.tier,
        "summary_markdown": rep.markdown,
        "metric_version": def_snap.metric_version,
        "definition_hash": def_snap.definition_hash,
        "l0_baseline_status": l0_baseline_status,
        "comparison_kind": comparison_kind,
        "factor_decomposition": factor_decomp,
        "dimension_breakdowns": dimension_breakdowns,
        "investigation": investigation_summary,
        "conclusions": conclusions,
        "fact_card": fact_card,
    }

    from app.modeling.maintenance import retrieve_review_case_memory

    historical_reviews = await retrieve_review_case_memory(
        session,
        metric_key=metric.key,
        scope=eff_scope,
        definition_hash=def_snap.definition_hash,
        principal=req.principal,
        limit=5,
    )

    full_check_sheet = build_diagnosis_check_sheet(
        metric=metric,
        reconciliation=reconciliation,
        base_period=eff_base,
        target_period=eff_target,
        base_value=base_val_f,
        target_value=target_val_f,
        tolerance_pp=req.tolerance_pp,
        expected_values=req.expected_values,
        expected_source=req.expected_source,
        scope=shown_scope,
        scope_label=scope_label or "全量口径",
        calendar_tags=calendar_tags,
        blocked_by_trust=False,
        reconcile_spec_source=reconcile_spec_source,
    )
    fact_card["check_sheet_status"] = full_check_sheet["status"]
    fact_card["observation_only"] = full_check_sheet["observation_only"]
    fact_card["base_value"] = full_check_sheet["period_delta"]["base_value"]
    fact_card["target_value"] = full_check_sheet["period_delta"]["target_value"]
    fact_card["delta"] = full_check_sheet["period_delta"]["delta"]
    fact_card["unit"] = str(getattr(metric, "unit", "") or "")
    fact_card["trust_level"] = full_check_sheet["trust_level"]

    report_payload: dict[str, Any] = {
        "ok": True,
        "mode": req.mode,
        "status": "completed",
        "verdict": str(tree.get("verdict") or "diagnosed"),
        "diagnosis_run_id": run_id,
        "attribution_run_id": run_id,
        "manifest_hash": seal["manifest_hash"],
        "tier": rep.tier,
        "metric_key": metric.key,
        "metric_name": metric.name,
        "metric_version": def_snap.metric_version,
        "definition_hash": def_snap.definition_hash,
        "trust_level": reconciliation.trust_level if reconciliation is not None else "unverified_observational",
        "independently_verified": reconciliation.independently_verified if reconciliation is not None else False,
        "scope": shown_scope,
        "scope_label": scope_label or "全量口径",
        "base_period": eff_base,
        "target_period": eff_target,
        "base_value": _r4(base_val_f),
        "target_value": _r4(target_val_f),
        "delta": _r4(target_val_f - base_val_f),
        "unit": str(getattr(metric, "unit", "") or ""),
        "time_grain": eff_grain,
        "timezone": req.timezone,
        "comparison_kind": comparison_kind,
        "l0_baseline_status": l0_baseline_status,
        "check_sheet": full_check_sheet,
        "verification_context": {
            **verification_context_snap,
            "metric_version": def_snap.metric_version,
            "definition_hash": def_snap.definition_hash,
        },
        "reconciliation": reconciliation.to_dict() if reconciliation is not None else None,
        "attribution_tree": enriched_tree,
        "factor_decomposition": factor_decomp,
        "dimension_breakdowns": dimension_breakdowns,
        "investigation": investigation_summary,
        "conclusions": conclusions,
        "fact_card": fact_card,
        "historical_review_references": historical_reviews,
        "narrative_mode": narrative_mode,
        "narrative_guard_violations": narrative_guard_violations,
        "ai_narrative_structured": ai_narrative_structured,
        "ai_runtime": ai_runtime_info,
        "ai_usage": usage_summary,
        "governed_markdown": rep.markdown,
        "summary_markdown": final_narrative_md,
        "evidence_refs": list(tree.get("evidence_refs") or []),
        "applied_event_policy": dict(((tree.get("stages") or {}).get("l3_topology_events") or {}).get("applied_event_policy") or {}),
        "frozen_policy_mode": str(((tree.get("stages") or {}).get("l3_topology_events") or {}).get("frozen_policy_mode") or "live_current"),
        "restricted": is_restricted,
    }
    return await finish_report(report_payload)


async def audit_potentially_affected_reports(
    session: AsyncSession,
    *,
    metric_key: str | None = None,
    principal: Any = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Identify sealed historical `diagnosis_report` artifacts potentially affected by legacy event/factor rules.

    Strictly read-only: NEVER mutates or overwrites any historical Run or Artifact.
    """
    from sqlalchemy import desc, select
    from app.api import deps
    from app.core.artifact_store import load as load_artifact
    from app.db.models import Artifact, Run
    from app.monitoring.drilldown import check_factor_links_applicable_scope

    stmt = (
        select(Artifact, Run)
        .join(Run, Run.id == Artifact.run_id)
        .where(Artifact.kind == "diagnosis_report")
        .order_by(desc(Artifact.created_at))
        .limit(max(1, min(int(limit or 50) * 3, 300)))
    )
    rows = (await session.execute(stmt)).all()

    reeval_by_original: dict[str, str] = {}
    loaded_items: list[tuple[Artifact, Run, dict[str, Any]]] = []
    for art, run in rows:
        if principal is not None and not await deps.can_read_run(principal, run):
            continue
        rep = load_artifact(art.id)
        if not isinstance(rep, dict):
            continue
        if metric_key and str(rep.get("metric_key") or "") != metric_key:
            continue
        re_audit = rep.get("reevaluation_audit")
        if isinstance(re_audit, Mapping) and re_audit.get("original_run_id"):
            reeval_by_original.setdefault(str(re_audit["original_run_id"]), run.id)
        loaded_items.append((art, run, rep))

    metric_cache: dict[str, SemanticMetric | None] = {}
    affected: list[dict[str, Any]] = []
    for art, run, rep in loaded_items:
        reasons: list[dict[str, str]] = []
        conc = rep.get("conclusions") if isinstance(rep.get("conclusions"), Mapping) else {}
        assocs = conc.get("evidenced_associations") if isinstance(conc, Mapping) else []
        if isinstance(assocs, list):
            for ev in assocs:
                if not isinstance(ev, Mapping) or ev.get("kind") != "enriched_event":
                    continue
                if not ev.get("event_window") or not ev.get("rule_version") or not ev.get("full_object_label"):
                    reasons.append({
                        "code": "legacy_event_provenance_missing",
                        "message": f"事件「{ev.get('event_type')}」缺少完整对象归属、时间窗口或规则版本留痕，可能受旧版跨组织/宽窗口取证规则影响。",
                    })
                    break
                if ev.get("ctrl_cohort_size") == 0 and ev.get("lift") is not None:
                    reasons.append({
                        "code": "legacy_unverified_lift",
                        "message": f"事件「{ev.get('event_type')}」在无有效对照组时展示了富集倍数。",
                    })
                    break

        mk = str(rep.get("metric_key") or "")
        fd = rep.get("factor_decomposition") if isinstance(rep.get("factor_decomposition"), Mapping) else {}
        if mk and fd.get("performed"):
            if mk not in metric_cache:
                try:
                    metric_cache[mk] = await get_metric(session, mk)
                except MetricNotFound:
                    metric_cache[mk] = None
            m_obj = metric_cache.get(mk)
            if m_obj is not None:
                f_links = [
                    l for l in (m_obj.links or [])
                    if isinstance(l, Mapping) and str(l.get("kind") or "").lower() == "factor"
                ]
                ok_scope, f_code, f_note, _ = check_factor_links_applicable_scope(
                    f_links,
                    scope=dict(rep.get("scope") or {}),
                )
                if not ok_scope:
                    reasons.append({
                        "code": f"factor_{f_code}",
                        "message": f"该历史报告曾输出因子拆解，但当前已核验因子适用范围限制为：{f_note}",
                    })

        if reasons:
            affected.append({
                "run_id": run.id,
                "artifact_id": art.id,
                "metric_key": mk,
                "metric_name": str(rep.get("metric_name") or mk),
                "scope": dict(rep.get("scope") or {}),
                "scope_label": str(rep.get("scope_label") or ""),
                "base_period": str(rep.get("base_period") or ""),
                "target_period": str(rep.get("target_period") or ""),
                "created_at": art.created_at.isoformat() if art.created_at else None,
                "already_reevaluated_by_run_id": reeval_by_original.get(run.id),
                "reasons": reasons,
                "original_preserved": True,
            })
            if len(affected) >= limit:
                break

    return {
        "ok": True,
        "scanned_count": len(loaded_items),
        "affected_count": len(affected),
        "items": affected,
        "audit_notice": "本扫描严格只读，不会修改或删除任何既有封存报告；请针对受影响项发起受控重评以生成带审计链的新版本报告。",
    }


async def reevaluate_diagnosis_report(
    session: AsyncSession,
    *,
    original_run_id: str,
    principal: Any = None,
    actor: str = "monitoring_user",
    reason: str = "",
    use_current_policy: bool = False,
) -> dict[str, Any]:
    """Re-evaluate an existing sealed diagnosis report under its frozen version (or explicitly current policy).

    Immutability & audit guarantee:
    - NEVER mutates or deletes the original `Run` or `diagnosis_report` `Artifact`.
    - Creates a brand-new sealed `Run` + `diagnosis_report` linking `reevaluation_audit.original_run_id`,
      with a deterministic diff comparing old vs new conclusions.
    - If linked to a `MetricIncident`, appends a non-destructive `report_reevaluated` audit event.
    """
    from sqlalchemy import select
    from app.api import deps
    from app.core.artifact_store import load as load_artifact, put_json
    from app.db.models import Artifact, Run
    from app.db.models_monitoring import MetricIncident, MetricObservation, MetricWatchVersion
    from app.monitoring.episodes import append_incident_event

    orig_run = await session.get(Run, original_run_id)
    if orig_run is None:
        raise ValueError(f"找不到待重评的原始诊断运行「{original_run_id}」")
    if principal is not None and not await deps.can_read_run(principal, orig_run):
        raise PermissionError("没有权限读取或重评该历史诊断报告")

    orig_art = (
        await session.execute(
            select(Artifact)
            .where(Artifact.run_id == original_run_id, Artifact.kind == "diagnosis_report")
            .order_by(Artifact.created_at.desc())
            .limit(1)
        )
    ).scalars().first()
    if orig_art is None:
        raise ValueError("该运行记录不包含可重评的诊断报告工件")
    orig_report = load_artifact(orig_art.id)
    if not isinstance(orig_report, dict):
        raise ValueError("原始诊断报告工件不可读")

    obs = (
        await session.execute(
            select(MetricObservation)
            .where(MetricObservation.diagnosis_run_id == original_run_id)
            .limit(1)
        )
    ).scalars().first()

    frozen_policy: dict[str, Any] | None = None
    frozen_policy_meta: dict[str, Any] | None = None
    watch_version_ref: dict[str, Any] | None = None
    has_missing_historical_snapshot = False
    eff_tz = str(orig_report.get("timezone") or "Asia/Shanghai")
    eff_grain = str(orig_report.get("time_grain") or "day")
    if obs is not None:
        ver = (
            await session.execute(
                select(MetricWatchVersion)
                .where(
                    MetricWatchVersion.watch_id == obs.watch_id,
                    MetricWatchVersion.version == obs.version,
                )
                .limit(1)
            )
        ).scalars().first()
        if ver is not None:
            watch_version_ref = {
                "watch_id": ver.watch_id,
                "version": ver.version,
                "definition_hash": ver.definition_hash,
            }
            eff_tz = str(ver.timezone or eff_tz)
            eff_grain = str(ver.grain or eff_grain)
            if not use_current_policy:
                vrc = ver.rule_config or {}
                if "_frozen_event_policy" in vrc and isinstance(vrc.get("_frozen_event_policy"), Mapping):
                    frozen_policy = dict(vrc["_frozen_event_policy"])
                    if isinstance(vrc.get("_frozen_event_policy_meta"), Mapping):
                        frozen_policy_meta = dict(vrc["_frozen_event_policy_meta"])
                else:
                    has_missing_historical_snapshot = True
    elif not use_current_policy:
        orig_applied = orig_report.get("applied_event_policy")
        if isinstance(orig_applied, Mapping) and any(
            isinstance(v, Mapping) and int(v.get("snapshot_schema_version") or 0) >= 2
            for v in orig_applied.values()
        ):
            frozen_policy = dict(orig_applied)
            frozen_policy_meta = {
                "snapshot_schema_version": 2,
                "authoritative": True,
                "source": "report_applied_event_policy",
                "binding_count": len(orig_applied),
            }
        elif orig_report.get("attribution_tree") is not None and str(orig_report.get("status") or "") == "completed":
            has_missing_historical_snapshot = True

    orig_cs = orig_report.get("check_sheet") if isinstance(orig_report.get("check_sheet"), Mapping) else {}
    orig_vc = orig_report.get("verification_context") if isinstance(orig_report.get("verification_context"), Mapping) else None
    orig_exp_vals: dict[str, Any] = {}
    orig_cal_tags: dict[str, str] = {}
    if orig_vc and isinstance(orig_vc.get("expected_values"), Mapping):
        for ek, ev in orig_vc["expected_values"].items():
            if ev is not None and str(ev).strip() != "":
                orig_exp_vals[str(ek)] = ev
    if orig_vc and isinstance(orig_vc.get("calendar_tags"), Mapping):
        for ck, cv in orig_vc["calendar_tags"].items():
            if cv is not None and str(cv).strip() != "":
                orig_cal_tags[str(ck)] = str(cv)
    for prow in (orig_cs.get("periods") or []) if isinstance(orig_cs, Mapping) else []:
        if isinstance(prow, Mapping) and prow.get("period"):
            p_k = str(prow["period"])
            if p_k not in orig_exp_vals and prow.get("role") not in orig_exp_vals:
                if prow.get("external_reference_raw") is not None:
                    orig_exp_vals[p_k] = prow["external_reference_raw"]
                elif prow.get("external_reference") is not None:
                    orig_exp_vals[p_k] = prow["external_reference"]
            if p_k not in orig_cal_tags and prow.get("calendar_tag"):
                orig_cal_tags[p_k] = str(prow["calendar_tag"])

    orig_tol_raw = orig_vc.get("tolerance_pp") if (orig_vc and orig_vc.get("tolerance_pp") is not None) else orig_cs.get("tolerance")
    orig_tol_dec = Decimal(str(orig_tol_raw)) if orig_tol_raw is not None else DEFAULT_TOLERANCE_PP
    orig_exp_src = str(
        (orig_vc.get("expected_source") if orig_vc else None)
        or orig_cs.get("external_reference_source")
        or ""
    )
    orig_as_of = orig_vc.get("as_of_date") if orig_vc else None
    orig_ref_metric_key = orig_vc.get("reference_metric_key") if orig_vc else None
    orig_base_def_hash = orig_vc.get("base_definition_hash") if orig_vc else None
    orig_mode = str((orig_vc.get("mode") if orig_vc else None) or orig_report.get("mode") or "diagnose")
    if orig_mode not in ("check", "diagnose"):
        orig_mode = "diagnose"

    # Strict verification requirement preservation (including legacy reports without `verification_context`!)
    orig_failure_codes = {
        str(x.get("code") or "")
        for x in (orig_cs.get("failure_reasons") or [])
        if isinstance(x, Mapping)
    }
    orig_require_verified = bool(
        orig_vc.get("require_verified_trust")
        if (orig_vc is not None and "require_verified_trust" in orig_vc)
        else (
            str(orig_report.get("verdict") or "") == "blocked_by_unverified_trust"
            or "blocked_by_unverified_trust" in orig_failure_codes
        )
    )

    # Restore exact original reconcile_spec for frozen-rule re-evaluation; refuse silent downgrade on unrecoverable legacy!
    orig_spec_source = str(
        (orig_vc.get("reconcile_spec_source") if orig_vc else None)
        or orig_cs.get("reconcile_spec_source")
        or "none"
    )
    restored_spec: dict[str, Any] | None = None
    restored_spec_source_override: str | None = None
    unrecoverable_verif_note: str | None = None
    verification_context_restored = True

    if not use_current_policy:
        if orig_vc is not None:
            raw_saved_spec = orig_vc.get("reconcile_spec")
            if isinstance(raw_saved_spec, Mapping) and raw_saved_spec.get("fact_table"):
                restored_spec = dict(raw_saved_spec)
                restored_spec_source_override = orig_spec_source if orig_spec_source in ("request", "published_model") else "request"
            elif orig_spec_source in ("request", "published_model"):
                verification_context_restored = False
                unrecoverable_verif_note = (
                    "原封存报告的核验上下文缺少可重放的独立复算规则（reconcile_spec），"
                    "按原规则重评无法恢复原核验条件，已阻断量化归因；请改用当前已发布规则重评或重新提供复算规则。"
                )
        else:
            # Legacy sealed report (pre-verification_context): check whether it relied on a request-level spec
            orig_reconc_checks = [
                str(c.get("code") or "")
                for c in ((orig_report.get("reconciliation") or {}).get("checks") or [])
                if isinstance(c, Mapping)
            ]
            relied_on_spec = (
                orig_spec_source == "request"
                or any(
                    cc in orig_reconc_checks
                    for cc in (
                        "incomplete_period",
                        "independent_reconciled",
                        "independent_reconcile_mismatch",
                        "sub_grain_complete",
                        "split_grain_rows_deduped",
                        "duplicate_grain_rows",
                        "zero_denominator",
                    )
                )
            )
            if relied_on_spec and orig_spec_source != "published_model":
                verification_context_restored = False
                unrecoverable_verif_note = (
                    "原历史封存报告（旧版格式）依赖调用期独立复算规则（reconcile_spec），但旧报告未留存可重放的复算规则快照，"
                    "按原规则重评无法保证恢复原核验门禁，已阻断量化归因；请显式选择「按当前已发布规则重评」或重新提交完整复算规则。"
                )
    else:
        # Explicit switch to current live policy: do NOT replay old request-level spec unless caller explicitly re-submits;
        # published_model will auto-resolve the current published spec, and we preserve `require_verified_trust`?
        # Keep `orig_require_verified` so strict trust gate is never silently dropped even under current policy.
        restored_spec = None

    req = DiagnosisRequest(
        metric_key=str(orig_report["metric_key"]),
        base_period=str(orig_report.get("base_period") or "") or None,
        target_period=str(orig_report.get("target_period") or "") or None,
        scope=dict(orig_report.get("scope") or {}),
        answer_scope_ref=(orig_vc or {}).get("answer_scope_ref"),
        mode=orig_mode,
        time_grain=eff_grain,
        timezone=eff_tz,
        as_of_date=orig_as_of,
        force_drill=True,
        tolerance_pp=orig_tol_dec,
        expected_values=orig_exp_vals or None,
        expected_source=orig_exp_src,
        reference_metric_key=orig_ref_metric_key,
        reconcile_spec=restored_spec,
        reconcile_spec_source_override=restored_spec_source_override,
        calendar_tags=None if use_current_policy else orig_cal_tags,
        frozen_calendar=None if use_current_policy else {
            "calendar_ref": (orig_vc or {}).get("calendar_ref"), "rule": (orig_vc or {}).get("calendar_rule"),
        },
        base_definition_hash=orig_base_def_hash,
        require_verified_trust=orig_require_verified,
        unrecoverable_verification_note=unrecoverable_verif_note,
        frozen_event_policy=frozen_policy,
        frozen_event_policy_meta=frozen_policy_meta,
        principal=principal,
        origin_kind="monitoring_reevaluation",
        question=f"受控重评历史诊断 {original_run_id[:10]}（{orig_report.get('metric_name')}）",
    )
    new_report = await execute_metric_diagnosis(session, req)

    def _extract_evidence_records(rep_d: Mapping[str, Any]) -> tuple[list[dict[str, Any]], int]:
        assocs = list(((rep_d.get("conclusions") or {}).get("evidenced_associations")) or [])
        recs: list[dict[str, Any]] = []
        total_rows = 0
        for ev in assocs:
            if not isinstance(ev, Mapping):
                continue
            if ev.get("kind") != "enriched_event":
                continue
            ev_type = str(ev.get("event_type") or "")
            ev_cnt = int(ev.get("anom_event_rows") or 0)
            srows = [r for r in (ev.get("sample_rows") or []) if isinstance(r, Mapping)]
            total_rows += ev_cnt if ev_cnt > 0 else max(len(srows), 1)
            if srows:
                for sr in srows:
                    recs.append({
                        "event_type": ev_type,
                        "source_record_id": sr.get("source_record_id"),
                        "trace_ref": sr.get("trace_ref"),
                        "business_period": str(sr.get("business_period") or ev.get("business_period") or ""),
                        "full_object_label": str(sr.get("full_object_label") or ev.get("full_object_label") or ""),
                        "channel_key": str(sr.get("channel_key") or ev.get("channel_key") or ""),
                        "channel_label": str(sr.get("channel_label") or ev.get("channel_label") or ""),
                        "rule_version": str(sr.get("rule_version") or ev.get("rule_version") or ""),
                    })
            else:
                recs.append({
                    "event_type": ev_type,
                    "source_record_id": ev.get("source_record_id"),
                    "trace_ref": ev.get("trace_ref"),
                    "business_period": str(ev.get("business_period") or ""),
                    "full_object_label": str(ev.get("full_object_label") or ""),
                    "channel_key": str(ev.get("channel_key") or ""),
                    "channel_label": str(ev.get("channel_label") or ""),
                    "rule_version": str(ev.get("rule_version") or ""),
                })
        return recs, total_rows

    def _rec_identity(rec_d: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
        return (
            str(rec_d.get("event_type") or ""),
            str(rec_d.get("source_record_id") or rec_d.get("trace_ref") or ""),
            str(rec_d.get("business_period") or ""),
            str(rec_d.get("full_object_label") or ""),
            str(rec_d.get("channel_key") or rec_d.get("channel_label") or ""),
        )

    old_assocs = list(((orig_report.get("conclusions") or {}).get("evidenced_associations")) or [])
    new_assocs = list(((new_report.get("conclusions") or {}).get("evidenced_associations")) or [])
    old_events = [str(e.get("event_type") or e.get("driver_metric_name") or "") for e in old_assocs if isinstance(e, Mapping)]
    new_events = [str(e.get("event_type") or e.get("driver_metric_name") or "") for e in new_assocs if isinstance(e, Mapping)]
    old_ev_recs, old_ev_total = _extract_evidence_records(orig_report)
    new_ev_recs, new_ev_total = _extract_evidence_records(new_report)
    old_rec_keys = {_rec_identity(r) for r in old_ev_recs}
    new_rec_keys = {_rec_identity(r) for r in new_ev_recs}
    added_records = [r for r in new_ev_recs if _rec_identity(r) not in old_rec_keys]
    removed_records = [r for r in old_ev_recs if _rec_identity(r) not in new_rec_keys]
    events_changed = bool(
        old_events != new_events
        or added_records
        or removed_records
        or old_ev_total != new_ev_total
    )

    old_fd_status = str(((orig_report.get("factor_decomposition") or {}).get("status")) or "")
    new_fd_status = str(((new_report.get("factor_decomposition") or {}).get("status")) or "")

    # Compare applied event policy channels (old vs new)
    def _applied_pol_of(rep_d: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        ap = rep_d.get("applied_event_policy")
        if isinstance(ap, Mapping) and ap:
            return {str(k): dict(v) for k, v in ap.items() if isinstance(v, Mapping)}
        l3_ap = (((rep_d.get("attribution_tree") or {}).get("stages") or {}).get("l3_topology_events") or {}).get("applied_event_policy")
        if isinstance(l3_ap, Mapping) and l3_ap:
            return {str(k): dict(v) for k, v in l3_ap.items() if isinstance(v, Mapping)}
        return {}

    old_pol_map = _applied_pol_of(orig_report)
    new_pol_map = _applied_pol_of(new_report)
    pol_cmp_fields = (
        "rule_version",
        "event_window_lag_periods",
        "filter_sql",
        "filter_sql_present",
        "table_name",
        "event_type_column",
        "timezone",
        "stored_timezone",
        "timestamp_kind",
        "business_day_cutoff_hour",
    )
    orig_ran_l3 = orig_report.get("attribution_tree") is not None
    new_ran_l3 = new_report.get("attribution_tree") is not None
    both_ran_l3 = orig_ran_l3 and new_ran_l3
    added_channels = sorted(k for k in new_pol_map if k not in old_pol_map) if both_ran_l3 else []
    removed_channels = sorted(k for k in old_pol_map if k not in new_pol_map) if both_ran_l3 else []
    modified_channels: list[dict[str, Any]] = []
    for ck in (sorted(set(old_pol_map) & set(new_pol_map)) if both_ran_l3 else []):
        diffs_c = {
            f: {"old": old_pol_map[ck].get(f), "new": new_pol_map[ck].get(f)}
            for f in pol_cmp_fields
            if old_pol_map[ck].get(f) != new_pol_map[ck].get(f)
        }
        if diffs_c:
            modified_channels.append({
                "channel_key": "" if new_report.get("restricted") else ck,
                "channel_label": str(new_pol_map[ck].get("channel_label") or old_pol_map[ck].get("channel_label") or ""),
                "changed_fields": {
                    k: v
                    for k, v in diffs_c.items()
                    if not (new_report.get("restricted") and k in ("filter_sql", "table_name", "event_type_column"))
                },
            })
    policy_changed = bool(added_channels or removed_channels or modified_channels)
    policy_diff = {
        "policy_changed": policy_changed,
        "added_channels": ([] if new_report.get("restricted") else added_channels),
        "added_channel_count": len(added_channels),
        "removed_channels": ([] if new_report.get("restricted") else removed_channels),
        "removed_channel_count": len(removed_channels),
        "modified_channels": modified_channels,
    }

    new_l3 = (((new_report.get("attribution_tree") or {}).get("stages") or {}).get("l3_topology_events") or {})
    frozen_issues = [dict(x) for x in (new_l3.get("frozen_policy_issues") or []) if isinstance(x, Mapping)]
    time_issues = [dict(x) for x in (new_l3.get("event_time_issues") or []) if isinstance(x, Mapping)]
    comp_issues = [dict(x) for x in (new_l3.get("event_completeness_issues") or []) if isinstance(x, Mapping)]
    repro_issues: list[dict[str, Any]] = [*frozen_issues, *time_issues, *comp_issues]
    if has_missing_historical_snapshot and not use_current_policy:
        repro_issues.append({
            "code": "legacy_missing_snapshot",
            "label": "原报告缺少完整规则快照",
            "reason": "该历史运行未保存完整的事件通道与筛选规则快照，无法证明按原规则精确重现。",
        })
    if unrecoverable_verif_note:
        repro_issues.append({
            "code": "unrecoverable_verification_context",
            "label": "原报告缺少独立复算规则快照",
            "reason": unrecoverable_verif_note,
        })

    new_cs = new_report.get("check_sheet") if isinstance(new_report.get("check_sheet"), Mapping) else {}
    old_cs_status = str(orig_cs.get("status") or "")
    new_cs_status = str(new_cs.get("status") or "")
    old_trust = str(orig_report.get("trust_level") or "")
    new_trust = str(new_report.get("trust_level") or "")
    old_attr_allowed = orig_cs.get("attribution_allowed")
    new_attr_allowed = new_cs.get("attribution_allowed")
    old_spec_src_cmp = orig_spec_source
    new_spec_src_cmp = str(new_cs.get("reconcile_spec_source") or "none")
    check_sheet_changed = bool(
        old_cs_status != new_cs_status
        or old_trust != new_trust
        or old_attr_allowed != new_attr_allowed
        or orig_report.get("status") != new_report.get("status")
    )
    verification_policy_changed = bool(
        old_spec_src_cmp != new_spec_src_cmp
        or (
            orig_vc is not None
            and isinstance(new_report.get("verification_context"), Mapping)
            and orig_vc.get("reconcile_spec") != (new_report.get("verification_context") or {}).get("reconcile_spec")
        )
    )

    has_legacy_incomplete = any(
        x.get("code") in ("legacy_incomplete_snapshot", "legacy_missing_snapshot", "unrecoverable_verification_context")
        for x in repro_issues
    )
    has_policy_unavailable = any(
        x.get("code") in ("frozen_source_permission_revoked", "frozen_source_unavailable", "frozen_schema_or_column_drifted", "unsafe_event_filter_sql")
        for x in repro_issues
    )

    if use_current_policy:
        repro_status = "current_policy_explicit"
        exact_repro = True
        exec_basis_label = "按当前已发布规则对当前数据重新计算（原报告封存内容保持不变）"
    elif unrecoverable_verif_note:
        repro_status = "unrecoverable_verification_context"
        exact_repro = False
        exec_basis_label = "原封存报告缺少可重放的独立复算规则快照，已阻断量化归因（请显式切换当前规则重评或重传复算规则）"
    elif has_legacy_incomplete:
        repro_status = "legacy_incomplete_snapshot"
        exact_repro = False
        exec_basis_label = "原版本快照不完整，无法保证按原规则精确重现（请显式选择按当前已发布规则重评以对比差异）"
    elif has_policy_unavailable:
        repro_status = "policy_degraded_unavailable"
        exact_repro = False
        exec_basis_label = "按原规则对当前数据重新计算，但部分历史数据源权限或表结构已变更导致事件无法精确重现"
    else:
        repro_status = "exact_policy_reapplied"
        exact_repro = True
        exec_basis_label = "按原规则对当前数据重新计算（未持有当时物理源数据快照，如源明细有补录或修订结果可能不同）"

    delta_unchanged = orig_report.get("delta") == new_report.get("delta")
    factor_status_changed = old_fd_status != new_fd_status
    if repro_status in ("legacy_incomplete_snapshot", "policy_degraded_unavailable", "unrecoverable_verification_context"):
        change_attr = "reproducibility_blocked"
    elif not events_changed and not factor_status_changed and not check_sheet_changed and delta_unchanged:
        change_attr = "no_change"
    elif use_current_policy or policy_changed or verification_policy_changed:
        change_attr = "rule_and_data_change" if (not delta_unchanged or check_sheet_changed) else "rule_change"
    else:
        change_attr = "data_backfill_or_revision"

    reeval_audit = {
        "original_run_id": original_run_id,
        "original_artifact_id": orig_art.id,
        "original_manifest_hash": str(orig_report.get("manifest_hash") or ""),
        "original_preserved": True,
        "policy_mode": "current_published_policy" if use_current_policy else "frozen_watch_version_policy",
        "reproducibility_status": repro_status,
        "exact_reproduction_possible": exact_repro,
        "verification_context_restored": verification_context_restored,
        "unrecoverable_verification_context": bool(unrecoverable_verif_note),
        "verification_policy_changed": verification_policy_changed,
        "reproducibility_issues": repro_issues,
        "execution_basis_label": exec_basis_label,
        "data_snapshot_basis": (
            "current_live_data_under_current_policy"
            if use_current_policy
            else "current_live_data_under_original_policy"
        ),
        "change_attribution": change_attr,
        "policy_diff": policy_diff,
        "watch_version_ref": watch_version_ref,
        "actor": actor,
        "reason": reason or "按最新可信校验与对象/时间窗规则执行受控历史重评",
        "reevaluated_at": _utc_iso(),
        "diff_summary": {
            "old_event_types": old_events,
            "new_event_types": new_events,
            "old_evidence_count": old_ev_total,
            "new_evidence_count": new_ev_total,
            "old_evidence_records": old_ev_recs,
            "new_evidence_records": new_ev_recs,
            "added_records": added_records,
            "removed_records": removed_records,
            "events_changed": events_changed,
            "old_factor_status": old_fd_status,
            "new_factor_status": new_fd_status,
            "factor_status_changed": factor_status_changed,
            "old_check_sheet_status": old_cs_status,
            "new_check_sheet_status": new_cs_status,
            "old_trust_level": old_trust,
            "new_trust_level": new_trust,
            "old_reconcile_spec_source": old_spec_src_cmp,
            "new_reconcile_spec_source": new_spec_src_cmp,
            "old_attribution_allowed": old_attr_allowed,
            "new_attribution_allowed": new_attr_allowed,
            "check_sheet_changed": check_sheet_changed,
            "delta_unchanged": delta_unchanged,
            "old_delta": orig_report.get("delta"),
            "new_delta": new_report.get("delta"),
        },
    }
    new_report["reevaluation_audit"] = reeval_audit

    new_art = await put_json(
        new_report,
        kind="diagnosis_report",
        run_id=str(new_report["diagnosis_run_id"]),
        node_id="agent1",
        meta={
            "metric_key": new_report["metric_key"],
            "status": new_report["status"],
            "verdict": new_report["verdict"],
            "reevaluates_run_id": original_run_id,
        },
    )
    new_report["report_artifact"] = new_art

    inc = (
        await session.execute(
            select(MetricIncident)
            .where(MetricIncident.latest_diagnosis_run_id == original_run_id)
            .limit(1)
        )
    ).scalars().first()
    if inc is not None:
        await append_incident_event(
            session,
            incident_id=inc.id,
            request_id=f"reeval:{original_run_id}:{new_report['diagnosis_run_id'][:10]}",
            action="report_reevaluated",
            from_state=inc.state,
            to_state=inc.state,
            actor=actor,
            reason=f"已完成历史诊断 {original_run_id[:10]} 的受控重评（原封存报告保留，新报告 {new_report['diagnosis_run_id'][:10]}）。",
            evidence_refs=[f"run:{original_run_id}", f"run:{new_report['diagnosis_run_id']}"],
            diagnosis_run_id=str(new_report["diagnosis_run_id"]),
            meta={"reevaluation_audit": reeval_audit},
        )

    return new_report
