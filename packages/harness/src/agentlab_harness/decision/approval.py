"""Stage 6 审批待办与 Stage 7 结果回填 / 偏差追踪（纯内核，零 `app.*` 依赖）。

审批架构原则（见重构方案开放问题 2）：
- 审批操作只保留在主平台的「待办收件箱（TaskCard）」一处执行；
- 本模块只负责：
  1. `submit_for_approval`：创建审批待办并标记 `approval_status="pending"`；
  2. `complete_approval`：接收审批回调（批准或驳回），记录最终采纳方案并进入结果回填期；
  3. `record_outcome`：写入事后真实业务指标并计算预期 vs 实际偏差（Decision Drift）。
- 外部系统多步写回与逆序补偿回滚已隔离至 `decision/experimental/writeback.py`。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from typing import Any

from agentlab_harness.decision.ports import DecisionPorts, get_decision_ports
from agentlab_harness.decision.schema import (
    DecisionOption,
    DecisionOutcomeRequest,
    DecisionOutput,
    DriftReport,
    OVERRIDE_REASON_LABELS,
    utc_iso,
)


class ExampleFactsApprovalError(ValueError):
    """决策依赖未经确认的模型示例值时拒绝提交审批（对应 HTTP 409 decision_example_facts）。"""

    code = "decision_example_facts"

    def __init__(self, message: str, example_fact_keys: list[str] | None = None) -> None:
        super().__init__(message)
        self.example_fact_keys = list(example_fact_keys or [])


def compute_fact_fingerprint(facts: dict[str, Any]) -> str:
    clean = {k: v for k, v in (facts or {}).items() if not str(k).startswith("_")}
    raw = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def submit_for_approval(
    decision_id: str,
    *,
    option_id: str | None = None,
    actor: str = "operator",
    override_reason_code: str | None = None,
    override_reason_note: str = "",
    approvers: list[dict[str, Any]] | None = None,
    approval_policy: dict[str, Any] | None = None,
    ports: DecisionPorts | None = None,
) -> dict[str, Any]:
    """为受管决策单提交待办收件箱审批任务。"""
    eff_ports = ports or get_decision_ports()
    rec = await eff_ports.repository.get_record(decision_id)
    if rec is None:
        raise KeyError(f"决策记录 `{decision_id}` 不存在")

    output = DecisionOutput.model_validate(rec["output"])
    if output.status != "RECOMMENDED":
        raise ValueError(f"仅 `RECOMMENDED` 状态的决策单可提交审批（当前为 {output.status}）")
    if output.data_basis == "example" or output.example_fact_keys:
        keys_preview = "、".join(output.example_fact_keys[:6]) or "未确认示例输入"
        raise ExampleFactsApprovalError(
            f"当前决策依赖未确认的模型示例值（{keys_preview}），仅作试算参考，禁止提交审批；请改用实测数据或手工核对后重新评估。",
            example_fact_keys=list(output.example_fact_keys),
        )
    if output.autonomy_level == "L1":
        raise ValueError("L1 仅支持参考分析，不可提交执行审批")

    target_id = option_id or output.recommended_option_id or output.baseline_option_id
    opt = next((o for o in output.options if o.option_id == target_id), None)
    if opt is None:
        raise ValueError(f"候选方案 `{target_id}` 不存在")
    if not opt.feasible:
        raise ValueError(f"候选方案 `{opt.option_id}` 违反硬约束，禁止提交审批")

    override_applied = bool(output.recommended_option_id and opt.option_id != output.recommended_option_id)
    if override_applied and not str(override_reason_code or "").strip():
        raise ValueError(
            "改选非推荐方案必须填写改选原因代码（override_reason_code），可选："
            + ", ".join(OVERRIDE_REASON_LABELS.keys())
        )

    if rec.get("approval_status") == "pending" and rec.get("approval_task_id"):
        return {
            "decision_id": decision_id,
            "approval_task_id": rec["approval_task_id"],
            "approval_status": "pending",
            "chosen_option_id": rec.get("chosen_option_id") or opt.option_id,
            "summary": "该决策单已有待办审批任务正在流转中，请前往待办收件箱处理。",
        }

    eff_policy = approval_policy
    if eff_policy is None and getattr(output, "approval_policy", None) in ("any", "all"):
        eff_policy = {"kind": output.approval_policy}

    task_id = await eff_ports.approval.request_approval(
        decision=output,
        option=opt,
        actor=actor,
        title_prefix="决策审批",
        approval_policy=eff_policy,
        approvers=approvers,
    )
    now = utc_iso()
    rec["chosen_option_id"] = opt.option_id
    rec["approval_task_id"] = task_id
    rec["approval_status"] = "pending"
    rec["approval_submitted_by"] = actor
    rec["approval_submitted_at"] = now
    if override_applied:
        rec["override_applied"] = True
        rec["override_reason_code"] = str(override_reason_code)
        rec["override_reason_note"] = str(override_reason_note or "").strip()
    rec["updated_at"] = now
    await eff_ports.repository.save_record(rec)

    return {
        "decision_id": decision_id,
        "approval_task_id": task_id,
        "approval_status": "pending",
        "chosen_option_id": opt.option_id,
        "override_applied": override_applied,
        "summary": (
            f"已为方案 {opt.option_id} 创建待办审批任务（{task_id}），请前往待办收件箱完成签批。"
            if task_id
            else f"已标记方案 {opt.option_id} 等待人工审批（未绑定外部待办系统）。"
        ),
    }


async def complete_approval(
    decision_id: str,
    *,
    approved: bool,
    actor: str = "approver",
    chosen_option_id: str | None = None,
    override_reason_code: str | None = None,
    override_reason_note: str = "",
    comment: str = "",
    outcome_harvest_days: int = 7,
    enforce_sod: bool = False,
    ports: DecisionPorts | None = None,
) -> dict[str, Any]:
    """由待办收件箱审批回调触发：落地审批结论，记录采纳动作并设定结果回填窗口。"""
    eff_ports = ports or get_decision_ports()
    rec = await eff_ports.repository.get_record(decision_id)
    if rec is None:
        raise KeyError(f"决策记录 `{decision_id}` 不存在")

    submitted_by = str(rec.get("approval_submitted_by") or "").strip()
    if enforce_sod and actor and submitted_by and str(actor).strip() == submitted_by:
        raise PermissionError("不能审批自己发起的决策（职责分离约束）")

    output = DecisionOutput.model_validate(rec["output"])
    opt_id = chosen_option_id or rec.get("chosen_option_id") or output.recommended_option_id or output.baseline_option_id
    opt: DecisionOption | None = next((o for o in output.options if o.option_id == opt_id), None)
    if approved and opt is not None and not opt.feasible:
        raise ValueError(f"方案 `{opt.option_id}` 违反硬约束，不能批准执行")

    now_dt = datetime.now(timezone.utc)
    now_iso = utc_iso(now_dt)
    rec["chosen_option_id"] = opt_id
    rec["approval_status"] = "approved" if approved else "rejected"
    rec["approval_resolved_by"] = actor
    rec["approval_resolved_at"] = now_iso
    rec["approval_comment"] = str(comment or "").strip()

    if override_reason_code:
        rec["override_applied"] = True
        rec["override_reason_code"] = str(override_reason_code)
        rec["override_reason_note"] = str(override_reason_note or "").strip()

    if approved:
        rec["execution_state"] = "approved_and_recorded"
        rec["outcome_due_at"] = utc_iso(now_dt + timedelta(days=max(1, int(outcome_harvest_days))))
        rec["execution"] = {
            "decision_id": decision_id,
            "option_id": opt_id,
            "state": "approved_and_recorded",
            "actor": actor,
            "override_applied": bool(rec.get("override_applied")),
            "override_reason_code": rec.get("override_reason_code"),
            "override_note": rec.get("override_reason_note") or "",
            "executed_at": now_iso,
            "summary": f"已由 {actor} 批准方案 {opt_id} 并完成动作留痕，等待事后结果回填与偏差校准。",
        }
    else:
        rec["execution_state"] = "rejected"
        rec["execution"] = {
            "decision_id": decision_id,
            "option_id": opt_id,
            "state": "rejected",
            "actor": actor,
            "executed_at": now_iso,
            "summary": f"已由 {actor} 驳回方案 {opt_id}。",
        }

    rec["updated_at"] = now_iso
    await eff_ports.repository.save_record(rec)
    return rec


async def record_outcome(
    decision_id: str,
    outcome_req: DecisionOutcomeRequest | dict[str, Any],
    *,
    drift_threshold: float = 0.10,
    ports: DecisionPorts | None = None,
) -> tuple[dict[str, Any], DriftReport]:
    """Stage 7：写入事后真实业务观测指标并计算预期 vs 实际偏差（Decision Drift）。"""
    eff_ports = ports or get_decision_ports()
    req = outcome_req if isinstance(outcome_req, DecisionOutcomeRequest) else DecisionOutcomeRequest.model_validate(outcome_req)
    rec = await eff_ports.repository.get_record(decision_id)
    if rec is None:
        raise KeyError(f"决策记录 `{decision_id}` 不存在")

    out = rec.get("output") or {}
    exec_info = rec.get("execution") or {}
    chosen_id = (
        rec.get("chosen_option_id")
        or (exec_info.get("option_id") if isinstance(exec_info, dict) else None)
        or out.get("recommended_option_id")
        or out.get("baseline_option_id")
        or ""
    )
    options = out.get("options") or []
    chosen_opt = next((o for o in options if o.get("option_id") == chosen_id), None)
    if chosen_opt is None and options:
        chosen_opt = options[0]
        chosen_id = str(chosen_opt.get("option_id") or "")
    projected = dict((chosen_opt or {}).get("projected_metrics") or {})

    metric_drifts: dict[str, dict[str, float | None]] = {}
    max_rel = 0.0
    for mk, actual_v in (req.actual_metrics or {}).items():
        act = float(actual_v)
        proj = projected.get(mk)
        if proj is not None:
            proj_f = float(proj)
            abs_err = round(act - proj_f, 6)
            rel_err = (
                round(abs_err / abs(proj_f), 6)
                if abs(proj_f) > 1e-9
                else (0.0 if math.isclose(abs_err, 0.0) else 1.0)
            )
            max_rel = max(max_rel, abs(rel_err))
            metric_drifts[mk] = {
                "projected": round(proj_f, 6),
                "actual": round(act, 6),
                "absolute_drift": abs_err,
                "relative_drift": rel_err,
            }
        else:
            metric_drifts[mk] = {
                "projected": None,
                "actual": round(act, 6),
                "absolute_drift": None,
                "relative_drift": None,
            }

    obs_ts = req.observed_at or utc_iso()
    report = DriftReport(
        decision_id=decision_id,
        option_id=chosen_id,
        projected_metrics={k: float(v) for k, v in projected.items() if isinstance(v, (int, float))},
        actual_metrics={k: float(v) for k, v in (req.actual_metrics or {}).items()},
        metric_drifts=metric_drifts,
        max_abs_relative_drift=round(max_rel, 6),
        drifted=max_rel > drift_threshold,
        drift_threshold=drift_threshold,
        observed_at=obs_ts,
    )
    outcome_payload = {
        "actual_metrics": dict(req.actual_metrics),
        "observed_at": obs_ts,
        "notes": req.notes,
        "actor": req.actor,
        "drift_report": report.model_dump(),
    }
    rec["outcome"] = outcome_payload
    rec["drift_report"] = report.model_dump()
    rec["updated_at"] = utc_iso()
    await eff_ports.repository.save_record(rec)
    return rec, report


__all__ = [
    "complete_approval",
    "compute_fact_fingerprint",
    "record_outcome",
    "submit_for_approval",
]
