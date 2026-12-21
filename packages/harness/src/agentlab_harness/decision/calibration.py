"""Stage 7 闭环校准提案与历史策略回放（`decision.calibration`，纯内核零 `app.*` 依赖）。

核心规范：
1. **双源改选统计**：同时读取 `execution` 与审批记录顶层的 `override_applied` / `override_reason_code`；
2. **最小样本门槛**：已回填结果的记录少于 5 条（`min_outcome_samples=5`）时，仅展示统计并标注「样本不足」，不生成校准建议；
3. **各指标偏差中位数**：按指标计算中位相对偏差与均值相对偏差；
4. **安全采纳草稿**：采纳校准建议只生成新的 `draft` 版本草稿，发布前仍强制通过黄金样例校验。
"""
from __future__ import annotations

import asyncio
from collections import Counter
import copy
import statistics
from typing import Any, Awaitable, Callable

from agentlab_harness.decision.model import DecisionModel
from agentlab_harness.decision.schema import (
    CalibrationProposal,
    DecisionOutput,
    DecisionRequest,
    OVERRIDE_REASON_LABELS,
    PolicyReplayCaseDiff,
    PolicyReplayReport,
    PolicyReplayRequest,
    utc_iso,
)

DEFAULT_MIN_OUTCOME_SAMPLES = 5


