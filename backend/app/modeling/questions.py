"""Business Confirmation Queue (`questions.py`).

Handles answering, deferring, delegating to tech, rejecting with reason, and withdrawing
business confirmation cards:
- Pure business-language UX (never forces business users to write SQL or JSON).
- Answering updates ONLY affected candidates, records local override protection, triggers scoped
  re-verification, leaves an append-only audit trail, and supports clean `withdraw` (undo).
- Free-text custom answers that cannot map to a supported deterministic rule are NEVER executed
  as SQL — they automatically route to `tech_builder` (`status="delegated"`).
- Unresolved questions block ONLY `blocks_candidate_keys`, letting unrelated candidates move forward.
"""
from __future__ import annotations

from collections.abc import Mapping
import copy
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import utcnow
from app.db.models_modeling import ModelingCandidate, ModelingQuestion, ModelingWorkspace
from app.modeling.compiler import apply_business_rules_to_candidate
from app.modeling.transactions import reserve_workspace_write, sqlite_busy
from app.modeling.verifier import verify_workspace_candidates
from app.monitoring.store import MonitoringConflictError, MonitoringValidationError


def serialize_question(q: ModelingQuestion) -> dict[str, Any]:
    return {
        "id": q.id,
        "workspace_id": q.workspace_id,
        "question_key": q.question_key,
        "category": q.category,
        "priority": q.priority,
        "assigned_role": q.assigned_role,
        "title": q.title,
        "business_context": q.business_context,
        "recommended_option": q.recommended_option,
        "options": list(q.options or []),
        "provenance": list(q.provenance or []),
        "sample_comparison": dict(q.sample_comparison or {}),
        "impact_summary": dict(q.impact_summary or {}),
        "blocks_candidate_keys": list(q.blocks_candidate_keys or []),
        "status": q.status,
        "selected_option": q.selected_option,
        "custom_answer": q.custom_answer,
        "answer_reason": q.answer_reason,
        "answered_by": q.answered_by,
        "answered_at": q.answered_at.isoformat() if q.answered_at else None,
        "can_withdraw": q.status in ("answered", "rejected", "deferred", "delegated"),
        "audit_log": list(q.audit_log or []),
        "revision": q.revision,
    }


def _apply_option_patch_to_candidate(
    cand: ModelingCandidate,
    *,
    patch: Mapping[str, Any],
    actor: str,
    reason: str,
) -> None:
    """Apply a deterministic structured patch from a confirmed option to an isolated candidate."""
    payload = dict(cand.payload or {})
    tech = dict(payload.get("technical") or {})
    overrides = list(cand.local_override_fields or [])

    for k, v in patch.items():
        if k == "technical" and isinstance(v, Mapping):
            for tk, tv in v.items():
                tech[tk] = tv
                path = f"technical.{tk}"
                if path not in overrides:
                    overrides.append(path)
        elif k == "applicable_scope" and isinstance(v, Mapping):
            cand.applicable_scope = {**(cand.applicable_scope or {}), **dict(v)}
            if "applicable_scope" not in overrides:
                overrides.append("applicable_scope")
        else:
            payload[k] = v
            if k not in overrides:
                overrides.append(k)

    payload["technical"] = tech
    cand.payload = payload
    cand.local_override_fields = overrides
    if cand.status in ("proposed", "conflict"):
        cand.status = "confirmed"
    cand.decision_reason = reason or cand.decision_reason
    cand.decided_by = actor
    cand.decided_at = utcnow()
    cand.revision = int(cand.revision or 1) + 1
    cand.updated_at = utcnow()


