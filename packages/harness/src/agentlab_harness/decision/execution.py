"""Stage 6 正式执行写回与逆序补偿回滚引擎（`decision.execution`，纯内核零 `app.*` 依赖）。

核心安全护栏：
1. **双开关真写回保护**：模型默认 `execution_environment="ledger_only"`（仅落账、不调用外部系统）；
   只有构建者在模型上显式设为 `"live"` **且** 服务端设置 `AGENTLAB_DECISION_LIVE_WRITEBACK=1`，才允许调用外部能力。
2. **无外部动作平滑留痕**：未声明 `action_plan` 的模型/方案执行时记录 `approved_and_recorded`（已采纳，无外部动作），不报错。
3. **TOCTOU 二次状态重验**：传入实时事实或绑定实时口径时重算方案可行性；若已违反硬约束则无条件阻断写回。
4. **幂等键与防重复执行**：已完成落账的决策严禁重复切换方案或以新幂等键重复执行。
5. **逆序补偿回滚**：多步写回部分失败或构建者手工回滚时，按逆序调用已成功步骤声明的 `rollback_capability`。
6. **资源预占可选隔离**：仅当实验区启用并传入 `contention` 时检查/释放资源预占，默认跳过。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from typing import Any

from agentlab_harness.decision.constraints import evaluate_hard_constraints
from agentlab_harness.decision.grounding import fact_grounding_resolver, is_groundable_ref
from agentlab_harness.decision.ports import DecisionPorts, get_decision_ports
from agentlab_harness.decision.registry import DecisionMethodRegistry, DecisionMethodSpec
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


def is_live_writeback_enabled() -> bool:
    """服务端总开关：仅显式配置 `AGENTLAB_DECISION_LIVE_WRITEBACK=1` 时放开外部真实能力写回。"""
    return os.environ.get("AGENTLAB_DECISION_LIVE_WRITEBACK", "").strip().lower() in ("1", "true", "yes", "on")


def resolve_execution_environment(
    *,
    model_env: str | None,
    requested_env: str | None,
) -> tuple[str, bool, str]:
    """执行环境双开关裁决，返回 `(dispatch_env, downgraded_to_ledger, note)`。

    - `simulated`：演练模拟，生成模拟回执；
    - `ledger_only`：仅落账记录动作与回执，绝不调用外部系统；
    - `live`（映射到平台 `prod` / `test`）：必须同时满足 `model_env == "live"` 且 `AGENTLAB_DECISION_LIVE_WRITEBACK=1`。
    """
    m_env = str(model_env or "ledger_only").strip().lower()
    r_env = str(requested_env or "").strip().lower()

    if r_env == "simulated" or (not r_env and m_env == "simulated"):
        return "simulated", False, ""

    wants_live = r_env in ("live", "prod", "test") or (not r_env and m_env == "live")
    if wants_live:
        if m_env == "live" and is_live_writeback_enabled():
            return ("test" if r_env == "test" else "prod"), False, ""
        reasons: list[str] = []
        if m_env != "live":
            reasons.append(f"模型执行环境为 {m_env}（非 live）")
        if not is_live_writeback_enabled():
            reasons.append("服务端未开启 AGENTLAB_DECISION_LIVE_WRITEBACK=1")
        return "ledger_only", True, f"未满足外部写回双开关（{'且'.join(reasons)}），已安全降级为仅落账模式"

    return "ledger_only", False, ""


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
            raw_opts = re_solved.get("options") or []
            matched = None
            for o in raw_opts:
                oid = o.option_id if hasattr(o, "option_id") else (o.get("option_id") if isinstance(o, dict) else None)
                if oid == option.option_id:
                    matched = o
                    break
            if matched is not None:
                pm = matched.projected_metrics if hasattr(matched, "projected_metrics") else (matched.get("projected_metrics") or {})
                live_metrics = {k: float(v) for k, v in pm.items()}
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
    ports: DecisionPorts | None = None,
) -> str | None:
    eff_ports = ports or get_decision_ports()
    try:
        return await eff_ports.approval.request_approval(
            decision=decision,
            option=option,
            actor=actor,
            title_prefix=title_prefix,
            approval_policy=approval_policy,
            approvers=approvers,
        )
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
    ports: DecisionPorts | None = None,
) -> dict[str, Any]:
    eff_ports = ports or get_decision_ports()
    akey = compute_step_idempotency_key(decision.decision_id, option_id, step_index, explicit_idem_key)
    idem_key = f"{akey}:1"
    hash_args = {k: v for k, v in step.args.items() if k != "_reason"}
    phash = compute_step_payload_hash(step.capability, hash_args)
    return await eff_ports.approval.dispatch_action_step(
        decision=decision,
        option_id=option_id,
        step=step,
        step_index=step_index,
        environment=environment,
        explicit_idem_key=explicit_idem_key,
        actor=actor,
        idempotency_key=idem_key,
        action_key=akey,
        payload_hash=phash,
    )


async def _record_action_steps(
    *,
    decision: DecisionOutput,
    option: DecisionOption,
    environment: str,
    explicit_idem_key: str | None,
    actor: str = "operator",
    ports: DecisionPorts | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """执行动作步骤并落账；无绑定动作时优雅记录「已采纳，无外部动作」；多步失败时自动逆序补偿。"""
    receipts: list[dict[str, Any]] = []
    steps: list[ActionStep] = list(option.action_plan)
    if not steps:
        return (
            [
                {
                    "capability": "decision.record_only",
                    "state": "confirmed",
                    "connector_mode": "ledger_only",
                    "environment": environment,
                    "idempotency_key": compute_step_idempotency_key(decision.decision_id, option.option_id, 0, explicit_idem_key),
                    "payload_hash": compute_step_payload_hash("decision.record_only", {"option_id": option.option_id}),
                    "summary": "已采纳，无外部动作",
                }
            ],
            "noop",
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
            ports=ports,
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
                        ports=ports,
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
    contention: Any | None = None,
    spec: DecisionMethodSpec | None = None,
    ports: DecisionPorts | None = None,
) -> DecisionRollbackResult:
    """对已完成写回的决策按逆序执行补偿动作（`rollback_capability`），并在启用实验区时释放资源预占。"""
    decision = DecisionOutput.model_validate(log_record["output"])
    prev_exec = log_record.get("execution")
    if not isinstance(prev_exec, dict) or prev_exec.get("state") not in (
        "approved_and_executed",
        "approved_and_recorded",
        "auto_executed_l3",
        "execution_failed",
    ):
        raise ValueError(f"决策 `{decision.decision_id}` 当前未处于可回滚的已执行状态")
    if prev_exec.get("shadow_mode"):
        raise ValueError("Shadow 影子模式记录未对外部系统写入，无需执行补偿回滚")

    model_env = getattr(spec, "execution_environment", None) or getattr(decision, "execution_environment", "ledger_only")
    dispatch_env, _, _ = resolve_execution_environment(
        model_env=model_env,
        requested_env=rollback_req.environment,
    )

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
        if rec.get("capability") in ("decision.record_only", "decision.baseline_noop"):
            rollback_receipts.append({
                "capability": rec.get("capability"),
                "state": "confirmed",
                "connector_mode": "ledger_only",
                "is_compensation": True,
                "compensated_idempotency_key": str(rec.get("idempotency_key") or ""),
                "summary": "已撤销台账确认记录（无外部系统写入）",
            })
            any_succeeded = True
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
            environment=dispatch_env,
            explicit_idem_key=f"{decision.decision_id}:rollback:{opt_id}",
            actor=rollback_req.actor,
            ports=ports,
        )
        rb_res["is_compensation"] = True
        rb_res["compensated_idempotency_key"] = fwd_idem
        rollback_receipts.append(rb_res)
        if rb_res.get("state") in ("confirmed", "simulated"):
            any_succeeded = True
        else:
            any_failed = True

    if contention is not None:
        contention.release(decision.decision_id, final_status="released")
    if any_failed and any_succeeded:
        rb_state = "rollback_partial"
        msg = f"决策 `{decision.decision_id}` 部分补偿动作回滚成功，部分失败，请检查回执明细。"
    elif any_failed:
        rb_state = "rollback_failed"
        msg = f"决策 `{decision.decision_id}` 补偿回滚失败，请人工介入核销。"
    else:
        rb_state = "rolled_back"
        msg = f"已完成决策 `{decision.decision_id}` 的逆序补偿回滚（共处理 {len(rollback_receipts)} 项动作）。"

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
    contention: Any | None = None,
    ports: DecisionPorts | None = None,
) -> DecisionExecutionResult:
    """执行 Stage 6 全部治理门禁与双开关写回：L1–L4 分级授权、TOCTOU 重验、防重复执行与幂等动作落账。"""
    decision = DecisionOutput.model_validate(log_record["output"])
    if decision.status != "RECOMMENDED":
        raise ValueError(f"决策 `{decision.decision_id}` 当前状态为 `{decision.status}`，禁止进入 Stage 6 执行写回")
    if getattr(decision, "data_basis", None) == "example" or getattr(decision, "example_fact_keys", None):
        raise ValueError(
            f"决策 `{decision.decision_id}` 依赖未经确认的模型示例值，仅支持试算参考，禁止执行写回"
        )

    autonomy = decision.autonomy_level
    chosen_id = exec_req.option_id or log_record.get("chosen_option_id") or decision.recommended_option_id
    option = next((o for o in decision.options if o.option_id == chosen_id), None)
    if option is None:
        raise ValueError(f"候选方案 `{chosen_id}` 不存在于决策 `{decision.decision_id}` 中")

    if not option.feasible:
        raise ValueError(
            f"方案 `{option.option_id}` 违反硬约束（{'；'.join(option.constraint_violations)}），禁止执行写回"
        )

    # 防重复执行护栏：已完成正式写回落账的决策，禁止重复执行或切换方案
    prev_exec = log_record.get("execution")
    already_dispatched = (
        isinstance(prev_exec, dict)
        and not prev_exec.get("shadow_mode")
        and (
            prev_exec.get("state") in ("approved_and_executed", "auto_executed_l3", "execution_unknown")
            or (prev_exec.get("state") == "approved_and_recorded" and bool(prev_exec.get("action_receipts")))
        )
    )
    if not exec_req.shadow and already_dispatched:
        assert isinstance(prev_exec, dict)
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
            f"决策 `{decision.decision_id}` 已按方案 `{prev_opt}` 完成执行，禁止重复执行"
        )

    if getattr(decision, "governance_tier", "governed") == "sandbox" and not bool(exec_req.shadow or decision.shadow_mode):
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="read_only_l1",
            autonomy_level="L1",
            shadow_mode=True,
            message="沙盘演练态隔离拦截：当前决策包含未签认参考假设，不可触发正式写回。",
        )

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
            message="架构红线拦截：L4 高频实时闭环严禁走 AgentLab Harness 热路径。",
        )

    override_applied = bool(decision.recommended_option_id and option.option_id != decision.recommended_option_id)
    eff_override_code = exec_req.override_reason_code or log_record.get("override_reason_code")
    eff_override_note = exec_req.override_note or str(log_record.get("override_reason_note") or "")
    if override_applied and eff_override_code is None:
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

    # TOCTOU 二次状态重验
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
                override_reason_code=eff_override_code,
                override_note=eff_override_note,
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
                override_reason_code=eff_override_code,
                override_note=eff_override_note,
                stale_diff=stale_diff,
                message=f"决策保质期或状态漂移门禁拦截：{stale_diff.summary}。请核对差量后重新评估，或显式确认继续。",
            )

    # 资源预占校验仅在实验区启用（contention 非 None）时执行
    contention_warnings = (
        contention.check_contention(option.resource_claims, exclude_decision_id=decision.decision_id, now=now)
        if contention is not None
        else []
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
            override_reason_code=eff_override_code,
            override_note=eff_override_note,
            contention_warnings=contention_warnings,
            message="跨决策资源竞争拦截：多个待批决策对同一稀缺资源存在超卖冲突，请先协调释放。",
        )

    # L3 护栏再次核验（空护栏或任一条失败即升级 L2）
    guardrail_violations: list[str] = []
    if autonomy == "L3":
        guardrails = list(spec.l3_guardrails) if spec else []
        if not guardrails:
            guardrail_violations = ["模型未配置 L3 自动执行护栏，禁止免批执行"]
            g_ok = False
        else:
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
                **{k: v for k, v in (option.action_params or {}).items() if not str(k).startswith("_") and isinstance(v, (int, float, bool, str))},
                **live_metrics_eff,
            }
            g_ok, guardrail_violations, _ = evaluate_hard_constraints(guardrails, g_ctx)
        if not g_ok and not exec_req.approved:
            if contention is not None and not is_shadow and option.resource_claims:
                contention.reserve(
                    decision_id=decision.decision_id,
                    claims=option.resource_claims,
                    ttl_seconds=spec.ttl_seconds if spec else 14400,
                    actor=exec_req.actor,
                    owner=log_record.get("owner_key") or log_record.get("owner") or exec_req.actor,
                )
            task_id = None if is_shadow else await _bridge_approval_task(
                decision=decision,
                option=option,
                actor=exec_req.actor,
                title_prefix="L3 超护栏升级人工审批",
                approval_policy=exec_req.approval_policy,
                approvers=exec_req.approvers,
                ports=ports,
            )
            return DecisionExecutionResult(
                decision_id=decision.decision_id,
                option_id=option.option_id,
                state="escalated_to_l2",
                autonomy_level="L2",
                shadow_mode=is_shadow,
                override_applied=override_applied,
                override_reason_code=eff_override_code,
                override_note=eff_override_note,
                task_id=task_id,
                contention_warnings=contention_warnings,
                guardrail_violations=guardrail_violations,
                message="L3 护栏越界，已自动升级为 L2 人工审批单：" + "；".join(guardrail_violations),
            )

    # L2 未签批拦截
    is_already_approved = exec_req.approved or log_record.get("approval_status") == "approved"
    if autonomy == "L2" and not is_already_approved:
        if is_shadow:
            return DecisionExecutionResult(
                decision_id=decision.decision_id,
                option_id=option.option_id,
                state="shadow_recorded",
                autonomy_level=autonomy,
                shadow_mode=True,
                override_applied=override_applied,
                override_reason_code=eff_override_code,
                override_note=eff_override_note,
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
            ports=ports,
        )
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="awaiting_approval",
            autonomy_level=autonomy,
            shadow_mode=False,
            override_applied=override_applied,
            override_reason_code=eff_override_code,
            override_note=eff_override_note,
            task_id=task_id,
            contention_warnings=contention_warnings,
            message=f"已生成 L2 决策审批单，等待「{decision.required_approver_role or '业务负责人'}」签字确认。",
        )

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
            override_reason_code=eff_override_code,
            override_note=eff_override_note,
            action_receipts=preview_receipts,
            stale_diff=stale_diff,
            contention_warnings=contention_warnings,
            guardrail_violations=guardrail_violations,
            message="Shadow 影子模式：全部 Stage 6 门禁通过，已记录影子执行轨迹，未发生外部写入。",
        )

    # 双开关裁决执行环境（默认 ledger_only）
    model_env = getattr(spec, "execution_environment", None) or getattr(decision, "execution_environment", "ledger_only")
    dispatch_env, downgraded, downgrade_note = resolve_execution_environment(
        model_env=model_env,
        requested_env=exec_req.environment,
    )

    receipts, batch_outcome = await _record_action_steps(
        decision=decision,
        option=option,
        environment=dispatch_env,
        explicit_idem_key=exec_req.idempotency_key,
        actor=exec_req.actor,
        ports=ports,
    )
    if batch_outcome == "failed":
        if contention is not None:
            contention.release(decision.decision_id, final_status="released")
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="execution_failed",
            autonomy_level=autonomy,
            shadow_mode=False,
            override_applied=override_applied,
            override_reason_code=eff_override_code,
            override_note=eff_override_note,
            action_receipts=receipts,
            stale_diff=stale_diff,
            contention_warnings=contention_warnings,
            guardrail_violations=guardrail_violations,
            idempotency_key=exec_req.idempotency_key or (receipts[0]["idempotency_key"] if receipts else None),
            message="外部能力执行失败，已自动触发已成功步骤的逆序补偿回滚，请检查回执明细。",
        )
    if batch_outcome == "unknown":
        return DecisionExecutionResult(
            decision_id=decision.decision_id,
            option_id=option.option_id,
            state="execution_unknown",
            autonomy_level=autonomy,
            shadow_mode=False,
            override_applied=override_applied,
            override_reason_code=eff_override_code,
            override_note=eff_override_note,
            action_receipts=receipts,
            stale_diff=stale_diff,
            contention_warnings=contention_warnings,
            guardrail_violations=guardrail_violations,
            idempotency_key=exec_req.idempotency_key or (receipts[0]["idempotency_key"] if receipts else None),
            message="外部能力响应超时或结果未知，禁止自动重发，请核实外部系统状态后再做处理。",
        )

    if contention is not None:
        contention.release(decision.decision_id, final_status="committed")
    is_l3_auto = autonomy == "L3" and not guardrail_violations and not is_already_approved
    if batch_outcome == "noop":
        final_state = "auto_executed_l3" if is_l3_auto else "approved_and_recorded"
        final_msg = "L3 护栏内自动采纳并留痕（无外部系统写回动作）" if is_l3_auto else "已采纳，无外部动作"
    else:
        final_state = "auto_executed_l3" if is_l3_auto else "approved_and_executed"
        has_live = any(r.get("connector_mode") == "live_capability" for r in receipts)
        if is_l3_auto:
            final_msg = f"L3 护栏内自动执行完成（共 {len(receipts)} 步动作回执，模式：{dispatch_env}）"
        elif dispatch_env == "simulated":
            final_msg = f"已在演练环境完成审批模拟（共 {len(receipts)} 步模拟回执，未触发外部系统写回）"
        elif has_live:
            final_msg = f"已获批准并完成外部系统写回（共 {len(receipts)} 步回执，环境：{dispatch_env}）"
        else:
            final_msg = f"已完成落账留痕（共 {len(receipts)} 步动作，仅落账模式未调用外部系统）"
    if downgraded and downgrade_note:
        final_msg = f"{final_msg}；{downgrade_note}"

    return DecisionExecutionResult(
        decision_id=decision.decision_id,
        option_id=option.option_id,
        state=final_state,  # type: ignore[arg-type]
        autonomy_level=autonomy,
        shadow_mode=False,
        override_applied=override_applied,
        override_reason_code=eff_override_code,
        override_note=eff_override_note,
        action_receipts=receipts,
        stale_diff=stale_diff,
        contention_warnings=contention_warnings,
        guardrail_violations=guardrail_violations,
        idempotency_key=exec_req.idempotency_key or (receipts[0]["idempotency_key"] if receipts else None),
        message=final_msg,
    )


__all__ = [
    "compute_fact_fingerprint",
    "compute_step_idempotency_key",
    "compute_step_payload_hash",
    "execute_decision_stage6",
    "is_live_writeback_enabled",
    "resolve_execution_environment",
    "rollback_decision_stage6",
]
