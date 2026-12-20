"""策略回放（Policy Replay）与偏差/改选归因校准提案（Experimental，零 `app.*` 依赖）。"""
from __future__ import annotations

import asyncio
from collections import Counter
import copy
from typing import Any, Awaitable, Callable

from agentlab_harness.decision.schema import (
    CalibrationProposal,
    DecisionOutput,
    DecisionRequest,
    OVERRIDE_REASON_LABELS,
    PolicyReplayCaseDiff,
    PolicyReplayReport,
    PolicyReplayRequest,
)


def generate_calibration_proposals(
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """聚类分析历史人工改选归因与事后 Decision Drift，生成待人工审批的校准提案。"""
    override_counts: Counter[tuple[str, str]] = Counter()
    override_notes: dict[tuple[str, str], list[str]] = {}
    drift_by_method_metric: dict[tuple[str, str], list[float]] = {}
    total_executed = 0
    total_overridden = 0
    total_drifted = 0

    for r in rows:
        mid = str(r.get("method_id") or r.get("model_id") or "unknown")
        ex = r.get("execution")
        if (
            isinstance(ex, dict)
            and ex.get("state") in ("approved_and_executed", "auto_executed_l3")
            and not ex.get("shadow_mode")
        ):
            total_executed += 1
            if ex.get("override_applied"):
                total_overridden += 1
                code = str(ex.get("override_reason_code") or "other")
                override_counts[(mid, code)] += 1
                if ex.get("override_note"):
                    override_notes.setdefault((mid, code), []).append(str(ex["override_note"]))

        dr = r.get("drift_report") or ((r.get("outcome") or {}).get("drift_report") if isinstance(r.get("outcome"), dict) else None)
        if isinstance(dr, dict):
            if dr.get("drifted"):
                total_drifted += 1
            for mk, detail in (dr.get("metric_drifts") or {}).items():
                if isinstance(detail, dict) and detail.get("relative_drift") is not None:
                    drift_by_method_metric.setdefault((mid, mk), []).append(float(detail["relative_drift"]))

    proposals: list[CalibrationProposal] = []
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
                        f"方法 `{mid}` 累计出现 {cnt} 次「{label}」人工改选。"
                        + (f" 代表备注：{'；'.join(notes[:3])}" if notes else "")
                    ),
                    suggested_change={
                        "override_reason_code": code,
                        "policy_overrides": (
                            {"min_margin": 0.13}
                            if mid.startswith("mfg-") and code in ("strategic_customer", "risk_preference")
                            else ({"min_recovery_rate": 0.25} if mid.startswith("inv-") else {})
                        ),
                        "recommended_action": "将高频隐性业务规则沉淀为显式策略参数或新约束，并先运行回放验真",
                    },
                )
            )

    for (mid, mk), rels in drift_by_method_metric.items():
        if not rels:
            continue
        mean_rel = sum(rels) / len(rels)
        if abs(mean_rel) >= 0.08:
            direction = "高估" if mean_rel < 0 else "低估"
            replay_policy_patch: dict[str, Any] = {}
            replay_assumptions_patch: dict[str, Any] = {}
            if mid.startswith("mfg-") and mk in ("gross_margin_rate", "net_profit_cny"):
                if mean_rel < 0:
                    replay_policy_patch["min_margin"] = 0.18
                    replay_assumptions_patch["material_cost_pct"] = round(min(0.10, abs(mean_rel) * 0.35), 4)
                else:
                    replay_policy_patch["min_margin"] = 0.14
            elif mid.startswith("inv-") and mk in ("recovery_rate", "cash_recovered_cny"):
                replay_policy_patch["min_recovery_rate"] = 0.35 if mean_rel < 0 else 0.25
            proposals.append(
                CalibrationProposal(
                    proposal_id=f"cal_{mid.split('@', 1)[0]}_drift_{mk}",
                    method_id=mid,
                    category="metric_drift",
                    severity="high" if abs(mean_rel) >= 0.15 else "warning",
                    title=f"系统性预测偏差：指标 `{mk}` 平均{direction} {abs(mean_rel)*100:.1f}%",
                    evidence_count=len(rels),
                    summary=(
                        f"方法 `{mid}` 在 {len(rels)} 次事后复盘中，指标 `{mk}` 的平均相对偏差为 "
                        f"{mean_rel*100:+.1f}%（实际相对预期{direction}），建议校准默认假设参数。"
                    ),
                    suggested_change={
                        "metric": mk,
                        "mean_relative_drift": round(mean_rel, 4),
                        "policy_overrides": replay_policy_patch,
                        "assumptions_override": replay_assumptions_patch,
                        "recommended_action": "调整默认假设参数并在历史封存快照上执行回放后发版",
                    },
                )
            )

    return {
        "total_decisions": len(rows),
        "total_executed": total_executed,
        "total_overridden": total_overridden,
        "override_rate": round(total_overridden / total_executed, 4) if total_executed else 0.0,
        "total_drifted": total_drifted,
        "override_breakdown": {f"{mid}:{code}": cnt for (mid, code), cnt in override_counts.items()},
        "proposals": [p.model_dump() for p in proposals],
    }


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
        orig_req_raw = copy.deepcopy(rec.get("request") or {})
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


__all__ = ["generate_calibration_proposals", "run_policy_replay"]
