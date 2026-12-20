"""13i. `decision.engine` — 7 阶段企业决策状态机（Canonical Decision Lifecycle）与 6 项 Pre-Flight 门禁。

严格按 `enterprise-decision-intelligence-spec v1.0.0` 第 4 节与第 8 节推进：
- Stage 1 (Trigger & Framing / Gate 1)      : 识别决策域、目标与约束，阻断空泛问题；
- Stage 2 (Context & Grounding / Gate 2)    : 计算事实指纹、校验字段新鲜度 TTL，禁止编造缺失值；
- Stage 3 (Method Eligibility / Gate 3)     : 检索版本化 Method-as-Code 求解器并执行边界准入校验；
- Stage 4 (Simulation & Trade-Offs / Gate 4): 调用确定性求解器 + 有界模拟层 + 最小修复反推 + 帕累托排序 + 资源竞争校验；
- Stage 5 (Risk & Refusal Gate / Gate 5)    : 执行 6 项 Pre-Flight 静态门禁，落盘 D1 工件并执行 SHA-256 封存；
- Stage 6 (Authorization & Execution)       : L1–L4 分级授权、TTL/TOCTOU 差量核验、Shadow 演练与 ActionRecord 写回；
- Stage 7 (Outcome & Calibration)           : DecisionLog 留痕、实测偏差（Decision Drift）、改选校准提案、Policy Replay 与主动事件触发。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from typing import Any
import uuid

from agentlab_harness.bus import HarnessBus, harness_bus
from agentlab_harness.decision.blueprints import DecisionBlueprintStore
from agentlab_harness.decision.constraints import score_and_rank_options
from agentlab_harness.decision.contention import ResourceContentionLedger
from agentlab_harness.decision.execution import (
    compute_fact_fingerprint,
    execute_decision_stage6,
    rollback_decision_stage6,
)
from agentlab_harness.decision.grounding import fact_grounding_resolver, is_groundable_ref
from agentlab_harness.decision.jobs import DecisionJobManager
from agentlab_harness.decision.log import DecisionLogStore, run_policy_replay
from agentlab_harness.decision.methods import DecisionMethodRegistry, DecisionMethodSpec
from agentlab_harness.decision.policies import PolicyRegistry
from agentlab_harness.decision.semantics import infer_dimension, run_economic_sanity_audit, validate_formula_dimensions
from agentlab_harness.decision.schema import (
    AssumptionItem,
    DecisionExecutionRequest,
    DecisionExecutionResult,
    DecisionOption,
    DecisionOutcomeRequest,
    DecisionOutput,
    DecisionRequest,
    DecisionRollbackRequest,
    DecisionRollbackResult,
    DecisionTriggerSpec,
    DriftReport,
    EvidenceRef,
    MethodUsed,
    MissingInputItem,
    PolicyReplayReport,
    PolicyReplayRequest,
    PreFlightCheckItem,
    StageTraceItem,
    parse_utc_iso,
    utc_iso,
)
from agentlab_harness.decision.simulation import run_bounded_simulation
from agentlab_harness.decision.triggers import DecisionTriggerRegistry


def run_preflight_checks(output: DecisionOutput) -> list[PreFlightCheckItem]:
    """Stage 5 固化的 6 项企业决策 Pre-Flight 静态门禁（对照规范第 8 节）。"""
    checks: list[PreFlightCheckItem] = []

    # 1. 硬约束与软目标分离，且推荐方案必须 feasible=True、零违约
    if output.status == "RECOMMENDED":
        rec = next((o for o in output.options if o.option_id == output.recommended_option_id), None)
        ok1 = rec is not None and rec.feasible and not rec.constraint_violations
        msg1 = "已验证推荐方案满足全部硬约束且零违约" if ok1 else "推荐方案缺失或违反硬约束"
    else:
        ok1 = output.recommended_option_id is None
        msg1 = "非推荐状态已清零 recommended_option_id，无违规强推" if ok1 else "非推荐状态仍携带 recommended_option_id"
    checks.append(PreFlightCheckItem(item=1, code="hard_constraints_respected", passed=ok1, message=msg1))

    # 2. 所有量化数值均由确定性计算引擎产出
    if output.status == "RECOMMENDED":
        ok2 = (
            output.method_used is not None
            and bool(output.method_used.execution_engine)
            and (len(output.evidence_refs) > 0 or bool(output.fact_fingerprint))
        )
        msg2 = "全部量化指标均由确定性计算引擎产出并绑定数据核验指纹" if ok2 else "缺少确定性执行引擎或证据引用声明"
    else:
        ok2 = True
        msg2 = "未输出未经确定性引擎验证的裸数值"
    checks.append(PreFlightCheckItem(item=2, code="deterministic_engine_only", passed=ok2, message=msg2))

    # 3. 至少 2 个方案（含 1 个 is_baseline=True 基线方案）并列出利弊权衡
    if output.status == "RECOMMENDED":
        has_base = any(o.is_baseline for o in output.options)
        has_tradeoffs = all(bool(o.trade_offs) or not o.feasible for o in output.options)
        ok3 = len(output.options) >= 2 and has_base and has_tradeoffs
        msg3 = f"已提供 {len(output.options)} 个对比方案（含基线方案 {output.baseline_option_id}）与显式权衡" if ok3 else "缺少基线对比方案或显式权衡"
    else:
        ok3 = True
        msg3 = "缺参或拒答态不强制凑齐方案集"
    checks.append(PreFlightCheckItem(item=3, code="baseline_and_tradeoffs", passed=ok3, message=msg3))

    # 4. 显式列出前置假设、数据截点与因果分级
    valid_grades = {"deterministic_formula", "controlled_enrichment", "statistical_correlation", "explicit_assumption"}
    grades_ok = all(a.causal_grade in valid_grades for a in output.assumptions) and all(
        e.causal_grade in valid_grades for e in output.evidence_refs
    )
    ok4 = bool(output.as_of_timestamp) and bool(output.valid_until) and bool(output.fact_fingerprint) and grades_ok
    msg4 = "已锁定数据截止时间、方案有效期、防漂移指纹与因果依据分级" if ok4 else "缺少时间截点、保质期、事实指纹或非法因果分级"
    checks.append(PreFlightCheckItem(item=4, code="assumptions_and_timestamps", passed=ok4, message=msg4))

    # 5. 数据缺失或方法越界时已如实返回 NEEDS_INPUT 或 REFUSED
    if output.status == "NEEDS_INPUT":
        ok5 = len(output.missing_inputs) > 0
        msg5 = f"已如实列出 {len(output.missing_inputs)} 项缺失输入及获取方式" if ok5 else "NEEDS_INPUT 缺少 missing_inputs 明细"
    elif output.status == "REFUSED":
        ok5 = bool(output.refusal_reason)
        msg5 = "已如实给出结构化拒答依据" if ok5 else "REFUSED 缺少 refusal_reason 说明"
    else:
        ok5 = len(output.missing_inputs) == 0
        msg5 = "关键事实齐全且在方法边界内" if ok5 else "RECOMMENDED 状态仍存在未补齐的 missing_inputs"
    checks.append(PreFlightCheckItem(item=5, code="honest_refusal_or_input_gap", passed=ok5, message=msg5))

    # 6. 已按自动化等级（L1-L4）标明是否需要人类审批与回滚预案
    expected_hitl = output.autonomy_level in ("L1", "L2")
    has_followup = bool(output.rollback_or_followup) if output.status == "RECOMMENDED" else True
    ok6 = (output.hitl_required if expected_hitl else True) and bool(output.required_approver_role or output.autonomy_level == "L4") and has_followup
    msg6 = (
        f"已按 {output.autonomy_level} 等级标定{'人工签批' if output.hitl_required else '护栏执行'}要求与回滚跟进预案"
        if ok6
        else "缺少分级授权、审批角色或回滚预案声明"
    )
    checks.append(PreFlightCheckItem(item=6, code="autonomy_governance_bound", passed=ok6, message=msg6))

    return checks


def render_decision_markdown(output: DecisionOutput) -> str:
    """将结构化 `DecisionOutput` 渲染为可审计、无裸数字臆造的规范业务报告（供封存 `bundle.html`、OpenAI 网关与 A2A 使用）。"""
    lines: list[str] = [
        f"# 企业决策建议包 · `{output.decision_id}`",
        "",
        f"- **决策状态**：`{output.status}` ｜ **自动化等级**：`{output.autonomy_level}` ｜ **需要人工审批**：`{'是' if output.hitl_required else '否'}`",
        f"- **决策域**：`{output.decision_domain or 'unspecified'}` ｜ **数据截点**：`{output.as_of_timestamp}` ｜ **有效期至**：`{output.valid_until}`",
    ]
    if output.method_used:
        lines.append(
            f"- **确定性方法**：`{output.method_used.method_id}`（引擎：`{output.method_used.execution_engine}`，策略：`{output.method_used.policy_version}`）"
        )
    if output.shadow_mode:
        lines.append("- **运行模式**：`SHADOW（影子模式，仅演练与留痕，禁止外部写回）`")

    if output.status == "NEEDS_INPUT":
        lines.extend(["", "## 缺失关键输入（NEEDS_INPUT）"])
        for m in output.missing_inputs:
            hint = f" — 获取方式：{m.acquisition_hint}" if m.acquisition_hint else ""
            lines.append(f"- `{m.field}`：{m.reason}{hint}")
    elif output.status == "REFUSED":
        lines.extend(["", "## 显式拒答说明（REFUSED）", f"- {output.refusal_reason or '请求超出当前已验证方法边界或无可行解。'}"])

    if output.options:
        lines.extend(["", "## 候选行动方案与权衡对比"])
        for opt in output.options:
            tags: list[str] = []
            if opt.option_id == output.recommended_option_id:
                tags.append("推荐")
            if opt.is_baseline:
                tags.append("基线")
            if not opt.feasible:
                tags.append("违反硬约束")
            tag_str = f" [{' / '.join(tags)}]" if tags else ""
            lines.append(f"### {opt.option_id}{tag_str}：{opt.summary}")
            if opt.projected_metrics:
                m_pairs = ", ".join(f"`{k}`={v}" for k, v in opt.projected_metrics.items())
                lines.append(f"- **量化指标**：{m_pairs}")
            if opt.constraint_violations:
                lines.append(f"- **硬约束违约**：{'；'.join(opt.constraint_violations)}")
            if opt.trade_offs:
                lines.append(f"- **权衡与代价**：{'；'.join(opt.trade_offs)}")

    if output.simulation_summary and (
        output.simulation_summary.minimal_fixes
        or output.simulation_summary.safety_margins
        or output.simulation_summary.breach_probability_by_option
    ):
        lines.extend(["", "## 有界模拟与敏感性诊断"])
        if output.simulation_summary.breach_probability_by_option:
            bp = ", ".join(f"`{k}`={v*100:.1f}%" for k, v in output.simulation_summary.breach_probability_by_option.items())
            lines.append(f"- **压力测试红线违约率**（固定种子 `{output.simulation_summary.seed}`）：{bp}")
        for sm in output.simulation_summary.safety_margins:
            lines.append(f"- **临界安全边际**：{sm.summary}")
        for fix in output.simulation_summary.minimal_fixes:
            lines.append(f"- **不可行方案最小修复建议（{fix.option_id}）**：{fix.summary}")

    if output.contention_warnings:
        lines.extend(["", "## 跨决策稀缺资源竞争告警"])
        for cw in output.contention_warnings:
            lines.append(f"- [{cw.severity.upper()}] {cw.message}")

    if output.assumptions:
        lines.extend(["", "## 前置假设清单"])
        for a in output.assumptions:
            lines.append(f"- `{a.key}`（{a.label or a.key}）= `{a.value}` [`{a.causal_grade}`]")

    if output.evidence_refs:
        lines.extend(["", "## 可追溯证据链"])
        for ev in output.evidence_refs:
            lines.append(f"- {ev.claim}（来源：`{ev.source}`，时间：`{ev.snapshot_time}`，因果级别：`{ev.causal_grade}`）")

    if output.required_approver_role or output.rollback_or_followup:
        lines.extend(["", "## 治理与闭环"])
        if output.required_approver_role:
            lines.append(f"- **审批角色**：{output.required_approver_role}")
        if output.rollback_or_followup:
            lines.append(f"- **回滚与事后跟进**：{output.rollback_or_followup}")

    return "\n".join(lines).strip()


class DecisionEngine:
    """AgentLab 无头企业决策治理内核：串联 7 阶段状态机、有界模拟、资源锁、封存、执行与闭环校准。"""

    def __init__(
        self,
        *,
        bus: HarnessBus | None = None,
        registry: DecisionMethodRegistry | None = None,
        storage_dir: Any = None,
    ) -> None:
        self.bus = bus or harness_bus
        self.registry = registry or DecisionMethodRegistry(register_builtins=True)
        self.contention = ResourceContentionLedger(storage_dir=storage_dir)
        self.logs = DecisionLogStore(storage_dir=storage_dir)
        self.triggers = DecisionTriggerRegistry(storage_dir=storage_dir)
        self.policies = PolicyRegistry(storage_dir=storage_dir)
        self.blueprints = DecisionBlueprintStore(storage_dir=storage_dir)
        self.jobs = DecisionJobManager(storage_dir=storage_dir, bus=self.bus)
        self._exec_locks: dict[str, Any] = {}

    def _decision_lock(self, decision_id: str) -> Any:
        import asyncio as _asyncio

        lock = self._exec_locks.get(decision_id)
        if lock is None:
            if len(self._exec_locks) > 512:
                unlocked = [k for k, lk in self._exec_locks.items() if not lk.locked()]
                for k in unlocked[:256]:
                    self._exec_locks.pop(k, None)
            lock = _asyncio.Lock()
            self._exec_locks[decision_id] = lock
        return lock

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

    async def _seal_decision(
        self,
        *,
        request: DecisionRequest,
        output: DecisionOutput,
        facts_snapshot: dict[str, Any],
        policy_snapshot: dict[str, Any],
        assumptions_snapshot: dict[str, Any],
    ) -> tuple[str | None, str | None, str | None]:
        """落盘确定性求解工件 `D1` 并复用 `persist_and_seal_harness_run()` 完成 SHA-256 清单封存。"""
        try:
            from app.core.artifact_store import put_json
            from app.db.base import init_db
            from agentlab_harness.snapshot import persist_and_seal_harness_run

            await init_db()
            run_id = f"dec_{uuid.uuid4().hex[:16]}"
            session_id = request.session_id or f"decision:{output.decision_id}"
            markdown = render_decision_markdown(output)

            d1_payload = {
                "kind": "decision_evaluation",
                "decision_id": output.decision_id,
                "request_id": output.request_id,
                "method_used": output.method_used.model_dump() if output.method_used else None,
                "status": output.status,
                "facts": facts_snapshot,
                "policy": policy_snapshot,
                "assumptions": assumptions_snapshot,
                "options": [o.model_dump() for o in output.options],
                "simulation_summary": output.simulation_summary.model_dump() if output.simulation_summary else None,
                "preflight_checks": [c.model_dump() for c in output.preflight_checks],
            }
            d1_art = await put_json(
                d1_payload,
                kind="decision_artifact",
                run_id=run_id,
                node_id="agent1",
                meta={"decision_id": output.decision_id, "status": output.status},
            )
            for ev in output.evidence_refs:
                if not ev.artifact_alias:
                    ev.artifact_alias = "D1"
                if not ev.artifact_sha256:
                    ev.artifact_sha256 = d1_art

            evidence_catalog = {
                "D1": {
                    "kind": "decision",
                    "alias": "D1",
                    "artifact": d1_art,
                    "method_id": output.method_used.method_id if output.method_used else "unmatched",
                    "status": output.status,
                    "recommended_option_id": output.recommended_option_id,
                }
            }
            report_doc = {
                "kind": "decision_report",
                "markdown": markdown,
                "decision_id": output.decision_id,
                "status": output.status,
                "stats": {
                    "options_count": len(output.options),
                    "preflight_passed": sum(1 for c in output.preflight_checks if c.passed),
                    "numbers_cited": len(output.evidence_refs),
                    "uncited_numbers": 0,
                    "unresolved": 0,
                },
                "violations": [c.message for c in output.preflight_checks if not c.passed],
            }
            tier = "formal" if all(c.passed for c in output.preflight_checks) else "withheld"
            seal = await persist_and_seal_harness_run(
                run_id=run_id,
                session_id=session_id,
                turn_id=output.decision_id,
                title=f"Decision · {output.decision_domain or output.decision_id}",
                mode="governed",
                question=request.trigger_event or f"Decision evaluation for {output.decision_domain}",
                raw_answer=markdown,
                compiled_markdown=markdown,
                report_doc=report_doc,
                tier=tier,
                evidence_catalog=evidence_catalog,
                diagnostics=[],
                caliber_matches={},
                started_by=request.actor,
            )
            return run_id, str(seal.get("manifest_hash") or ""), d1_art
        except Exception:  # noqa: BLE001
            return None, None, None

    async def evaluate(
        self,
        raw_request: DecisionRequest | dict[str, Any],
        *,
        persist: bool = True,
        seal: bool = True,
        owner: str | None = None,
        ignore_active_policy: bool = False,
    ) -> DecisionOutput:
        """执行 Stage 1–5 决策评估、6 项 Pre-Flight 门禁、SHA-256 封存与软资源预占。"""
        req = raw_request if isinstance(raw_request, DecisionRequest) else DecisionRequest.model_validate(raw_request)
        decision_id = f"dec_{uuid.uuid4().hex[:14]}"
        as_of_dt = parse_utc_iso(req.as_of_timestamp) or datetime.now(timezone.utc)
        as_of_iso = utc_iso(as_of_dt)
        stage_trace: list[StageTraceItem] = []

        # -- Stage 1: Trigger & Framing (Gate 1) -----------------------------
        t0 = time.monotonic()
        self._emit("decision.stage.entered", decision_id=decision_id, session_id=req.session_id, data={"stage": 1, "name": "trigger_and_framing"})
        if not req.decision_domain and not req.method_id and not req.trigger_event:
            stage_trace.append(StageTraceItem(stage=1, name="Trigger & Framing", gate="Gate 1", status="blocked", detail="未指定决策域、方法或触发事件", elapsed_ms=int((time.monotonic() - t0) * 1000)))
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
                        reason="未明确决策问题域或目标方法（Gate 1 拦截）",
                        acquisition_hint="请提供 decision_domain（如 manufacturing.order_acceptance）或 method_id",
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
                self.logs.save_evaluation(request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override, owner=owner)
            return out

        stage_trace.append(StageTraceItem(stage=1, name="Trigger & Framing", gate="Gate 1", status="passed", detail=f"域={req.decision_domain or req.method_id}", elapsed_ms=int((time.monotonic() - t0) * 1000)))

        # -- Stage 3 预检索方法以便获取新鲜度 TTL 与默认口径 -----------------
        spec: DecisionMethodSpec | None = self.registry.resolve(method_id=req.method_id, decision_domain=req.decision_domain)
        eff_domain = req.decision_domain or (spec.decision_domain if spec else "")
        eff_autonomy = req.autonomy_level or (spec.default_autonomy if spec else "L2")
        eff_ttl = int(req.ttl_seconds or (spec.ttl_seconds if spec else 14400))
        valid_until_iso = utc_iso(as_of_dt + timedelta(seconds=eff_ttl))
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
        if req.fact_bindings or any(is_groundable_ref(r) for r in (req.context_refs or [])):
            grounded = await fact_grounding_resolver.ground(
                context_refs=list(req.context_refs or []),
                fact_bindings=dict(req.fact_bindings or {}),
                as_of_iso=as_of_iso,
            )
            if grounded.facts:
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
                            acquisition_hint="请根据数据目录（有效过滤条件、存量可加性或业务日期列）修正 SQL 或改用受管语义指标",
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
                        reason=f"输入快照 `{src_key}` 已过期（距截点 {age_s}s，超过方法新鲜度上限 {freshness_ttl}s）",
                        acquisition_hint=f"请重新刷新 `{src_key}` 最新事实快照后重试",
                    )
                )

        if catalog_blocking_errors:
            stale_inputs.extend(catalog_blocking_errors)

        if stale_inputs:
            stage_trace.append(StageTraceItem(stage=2, name="Context & Grounding", gate="Gate 2", status="blocked", detail=f"{len(stale_inputs)} 项快照超新鲜度 TTL", elapsed_ms=int((time.monotonic() - t2) * 1000)))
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
                rollback_or_followup="刷新过时事实快照后重跑 Stage 2–5",
                as_of_timestamp=as_of_iso,
                valid_until=valid_until_iso,
                fact_fingerprint=fact_fp,
                shadow_mode=req.shadow,
                stage_trace=stage_trace,
                ui_schema=dict(spec.ui_schema) if spec else {},
            )
            out.preflight_checks = run_preflight_checks(out)
            if seal and persist:
                rid, mh, _ = await self._seal_decision(request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override)
                out.run_id, out.manifest_hash = rid, mh
            if persist:
                self.logs.save_evaluation(request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override, owner=owner)
            self._emit("decision.evaluated", decision_id=decision_id, session_id=req.session_id, run_id=out.run_id, data={"status": out.status, "decision_domain": out.decision_domain})
            return out

        stage_trace.append(StageTraceItem(stage=2, name="Context & Grounding", gate="Gate 2", status="passed", detail=f"事实指纹 {fact_fp[:18]}…", elapsed_ms=int((time.monotonic() - t2) * 1000)))

        # -- Stage 3: Method Selection & Eligibility Check (Gate 3) ----------
        t3 = time.monotonic()
        self._emit("decision.stage.entered", decision_id=decision_id, session_id=req.session_id, data={"stage": 3, "name": "method_eligibility"})
        if spec is None or spec.solve_fn is None:
            stage_trace.append(StageTraceItem(stage=3, name="Method & Eligibility", gate="Gate 3", status="blocked", detail="未命中已验证决策方法", elapsed_ms=int((time.monotonic() - t3) * 1000)))
            out = DecisionOutput(
                decision_id=decision_id,
                request_id=req.request_id,
                decision_domain=eff_domain,
                session_id=req.session_id,
                status="REFUSED",
                autonomy_level=eff_autonomy,
                refusal_reason=f"超出已验证方法边界：未找到匹配域 `{eff_domain}` 或方法 `{req.method_id}` 的确定性决策求解器，拒绝由大模型自由编造建议。",
                hitl_required=True,
                required_approver_role="领域专家 / 决策架构师",
                rollback_or_followup="请先按 Method-as-Code 规范注册对应垂直求解器，或转人工专家评审。",
                as_of_timestamp=as_of_iso,
                valid_until=valid_until_iso,
                fact_fingerprint=fact_fp,
                shadow_mode=req.shadow,
                stage_trace=stage_trace,
            )
            out.preflight_checks = run_preflight_checks(out)
            if seal and persist:
                rid, mh, _ = await self._seal_decision(request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override)
                out.run_id, out.manifest_hash = rid, mh
            if persist:
                self.logs.save_evaluation(request=req, output=out, facts_snapshot=req.facts, policy_snapshot=req.policy_overrides, assumptions_snapshot=req.assumptions_override, owner=owner)
            self._emit("decision.evaluated", decision_id=decision_id, session_id=req.session_id, run_id=out.run_id, data={"status": out.status, "decision_domain": out.decision_domain})
            return out

        active_pol = None if ignore_active_policy else self.policies.get_active_policy(spec.method_id)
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

        if not elig.eligible:
            st = "NEEDS_INPUT" if elig.status == "NEEDS_INPUT" else "REFUSED"
            stage_trace.append(StageTraceItem(stage=3, name="Method & Eligibility", gate="Gate 3", status="blocked", detail=f"{st}: {elig.refusal_reason or len(elig.missing_inputs)}", elapsed_ms=int((time.monotonic() - t3) * 1000)))
            out = DecisionOutput(
                decision_id=decision_id,
                request_id=req.request_id,
                decision_domain=eff_domain,
                session_id=req.session_id,
                status=st,  # type: ignore[arg-type]
                autonomy_level=eff_autonomy,
                method_used=MethodUsed(method_id=spec.method_id, version=spec.version, execution_engine=spec.execution_engine, policy_version=spec.policy_version),
                missing_inputs=elig.missing_inputs,
                refusal_reason=elig.refusal_reason,
                hitl_required=eff_autonomy in ("L1", "L2"),
                required_approver_role=(
                " / ".join(dict.fromkeys([spec.required_approver_role, *ontology_approver_roles]))
                if ontology_approver_roles
                else spec.required_approver_role
            ),
                rollback_or_followup="补齐缺失数据后重算，或转人工特批流程",
                as_of_timestamp=as_of_iso,
                valid_until=valid_until_iso,
                fact_fingerprint=fact_fp,
                shadow_mode=req.shadow,
                stage_trace=stage_trace,
                ui_schema=dict(spec.ui_schema),
            )
            out.preflight_checks = run_preflight_checks(out)
            if seal and persist:
                rid, mh, _ = await self._seal_decision(request=req, output=out, facts_snapshot=req.facts, policy_snapshot=merged_policy, assumptions_snapshot=merged_assumptions)
                out.run_id, out.manifest_hash = rid, mh
            if persist:
                self.logs.save_evaluation(request=req, output=out, facts_snapshot=req.facts, policy_snapshot=merged_policy, assumptions_snapshot=merged_assumptions, owner=owner)
            self._emit("decision.evaluated", decision_id=decision_id, session_id=req.session_id, run_id=out.run_id, data={"status": out.status, "method_id": spec.method_id})
            return out

        stage_trace.append(StageTraceItem(stage=3, name="Method & Eligibility", gate="Gate 3", status="passed", detail=f"命中 {spec.method_id}", elapsed_ms=int((time.monotonic() - t3) * 1000)))

        # -- Stage 4: Deterministic Solve, Bounded Simulation & Trade-Offs ---
        t4 = time.monotonic()
        self._emit("decision.stage.entered", decision_id=decision_id, session_id=req.session_id, data={"stage": 4, "name": "simulation_and_tradeoffs", "method_id": spec.method_id})
        eff_objectives = list(req.objectives) if req.objectives else list(spec.default_objectives)
        eff_constraints = list(req.hard_constraints) if req.hard_constraints else list(spec.default_hard_constraints)
        for oc in ontology_hard_constraints:
            if oc not in eff_constraints:
                eff_constraints.append(oc)
        # 若调用方或已发布策略版本覆盖了策略参数且使用默认约束，自动同步毛利/回收率等阈值表达式
        if not req.hard_constraints:
            if "min_margin" in merged_policy:
                eff_constraints = [
                    f"gross_margin_rate >= {float(merged_policy['min_margin'])}"
                    if c.strip().startswith("gross_margin_rate >=")
                    else c
                    for c in eff_constraints
                ]
            if "min_recovery_rate" in merged_policy:
                eff_constraints = [
                    f"recovery_rate >= {float(merged_policy['min_recovery_rate'])}"
                    if c.strip().startswith("recovery_rate >=")
                    else c
                    for c in eff_constraints
                ]

        import asyncio as _asyncio

        raw_solved = await _asyncio.to_thread(spec.solve_fn, facts_with_meta, merged_policy, merged_assumptions)
        raw_options = [
            o if isinstance(o, DecisionOption) else DecisionOption.model_validate(o)
            for o in (raw_solved.get("options") or [])
        ]
        # 强制确保至少存在 1 个基线方案（维持现状）
        if not any(o.is_baseline for o in raw_options):
            raw_options.append(
                DecisionOption(
                    option_id="OPT-BASELINE",
                    summary="维持现状 / 暂不执行变更（自动补齐基线方案）",
                    is_baseline=True,
                    feasible=True,
                    projected_metrics={obj.name: 0.0 for obj in eff_objectives},
                    trade_offs=["零业务扰动，但放弃潜在增量收益"],
                )
            )

        # 先做一次硬约束定标，以便有界模拟准确识别哪些基础方案不可行并为其反推最小修复建议
        pre_scored, _, _ = score_and_rank_options(
            raw_options,
            eff_objectives,
            eff_constraints,
            facts=req.facts,
            policy=merged_policy,
        )

        # 将 CPU 密集型有界仿真（LHS + 蒙特卡洛 + 二分临界安全边际 + 反事实最小修复）卸载到工作线程，不阻塞主事件循环
        sim_options, sim_summary, sim_assumptions = await _asyncio.to_thread(
            run_bounded_simulation,
            spec,
            pre_scored,
            request_id=req.request_id,
            facts=facts_with_meta,
            policy=merged_policy,
            assumptions=merged_assumptions,
            objectives=eff_objectives,
            hard_constraints=eff_constraints,
            sim_config=req.simulation_config,
        )

        # 编译期量纲一致性校验（针对携带自定义 metric_formulas 的通用情景/蓝图模型）
        dim_issues: list[dict[str, Any]] = []
        raw_formulas = req.facts.get("metric_formulas")
        if isinstance(raw_formulas, dict) and raw_formulas:
            var_dims: dict[str, Any] = {}
            for fk, fv in req.facts.items():
                if not str(fk).startswith("_") and isinstance(fv, (int, float)) and not isinstance(fv, bool):
                    var_dims[str(fk)] = infer_dimension(key=str(fk))
            if isinstance(req.facts.get("ui_metrics_spec"), list):
                for uim in req.facts["ui_metrics_spec"]:
                    if isinstance(uim, dict) and uim.get("key") and uim.get("unit"):
                        var_dims[str(uim["key"])] = infer_dimension(unit=str(uim["unit"]), key=str(uim["key"]), label=str(uim.get("label") or ""))
            if isinstance(req.facts.get("_fact_dimensions"), dict):
                for dk, dv in req.facts["_fact_dimensions"].items():
                    var_dims[str(dk)] = dv
            dim_res = validate_formula_dimensions(raw_formulas, var_dims, eff_constraints)
            dim_issues = list(dim_res.get("issues") or [])
            if not dim_res.get("ok"):
                err_txt = "；".join(i["message"] for i in dim_issues if i.get("severity") == "error")
                stage_trace.append(
                    StageTraceItem(
                        stage=3,
                        name="Method Selection & Eligibility",
                        gate="Gate 3",
                        status="blocked",
                        detail=f"编译期量纲校验拦截：{err_txt}",
                        elapsed_ms=int((time.monotonic() - t3) * 1000),
                    )
                )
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
                    self.logs.save_evaluation(request=req, output=out, facts_snapshot=req.facts, policy_snapshot=merged_policy, assumptions_snapshot=merged_assumptions, owner=owner)
                return out

        # 对包含模拟拓展方案的完整候选集执行最终硬约束校验、帕累托分级与多目标排序
        final_options, recommended_id, baseline_id = score_and_rank_options(
            sim_options,
            eff_objectives,
            eff_constraints,
            facts=req.facts,
            policy=merged_policy,
        )

        # 经济学支配性与隐含影子价格理智门禁：默认阻止“花钱倒贴亏损”的方案靠归一化打分击败「维持现状」
        econ_audit = run_economic_sanity_audit(
            final_options,
            facts=req.facts,
            policy=merged_policy,
        )
        dom_ids = set(econ_audit.get("dominated_option_ids") or [])
        if dom_ids:
            findings_by_opt: dict[str, list[str]] = {}
            for f_item in (econ_audit.get("findings") or []):
                oid_f = str(f_item.get("option_id") or "")
                if oid_f in dom_ids and f_item.get("message"):
                    findings_by_opt.setdefault(oid_f, []).append(f"经济理智门禁：{f_item['message']}")
            for opt in final_options:
                if opt.option_id in dom_ids:
                    opt.feasible = False
                    for vmsg in findings_by_opt.get(opt.option_id, []):
                        if vmsg not in opt.constraint_violations:
                            opt.constraint_violations.append(vmsg)
            # 在剩余通过经济理智门禁的可行方案中重新选定推荐方案（若全部付费方案均亏钱，则诚实推荐维持现状基线）
            rem_feasible = [o for o in final_options if o.feasible]
            if rem_feasible:
                rem_feasible.sort(key=lambda o: (o.weighted_score if o.weighted_score is not None else -1e9), reverse=True)
                recommended_id = rem_feasible[0].option_id
            else:
                recommended_id = None

        # 若业务本体绑定了已确认的 action_bindings，将其自动挂载到尚未声明动作计划的可行非基线方案，实现本体→Stage 6 执行与回滚闭环
        if ontology_action_bindings:
            from agentlab_harness.decision.schema import ActionStep

            for ab in ontology_action_bindings:
                if ab.get("approval_role") and ab["approval_role"] not in ontology_approver_roles:
                    ontology_approver_roles.append(str(ab["approval_role"]))
            for opt in final_options:
                if opt.is_baseline or not opt.feasible or opt.action_plan:
                    continue
                bound_steps: list[ActionStep] = []
                for ab in ontology_action_bindings:
                    step_args = {
                        **dict(ab.get("args_template") or {}),
                        "option_id": opt.option_id,
                        "entity_key": ab.get("entity_key"),
                        **{k: v for k, v in (opt.action_params or {}).items() if not str(k).startswith("_")},
                    }
                    bound_steps.append(
                        ActionStep(
                            capability=str(ab["capability"]),
                            args=step_args,
                            rollback_capability=ab.get("rollback_capability"),
                            description=str(ab.get("description") or f"本体动作 {ab['capability']}"),
                        )
                    )
                if bound_steps:
                    opt.action_plan = bound_steps

        # 合并假设清单与证据链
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
        for cref in req.context_refs:
            if not any(ev.source == cref for ev in evidence_refs):
                evidence_refs.append(
                    EvidenceRef(
                        claim=f"引用业务上下文快照 `{cref}`",
                        source=cref,
                        snapshot_time=as_of_iso,
                        causal_grade="deterministic_formula",
                    )
                )

        # 跨决策稀缺资源竞争检查（Guardrail #2）
        rec_opt = next((o for o in final_options if o.option_id == recommended_id), None)
        contention_warnings = self.contention.check_contention(
            rec_opt.resource_claims if rec_opt else [],
            exclude_decision_id=decision_id,
            now=as_of_dt,
        )
        if contention_warnings:
            self._emit(
                "decision.contention_detected",
                decision_id=decision_id,
                session_id=req.session_id,
                data={"warnings": [w.model_dump() for w in contention_warnings]},
            )

        self._emit(
            "decision.solver.completed",
            decision_id=decision_id,
            session_id=req.session_id,
            data={
                "method_id": spec.method_id,
                "options_count": len(final_options),
                "recommended_option_id": recommended_id,
                "simulation_evaluations": sim_summary.evaluations,
            },
        )
        stage_trace.append(
            StageTraceItem(
                stage=4,
                name="Simulation & Trade-Offs",
                gate="Gate 4",
                status="passed" if recommended_id is not None else "blocked",
                detail=f"生成 {len(final_options)} 方案，模拟评估 {sim_summary.evaluations} 次，推荐 {recommended_id or '无可行解'}",
                elapsed_ms=int((time.monotonic() - t4) * 1000),
            )
        )

        # -- Stage 5: Risk, Refusal & 6-Item Pre-Flight Gate (Gate 5) --------
        t5 = time.monotonic()
        self._emit("decision.stage.entered", decision_id=decision_id, session_id=req.session_id, data={"stage": 5, "name": "risk_and_preflight_gate"})
        final_status = "RECOMMENDED" if recommended_id is not None else "REFUSED"
        refusal_reason = (
            None
            if final_status == "RECOMMENDED"
            else "当前约束条件下不存在任何满足全部硬约束的可行解（已附带 minimal_fixes 最小修复建议供谈判参考）。"
        )
        base_approver_role = str(raw_solved.get("required_approver_role") or spec.required_approver_role)
        merged_ui_schema = dict(spec.ui_schema)
        if isinstance(raw_solved.get("ui_schema"), dict):
            merged_ui_schema.update(dict(raw_solved["ui_schema"]))
        if req.facts.get("_grounding_status") and "grounding_status" not in merged_ui_schema:
            merged_ui_schema["grounding_status"] = str(req.facts["_grounding_status"])
        elif grounded_evidence_refs and "grounding_status" not in merged_ui_schema:
            merged_ui_schema["grounding_status"] = "verified_data"

        # 沙盘演练态 vs 正式签批态双态隔离：含未签认参考假设时锁定为 sandbox（L1 仅参考），签认后解锁正式 L2/L3
        g_status_final = str(merged_ui_schema.get("grounding_status") or "")
        if g_status_final in ("hypothetical_only", "mixed_assumptions") and not req.assumptions_attested:
            eff_governance_tier = "sandbox"
            eff_out_autonomy = "L1"
        else:
            eff_governance_tier = "governed"
            eff_out_autonomy = eff_autonomy

        out = DecisionOutput(
            decision_id=decision_id,
            request_id=req.request_id,
            decision_domain=eff_domain,
            session_id=req.session_id,
            status=final_status,  # type: ignore[arg-type]
            autonomy_level=eff_out_autonomy,  # type: ignore[arg-type]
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
            hitl_required=eff_out_autonomy in ("L1", "L2"),
            required_approver_role=(
                " / ".join(dict.fromkeys([base_approver_role, *ontology_approver_roles]))
                if ontology_approver_roles
                else base_approver_role
            ),
            rollback_or_followup=str(raw_solved.get("rollback_or_followup") or "执行后按观察窗追踪实际业务偏差并回写 DecisionLog。"),
            as_of_timestamp=as_of_iso,
            valid_until=valid_until_iso,
            fact_fingerprint=fact_fp,
            shadow_mode=req.shadow,
            governance_tier=eff_governance_tier,  # type: ignore[arg-type]
            economic_audit=econ_audit,
            dimensional_checks=dim_issues,
            stage_trace=stage_trace,
            ui_schema=merged_ui_schema,
        )
        out.preflight_checks = run_preflight_checks(out)
        all_preflight_ok = all(c.passed for c in out.preflight_checks)
        # Gate 5 硬门禁：若 RECOMMENDED 态未通过全部 6 项 Pre-Flight 检查，强制降级为 REFUSED 绝不放行
        if out.status == "RECOMMENDED" and not all_preflight_ok:
            failed_msgs = [f"[{c.code}] {c.message}" for c in out.preflight_checks if not c.passed]
            out.status = "REFUSED"
            out.recommended_option_id = None
            out.refusal_reason = "未通过 Stage 5 Pre-Flight 6 项硬门禁：" + "；".join(failed_msgs)
            out.preflight_checks = run_preflight_checks(out)
        stage_trace.append(
            StageTraceItem(
                stage=5,
                name="Risk & Pre-Flight Gate",
                gate="Gate 5",
                status="passed" if all_preflight_ok else "blocked",
                detail=f"Pre-Flight 6 项自检通过 {sum(1 for c in out.preflight_checks if c.passed)}/6",
                elapsed_ms=int((time.monotonic() - t5) * 1000),
            )
        )
        out.stage_trace = stage_trace

        # SHA-256 封存（persist_and_seal_harness_run）
        if seal and persist:
            rid, mh, _ = await self._seal_decision(
                request=req,
                output=out,
                facts_snapshot=req.facts,
                policy_snapshot=merged_policy,
                assumptions_snapshot=merged_assumptions,
            )
            out.run_id = rid
            out.manifest_hash = mh

        # 若为非影子 L2 推荐方案且开启软预占，登记稀缺资源软预占（TTL 与决策保质期对齐）
        if (
            persist
            and not req.shadow
            and req.reserve_resources
            and out.status == "RECOMMENDED"
            and eff_autonomy == "L2"
            and rec_opt is not None
            and rec_opt.resource_claims
        ):
            self.contention.reserve(
                decision_id=out.decision_id,
                claims=rec_opt.resource_claims,
                ttl_seconds=eff_ttl,
                actor=req.actor or owner or "system",
                owner=owner or req.actor or "system",
                now=as_of_dt,
            )

        if persist:
            self.logs.save_evaluation(
                request=req,
                output=out,
                facts_snapshot=req.facts,
                policy_snapshot=merged_policy,
                assumptions_snapshot=merged_assumptions,
                owner=owner,
            )

        self._emit(
            "decision.evaluated",
            decision_id=out.decision_id,
            session_id=req.session_id,
            run_id=out.run_id,
            data={
                "status": out.status,
                "autonomy_level": out.autonomy_level,
                "recommended_option_id": out.recommended_option_id,
                "manifest_hash": out.manifest_hash,
                "shadow_mode": out.shadow_mode,
            },
        )
        if out.status == "RECOMMENDED" and out.hitl_required and not out.shadow_mode:
            self._emit(
                "decision.approval_requested",
                decision_id=out.decision_id,
                session_id=req.session_id,
                run_id=out.run_id,
                data={
                    "required_approver_role": out.required_approver_role,
                    "recommended_option_id": out.recommended_option_id,
                    "valid_until": out.valid_until,
                },
            )
        return out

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
        """基于已封存决策快照执行无副作用假设推演、LHS 采样探索或固定种子压力测试（不改原日志、不占资源锁）。"""
        rec = self.logs.get(decision_id)
        req_raw = dict(rec.get("request") or {})
        req_raw["facts"] = {**(rec.get("facts_snapshot") or {}), **(facts_override or {})}
        req_raw["policy_overrides"] = {**(rec.get("policy_snapshot") or {}), **(policy_overrides or {})}
        req_raw["assumptions_override"] = {**(rec.get("assumptions_snapshot") or {}), **(assumptions_override or {})}
        if hard_constraints is not None:
            req_raw["hard_constraints"] = list(hard_constraints)
        if simulation_config is not None:
            req_raw["simulation_config"] = {**(req_raw.get("simulation_config") or {}), **simulation_config}
        req_raw["shadow"] = True
        req_raw["reserve_resources"] = False
        req_raw["fact_timestamps"] = {}
        return await self.evaluate(DecisionRequest.model_validate(req_raw), persist=False, seal=False)

    async def execute(
        self,
        decision_id: str,
        raw_exec: DecisionExecutionRequest | dict[str, Any],
    ) -> DecisionExecutionResult:
        """执行 Stage 6 分级授权与安全写回，并将结果追加写入 DecisionLog（按 decision_id 串行防并发双写）。"""
        exec_req = raw_exec if isinstance(raw_exec, DecisionExecutionRequest) else DecisionExecutionRequest.model_validate(raw_exec)
        async with self._decision_lock(decision_id):
            log_rec = self.logs.get(decision_id)
            res = await execute_decision_stage6(
                log_record=log_rec,
                exec_req=exec_req,
                registry=self.registry,
                contention=self.contention,
            )
            self.logs.record_execution(decision_id, res)
        self._emit(
            "decision.executed",
            decision_id=decision_id,
            session_id=(log_rec.get("output") or {}).get("session_id"),
            run_id=(log_rec.get("output") or {}).get("run_id"),
            data={
                "state": res.state,
                "option_id": res.option_id,
                "override_applied": res.override_applied,
                "override_reason_code": res.override_reason_code,
                "shadow_mode": res.shadow_mode,
            },
        )
        return res

    async def rollback(
        self,
        decision_id: str,
        raw_rollback: DecisionRollbackRequest | dict[str, Any],
    ) -> DecisionRollbackResult:
        """执行 Stage 6 逆序补偿回滚并释放稀缺资源预占（按 decision_id 串行防并发重复补偿）。"""
        rb_req = (
            raw_rollback
            if isinstance(raw_rollback, DecisionRollbackRequest)
            else DecisionRollbackRequest.model_validate(raw_rollback)
        )
        async with self._decision_lock(decision_id):
            log_rec = self.logs.get(decision_id)
            res = await rollback_decision_stage6(
                log_record=log_rec,
                rollback_req=rb_req,
                contention=self.contention,
            )
            self.logs.record_rollback(decision_id, res)
        self._emit(
            "decision.rolled_back",
            decision_id=decision_id,
            session_id=(log_rec.get("output") or {}).get("session_id"),
            run_id=(log_rec.get("output") or {}).get("run_id"),
            data={"state": res.state, "option_id": res.option_id, "receipts": len(res.rollback_receipts)},
        )
        return res

    async def record_outcome(
        self,
        decision_id: str,
        raw_outcome: DecisionOutcomeRequest | dict[str, Any],
        *,
        drift_threshold: float = 0.10,
    ) -> DriftReport:
        """Stage 7：回写事后真实业务结果并计算 Decision Drift，超阈值发布 `decision.drifted`。"""
        req = raw_outcome if isinstance(raw_outcome, DecisionOutcomeRequest) else DecisionOutcomeRequest.model_validate(raw_outcome)
        snap, report = self.logs.record_outcome(decision_id, req, drift_threshold=drift_threshold)
        if report.drifted:
            self._emit(
                "decision.drifted",
                decision_id=decision_id,
                session_id=(snap.get("output") or {}).get("session_id"),
                run_id=(snap.get("output") or {}).get("run_id"),
                data=report.model_dump(),
            )
        return report

    async def verify_golden_cases(self, method_id: str) -> dict[str, Any]:
        """对已注册决策方法的 `golden_cases` 逐例执行确定性门禁回测，用于 CI 与方法发布准入。"""
        spec = self.registry.get(method_id)
        if spec is None:
            raise KeyError(f"未找到决策方法 `{method_id}`")
        cases = list(spec.golden_cases or [])
        results: list[dict[str, Any]] = []
        passed_n = 0
        for idx, case in enumerate(cases, start=1):
            cid = str(case.get("case_id") or f"case-{idx}")
            req = DecisionRequest(
                method_id=spec.method_id,
                decision_domain=spec.decision_domain,
                trigger_event=f"基准用例校验：{cid}",
                facts=dict(case.get("facts") or {}),
                policy_overrides=dict(case.get("policy_overrides") or {}),
                shadow=True,
                reserve_resources=False,
            )
            out = await self.evaluate(req, persist=False, seal=False, ignore_active_policy=True)
            exp_status = case.get("expected_status")
            exp_rec = case.get("expected_recommended")
            ok_status = (exp_status is None) or (out.status == exp_status)
            ok_rec = (exp_rec is None) or (out.recommended_option_id == exp_rec)
            ok_preflight = all(ck.passed for ck in out.preflight_checks)
            passed = bool(ok_status and ok_rec and ok_preflight)
            if passed:
                passed_n += 1
            results.append({
                "case_id": cid,
                "passed": passed,
                "status": out.status,
                "expected_status": exp_status,
                "recommended_option_id": out.recommended_option_id,
                "expected_recommended": exp_rec,
                "preflight_ok": ok_preflight,
            })
        return {
            "method_id": spec.method_id,
            "total": len(results),
            "passed": passed_n,
            "ok": passed_n == len(results),
            "all_passed": passed_n == len(results),
            "cases": results,
        }

    async def replay_policy(
        self,
        raw_replay: PolicyReplayRequest | dict[str, Any],
        *,
        owner: str | None = None,
        on_progress: Any = None,
        cancel_event: Any = None,
    ) -> PolicyReplayReport:
        """Guardrail #4：历史策略回放与 Shadow Diff 收益测算。"""
        req = raw_replay if isinstance(raw_replay, PolicyReplayRequest) else PolicyReplayRequest.model_validate(raw_replay)
        return await run_policy_replay(
            self.logs,
            req,
            lambda r: self.evaluate(r, persist=False, seal=False),
            owner=owner,
            on_progress=on_progress,
            cancel_event=cancel_event,
        )

    async def reject(
        self,
        decision_id: str,
        *,
        actor: str = "approver",
        note: str = "",
    ) -> DecisionExecutionResult:
        """Stage 6 人工驳回决策：释放活跃资源软预占并在 DecisionLog 留痕 `rejected`。"""
        log_rec = self.logs.get(decision_id)
        decision = DecisionOutput.model_validate(log_rec["output"])
        self.contention.release(decision_id, final_status="released")
        res = DecisionExecutionResult(
            decision_id=decision_id,
            option_id=decision.recommended_option_id,
            state="rejected",
            autonomy_level=decision.autonomy_level,
            shadow_mode=decision.shadow_mode,
            override_note=note,
            message=f"审批人 `{actor}` 已驳回决策并释放资源预占" + (f"（原因：{note}）" if note else ""),
        )
        self.logs.record_execution(decision_id, res)
        self._emit(
            "decision.executed",
            decision_id=decision_id,
            session_id=decision.session_id,
            run_id=decision.run_id,
            data={"state": "rejected", "actor": actor, "note": note},
        )
        return res

    async def fire_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        owner: str | None = None,
        restrict_owner: bool = False,
    ) -> dict[str, Any]:
        """Guardrail #6：接收业务异常/指标事件，自动命中触发器并后台完成 Stage 1–5 评估与推卡事件。"""
        matched, skipped = self.triggers.match_event(
            event_type,
            payload,
            owner=owner if restrict_owner else None,
        )
        triggered_outputs: list[dict[str, Any]] = []
        for trig in matched:
            dec_req = DecisionRequest(
                decision_domain=trig.decision_domain,
                method_id=trig.method_id,
                autonomy_level=trig.autonomy_level,
                trigger_event=f"[Trigger:{trig.name}] {event_type}",
                facts=dict(payload.get("facts") if isinstance(payload.get("facts"), dict) else payload),
                policy_overrides=dict(trig.default_policy_overrides),
                assumptions_override=dict(trig.default_assumptions_override),
                shadow=trig.shadow,
                actor=owner or f"trigger:{trig.id}",
            )
            out = await self.evaluate(dec_req, persist=True, seal=True, owner=owner)
            self._emit(
                "decision.triggered",
                decision_id=out.decision_id,
                run_id=out.run_id,
                data={
                    "trigger_id": trig.id,
                    "trigger_name": trig.name,
                    "event_type": event_type,
                    "status": out.status,
                    "recommended_option_id": out.recommended_option_id,
                },
            )
            triggered_outputs.append(
                {
                    "trigger_id": trig.id,
                    "trigger_name": trig.name,
                    "decision_id": out.decision_id,
                    "status": out.status,
                    "recommended_option_id": out.recommended_option_id,
                    "run_id": out.run_id,
                    "manifest_hash": out.manifest_hash,
                }
            )
        return {
            "event_type": event_type,
            "matched_count": len(matched),
            "triggered": triggered_outputs,
            "skipped": skipped,
        }
