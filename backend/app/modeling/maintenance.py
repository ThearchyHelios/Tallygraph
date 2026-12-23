"""Daily Maintenance, v2 Spec Three-Way B/L/R Diff, New Objects/Event Codes & Review Memory (`maintenance.py`).

Implements:
1. `import_revised_spec_and_diff`: Three-way B/L/R field-level comparison reusing `app.ledger.reimport.field_state`:
   - `B` = `candidate.baseline_payload` (last published/accepted value)
   - `L` = current local/live candidate payload (preserving customer-approved local overrides!)
   - `R` = newly extracted v2 document proposal
   Reports exact field states (`new | update | conflict | missing | manual | unchanged`), impact scope
   (metrics, factors, watches, briefing, weekly report), and re-verifies ONLY affected candidates!
2. `apply_v2_diff_decisions`: Selective field-level accept/reject (preserving local approved rules unless explicitly accepted!).
3. `scan_maintenance_drift`: Discovers newly added business objects (e.g. new production line / warehouse) and
   unrecognized event/reason codes across authorized datasources; queues high-risk mappings into `ModelingQuestion`,
   and respects prior `rejected` decisions so users are never repeatedly nagged!
4. `retrieve_review_case_memory`: Retrieves past confirmed human reviews (`MetricIncidentEvent`) matching
   `(metric_key, scope overlap, authorized principal, compatible definition_hash)` as read-only historical case
   references for subsequent investigations (NEVER directly modifies formal formulas, watch thresholds, or current verdict!).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import re
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.engine import QueryLimits, run_query
from app.data.entities import list_entities
from app.data.semantic_metrics import authorized_metric_source_ids, compile_metric_sql, get_metric
from app.db.base import utcnow
from app.db.models import DataSource
from app.db.models_modeling import (
    ModelingCandidate,
    ModelingQuestion,
    ModelingSourceDoc,
    ModelingWorkspace,
)
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent, MetricWatch
from app.ledger.reimport import _MISSING, field_state
from app.modeling.analyzer import (
    _upsert_candidate,
    _upsert_question,
    add_source_document,
    revision_review_ref,
)
from app.modeling.transactions import reserve_workspace_write
from app.modeling.verifier import verify_workspace_candidates
from app.monitoring.store import MonitoringConflictError, MonitoringValidationError

_DIFF_FIELDS = (
    ("unit", "展示单位"),
    ("default_time_grain", "默认统计粒度"),
    ("business_summary", "业务口径说明"),
    ("cross_day_attribution", "跨日区间归属规则"),
    ("deduction_date_rule", "调整项日期归属规则"),
    ("capacity_dedup_rule", "多行分母汇总规则"),
    ("threshold_hint", "建议异常阈值"),
)


def _extract_v2_rules_from_text(text: str, selection: Any = "auto") -> dict[str, Any]:
    """Deterministically extract structured rule revisions from a v2 specification document."""
    out: dict[str, Any] = {}
    if not text.strip():
        return out
    from app.domain_packs.registry import select_pack
    from app.modeling.period_evidence import OPTIONS, affirmative_clauses, evidence

    pack = select_pack(selection, text=text)
    strategies = {e["strategy"] for e in evidence(text, pack)}
    if len(strategies) == 1:
        out["cross_day_attribution"] = OPTIONS[strategies.pop()][0]
    # A date or deduplication phrase alone does not identify its operand.
    adjustments = (*pack.terms("deduction_terms"), "调整项", "冲销")
    bases = (*pack.terms("denominator_terms"), *pack.terms("ceiling_terms"), "上限")
    dates, aggregations = set(), set()
    for clause in affirmative_clauses(text):
        low = clause.lower()
        if any(k in low for k in adjustments):
            if any(k in low for k in pack.terms("registration_terms") if k != "不限日期"):
                dates.add("registration_date")
            if any(k in low for k in pack.terms("occurrence_terms")):
                dates.add("occurrence_date")
        if any(k in low for k in bases):
            if any(k in low for k in ("按自然日去重", "按天去重", "每日只计一次")):
                aggregations.add("distinct_day_capacity")
            if "预聚合" in low:
                aggregations.add("pre_aggregate_by_grain")
    if len(dates) == 1:
        out["deduction_date_rule"] = dates.pop()
    if len(aggregations) == 1:
        out["capacity_dedup_rule"] = aggregations.pop()

    # Threshold / summary updates
    m_th = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:个百分点|pp)", text, re.IGNORECASE)
    if m_th:
        out["threshold_hint"] = f"{m_th.group(1)} pp"

    # Extract concise summary line if present
    for ln in text.splitlines():
        s = ln.strip()
        if any(k in s for k in ("修订说明", "变更说明", "新版口径", "更新内容", "口径定义")):
            out["business_summary"] = s[:220]
            break
    return out


async def import_revised_spec_and_diff(
    session: AsyncSession,
    *,
    workspace_id: str,
    title: str,
    version_label: str = "v2",
    doc_group_key: str = "",
    raw_text: str = "",
    raw_bytes: bytes | None = None,
    filename: str = "",
    candidate_key: str | None = None,
    proposed_field_overrides: Mapping[str, Any] | None = None,
    actor: str = "modeling_user",
) -> dict[str, Any]:
    """Import a v2 business spec and run 3-way B/L/R diff protecting customer local approved overrides!"""
    ws = await session.get(ModelingWorkspace, workspace_id)
    if ws is None:
        raise ValueError(f"找不到建模工作区「{workspace_id}」")

    selection_query = select(ModelingCandidate).where(
        ModelingCandidate.workspace_id == workspace_id,
        ModelingCandidate.kind == "metric",
    )
    if candidate_key is not None:
        selection_query = selection_query.where(ModelingCandidate.candidate_key == candidate_key)
    targets = list(await session.scalars(selection_query))
    if candidate_key is not None and not targets:
        raise MonitoringValidationError(
            "未找到要调整的指标，请重新选择后再导入。", code="modeling_target_changed",
        )

    ing = await add_source_document(
        session,
        workspace_id=workspace_id,
        title=title,
        doc_role="business_spec",
        version_label=version_label,
        doc_group_key=doc_group_key,
        raw_text=raw_text,
        raw_bytes=raw_bytes,
        filename=filename,
        candidate_key=candidate_key,
        actor=actor,
    )
    doc_dict = ing["document"]
    doc_row = await session.get(ModelingSourceDoc, doc_dict["id"])
    assert doc_row is not None

    # Import commits the source document. Re-read the current candidate under the write reservation
    # so a concurrent edit made while saving that document cannot be overwritten by an older payload.
    await reserve_workspace_write(session, workspace_id)
    targets = list(await session.scalars(selection_query.execution_options(populate_existing=True)))
    if candidate_key is not None and not targets:
        raise MonitoringConflictError("指标已经变化，请重新选择要核对的指标。", code="modeling_target_changed")
    selection = ((ws.last_analysis_summary or {}).get("business_settings") or {}).get("domain_pack", "auto")
    extracted_r = _extract_v2_rules_from_text(doc_row.raw_text, selection)
    if proposed_field_overrides:
        extracted_r.update(dict(proposed_field_overrides))

    diff_items: list[dict[str, Any]] = []
    affected_metric_keys: set[str] = set()
    affected_candidate_keys: list[str] = []

    old_doc_ids = {
        pending["doc_id"] for cand in targets
        if (pending := (cand.payload or {}).get("_pending_v2_diff")) and pending.get("doc_id")
        and pending.get("doc_id") != doc_row.id
    }
    if old_doc_ids:
        # A comparison can have a linked question. Replacing its source also retires
        # the old answer controls, even when the new document has no recognized changes.
        open_reviews = await session.scalars(select(ModelingQuestion).where(
            ModelingQuestion.workspace_id == workspace_id, ModelingQuestion.category == "v2_diff",
            ModelingQuestion.status.in_(("open", "delegated")),
        ))
        scope = {cand.candidate_key for cand in targets}
        for q in open_reviews:
            if scope.isdisjoint(q.blocks_candidate_keys or []):
                continue
            if any(p.get("doc_id") in old_doc_ids for p in q.provenance or []):
                q.status = "withdrawn"
                q.updated_at = utcnow()
                q.revision = int(q.revision or 1) + 1
                q.audit_log = [*(q.audit_log or []), {
                    "action": "superseded", "document_id": doc_row.id, "actor": actor, "at": q.updated_at.isoformat(),
                }]

    for cand in targets:
        live_p = dict(cand.payload or {})
        base_p = dict(cand.baseline_payload or {})
        baseline_known = bool(base_p)
        local_overrides = set(cand.local_override_fields or [])
        field_diffs: list[dict[str, Any]] = []

        for fkey, flabel in _DIFF_FIELDS:
            if live_p.get("metric_kind", "ratio") != "ratio" and fkey in {
                "capacity_dedup_rule", "deduction_date_rule", "cross_day_attribution",
            }:
                continue
            r_val = extracted_r[fkey] if fkey in extracted_r else _MISSING
            l_val = live_p[fkey] if fkey in live_p else _MISSING
            b_val = base_p[fkey] if (baseline_known and fkey in base_p) else _MISSING

            st = field_state(
                baseline=b_val,
                live=l_val,
                candidate=r_val,
                baseline_known=baseline_known,
            )
            # Protect explicitly approved local override: if L was locally customized and R proposes a different value, ALWAYS mark `conflict`!
            if fkey in local_overrides and r_val is not _MISSING and r_val != l_val:
                st = "conflict"

            if st != "unchanged":
                field_diffs.append({
                    "field": fkey,
                    "label": flabel,
                    "state": st,
                    "baseline_b": None if b_val is _MISSING else b_val,
                    "local_l": None if l_val is _MISSING else l_val,
                    "revised_r": None if r_val is _MISSING else r_val,
                    "is_local_override_protected": fkey in local_overrides,
                    "auto_acceptable": st in ("update", "new"),
                })

        actionable = any(field["state"] != "missing" for field in field_diffs)
        if not actionable:
            if live_p.pop("_pending_v2_diff", None):
                cand.payload = live_p
                cand.updated_at = utcnow()
        else:
            affected_candidate_keys.append(cand.candidate_key)
            mk = str(cand.target_ref or cand.candidate_key)
            affected_metric_keys.add(mk)
            # Record pending v2 diff inside candidate metadata WITHOUT modifying L or live SemanticMetric!
            payload_copy = copy.deepcopy(live_p)
            payload_copy["_pending_v2_diff"] = {
                "doc_id": doc_row.id,
                "doc_title": doc_row.title,
                "version_label": version_label,
                "fields": field_diffs,
            }
            cand.payload = payload_copy
            cand.updated_at = utcnow()

            # Create a business confirmation card for any `conflict` fields!
            conflicts = [f for f in field_diffs if f["state"] == "conflict"]
            if conflicts:
                c0 = conflicts[0]
                await _upsert_question(
                    session,
                    workspace_id=workspace_id,
                    question_key=f"v2_conflict:{cand.id}:{doc_row.id}:{c0['field']}",
                    category="v2_diff",
                    priority="high",
                    assigned_role="domain_owner",
                    title=f"新版规范（{version_label}）与本地已核准规则「{c0['label']}」冲突，是否保留本地修改？",
                    business_context=(
                        f"本地已核准值为「{c0['local_l']}」，新版文档「{doc_row.title}」建议改为「{c0['revised_r']}」。"
                        "系统默认保护客户本地已核准的特殊规则，不会自动覆盖。"
                    ),
                    recommended_option="keep_local",
                    options=[
                        {
                            "key": "keep_local",
                            "label": f"保留本地已核准规则（{c0['local_l']}）（推荐）",
                            "business_effect": "维持现行本地定制口径不变，仅吸收新版中无冲突字段",
                            "rule_patch": {c0["field"]: c0["local_l"]},
                        },
                        {
                            "key": "accept_v2",
                            "label": f"采用新版规范建议（{c0['revised_r']}）",
                            "business_effect": "更新候选口径并重新对账，发布时可选择仅切换指定监控对象",
                            "rule_patch": {c0["field"]: c0["revised_r"]},
                        },
                    ],
                    provenance=[{
                        "doc_id": doc_row.id,
                        "doc_title": doc_row.title,
                        "version_label": version_label,
                        "location": "新版规范三方比对",
                        "excerpt": _sanitize_excerpt(doc_row.raw_text, 200),
                    }],
                    sample_comparison={
                        "baseline_b": c0["baseline_b"],
                        "local_l": c0["local_l"],
                        "revised_r": c0["revised_r"],
                    },
                    impact_summary={"affected_metrics": [mk], "field": c0["field"]},
                    blocks_candidate_keys=[cand.candidate_key],
                )

        diff_items.append({
            "candidate_key": cand.candidate_key,
            "label": cand.label,
            "review_ref": revision_review_ref(cand) if actionable else None,
            "target_ref": cand.target_ref,
            "fields": field_diffs,
            "conflict_count": sum(1 for f in field_diffs if f["state"] == "conflict"),
            "update_count": sum(1 for f in field_diffs if f["state"] in ("update", "new")),
        })

    # Impact analysis on watches, factors, briefing, weekly reports (and unconfirmed dependencies!)
    affected_watches: list[dict[str, Any]] = []
    if affected_metric_keys:
        w_rows = list(
            (
                await session.execute(
                    select(MetricWatch).where(MetricWatch.metric_key.in_(affected_metric_keys))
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
                "still_running_old_approved_definition": True,
            })

    affected_factors = [
        {"candidate_key": fc.candidate_key, "label": fc.label}
        for fc in (
            await session.execute(
                select(ModelingCandidate).where(
                    ModelingCandidate.workspace_id == workspace_id,
                    ModelingCandidate.kind == "factor_link",
                )
            )
        ).scalars().all()
        if str((fc.payload or {}).get("parent_metric_key") or "") in set(affected_candidate_keys) | affected_metric_keys
    ]

    await session.commit()

    # Re-verify ONLY affected candidates (never unnecessary full re-run!)
    reverify = (
        await verify_workspace_candidates(session, workspace_id, candidate_keys=affected_candidate_keys)
        if affected_candidate_keys
        else {"ok": True, "verified_count": 0, "failed_count": 0, "unverified_count": 0, "results": []}
    )

    return {
        "ok": True,
        "document": doc_dict,
        "version_label": version_label,
        "live_unchanged_notice": "新版文档导入仅生成三方差异候选，未修改任何现网生效口径，运行中的监控任务仍按原核准定义持续运行。",
        "diff_items": diff_items,
        "impact_analysis": {
            "affected_metrics": sorted(affected_metric_keys),
            "affected_factors": affected_factors,
            "affected_watches": affected_watches,
            "affected_dashboards_and_reports": [],
            "reverified_only_affected": affected_candidate_keys,
        },
        "verification": reverify,
    }


def _sanitize_excerpt(text: str, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


async def apply_v2_diff_decisions(
    session: AsyncSession,
    *,
    workspace_id: str,
    candidate_key: str,
    accept_fields: Sequence[str] = (),
    reject_fields: Sequence[str] = (),
    review_ref: str | None = None,
    actor: str = "modeling_user",
) -> dict[str, Any]:
    """Selectively accept/reject v2 diff fields while protecting unaccepted local overrides."""
    await reserve_workspace_write(session, workspace_id)
    cand = (
        await session.execute(
            select(ModelingCandidate).execution_options(populate_existing=True).where(
                ModelingCandidate.workspace_id == workspace_id,
                ModelingCandidate.kind == "metric",
                ModelingCandidate.candidate_key == candidate_key,
            )
        )
    ).scalar_one_or_none()
    if cand is None:
        raise ValueError(f"找不到指标候选「{candidate_key}」")

    payload = copy.deepcopy(dict(cand.payload or {}))
    if review_ref is not None and review_ref != revision_review_ref(cand):
        raise MonitoringConflictError("规范或指标已经更新，请刷新并重新核对后再确认。", code="modeling_review_changed")
    pending = payload.get("_pending_v2_diff")
    if not isinstance(pending, Mapping):
        raise MonitoringValidationError("该候选不存在待处理的新版规范差异", code="no_pending_v2_diff")

    accept_set = set(accept_fields)
    reject_set = set(reject_fields)
    known = {f.get("field") for f in pending.get("fields") or []}
    if review_ref and (accept_set & reject_set or (accept_set | reject_set) - known or not (accept_set | reject_set)):
        raise MonitoringValidationError("请重新核对要采纳或保留的内容。", code="invalid_review_decision")
    applied: list[str] = []
    rejected: list[str] = []
    overrides = list(cand.local_override_fields or [])

    remaining_fields: list[dict[str, Any]] = []
    for f in pending.get("fields") or []:
        fname = str(f.get("field") or "")
        if fname in accept_set:
            if review_ref and payload.get(fname) != f.get("local_l"):
                raise MonitoringConflictError("该字段已经修改，请重新导入规范并核对。", code="modeling_review_changed")
            if f.get("state") == "missing":
                raise MonitoringValidationError(f"字段「{fname}」属于新版漏提取，禁止当作删除接受", code="missing_field_not_acceptable")
            payload[fname] = f.get("revised_r")
            applied.append(fname)
        elif f.get("state") == "missing":
            # A field omitted by the revised document is neither a deletion nor an explicit override.
            continue
        elif fname in reject_set:
            # Mark rejected field as explicitly protected local override!
            if fname not in overrides:
                overrides.append(fname)
            rejected.append(fname)
        else:
            remaining_fields.append(dict(f))

    if remaining_fields:
        payload["_pending_v2_diff"] = {**dict(pending), "fields": remaining_fields}
    else:
        payload.pop("_pending_v2_diff", None)

    cand.payload = payload
    cand.local_override_fields = overrides
    cand.decided_by = actor
    cand.decided_at = utcnow()
    cand.revision = int(cand.revision or 1) + 1
    cand.updated_at = utcnow()
    # The publish endpoint checks the workspace revision. An older preview must not publish these edits.
    ws = await session.get(ModelingWorkspace, workspace_id, populate_existing=True)
    if ws is None:
        raise ValueError("找不到要维护的工作区")
    ws.revision = int(ws.revision or 1) + 1
    ws.updated_at = utcnow()

    reverify_keys: list[str] = []
    unmapped_rules: list[str] = []
    if rejected:
        conflicts = await session.scalars(select(ModelingQuestion).where(
            ModelingQuestion.workspace_id == workspace_id,
            ModelingQuestion.category == "v2_diff",
            ModelingQuestion.status.in_(("open", "delegated")),
        ))
        for q in conflicts:
            if candidate_key not in (q.blocks_candidate_keys or []):
                continue
            field = (q.impact_summary or {}).get("field")
            if field not in rejected or not any(p.get("doc_id") == pending.get("doc_id") for p in q.provenance or []):
                continue
            now = utcnow()
            q.status, q.selected_option = "answered", "keep_local"
            q.answered_at, q.answered_by = now, actor
            q.answer_reason = "核对新版业务规范后保留原值"
            q.audit_log = [*(q.audit_log or []), {
                "action": "v2_diff_rejected", "field": field, "selected_option": q.selected_option,
                "at": now.isoformat(), "actor": actor,
            }]
            q.revision = int(q.revision or 1) + 1
            q.updated_at = now
            reverify_keys.append(candidate_key)

    if applied:
        from app.modeling.compiler import apply_business_rules_to_candidate

        # Unified rule compilation path: accepting v2 rule changes MUST recompile
        # executable SQL + reconcile_spec, invalidate old verification, and sync affected questions & factors!
        unmapped_rules = apply_business_rules_to_candidate(cand)
        cand.verification_status = "unverified"
        cand.blocks_formal_alert = True
        if cand.status in ("verified", "published"):
            cand.status = "confirmed"
        if candidate_key not in reverify_keys:
            reverify_keys.append(candidate_key)

        # Keep event-sourced ModelingQuestion answers & _pre_question_base synchronized so later withdraws never revert v2!
        now = utcnow()
        ws_qs = list(
            (
                await session.execute(
                    select(ModelingQuestion).where(ModelingQuestion.workspace_id == workspace_id)
                )
            ).scalars().all()
        )
        synced_fields: set[str] = set()
        for q in ws_qs:
            if candidate_key not in (q.blocks_candidate_keys or []):
                continue
            if q.category == "v2_diff" and not any(p.get("doc_id") == pending.get("doc_id") for p in q.provenance or []):
                continue
            for fname in applied:
                new_val = (cand.payload or {}).get(fname)
                matched_opt = None
                for opt in q.options or []:
                    if not isinstance(opt, Mapping):
                        continue
                    ap = opt.get("applies_patch") if isinstance(opt.get("applies_patch"), Mapping) else {}
                    rp = opt.get("rule_patch") if isinstance(opt.get("rule_patch"), Mapping) else {}
                    c_patch = ap.get(candidate_key) if isinstance(ap.get(candidate_key), Mapping) else rp
                    if isinstance(c_patch, Mapping) and c_patch.get(fname) == new_val:
                        matched_opt = opt
                        break
                if matched_opt is not None:
                    q.status = "answered"
                    q.selected_option = str(matched_opt.get("key") or "")
                    q.answered_by = actor
                    q.answered_at = now
                    q.answer_reason = f"新版规范差异确认采用：{fname}={new_val}"
                    q_audit = list(q.audit_log or [])
                    q_audit.append({
                        "action": "v2_diff_accepted",
                        "field": fname,
                        "new_value": new_val,
                        "selected_option": q.selected_option,
                        "actor": actor,
                        "at": now.isoformat(),
                    })
                    q.audit_log = q_audit
                    q.revision = int(q.revision or 1) + 1
                    q.updated_at = now
                    synced_fields.add(fname)

        p_cur = copy.deepcopy(dict(cand.payload or {}))
        if isinstance(p_cur.get("_pre_question_base"), Mapping):
            base_copy = copy.deepcopy(dict(p_cur["_pre_question_base"]))
            for fname in applied:
                if fname not in synced_fields:
                    base_copy[fname] = copy.deepcopy(p_cur.get(fname))
            p_cur["_pre_question_base"] = base_copy
            cand.payload = p_cur

        # Propagate rule changes to dependent factor children & factor_link candidates so closure stays synchronized!
        rule_fields_applied = [f for f in ("cross_day_attribution", "deduction_date_rule", "capacity_dedup_rule") if f in applied]
        if rule_fields_applied:
            all_ws_cands = list(
                (
                    await session.execute(
                        select(ModelingCandidate).where(ModelingCandidate.workspace_id == workspace_id)
                    )
                ).scalars().all()
            )
            by_key = {c.candidate_key: c for c in all_ws_cands}
            for fc in all_ws_cands:
                if fc.kind != "factor_link":
                    continue
                fp = dict(fc.payload or {})
                if str(fp.get("parent_metric_key") or "") not in (candidate_key, str(cand.target_ref or "")):
                    continue
                for fk in fp.get("factor_metric_keys") or []:
                    child = by_key.get(str(fk))
                    if child is None or child.kind != "metric":
                        continue
                    cp = copy.deepcopy(dict(child.payload or {}))
                    cbp = (cp.get("technical") or {}).get("semantic_blueprint") or {}
                    child_changed = False
                    for rf in rule_fields_applied:
                        if rf == "deduction_date_rule" and not (cbp.get("deduction") or cbp.get("available_deduction")):
                            continue
                        if rf == "deduction_date_rule" and not cbp.get("deduction"):
                            continue
                        cp[rf] = (cand.payload or {}).get(rf)
                        child_changed = True
                    if child_changed:
                        child.payload = cp
                        apply_business_rules_to_candidate(child)
                        child.verification_status = "unverified"
                        child.blocks_formal_alert = True
                        child.revision = int(child.revision or 1) + 1
                        child.updated_at = now
                        if child.candidate_key not in reverify_keys:
                            reverify_keys.append(child.candidate_key)
                fc.verification_status = "unverified"
                fc.updated_at = now
                if fc.candidate_key not in reverify_keys:
                    reverify_keys.append(fc.candidate_key)

    await session.commit()

    reverify = await verify_workspace_candidates(session, workspace_id, candidate_keys=reverify_keys) if reverify_keys else None
    return {
        "ok": True,
        "candidate_key": candidate_key,
        "accepted_fields": applied,
        "rejected_fields": rejected,
        "remaining_diff_count": len(remaining_fields),
        "local_override_fields": overrides,
        "unmapped_rules": unmapped_rules,
        "recompiled": bool(applied),
        "verification": reverify,
    }


# ---------------------------------------------------------------------------
# §5.3 New Business Objects & Unknown Event/Reason Code Maintenance Scanner
# ---------------------------------------------------------------------------


async def scan_maintenance_drift(
    session: AsyncSession,
    *,
    workspace_id: str,
    known_event_codes: Sequence[str] = (),
    principal: Any = None,
) -> dict[str, Any]:
    """Scan authorized datasources for newly appeared business objects & unrecognized event/reason codes.

    High-risk mappings enter the business confirmation queue (`ModelingQuestion`).
    Previously rejected codes/objects (with recorded reason) are skipped to avoid repeat nagging!
    """
    ws = await session.get(ModelingWorkspace, workspace_id)
    if ws is None:
        raise ValueError(f"找不到建模工作区「{workspace_id}」")

    all_ents = await list_entities(session)
    existing_cands = list(
        (
            await session.execute(
                select(ModelingCandidate).where(ModelingCandidate.workspace_id == workspace_id)
            )
        ).scalars().all()
    )
    rejected_keys = {c.candidate_key for c in existing_cands if c.status == "rejected"}
    known_ev_set = {str(x).strip().upper() for x in known_event_codes if str(x).strip()}
    # Also treat already confirmed/published unknown_code candidates as known
    for c in existing_cands:
        if c.kind == "unknown_code" and c.status in ("confirmed", "published"):
            code_v = str((c.payload or {}).get("code") or "").strip().upper()
            if code_v:
                known_ev_set.add(code_v)

    new_objects_found: list[dict[str, Any]] = []
    unknown_codes_found: list[dict[str, Any]] = []
    suppressed_rejected: list[str] = []

    for sid in ws.source_ids or []:
        ds = await session.get(DataSource, str(sid))
        if ds is None or not ds.enabled:
            continue

        # 1. Scan CanonicalEntity bindings for new objects not yet registered in `entity.members`!
        for ent in all_ents:
            bound_cols = [
                b
                for b in (ent.bindings or [])
                if isinstance(b, Mapping)
                and str(b.get("source_id") or "") == ds.id
                and str(b.get("status") or "") in ("confirmed", "verified")
            ]
            if not bound_cols:
                continue
            known_member_codes = {
                str(m.get("value") or "").strip()
                for m in (ent.members or [])
                if isinstance(m, Mapping) and m.get("value")
            }
            for m in ent.members or []:
                if isinstance(m, Mapping) and isinstance(m.get("source_codes"), Mapping):
                    sc = m["source_codes"].get(ds.name)
                    if sc:
                        known_member_codes.add(str(sc).strip())

            b0 = bound_cols[0]
            tbl = str(b0.get("table_name") or "")
            col = str(b0.get("column_name") or "")
            if not tbl or not col:
                continue
            try:
                res = await run_query(
                    ds,
                    f"SELECT DISTINCT {col} FROM {tbl} WHERE {col} IS NOT NULL LIMIT 200",
                    limits=QueryLimits(timeout_seconds=8, max_rows=200),
                )
            except Exception:  # noqa: BLE001
                continue
            for r in res.rows or []:
                val = str(r[0]).strip() if (r and r[0] is not None) else ""
                if not val or val in known_member_codes:
                    continue
                ckey = f"new_obj:{ent.key}:{val}"
                if ckey in rejected_keys:
                    suppressed_rejected.append(ckey)
                    continue
                await _upsert_candidate(
                    session,
                    workspace_id=workspace_id,
                    kind="entity",
                    candidate_key=ckey,
                    label=f"新增{ent.label}「{val}」",
                    epistemic_type="data_mapping",
                    payload={
                        "parent_entity_key": ent.key,
                        "new_member_value": val,
                        "business_summary": f"在已授权数据表「{tbl}」中发现未登记的新增{ent.label}编码「{val}」",
                        "technical": {"entity_key": ent.key, "source_id": ds.id, "table_name": tbl, "column_name": col, "value": val},
                    },
                    provenance=[{"doc_title": "数据增量巡检", "version_label": "live", "location": f"{tbl}.{col}", "excerpt": f"新出现编码：{val}"}],
                )
                await _upsert_question(
                    session,
                    workspace_id=workspace_id,
                    question_key=f"new_object:{ent.key}:{val}",
                    category="new_object",
                    priority="medium",
                    assigned_role="business_owner",
                    title=f"发现新增{ent.label}「{val}」，是否纳入业务对象目录与逐对象监控范围？",
                    business_context=f"系统在业务数据中检测到尚未登记的{ent.label}「{val}」。请确认其业务归属与是否纳入日常监控。",
                    recommended_option="include_member",
                    options=[
                        {
                            "key": "include_member",
                            "label": f"确认纳入「{ent.label}」目录并允许监控跟踪（推荐）",
                            "business_effect": "登记为正式业务对象，初始期标为历史不足待积累基线",
                            "rule_patch": {"approved_for_monitoring": True},
                        },
                        {
                            "key": "test_or_ignore",
                            "label": "仅限试产/临时测试对象，暂不纳入正式告警",
                            "business_effect": "保留记录但不触发正式异常告警",
                            "rule_patch": {"approved_for_monitoring": False},
                        },
                    ],
                    provenance=[{"doc_title": "数据增量巡检", "version_label": "live", "location": f"{tbl}.{col}", "excerpt": f"新增对象编码 {val}"}],
                    sample_comparison={"entity": ent.label, "code": val},
                    impact_summary={"entity_key": ent.key, "affects_per_object_watches": True},
                    blocks_candidate_keys=[ckey],
                )
                new_objects_found.append({"candidate_key": ckey, "entity_key": ent.key, "entity_label": ent.label, "code": val})

            # 2. Scan entity's event_bindings for unrecognized event/reason codes!
            for eb in ent.event_bindings or []:
                if not isinstance(eb, Mapping) or str(eb.get("source_id") or "") != ds.id:
                    continue
                etbl = str(eb.get("table_name") or "")
                ecol = str(eb.get("event_type_column") or "")
                if not etbl or not ecol:
                    continue
                try:
                    ev_res = await run_query(
                        ds,
                        f"SELECT {ecol}, COUNT(*) FROM {etbl} WHERE {ecol} IS NOT NULL GROUP BY {ecol} ORDER BY COUNT(*) DESC LIMIT 100",
                        limits=QueryLimits(timeout_seconds=8, max_rows=100),
                    )
                except Exception:  # noqa: BLE001
                    continue
                for r in ev_res.rows or []:
                    code_s = str(r[0]).strip() if (r and r[0] is not None) else ""
                    cnt = int(r[1] or 0) if (r and len(r) > 1) else 0
                    if not code_s or (known_ev_set and code_s.upper() in known_ev_set):
                        continue
                    ckey = f"unknown_code:{ent.key}:{code_s}"
                    if ckey in rejected_keys:
                        suppressed_rejected.append(ckey)
                        continue
                    # Unknown identifiers are opaque until a business owner confirms their meaning.
                    suggested_cat = "未分类业务事件（待业务确认）"

                    await _upsert_candidate(
                        session,
                        workspace_id=workspace_id,
                        kind="unknown_code",
                        candidate_key=ckey,
                        label=f"未知事件编码「{code_s}」",
                        epistemic_type="statistical_association",
                        payload={
                            "entity_key": ent.key,
                            "code": code_s,
                            "occurrence_count": cnt,
                            "suggested_category": suggested_cat,
                            "business_summary": f"在事件流中检测到未登记编码「{code_s}」（出现 {cnt} 次），建议归类为：{suggested_cat}",
                            "technical": {"source_id": ds.id, "table_name": etbl, "column_name": ecol, "code": code_s},
                        },
                        provenance=[{"doc_title": "事件编码巡检", "version_label": "live", "location": f"{etbl}.{ecol}", "excerpt": f"编码 {code_s} 共 {cnt} 条"}],
                    )
                    await _upsert_question(
                        session,
                        workspace_id=workspace_id,
                        question_key=f"unknown_code:{ent.key}:{code_s}",
                        category="unknown_code",
                        priority="medium",
                        assigned_role="business_owner",
                        title=f"发现未登记的事件/原因编码「{code_s}」（共 {cnt} 条），应归入哪类业务事件？",
                        business_context=f"系统建议归类为「{suggested_cat}」。如属于正常例行操作请标为背景事件以免干扰归因，驳回后将记住理由不再重复打扰。",
                        recommended_option="map_anomaly_event",
                        options=[
                            {
                                "key": "map_anomaly_event",
                                "label": f"确认纳入异常排查线索（归类：{suggested_cat}）",
                                "business_effect": "后续异常归因可引用该编码作为证据线索（仍须现场核实）",
                                "rule_patch": {"mapped_category": suggested_cat, "is_background_noise": False},
                            },
                            {
                                "key": "mark_background_routine",
                                "label": "标为例行背景事件（归因时自动降噪）",
                                "business_effect": "不作为异常原因线索推送给业务负责人",
                                "rule_patch": {"mapped_category": "routine_background", "is_background_noise": True},
                            },
                        ],
                        provenance=[{"doc_title": "事件编码巡检", "version_label": "live", "location": f"{etbl}.{ecol}", "excerpt": f"{code_s} ({cnt} 条)"}],
                        sample_comparison={"code": code_s, "count": cnt, "suggested_category": suggested_cat},
                        impact_summary={"entity_key": ent.key, "event_code": code_s},
                        blocks_candidate_keys=[ckey],
                    )
                    unknown_codes_found.append({
                        "candidate_key": ckey,
                        "entity_key": ent.key,
                        "code": code_s,
                        "count": cnt,
                        "suggested_category": suggested_cat,
                    })

    await session.commit()
    return {
        "ok": True,
        "workspace_id": workspace_id,
        "new_objects": new_objects_found,
        "unknown_codes": unknown_codes_found,
        "suppressed_rejected_keys": suppressed_rejected,
    }


# ---------------------------------------------------------------------------
# §5.4 Review Experience Retrieval (Read-Only Historical Case Memory for Investigations)
# ---------------------------------------------------------------------------


async def retrieve_review_case_memory(
    session: AsyncSession,
    *,
    metric_key: str,
    scope: Mapping[str, Any] | None = None,
    definition_hash: str | None = None,
    principal: Any = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Retrieve past human-confirmed field explanations matching metric, scope, permissions & caliber version.

    Strict safety invariants:
    - Strictly READ-ONLY reference for subsequent investigations; NEVER alters formal formulas, watch thresholds,
      or current incident conclusions.
    - Respects caller's authorized datasources (`authorized_metric_source_ids`).
    - Cites original `incident_id`, review `actor`, `evidence_refs`, and whether `definition_hash` matches.
    """
    # A loose text match cannot identify a compatible source or an approved revision.
    # In case-enabled deployments, retrieve methods separately against the sealed current Run.
    from app.monitoring.cases import enabled as cases_enabled
    if cases_enabled():
        return []

    try:
        metric = await get_metric(session, metric_key)
    except Exception:  # noqa: BLE001
        return []

    if principal is not None:
        from app.auth.chat_policy import restricted_actor

        if await restricted_actor(session, principal):
            permitted = await authorized_metric_source_ids(session, principal)
            if metric.source_id not in permitted:
                return []

    stmt = (
        select(MetricIncidentEvent, MetricIncident)
        .join(MetricIncident, MetricIncidentEvent.incident_id == MetricIncident.id)
        .where(
            MetricIncident.metric_key == metric_key,
            MetricIncidentEvent.action.in_(("confirm", "note", "resolve", "reject")),
        )
        .order_by(desc(MetricIncidentEvent.created_at))
        .limit(40)
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return []

    # Build scope match tokens
    scope_tokens = {str(v).strip().lower() for v in (scope or {}).values() if str(v or "").strip()}
    results: list[dict[str, Any]] = []
    seen_inc: set[str] = set()

    for ev, inc in rows:
        meta = dict(ev.meta or {})
        note = str(meta.get("root_cause_note") or ev.reason or "").strip()
        if not note or inc.id in seen_inc:
            continue

        # Check scope overlap (if caller passed specific scope values, prefer exact/overlapping scope matches)
        inc_scope_lbl = str(inc.scope_label or "").lower()
        scope_matched = (not scope_tokens) or any(tok in inc_scope_lbl for tok in scope_tokens)
        if scope_tokens and not scope_matched:
            continue

        # Check watch version's definition_hash compatibility if known
        caliber_compatible = True
        if definition_hash:
            from app.db.models_monitoring import MetricWatchVersion

            wv = (
                await session.execute(
                    select(MetricWatchVersion).where(
                        MetricWatchVersion.watch_id == inc.watch_id,
                        MetricWatchVersion.version == inc.watch_version,
                    )
                )
            ).scalar_one_or_none()
            if wv is not None and wv.definition_hash and wv.definition_hash != definition_hash:
                caliber_compatible = False

        seen_inc.add(inc.id)
        results.append({
            "incident_id": inc.id,
            "case_incident_id": inc.id,
            "period_range": f"{inc.first_period} ~ {inc.latest_period}",
            "scope_label": inc.scope_label,
            "action": ev.action,
            "review_action": ev.action,
            "actor": ev.actor,
            "reviewer": ev.actor,
            "created_at": ev.created_at.isoformat() if ev.created_at else None,
            "reviewed_at": ev.created_at.isoformat() if ev.created_at else None,
            "root_cause_note": note,
            "field_explanation": note,
            "reason": str(ev.reason or ""),
            "improvement_action": str(meta.get("improvement_action") or ""),
            "data_issue_flag": bool(meta.get("data_issue_flag", False)),
            "evidence_refs": list(ev.evidence_refs or []),
            "caliber_compatible": caliber_compatible,
            "advisory_only": True,
            "usage_disclaimer": "历史同类人工复核案例仅供参考，不直接改写本期指标口径、监控阈值或当前异常结论。",
        })
        if len(results) >= limit:
            break

    return results