async def _recompute_candidate_from_answered_questions(
    session: AsyncSession,
    *,
    workspace_id: str,
    cand: ModelingCandidate,
    actor: str,
    now: Any,
) -> list[str]:
    """Event-sourced recomputation of a candidate from its base state + ALL currently answered questions.

    Withdrawing one question removes ONLY that question's patch & override key while preserving EVERY
    other still-answered question's rules, local_override_fields, and recompiled executable SQL!
    """
    payload = copy.deepcopy(dict(cand.payload or {}))
    # A pending comparison is active work, never part of the old rules restored by a withdrawal.
    pending = payload.pop("_pending_v2_diff", None)
    # Capture pristine pre-question base payload & scope on first question mutation
    if "_pre_question_base" not in payload:
        base_snap = {k: v for k, v in payload.items() if k != "_pre_question_base"}
        payload["_pre_question_base"] = copy.deepcopy(base_snap)
        payload["_pre_question_scope"] = copy.deepcopy(dict(cand.applicable_scope or {}))
        payload["_pre_question_overrides"] = list(cand.local_override_fields or [])

    payload["_pre_question_base"].pop("_pending_v2_diff", None)
    base_payload = copy.deepcopy(dict(payload["_pre_question_base"]))
    if pending:
        base_payload["_pending_v2_diff"] = pending
    if payload.get("requires_reanalysis"):
        base_payload["requires_reanalysis"] = True
    base_scope = copy.deepcopy(dict(payload.get("_pre_question_scope") or {}))
    base_overrides = list(payload.get("_pre_question_overrides") or [])

    # Preserve metadata keys
    base_payload["_pre_question_base"] = copy.deepcopy(payload["_pre_question_base"])
    base_payload["_pre_question_scope"] = copy.deepcopy(base_scope)
    base_payload["_pre_question_overrides"] = list(base_overrides)

    # Fetch ALL currently answered questions in this workspace affecting this candidate (in chronological order)
    all_answered = list(
        (
            await session.execute(
                select(ModelingQuestion)
                .where(
                    ModelingQuestion.workspace_id == workspace_id,
                    ModelingQuestion.status == "answered",
                )
                .order_by(ModelingQuestion.answered_at.asc(), ModelingQuestion.updated_at.asc())
            )
        ).scalars().all()
    )

    cand.payload = base_payload
    cand.applicable_scope = base_scope
    cand.local_override_fields = list(base_overrides)

    applied_any = False
    for aq in all_answered:
        if cand.candidate_key not in (aq.blocks_candidate_keys or []):
            continue
        opts = [o for o in (aq.options or []) if isinstance(o, Mapping)]
        chosen = next((o for o in opts if str(o.get("key")) == str(aq.selected_option or "")), None)
        if chosen is None:
            continue
        applies_map = chosen.get("applies_patch") if isinstance(chosen.get("applies_patch"), Mapping) else {}
        default_rule_patch = chosen.get("rule_patch") if isinstance(chosen.get("rule_patch"), Mapping) else {}
        c_patch = applies_map.get(cand.candidate_key) if isinstance(applies_map.get(cand.candidate_key), Mapping) else default_rule_patch
        if c_patch:
            eff_patch = copy.deepcopy(dict(c_patch))
            if cand.kind == "event_binding" or aq.category == "event_mapping":
                rule_src = str(eff_patch.get("rule_source") or f"confirmed_option:{aq.selected_option}")
                rule_ver = f"q:{aq.question_key}:rev{aq.revision}:{aq.selected_option}"
                eff_patch.setdefault("rule_source", rule_src)
                eff_patch["rule_version"] = rule_ver
                tech_p = dict(eff_patch.get("technical") or {}) if isinstance(eff_patch.get("technical"), Mapping) else {}
                tech_p.setdefault("rule_source", rule_src)
                tech_p["rule_version"] = rule_ver
                if eff_patch.get("event_window_lag_periods") is not None:
                    tech_p["event_window_lag_periods"] = int(eff_patch["event_window_lag_periods"])
                if eff_patch.get("require_onsite_confirmation") is not None:
                    tech_p["require_onsite_confirmation"] = bool(eff_patch["require_onsite_confirmation"])
                eff_patch["technical"] = tech_p
            _apply_option_patch_to_candidate(
                cand,
                patch=eff_patch,
                actor=aq.answered_by or actor,
                reason=aq.answer_reason or str(chosen.get("label") or ""),
            )
            applied_any = True

    # Recompile executable SQL & reconcile_spec from active confirmed rules (or restore original if all withdrawn!)
    unmapped_rules = apply_business_rules_to_candidate(cand)
    if not applied_any and cand.status in ("confirmed", "verified"):
        cand.status = "proposed"
    elif applied_any and cand.status in ("proposed", "conflict"):
        cand.status = "confirmed"
    cand.verification_status = "unverified"
    cand.blocks_formal_alert = cand.kind == "metric"
    cand.revision = int(cand.revision or 1) + 1
    cand.updated_at = now
    return unmapped_rules


