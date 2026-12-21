"""决策内核 FastAPI 路由工厂（`build_router`，纯内核零 `app.*` 依赖）。

无论挂载在 AgentLab 主平台（`/api`）还是外部独立服务（`create_harness_app`），
均只需传入 `ports_factory: Callable[[], DecisionPorts]` 即可获得完整的 12 组决策接口：
- 统一入口：`POST /decisions/intake`、`GET /decisions/context`
- 路径 A 工作表：`/decisions/worksheets` CRUD + `/evaluate` + `/promote`
- 受管模型库：`/decision-models` CRUD + `/publish`
- 路径 B 受管决策：`/decisions` 评估/列表/详情 + `/submit-approval` + `/outcome`
- 实验性扩展：仅在 `experimental=True`（或 `AGENTLAB_DECISION_EXPERIMENTAL=1`）时挂载。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from agentlab_harness.decision.approval import ExampleFactsApprovalError, harvest_due_outcomes

from agentlab_harness.decision.calibration import (
    DEFAULT_MIN_OUTCOME_SAMPLES,
    build_calibrated_draft_model,
    generate_calibration_proposals,
    run_policy_replay,
)
from agentlab_harness.decision.constraints import ConstraintSyntaxError, validate_expression_ast
from agentlab_harness.decision.engine import get_active_decision_engine
from agentlab_harness.decision.experimental import is_experimental_enabled
from agentlab_harness.decision.explore import (
    create_worksheet,
    evaluate_worksheet,
    promote_worksheet_to_model,
    rebuild_worksheet,
    simulate_worksheet,
    suggest_worksheet_promotion,
)
from agentlab_harness.decision.governed import (
    GovernedDecisionEngine,
    MAX_GOVERNED_BG_MC_TRIALS,
    MAX_GOVERNED_MC_TRIALS,
)
from agentlab_harness.decision.grounding_turn import prefill_model_facts_from_turn
from agentlab_harness.decision.intake import run_intake
from agentlab_harness.decision.model import (
    DecisionModel,
    OptionDef,
    Parameter,
    RankingMode,
    UiMetricSpec,
    Worksheet,
    WorksheetObjective,
)
from agentlab_harness.decision.models.builtin import get_builtin_model, list_builtin_models
from agentlab_harness.decision.optimize import (
    OptimizationDraft,
    draft_and_solve_optimization,
    optimization_draft_to_model,
    solve_optimization_draft,
)
from agentlab_harness.decision.pilot import (
    PilotCompleteRequest,
    PilotDesignRequest,
    apply_pilot_completion,
    design_pilot_experiment,
)
from agentlab_harness.decision.ports import DecisionPorts
from agentlab_harness.decision.schema import (
    DecisionExecutionRequest,
    DecisionOutcomeRequest,
    DecisionRequest,
    DecisionRollbackRequest,
    PolicyReplayRequest,
    parse_utc_iso,
    utc_iso,
)
from agentlab_harness.decision.semantics import infer_dimension, validate_formula_dimensions


def _owner_from_principal(principal: Any) -> tuple[str | None, bool, bool]:
    """从宿主注入的 principal 对象解析 `(owner_key, is_restricted, is_builder)`。"""
    if principal is None:
        return None, False, True
    if isinstance(principal, str):
        return principal, False, True
    kind = str(getattr(principal, "kind", "") or "")
    role = str(getattr(principal, "role", "") or "")
    name = str(getattr(principal, "name", "") or getattr(principal, "username", "") or getattr(principal, "id", "") or "").strip()
    is_restricted = kind == "key" or (role not in ("", "admin", "builder") and bool(name))
    is_builder = role in ("", "admin", "builder") or kind == "key"
    return (name or None), is_restricted, is_builder


def _bump_patch_version(ver: str) -> str:
    parts = [p for p in str(ver or "1.0.0").split(".")]
    nums: list[int] = []
    for p in parts[:3]:
        digits = "".join(ch for ch in p if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    nums[2] += 1
    return ".".join(str(x) for x in nums)


def _validate_model_formulas(model: DecisionModel) -> None:
    for mk, expr in (model.formulas or {}).items():
        try:
            validate_expression_ast(str(expr))
        except ConstraintSyntaxError as exc:
            raise HTTPException(status_code=422, detail=f"模型公式 `{mk}` 语法或安全性校验未通过：{exc}") from exc
    for c in (model.hard_constraints or []):
        try:
            validate_expression_ast(str(c))
        except ConstraintSyntaxError as exc:
            raise HTTPException(status_code=422, detail=f"模型硬约束 `{c}` 校验未通过：{exc}") from exc
    for g in (model.l3_guardrails or []):
        try:
            validate_expression_ast(str(g))
        except ConstraintSyntaxError as exc:
            raise HTTPException(status_code=422, detail=f"模型 L3 护栏 `{g}` 校验未通过：{exc}") from exc
    if model.formulas:
        var_dims = {f.key: f.resolved_dimension() for f in model.facts}
        for opt_def in model.options:
            for lk in opt_def.levers:
                lm = opt_def.lever_meta.get(lk) or {}
                var_dims.setdefault(lk, infer_dimension(unit=lm.get("unit"), key=lk, label=lm.get("label")))
        dim_res = validate_formula_dimensions(model.formulas, var_dims, list(model.hard_constraints))
        if not dim_res["ok"]:
            msg = "；".join(i["message"] for i in dim_res["issues"] if i.get("severity") == "error")
            raise HTTPException(status_code=422, detail=f"模型量纲校验未通过：{msg}")


# ---------------------------------------------------------------------------
# 请求体契约
# ---------------------------------------------------------------------------


class IntakeBody(BaseModel):
    problem: str = ""
    turn_id: str | None = None
    use_llm: bool = True


def _report_job_progress(ctx: Any, pct: int, phase: str, *, meta: dict[str, Any] | None = None) -> None:
    if not hasattr(ctx, "progress"):
        return
    try:
        if meta is not None:
            ctx.progress(phase, progress_pct=pct, meta=meta)
        else:
            ctx.progress(phase, progress_pct=pct)
    except TypeError:
        try:
            ctx.progress(phase, progress_pct=pct)
        except TypeError:
            ctx.progress(pct, phase)


class PrefillTurnBody(BaseModel):
    model_id: str
    turn_id: str
    use_llm: bool = True


class TableSampleBody(BaseModel):
    datasource: str
    table: str
    limit: int = Field(default=200, ge=1, le=500)


class HarvestOutcomesBody(BaseModel):
    now: str | None = None
    limit: int = Field(default=100, ge=1, le=500)


class OptimizeProblemBody(BaseModel):
    problem: str = ""
    turn_id: str | None = None
    use_llm: bool = True
    draft: OptimizationDraft | None = None


class PromoteOptimizationBody(BaseModel):
    draft: OptimizationDraft
    model_id: str | None = None


class CreateWorksheetBody(BaseModel):
    problem: str = ""
    turn_id: str | None = None
    use_llm: bool = True
    degraded_from_combinatorial: bool = False


class RebuildWorksheetBody(BaseModel):
    use_llm: bool = True


class UpdateWorksheetBody(BaseModel):
    problem: str | None = None
    parameters: list[Parameter] | None = None
    options: list[OptionDef] | None = None
    formulas: dict[str, str] | None = None
    objectives: list[WorksheetObjective] | None = None
    hard_constraints: list[str] | None = None
    ranking_mode: RankingMode | None = None
    outcome_key: str | None = None
    ui_metrics: list[UiMetricSpec] | None = None


class EvaluateWorksheetBody(BaseModel):
    overrides: dict[str, float] = Field(default_factory=dict)
    ranking_mode: RankingMode | None = None
    objective_weights: dict[str, float] | None = None
    objective_directions: dict[str, Literal["maximize", "minimize"]] | None = None


class SimulateWorksheetBody(BaseModel):
    trials: int = Field(default=10000, ge=100, le=200000)
    seed: int = 42
    distributions: dict[str, dict[str, Any]] | None = None
    overrides: dict[str, float] = Field(default_factory=dict)
    ranking_mode: RankingMode | None = None
    objective_weights: dict[str, float] | None = None
    objective_directions: dict[str, Literal["maximize", "minimize"]] | None = None


class SuggestPromotionBody(BaseModel):
    use_llm: bool = True


class PromoteWorksheetBody(BaseModel):
    model_id: str | None = None
    title: str | None = None
    industry: str = "企业自定义"
    approver_role: str = "业务负责人审批"
    fact_bindings: dict[str, str] = Field(default_factory=dict)
    hard_constraints: list[str] = Field(default_factory=list)


class SubmitApprovalBody(BaseModel):
    option_id: str | None = None
    actor: str = "operator"
    override_reason_code: str | None = None
    override_reason_note: str = ""
    approvers: list[dict[str, Any]] = Field(default_factory=list)
    approval_policy: dict[str, Any] | None = None


class OutcomeBody(BaseModel):
    actual_metrics: dict[str, float]
    observed_at: str | None = None
    notes: str = ""
    actor: str = "operator"
    drift_threshold: float = 0.10


class AcceptCalibrationBody(BaseModel):
    proposal_id: str | None = None
    policy_overrides: dict[str, Any] = Field(default_factory=dict)
    assumptions_override: dict[str, Any] = Field(default_factory=dict)
    note: str = ""


# ---------------------------------------------------------------------------
# 路由工厂
# ---------------------------------------------------------------------------


def build_router(
    ports_factory: Callable[[], DecisionPorts],
    *,
    prefix: str = "",
    experimental: bool | None = None,
    engine_factory: Callable[[DecisionPorts], GovernedDecisionEngine] | None = None,
) -> APIRouter:
    """构建决策子系统核心路由（传入 `prefix="/api"` 时路由模板与全站访问密钥门禁保持一致）。"""
    router = APIRouter(prefix=prefix, tags=["decisions"])

    def _is_exp() -> bool:
        return bool(experimental) if experimental is not None else is_experimental_enabled()

    def _get_engine(ports: DecisionPorts) -> GovernedDecisionEngine:
        if engine_factory is not None:
            return engine_factory(ports)
        active = get_active_decision_engine()
        return GovernedDecisionEngine(registry=active.registry, ports=ports, experimental=_is_exp())

    # 1. 统一入口判断
    @router.post("/decisions/intake")
    async def api_decision_intake(body: IntakeBody) -> dict[str, Any]:
        ports = ports_factory()
        res = await run_intake(
            problem=body.problem,
            turn_id=body.turn_id,
            ports=ports,
            use_llm=body.use_llm,
        )
        return res.model_dump(mode="json")

    @router.get("/decisions/context")
    async def api_decision_context(turn_id: str | None = Query(default=None)) -> dict[str, Any]:
        ports = ports_factory()
        principal = ports.current_principal()
        metrics = [m.model_dump(mode="json") for m in await ports.catalog.list_metrics(principal=principal)]
        entities = [e.model_dump(mode="json") for e in await ports.catalog.list_entities(principal=principal)]
        tables: list[dict[str, str]] = []
        list_tables_fn = getattr(ports.catalog, "list_tables", None)
        if callable(list_tables_fn):
            try:
                tables = list(await list_tables_fn(principal=principal))
            except Exception:  # noqa: BLE001
                tables = []
        turn_ctx = None
        if turn_id:
            try:
                t = await ports.fact_source.describe_turn(turn_id, principal=principal)
                turn_ctx = t.model_dump(mode="json") if t is not None else None
            except Exception:  # noqa: BLE001
                turn_ctx = None
        return {
            "metrics": metrics,
            "entities": entities,
            "tables": tables,
            "turn_context": turn_ctx,
            "experimental_enabled": _is_exp(),
        }

    @router.post("/decisions/prefill-turn")
    async def api_decision_prefill_turn(body: PrefillTurnBody) -> dict[str, Any]:
        """从问数轮次实测快照抽取并映射到指定受管模型的输入项（Wave B1）。"""
        ports = ports_factory()
        raw = await ports.repository.get_model(body.model_id)
        model = DecisionModel.model_validate(raw) if raw is not None else get_builtin_model(body.model_id)
        if model is None:
            raise HTTPException(status_code=404, detail=f"未找到受管决策模型 `{body.model_id}`")
        try:
            return await prefill_model_facts_from_turn(model, body.turn_id, ports=ports, use_llm=body.use_llm)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/decisions/table-sample")
    async def api_decision_table_sample(body: TableSampleBody) -> dict[str, Any]:
        """读取授权数据源物理表的抽样列与行数据（供表格型输入导入，Wave B3）。"""
        ports = ports_factory()
        principal = ports.current_principal()
        sample = await ports.fact_source.sample_table(
            body.datasource,
            body.table,
            limit=body.limit,
            principal=principal,
        )
        if sample is None:
            raise HTTPException(status_code=404, detail=f"数据源 `{body.datasource}` 或数据表 `{body.table}` 不可用或无权读取")
        return sample.model_dump(mode="json")

    @router.post("/decisions/harvest-outcomes")
    async def api_decision_harvest_outcomes(body: HarvestOutcomesBody | None = None) -> dict[str, Any]:
        """扫描已到复盘期的受管决策并按绑定指标自动回填实测结果（Wave E1）。"""
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        eff_body = body or HarvestOutcomesBody()
        ref_now = parse_utc_iso(eff_body.now) if eff_body.now else None
        return await harvest_due_outcomes(
            ports=ports,
            now=ref_now,
            limit=eff_body.limit,
            owner_key=owner if is_restr else None,
            safe_metric_only=is_restr,
        )

    @router.post("/decisions/optimize")
    async def api_decision_optimize(body: OptimizeProblemBody) -> dict[str, Any]:
        """通用 LP/MILP 约束优化起草与确定性求解（Wave F1，默认 L1 仅供参考）。"""
        ports = ports_factory()
        if body.draft is not None:
            try:
                sol = solve_optimization_draft(body.draft)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return {
                "draft": body.draft.model_dump(mode="json"),
                "solution": sol.model_dump(mode="json"),
                "generated_at": utc_iso(),
            }
        try:
            return await draft_and_solve_optimization(
                body.problem,
                turn_id=body.turn_id,
                ports=ports,
                use_llm=body.use_llm,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/decisions/optimize/solve")
    async def api_decision_optimize_solve(draft: OptimizationDraft) -> dict[str, Any]:
        """对用户核对修改后的 LP/MILP 模型执行确定性重算与影子价格求解（Wave F1）。"""
        try:
            sol = solve_optimization_draft(draft)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "draft": draft.model_dump(mode="json"),
            "solution": sol.model_dump(mode="json"),
            "generated_at": utc_iso(),
        }

    @router.post("/decisions/optimize/promote")
    async def api_decision_optimize_promote(body: PromoteOptimizationBody) -> dict[str, Any]:
        """将业务确认后的通用优化草稿保存为受管模型草稿（Wave F1）。"""
        ports = ports_factory()
        owner, _, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可将优化草稿保存为受管模型")
        confirmed_draft = body.draft.model_copy(update={"confirmed": True})
        try:
            sol = solve_optimization_draft(confirmed_draft)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if sol.status != "OPTIMAL":
            raise HTTPException(status_code=422, detail="当前优化模型未求得可行最优解，无法保存为受管模型")
        model = optimization_draft_to_model(confirmed_draft, sol, model_id=body.model_id, actor=owner)
        _validate_model_formulas(model)
        saved = await ports.repository.save_model(model.model_dump(mode="json"))
        return {"model": saved, "solution": sol.model_dump(mode="json")}

    @router.get("/decisions/summary")
    async def api_decision_summary() -> dict[str, Any]:
        """管理概览聚合视图（严格遵循当前主体拥有者隔离，仅做视图聚合不新增 RBAC 角色）。"""
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        eff_owner = owner if is_restr else None

        records = await ports.repository.list_records(owner_key=eff_owner, limit=500)
        worksheets = await ports.repository.list_worksheets(owner_key=eff_owner, limit=80)

        # 建立模型标题索引（内置 + 自定义）
        model_titles: dict[str, str] = {m.model_id: m.title for m in list_builtin_models()}
        try:
            for raw_m in await ports.repository.list_models():
                mid = str(raw_m.get("model_id") or "")
                if mid and raw_m.get("title"):
                    model_titles[mid] = str(raw_m["title"])
        except Exception:  # noqa: BLE001
            pass

        now_month = datetime.now(timezone.utc).strftime("%Y-%m")
        pending_approvals: list[dict[str, Any]] = []
        drifted_decisions: list[dict[str, Any]] = []
        approved_this_month_count = 0
        executed_this_month_count = 0
        per_model: dict[str, dict[str, Any]] = {}

        for rec in records:
            did = str(rec.get("decision_id") or "")
            base_mid = (
                str(rec.get("model_id") or "").split("@", 1)[0]
                or str(rec.get("method_id") or "").split("@", 1)[0]
                or "unknown"
            )
            bucket = per_model.setdefault(
                base_mid,
                {
                    "model_id": base_mid,
                    "title": model_titles.get(base_mid, base_mid),
                    "total_decisions": 0,
                    "executed_count": 0,
                    "override_count": 0,
                    "outcome_count": 0,
                    "drifted_count": 0,
                },
            )
            bucket["total_decisions"] += 1

            approval_status = str(rec.get("approval_status") or "not_submitted")
            exec_state = str(rec.get("execution_state") or "")
            updated_at = str(rec.get("updated_at") or rec.get("created_at") or "")
            created_at = str(rec.get("created_at") or updated_at)

            if approval_status == "pending":
                pending_approvals.append(
                    {
                        "decision_id": did,
                        "trigger_event": str(rec.get("trigger_event") or base_mid),
                        "model_id": base_mid,
                        "model_title": bucket["title"],
                        "chosen_option_id": rec.get("chosen_option_id") or rec.get("recommended_option_id"),
                        "recommended_option_id": rec.get("recommended_option_id"),
                        "autonomy_level": str(rec.get("autonomy_level") or "L2"),
                        "approval_task_id": rec.get("approval_task_id"),
                        "created_at": created_at,
                        "updated_at": updated_at,
                    }
                )

            is_approved = approval_status == "approved"
            if is_approved:
                appr_ts = str(rec.get("approval_resolved_at") or updated_at)
                if appr_ts.startswith(now_month):
                    approved_this_month_count += 1

            is_executed = exec_state in ("approved_and_executed", "approved_and_recorded", "auto_executed_l3")
            if is_executed:
                bucket["executed_count"] += 1
                exec_ts = str(
                    (rec.get("execution") or {}).get("executed_at")
                    or rec.get("approval_resolved_at")
                    or updated_at
                )
                if exec_ts.startswith(now_month):
                    executed_this_month_count += 1
            elif is_approved:
                bucket["executed_count"] += 1

            # 改选率双源统计（与 calibration.py 一致）
            exec_obj = rec.get("execution") or {}
            rec_opt = rec.get("recommended_option_id") or (rec.get("output") or {}).get("recommended_option_id")
            chosen_opt = exec_obj.get("chosen_option_id") or rec.get("chosen_option_id")
            was_override = bool(
                exec_obj.get("override_reason_code")
                or rec.get("override_reason_code")
                or (chosen_opt and rec_opt and str(chosen_opt) != str(rec_opt))
            )
            if was_override and (is_executed or approval_status in ("pending", "approved")):
                bucket["override_count"] += 1

            drift = rec.get("drift_report") or (rec.get("outcome") or {}).get("drift_report")
            if isinstance(drift, dict):
                bucket["outcome_count"] += 1
                if drift.get("drifted"):
                    bucket["drifted_count"] += 1
                    drifted_decisions.append(
                        {
                            "decision_id": did,
                            "trigger_event": str(rec.get("trigger_event") or base_mid),
                            "model_id": base_mid,
                            "model_title": bucket["title"],
                            "max_abs_relative_drift": float(drift.get("max_abs_relative_drift") or 0.0),
                            "updated_at": updated_at,
                        }
                    )

        high_risk_assumptions: list[dict[str, Any]] = []
        for raw_ws in worksheets[:50]:
            if raw_ws.get("build_status") == "failed" or raw_ws.get("template_mode"):
                continue
            try:
                ws_obj = Worksheet.model_validate(raw_ws)
                ev = evaluate_worksheet(ws_obj)
                for item in ev.decisive_assumptions:
                    if isinstance(item, dict):
                        flips = bool(item.get("flips_winner"))
                        grade = item.get("evidence_grade")
                        pkey = str(item.get("param_key") or "")
                        plabel = str(item.get("param_label") or pkey)
                        cwarn = item.get("correlation_warning")
                        note_txt = str(item.get("hint") or item.get("note") or "")
                    else:
                        flips = bool(getattr(item, "flips_winner", False))
                        grade = getattr(item, "evidence_grade", None)
                        pkey = str(getattr(item, "param_key", "") or "")
                        plabel = str(getattr(item, "param_label", pkey) or pkey)
                        cwarn = getattr(item, "correlation_warning", None)
                        note_txt = str(getattr(item, "hint", None) or getattr(item, "note", "") or "")
                    if flips or grade == "statistical_correlation":
                        high_risk_assumptions.append(
                            {
                                "worksheet_id": ws_obj.worksheet_id,
                                "problem": ws_obj.problem[:120],
                                "param_key": pkey,
                                "param_label": plabel,
                                "evidence_grade": grade,
                                "flips_winner": flips,
                                "correlation_warning": cwarn,
                                "note": note_txt,
                            }
                        )
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "summary_worksheet_eval_failed worksheet_id=%s err=%s",
                    raw_ws.get("worksheet_id"),
                    exc,
                )
                continue

        model_override_rates: list[dict[str, Any]] = []
        for b in per_model.values():
            denom = max(1, b["executed_count"] or b["total_decisions"])
            b["override_rate"] = round(b["override_count"] / denom, 4) if b["total_decisions"] > 0 else 0.0
            model_override_rates.append(b)
        model_override_rates.sort(
            key=lambda x: (x["override_count"], x["drifted_count"], x["total_decisions"]),
            reverse=True,
        )
        drifted_decisions.sort(key=lambda x: x["max_abs_relative_drift"], reverse=True)

        return {
            "generated_at": utc_iso(),
            "month": now_month,
            "total_decisions": len(records),
            "total_worksheets": len(worksheets),
            "pending_approvals_count": len(pending_approvals),
            "pending_approvals": pending_approvals[:8],
            "approved_this_month_count": approved_this_month_count,
            "executed_this_month_count": executed_this_month_count,
            "drifted_count": len(drifted_decisions),
            "drifted_decisions": drifted_decisions[:8],
            "high_risk_assumptions_count": len(high_risk_assumptions),
            "high_risk_assumptions": high_risk_assumptions[:8],
            "model_override_rates": model_override_rates[:12],
        }

    # 2. 路径 A：假设推演工作表
    @router.post("/decisions/worksheets")
    async def api_create_worksheet(
        body: CreateWorksheetBody,
        background: bool = Query(default=False),
    ) -> Any:
        ports = ports_factory()
        owner, _, _ = _owner_from_principal(ports.current_principal())
        if not background:
            ws = await create_worksheet(
                problem=body.problem,
                turn_id=body.turn_id,
                ports=ports,
                owner_key=owner,
                use_llm=body.use_llm,
                persist=True,
                degraded_from_combinatorial=body.degraded_from_combinatorial,
            )
            evaluation = evaluate_worksheet(ws)
            return {
                "worksheet": ws.model_dump(mode="json"),
                "evaluation": evaluation.model_dump(mode="json"),
            }

        dedupe_raw = json.dumps(
            {
                "problem": body.problem.strip(),
                "turn_id": body.turn_id,
                "use_llm": body.use_llm,
                "degraded_from_combinatorial": body.degraded_from_combinatorial,
                "owner": owner or "local",
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        dedupe_key = f"decision_ws_build:{hashlib.sha256(dedupe_raw.encode('utf-8')).hexdigest()[:16]}"

        async def _ws_worker(ctx: Any) -> dict[str, Any]:
            _report_job_progress(ctx, 10, "正在初始化假设推演工作表建模…")
            ws = await create_worksheet(
                problem=body.problem,
                turn_id=body.turn_id,
                ports=ports,
                owner_key=owner,
                use_llm=body.use_llm,
                persist=True,
                degraded_from_combinatorial=body.degraded_from_combinatorial,
                timeout_s=90.0,
                progress_cb=lambda pct, msg: _report_job_progress(ctx, pct, msg),
            )
            evaluation = evaluate_worksheet(ws)
            _report_job_progress(
                ctx,
                99,
                "工作表建模未成功，已保存记录" if ws.build_status == "failed" else "工作表建模任务已完成",
                meta={"worksheet_id": ws.worksheet_id},
            )
            return {
                "worksheet": ws.model_dump(mode="json"),
                "evaluation": evaluation.model_dump(mode="json"),
            }

        title_hint = (body.problem.strip() or "假设推演工作表")[:28]
        job = await ports.jobs.submit(
            "decision_worksheet_build",
            _ws_worker,
            dedupe_key=dedupe_key,
            owner=owner or "local",
            title=f"假设推演建模 · {title_hint}",
            meta={"href": "/decisions", "problem": body.problem[:120], "turn_id": body.turn_id},
        )
        return JSONResponse(status_code=202, content=job)

    @router.post("/decisions/worksheets/{worksheet_id}/rebuild")
    async def api_rebuild_worksheet(
        worksheet_id: str,
        body: RebuildWorksheetBody | None = None,
        background: bool = Query(default=False),
    ) -> Any:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权重新建模该工作表")
        use_llm = body.use_llm if body is not None else True

        if not background:
            try:
                ws = await rebuild_worksheet(worksheet_id, ports=ports, use_llm=use_llm, timeout_s=90.0)
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            evaluation = evaluate_worksheet(ws)
            return {
                "worksheet": ws.model_dump(mode="json"),
                "evaluation": evaluation.model_dump(mode="json"),
            }

        async def _rebuild_worker(ctx: Any) -> dict[str, Any]:
            _report_job_progress(ctx, 10, "正在重新构建工作表模型…")
            ws = await rebuild_worksheet(
                worksheet_id,
                ports=ports,
                use_llm=use_llm,
                timeout_s=90.0,
                progress_cb=lambda pct, msg: _report_job_progress(ctx, pct, msg),
            )
            evaluation = evaluate_worksheet(ws)
            _report_job_progress(ctx, 99, "重新建模已完成")
            return {
                "worksheet": ws.model_dump(mode="json"),
                "evaluation": evaluation.model_dump(mode="json"),
            }

        title_hint = str(raw.get("problem") or worksheet_id)[:28]
        job = await ports.jobs.submit(
            "decision_worksheet_build",
            _rebuild_worker,
            dedupe_key=f"decision_ws_rebuild:{worksheet_id}",
            owner=owner or "local",
            title=f"重新建模 · {title_hint}",
            meta={"href": f"/decisions/worksheets/{worksheet_id}", "worksheet_id": worksheet_id},
        )
        return JSONResponse(status_code=202, content=job)

    @router.get("/decisions/worksheets")
    async def api_list_worksheets(limit: int = Query(default=30, ge=1, le=200)) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        rows = await ports.repository.list_worksheets(owner_key=owner if is_restr else None, limit=limit)
        return {"worksheets": rows, "count": len(rows)}

    @router.get("/decisions/worksheets/{worksheet_id}")
    async def api_get_worksheet(worksheet_id: str) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权查看该假设推演工作表")
        ws = Worksheet.model_validate(raw)
        evaluation = evaluate_worksheet(ws)
        return {
            "worksheet": ws.model_dump(mode="json"),
            "evaluation": evaluation.model_dump(mode="json"),
        }

    @router.put("/decisions/worksheets/{worksheet_id}")
    async def api_update_worksheet(worksheet_id: str, body: UpdateWorksheetBody) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权修改该假设推演工作表")
        ws = Worksheet.model_validate(raw)
        updates: dict[str, Any] = {"updated_at": utc_iso()}
        if body.problem is not None:
            updates["problem"] = body.problem.strip()
        if body.parameters is not None:
            # 防止前端篡改实测来源，用户手工编辑过的原实测值若数值改变则自动标记为用户填写假设
            orig_by_k = {p.key: p for p in ws.parameters}
            cleaned_params: list[Parameter] = []
            for p in body.parameters:
                orig = orig_by_k.get(p.key)
                if orig and orig.provenance == "measured" and abs(orig.value - p.value) > 1e-9:
                    cleaned_params.append(p.model_copy(update={"provenance": "assumption", "source": "用户填写"}))
                elif not orig and p.provenance == "measured":
                    cleaned_params.append(p.model_copy(update={"provenance": "assumption", "source": "用户填写"}))
                else:
                    cleaned_params.append(p)
            updates["parameters"] = cleaned_params
        if body.options is not None:
            updates["options"] = body.options
        if body.formulas is not None:
            for mk, expr in body.formulas.items():
                try:
                    validate_expression_ast(expr)
                except ConstraintSyntaxError as exc:
                    raise HTTPException(status_code=422, detail=f"公式 `{mk}` 校验失败：{exc}") from exc
            updates["formulas"] = body.formulas
        if body.hard_constraints is not None:
            cleaned_constraints: list[str] = []
            for c_expr in body.hard_constraints:
                cs = str(c_expr or "").strip()
                if not cs:
                    continue
                try:
                    validate_expression_ast(cs)
                except ConstraintSyntaxError as exc:
                    raise HTTPException(status_code=422, detail=f"硬约束 `{cs}` 校验失败：{exc}") from exc
                cleaned_constraints.append(cs)
            updates["hard_constraints"] = cleaned_constraints
        if body.objectives is not None:
            updates["objectives"] = body.objectives
            if body.objectives:
                updates["outcome_key"] = max(body.objectives, key=lambda o: o.weight).key
        if body.ranking_mode is not None:
            updates["ranking_mode"] = body.ranking_mode
        if body.outcome_key is not None and "outcome_key" not in updates:
            updates["outcome_key"] = body.outcome_key
        if body.ui_metrics is not None:
            updates["ui_metrics"] = body.ui_metrics
        # 若用户显式自定义了候选方案与公式，说明已脱离通用示例框架，解除 template_mode
        if body.options is not None and body.formulas is not None and len(body.options) >= 2 and len(body.formulas) >= 1:
            updates["template_mode"] = False
            updates["build_status"] = "ready"
            updates["build_failure"] = None
        ws = Worksheet.model_validate({**ws.model_dump(mode="python"), **updates})
        await ports.repository.save_worksheet(ws.model_dump(mode="json"))
        evaluation = evaluate_worksheet(ws)
        return {
            "worksheet": ws.model_dump(mode="json"),
            "evaluation": evaluation.model_dump(mode="json"),
        }

    @router.post("/decisions/worksheets/{worksheet_id}/evaluate")
    async def api_evaluate_worksheet(worksheet_id: str, body: EvaluateWorksheetBody) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权访问该工作表")
        ws = Worksheet.model_validate(raw)
        try:
            evaluation = evaluate_worksheet(
                ws,
                overrides=body.overrides,
                ranking_mode=body.ranking_mode,
                objective_weights=body.objective_weights,
                objective_directions=body.objective_directions,
            )
        except ConstraintSyntaxError as exc:
            raise HTTPException(status_code=422, detail=f"公式校验失败：{exc}") from exc
        return evaluation.model_dump(mode="json")

    @router.post("/decisions/worksheets/{worksheet_id}/simulate")
    async def api_simulate_worksheet(
        worksheet_id: str,
        body: SimulateWorksheetBody,
        background: bool = Query(default=False),
    ) -> Any:
        import asyncio

        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权访问该工作表")
        ws = Worksheet.model_validate(raw)
        if ws.build_status == "failed" or not ws.options or not ws.formulas:
            raise HTTPException(status_code=422, detail="当前工作表建模未成功，无法执行不确定性模拟")

        if not background:
            try:
                res = await asyncio.to_thread(
                    simulate_worksheet,
                    ws,
                    trials=body.trials,
                    seed=body.seed,
                    distributions=body.distributions,
                    overrides=body.overrides,
                    ranking_mode=body.ranking_mode,
                    objective_weights=body.objective_weights,
                    objective_directions=body.objective_directions,
                    max_trials=MAX_GOVERNED_MC_TRIALS,
                )
            except (ConstraintSyntaxError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return res.model_dump(mode="json")

        dedupe_raw = json.dumps(
            {
                "worksheet_id": worksheet_id,
                "trials": body.trials,
                "seed": body.seed,
                "distributions": body.distributions,
                "overrides": body.overrides,
                "ranking_mode": body.ranking_mode,
                "owner": owner or "local",
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        dedupe_key = f"decision_ws_sim:{hashlib.sha256(dedupe_raw.encode('utf-8')).hexdigest()[:16]}"

        async def _sim_worker(ctx: Any) -> dict[str, Any]:
            _report_job_progress(ctx, 5, f"正在准备 {min(body.trials, MAX_GOVERNED_BG_MC_TRIALS):,} 次工作表蒙特卡洛模拟…")
            sim_res = await asyncio.to_thread(
                simulate_worksheet,
                ws,
                trials=body.trials,
                seed=body.seed,
                distributions=body.distributions,
                overrides=body.overrides,
                ranking_mode=body.ranking_mode,
                objective_weights=body.objective_weights,
                objective_directions=body.objective_directions,
                max_trials=MAX_GOVERNED_BG_MC_TRIALS,
                progress_cb=lambda pct, msg: _report_job_progress(ctx, pct, msg),
            )
            _report_job_progress(ctx, 100, "工作表概率模拟已完成", meta={"worksheet_id": worksheet_id})
            return sim_res.model_dump(mode="json")

        job = await ports.jobs.submit(
            "decision_worksheet_simulate",
            _sim_worker,
            dedupe_key=dedupe_key,
            owner=owner or "local",
            title=f"工作表概率模拟 · {ws.problem[:22]}",
            meta={"worksheet_id": worksheet_id, "trials": min(body.trials, MAX_GOVERNED_BG_MC_TRIALS)},
        )
        return JSONResponse(status_code=202, content=job)

    @router.post("/decisions/worksheets/{worksheet_id}/suggest-promotion")
    async def api_suggest_worksheet_promotion(
        worksheet_id: str,
        body: SuggestPromotionBody | None = None,
    ) -> dict[str, Any]:
        """自动识别工作表可绑定的受管语义指标、所属领域、默认审批岗位与硬约束，返回待人工确认的升级建议。"""
        ports = ports_factory()
        owner, is_restr, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可将推演工作表升级为受管决策模型")
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权访问该工作表")
        ws = Worksheet.model_validate(raw)
        use_llm = body.use_llm if body is not None else True
        return await suggest_worksheet_promotion(ws, ports=ports, use_llm=use_llm)

    @router.post("/decisions/worksheets/{worksheet_id}/promote")
    async def api_promote_worksheet(worksheet_id: str, body: PromoteWorksheetBody) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可将推演工作表升级为受管决策模型")
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权升级该工作表")
        ws = Worksheet.model_validate(raw)
        try:
            model = promote_worksheet_to_model(
                ws,
                model_id=body.model_id,
                title=body.title,
                industry=body.industry,
                approver_role=body.approver_role,
                fact_bindings=body.fact_bindings,
                hard_constraints=body.hard_constraints,
                actor=owner,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _validate_model_formulas(model)
        saved_model = await ports.repository.save_model(model.model_dump(mode="json"))
        ws = ws.model_copy(update={"promoted_model_id": model.model_id, "updated_at": utc_iso()})
        await ports.repository.save_worksheet(ws.model_dump(mode="json"))
        return {"model": saved_model, "worksheet": ws.model_dump(mode="json")}

    @router.post("/decisions/worksheets/{worksheet_id}/pilot-design")
    async def api_worksheet_pilot_design(worksheet_id: str, body: PilotDesignRequest) -> dict[str, Any]:
        """针对未验证因果或相关性假设，用标准统计检验公式确定性计算试点样本量与周期（Wave F3）。"""
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权访问该工作表")
        ws = Worksheet.model_validate(raw)
        matched_param = next((p for p in ws.parameters if p.key == body.param_key), None)
        eff_req = body.model_copy(
            update={"param_label": body.param_label or (matched_param.label if matched_param else body.param_key)}
        )
        try:
            plan = design_pilot_experiment(eff_req)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return plan.model_dump(mode="json")

    @router.post("/decisions/worksheets/{worksheet_id}/pilot-complete")
    async def api_worksheet_pilot_complete(worksheet_id: str, body: PilotCompleteRequest) -> dict[str, Any]:
        """回填小范围试点实测结果并将对应参数证据等级升级为受控实验证据（Wave F3）。"""
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        raw = await ports.repository.get_worksheet(worksheet_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"未找到假设推演工作表 `{worksheet_id}`")
        if is_restr and raw.get("owner_key") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权修改该工作表")
        ws = Worksheet.model_validate(raw)
        try:
            updated_ws, upgraded_param = apply_pilot_completion(ws, body)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        await ports.repository.save_worksheet(updated_ws.model_dump(mode="json"))
        evaluation = evaluate_worksheet(updated_ws)
        return {
            "worksheet": updated_ws.model_dump(mode="json"),
            "evaluation": evaluation.model_dump(mode="json"),
            "upgraded_param": upgraded_param,
        }

    # 3. 受管决策模型库（统一 DecisionModel）
    @router.get("/decision-models")
    async def api_list_decision_models(
        status: str | None = Query(default=None),
        industry: str | None = Query(default=None),
    ) -> dict[str, Any]:
        ports = ports_factory()
        by_key: dict[str, dict[str, Any]] = {}
        for bm in list_builtin_models():
            by_key[bm.versioned_id] = bm.model_dump(mode="json")
        stored = await ports.repository.list_models(status=status)
        for sm in stored:
            if isinstance(sm, dict) and sm.get("model_id"):
                k = f"{sm['model_id']}@{sm.get('version', '1.0.0')}"
                by_key[k] = sm
        items = list(by_key.values())
        if status:
            items = [m for m in items if m.get("status") == status]
        if industry:
            needle = industry.strip().lower()
            items = [m for m in items if needle in str(m.get("industry") or "").lower()]
        items.sort(key=lambda m: (0 if m.get("source") != "builtin" else 1, str(m.get("industry") or ""), str(m.get("model_id") or "")))
        return {"models": items, "count": len(items)}

    @router.post("/decision-models", status_code=201)
    async def api_create_decision_model(model: DecisionModel) -> dict[str, Any]:
        ports = ports_factory()
        owner, _, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可创建受管决策模型")
        clean_id = re.sub(r"[^a-z0-9_-]", "-", model.model_id.lower()).strip("-")
        if not clean_id:
            raise HTTPException(status_code=422, detail="model_id 须由小写字母、数字、下划线或连字符组成")
        if get_builtin_model(clean_id) is not None:
            raise HTTPException(status_code=409, detail=f"model_id `{clean_id}` 与内置模型重名，请更换标识")
        model = model.model_copy(
            update={
                "model_id": clean_id,
                "source": "promoted" if model.source == "promoted" else "custom",
                "created_by": owner or model.created_by,
                "updated_at": utc_iso(),
            }
        )
        _validate_model_formulas(model)
        saved = await ports.repository.save_model(model.model_dump(mode="json"))
        return {"model": saved}

    @router.get("/decision-models/{model_id}")
    async def api_get_decision_model(model_id: str, version: str | None = Query(default=None)) -> dict[str, Any]:
        ports = ports_factory()
        raw = await ports.repository.get_model(model_id, version=version)
        if raw is not None:
            return {"model": raw}
        bm = get_builtin_model(model_id)
        if bm is not None:
            return {"model": bm.model_dump(mode="json")}
        raise HTTPException(status_code=404, detail=f"未找到受管决策模型 `{model_id}`")

    @router.put("/decision-models/{model_id}")
    async def api_update_decision_model(model_id: str, model: DecisionModel) -> dict[str, Any]:
        ports = ports_factory()
        _, _, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可修改受管决策模型")
        if get_builtin_model(model_id) is not None and (await ports.repository.get_model(model_id)) is None:
            raise HTTPException(status_code=400, detail="内置标准模型为只读模板，请另存为自定义模型后编辑")
        updated = model.model_copy(update={"model_id": model_id, "source": "custom" if model.source == "builtin" else model.source, "updated_at": utc_iso()})
        _validate_model_formulas(updated)
        saved = await ports.repository.save_model(updated.model_dump(mode="json"))
        return {"model": saved}

    @router.put("/decision-models/{model_id}/publish")
    async def api_publish_decision_model(model_id: str) -> dict[str, Any]:
        ports = ports_factory()
        _, _, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可发布受管决策模型")
        raw = await ports.repository.get_model(model_id)
        if raw is None:
            bm = get_builtin_model(model_id)
            if bm is not None:
                return {"model": bm.model_dump(mode="json"), "golden_verification": await _get_engine(ports).verify_golden_cases(bm)}
            raise HTTPException(status_code=404, detail=f"未找到受管决策模型 `{model_id}`")
        model = DecisionModel.model_validate(raw)
        _validate_model_formulas(model)
        engine = _get_engine(ports)
        golden_results = await engine.verify_golden_cases(model)
        failed = [g for g in golden_results if not g.get("passed")]
        if failed:
            raise HTTPException(
                status_code=422,
                detail={"message": "模型黄金样例校验未通过，禁止发布", "golden_verification": golden_results},
            )
        new_ver = _bump_patch_version(model.version) if model.status == "published" else model.version
        clean_desc = str(model.description or "").strip()
        if clean_desc.endswith("草稿"):
            clean_desc = clean_desc[:-2].rstrip(" ，,、-—")
        published = model.model_copy(
            update={
                "status": "published",
                "version": new_ver,
                "description": clean_desc,
                "updated_at": utc_iso(),
            }
        )
        saved = await ports.repository.save_model(published.model_dump(mode="json"))
        return {"model": saved, "golden_verification": golden_results}

    @router.delete("/decision-models/{model_id}")
    async def api_delete_decision_model(model_id: str) -> dict[str, Any]:
        ports = ports_factory()
        _, _, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可删除受管决策模型")
        if get_builtin_model(model_id) is not None and (await ports.repository.get_model(model_id)) is None:
            raise HTTPException(status_code=400, detail="内置标准模型不可删除")
        ok = await ports.repository.delete_model(model_id)
        if not ok:
            raise HTTPException(status_code=404, detail=f"未找到受管决策模型 `{model_id}`")
        return {"deleted": True, "model_id": model_id}

    async def _load_model_for_calibration(ports: DecisionPorts, model_id: str) -> DecisionModel:
        raw = await ports.repository.get_model(model_id)
        if raw is not None:
            return DecisionModel.model_validate(raw)
        builtin = get_builtin_model(model_id)
        if builtin is not None:
            return builtin
        raise HTTPException(status_code=404, detail=f"未找到受管决策模型 `{model_id}`")

    async def _list_records_for_model(ports: DecisionPorts, model_id: str, owner: str | None, is_restr: bool, limit: int = 200) -> list[dict[str, Any]]:
        rows = await ports.repository.list_records(owner_key=owner if is_restr else None, limit=limit)
        base_mid = model_id.split("@", 1)[0]
        matched: list[dict[str, Any]] = []
        for r in rows:
            rm = str(r.get("model_id") or "").split("@", 1)[0]
            rm2 = str(r.get("method_id") or "").split("@", 1)[0]
            out_mid = str(((r.get("output") or {}).get("method_used") or {}).get("method_id") or "").split("@", 1)[0]
            if base_mid in (rm, rm2, out_mid):
                matched.append(r)
        return matched

    @router.get("/decision-models/{model_id}/performance")
    async def api_decision_model_performance(
        model_id: str,
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        model = await _load_model_for_calibration(ports, model_id)
        rows = await _list_records_for_model(ports, model.model_id, owner, is_restr, limit=limit)
        stats = generate_calibration_proposals(rows, min_outcome_samples=DEFAULT_MIN_OUTCOME_SAMPLES)
        return {
            "model_id": model.model_id,
            "version": model.version,
            "title": model.title,
            **stats,
        }

    @router.post("/decision-models/{model_id}/replay")
    async def api_replay_decision_model(
        model_id: str,
        body: PolicyReplayRequest,
        background: bool = Query(default=False),
    ) -> Any:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        model = await _load_model_for_calibration(ports, model_id)
        rows = await _list_records_for_model(ports, model.model_id, owner, is_restr, limit=body.limit)
        eff_req = body.model_copy(update={"method_id": body.method_id or model.model_id})
        eng = _get_engine(ports)

        if not background:
            rep = await run_policy_replay(
                rows,
                eff_req,
                lambda req: eng.evaluate(req, persist=False, seal=False, ignore_active_policy=True),
            )
            return rep.model_dump(mode="json")

        async def _replay_worker(ctx: Any) -> dict[str, Any]:
            _report_job_progress(ctx, 10, f"正在历史快照上回放模型「{model.title}」（{len(rows)} 条）…")

            def _on_prog(done: int, total: int, did: str) -> None:
                pct = 10 + int(85 * done / max(1, total))
                _report_job_progress(ctx, pct, f"已回放 {done}/{total} 条历史决策…")

            rep = await run_policy_replay(
                rows,
                eff_req,
                lambda req: eng.evaluate(req, persist=False, seal=False, ignore_active_policy=True),
                on_progress=_on_prog,
            )
            _report_job_progress(ctx, 100, "历史策略回放已完成")
            return rep.model_dump(mode="json")

        job = await ports.jobs.submit(
            "decision_policy_replay",
            _replay_worker,
            dedupe_key=f"decision_replay:{model.model_id}:{hashlib.sha256(json.dumps(eff_req.model_dump(mode='json'), sort_keys=True).encode()).hexdigest()[:12]}",
            owner=owner or "local",
            title=f"策略回放 · {model.title}",
            meta={"model_id": model.model_id, "cases": len(rows)},
        )
        return JSONResponse(status_code=202, content=job)

    @router.post("/decision-models/{model_id}/calibration/accept")
    async def api_accept_calibration_proposal(
        model_id: str,
        body: AcceptCalibrationBody,
    ) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可采纳校准建议并生成草稿版本")
        model = await _load_model_for_calibration(ports, model_id)
        policy_patch = dict(body.policy_overrides or {})
        assump_patch = dict(body.assumptions_override or {})
        note = body.note
        if body.proposal_id and not policy_patch and not assump_patch:
            rows = await _list_records_for_model(ports, model.model_id, owner, is_restr, limit=200)
            cal = generate_calibration_proposals(rows, min_outcome_samples=DEFAULT_MIN_OUTCOME_SAMPLES)
            matched = next((p for p in cal.get("proposals") or [] if p.get("proposal_id") == body.proposal_id), None)
            if matched is None:
                raise HTTPException(status_code=404, detail=f"未找到校准建议 `{body.proposal_id}`（或当前样本不足）")
            sc = matched.get("suggested_change") or {}
            policy_patch = dict(sc.get("policy_overrides") or {})
            assump_patch = dict(sc.get("assumptions_override") or {})
            note = note or str(matched.get("title") or "")
        draft = build_calibrated_draft_model(
            model,
            policy_overrides=policy_patch,
            assumptions_override=assump_patch,
            note=note,
            actor=owner,
        )
        _validate_model_formulas(draft)
        saved = await ports.repository.save_model(draft.model_dump(mode="json"))
        return {
            "model": saved,
            "summary": f"已生成校准草稿版本 v{draft.version}，发布前需通过黄金样例校验与策略回放。",
        }

    async def _maybe_schedule_l3_auto_execute(ports: DecisionPorts, engine: GovernedDecisionEngine, out: Any, *, owner: str | None, shadow: bool) -> str | None:
        if (
            shadow
            or out.status != "RECOMMENDED"
            or out.autonomy_level != "L3"
            or out.hitl_required
            or not out.l3_guardrail_results
            or not all(bool(g.get("passed")) for g in out.l3_guardrail_results)
        ):
            return None
        exec_env = getattr(out, "execution_environment", "ledger_only") or "ledger_only"

        async def _l3_exec_worker(ctx: Any) -> dict[str, Any]:
            _report_job_progress(ctx, 25, f"L3 护栏已全部满足，正在执行方案 {out.recommended_option_id}…")
            exec_res = await engine.execute(
                out.decision_id,
                DecisionExecutionRequest(
                    option_id=out.recommended_option_id,
                    actor=owner or "l3_guardrail",
                    approved=False,
                    environment=exec_env,  # type: ignore[arg-type]
                ),
            )
            _report_job_progress(ctx, 100, "L3 护栏内自动执行已完成")
            return exec_res.model_dump(mode="json")

        job = await ports.jobs.submit(
            "decision_execute",
            _l3_exec_worker,
            dedupe_key=f"decision_exec:{out.decision_id}",
            owner=owner or "local",
            title=f"L3 自动执行 · {out.decision_id}",
            meta={"decision_id": out.decision_id, "autonomy_level": "L3"},
        )
        return str(job.get("job_id") or "") or None

    # 4. 路径 B：受管决策评估、记录、审批提交、执行写回与结果回填
    @router.post("/decisions")
    async def api_evaluate_decision(
        body: DecisionRequest,
        background: bool = Query(default=False),
    ) -> Any:
        ports = ports_factory()
        owner, _, _ = _owner_from_principal(ports.current_principal())
        engine = _get_engine(ports)
        if not background:
            out = await engine.evaluate(body, owner=owner)
            await _maybe_schedule_l3_auto_execute(ports, engine, out, owner=owner, shadow=body.shadow)
            return out.model_dump(mode="json")

        dedupe_raw = json.dumps(body.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, default=str)
        dedupe_key = f"decision_eval:{hashlib.sha256(dedupe_raw.encode('utf-8')).hexdigest()[:16]}"

        async def _worker(ctx: Any) -> dict[str, Any]:
            _report_job_progress(ctx, 15, "正在执行受管决策确定性评估与蒙特卡洛模拟…")

            def _sim_progress(done: int, total: int, phase_msg: str = "") -> None:
                pct = 20 + int(75 * min(1.0, done / max(1, total)))
                _report_job_progress(ctx, pct, phase_msg or f"蒙特卡洛模拟进度 {done:,}/{total:,}…")

            out = await engine.evaluate(
                body,
                owner=owner,
                max_mc_trials=MAX_GOVERNED_BG_MC_TRIALS,
                on_sim_progress=_sim_progress,
            )
            await _maybe_schedule_l3_auto_execute(ports, engine, out, owner=owner, shadow=body.shadow)
            dumped = out.model_dump(mode="json")
            _report_job_progress(ctx, 100, "受管决策评估已完成")
            return dumped

        job = await ports.jobs.submit(
            "decision_evaluate",
            _worker,
            dedupe_key=dedupe_key,
            owner=owner or "local",
            title=f"受管决策评估 · {body.method_id or body.decision_domain or '决策'}",
            meta={"model_id": body.method_id, "decision_domain": body.decision_domain},
        )
        return JSONResponse(status_code=202, content=job)

    @router.get("/decisions")
    async def api_list_decisions(
        status: str | None = Query(default=None),
        model_id: str | None = Query(default=None),
        decision_domain: str | None = Query(default=None),
        limit: int = Query(default=40, ge=1, le=200),
    ) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        rows = await ports.repository.list_records(
            owner_key=owner if is_restr else None,
            status=status,
            model_id=model_id,
            decision_domain=decision_domain,
            limit=limit,
        )
        return {"decisions": rows, "count": len(rows)}

    @router.get("/decisions/{decision_id}")
    async def api_get_decision(decision_id: str) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        rec = await ports.repository.get_record(decision_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"未找到决策记录 `{decision_id}`")
        if is_restr and rec.get("owner_key") not in (None, "", owner) and rec.get("owner") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权查看该决策记录")
        return rec

    @router.post("/decisions/{decision_id}/submit-approval")
    async def api_submit_decision_approval(decision_id: str, body: SubmitApprovalBody) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        rec = await ports.repository.get_record(decision_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"未找到决策记录 `{decision_id}`")
        if is_restr and rec.get("owner_key") not in (None, "", owner) and rec.get("owner") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权提交该决策审批")
        engine = _get_engine(ports)
        try:
            return await engine.submit_approval(
                decision_id,
                option_id=body.option_id,
                actor=owner or body.actor,
                override_reason_code=body.override_reason_code,
                override_reason_note=body.override_reason_note,
                approvers=body.approvers,
                approval_policy=body.approval_policy,
            )
        except ExampleFactsApprovalError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": exc.code,
                    "message": str(exc),
                    "example_fact_keys": exc.example_fact_keys,
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/decisions/{decision_id}/outcome")
    async def api_record_decision_outcome(decision_id: str, body: OutcomeBody) -> dict[str, Any]:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        rec = await ports.repository.get_record(decision_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"未找到决策记录 `{decision_id}`")
        if is_restr and rec.get("owner_key") not in (None, "", owner) and rec.get("owner") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权回填该决策结果")
        engine = _get_engine(ports)
        updated, drift = await engine.record_outcome(
            decision_id,
            DecisionOutcomeRequest(
                actual_metrics=body.actual_metrics,
                observed_at=body.observed_at,
                notes=body.notes,
                actor=owner or body.actor,
            ),
            drift_threshold=body.drift_threshold,
        )
        return {"decision": updated, "drift_report": drift.model_dump(mode="json")}

    @router.post("/decisions/{decision_id}/execute")
    async def api_execute_decision(
        decision_id: str,
        body: DecisionExecutionRequest,
        background: bool = Query(default=False),
    ) -> Any:
        ports = ports_factory()
        owner, is_restr, _ = _owner_from_principal(ports.current_principal())
        rec = await ports.repository.get_record(decision_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"未找到决策记录 `{decision_id}`")
        if is_restr and rec.get("owner_key") not in (None, "", owner) and rec.get("owner") not in (None, "", owner):
            raise HTTPException(status_code=403, detail="无权执行该决策记录")
        eff_body = body.model_copy(update={"actor": owner or body.actor})
        engine = _get_engine(ports)
        if not background:
            try:
                res = await engine.execute(decision_id, eff_body)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return res.model_dump(mode="json")

        async def _exec_worker(ctx: Any) -> dict[str, Any]:
            _report_job_progress(ctx, 20, f"正在执行决策 {decision_id} 的 Stage 6 写回门禁与落账…")
            res = await engine.execute(decision_id, eff_body)
            _report_job_progress(ctx, 100, "决策执行写回已完成")
            return res.model_dump(mode="json")

        job = await ports.jobs.submit(
            "decision_execute",
            _exec_worker,
            dedupe_key=f"decision_exec:{decision_id}",
            owner=owner or "local",
            title=f"决策执行写回 · {decision_id}",
            meta={"decision_id": decision_id},
        )
        return JSONResponse(status_code=202, content=job)

    @router.post("/decisions/{decision_id}/rollback")
    async def api_rollback_decision(decision_id: str, body: DecisionRollbackRequest) -> dict[str, Any]:
        ports = ports_factory()
        owner, _, is_builder = _owner_from_principal(ports.current_principal())
        if not is_builder:
            raise HTTPException(status_code=403, detail="仅构建者或管理员可触发决策补偿回滚")
        rec = await ports.repository.get_record(decision_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"未找到决策记录 `{decision_id}`")
        eff_body = body.model_copy(update={"actor": owner or body.actor})
        engine = _get_engine(ports)
        try:
            res = await engine.rollback(decision_id, eff_body)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ExampleFactsApprovalError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": exc.code,
                    "message": str(exc),
                    "example_fact_keys": exc.example_fact_keys,
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return res.model_dump(mode="json")

    # 5. Experimental 扩展路由（仅在 experimental=True 或环境变量开启时挂载）
    if _is_exp():
        @router.get("/decisions/experimental/reservations")
        async def api_exp_reservations() -> dict[str, Any]:
            ports = ports_factory()
            eng = _get_engine(ports)
            items = eng.contention.list_reservations()
            return {"reservations": items, "count": len(items)}

        @router.get("/decisions/experimental/triggers")
        async def api_exp_triggers() -> dict[str, Any]:
            ports = ports_factory()
            eng = _get_engine(ports)
            items = eng.triggers.list_triggers()
            return {"triggers": items, "count": len(items)}

        @router.post("/decisions/experimental/replay")
        async def api_exp_replay(body: PolicyReplayRequest) -> dict[str, Any]:
            ports = ports_factory()
            owner, is_restr, _ = _owner_from_principal(ports.current_principal())
            eng = _get_engine(ports)
            rows = await ports.repository.list_records(
                owner_key=owner if is_restr else None,
                method_id=body.method_id,
                decision_domain=body.decision_domain,
                limit=body.limit,
            )
            rep = await run_policy_replay(
                rows,
                body,
                lambda req: eng.evaluate(req, persist=False, seal=False, ignore_active_policy=True),
            )
            return rep.model_dump(mode="json")

        @router.get("/decisions/experimental/calibration")
        async def api_exp_calibration(method_id: str | None = Query(default=None)) -> dict[str, Any]:
            ports = ports_factory()
            owner, is_restr, _ = _owner_from_principal(ports.current_principal())
            rows = await ports.repository.list_records(
                owner_key=owner if is_restr else None,
                method_id=method_id,
                limit=200,
            )
            return generate_calibration_proposals(rows)

        @router.post("/decisions/experimental/{decision_id}/execute")
        async def api_exp_execute(decision_id: str, body: DecisionExecutionRequest) -> dict[str, Any]:
            ports = ports_factory()
            eng = _get_engine(ports)
            res = await eng.execute_experimental_writeback(decision_id, body)
            return res.model_dump(mode="json")

        @router.post("/decisions/experimental/{decision_id}/rollback")
        async def api_exp_rollback(decision_id: str, body: DecisionRollbackRequest) -> dict[str, Any]:
            ports = ports_factory()
            eng = _get_engine(ports)
            res = await eng.rollback_experimental_writeback(decision_id, body)
            return res.model_dump(mode="json")

    return router


__all__ = ["build_router"]
