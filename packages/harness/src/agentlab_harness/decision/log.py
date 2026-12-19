"""13g. `decision.log` — Stage 7 决策日志持久化、改选归因校准提案与历史策略回放（Guardrails #4 & #5）。

职责：
- 持久化存储每次决策的完整快照（请求、事实、策略、假设、输出、Stage 6 执行与改选记录、Stage 7 实测与偏差）；
- 计算预期值 vs 事后实测偏差（Decision Drift），超阈值推送校准事件；
- 按标准改选原因枚举（`OverrideReasonCode`）与偏差模式聚类生成可人工审阅的 `CalibrationProposal`；
- 支持跨历史封存日志执行确定性 `Policy Replay`（Guardrail #4），量化候选策略/算法版本的翻转率与净收益变化。
"""
from __future__ import annotations

from collections import Counter
import asyncio
import copy
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import threading
from typing import Any, Awaitable, Callable

from agentlab_harness.decision.schema import (
    OVERRIDE_REASON_LABELS,
    CalibrationProposal,
    DecisionExecutionResult,
    DecisionOutcomeRequest,
    DecisionOutput,
    DecisionRequest,
    DecisionRollbackResult,
    DriftReport,
    PolicyReplayCaseDiff,
    PolicyReplayReport,
    PolicyReplayRequest,
    parse_utc_iso,
    utc_iso,
)