async def resolve_modeling_question(
    session: AsyncSession,
    *,
    workspace_id: str,
    question_id: str,
    action: str,
    expected_revision: int,
    actor: str,
    actor_role: str = "user",
    selected_option: str | None = None,
    custom_answer: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """Process a business user's decision on a confirmation card, update affected candidates & re-verify."""
    await reserve_workspace_write(session, workspace_id)
    q = await session.get(ModelingQuestion, question_id, populate_existing=True)
    if q is None or q.workspace_id != workspace_id:
        raise ValueError(f"找不到待确认问题「{question_id}」")

    act = str(action or "").strip().lower()
    if act not in ("answer", "defer", "delegate", "reject", "withdraw"):
        raise MonitoringValidationError(f"不支持的问题处置动作「{act}」", code="invalid_question_action")

    if q.category == "v2_diff" and q.status == "withdrawn":
        raise MonitoringConflictError(
            "这份规范已被新版替代，请重新核对最新内容。", code="modeling_review_changed", current_revision=q.revision,
        )
    if q.revision != expected_revision:
        raise MonitoringConflictError(
            "该待确认问题已被其他人更新，请刷新后重试",
            code="revision_conflict",
            current_revision=q.revision,
        )

    now = utcnow()
    audit = list(q.audit_log or [])
    reverify_keys: list[str] = []
    delegated_note: str | None = None

    # Fetch affected candidates ONLY (never touch unrelated candidates!)
    blocked_keys = [str(k) for k in (q.blocks_candidate_keys or []) if str(k)]
    affected_cands: list[ModelingCandidate] = []
    if blocked_keys:
        affected_cands = list(
            (
                await session.execute(
                    select(ModelingCandidate).where(
                        ModelingCandidate.workspace_id == workspace_id,
                        ModelingCandidate.candidate_key.in_(blocked_keys),
                    )
                )
            ).scalars().all()
        )

    if act == "withdraw":
        if q.status == "open":
            raise MonitoringValidationError("该问题尚未答复，无需撤回", code="nothing_to_withdraw")
        # Mark THIS question open FIRST, then event-source recompute each affected candidate
        # from ONLY the remaining answered questions (never clobbers other questions' decisions!)
        q.status = "open"
        q.selected_option = None
        q.custom_answer = ""
        q.answer_reason = reason.strip()
        q.answered_by = None
        q.answered_at = None
        await session.flush()
        for c_row in affected_cands:
            await _recompute_candidate_from_answered_questions(
                session, workspace_id=workspace_id, cand=c_row, actor=actor, now=now
            )
            reverify_keys.append(c_row.candidate_key)
        audit.append({
            "action": "withdraw",
            "actor": actor,
            "role": actor_role,
            "reason": reason.strip() or "业务人员撤回先前决定并重新打开确认",
            "at": now.isoformat(),
        })
    elif act == "defer":
        q.status = "deferred"
        q.answer_reason = reason.strip() or "暂缓处理，待补充现场信息后确认"
        q.answered_by = actor
        q.answered_at = now
        for c in affected_cands:
            if c.status not in ("published", "rejected"):
                c.status = "deferred"
                c.updated_at = now
        audit.append({"action": "defer", "actor": actor, "role": actor_role, "reason": q.answer_reason, "at": now.isoformat()})
    elif act == "delegate":
        q.status = "delegated"
        q.assigned_role = "tech_builder"
        q.custom_answer = custom_answer.strip()
        q.answer_reason = reason.strip() or "已转交技术人员处理底层规则映射"
        q.answered_by = actor
        q.answered_at = now
        for c in affected_cands:
            if c.status not in ("published", "rejected"):
                c.status = "delegated_to_tech"
                c.updated_at = now
        audit.append({"action": "delegate", "actor": actor, "role": actor_role, "reason": q.answer_reason, "at": now.isoformat()})
    elif act == "reject":
        if not reason.strip():
            raise MonitoringValidationError("驳回候选建议必须填写具体业务理由（用于避免后续重复打扰）", code="reject_reason_required")
        q.previous_answer = {
            "candidate_snapshots": [
                {
                    "candidate_key": c.candidate_key,
                    "payload": dict(c.payload or {}),
                    "applicable_scope": dict(c.applicable_scope or {}),
                    "status": c.status,
                    "local_override_fields": list(c.local_override_fields or []),
                }
                for c in affected_cands
            ]
        }
        q.status = "rejected"
        q.answer_reason = reason.strip()
        q.answered_by = actor
        q.answered_at = now
        for c in affected_cands:
            c.status = "rejected"
            c.decision_reason = reason.strip()
            c.decided_by = actor
            c.decided_at = now
            c.updated_at = now
        audit.append({"action": "reject", "actor": actor, "role": actor_role, "reason": reason.strip(), "at": now.isoformat()})
    else:
        # act == "answer"
        opts = [o for o in (q.options or []) if isinstance(o, Mapping)]
        chosen = next((o for o in opts if str(o.get("key")) == str(selected_option or "")), None)

        # Save snapshots for undo (`withdraw`)
        q.previous_answer = {
            "candidate_snapshots": [
                {
                    "candidate_key": c.candidate_key,
                    "payload": dict(c.payload or {}),
                    "applicable_scope": dict(c.applicable_scope or {}),
                    "status": c.status,
                    "local_override_fields": list(c.local_override_fields or []),
                }
                for c in affected_cands
            ]
        }

        # Free-text custom answer without a matching deterministic option -> NEVER execute as SQL; route to tech_builder!
        if chosen is None and custom_answer.strip():
            q.status = "delegated"
            q.assigned_role = "tech_builder"
            q.selected_option = "__custom__"
            q.custom_answer = custom_answer.strip()
            q.answer_reason = reason.strip() or "业务自填规则超出当前受支持配置模板，已安全转交技术人员实现（禁止直接将自由文本执行为 SQL）"
            q.answered_by = actor
            q.answered_at = now
            delegated_note = q.answer_reason
            for c in affected_cands:
                c.status = "delegated_to_tech"
                c.decision_reason = q.answer_reason
                c.updated_at = now
            audit.append({
                "action": "answer_delegated_to_tech",
                "actor": actor,
                "role": actor_role,
                "custom_answer": custom_answer.strip(),
                "reason": q.answer_reason,
                "at": now.isoformat(),
            })
        elif chosen is None:
            raise MonitoringValidationError("请选择一个确认选项或填写补充说明", code="option_required")
        else:
            q.status = "answered"
            q.selected_option = str(chosen["key"])
            q.custom_answer = custom_answer.strip()
            q.answer_reason = reason.strip() or str(chosen.get("label") or "")
            q.answered_by = actor
            q.answered_at = now
            await session.flush()
            for c in affected_cands:
                pending = (c.payload or {}).get("_pending_v2_diff")
                if q.category == "v2_diff" and pending and any(
                    p.get("doc_id") == pending.get("doc_id") for p in q.provenance or []
                ):
                    # Resolving the corresponding question and deciding in the comparison
                    # are two views of the same field. Leave the other fields open for review.
                    remaining = [f for f in pending["fields"] if f["field"] != (q.impact_summary or {}).get("field")]
                    updated = dict(c.payload)
                    if any(f.get("state") != "missing" for f in remaining):
                        updated["_pending_v2_diff"] = {**pending, "fields": remaining}
                    else:
                        updated.pop("_pending_v2_diff", None)
                    c.payload = updated
                    if c.status == "published" and q.selected_option == "accept_v2":
                        c.status = "confirmed"
                unmapped = await _recompute_candidate_from_answered_questions(
                    session, workspace_id=workspace_id, cand=c, actor=actor, now=now
                )
                if unmapped and not delegated_note:
                    delegated_note = "；".join(unmapped)
                reverify_keys.append(c.candidate_key)
            audit.append({
                "action": "answer",
                "selected_option": q.selected_option,
                "option_label": str(chosen.get("label") or ""),
                "actor": actor,
                "role": actor_role,
                "reason": q.answer_reason,
                "at": now.isoformat(),
            })

    q.audit_log = audit
    q.revision = expected_revision + 1
    q.updated_at = now

    # Bump workspace status if all high-priority open questions are resolved;
    # keep workspace `business_settings.event_window_lag_periods` strictly in sync with confirmed event-window question!
    ws = await session.get(ModelingWorkspace, workspace_id)
    if ws is not None:
        if q.question_key == "event_window_and_verification_boundary" and act == "answer" and q.status == "answered":
            opts = [o for o in (q.options or []) if isinstance(o, Mapping)]
            chosen_opt = next((o for o in opts if str(o.get("key")) == str(q.selected_option or "")), None)
            rp = dict((chosen_opt or {}).get("rule_patch") or {})
            if rp.get("event_window_lag_periods") is not None:
                summ_ws = dict(ws.last_analysis_summary or {})
                bs_ws = dict(summ_ws.get("business_settings") or {})
                bs_ws["event_window_lag_periods"] = int(rp["event_window_lag_periods"])
                summ_ws["business_settings"] = bs_ws
                ws.last_analysis_summary = summ_ws
        ws.revision = int(ws.revision or 1) + 1
        ws.updated_at = now

    await session.commit()

    # Trigger scoped re-verification ONLY on affected candidates!
    reverify_result: dict[str, Any] | None = None
    verification_notice = None
    if reverify_keys:
        try:
            reverify_result = await verify_workspace_candidates(
                session, workspace_id, candidate_keys=reverify_keys,
            )
        except (MonitoringConflictError, OperationalError) as exc:
            if isinstance(exc, OperationalError) and not sqlite_busy(exc):
                raise
            # The decision is already durable. Never ask the user to submit it twice.
            verification_notice = "确认操作已保存。重算时其他修改正在写入或资料已更新，请重新执行试算对账。"
            reverify_keys = []

    await session.refresh(q)
    return {
        "ok": True,
        "question": serialize_question(q),
        "delegated_to_tech": delegated_note is not None,
        "delegated_note": delegated_note,
        "reverified_candidates": reverify_keys,
        "verification": reverify_result,
        "verification_notice": verification_notice,
    }
