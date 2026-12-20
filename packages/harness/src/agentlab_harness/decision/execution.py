"""13h. `decision.execution` — Stage 6 分级授权、TTL/TOCTOU 差量重验、Shadow 模式与 ActionRecord 安全桥接。

执行铁律：
1. **L1（只读支持）**：绝不执行外部写回，返回 `read_only_l1`；
2. **L4（高频实时闭环）**：严禁走 Harness 同步热路径，返回 `refused_l4_hotpath`；
3. **决策保质期与 TOCTOU 二次状态重验（Guardrail #3）**：
   - 检查 `now > valid_until` 与 `fact_fingerprint(live_facts)` 是否漂移；
   - 传入 `live_facts` 时重新用确定性求解器与硬约束校验该方案，生成 `StaleDiffReport`；
   - 若实测新状态已导致该方案违反硬约束（`live_feasible == False`），**无条件阻断写回**；
   - 若仅过期或指标有漂移且未传 `acknowledge_stale_diff=True`，返回 `blocked_stale` 并附带差量报告供审批人二次确认；
4. **跨决策资源竞争拦截（Guardrail #2）**：若存在 `blocking` 超卖冲突且未显式确认，返回 `blocked_contention`；
5. **改选归因强制采集（Guardrail #5）**：审批人改选非推荐方案时必须提供 `override_reason_code`；
6. **L3 护栏自动执行 / 超界自动升级 L2**：校验 `spec.l3_guardrails`，全过则护栏内直执，任一超界则自动降级签发 L2 人工待办；
7. **唯一安全写入口（ActionRecord）**：所有动作步骤生成确定性 `idempotency_key` 与 `payload_hash`，在数据库落账 `ActionRecord`（默认 `simulated` 演练环境，永不绕过幂等与审计）。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from agentlab_harness.decision.constraints import evaluate_hard_constraints
from agentlab_harness.decision.contention import ResourceContentionLedger
from agentlab_harness.decision.grounding import fact_grounding_resolver, is_groundable_ref
from agentlab_harness.decision.methods import DecisionMethodRegistry, DecisionMethodSpec
from agentlab_harness.decision.schema import (
    ActionStep,
    DecisionExecutionRequest,
    DecisionExecutionResult,
    DecisionOption,
    DecisionOutput,
    DecisionRollbackRequest,
    DecisionRollbackResult,
    StaleDiffReport,
    parse_utc_iso,
    utc_iso,
)


def compute_fact_fingerprint(facts: dict[str, Any]) -> str:
    clean = {k: v for k, v in (facts or {}).items() if not str(k).startswith("_")}
    raw = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_step_payload_hash(capability: str, args: dict[str, Any]) -> str:
    raw = json.dumps({"capability": capability, "args": args}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_step_idempotency_key(decision_id: str, option_id: str, step_index: int, explicit_key: str | None = None) -> str:
    base = explicit_key or f"{decision_id}:{option_id}:{step_index}"
    return hashlib.sha256(f"{base}:{step_index}".encode("utf-8")).hexdigest()


def _build_stale_diff(
    *,
    decision: DecisionOutput,
    option: DecisionOption,
    spec: DecisionMethodSpec | None,
    orig_facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    hard_constraints: list[str],
    live_facts: dict[str, Any] | None,
    now: datetime,
) -> StaleDiffReport | None:
    valid_dt = parse_utc_iso(decision.valid_until)
    expired = bool(valid_dt is not None and now > valid_dt)
    merged_live = {**orig_facts, **(live_facts or {})} if live_facts is not None else orig_facts
    live_fp = compute_fact_fingerprint(merged_live)
    facts_drifted = bool(live_facts is not None and live_fp != decision.fact_fingerprint)

    if not expired and not facts_drifted:
        return None

    live_metrics = dict(option.projected_metrics)
    live_feasible = bool(option.feasible)
    live_violations = list(option.constraint_violations)

    if facts_drifted and spec is not None and not option.is_baseline:
        if spec.forward_model_fn is not None and option.action_params:
            re_eval = spec.forward_model_fn(option.action_params, merged_live, policy, assumptions)
            live_metrics = {k: float(v) for k, v in (re_eval.get("projected_metrics") or {}).items()}
        elif spec.solve_fn is not None:
            re_solved = spec.solve_fn(merged_live, policy, assumptions)
            matched = next(
                (o for o in (re_solved.get("options") or []) if getattr(o, "option_id", None) == option.option_id),
                None,
            )
            if matched is not None:
                live_metrics = dict(matched.projected_metrics)
        extra_ctx = {
            **{k: v for k, v in merged_live.items() if isinstance(v, (int, float, bool, str))},
            **{f"policy_{k}": v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
            **{k: v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
        }
        live_feasible, live_violations, _ = evaluate_hard_constraints(hard_constraints, {**extra_ctx, **live_metrics})

    metric_diffs: dict[str, dict[str, Any]] = {}
    for mk in sorted(set(option.projected_metrics) | set(live_metrics)):
        ov = option.projected_metrics.get(mk)
        nv = live_metrics.get(mk)
        if ov is not None and nv is not None:
            delta = round(float(nv) - float(ov), 6)
            if abs(delta) > 1e-9:
                metric_diffs[mk] = {"evaluated": round(float(ov), 6), "live": round(float(nv), 6), "delta": delta}

    reasons: list[str] = []
    if expired:
        reasons.append(f"决策已超过保质期（valid_until={decision.valid_until}）")
    if facts_drifted:
        reasons.append("底层业务事实快照已发生变更")
    if not live_feasible:
        reasons.append("重验后当前方案已违反硬约束：" + "；".join(live_violations))
    return StaleDiffReport(
        expired=expired,
        facts_drifted=facts_drifted,
        evaluated_at=decision.as_of_timestamp,
        valid_until=decision.valid_until,
        checked_at=utc_iso(now),
        original_fingerprint=decision.fact_fingerprint,
        live_fingerprint=live_fp,
        option_id=option.option_id,
        original_feasible=option.feasible,
        live_feasible=live_feasible,
        live_constraint_violations=live_violations,
        metric_diffs=metric_diffs,
        summary="；".join(reasons),
    )


async def _bridge_approval_task(
    *,
    decision: DecisionOutput,
    option: DecisionOption,
    actor: str,
    title_prefix: str = "决策审批",
    approval_policy: dict[str, Any] | None = None,
    approvers: list[dict[str, Any]] | None = None,
) -> str | None:
    """若该决策已关联标准封存 `run_id`，同步在核心平台 `tasks` 表落盘真实多签/会签 `Task` 待办记录。"""
    if not decision.run_id:
        return None
    try:
        from app.db.base import SessionLocal
        from app.db.models import Run, Task, TaskAssignment

        eff_approvers = [a for a in (approvers or []) if isinstance(a, dict) and (a.get("principal") or a.get("kind"))]
        if approval_policy and isinstance(approval_policy, dict) and approval_policy.get("kind"):
            eff_policy = dict(approval_policy)
        elif len(eff_approvers) > 1 and ("联合" in (decision.required_approver_role or "") or "会签" in (decision.required_approver_role or "")):
            eff_policy = {"kind": "all"}
        else:
            eff_policy = {"kind": "any"}

        async with SessionLocal() as db:
            run_row = await db.get(Run, decision.run_id)
            if run_row is None:
                return None
            short_summary = str(option.summary or decision.decision_domain or decision.decision_id).strip()[:52]
            task = Task(
                run_id=decision.run_id,
                node_id="decision_gate6",
                kind="approve",
                title=f"{title_prefix}：{short_summary}（{option.option_id}）",
                policy=eff_policy,
                status="pending",
                correlation_key=f"decision:{decision.decision_id}:{option.option_id}",
                form={
                    "format": "agentlab.decision_approval/1",
                    "decision_id": decision.decision_id,
                    "decision_domain": decision.decision_domain,
                    "option_id": option.option_id,
                    "recommended_option_id": decision.recommended_option_id,
                    "baseline_option_id": decision.baseline_option_id,
                    "autonomy_level": decision.autonomy_level,
                    "summary": option.summary,
                    "required_approver_role": decision.required_approver_role,
                    "projected_metrics": option.projected_metrics,
                    "metric_deltas_vs_baseline": option.metric_deltas_vs_baseline,
                    "trade_offs": option.trade_offs,
                    "action_plan": [s.model_dump() for s in option.action_plan],
                    "evidence_refs": [e.model_dump() for e in decision.evidence_refs[:8]],
                    "options": [
                        {
                            "option_id": o.option_id,
                            "summary": o.summary,
                            "is_baseline": o.is_baseline,
                            "feasible": o.feasible,
                            "projected_metrics": o.projected_metrics,
                            "constraint_violations": o.constraint_violations,
                            "trade_offs": o.trade_offs,
                        }
                        for o in decision.options
                    ],
                    "valid_until": decision.valid_until,
                    "rollback_or_followup": decision.rollback_or_followup,
                    "ui_schema": dict(decision.ui_schema),
                    "contention_warnings": [w.model_dump() for w in decision.contention_warnings],
                    "method_id": decision.method_used.method_id if decision.method_used else None,
                    "initiated_by": actor,
                },
            )
            db.add(task)
            await db.flush()
            if eff_approvers:
                for ap in eff_approvers:
                    p_kind = str(ap.get("kind") or "user")
                    if p_kind not in ("user", "group", "anyone"):
                        p_kind = "user"
                    db.add(
                        TaskAssignment(
                            task_id=task.id,
                            principal_kind=p_kind,
                            principal=str(ap.get("principal") or ap.get("name") or ""),
                            source=str(ap.get("source") or f"slot:{decision.required_approver_role or 'approver'}"),
                            status="pending",
                        )
                    )
            else:
                db.add(
                    TaskAssignment(
                        task_id=task.id,
                        principal_kind="anyone",
                        principal="",
                        source=f"slot:{decision.required_approver_role or 'approver'}",
                        status="pending",
                    )
                )
            await db.commit()
            try:
                from app.process import tasks as proc_tasks

                await proc_tasks.announce(task.id)
            except Exception:  # noqa: BLE001
                pass
            return task.id
    except Exception:  # noqa: BLE001
        return None


async def _dispatch_single_step(
    *,
    decision: DecisionOutput,
    option_id: str,
    step: ActionStep,
    step_index: int,
    environment: str,
    explicit_idem_key: str | None,
    actor: str,
) -> dict[str, Any]:
    """执行单步动作：若为 test/prod 且平台已登记同名写入能力，则走真实 `endpoint_request` 执行；绝不吞没失败为 confirmed。"""
    akey = compute_step_idempotency_key(decision.decision_id, option_id, step_index, explicit_idem_key)
    idem_key = f"{akey}:1"
    hash_args = {k: v for k, v in step.args.items() if k != "_reason"}
    phash = compute_step_payload_hash(step.capability, hash_args)
    eff_state = "simulated" if environment == "simulated" else "confirmed"
    action_id: str | None = None
    connector_mode = "simulated" if environment == "simulated" else "ledger_only"
    error_text: str | None = None
    response_status: int | None = 200
    response_body: Any = None

    # 0. 先校验 ActionRecord 幂等台账：严禁在校验 idem_key 与 payload_hash 之前执行外部写接口
    existing_rec_id: str | None = None
    existing_state: str | None = None
    if decision.run_id:
        try:
            from sqlalchemy import select
            from app.db.base import SessionLocal as _CheckSessionLocal
            from app.db.models import ActionRecord as _CheckActionRecord
        except ImportError:
            _CheckSessionLocal = None  # type: ignore[assignment]
            _CheckActionRecord = None  # type: ignore[assignment]

        if _CheckSessionLocal is not None and _CheckActionRecord is not None:
            async with _CheckSessionLocal() as chk_db:
                existing = await chk_db.scalar(
                    select(_CheckActionRecord).where(_CheckActionRecord.idem_key == idem_key)
                )
                if existing is not None:
                    if existing.payload_hash != phash:
                        raise ValueError(
                            f"幂等键 `{idem_key}` 已绑定其他动作参数（payload_hash 不一致），拒绝重复复用"
                        )
                    if existing.state in ("confirmed", "simulated", "unknown"):
                        return {
                            "action_record_id": existing.id,
                            "capability": step.capability,
                            "args": step.args,
                            "rollback_capability": step.rollback_capability,
                            "state": existing.state,
                            "connector_mode": (existing.receipt or {}).get("connector_mode", connector_mode)
                            if isinstance(existing.receipt, dict)
                            else connector_mode,
                            "environment": existing.environment or environment,
                            "idempotency_key": idem_key,
                            "payload_hash": phash,
                            "simulated": existing.state == "simulated",
                            "error": existing.error,
                            "response_status": existing.response_status,
                            "summary": existing.error or step.description or f"动作 `{step.capability}` 幂等重放（{existing.state}）",
                        }
                    existing_rec_id = existing.id
                    existing_state = existing.state

    # 1. 在非 simulated 环境下优先检查平台能力登记表，如有真实能力则经标准 endpoint_request 执行
    if environment in ("test", "prod"):
        try:
            from app.capabilities.registry import endpoint_request
            from app.db.base import SessionLocal
            from app.db.models import Capability
        except ImportError:
            Capability = None  # type: ignore[assignment]
            endpoint_request = None  # type: ignore[assignment]
            SessionLocal = None  # type: ignore[assignment]

        if Capability is not None and SessionLocal is not None and endpoint_request is not None:
            async with SessionLocal() as cap_db:
                cap_row = await cap_db.get(Capability, step.capability)
                if cap_row is not None:
                    connector_mode = "live_capability"
                    try:
                        ep_res = await endpoint_request(
                            cap_db,
                            cap_row,
                            dict(step.args),
                            environment=environment,
                            idem_key=idem_key,
                            on_behalf=actor,
                            run_id=decision.run_id,
                            node_id="decision_gate6",
                        )
                        response_status = ep_res.status
                        response_body = ep_res.body
                        if ep_res.unknown:
                            eff_state = "unknown"
                            error_text = ep_res.error or "外部系统响应超时或网络中断，结果未知"
                        elif ep_res.error or (ep_res.status is not None and ep_res.status >= 400):
                            eff_state = "failed"
                            error_text = ep_res.error or f"外部能力返回 HTTP {ep_res.status}"
                        else:
                            eff_state = "simulated" if ep_res.environment == "simulated" else "confirmed"
                    except Exception as exc:  # noqa: BLE001 - 真实执行报错严禁伪装成 confirmed
                        eff_state = "failed"
                        response_status = None
                        error_text = f"外部能力执行异常：{exc}"

    # 2. 落账或更新 ActionRecord（幂等键与 payload_hash 强一致）
    if decision.run_id:
        try:
            from sqlalchemy import select
            from app.db.base import SessionLocal, utcnow
            from app.db.models import ActionRecord, Run
        except ImportError:
            SessionLocal = None  # type: ignore[assignment]

        if SessionLocal is not None:
            async with SessionLocal() as db:
                run_row = await db.get(Run, decision.run_id)
                if run_row is not None:
                    existing = (
                        await db.get(ActionRecord, existing_rec_id)
                        if existing_rec_id
                        else await db.scalar(select(ActionRecord).where(ActionRecord.idem_key == idem_key))
                    )
                    if existing is not None:
                        if existing.payload_hash != phash:
                            raise ValueError(
                                f"幂等键 `{idem_key}` 已绑定其他动作参数（payload_hash 不一致），拒绝重复复用"
                            )
                        if existing_state == "failed":
                            existing.attempt = int(existing.attempt or 1) + 1
                            existing.state = eff_state
                            existing.error = error_text
                            existing.response_status = response_status
                            existing.receipt = {
                                "simulated": eff_state == "simulated",
                                "connector_mode": connector_mode,
                                "decision_id": decision.decision_id,
                                "option_id": option_id,
                                "response": response_body,
                                "summary": error_text or step.description or f"已按 {environment} 环境更新动作 `{step.capability}`",
                            }
                            await db.commit()
                        else:
                            eff_state = existing.state
                        action_id = existing.id
                    else:
                        rec = ActionRecord(
                            action_key=akey,
                            attempt=1,
                            idem_key=idem_key,
                            run_id=decision.run_id,
                            node_id="decision_gate6",
                            exec_no=step_index,
                            capability=step.capability,
                            environment=environment,
                            payload_hash=phash,
                            preview=step.args,
                            state=eff_state,
                            error=error_text,
                            request_at=utcnow(),
                            response_status=response_status,
                            receipt={
                                "simulated": eff_state == "simulated",
                                "connector_mode": connector_mode,
                                "decision_id": decision.decision_id,
                                "option_id": option_id,
                                "response": response_body,
                                "summary": error_text or step.description or f"已按 {environment} 环境记录动作 `{step.capability}`",
                            },
                        )
                        db.add(rec)
                        await db.commit()
                        action_id = rec.id

    return {
        "action_record_id": action_id,
        "capability": step.capability,
        "args": step.args,
        "rollback_capability": step.rollback_capability,
        "state": eff_state,
        "connector_mode": connector_mode,
        "environment": environment,
        "idempotency_key": idem_key,
        "payload_hash": phash,
        "simulated": eff_state == "simulated",
        "error": error_text,
        "response_status": response_status,
        "summary": error_text or step.description or f"动作 `{step.capability}` 已完成幂等落账（{eff_state}）",
    }


async def _record_action_steps(
    *,
    decision: DecisionOutput,
    option: DecisionOption,
    environment: str,
    explicit_idem_key: str | None,
    actor: str = "operator",
) -> tuple[list[dict[str, Any]], str]:
    """执行动作步骤并落账 `ActionRecord`；多步写回途中失败时自动按逆序补偿已生效步骤。返回 `(receipts, batch_outcome)`。"""
    receipts: list[dict[str, Any]] = []
    steps: list[ActionStep] = list(option.action_plan)
    if not steps:
        return (
            [
                {
                    "capability": "decision.baseline_noop",
                    "state": "confirmed",
                    "connector_mode": "noop",
                    "environment": environment,
                    "idempotency_key": compute_step_idempotency_key(decision.decision_id, option.option_id, 0, explicit_idem_key),
                    "payload_hash": compute_step_payload_hash("decision.baseline_noop", {"option_id": option.option_id}),
                    "summary": "基线/无外部写入动作，已完成决策确认留痕",
                }
            ],
            "ok",
        )

    confirmed_steps: list[tuple[int, ActionStep, str]] = []
    batch_outcome = "ok"
    for idx, step in enumerate(steps, start=1):
        receipt = await _dispatch_single_step(
            decision=decision,
            option_id=option.option_id,
            step=step,
            step_index=idx,
            environment=environment,
            explicit_idem_key=explicit_idem_key,
            actor=actor,
        )
        receipts.append(receipt)
        st = receipt.get("state")
        if st in ("confirmed", "simulated"):
            confirmed_steps.append((idx, step, str(receipt.get("idempotency_key") or "")))
        elif st == "unknown":
            batch_outcome = "unknown"
            break
        else:
            batch_outcome = "failed"
            # 多步部分失败时，自动按逆序调用已成功步骤声明的 rollback_capability 进行补偿
            for prev_idx, prev_step, prev_idem in reversed(confirmed_steps):
                if prev_step.rollback_capability:
                    rb_step = ActionStep(
                        capability=prev_step.rollback_capability,
                        args={**prev_step.args, "_rollback_of": prev_step.capability, "_decision_id": decision.decision_id},
                        description=f"第 {idx} 步失败，自动补偿回滚第 {prev_idx} 步 `{prev_step.capability}`",
                    )
                    rb_rec = await _dispatch_single_step(
                        decision=decision,
                        option_id=option.option_id,
                        step=rb_step,
                        step_index=1000 + prev_idx,
                        environment=environment,
                        explicit_idem_key=f"{explicit_idem_key or decision.decision_id}:auto_rb",
                        actor=actor,
                    )
                    rb_rec["is_compensation"] = True
                    rb_rec["compensated_idempotency_key"] = prev_idem
                    receipts.append(rb_rec)
            break

    return receipts, batch_outcome


async def rollback_decision_stage6(
    *,
    log_record: dict[str, Any],
    rollback_req: DecisionRollbackRequest,
    contention: ResourceContentionLedger,
) -> DecisionRollbackResult:
    """对已完成写回的决策按逆序执行补偿动作（`rollback_capability`）并释放关联资源预占。"""
    decision = DecisionOutput.model_validate(log_record["output"])
    prev_exec = log_record.get("execution")
    if not isinstance(prev_exec, dict) or prev_exec.get("state") not in ("approved_and_executed", "auto_executed_l3", "execution_failed"):
        raise ValueError(f"决策 `{decision.decision_id}` 当前未处于可回滚的已执行状态")
    if prev_exec.get("shadow_mode"):
        raise ValueError("Shadow 影子模式记录未对外部系统写入，无需执行补偿回滚")

    opt_id = str(prev_exec.get("option_id") or decision.recommended_option_id or "")
    prev_receipts = list(prev_exec.get("action_receipts") or [])
    already_compensated: set[str] = {
        str(r.get("compensated_idempotency_key"))
        for r in prev_receipts
        if r.get("is_compensation") and r.get("state") in ("confirmed", "simulated") and r.get("compensated_idempotency_key")
    }
    rollback_receipts: list[dict[str, Any]] = []
    any_failed = False
    any_succeeded = False

    for idx, rec in enumerate(reversed(prev_receipts), start=1):
        if rec.get("state") not in ("confirmed", "simulated") or rec.get("is_compensation"):
            continue
        fwd_idem = str(rec.get("idempotency_key") or "")
        if fwd_idem and fwd_idem in already_compensated:
            continue
        rb_cap = rec.get("rollback_capability")
        if not rb_cap:
            rollback_receipts.append({
                "capability": rec.get("capability"),
                "state": "skipped_no_rollback",
                "summary": f"动作 `{rec.get('capability')}` 未声明补偿能力，需人工线下核销",
            })
            continue
        rb_step = ActionStep(
            capability=str(rb_cap),
            args={
                **(rec.get("args") if isinstance(rec.get("args"), dict) else {}),
                "_rollback_of": rec.get("capability"),
                "_decision_id": decision.decision_id,
                "_reason": rollback_req.reason or "人工发起决策回滚",
            },
            description=f"补偿回滚 `{rec.get('capability')}`（原因：{rollback_req.reason or '人工回滚'}）",
        )
        rb_res = await _dispatch_single_step(
            decision=decision,
            option_id=opt_id,
            step=rb_step,
            step_index=2000 + idx,
            environment=rollback_req.environment,
            explicit_idem_key=f"{decision.decision_id}:rollback:{opt_id}",
            actor=rollback_req.actor,
        )
        rb_res["is_compensation"] = True
        rb_res["compensated_idempotency_key"] = fwd_idem
        rollback_receipts.append(rb_res)
        if rb_res.get("state") in ("confirmed", "simulated"):
            any_succeeded = True
        else:
            any_failed = True

    contention.release(decision.decision_id, final_status="released")
    if any_failed and any_succeeded:
        rb_state = "rollback_partial"
        msg = f"决策 `{decision.decision_id}` 部分补偿动作回滚成功，部分失败，请检查回执明细。"
    elif any_failed:
        rb_state = "rollback_failed"
        msg = f"决策 `{decision.decision_id}` 补偿回滚失败，请人工介入核销。"
    else:
        rb_state = "rolled_back"
        msg = f"已完成决策 `{decision.decision_id}` 的补偿回滚（共处理 {len(rollback_receipts)} 项动作，已释放关联资源预占）。"

    return DecisionRollbackResult(
        decision_id=decision.decision_id,
        option_id=opt_id or None,
        state=rb_state,
        rollback_receipts=rollback_receipts,
        message=msg,
    )


async def execute_decision_stage6(
    *,
    log_record: dict[str, Any],
    exec_req: DecisionExecutionRequest,
    registry: DecisionMethodRegistry,
    contention: ResourceContentionLedger,
) -> DecisionExecutionResult:
    """执行 Stage 6 全部治理门禁：L1–L4 分级授权、TTL/TOCTOU 差量重验、资源竞争校验、改选归因与 ActionRecord 桥接。"""
    decision = DecisionOutput.model_validate(log_record["output"])
    if decision.status != "RECOMMENDED":
        raise ValueError(f"决策 `{decision.decision_id}` 当前状态为 `{decision.status}`，禁止进入 Stage 6 执行写回")

    autonomy = decision.autonomy_level
    chosen_id = exec_req.option_id or decision.recommended_option_id
    option = next((o for o in decision.options if o.option_id == chosen_id), None)
    if option is None:
        raise ValueError(f"候选方案 `{chosen_id}` 不存在于决策 `{decision.decision_id}` 中")

    # 铁律：任何不可行方案严禁执行写回
    if not option.feasible:
        raise ValueError(
            f"方案 `{option.option_id}` 违反硬约束（{'；'.join(option.constraint_violations)}），禁止执行写回"
        )

    # 防重复执行护栏：已完成正式/演练落账的决策，禁止切换到其他方案或重复执行不同动作（shadow 演练除外）
    prev_exec = log_record.get("execution")
    if (
        not exec_req.shadow
        and isinstance(prev_exec, dict)
        and prev_exec.get("state") in ("approved_and_executed", "auto_executed_l3", "execution_unknown")
        and not prev_exec.get("shadow_mode")
    ):
        if prev_exec.get("state") == "execution_unknown":
            raise ValueError(
                f"决策 `{decision.decision_id}` 上次写回结果未知（execution_unknown），禁止直接重复执行，请先与下游系统核对回执"
            )
        prev_opt = prev_exec.get("option_id")
        if prev_opt and prev_opt != option.option_id:
            raise ValueError(f"决策 `{decision.decision_id}` 已按方案 `{prev_opt}` 完成执行，禁止重复切换为 `{option.option_id}`")
        prev_idem = prev_exec.get("idempotency_key")
        if exec_req.idempotency_key and prev_idem == exec_req.idempotency_key:
            return DecisionExecutionResult.model_validate(prev_exec)
        raise ValueError(
            f"决策 `{decision.decision_id}` 已按方案 `{prev_opt}` 完成执行，禁止使用新幂等键重复执行"
        )

    # 0.5 沙盘演练态硬隔离（含未经业务签认假设的模型严禁直接进入正式审批或生产写回）
    if getattr(decision, "governance_tier", "governed") == "sandbox" and not bool(exec_req.shadow or decision.shadow_mode):
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="read_only_l1",
            autonomy_level="L1",
            shadow_mode=True,
            message="沙盘演练态隔离拦截：当前决策包含尚未经业务负责人签认的参考假设，仅支持沙盘对比参考，不可发起正式审批或触发外部写回；请先在模型核对卡签认业务假设后重新生成正式决策。",
        )

    # 1. L1 只读支持 & L4 高频热路径硬拒绝
    if autonomy == "L1":
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="read_only_l1",
            autonomy_level=autonomy,
            shadow_mode=bool(exec_req.shadow or decision.shadow_mode),
            message="L1 决策支持级别仅提供量化对比与证据溯源，禁止由系统发起自动写回。",
        )
    if autonomy == "L4":
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="refused_l4_hotpath",
            autonomy_level=autonomy,
            shadow_mode=bool(exec_req.shadow or decision.shadow_mode),
            message="架构红线拦截：L4 毫秒–分钟级高频自主闭环严禁走 AgentLab Harness 热路径，请路由至独立低延迟实时执行引擎。",
        )

    # 2. 改选非推荐方案时，强制采集结构化改选原因（Guardrail #5）
    override_applied = bool(decision.recommended_option_id and option.option_id != decision.recommended_option_id)
    if override_applied and exec_req.override_reason_code is None:
        raise ValueError(
            f"改选非推荐方案 `{option.option_id}`（系统推荐 `{decision.recommended_option_id}`）时，必须提供结构化 `override_reason_code` 归因标签"
        )

    spec = registry.resolve(
        method_id=decision.method_used.method_id if decision.method_used else None,
        decision_domain=decision.decision_domain,
    )
    orig_facts = dict(log_record.get("facts_snapshot") or {})
    policy = dict(log_record.get("policy_snapshot") or {})
    assumptions = dict(log_record.get("assumptions_snapshot") or {})
    req_data = log_record.get("request") or {}
    raw_req_constraints = list(req_data.get("hard_constraints") or [])
    hard_constraints = raw_req_constraints if raw_req_constraints else (list(spec.default_hard_constraints) if spec else [])
    if not raw_req_constraints and "min_margin" in policy:
        min_m_val = float(policy["min_margin"])
        hard_constraints = [
            f"gross_margin_rate >= {min_m_val}" if c.strip().startswith("gross_margin_rate >=") else c
            for c in hard_constraints
        ]

    now = parse_utc_iso(exec_req.as_of_timestamp) or datetime.now(timezone.utc)
    is_shadow = bool(exec_req.shadow or decision.shadow_mode)

    # 3. 决策保质期 TTL 与 TOCTOU 二次状态核验（Guardrail #3）
    # 若调用方未手动传 live_facts 且原请求绑定了实时 metric:///sql:// 数据源，自动拉取当前实时事实进行 TOCTOU 重验
    eff_live_facts = exec_req.live_facts
    if eff_live_facts is None and exec_req.auto_refresh_facts:
        raw_refs = list(req_data.get("context_refs") or [])
        raw_bindings = dict(req_data.get("fact_bindings") or {})
        if raw_bindings or any(is_groundable_ref(r) for r in raw_refs):
            refreshed = await fact_grounding_resolver.ground(
                context_refs=raw_refs,
                fact_bindings=raw_bindings,
                as_of_iso=utc_iso(now),
            )
            if refreshed.facts:
                eff_live_facts = refreshed.facts

    stale_diff = _build_stale_diff(
        decision=decision,
        option=option,
        spec=spec,
        orig_facts=orig_facts,
        policy=policy,
        assumptions=assumptions,
        hard_constraints=hard_constraints,
        live_facts=eff_live_facts,
        now=now,
    )
    if stale_diff is not None:
        if not stale_diff.live_feasible:
            return DecisionExecutionResult(
                decision_id=decision.decision_id,
                option_id=option.option_id,
                state="blocked_stale",
                autonomy_level=autonomy,
                shadow_mode=is_shadow,
                override_applied=override_applied,
                override_reason_code=exec_req.override_reason_code,
                override_note=exec_req.override_note,
                stale_diff=stale_diff,
                message="TOCTOU 执行前重验拦截：底层事实已发生漂移且该方案现已违反硬约束，严禁写回，请重新发起决策评估。",
            )
        if not exec_req.acknowledge_stale_diff:
            return DecisionExecutionResult(
                decision_id=decision.decision_id,
                option_id=option.option_id,
                state="blocked_stale",
                autonomy_level=autonomy,
                shadow_mode=is_shadow,
                override_applied=override_applied,
                override_reason_code=exec_req.override_reason_code,
                override_note=exec_req.override_note,
                stale_diff=stale_diff,
                message=f"决策保质期/状态漂移门禁拦截：{stale_diff.summary}。请核对差量后重新评估，或显式传 acknowledge_stale_diff=true 确认继续。",
            )

    # 4. 跨决策稀缺资源竞争校验（Guardrail #2）
    contention_warnings = contention.check_contention(
        option.resource_claims,
        exclude_decision_id=decision.decision_id,
        now=now,
    )
    blocking_contention = [w for w in contention_warnings if w.severity == "blocking"]
    if blocking_contention and not exec_req.acknowledge_contention:
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="blocked_contention",
            autonomy_level=autonomy,
            shadow_mode=is_shadow,
            override_applied=override_applied,
            override_reason_code=exec_req.override_reason_code,
            override_note=exec_req.override_note,
            contention_warnings=contention_warnings,
            message="跨决策资源竞争拦截：多个待批决策对同一稀缺产能/库存存在超卖冲突，请先协调释放或显式传 acknowledge_contention=true。",
        )

    # 5. L3 护栏校验（基于实时重验后的事实与指标求值：护栏内自动执行，超界立即升级为 L2 人工待办并补登软预占）
    guardrail_violations: list[str] = []
    if autonomy == "L3":
        guardrails = list(spec.l3_guardrails) if spec else []
        if guardrails and not option.is_baseline:
            live_facts_eff = {**orig_facts, **(eff_live_facts or {})}
            live_metrics_eff = dict(option.projected_metrics)
            if stale_diff is not None and stale_diff.metric_diffs:
                for mk, diff_obj in stale_diff.metric_diffs.items():
                    if isinstance(diff_obj, dict) and diff_obj.get("live") is not None:
                        live_metrics_eff[mk] = float(diff_obj["live"])
            g_ctx = {
                **{k: v for k, v in live_facts_eff.items() if isinstance(v, (int, float, bool, str))},
                **{f"policy_{k}": v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
                **{k: v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
                **live_metrics_eff,
            }
            g_ok, guardrail_violations, _ = evaluate_hard_constraints(guardrails, g_ctx)
            if not g_ok and not exec_req.approved:
                if not is_shadow and option.resource_claims:
                    contention.reserve(
                        decision_id=decision.decision_id,
                        claims=option.resource_claims,
                        ttl_seconds=spec.ttl_seconds if spec else 14400,
                        actor=exec_req.actor,
                        owner=log_record.get("owner") or exec_req.actor,
                    )
                task_id = None if is_shadow else await _bridge_approval_task(
                    decision=decision,
                    option=option,
                    actor=exec_req.actor,
                    title_prefix="L3 超护栏升级人工审批",
                    approval_policy=exec_req.approval_policy,
                    approvers=exec_req.approvers,
                )
                return DecisionExecutionResult(
                    decision_id=decision.decision_id,
                    option_id=option.option_id,
                    state="escalated_to_l2",
                    autonomy_level=autonomy,
                    shadow_mode=is_shadow,
                    override_applied=override_applied,
                    override_reason_code=exec_req.override_reason_code,
                    override_note=exec_req.override_note,
                    task_id=task_id,
                    contention_warnings=contention_warnings,
                    guardrail_violations=guardrail_violations,
                    message="L3 护栏越界，已自动升级为 L2 人工审批单：" + "；".join(guardrail_violations),
                )

    # 6. L2 人工审批门禁：未获人类签字前仅签发审批单，绝不静默写回
    if autonomy == "L2" and not exec_req.approved:
        if is_shadow:
            return DecisionExecutionResult(
                decision_id=decision.decision_id,
                option_id=option.option_id,
                state="shadow_recorded",
                autonomy_level=autonomy,
                shadow_mode=True,
                override_applied=override_applied,
                override_reason_code=exec_req.override_reason_code,
                override_note=exec_req.override_note,
                contention_warnings=contention_warnings,
                message="Shadow 影子模式：已完整验算 Stage 6 审批前置门禁，未创建生产审批单或执行外部写回。",
            )
        task_id = await _bridge_approval_task(
            decision=decision,
            option=option,
            actor=exec_req.actor,
            title_prefix="L2 决策签字审批",
            approval_policy=exec_req.approval_policy,
            approvers=exec_req.approvers,
        )
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="awaiting_approval",
            autonomy_level=autonomy,
            shadow_mode=False,
            override_applied=override_applied,
            override_reason_code=exec_req.override_reason_code,
            override_note=exec_req.override_note,
            task_id=task_id,
            contention_warnings=contention_warnings,
            message=f"已生成 L2 决策审批单，等待「{decision.required_approver_role or '业务负责人'}」签字确认（传入 approved=true 完成执行）。",
        )

    # 7. Shadow 影子演练终态（全门禁通过但不执行真实外部写回）
    if is_shadow:
        preview_receipts = [
            {
                "capability": s.capability,
                "args": s.args,
                "state": "shadow_skipped",
                "environment": "simulated",
                "payload_hash": compute_step_payload_hash(s.capability, s.args),
                "summary": "Shadow 模式演练通过，未对外部系统写入",
            }
            for s in option.action_plan
        ]
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="shadow_recorded",
            autonomy_level=autonomy,
            shadow_mode=True,
            override_applied=override_applied,
            override_reason_code=exec_req.override_reason_code,
            override_note=exec_req.override_note,
            action_receipts=preview_receipts,
            stale_diff=stale_diff,
            contention_warnings=contention_warnings,
            guardrail_violations=guardrail_violations,
            message="Shadow 影子模式：全部 Stage 6 门禁通过，已记录影子执行轨迹，未发生外部写入。",
        )

    # 8. 正式/演练安全落账 ActionRecord（test/prod 接入真实能力执行器）并关闭稀缺资源预占
    receipts, batch_outcome = await _record_action_steps(
        decision=decision,
        option=option,
        environment=exec_req.environment,
        explicit_idem_key=exec_req.idempotency_key,
        actor=exec_req.actor,
    )
    if batch_outcome == "failed":
        contention.release(decision.decision_id, final_status="released")
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="execution_failed",
            autonomy_level=autonomy,
            shadow_mode=False,
            override_applied=override_applied,
            override_reason_code=exec_req.override_reason_code,
            override_note=exec_req.override_note,
            action_receipts=receipts,
            stale_diff=stale_diff,
            contention_warnings=contention_warnings,
            guardrail_violations=guardrail_violations,
            idempotency_key=exec_req.idempotency_key or (receipts[0]["idempotency_key"] if receipts else None),
            message="外部能力执行失败，已自动触发已成功步骤的补偿回滚并释放资源预占，请检查回执明细。",
        )
    if batch_outcome == "unknown":
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="execution_unknown",
            autonomy_level=autonomy,
            shadow_mode=False,
            override_applied=override_applied,
            override_reason_code=exec_req.override_reason_code,
            override_note=exec_req.override_note,
            action_receipts=receipts,
            stale_diff=stale_diff,
            contention_warnings=contention_warnings,
            guardrail_violations=guardrail_violations,
            idempotency_key=exec_req.idempotency_key or (receipts[0]["idempotency_key"] if receipts else None),
            message="外部能力响应超时或结果未知，禁止自动重发，请核实外部系统状态后再做处理。",
        )

    contention.release(decision.decision_id, final_status="committed")
    final_state = "auto_executed_l3" if (autonomy == "L3" and not guardrail_violations and not exec_req.approved) else "approved_and_executed"
    has_live_connector = any(r.get("connector_mode") == "live_capability" for r in receipts)
    all_ledger_only = bool(receipts) and all(r.get("connector_mode") == "ledger_only" for r in receipts)
    if final_state == "auto_executed_l3":
        final_msg = f"L3 护栏内自动执行完成（共 {len(receipts)} 步动作回执）"
    elif not receipts:
        final_msg = "已完成人工签批并归档决策台账（该方案无外部系统写回动作，请按方案线下推进执行）"
    elif exec_req.environment == "simulated":
        final_msg = f"已在演练环境完成审批模拟（共 {len(receipts)} 步模拟回执，未触发外部系统写回）"
    elif all_ledger_only:
        final_msg = f"已完成内部签批留痕（{len(receipts)} 步动作尚未对接外部系统写回接口，请按方案线下执行）"
    elif has_live_connector:
        final_msg = f"已获批准并完成外部系统写回落账（共 {len(receipts)} 步回执，环境：{exec_req.environment}）"
    else:
        final_msg = f"已获批准并完成审批台账落账（共 {len(receipts)} 步回执，环境：{exec_req.environment}）"
    return DecisionExecutionResult(
        decision_id=decision.decision_id,
        option_id=option.option_id,
        state=final_state,
        autonomy_level=autonomy,
        shadow_mode=False,
        override_applied=override_applied,
        override_reason_code=exec_req.override_reason_code,
        override_note=exec_req.override_note,
        action_receipts=receipts,
        stale_diff=stale_diff,
        contention_warnings=contention_warnings,
        guardrail_violations=guardrail_violations,
        idempotency_key=exec_req.idempotency_key or (receipts[0]["idempotency_key"] if receipts else None),
        message=final_msg,
    )