class DecisionLogStore:
    """线程安全、文件持久化、可按 `data_dir` 与 `owner` 隔离的决策日志库。"""

    def __init__(self, *, storage_dir: Path | None = None) -> None:
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._lock = threading.Lock()
        self._loaded_dir: str | None = None
        self._records: dict[str, dict[str, Any]] = {}

    def _logs_dir(self) -> Path:
        if self._explicit_dir is not None:
            d = self._explicit_dir / "logs"
            d.mkdir(parents=True, exist_ok=True)
            return d
        from agentlab_harness._io import default_data_dir

        d = default_data_dir() / "harness" / "decisions" / "logs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _ensure_loaded(self) -> None:
        from agentlab_harness._io import file_mtime_ns

        d = self._logs_dir()
        key = str(d.resolve())
        dir_mtime = file_mtime_ns(d)
        with self._lock:
            if self._loaded_dir == key and getattr(self, "_loaded_mtime_ns", 0) == dir_mtime:
                return
            self._records.clear()
            for fp in sorted(d.glob("*.json")):
                try:
                    rec = json.loads(fp.read_text(encoding="utf-8"))
                    if isinstance(rec, dict) and rec.get("decision_id"):
                        self._records[str(rec["decision_id"])] = rec
                except Exception:  # noqa: BLE001
                    continue
            self._loaded_dir = key
            self._loaded_mtime_ns = dir_mtime

    def _persist_one(self, decision_id: str, rec: dict[str, Any]) -> None:
        from agentlab_harness._io import atomic_write_text, file_mtime_ns

        d = self._logs_dir()
        path = d / f"{decision_id}.json"
        atomic_write_text(path, json.dumps(rec, ensure_ascii=False, indent=2) + "\n")
        with self._lock:
            self._loaded_mtime_ns = file_mtime_ns(d)

    def save_evaluation(
        self,
        *,
        request: DecisionRequest,
        output: DecisionOutput,
        facts_snapshot: dict[str, Any],
        policy_snapshot: dict[str, Any],
        assumptions_snapshot: dict[str, Any],
        owner: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        now = utc_iso()
        rec: dict[str, Any] = {
            "decision_id": output.decision_id,
            "request_id": output.request_id,
            "decision_domain": output.decision_domain,
            "method_id": output.method_used.method_id if output.method_used else None,
            "policy_version": output.method_used.policy_version if output.method_used else None,
            "trigger_event": request.trigger_event or "",
            "status": output.status,
            "autonomy_level": output.autonomy_level,
            "recommended_option_id": output.recommended_option_id,
            "selected_option_id": None,
            "execution_state": None,
            "shadow_mode": output.shadow_mode,
            "owner": owner or request.actor,
            "request": request.model_dump(),
            "facts_snapshot": copy.deepcopy(facts_snapshot),
            "policy_snapshot": copy.deepcopy(policy_snapshot),
            "assumptions_snapshot": copy.deepcopy(assumptions_snapshot),
            "output": output.model_dump(),
            "execution": None,
            "execution_history": [],
            "outcome": None,
            "outcome_due_at": None,
            "drift_report": None,
            "created_at": output.created_at or now,
            "updated_at": now,
        }
        with self._lock:
            self._records[output.decision_id] = rec
        self._persist_one(output.decision_id, rec)
        return copy.deepcopy(rec)

    def get(self, decision_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            rec = self._records.get(decision_id)
        if rec is None:
            raise KeyError(f"决策记录 `{decision_id}` 不存在")
        return copy.deepcopy(rec)

    def list_logs(
        self,
        *,
        owner: str | None = None,
        method_id: str | None = None,
        decision_domain: str | None = None,
        status: str | None = None,
        include_shadow: bool = True,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self._ensure_loaded()
        with self._lock:
            rows = list(self._records.values())
        filtered: list[dict[str, Any]] = []
        for r in rows:
            if owner is not None and r.get("owner") != owner:
                continue
            if method_id is not None:
                rm = str(r.get("method_id") or "")
                if rm != method_id and rm.split("@", 1)[0] != method_id.split("@", 1)[0]:
                    continue
            if decision_domain is not None and r.get("decision_domain") != decision_domain:
                continue
            if status is not None and r.get("status") != status:
                continue
            if not include_shadow and r.get("shadow_mode"):
                continue
            filtered.append(copy.deepcopy(r))
        filtered.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return filtered[: max(1, int(limit))]

    def record_execution(
        self,
        decision_id: str,
        result: DecisionExecutionResult,
        *,
        outcome_harvest_days: int = 7,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            rec = self._records.get(decision_id)
            if rec is None:
                raise KeyError(f"决策记录 `{decision_id}` 不存在")
            dumped = result.model_dump()
            rec["execution"] = dumped
            rec["selected_option_id"] = result.option_id
            rec["execution_state"] = result.state
            rec.setdefault("execution_history", []).append(dumped)
            if (
                result.state in ("approved_and_executed", "auto_executed_l3")
                and not result.shadow_mode
                and not rec.get("outcome_due_at")
            ):
                base_dt = parse_utc_iso(result.executed_at) or datetime.now(timezone.utc)
                rec["outcome_due_at"] = utc_iso(base_dt + timedelta(days=max(1, int(outcome_harvest_days))))
            rec["updated_at"] = utc_iso()
            snap = copy.deepcopy(rec)
        self._persist_one(decision_id, snap)
        return snap

    def record_rollback(
        self,
        decision_id: str,
        result: DecisionRollbackResult,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            rec = self._records.get(decision_id)
            if rec is None:
                raise KeyError(f"决策记录 `{decision_id}` 不存在")
            dumped = result.model_dump()
            rec["rollback"] = dumped
            if result.state == "rolled_back":
                rec["execution_state"] = "rolled_back"
                if isinstance(rec.get("execution"), dict):
                    rec["execution"] = {**rec["execution"], "state": "rolled_back"}
            rec.setdefault("rollback_history", []).append(dumped)
            rec["updated_at"] = utc_iso()
            snap = copy.deepcopy(rec)
        self._persist_one(decision_id, snap)
        return snap

    def list_due_for_outcome(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """返回已执行、尚未回填 Stage 7 实际结果且已到 `outcome_due_at` 回收窗口的决策记录。"""
        self._ensure_loaded()
        ref = now or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        due: list[dict[str, Any]] = []
        with self._lock:
            for rec in self._records.values():
                if rec.get("outcome") is not None or rec.get("outcome_harvest_notified_at"):
                    continue
                due_at = parse_utc_iso(rec.get("outcome_due_at"))
                if due_at is not None and due_at <= ref:
                    due.append(copy.deepcopy(rec))
        return due

    def mark_outcome_harvest_notified(self, decision_id: str, notified_at: str | None = None) -> None:
        self._ensure_loaded()
        ts = notified_at or utc_iso()
        with self._lock:
            rec = self._records.get(decision_id)
            if rec is None:
                return
            rec["outcome_harvest_notified_at"] = ts
            rec["updated_at"] = ts
            snap = copy.deepcopy(rec)
        self._persist_one(decision_id, snap)

    def record_outcome(
        self,
        decision_id: str,
        outcome_req: DecisionOutcomeRequest,
        *,
        drift_threshold: float = 0.10,
    ) -> tuple[dict[str, Any], DriftReport]:
        """Stage 7：写入事后真实观测指标并计算预期 vs 实际偏差（Decision Drift）。"""
        self._ensure_loaded()
        with self._lock:
            rec = self._records.get(decision_id)
            if rec is None:
                raise KeyError(f"决策记录 `{decision_id}` 不存在")
            out = rec.get("output") or {}
            exec_info = rec.get("execution") or {}
            chosen_id = (
                exec_info.get("option_id")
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
            for mk, actual_v in (outcome_req.actual_metrics or {}).items():
                act = float(actual_v)
                proj = projected.get(mk)
                if proj is not None:
                    proj_f = float(proj)
                    abs_err = round(act - proj_f, 6)
                    rel_err = round(abs_err / abs(proj_f), 6) if abs(proj_f) > 1e-9 else (0.0 if math.isclose(abs_err, 0.0) else 1.0)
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

            obs_ts = outcome_req.observed_at or utc_iso()
            report = DriftReport(
                decision_id=decision_id,
                option_id=chosen_id,
                projected_metrics={k: float(v) for k, v in projected.items() if isinstance(v, (int, float))},
                actual_metrics={k: float(v) for k, v in (outcome_req.actual_metrics or {}).items()},
                metric_drifts=metric_drifts,
                max_abs_relative_drift=round(max_rel, 6),
                drifted=max_rel > drift_threshold,
                drift_threshold=drift_threshold,
                observed_at=obs_ts,
            )
            rec["outcome"] = {
                "actual_metrics": dict(outcome_req.actual_metrics),
                "observed_at": obs_ts,
                "notes": outcome_req.notes,
                "actor": outcome_req.actor,
            }
            rec["drift_report"] = report.model_dump()
            rec["updated_at"] = utc_iso()
            snap = copy.deepcopy(rec)
        self._persist_one(decision_id, snap)
        return snap, report

    def generate_calibration_proposals(
        self,
        *,
        method_id: str | None = None,
        owner: str | None = None,
    ) -> dict[str, Any]:
        """护栏 #5：聚类分析历史人工改选归因与事后 Decision Drift，生成待人工审批的校准提案。"""
        rows = self.list_logs(owner=owner, method_id=method_id, limit=500)
        override_counts: Counter[tuple[str, str]] = Counter()
        override_notes: dict[tuple[str, str], list[str]] = {}
        drift_by_method_metric: dict[tuple[str, str], list[float]] = {}
        total_executed = 0
        total_overridden = 0
        total_drifted = 0

        for r in rows:
            mid = str(r.get("method_id") or "unknown")
            ex = r.get("execution")
            if isinstance(ex, dict) and ex.get("state") in (
                "approved_and_executed",
                "auto_executed_l3",
            ) and not ex.get("shadow_mode"):
                total_executed += 1
                if ex.get("override_applied"):
                    total_overridden += 1
                    code = str(ex.get("override_reason_code") or "other")
                    override_counts[(mid, code)] += 1
                    if ex.get("override_note"):
                        override_notes.setdefault((mid, code), []).append(str(ex["override_note"]))

            dr = r.get("drift_report")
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
                            "recommended_action": (
                                "将高频隐性业务规则沉淀为显式 PolicyConfig 参数或新约束条款，并先运行 Policy Replay 验真"
                                if code in ("unmodeled_constraint", "strategic_customer", "risk_preference")
                                else "核查求解器口径公式与上游事实表新鲜度 TTL"
                            ),
                        },
                    )
                )

        for (mid, mk), rels in drift_by_method_metric.items():
            if not rels:
                continue
            mean_rel = sum(rels) / len(rels)
            if abs(mean_rel) >= 0.08:
                direction = "高估" if mean_rel < 0 else "低估"
                # 生成可直接带入 Policy Replay 验算的候选策略/假设补丁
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
                            f"{mean_rel*100:+.1f}%（实际相对预期{direction}），建议校准成本系数或行为弹性假设。"
                        ),
                        suggested_change={
                            "metric": mk,
                            "mean_relative_drift": round(mean_rel, 4),
                            "policy_overrides": replay_policy_patch,
                            "assumptions_override": replay_assumptions_patch,
                            "recommended_action": "调整默认假设参数并在历史封存快照上执行 Policy Replay 后人工发版",
                        },
                    )
                )

        return {
            "total_decisions": len(rows),
            "total_executed": total_executed,
            "total_overridden": total_overridden,
            "override_rate": round(total_overridden / total_executed, 4) if total_executed else 0.0,
            "total_drifted": total_drifted,
            "override_breakdown": {
                f"{mid}:{code}": cnt for (mid, code), cnt in override_counts.items()
            },
            "proposals": [p.model_dump() for p in proposals],
        }


async def run_policy_replay(
    store: DecisionLogStore,
    replay_req: PolicyReplayRequest,
    evaluate_fn: Callable[[DecisionRequest], Awaitable[DecisionOutput]],
    *,
    owner: str | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> PolicyReplayReport:
    """护栏 #4：在历史封存决策快照上确定性重放候选策略或新版本求解器，输出 Shadow Diff 报告。"""
    logs = store.list_logs(
        owner=owner,
        method_id=replay_req.method_id,
        decision_domain=replay_req.decision_domain,
        include_shadow=True,
        limit=replay_req.limit,
    )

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
        orig_req_raw["policy_overrides"] = {
            **(orig_req_raw.get("policy_overrides") or {}),
            **replay_req.policy_overrides,
        }
        orig_req_raw["assumptions_override"] = {
            **(orig_req_raw.get("assumptions_override") or {}),
            **replay_req.assumptions_override,
        }
        if replay_req.hard_constraints_override is not None:
            orig_req_raw["hard_constraints"] = list(replay_req.hard_constraints_override)
        if replay_req.target_method_id:
            orig_req_raw["method_id"] = replay_req.target_method_id
        orig_req_raw["shadow"] = True
        orig_req_raw["reserve_resources"] = False
        # 回放时跳过历史新鲜度时间窗阻断，忠实还原当时封存事实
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

        # 检查是否拦截了历史上事后实际亏损或低于策略底线的决策（读取该条日志真实策略阈值，避免硬编码行业常数）
        actual_outcome = (rec.get("outcome") or {}).get("actual_metrics") or {}
        had_loss: bool | None = None
        if actual_outcome:
            policy_snap = rec.get("policy_snapshot") or {}
            min_margin_floor = policy_snap.get("min_margin")
            profit_val = actual_outcome.get("net_profit_cny")
            margin_val = actual_outcome.get("gross_margin_rate")
            had_loss = bool(
                (isinstance(profit_val, (int, float)) and profit_val < 0)
                or (
                    isinstance(margin_val, (int, float))
                    and isinstance(min_margin_floor, (int, float))
                    and margin_val < float(min_margin_floor)
                )
            )
            if had_loss and orig_status == "RECOMMENDED" and (
                new_status == "REFUSED"
                or (new_rec_id in new_opts and new_opts[new_rec_id].is_baseline)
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

    total = len(cases)
    return PolicyReplayReport(
        source_method_id=replay_req.method_id,
        target_method_id=replay_req.target_method_id or replay_req.method_id,
        policy_overrides=dict(replay_req.policy_overrides),
        cases_evaluated=total,
        cases_changed=changed_count,
        flip_rate=round(changed_count / total, 4) if total else 0.0,
        status_transitions=dict(status_transitions),
        aggregate_metric_deltas=agg_deltas,
        newly_blocked_loss_cases=blocked_losses,
        cases=cases,
    )
