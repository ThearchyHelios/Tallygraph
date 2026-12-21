"""路径 B：瘦身后的受管企业决策 7 阶段引擎（`decision.governed`，纯内核零 `app.*` 依赖）。

严格遵循企业决策智能规范（Stage 1–7 + 6 项 Pre-Flight 检查）：
- 零 `app.*` 导入：所有事实取证、数据库持久化、长任务、审批待办与 SHA-256 封存一律走 `DecisionPorts`；
- 统一模型源：支持内置受管模型、装饰器注册求解器与仓库中已发布的自定义/升级模型；
- 模型声明式蒙特卡洛：仅当模型声明了 `simulation.distributions` 时运行模拟（默认 2,000 次，上限 20,000 次），
  未声明分布的模型不做蒙特卡洛；
- 零空转依赖：默认不加载资源预占、触发器、策略版本表与外部写回，仅在 `AGENTLAB_DECISION_EXPERIMENTAL=1` 时启用。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import time
from typing import Any
import uuid

from agentlab_harness.bus import HarnessBus, harness_bus
from agentlab_harness.decision.approval import (
    DEFAULT_REVIEW_DAYS,
    complete_approval,
    compute_fact_fingerprint,
    harvest_due_outcomes,
    record_outcome,
    submit_for_approval,
)
from agentlab_harness.decision.experimental import is_experimental_enabled
from agentlab_harness.decision.grounding import fact_grounding_resolver, is_groundable_ref
from agentlab_harness.decision.model import DecisionModel
from agentlab_harness.decision.ports import DecisionPorts, get_decision_ports
from agentlab_harness.decision.registry import DecisionMethodRegistry, DecisionMethodSpec, model_to_method_spec
from agentlab_harness.decision.schema import (
    ActionStep,
    AssumptionItem,
    DecisionOption,
    DecisionOutcomeRequest,
    DecisionOutput,
    DecisionRequest,
    DriftReport,
    EvidenceRef,
    MethodUsed,
    MissingInputItem,
    PreFlightCheckItem,
    StageTraceItem,
    parse_utc_iso,
    utc_iso,
)
from agentlab_harness.decision.constraints import evaluate_hard_constraints, score_and_rank_options
from agentlab_harness.decision.semantics import infer_dimension, run_economic_sanity_audit, validate_formula_dimensions
from agentlab_harness.decision.simulation import run_bounded_simulation

DEFAULT_GOVERNED_MC_TRIALS = 2000
MAX_GOVERNED_MC_TRIALS = 20000
MAX_GOVERNED_BG_MC_TRIALS = 200000
_AUTONOMY_RANK: dict[str, int] = {"L1": 1, "L2": 2, "L3": 3, "L4": 4}


def _evaluate_l3_guardrails(
    guardrails: list[str],
    *,
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    rec_opt: DecisionOption | None,
) -> tuple[bool, list[dict[str, Any]]]:
    """校验 L3 护栏：护栏非空且全部满足才允许护栏内自动执行，否则必须降级为 L2 人工审批。"""
    clean_guardrails = [str(g).strip() for g in (guardrails or []) if str(g).strip()]
    if not clean_guardrails:
        return False, [{"expression": "", "passed": False, "detail": "模型未配置 L3 自动执行护栏，禁止免批执行"}]

    ctx: dict[str, Any] = {}
    for k, v in (facts or {}).items():
        if not str(k).startswith("_") and isinstance(v, (int, float, bool, str)):
            ctx[str(k)] = v
    for k, v in (policy or {}).items():
        if isinstance(v, (int, float, bool, str)):
            ctx[f"policy_{k}"] = v
            ctx.setdefault(str(k), v)
    for k, v in (assumptions or {}).items():
        if isinstance(v, (int, float, bool, str)):
            ctx.setdefault(str(k), v)
    if rec_opt is not None:
        for k, v in (rec_opt.action_params or {}).items():
            if not str(k).startswith("_") and isinstance(v, (int, float, bool, str)):
                ctx[str(k)] = v
        for k, v in (rec_opt.projected_metrics or {}).items():
            if isinstance(v, (int, float, bool, str)):
                ctx[str(k)] = v

    results: list[dict[str, Any]] = []
    all_ok = True
    for expr in clean_guardrails:
        passed, violations, slacks = evaluate_hard_constraints([expr], ctx)
        if not passed:
            all_ok = False
        slack_val = slacks.get(expr)
        results.append(
            {
                "expression": expr,
                "passed": bool(passed),
                "slack": round(float(slack_val), 6) if slack_val is not None else None,
                "detail": "满足护栏" if passed else (violations[0] if violations else f"未满足护栏 `{expr}`"),
            }
        )
    return all_ok, results


def _validate_input_fact_bounds(
    spec: DecisionMethodSpec,
    facts: dict[str, Any],
) -> list[MissingInputItem]:
    """Layer 2 求解前输入数值边界门禁：拦截越界或疑似单位错配（如把人数填入百分比字段）的输入。"""
    issues: list[MissingInputItem] = []
    if spec.source_model is not None:
        defs = [
            {
                "key": f.key,
                "label": f.label or f.key,
                "unit": f.unit,
                "value_type": f.value_type,
                "is_percent": bool(f.is_percent or f.value_type == "percent" or (f.unit or "").strip() == "%"),
                "min": f.min,
                "max": f.max,
            }
            for f in spec.source_model.facts
        ]
    else:
        defs = [
            {
                "key": str(f.get("key") or ""),
                "label": str(f.get("label") or f.get("key") or ""),
                "unit": str(f.get("unit") or ""),
                "value_type": str(f.get("type") or "number"),
                "is_percent": bool(f.get("is_percent") or f.get("type") == "percent" or str(f.get("unit") or "").strip() == "%"),
                "min": f.get("min"),
                "max": f.get("max"),
            }
            for f in (spec.fact_schema or [])
            if isinstance(f, dict) and f.get("key")
        ]

    for fd in defs:
        key = fd["key"]
        if key not in facts or facts[key] is None:
            continue
        if fd["value_type"] in ("table", "string"):
            continue
        raw = facts[key]
        if isinstance(raw, bool):
            issues.append(
                MissingInputItem(
                    field=key,
                    reason=f"输入「{fd['label']}」({key}) 应为数值，当前为布尔值 `{raw}`",
                    acquisition_hint=f"请填入合法数值（单位：{fd['unit'] or '无'}）",
                    required=True,
                )
            )
            continue
        try:
            v = float(raw)
        except (TypeError, ValueError):
            issues.append(
                MissingInputItem(
                    field=key,
                    reason=f"输入「{fd['label']}」({key}) 无法解析为数值（当前：`{raw}`）",
                    acquisition_hint=f"请填入合法数值（单位：{fd['unit'] or '无'}）",
                    required=True,
                )
            )
            continue
        if not math.isfinite(v):
            issues.append(
                MissingInputItem(
                    field=key,
                    reason=f"输入「{fd['label']}」({key}) 为非法非有限数值",
                    acquisition_hint=f"请填入有限实数（单位：{fd['unit'] or '无'}）",
                    required=True,
                )
            )
            continue

        is_pct = bool(fd["is_percent"])
        lo = fd["min"] if fd["min"] is not None else (-1.0 if is_pct else None)
        hi = fd["max"] if fd["max"] is not None else (5.0 if is_pct else None)
        if (lo is not None and v < float(lo)) or (hi is not None and v > float(hi)):
            if is_pct:
                lo_s = f"{float(lo) * 100:g}%" if lo is not None else "-∞"
                hi_s = f"{float(hi) * 100:g}%" if hi is not None else "+∞"
                reason = (
                    f"输入「{fd['label']}」({key}) 数值越界：当前为 {v * 100:,.2f}%（原始值 {v:g}），"
                    f"应在 {lo_s} 至 {hi_s} 之间（对应小数 {lo:g} 至 {hi:g}），疑似单位错配"
                )
                hint = "请核对百分比单位（界面直接输入百分数如 15 代表 15%，API 传入小数 0.15）"
            else:
                lo_s = f"{float(lo):g}" if lo is not None else "-∞"
                hi_s = f"{float(hi):g}" if hi is not None else "+∞"
                unit_s = f" {fd['unit']}" if fd["unit"] else ""
                reason = (
                    f"输入「{fd['label']}」({key}) 数值越界：当前为 {v:g}{unit_s}，"
                    f"允许范围为 [{lo_s}, {hi_s}]"
                )
                hint = f"请核对「{fd['label']}」的口径与单位（{fd['unit'] or '数值'}）后重新输入"
            issues.append(
                MissingInputItem(
                    field=key,
                    reason=reason,
                    acquisition_hint=hint,
                    required=True,
                )
            )
    return issues


def run_preflight_checks(output: DecisionOutput) -> list[PreFlightCheckItem]:
    """企业决策智能规范 §8 最小自检清单（6 项硬检查）。"""
    checks: list[PreFlightCheckItem] = []

    rec_opt = next((o for o in output.options if o.option_id == output.recommended_option_id), None)
    if output.status == "RECOMMENDED":
        p1 = rec_opt is not None and rec_opt.feasible and len(rec_opt.constraint_violations) == 0
        m1 = f"推荐方案 {output.recommended_option_id} 已通过全部硬约束验证" if p1 else "推荐方案未通过硬约束校验"
    else:
        p1 = output.recommended_option_id is None
        m1 = f"状态为 {output.status}，未输出违背硬约束的推荐方案"
    checks.append(PreFlightCheckItem(item=1, code="hard_constraints_verified", passed=p1, message=m1))

    eng = output.method_used.execution_engine if output.method_used else ""
    if output.status == "RECOMMENDED":
        p2 = bool(eng) and eng != "llm_freeform"
        m2 = f"所有量化指标均由确定性引擎 `{eng}` 核算" if p2 else "缺少确定性计算引擎标识"
    else:
        p2 = True
        m2 = "当前未输出数值推荐，无模型心算数字"
    checks.append(PreFlightCheckItem(item=2, code="deterministic_compute_only", passed=p2, message=m2))

    if output.status == "RECOMMENDED":
        has_baseline = any(o.is_baseline for o in output.options)
        p3 = len(output.options) >= 2 and has_baseline
        m3 = f"共输出 {len(output.options)} 个对比方案（含基线方案 {output.baseline_option_id}）" if p3 else "缺少替代对比方案或基线方案"
    else:
        p3 = True
        m3 = f"{output.status} 门禁拦截态无需强造对比方案"
    checks.append(PreFlightCheckItem(item=3, code="baseline_and_tradeoffs", passed=p3, message=m3))

    missing_example_declared = [
        ek
        for ek in (output.example_fact_keys or [])
        if not any(a.key in (ek, f"fact:{ek}") for a in output.assumptions)
    ]
    user_entered_count = sum(
        1 for src in (output.fact_sources or {}).values() if src == "user_entered"
    )
    example_count = len(output.example_fact_keys or [])
    if output.status == "RECOMMENDED":
        has_any_provenance = (
            output.measured_fact_count > 0
            or user_entered_count > 0
            or example_count > 0
            or len(output.assumptions) > 0
            or len(output.evidence_refs) > 0
        )
        p4 = bool(output.as_of_timestamp) and has_any_provenance and len(missing_example_declared) == 0
    else:
        p4 = bool(output.as_of_timestamp)
    m4 = (
        f"数据截点 {output.as_of_timestamp}；实测 {output.measured_fact_count} 项、"
        f"假设与人工填报 {output.assumption_fact_count} 项（已登记前置假设 {len(output.assumptions)} 条）"
    )
    if missing_example_declared:
        m4 += f"；存在未登记至假设清单的示例输入：{', '.join(missing_example_declared[:5])}"
    if output.causal_advisories:
        m4 += f"（提醒：{'；'.join(output.causal_advisories)}）"
    checks.append(PreFlightCheckItem(item=4, code="assumptions_and_cutoff_explicit", passed=p4, message=m4))

    if output.status == "NEEDS_INPUT":
        p5 = len(output.missing_inputs) > 0
        m5 = f"如实触发 NEEDS_INPUT，列出 {len(output.missing_inputs)} 项缺失数据及获取方式"
    elif output.status == "REFUSED":
        p5 = bool(output.refusal_reason)
        m5 = f"如实触发 REFUSED：{output.refusal_reason}"
    else:
        econ_audit = output.economic_audit or {}
        if econ_audit.get("magnitude_anomaly"):
            p5 = False
            m5 = "经济学量级审计检测到疑似输入单位错配或极端放大，禁止放行推荐结论"
        elif (
            econ_audit
            and econ_audit.get("passed") is False
            and not econ_audit.get("allow_negative_roi_subsidy")
            and output.recommended_option_id in (econ_audit.get("dominated_option_ids") or [])
        ):
            p5 = False
            m5 = "推荐方案未通过经济学支配性与隐含成本审计"
        elif output.data_basis == "example" or example_count > 0:
            p5 = False
            m5 = (
                f"推荐结论依赖未确认的模型示例值（{'、'.join((output.example_fact_keys or [])[:6])}），"
                "不能作为正式审批依据，请绑定实测数据或手工核对后重算"
            )
        elif len(output.evidence_refs) == 0:
            p5 = False
            m5 = "缺少输入事实来源证据，无法核验数据齐备性"
        else:
            p5 = True
            m5 = f"必填输入来源与量级审计已全部核验（实测 {output.measured_fact_count} 项、人工/模型假设 {output.assumption_fact_count} 项），在已验证模型边界内"
    checks.append(PreFlightCheckItem(item=5, code="honest_refusal_or_needs_input", passed=p5, message=m5))

    if output.autonomy_level in ("L3", "L4") and output.status == "RECOMMENDED":
        has_guardrails = bool(output.l3_guardrail_results) and all(
            bool(g.get("passed")) for g in output.l3_guardrail_results
        )
        p6 = has_guardrails and (not output.hitl_required or bool(output.required_approver_role))
        if has_guardrails:
            m6 = f"自动化等级 {output.autonomy_level}，{len(output.l3_guardrail_results)} 条护栏全部满足，可护栏内免批执行"
        else:
            m6 = f"自动化等级 {output.autonomy_level} 缺少已通过的 L3 护栏判定结果，禁止免批执行"
    else:
        p6 = output.autonomy_level in ("L1", "L2", "L3", "L4") and (not output.hitl_required or bool(output.required_approver_role))
        m6 = f"自动化等级 {output.autonomy_level}，人工审批={'必须' if output.hitl_required else '护栏内免批'}（{output.required_approver_role or '未指定'}）"
    checks.append(PreFlightCheckItem(item=6, code="autonomy_and_approver_bound", passed=p6, message=m6))

    return checks


def render_decision_markdown(output: DecisionOutput) -> str:
    """将受管决策单渲染为可归档审计的中文 Markdown 简报。"""
    lines: list[str] = [
        f"# 企业决策简报 · {output.decision_domain or '受管决策'}",
        "",
        f"- **决策编号**：`{output.decision_id}`（请求 `{output.request_id}`）",
        f"- **最终状态**：`{output.status}` ｜ **自动化等级**：`{output.autonomy_level}`",
        f"- **数据截点**：`{output.as_of_timestamp}` ｜ **有效期至**：`{output.valid_until}`",
        f"- **使用模型**：`{output.method_used.method_id if output.method_used else '未匹配'}`",
        f"- **审批要求**：{'需人工审批' if output.hitl_required else '护栏内放行'}（{output.required_approver_role or '未指定'}）",
    ]
    if output.recommended_option_id:
        lines.append(f"- **推荐方案**：**`{output.recommended_option_id}`**（基线：`{output.baseline_option_id or '无'}`）")
    if output.refusal_reason:
        lines.append(f"\n> **拒答依据**：{output.refusal_reason}")
    if output.missing_inputs:
        lines.append("\n## 缺失输入清单")
        for m in output.missing_inputs:
            lines.append(f"- `{m.field}`：{m.reason}（获取方式：{m.acquisition_hint or '补充业务数据'}）")
    if output.options:
        lines.append("\n## 候选方案量化对比")
        for o in output.options:
            tag = " [推荐]" if o.option_id == output.recommended_option_id else (" [基线]" if o.is_baseline else "")
            feas = "可行" if o.feasible else "违反硬约束"
            metrics_str = "，".join(f"{k}={v}" for k, v in o.projected_metrics.items())
            lines.append(f"- **{o.option_id}**{tag}（{feas}）：{o.summary}")
            lines.append(f"  - 量化指标：{metrics_str}")
            if o.constraint_violations:
                lines.append(f"  - 违约说明：{'；'.join(o.constraint_violations)}")
            if o.trade_offs:
                lines.append(f"  - 权衡代价：{'；'.join(o.trade_offs)}")
    if output.evidence_refs:
        lines.append("\n## 证据溯源链")
        for ev in output.evidence_refs:
            lines.append(f"- {ev.claim}（来源 `{ev.source}`，截点 `{ev.snapshot_time}`）")
    return "\n".join(lines) + "\n"


def _effective_sim_config(
    spec: DecisionMethodSpec,
    req_sim_config: dict[str, Any] | None,
    *,
    max_trials: int = MAX_GOVERNED_MC_TRIALS,
) -> dict[str, Any]:
    """模拟次数和分布由受管模型声明（默认 2,000 次；同步上限 20,000 次，后台作业上限 200,000 次）；无分布不做蒙特卡洛。"""
    cfg = dict(req_sim_config or {})
    has_dists = bool(spec.has_simulation or spec.stress_distributions or cfg.get("stress_distributions"))
    enabled = cfg.get("enable_monte_carlo", cfg.get("run_monte_carlo", True))
    if not has_dists or not enabled:
        cfg["enable_monte_carlo"] = False
        cfg["run_monte_carlo"] = False
        cfg["mc_trials"] = 0
        cfg["monte_carlo_trials"] = 0
        return cfg

    raw_trials = cfg.get("mc_trials") if cfg.get("mc_trials") is not None else cfg.get("monte_carlo_trials")
    if raw_trials is None:
        trials = spec.simulation_trials if spec.simulation_trials > 0 else DEFAULT_GOVERNED_MC_TRIALS
    else:
        trials = int(raw_trials)
    clamped = max(100, min(max_trials, trials))
    cfg["enable_monte_carlo"] = True
    cfg["run_monte_carlo"] = True
    cfg["mc_trials"] = clamped
    cfg["monte_carlo_trials"] = clamped
    return cfg


class GovernedDecisionEngine:
    """路径 B 受管企业决策 7 阶段引擎（零 `app.*` 依赖）。"""

    def __init__(
        self,
        *,
        storage_dir: Path | None = None,
        bus: HarnessBus | None = None,
        registry: DecisionMethodRegistry | None = None,
        ports: DecisionPorts | None = None,
        experimental: bool | None = None,
    ) -> None:
        self.bus = bus or harness_bus
        self.registry = registry or DecisionMethodRegistry(register_builtins=True)
        self._explicit_ports = ports
        self._storage_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._experimental_override = experimental
        self._local_repo = None
        self._exp_contention = None
        self._exp_triggers = None
        self._exp_policies = None
        self._exec_locks: dict[str, asyncio.Lock] = {}

    @property
    def experimental_enabled(self) -> bool:
        if self._experimental_override is not None:
            return self._experimental_override
        return is_experimental_enabled()

    def _ports(self) -> DecisionPorts:
        if self._explicit_ports is not None:
            return self._explicit_ports
        ports = get_decision_ports()
        if self._storage_dir is not None:
            from agentlab_harness.decision.repository_file import FileDecisionRepository

            if self._local_repo is None:
                self._local_repo = FileDecisionRepository(storage_dir=self._storage_dir)
            return DecisionPorts(
                fact_source=ports.fact_source,
                catalog=ports.catalog,
                llm=ports.llm,
                repository=self._local_repo,
                jobs=ports.jobs,
                approval=ports.approval,
                net_resolver=ports.net_resolver,
                principal_provider=ports.principal_provider,
                extra=ports.extra,
            )
        return ports

    @property
    def contention(self) -> Any:
        if self._exp_contention is None:
            from agentlab_harness.decision.experimental.contention import ResourceContentionLedger

            self._exp_contention = ResourceContentionLedger(storage_dir=self._storage_dir)
        return self._exp_contention

    @property
    def triggers(self) -> Any:
        if self._exp_triggers is None:
            from agentlab_harness.decision.experimental.triggers import DecisionTriggerRegistry

            self._exp_triggers = DecisionTriggerRegistry(storage_dir=self._storage_dir)
        return self._exp_triggers

    @property
    def policies(self) -> Any:
        if self._exp_policies is None:
            from agentlab_harness.decision.experimental.policies import PolicyRegistry

            self._exp_policies = PolicyRegistry(storage_dir=self._storage_dir)
        return self._exp_policies

    def _emit(
        self,
        event_type: str,
        *,
        decision_id: str,
        session_id: str | None = None,
        run_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        self.bus.publish(
            event_type,
            session_id=session_id or f"decision:{decision_id}",
            run_id=run_id,
            data={"decision_id": decision_id, **(data or {})},
        )

    async def _resolve_spec(
        self,
        *,
        method_id: str | None,
        decision_domain: str,
        ports: DecisionPorts,
    ) -> DecisionMethodSpec | None:
        lookup_id = str(method_id or "").strip()
        if lookup_id:
            # 优先精确匹配持久化仓库中的自定义/升级模型（含具体版本），避免被同 decision_domain 的内置模型劫持
            mid = lookup_id.split("@", 1)[0]
            ver = lookup_id.split("@", 1)[1] if "@" in lookup_id else None
            raw_m = await ports.repository.get_model(mid, version=ver)
            if raw_m is not None:
                model = DecisionModel.model_validate(raw_m)
                return model_to_method_spec(model)
            reg_spec = self.registry.get(lookup_id)
            if reg_spec is not None:
                return reg_spec
        spec = self.registry.resolve(method_id=None, decision_domain=decision_domain)
        if spec is not None and not lookup_id:
            return spec
        if decision_domain and not lookup_id:
            stored = await ports.repository.list_models(status="published")
            for raw_m in stored:
                if raw_m.get("decision_domain") == decision_domain:
                    return model_to_method_spec(DecisionModel.model_validate(raw_m))
        return None

    async def _persist_record(
        self,
        *,
        ports: DecisionPorts,
        request: DecisionRequest,
        output: DecisionOutput,
        facts_snapshot: dict[str, Any],
        policy_snapshot: dict[str, Any],
        assumptions_snapshot: dict[str, Any],
        owner: str | None,
        spec: DecisionMethodSpec | None = None,
    ) -> None:
        method_id = output.method_used.method_id if output.method_used else (request.method_id or "")
        review_days = int(getattr(spec, "default_review_days", DEFAULT_REVIEW_DAYS) or DEFAULT_REVIEW_DAYS)
        merged_outcome_bindings: dict[str, str] = {}
        if spec is not None and getattr(spec, "outcome_metric_bindings", None):
            merged_outcome_bindings.update(dict(spec.outcome_metric_bindings))
        if request.outcome_metric_bindings:
            merged_outcome_bindings.update(dict(request.outcome_metric_bindings))
        record = {
            "decision_id": output.decision_id,
            "request_id": output.request_id,
            "model_id": method_id.split("@", 1)[0],
            "model_version": output.method_used.version if output.method_used else "1.0.0",
            "method_id": method_id,
            "decision_domain": output.decision_domain,
            "trigger_event": request.trigger_event,
            "status": output.status,
            "autonomy_level": output.autonomy_level,
            "recommended_option_id": output.recommended_option_id,
            "chosen_option_id": None,
            "approval_task_id": None,
            "approval_status": "not_submitted",
            "default_review_days": review_days,
            "outcome_metric_bindings": merged_outcome_bindings,
            "owner_key": owner,
            "owner": owner,
            "run_id": output.run_id,
            "manifest_hash": output.manifest_hash,
            "shadow_mode": output.shadow_mode,
            "request": request.model_dump(mode="json"),
            "output": output.model_dump(mode="json"),
            "facts_snapshot": dict(facts_snapshot),
            "policy_snapshot": dict(policy_snapshot),
            "assumptions_snapshot": dict(assumptions_snapshot),
            "created_at": output.created_at,
            "updated_at": output.created_at,
        }
        await ports.repository.save_record(record)

    async def evaluate(
        self,
        raw_request: DecisionRequest | dict[str, Any],
        *,
        persist: bool = True,
        seal: bool = True,
        owner: str | None = None,
        ignore_active_policy: bool = False,
        max_mc_trials: int = MAX_GOVERNED_MC_TRIALS,
        on_sim_progress: Any = None,
    ) -> DecisionOutput:
        """执行受管决策 Stage 1–5 评估、6 项 Pre-Flight 检查、SHA-256 封存与持久化。"""
        ports = self._ports()
        req = raw_request if isinstance(raw_request, DecisionRequest) else DecisionRequest.model_validate(raw_request)
        decision_id = f"dec_{uuid.uuid4().hex[:14]}"
        as_of_dt = parse_utc_iso(req.as_of_timestamp) or datetime.now(timezone.utc)
        as_of_iso = utc_iso(as_of_dt)
        stage_trace: list[StageTraceItem] = []

        # -- Stage 1: Trigger & Framing (Gate 1) -----------------------------
        t0 = time.monotonic()
        self._emit("decision.stage.entered", decision_id=decision_id, session_id=req.session_id, data={"stage": 1, "name": "trigger_and_framing"})
        if not req.decision_domain and not req.method_id and not req.trigger_event:
            stage_trace.append(StageTraceItem(stage=1, name="Trigger & Framing", gate="Gate 1", status="blocked", detail="未指定决策模型或决策域", elapsed_ms=int((time.monotonic() - t0) * 1000)))
            out = DecisionOutput(
                decision_id=decision_id,
                request_id=req.request_id,
                decision_domain=req.decision_domain,
                session_id=req.session_id,
                status="NEEDS_INPUT",
                autonomy_level=req.autonomy_level or "L2",
                missing_inputs=[
                    MissingInputItem(
                        field="decision_domain",
                        reason="未明确决策模型或问题域（Gate 1 拦截）",
                        acquisition_hint="请指定已发布的 model_id（如 universal-resource-allocation）或 decision_domain",
                    )
                ],
                hitl_required=True,
                required_approver_role="业务发起人补充界定",
                as_of_timestamp=as_of_iso,
                valid_until=utc_iso(as_of_dt + timedelta(seconds=req.ttl_seconds or 3600)),
                fact_fingerprint=compute_fact_fingerprint(req.facts),
                shadow_mode=req.shadow,
                stage_trace=stage_trace,
            )
            out.preflight_checks = run_preflight_checks(out)
            if persist:
                await self._persist_record(ports=ports, request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override, owner=owner)
            return out

        stage_trace.append(StageTraceItem(stage=1, name="Trigger & Framing", gate="Gate 1", status="passed", detail=f"模型/域={req.method_id or req.decision_domain}", elapsed_ms=int((time.monotonic() - t0) * 1000)))

        # -- 预检索受管模型以便获取事实绑定、TTL 与默认口径 -----------------
        spec = await self._resolve_spec(method_id=req.method_id, decision_domain=req.decision_domain, ports=ports)
        eff_domain = req.decision_domain or (spec.decision_domain if spec else "")
        requested_autonomy = req.autonomy_level
        model_max_autonomy: Any = (spec.max_autonomy or spec.default_autonomy) if spec else "L2"
        eff_autonomy = requested_autonomy or (spec.default_autonomy if spec else "L2")
        autonomy_downgrade_reasons: list[str] = []
        if _AUTONOMY_RANK.get(str(eff_autonomy), 2) > _AUTONOMY_RANK.get(str(model_max_autonomy), 2):
            autonomy_downgrade_reasons.append(
                f"请求 {eff_autonomy}，模型上限 {model_max_autonomy}，已按 {model_max_autonomy} 处理"
            )
            eff_autonomy = model_max_autonomy
        eff_ttl = int(req.ttl_seconds or (spec.ttl_seconds if spec else 14400))
        valid_until_iso = utc_iso(as_of_dt + timedelta(seconds=eff_ttl))

        # 合并模型声明的事实绑定（仅在请求未显式提供同名事实且未覆盖绑定时生效）
        merged_bindings = dict(req.fact_bindings or {})
        merged_refs = list(req.context_refs or [])
        if spec is not None and spec.source_model is not None:
            for fdef in spec.source_model.facts:
                if fdef.binding and fdef.key not in (req.facts or {}) and fdef.key not in merged_bindings:
                    merged_bindings[fdef.key] = fdef.binding
            for b_ref in (*spec.source_model.bound_metrics, *spec.source_model.bound_entities):
                if b_ref and b_ref not in merged_refs:
                    merged_refs.append(b_ref)

        fact_fp = compute_fact_fingerprint(req.facts)

        # -- Stage 2: Context & Evidence Grounding (Gate 2) ------------------
        t2 = time.monotonic()
        self._emit("decision.stage.entered", decision_id=decision_id, session_id=req.session_id, data={"stage": 2, "name": "context_grounding"})
        grounded_evidence_refs: list[EvidenceRef] = []
        ontology_hard_constraints: list[str] = []
        ontology_action_bindings: list[dict[str, Any]] = []
        ontology_approver_roles: list[str] = []
        ontology_freshness_ttl: int | None = None
        catalog_blocking_errors: list[MissingInputItem] = []

        grounded_fact_keys: set[str] = set()
        if merged_bindings or any(is_groundable_ref(r) for r in merged_refs):
            grounded = await fact_grounding_resolver.ground(
                context_refs=merged_refs,
                fact_bindings=merged_bindings,
                as_of_iso=as_of_iso,
            )
            if grounded.facts:
                explicit_user_keys = set((req.facts or {}).keys())
                grounded_fact_keys = {k for k in grounded.facts.keys() if k not in explicit_user_keys}
                merged_facts = dict(grounded.facts)
                merged_facts.update(req.facts or {})
                merged_ts = dict(grounded.fact_timestamps)
                merged_ts.update(req.fact_timestamps or {})
                req = req.model_copy(update={"facts": merged_facts, "fact_timestamps": merged_ts})
                fact_fp = compute_fact_fingerprint(req.facts)
            grounded_evidence_refs = list(grounded.evidence_refs)
            ontology_hard_constraints = list(grounded.ontology_hard_constraints)
            ontology_action_bindings = list(grounded.ontology_action_bindings)
            ontology_freshness_ttl = grounded.ontology_freshness_ttl
            for ur in grounded.unresolved_refs:
                if "数据目录防错拦截" in str(ur.get("reason") or ""):
                    catalog_blocking_errors.append(
                        MissingInputItem(
                            field=str(ur.get("ref") or "sql_fact"),
                            reason=str(ur.get("reason")),
                            acquisition_hint="请根据数据目录修正 SQL 或改用受管语义指标",
                        )
                    )

        freshness_ttl = spec.freshness_ttl_seconds if spec else 900
        if ontology_freshness_ttl is not None:
            freshness_ttl = min(freshness_ttl, ontology_freshness_ttl)
        stale_inputs: list[MissingInputItem] = []
        for src_key, ts_str in (req.fact_timestamps or {}).items():
            src_dt = parse_utc_iso(ts_str)
            if src_dt is None:
                stale_inputs.append(
                    MissingInputItem(
                        field=src_key,
                        reason=f"数据源 `{src_key}` 时间戳格式非法（`{ts_str}`）",
                        acquisition_hint="请传入合法的 ISO-8601 UTC 快照时间",
                    )
                )
            elif (as_of_dt - src_dt).total_seconds() > freshness_ttl:
                age_s = int((as_of_dt - src_dt).total_seconds())
                stale_inputs.append(
                    MissingInputItem(
                        field=src_key,
                        reason=f"输入快照 `{src_key}` 已过期（距截点 {age_s}s，超过新鲜度上限 {freshness_ttl}s）",
                        acquisition_hint=f"请重新刷新 `{src_key}` 最新事实快照后重试",
                    )
                )
        stale_inputs.extend(catalog_blocking_errors)

        if stale_inputs:
            stage_trace.append(StageTraceItem(stage=2, name="Context & Grounding", gate="Gate 2", status="blocked", detail=f"{len(stale_inputs)} 项快照过期或口径拦截", elapsed_ms=int((time.monotonic() - t2) * 1000)))
            out = DecisionOutput(
                decision_id=decision_id,
                request_id=req.request_id,
                decision_domain=eff_domain,
                session_id=req.session_id,
                status="NEEDS_INPUT",
                autonomy_level=eff_autonomy,
                method_used=MethodUsed(method_id=spec.method_id, version=spec.version, execution_engine=spec.execution_engine, policy_version=spec.policy_version) if spec else None,
                missing_inputs=stale_inputs,
                hitl_required=eff_autonomy in ("L1", "L2"),
                required_approver_role=spec.required_approver_role if spec else "业务数据负责人",
                rollback_or_followup="刷新过时事实快照后重新评估",
                as_of_timestamp=as_of_iso,
                valid_until=valid_until_iso,
                fact_fingerprint=fact_fp,
                shadow_mode=req.shadow,
                stage_trace=stage_trace,
                ui_schema=dict(spec.ui_schema) if spec else {},
            )
            out.preflight_checks = run_preflight_checks(out)
            if seal and persist:
                rid, mh, _ = await ports.approval.seal_decision(
                    request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override, markdown=render_decision_markdown(out)
                )
                out.run_id, out.manifest_hash = rid, mh
            if persist:
                await self._persist_record(ports=ports, request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override, owner=owner)
            self._emit("decision.evaluated", decision_id=decision_id, session_id=req.session_id, run_id=out.run_id, data={"status": out.status})
            return out

        stage_trace.append(StageTraceItem(stage=2, name="Context & Grounding", gate="Gate 2", status="passed", detail=f"事实指纹 {fact_fp[:18]}…", elapsed_ms=int((time.monotonic() - t2) * 1000)))

        # -- Stage 3: Model Selection & Eligibility Check (Gate 3) -----------
        t3 = time.monotonic()
        self._emit("decision.stage.entered", decision_id=decision_id, session_id=req.session_id, data={"stage": 3, "name": "method_eligibility"})
        if spec is None or spec.solve_fn is None:
            stage_trace.append(StageTraceItem(stage=3, name="Method & Eligibility", gate="Gate 3", status="blocked", detail="未命中已验证受管决策模型", elapsed_ms=int((time.monotonic() - t3) * 1000)))
            out = DecisionOutput(
                decision_id=decision_id,
                request_id=req.request_id,
                decision_domain=eff_domain,
                session_id=req.session_id,
                status="REFUSED",
                autonomy_level=eff_autonomy,
                refusal_reason=f"超出已验证模型边界：未找到匹配域 `{eff_domain}` 或模型 `{req.method_id}` 的确定性决策模型，拒绝由大模型自由编造建议。",
                hitl_required=True,
                required_approver_role="领域专家 / 决策架构师",
                rollback_or_followup="请先在模型库发布受管模型，或转入路径 A 假设推演工作表探索。",
                as_of_timestamp=as_of_iso,
                valid_until=valid_until_iso,
                fact_fingerprint=fact_fp,
                shadow_mode=req.shadow,
                stage_trace=stage_trace,
            )
            out.preflight_checks = run_preflight_checks(out)
            if seal and persist:
                rid, mh, _ = await ports.approval.seal_decision(
                    request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override, markdown=render_decision_markdown(out)
                )
                out.run_id, out.manifest_hash = rid, mh
            if persist:
                await self._persist_record(ports=ports, request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override, owner=owner)
            self._emit("decision.evaluated", decision_id=decision_id, session_id=req.session_id, run_id=out.run_id, data={"status": out.status})
            return out

        active_pol = None
        if self.experimental_enabled and not ignore_active_policy:
            active_pol = self.policies.get_active_policy(spec.method_id)
        eff_policy_version = active_pol.policy_version if active_pol else spec.policy_version
        merged_policy = {
            **spec.default_policy,
            **(active_pol.policy_overrides if active_pol else {}),
            **(req.policy_overrides or {}),
        }
        merged_assumptions = {
            **spec.default_assumptions,
            **(active_pol.assumptions_override if active_pol else {}),
            **(req.assumptions_override or {}),
        }
        facts_with_meta = {**req.facts, "_as_of_timestamp": as_of_iso}
        elig = self.registry.run_eligibility(spec, facts_with_meta, merged_policy)
        bounds_issues = _validate_input_fact_bounds(spec, req.facts)

        if not elig.eligible or bounds_issues:
            if not elig.eligible and elig.status == "REFUSED":
                st = "REFUSED"
                merged_missing = list(elig.missing_inputs)
            else:
                st = "NEEDS_INPUT"
                merged_missing = list(elig.missing_inputs)
                seen_fields = {m.field for m in merged_missing}
                for bi in bounds_issues:
                    if bi.field not in seen_fields:
                        merged_missing.append(bi)
                        seen_fields.add(bi.field)
            stage_trace.append(
                StageTraceItem(
                    stage=3,
                    name="Method & Eligibility",
                    gate="Gate 3",
                    status="blocked",
                    detail=f"{st}: {elig.refusal_reason or (bounds_issues[0].reason if bounds_issues else len(merged_missing))}",
                    elapsed_ms=int((time.monotonic() - t3) * 1000),
                )
            )
            out = DecisionOutput(
                decision_id=decision_id,
                request_id=req.request_id,
                decision_domain=eff_domain,
                session_id=req.session_id,
                status=st,  # type: ignore[arg-type]
                autonomy_level=eff_autonomy,
                method_used=MethodUsed(method_id=spec.method_id, version=spec.version, execution_engine=spec.execution_engine, policy_version=eff_policy_version),
                missing_inputs=merged_missing,
                refusal_reason=elig.refusal_reason if st == "REFUSED" else None,
                hitl_required=eff_autonomy in ("L1", "L2"),
                required_approver_role=spec.required_approver_role,
                rollback_or_followup=(
                    "请核对越界或疑似单位错配的输入参数后重新评估"
                    if bounds_issues
                    else "补齐缺失业务事实后重新评估"
                ),
                as_of_timestamp=as_of_iso,
                valid_until=valid_until_iso,
                fact_fingerprint=fact_fp,
                shadow_mode=req.shadow,
                stage_trace=stage_trace,
                ui_schema=dict(spec.ui_schema),
            )
            out.preflight_checks = run_preflight_checks(out)
            if seal and persist:
                rid, mh, _ = await ports.approval.seal_decision(
                    request=req, output=out, facts_snapshot=req.facts, policy_snapshot=merged_policy, assumptions_snapshot=merged_assumptions, markdown=render_decision_markdown(out)
                )
                out.run_id, out.manifest_hash = rid, mh
            if persist:
                await self._persist_record(ports=ports, request=req, output=out, facts_snapshot=req.facts, policy_snapshot=merged_policy, assumptions_snapshot=merged_assumptions, owner=owner)
            self._emit("decision.evaluated", decision_id=decision_id, session_id=req.session_id, run_id=out.run_id, data={"status": out.status, "method_id": spec.method_id})
            return out

        stage3_detail = f"命中 {spec.method_id}"
        if autonomy_downgrade_reasons:
            stage3_detail += f"；{'；'.join(autonomy_downgrade_reasons)}"
        stage_trace.append(StageTraceItem(stage=3, name="Method & Eligibility", gate="Gate 3", status="passed", detail=stage3_detail, elapsed_ms=int((time.monotonic() - t3) * 1000)))

        # -- Stage 4: Deterministic Solve, Model-Declared Simulation & Trade-Offs
        t4 = time.monotonic()
        self._emit("decision.stage.entered", decision_id=decision_id, session_id=req.session_id, data={"stage": 4, "name": "simulation_and_tradeoffs", "method_id": spec.method_id})
        eff_objectives = list(req.objectives) if req.objectives else list(spec.default_objectives)
        eff_constraints = list(req.hard_constraints) if req.hard_constraints else list(spec.default_hard_constraints)
        for oc in ontology_hard_constraints:
            if oc not in eff_constraints:
                eff_constraints.append(oc)
        if not req.hard_constraints:
            if "min_margin" in merged_policy:
                eff_constraints = [
                    f"gross_margin_rate >= {float(merged_policy['min_margin'])}" if c.strip().startswith("gross_margin_rate >=") else c
                    for c in eff_constraints
                ]
            if "min_recovery_rate" in merged_policy:
                eff_constraints = [
                    f"recovery_rate >= {float(merged_policy['min_recovery_rate'])}" if c.strip().startswith("recovery_rate >=") else c
                    for c in eff_constraints
                ]

        # 编译期量纲校验（针对公式型模型）
        dim_issues: list[dict[str, Any]] = []
        raw_formulas = req.facts.get("metric_formulas") or (spec.source_model.formulas if spec.source_model else None)
        if isinstance(raw_formulas, dict) and raw_formulas:
            var_dims: dict[str, Any] = {}
            for fk, fv in req.facts.items():
                if not str(fk).startswith("_") and isinstance(fv, (int, float)) and not isinstance(fv, bool):
                    var_dims[str(fk)] = infer_dimension(key=str(fk))
            if spec.source_model is not None:
                for fdef in spec.source_model.facts:
                    var_dims[fdef.key] = fdef.resolved_dimension()
                for opt_def in spec.source_model.options:
                    for lk in opt_def.levers:
                        lm = opt_def.lever_meta.get(lk) or {}
                        var_dims.setdefault(lk, infer_dimension(unit=lm.get("unit"), key=lk, label=lm.get("label")))
            dim_res = validate_formula_dimensions(raw_formulas, var_dims, eff_constraints)
            dim_issues = list(dim_res.get("issues") or [])
            if not dim_res.get("ok"):
                err_txt = "；".join(i["message"] for i in dim_issues if i.get("severity") == "error")
                stage_trace.append(StageTraceItem(stage=4, name="Simulation & Trade-Offs", gate="Gate 4", status="blocked", detail=f"量纲校验未通过：{err_txt}", elapsed_ms=int((time.monotonic() - t4) * 1000)))
                out = DecisionOutput(
                    decision_id=decision_id,
                    request_id=req.request_id,
                    decision_domain=eff_domain,
                    session_id=req.session_id,
                    status="REFUSED",
                    autonomy_level=eff_autonomy,
                    method_used=MethodUsed(method_id=spec.method_id, version=spec.version, execution_engine=spec.execution_engine, policy_version=eff_policy_version),
                    refusal_reason=f"量纲类型校验未通过（禁止跨量纲混算）：{err_txt}",
                    dimensional_checks=dim_issues,
                    hitl_required=True,
                    required_approver_role=spec.required_approver_role,
                    as_of_timestamp=as_of_iso,
                    valid_until=valid_until_iso,
                    fact_fingerprint=fact_fp,
                    shadow_mode=req.shadow,
                    stage_trace=stage_trace,
                    ui_schema=dict(spec.ui_schema),
                )
                out.preflight_checks = run_preflight_checks(out)
                if persist:
                    await self._persist_record(ports=ports, request=req, output=out, facts_snapshot=req.facts, policy_snapshot=merged_policy, assumptions_snapshot=merged_assumptions, owner=owner)
                return out

        raw_solved = await asyncio.to_thread(spec.solve_fn, facts_with_meta, merged_policy, merged_assumptions)
        raw_options = [
            o if isinstance(o, DecisionOption) else DecisionOption.model_validate(o)
            for o in (raw_solved.get("options") or [])
        ]
        if not any(o.is_baseline for o in raw_options):
            raw_options.append(
                DecisionOption(
                    option_id="OPT-BASELINE",
                    summary="维持现状 / 暂不执行变更（基线方案）",
                    is_baseline=True,
                    feasible=True,
                    projected_metrics={obj.name: 0.0 for obj in eff_objectives},
                    trade_offs=["零业务扰动，但放弃潜在增量收益"],
                )
            )

        pre_scored, _, _ = score_and_rank_options(
            raw_options,
            eff_objectives,
            eff_constraints,
            facts=req.facts,
            policy=merged_policy,
            ranking_mode=spec.ranking_mode,
        )

        eff_sim_cfg = _effective_sim_config(spec, req.simulation_config, max_trials=max_mc_trials)
        sim_options, sim_summary, sim_assumptions = await asyncio.to_thread(
            run_bounded_simulation,
            spec,
            pre_scored,
            request_id=req.request_id,
            facts=facts_with_meta,
            policy=merged_policy,
            assumptions=merged_assumptions,
            objectives=eff_objectives,
            hard_constraints=eff_constraints,
            sim_config=eff_sim_cfg,
            on_progress=on_sim_progress,
        )

        final_options, recommended_id, baseline_id = score_and_rank_options(
            sim_options,
            eff_objectives,
            eff_constraints,
            facts=req.facts,
            policy=merged_policy,
            ranking_mode=spec.ranking_mode,
        )

        # 经济学支配性、隐含影子价格（含 CAC 下限）与量级异常审计门禁（Layer 3）
        econ_audit = run_economic_sanity_audit(final_options, facts=req.facts, policy=merged_policy)
        dom_ids = set(econ_audit.get("dominated_option_ids") or [])
        anom_ids = set(econ_audit.get("anomalous_option_ids") or [])
        has_magnitude_anomaly = bool(econ_audit.get("magnitude_anomaly"))
        anomaly_cause = str(econ_audit.get("anomaly_cause") or "none")
        diagnostic_hints = [str(h) for h in (econ_audit.get("diagnostic_hints") or []) if h]
        magnitude_refusal_msgs: list[str] = []

        if dom_ids or anom_ids:
            findings_by_opt: dict[str, list[str]] = {}
            for f_item in (econ_audit.get("findings") or []):
                oid_f = str(f_item.get("option_id") or "")
                msg_f = str(f_item.get("message") or "")
                code_f = str(f_item.get("code") or "")
                if not msg_f:
                    continue
                if code_f in (
                    "extreme_baseline_amplification",
                    "extreme_roi_anomaly",
                    "extreme_rate_magnitude",
                    "unrealistic_low_cac",
                ):
                    magnitude_refusal_msgs.append(msg_f)
                    if oid_f in anom_ids:
                        findings_by_opt.setdefault(oid_f, []).append(f"量级理智门禁：{msg_f}")
                elif oid_f in dom_ids:
                    findings_by_opt.setdefault(oid_f, []).append(f"经济理智门禁：{msg_f}")
            for opt in final_options:
                if opt.option_id in dom_ids or opt.option_id in anom_ids:
                    opt.feasible = False
                    opt.weighted_score = None
                    opt.pareto_rank = None
                    for vmsg in findings_by_opt.get(opt.option_id, []):
                        if vmsg not in opt.constraint_violations:
                            opt.constraint_violations.append(vmsg)
            if has_magnitude_anomaly:
                recommended_id = None
                # 整单拒答时清理所有残留评分/帕累托名次与过期压测胜率，避免与 REFUSED 状态自相矛盾
                for opt in final_options:
                    opt.weighted_score = None
                    opt.pareto_rank = None
                if sim_summary is not None:
                    sim_summary.feasible_count = 0
                    sim_summary.pareto_count = 0
                    sim_summary.win_probability_by_option = {}
                    sim_summary.breach_probability_by_option = {}
            else:
                rem_feasible = [o for o in final_options if o.feasible]
                if rem_feasible:
                    rem_feasible.sort(key=lambda o: (o.weighted_score if o.weighted_score is not None else -1e9), reverse=True)
                    recommended_id = rem_feasible[0].option_id
                else:
                    recommended_id = None

        if ontology_action_bindings:
            for ab in ontology_action_bindings:
                if ab.get("approval_role") and ab["approval_role"] not in ontology_approver_roles:
                    ontology_approver_roles.append(str(ab["approval_role"]))
            for opt in final_options:
                if opt.is_baseline or not opt.feasible or opt.action_plan:
                    continue
                opt.action_plan = [
                    ActionStep(
                        capability=str(ab["capability"]),
                        args={
                            **dict(ab.get("args_template") or {}),
                            "option_id": opt.option_id,
                            "entity_key": ab.get("entity_key"),
                            **{k: v for k, v in (opt.action_params or {}).items() if not str(k).startswith("_")},
                        },
                        rollback_capability=ab.get("rollback_capability"),
                        description=str(ab.get("description") or f"本体动作 {ab['capability']}"),
                    )
                    for ab in ontology_action_bindings
                ]

        assumptions_items: list[AssumptionItem] = [
            a if isinstance(a, AssumptionItem) else AssumptionItem.model_validate(a)
            for a in (raw_solved.get("assumptions") or [])
        ]
        existing_a_keys = {a.key for a in assumptions_items}
        for sa in sim_assumptions:
            if sa.key not in existing_a_keys:
                assumptions_items.append(sa)
                existing_a_keys.add(sa.key)

        evidence_refs: list[EvidenceRef] = [
            *grounded_evidence_refs,
            *(
                e if isinstance(e, EvidenceRef) else EvidenceRef.model_validate(e)
                for e in (raw_solved.get("evidence_refs") or [])
            ),
        ]
        for cref in merged_refs:
            if not any(ev.source == cref for ev in evidence_refs):
                evidence_refs.append(
                    EvidenceRef(
                        claim=f"引用业务上下文快照 `{cref}`",
                        source=cref,
                        snapshot_time=as_of_iso,
                        causal_grade="deterministic_formula",
                    )
                )

        # 资源竞争检查仅在 experimental 启用时执行
        contention_warnings = []
        if self.experimental_enabled:
            rec_opt = next((o for o in final_options if o.option_id == recommended_id), None)
            contention_warnings = self.contention.check_contention(
                rec_opt.resource_claims if rec_opt else [],
                exclude_decision_id=decision_id,
                now=as_of_dt,
            )

        stage_trace.append(
            StageTraceItem(
                stage=4,
                name="Simulation & Trade-Offs",
                gate="Gate 4",
                status="passed" if recommended_id is not None else "blocked",
                detail=f"生成 {len(final_options)} 方案，模拟 {sim_summary.mc_trials} 次，推荐 {recommended_id or '无可行解'}",
                elapsed_ms=int((time.monotonic() - t4) * 1000),
            )
        )

        # -- Stage 5: Risk, Refusal & 6-Item Pre-Flight Gate (Gate 5) --------
        t5 = time.monotonic()
        final_status = "REFUSED" if has_magnitude_anomaly else ("RECOMMENDED" if recommended_id is not None else "REFUSED")
        if has_magnitude_anomaly:
            detail_txt = "；".join(dict.fromkeys(magnitude_refusal_msgs[:3]))
            if anomaly_cause == "unit_mismatch":
                refusal_reason = (
                    f"疑似输入单位错配或量级异常，系统拒绝输出结论：{detail_txt}。"
                    "请核对输入字段单位（尤其是百分比字段是否误填原始数值）后重新评估。"
                )
            else:
                hint_suffix = (
                    f" 建议核对：{'；'.join(diagnostic_hints)}。"
                    if diagnostic_hints
                    else " 请核对预期增幅、预算规模与覆盖基线后重新评估。"
                )
                refusal_reason = (
                    f"商业假设过乐观或预算与基线量级不匹配，系统拒绝输出结论：{detail_txt}。{hint_suffix}"
                )
        elif final_status == "RECOMMENDED":
            refusal_reason = None
        else:
            refusal_reason = "当前约束条件下不存在任何满足全部硬约束的可行解（可查看最小修复建议作为谈判参考）。"
        l3_guardrail_results: list[dict[str, Any]] = []
        if eff_autonomy in ("L3", "L4") and final_status == "RECOMMENDED":
            rec_opt_for_guardrail = next((o for o in final_options if o.option_id == recommended_id), None)
            guardrails_ok, l3_guardrail_results = _evaluate_l3_guardrails(
                spec.l3_guardrails,
                facts=req.facts,
                policy=merged_policy,
                assumptions=merged_assumptions,
                rec_opt=rec_opt_for_guardrail,
            )
            if not guardrails_ok:
                failed_notes = [
                    str(g.get("detail") or g.get("expression") or "未通过护栏")
                    for g in l3_guardrail_results
                    if not g.get("passed")
                ]
                autonomy_downgrade_reasons.append(
                    f"L3 护栏未满足（{'；'.join(failed_notes)}），已降级为 L2 人工审批"
                )
                eff_autonomy = "L2"

        # -- 输入事实来源追踪与示例数据降级护栏（Wave A3） -----------------
        fact_label_map: dict[str, str] = {}
        if spec is not None and spec.source_model is not None:
            for fdef in spec.source_model.facts:
                fact_label_map[fdef.key] = fdef.label or fdef.key

        eff_fact_sources: dict[str, Any] = {}
        raw_req_sources = dict(req.fact_sources or {})
        for fk in (req.facts or {}).keys():
            if str(fk).startswith("_"):
                continue
            if fk in grounded_fact_keys:
                eff_fact_sources[fk] = "bound"
            elif fk in raw_req_sources and raw_req_sources[fk] in ("bound", "turn", "user_entered", "model_example"):
                eff_fact_sources[fk] = raw_req_sources[fk]
            else:
                eff_fact_sources[fk] = "user_entered"

        req_fact_set = set(spec.required_facts) if spec and spec.required_facts else set()
        example_required_keys = [
            k
            for k, src in eff_fact_sources.items()
            if src == "model_example" and (not req_fact_set or k in req_fact_set)
        ]
        example_all_keys = [k for k, src in eff_fact_sources.items() if src == "model_example"]
        measured_fact_count = sum(1 for src in eff_fact_sources.values() if src in ("bound", "turn"))
        assumption_fact_count = sum(1 for src in eff_fact_sources.values() if src in ("user_entered", "model_example"))

        if example_required_keys:
            data_basis: Any = "example"
        elif measured_fact_count > 0 and assumption_fact_count == 0:
            data_basis = "measured"
        elif measured_fact_count > 0 and assumption_fact_count > 0:
            data_basis = "mixed"
        else:
            data_basis = "user_entered"

        if data_basis == "example" and eff_autonomy != "L1":
            ex_labels = [fact_label_map.get(k, k) for k in example_required_keys[:5]]
            autonomy_downgrade_reasons.append(
                f"必填输入（{'、'.join(ex_labels)}）仍为模型示例值，已强制降为仅供参考（L1），禁止提交审批"
            )
            eff_autonomy = "L1"

        # 将未确认示例值自动登记入前置假设，并为每项输入补充可追溯的来源证据
        for fk, fval in (req.facts or {}).items():
            if str(fk).startswith("_"):
                continue
            fsrc = eff_fact_sources.get(fk, "user_entered")
            flabel = fact_label_map.get(fk, fk)
            val_preview = str(fval)
            if len(val_preview) > 60:
                val_preview = val_preview[:57] + "..."
            if fsrc == "model_example" and f"fact:{fk}" not in existing_a_keys and fk not in existing_a_keys:
                assumptions_items.append(
                    AssumptionItem(
                        key=f"fact:{fk}",
                        label=f"{flabel}（模型示例值）",
                        value=val_preview,
                        editable=True,
                        causal_grade="explicit_assumption",
                        note="未绑定实测口径且未经人工确认的模型示例默认值",
                    )
                )
                existing_a_keys.add(f"fact:{fk}")
            if fsrc == "bound":
                if not any(fk in ev.claim or (merged_bindings.get(fk) and ev.source == merged_bindings.get(fk)) for ev in evidence_refs):
                    evidence_refs.append(
                        EvidenceRef(
                            claim=f"输入「{flabel}」={val_preview}（已绑定实测口径）",
                            source=str(merged_bindings.get(fk) or f"binding://{fk}"),
                            snapshot_time=str((req.fact_timestamps or {}).get(fk) or as_of_iso),
                            causal_grade="deterministic_formula",
                        )
                    )
            elif fsrc == "turn":
                evidence_refs.append(
                    EvidenceRef(
                        claim=f"输入「{flabel}」={val_preview}（带入自问数实测结果）",
                        source=f"turn://{req.turn_id or 'ask_data'}#{fk}",
                        snapshot_time=str((req.fact_timestamps or {}).get(fk) or as_of_iso),
                        causal_grade="deterministic_formula",
                    )
                )
            elif fsrc == "model_example":
                evidence_refs.append(
                    EvidenceRef(
                        claim=f"输入「{flabel}」={val_preview}（模型内置示例值，未经实测或确认）",
                        source=f"model://example/{spec.base_name}/{fk}",
                        snapshot_time=as_of_iso,
                        causal_grade="explicit_assumption",
                    )
                )
            else:
                evidence_refs.append(
                    EvidenceRef(
                        claim=f"输入「{flabel}」={val_preview}（业务人员手工填报）",
                        source=f"user://manual/{fk}",
                        snapshot_time=str((req.fact_timestamps or {}).get(fk) or as_of_iso),
                        causal_grade="explicit_assumption",
                    )
                )

        downgrade_reason_str = "；".join(autonomy_downgrade_reasons) if autonomy_downgrade_reasons else None
        causal_advisories: list[str] = []
        if final_status == "RECOMMENDED":
            corr_labels: list[str] = []
            if spec.source_model is not None:
                for fdef in spec.source_model.facts:
                    if fdef.evidence_grade == "statistical_correlation":
                        corr_labels.append(fdef.label or fdef.key)
                rec_def = next(
                    (o for o in spec.source_model.options if o.option_id == recommended_id),
                    None,
                )
                if rec_def is not None:
                    for lk, lm in (rec_def.lever_meta or {}).items():
                        if isinstance(lm, dict) and lm.get("evidence_grade") == "statistical_correlation":
                            corr_labels.append(str(lm.get("label") or lk))
            for a_item in assumptions_items:
                if a_item.causal_grade == "statistical_correlation":
                    corr_labels.append(a_item.label or a_item.key)
            dedup_corr = list(dict.fromkeys(c for c in corr_labels if c))
            if dedup_corr:
                causal_advisories.append(
                    f"推荐方案关键参数/杠杆（{'、'.join(dedup_corr[:4])}）当前仅具统计相关性证据，未验证因果关系，建议先做小范围试点。"
                )

        base_approver_role = str(raw_solved.get("required_approver_role") or spec.required_approver_role)
        merged_ui_schema = dict(spec.ui_schema)
        if isinstance(raw_solved.get("ui_schema"), dict):
            merged_ui_schema.update(dict(raw_solved["ui_schema"]))

        out = DecisionOutput(
            decision_id=decision_id,
            request_id=req.request_id,
            decision_domain=eff_domain,
            session_id=req.session_id,
            status=final_status,  # type: ignore[arg-type]
            autonomy_level=eff_autonomy,
            requested_autonomy=requested_autonomy,
            max_autonomy=model_max_autonomy,
            autonomy_downgrade_reason=downgrade_reason_str,
            l3_guardrail_results=l3_guardrail_results,
            method_used=MethodUsed(
                method_id=spec.method_id,
                version=spec.version,
                execution_engine=spec.execution_engine,
                policy_version=eff_policy_version,
            ),
            recommended_option_id=recommended_id if final_status == "RECOMMENDED" else None,
            baseline_option_id=baseline_id,
            options=final_options,
            assumptions=assumptions_items,
            sensitivity_matrix=raw_solved.get("sensitivity_matrix"),
            simulation_summary=sim_summary,
            evidence_refs=evidence_refs,
            missing_inputs=[],
            refusal_reason=refusal_reason,
            contention_warnings=contention_warnings,
            hitl_required=eff_autonomy in ("L1", "L2") or final_status != "RECOMMENDED",
            required_approver_role=(
                " / ".join(dict.fromkeys([base_approver_role, *ontology_approver_roles]))
                if ontology_approver_roles
                else base_approver_role
            ),
            approver_groups=list(spec.approver_groups),
            approval_policy="all" if spec.approval_policy == "all" else "any",
            execution_environment=(
                spec.execution_environment
                if spec.execution_environment in ("ledger_only", "simulated", "live")
                else "ledger_only"
            ),
            rollback_or_followup=str(raw_solved.get("rollback_or_followup") or "执行后按期回填真实业务指标并追踪偏差。"),
            as_of_timestamp=as_of_iso,
            valid_until=valid_until_iso,
            fact_fingerprint=fact_fp,
            fact_sources=eff_fact_sources,
            data_basis=data_basis,
            example_fact_keys=example_all_keys,
            measured_fact_count=measured_fact_count,
            assumption_fact_count=assumption_fact_count,
            shadow_mode=req.shadow,
            governance_tier="governed",
            economic_audit=econ_audit,
            dimensional_checks=dim_issues,
            causal_advisories=causal_advisories,
            stage_trace=stage_trace,
            ui_schema=merged_ui_schema,
        )
        out.preflight_checks = run_preflight_checks(out)
        all_passed = all(c.passed for c in out.preflight_checks)
        stage5_detail = "6/6 自检项全部通过" if all_passed else "部分自检项未通过"
        if downgrade_reason_str:
            stage5_detail += f"；{downgrade_reason_str}"
        stage_trace.append(
            StageTraceItem(
                stage=5,
                name="Risk & Pre-Flight Gate",
                gate="Gate 5",
                status="passed" if all_passed else "blocked",
                detail=stage5_detail,
                elapsed_ms=int((time.monotonic() - t5) * 1000),
            )
        )
        out.stage_trace = stage_trace

        if seal and persist:
            rid, mh, _ = await ports.approval.seal_decision(
                request=req,
                output=out,
                facts_snapshot=req.facts,
                policy_snapshot=merged_policy,
                assumptions_snapshot=merged_assumptions,
                markdown=render_decision_markdown(out),
            )
            out.run_id, out.manifest_hash = rid, mh

        if persist:
            await self._persist_record(
                ports=ports,
                request=req,
                output=out,
                facts_snapshot=req.facts,
                policy_snapshot=merged_policy,
                assumptions_snapshot=merged_assumptions,
                owner=owner,
                spec=spec,
            )
            if self.experimental_enabled and req.reserve_resources and not req.shadow and out.status == "RECOMMENDED":
                rec_opt = next((o for o in final_options if o.option_id == recommended_id), None)
                if rec_opt and rec_opt.resource_claims:
                    self.contention.reserve(
                        decision_id,
                        rec_opt.resource_claims,
                        ttl_seconds=int(req.ttl_seconds or getattr(spec, "ttl_seconds", None) or 14400),
                        actor=req.actor,
                        owner=owner,
                    )

        self._emit(
            "decision.evaluated",
            decision_id=decision_id,
            session_id=req.session_id,
            run_id=out.run_id,
            data={"status": out.status, "recommended_option_id": out.recommended_option_id},
        )
        return out

    async def get_record(self, decision_id: str) -> dict[str, Any] | None:
        return await self._ports().repository.get_record(decision_id)

    async def list_records(self, **filters: Any) -> list[dict[str, Any]]:
        return await self._ports().repository.list_records(**filters)

    async def submit_approval(
        self,
        decision_id: str,
        *,
        option_id: str | None = None,
        actor: str = "operator",
        override_reason_code: str | None = None,
        override_reason_note: str = "",
        approvers: list[dict[str, Any]] | None = None,
        approval_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await submit_for_approval(
            decision_id,
            option_id=option_id,
            actor=actor,
            override_reason_code=override_reason_code,
            override_reason_note=override_reason_note,
            approvers=approvers,
            approval_policy=approval_policy,
            ports=self._ports(),
        )

    async def complete_approval(
        self,
        decision_id: str,
        *,
        approved: bool,
        actor: str = "approver",
        chosen_option_id: str | None = None,
        override_reason_code: str | None = None,
        override_reason_note: str = "",
        comment: str = "",
        outcome_harvest_days: int | None = None,
        enforce_sod: bool = False,
    ) -> dict[str, Any]:
        return await complete_approval(
            decision_id,
            approved=approved,
            actor=actor,
            chosen_option_id=chosen_option_id,
            override_reason_code=override_reason_code,
            override_reason_note=override_reason_note,
            comment=comment,
            outcome_harvest_days=outcome_harvest_days,
            enforce_sod=enforce_sod,
            ports=self._ports(),
        )

    async def harvest_due_outcomes(
        self,
        *,
        now: datetime | None = None,
        limit: int = 100,
        owner_key: str | None = None,
        safe_metric_only: bool = False,
    ) -> dict[str, Any]:
        return await harvest_due_outcomes(
            ports=self._ports(),
            now=now,
            limit=limit,
            owner_key=owner_key,
            safe_metric_only=safe_metric_only,
        )

    async def record_outcome(
        self,
        decision_id: str,
        outcome_req: DecisionOutcomeRequest | dict[str, Any],
        *,
        drift_threshold: float = 0.10,
    ) -> tuple[dict[str, Any], DriftReport]:
        return await record_outcome(
            decision_id,
            outcome_req,
            drift_threshold=drift_threshold,
            ports=self._ports(),
        )

    async def simulate(
        self,
        decision_id: str,
        *,
        assumptions_override: dict[str, Any] | None = None,
        policy_overrides: dict[str, Any] | None = None,
        hard_constraints: list[str] | None = None,
        simulation_config: dict[str, Any] | None = None,
        facts_override: dict[str, Any] | None = None,
    ) -> DecisionOutput:
        """基于已封存决策快照执行无副作用假设重算（不改原记录、不发审批）。"""
        ports = self._ports()
        rec = await ports.repository.get_record(decision_id)
        if rec is None:
            raise KeyError(f"决策记录 `{decision_id}` 不存在")
        allowed_fields = set(DecisionRequest.model_fields.keys())
        req_raw = {k: v for k, v in (rec.get("request") or {}).items() if k in allowed_fields}
        req_raw["facts"] = {**(rec.get("facts_snapshot") or req_raw.get("facts") or {}), **(facts_override or {})}
        req_raw["policy_overrides"] = {**(req_raw.get("policy_overrides") or {}), **(policy_overrides or {})}
        req_raw["assumptions_override"] = {**(req_raw.get("assumptions_override") or {}), **(assumptions_override or {})}
        if hard_constraints is not None:
            req_raw["hard_constraints"] = list(hard_constraints)
        if simulation_config is not None:
            req_raw["simulation_config"] = dict(simulation_config)
        req_raw["fact_timestamps"] = {}
        req_raw["reserve_resources"] = False
        req_raw["shadow"] = True
        return await self.evaluate(DecisionRequest.model_validate(req_raw), persist=False, seal=False)

    async def verify_golden_cases(self, model: DecisionModel) -> list[dict[str, Any]]:
        """校验受管模型全部黄金样例，供发布前门禁使用。"""
        spec = model_to_method_spec(model)
        tmp_reg = DecisionMethodRegistry(register_builtins=False)
        tmp_reg.register_spec(spec)
        tmp_engine = GovernedDecisionEngine(registry=tmp_reg, ports=self._ports(), experimental=False)
        results: list[dict[str, Any]] = []
        for idx, case in enumerate(model.golden_cases or [], start=1):
            cid = str(case.get("case_id") or f"case-{idx}")
            facts = dict(case.get("facts") or {})
            out = await tmp_engine.evaluate(
                DecisionRequest(
                    request_id=f"golden-{cid}",
                    method_id=spec.method_id,
                    decision_domain=model.decision_domain,
                    trigger_event=f"黄金样例校验 {cid}",
                    facts=facts,
                    simulation_config={"enable_monte_carlo": False},
                    reserve_resources=False,
                ),
                persist=False,
                seal=False,
            )
            exp_status = case.get("expected_status")
            exp_rec = case.get("expected_recommended")
            ok_status = exp_status is None or out.status == exp_status
            ok_rec = exp_rec is None or out.recommended_option_id == exp_rec
            results.append(
                {
                    "case_id": cid,
                    "passed": bool(ok_status and ok_rec),
                    "expected_status": exp_status,
                    "actual_status": out.status,
                    "expected_recommended": exp_rec,
                    "actual_recommended": out.recommended_option_id,
                }
            )
        return results

    async def execute(
        self,
        decision_id: str,
        raw_exec: Any,
        *,
        outcome_harvest_days: int | None = None,
    ) -> Any:
        """Stage 6 正式执行写回：支持双开关执行环境、TOCTOU 重验、防重复执行与幂等落账。"""
        from agentlab_harness.decision.execution import execute_decision_stage6
        from agentlab_harness.decision.schema import DecisionExecutionRequest

        lock = self._exec_locks.setdefault(decision_id, asyncio.Lock())
        async with lock:
            ports = self._ports()
            rec = await ports.repository.get_record(decision_id)
            if rec is None:
                raise KeyError(f"决策记录 `{decision_id}` 不存在")
            req = raw_exec if isinstance(raw_exec, DecisionExecutionRequest) else DecisionExecutionRequest.model_validate(raw_exec)
            out_raw = rec.get("output") or {}
            mid = ((out_raw.get("method_used") or {}).get("method_id") if isinstance(out_raw, dict) else None) or rec.get("model_id")
            spec = await self._resolve_spec(method_id=mid, decision_domain=str(rec.get("decision_domain") or ""), ports=ports)
            eff_reg = self.registry
            if spec is not None and self.registry.get(spec.method_id) is None:
                eff_reg = DecisionMethodRegistry(register_builtins=False)
                eff_reg.register_spec(spec)
            res = await execute_decision_stage6(
                log_record=rec,
                exec_req=req,
                registry=eff_reg,
                contention=self.contention if self.experimental_enabled else None,
                ports=ports,
            )
            now_dt = datetime.now(timezone.utc)
            now_iso = utc_iso(now_dt)
            rec["execution"] = res.model_dump(mode="json")
            rec["execution_state"] = res.state
            if res.option_id:
                rec["chosen_option_id"] = res.option_id
            if res.state in ("approved_and_executed", "approved_and_recorded", "auto_executed_l3"):
                review_days = max(
                    1,
                    min(
                        365,
                        int(
                            outcome_harvest_days
                            if outcome_harvest_days is not None
                            else (
                                getattr(spec, "default_review_days", None)
                                or rec.get("default_review_days")
                                or DEFAULT_REVIEW_DAYS
                            )
                        ),
                    ),
                )
                review_iso = utc_iso(now_dt + timedelta(days=review_days))
                rec.setdefault("default_review_days", review_days)
                rec.setdefault("review_at", review_iso)
                rec.setdefault("outcome_due_at", review_iso)
                if spec is not None and getattr(spec, "outcome_metric_bindings", None):
                    existing_b = dict(rec.get("outcome_metric_bindings") or {})
                    rec["outcome_metric_bindings"] = {**dict(spec.outcome_metric_bindings), **existing_b}
                if res.state == "auto_executed_l3" and rec.get("approval_status") in (None, "", "not_submitted"):
                    rec["approval_status"] = "approved"
                    rec["approval_resolved_by"] = req.actor or "l3_guardrail"
                    rec["approval_resolved_at"] = now_iso
            elif res.state in ("awaiting_approval", "escalated_to_l2") and res.task_id:
                rec["approval_task_id"] = res.task_id
                rec["approval_status"] = "pending"
            if res.override_applied:
                rec["override_applied"] = True
                if res.override_reason_code:
                    rec["override_reason_code"] = res.override_reason_code
                if res.override_note:
                    rec["override_reason_note"] = res.override_note
            rec["updated_at"] = now_iso
            await ports.repository.save_record(rec)
            self._emit(
                "decision.executed",
                decision_id=decision_id,
                data={"state": res.state, "option_id": res.option_id, "autonomy_level": res.autonomy_level},
            )
            return res

    async def rollback(self, decision_id: str, raw_rb: Any) -> Any:
        """Stage 6 逆序补偿回滚：调用已成功步骤的 `rollback_capability` 并记录回滚回执。"""
        from agentlab_harness.decision.execution import rollback_decision_stage6
        from agentlab_harness.decision.schema import DecisionRollbackRequest

        lock = self._exec_locks.setdefault(decision_id, asyncio.Lock())
        async with lock:
            ports = self._ports()
            rec = await ports.repository.get_record(decision_id)
            if rec is None:
                raise KeyError(f"决策记录 `{decision_id}` 不存在")
            req = raw_rb if isinstance(raw_rb, DecisionRollbackRequest) else DecisionRollbackRequest.model_validate(raw_rb)
            out_raw = rec.get("output") or {}
            mid = ((out_raw.get("method_used") or {}).get("method_id") if isinstance(out_raw, dict) else None) or rec.get("model_id")
            spec = await self._resolve_spec(method_id=mid, decision_domain=str(rec.get("decision_domain") or ""), ports=ports)
            res = await rollback_decision_stage6(
                log_record=rec,
                rollback_req=req,
                contention=self.contention if self.experimental_enabled else None,
                spec=spec,
                ports=ports,
            )
            now_iso = utc_iso()
            rec["rollback"] = res.model_dump(mode="json")
            if isinstance(rec.get("execution"), dict):
                prev_receipts = list(rec["execution"].get("action_receipts") or [])
                rec["execution"] = {
                    **rec["execution"],
                    "state": res.state,
                    "action_receipts": [*prev_receipts, *res.rollback_receipts],
                    "rollback": res.model_dump(mode="json"),
                }
            rec["execution_state"] = res.state
            rec["updated_at"] = now_iso
            await ports.repository.save_record(rec)
            return res

    # -- Experimental 隔离入口（兼容旧路径） -------------

    async def execute_experimental_writeback(self, decision_id: str, raw_exec: Any) -> Any:
        return await self.execute(decision_id, raw_exec)

    async def rollback_experimental_writeback(self, decision_id: str, raw_rb: Any) -> Any:
        return await self.rollback(decision_id, raw_rb)


__all__ = [
    "DEFAULT_GOVERNED_MC_TRIALS",
    "GovernedDecisionEngine",
    "MAX_GOVERNED_MC_TRIALS",
    "render_decision_markdown",
    "run_preflight_checks",
]