def _bump_patch(ver: str) -> str:
    parts = [p for p in str(ver or "1.0.0").split(".")]
    nums: list[int] = []
    for p in parts[:3]:
        digits = "".join(ch for ch in p if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    nums[2] += 1
    return ".".join(str(x) for x in nums)


def generate_calibration_proposals(
    rows: list[dict[str, Any]],
    *,
    min_outcome_samples: int = DEFAULT_MIN_OUTCOME_SAMPLES,
) -> dict[str, Any]:
    """统计模型运行表现（改选率、指标偏差中位数）并在样本充足（>= 5 条结果回填）时生成待人工审核的校准建议。"""
    override_counts: Counter[tuple[str, str]] = Counter()
    override_notes: dict[tuple[str, str], list[str]] = {}
    drift_by_method_metric: dict[tuple[str, str], list[float]] = {}
    drift_by_metric_all: dict[str, list[float]] = {}
    total_executed = 0
    total_overridden = 0
    total_outcomes = 0
    total_drifted = 0

    for r in rows:
        mid = str(r.get("method_id") or r.get("model_id") or "unknown")
        ex = r.get("execution") if isinstance(r.get("execution"), dict) else None
        is_shadow = bool(ex.get("shadow_mode")) if ex else False
        is_exec_or_approved = (
            (ex is not None and ex.get("state") in ("approved_and_executed", "approved_and_recorded", "auto_executed_l3") and not is_shadow)
            or r.get("approval_status") == "approved"
        )
        if is_exec_or_approved:
            total_executed += 1
            ov_applied = bool((ex and ex.get("override_applied")) or r.get("override_applied"))
            if ov_applied:
                total_overridden += 1
                code = str(
                    (ex.get("override_reason_code") if ex else None)
                    or r.get("override_reason_code")
                    or "other"
                )
                override_counts[(mid, code)] += 1
                note_txt = str(
                    (ex.get("override_note") if ex else None)
                    or r.get("override_reason_note")
                    or ""
                ).strip()
                if note_txt:
                    override_notes.setdefault((mid, code), []).append(note_txt)

        dr = r.get("drift_report") or ((r.get("outcome") or {}).get("drift_report") if isinstance(r.get("outcome"), dict) else None)
        if isinstance(dr, dict):
            total_outcomes += 1
            if dr.get("drifted"):
                total_drifted += 1
            for mk, detail in (dr.get("metric_drifts") or {}).items():
                if isinstance(detail, dict) and detail.get("relative_drift") is not None:
                    val_f = float(detail["relative_drift"])
                    drift_by_method_metric.setdefault((mid, mk), []).append(val_f)
                    drift_by_metric_all.setdefault(mk, []).append(val_f)

    median_drift_by_metric: dict[str, dict[str, float | int]] = {}
    for mk, rels in sorted(drift_by_metric_all.items()):
        if not rels:
            continue
        median_drift_by_metric[mk] = {
            "count": len(rels),
            "median_relative_drift": round(float(statistics.median(rels)), 4),
            "mean_relative_drift": round(sum(rels) / len(rels), 4),
        }

    sufficient = total_outcomes >= max(0, int(min_outcome_samples))
    proposals: list[CalibrationProposal] = []

    if sufficient:
        for (mid, code), cnt in override_counts.most_common():
            if cnt >= 1:
                label = OVERRIDE_REASON_LABELS.get(code, code)
                notes = override_notes.get((mid, code)) or []
                severity = "high" if cnt >= 3 else ("warning" if cnt >= 2 else "info")
                proposals.append(
                    CalibrationProposal(
                        proposal_id=f"cal_{mid.split('@', 1)[0]}_override_{code}",
                        method_id=mid,
                        category="override_pattern",
                        severity=severity,
                        title=f"高频人工改选归因：{label}（{cnt} 次）",
                        evidence_count=cnt,
                        summary=(
                            f"模型 `{mid}` 累计出现 {cnt} 次「{label}」人工改选。"
                            + (f" 代表备注：{'；'.join(notes[:3])}" if notes else "")
                        ),
                        suggested_change={
                            "override_reason_code": code,
                            "policy_overrides": (
                                {"min_margin": 0.13}
                                if mid.startswith("mfg-") and code in ("strategic_customer", "risk_preference")
                                else ({"min_recovery_rate": 0.25} if mid.startswith("inv-") else {})
                            ),
                            "recommended_action": "将高频隐性业务规则沉淀为显式策略参数，经历史回放与黄金样例校验后发版",
                        },
                    )
                )

        for (mid, mk), rels in drift_by_method_metric.items():
            if not rels:
                continue
            med_rel = float(statistics.median(rels))
            if abs(med_rel) >= 0.08:
                direction = "高估" if med_rel < 0 else "低估"
                replay_policy_patch: dict[str, Any] = {}
                replay_assumptions_patch: dict[str, Any] = {}
                if mid.startswith("mfg-") and mk in ("gross_margin_rate", "net_profit_cny"):
                    if med_rel < 0:
                        replay_policy_patch["min_margin"] = 0.18
                        replay_assumptions_patch["material_cost_pct"] = round(min(0.10, abs(med_rel) * 0.35), 4)
                    else:
                        replay_policy_patch["min_margin"] = 0.14
                elif mid.startswith("inv-") and mk in ("recovery_rate", "cash_recovered_cny"):
                    replay_policy_patch["min_recovery_rate"] = 0.35 if med_rel < 0 else 0.25
                proposals.append(
                    CalibrationProposal(
                        proposal_id=f"cal_{mid.split('@', 1)[0]}_drift_{mk}",
                        method_id=mid,
                        category="metric_drift",
                        severity="high" if abs(med_rel) >= 0.15 else "warning",
                        title=f"系统性预测偏差：指标 `{mk}` 中位{direction} {abs(med_rel)*100:.1f}%",
                        evidence_count=len(rels),
                        summary=(
                            f"模型 `{mid}` 在 {len(rels)} 次事后复盘中，指标 `{mk}` 的相对偏差中位数为 "
                            f"{med_rel*100:+.1f}%（实际相对预期{direction}），建议校准默认假设参数。"
                        ),
                        suggested_change={
                            "metric": mk,
                            "median_relative_drift": round(med_rel, 4),
                            "policy_overrides": replay_policy_patch,
                            "assumptions_override": replay_assumptions_patch,
                            "recommended_action": "调整默认策略或假设参数并在历史封存快照上回放验真后发布新版",
                        },
                    )
                )

    status_message = (
        f"已收集 {total_outcomes} 条事后结果回填样本，生成 {len(proposals)} 条校准建议"
        if sufficient
        else f"样本不足（当前已回填结果 {total_outcomes} 条，至少需要 {min_outcome_samples} 条才生成校准建议）"
    )

    return {
        "total_decisions": len(rows),
        "total_executed": total_executed,
        "total_overridden": total_overridden,
        "override_rate": round(total_overridden / total_executed, 4) if total_executed else 0.0,
        "outcome_count": total_outcomes,
        "total_drifted": total_drifted,
        "sufficient_samples": sufficient,
        "min_outcome_samples": int(min_outcome_samples),
        "status_message": status_message,
        "median_drift_by_metric": median_drift_by_metric,
        "override_breakdown": {f"{mid}:{code}": cnt for (mid, code), cnt in override_counts.items()},
        "proposals": [p.model_dump() for p in proposals],
    }


def build_calibrated_draft_model(
    model: DecisionModel,
    *,
    policy_overrides: dict[str, Any] | None = None,
    assumptions_override: dict[str, Any] | None = None,
    note: str = "",
    actor: str | None = None,
) -> DecisionModel:
    """将校准建议生成新的受管模型草稿版本（状态固定为 draft，发布前强制黄金样例校验）。"""
    next_policy = dict(model.policy or {})
    for k, v in (policy_overrides or {}).items():
        if isinstance(v, (int, float)):
            next_policy[str(k)] = float(v)
    next_assumps = dict(model.default_assumptions or {})
    for k, v in (assumptions_override or {}).items():
        if isinstance(v, (int, float)):
            next_assumps[str(k)] = float(v)
    next_ver = _bump_patch(model.version)
    desc_base = str(model.description or "").strip()
    cal_suffix = f"（校准建议：{note.strip()[:80]}）" if note.strip() else ""
    next_desc = f"{desc_base}{cal_suffix}" if cal_suffix and cal_suffix not in desc_base else desc_base
    return model.model_copy(
        update={
            "version": next_ver,
            "status": "draft",
            "source": "custom" if model.source == "builtin" else model.source,
            "policy": next_policy,
            "default_assumptions": next_assumps,
            "description": next_desc,
            "created_by": actor or model.created_by,
            "updated_at": utc_iso(),
        }
    )


async def run_policy_replay(
    logs: list[dict[str, Any]],
    replay_req: PolicyReplayRequest,
    evaluate_fn: Callable[[DecisionRequest], Awaitable[DecisionOutput]],
    *,
    on_progress: Callable[[int, int, str], None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> PolicyReplayReport:
    """在历史封存决策快照上确定性重放候选策略或新版本模型，输出对比报告。"""
    cases: list[PolicyReplayCaseDiff] = []
    status_transitions: Counter[str] = Counter()
    agg_deltas: dict[str, float] = {}
    changed_count = 0
    blocked_losses = 0
    total = len(logs)

    for idx, rec in enumerate(logs, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        orig_out = rec.get("output") or {}
        allowed_fields = set(DecisionRequest.model_fields.keys())
        orig_req_raw = {
            k: v
            for k, v in copy.deepcopy(rec.get("request") or {}).items()
            if k in allowed_fields
        }
        if not orig_req_raw:
            continue

        orig_req_raw["facts"] = copy.deepcopy(rec.get("facts_snapshot") or orig_req_raw.get("facts") or {})
        orig_req_raw["policy_overrides"] = {**(orig_req_raw.get("policy_overrides") or {}), **replay_req.policy_overrides}
        orig_req_raw["assumptions_override"] = {**(orig_req_raw.get("assumptions_override") or {}), **replay_req.assumptions_override}
        if replay_req.hard_constraints_override is not None:
            orig_req_raw["hard_constraints"] = list(replay_req.hard_constraints_override)
        if replay_req.target_method_id:
            orig_req_raw["method_id"] = replay_req.target_method_id
        orig_req_raw["shadow"] = True
        orig_req_raw["reserve_resources"] = False
        orig_req_raw["fact_timestamps"] = {}

        replay_input = DecisionRequest.model_validate(orig_req_raw)
        replayed = await evaluate_fn(replay_input)

        orig_status = str(orig_out.get("status") or "REFUSED")
        orig_rec_id = orig_out.get("recommended_option_id")
        new_status = replayed.status
        new_rec_id = replayed.recommended_option_id
        changed = (orig_status != new_status) or (orig_rec_id != new_rec_id)
        if changed:
            changed_count += 1
        status_transitions[f"{orig_status}->{new_status}"] += 1

        orig_opts = {o.get("option_id"): o for o in (orig_out.get("options") or [])}
        new_opts = {o.option_id: o for o in replayed.options}
        orig_metrics = (orig_opts.get(orig_rec_id) or {}).get("projected_metrics") or {}
        new_metrics = (new_opts.get(new_rec_id).projected_metrics if new_rec_id in new_opts else {}) or {}

        deltas: dict[str, float] = {}
        for mk in sorted(set(orig_metrics) | set(new_metrics)):
            ov = orig_metrics.get(mk)
            nv = new_metrics.get(mk)
            if isinstance(ov, (int, float)) and isinstance(nv, (int, float)):
                d = round(float(nv) - float(ov), 6)
                deltas[mk] = d
                agg_deltas[mk] = round(agg_deltas.get(mk, 0.0) + d, 6)

        actual_outcome = (rec.get("outcome") or {}).get("actual_metrics") or {}
        had_loss: bool | None = None
        if actual_outcome:
            policy_snap = rec.get("policy_snapshot") or {}
            min_margin_floor = policy_snap.get("min_margin")
            profit_val = actual_outcome.get("net_profit_cny")
            margin_val = actual_outcome.get("gross_margin_rate")
            had_loss = bool(
                (isinstance(profit_val, (int, float)) and profit_val < 0)
                or (isinstance(margin_val, (int, float)) and isinstance(min_margin_floor, (int, float)) and margin_val < float(min_margin_floor))
            )
            if had_loss and orig_status == "RECOMMENDED" and (
                new_status == "REFUSED" or (new_rec_id in new_opts and new_opts[new_rec_id].is_baseline)
            ):
                blocked_losses += 1

        cases.append(
            PolicyReplayCaseDiff(
                decision_id=str(rec.get("decision_id") or ""),
                request_id=str(rec.get("request_id") or ""),
                original_status=orig_status,  # type: ignore[arg-type]
                replayed_status=new_status,
                original_recommended=orig_rec_id,
                replayed_recommended=new_rec_id,
                changed=changed,
                metric_deltas=deltas,
                had_negative_actual_outcome=had_loss,
            )
        )
        if on_progress is not None:
            on_progress(idx, total, str(rec.get("decision_id") or ""))

    return PolicyReplayReport(
        source_method_id=replay_req.method_id,
        target_method_id=replay_req.target_method_id or replay_req.method_id,
        policy_overrides=dict(replay_req.policy_overrides),
        cases_evaluated=len(cases),
        cases_changed=changed_count,
        flip_rate=round(changed_count / len(cases), 4) if cases else 0.0,
        status_transitions=dict(status_transitions),
        aggregate_metric_deltas=agg_deltas,
        newly_blocked_loss_cases=blocked_losses,
        cases=cases,
    )


__all__ = [
    "DEFAULT_MIN_OUTCOME_SAMPLES",
    "build_calibrated_draft_model",
    "generate_calibration_proposals",
    "run_policy_replay",
]
