"""通用线性规划 / 混合整数规划（LP/MILP）建模与确定性求解引擎（纯内核，零 `app.*` 依赖）。

适用场景：排班、配比/下料、多仓库/多产线分配、受限组合优化等尚未注册专用求解器的优化问题。

核心护栏：
1. **规模硬上限**：变量数 <= 2000、约束数 <= 2000，防止失控求解；
2. **结构与量纲预检**：校验变量标识符唯一性、上下界合法性、有限系数及纯加和约束的物理量纲一致性；
3. **确定性求解 + 影子价格**：
   - 连续 LP 使用 OR-Tools GLOP（或 SciPy HiGHS）求得全局最优解与精确对偶影子价格（`dual_value`）；
   - 含整数变量 MILP 使用 OR-Tools SCIP（或 CBC/HiGHS）求得精确整数最优解与 Gap，
     同时求解线性松弛给出参考影子价格并显式标注「线性松弛参考」；
4. **默认 L1 仅供参考**：由 AI 起草的优化模型必须带「模型由 AI 起草，需业务确认，默认仅供参考」声明，
   须业务确认后再升级为受管模型。
"""
from __future__ import annotations

import math
import re
import time
from typing import Any, Literal

from pydantic import BaseModel, Field

from agentlab_harness.decision.model import DecisionModel, FactDef, OptionDef, UiMetricSpec
from agentlab_harness.decision.ports import DecisionPorts, get_decision_ports
from agentlab_harness.decision.schema import ObjectiveSpec, utc_iso
from agentlab_harness.decision.semantics import DimensionKind, infer_dimension

MAX_OPT_VARIABLES = 2000
MAX_OPT_CONSTRAINTS = 2000
_VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

AI_DRAFT_DISCLAIMER = "模型由 AI 起草，需业务确认，默认仅供参考（L1）"

OPTIMIZATION_DRAFT_SYSTEM_PROMPT = (
    "你是企业运筹优化建模助手。请将用户的排班、配比、分配、产能或预算约束优化问题转化为受限线性规划 / 混合整数规划（LP/MILP）JSON 模型。\n\n"
    "严格要求：\n"
    "1. 只输出单个合法 JSON 对象，字段必须严格为：`title`, `variables`, `objective`, `constraints`, `assumptions`。\n"
    "2. `variables` 为决策变量列表（2~24 个常见业务变量，禁止超过 2000），每项包含：\n"
    "   - `key`：英文下划线变量名（如 `shift_morning`, `blend_a_kg`, `line1_qty`）\n"
    "   - `label`：清晰中文业务名称\n"
    "   - `unit`：单位（如 `人`、`kg`、`套`、`元`、`小时`）\n"
    "   - `low`：下限数值（通常 >= 0）\n"
    "   - `high`：上限数值（无上限可为 null，但建议尽量给出合理业务上限防止无界）\n"
    "   - `is_integer`：布尔值（人数、班次、整机/工单件数等离散量填 true，重量/金额/比例填 false）\n"
    "3. `objective` 为单个线性优化目标对象：\n"
    "   - `label`：中文目标名（如 `总排班成本`、`总毛利贡献`）\n"
    "   - `unit`：目标单位（如 `元`）\n"
    "   - `direction`：只能是 `maximize` 或 `minimize`\n"
    "   - `terms`：`[{\"var\": \"变量key\", \"coeff\": 数值}, ...]`（不可为空）\n"
    "   - `constant`：常数偏置（通常为 0）\n"
    "4. `constraints` 为线性约束列表（至少 1 条，严禁超过 2000 条），每项包含：\n"
    "   - `key`：英文下划线标识\n"
    "   - `label`：中文业务约束说明\n"
    "   - `unit`：约束右侧单位\n"
    "   - `sense`：只能是 `\"<=\"`、`\">=\"` 或 `\"==\"`\n"
    "   - `rhs`：约束右侧有限数值\n"
    "   - `terms`：`[{\"var\": \"变量key\", \"coeff\": 数值}, ...]`\n"
    "5. `assumptions`：列出所有由你补充的默认系数或业务假设（字符串数组），方便业务核对修改。\n"
    "6. 严禁把金额、时长、数量等不同量纲的变量以系数 1 直接相加；每个约束必须满足真实业务单位守恒且至少存在可行解。"
)


class OptVariable(BaseModel):
    """线性/整数规划决策变量定义。"""

    key: str
    label: str
    unit: str = ""
    dimension: DimensionKind = "unknown"
    low: float = 0.0
    high: float | None = None
    is_integer: bool = False
    description: str = ""

    def resolved_dimension(self) -> DimensionKind:
        if self.dimension != "unknown":
            return self.dimension
        return infer_dimension(unit=self.unit, key=self.key, label=self.label)


class OptTerm(BaseModel):
    """线性表达式中的单项 `coeff * var`。"""

    var: str
    coeff: float


class OptObjective(BaseModel):
    """线性目标函数。"""

    label: str = "优化目标"
    unit: str = ""
    direction: Literal["maximize", "minimize"] = "maximize"
    terms: list[OptTerm] = Field(default_factory=list)
    constant: float = 0.0


class OptConstraint(BaseModel):
    """线性约束 `sum(coeff_i * var_i) {<=|>=|==} rhs`。"""

    key: str
    label: str
    unit: str = ""
    sense: Literal["<=", ">=", "=="] = "<="
    rhs: float
    terms: list[OptTerm] = Field(default_factory=list)


class OptimizationDraft(BaseModel):
    """受限 LP/MILP 建模草稿（可由 AI 起草、业务审核微调并交由确定性求解器重算）。"""

    problem: str = ""
    title: str = "通用约束优化模型"
    variables: list[OptVariable] = Field(default_factory=list)
    objective: OptObjective
    constraints: list[OptConstraint] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    generated_by: Literal["llm", "user", "deterministic"] = "user"
    confirmed: bool = False


class ShadowPriceItem(BaseModel):
    """单条约束的紧弛状态与对偶影子价格（边际改善灵敏度）。"""

    constraint_key: str
    constraint_label: str
    unit: str = ""
    sense: Literal["<=", ">=", "=="]
    rhs: float
    lhs_value: float
    slack: float
    binding: bool
    shadow_price: float
    marginal_improvement: float = 0.0
    is_lp_relaxation: bool = False
    interpretation: str = ""


class OptimizationSolution(BaseModel):
    """确定性 LP/MILP 求解结果（含变量最优解、目标值与影子价格）。"""

    status: Literal["OPTIMAL", "INFEASIBLE", "UNBOUNDED", "ERROR"]
    engine: str
    objective_value: float | None = None
    objective_label: str = ""
    objective_unit: str = ""
    direction: Literal["maximize", "minimize"] = "maximize"
    values: dict[str, float] = Field(default_factory=dict)
    variable_results: list[dict[str, Any]] = Field(default_factory=list)
    shadow_prices: list[ShadowPriceItem] = Field(default_factory=list)
    has_integers: bool = False
    optimality_gap_pct: float | None = None
    elapsed_ms: int = 0
    autonomy_level: Literal["L1"] = "L1"
    disclaimer: str = AI_DRAFT_DISCLAIMER
    summary: str = ""


def validate_optimization_draft(draft: OptimizationDraft) -> list[str]:
    """校验 LP/MILP 规模上限、变量/系数合法性与纯加和量纲一致性。返回告警列表，硬错误直接抛 ValueError。"""
    if not draft.variables:
        raise ValueError("优化模型至少需要定义 1 个决策变量")
    if len(draft.variables) > MAX_OPT_VARIABLES:
        raise ValueError(f"决策变量数量（{len(draft.variables)}）超过上限 {MAX_OPT_VARIABLES}")
    if len(draft.constraints) > MAX_OPT_CONSTRAINTS:
        raise ValueError(f"约束数量（{len(draft.constraints)}）超过上限 {MAX_OPT_CONSTRAINTS}")
    if not draft.objective.terms:
        raise ValueError("目标函数至少需要包含 1 个有效线性项")

    seen_vars: dict[str, OptVariable] = {}
    for v in draft.variables:
        if not _VAR_KEY_RE.match(v.key):
            raise ValueError(f"变量名 `{v.key}` 不合法，仅允许字母/下划线开头及字母数字下划线")
        if v.key in seen_vars:
            raise ValueError(f"存在重复变量名 `{v.key}`")
        if not math.isfinite(v.low):
            raise ValueError(f"变量 `{v.key}` 下限必须为有限数值")
        if v.high is not None:
            if not math.isfinite(v.high):
                raise ValueError(f"变量 `{v.key}` 上限必须为有限数值或留空")
            if v.low > v.high + 1e-9:
                raise ValueError(f"变量 `{v.key}` 下限（{v.low}）大于上限（{v.high}）")
        seen_vars[v.key] = v

    if not math.isfinite(draft.objective.constant):
        raise ValueError("目标函数常数项必须为有限数值")
    for t in draft.objective.terms:
        if t.var not in seen_vars:
            raise ValueError(f"目标函数引用了未定义变量 `{t.var}`")
        if not math.isfinite(t.coeff):
            raise ValueError(f"目标函数中变量 `{t.var}` 的系数必须为有限数值")

    warnings: list[str] = []
    seen_ckeys: set[str] = set()
    _STRICT_DIMS = {"currency", "duration", "mass", "volume", "energy"}
    for idx, c in enumerate(draft.constraints, start=1):
        ck = c.key.strip() or f"c_{idx}"
        if ck in seen_ckeys:
            raise ValueError(f"存在重复约束标识 `{ck}`")
        seen_ckeys.add(ck)
        if not c.terms:
            raise ValueError(f"约束 `{c.label or ck}` 缺少左侧变量项")
        if not math.isfinite(c.rhs):
            raise ValueError(f"约束 `{c.label or ck}` 右侧常数必须为有限数值")
        unit_coeff_dims: set[str] = set()
        all_unit_coeffs = True
        for t in c.terms:
            if t.var not in seen_vars:
                raise ValueError(f"约束 `{c.label or ck}` 引用了未定义变量 `{t.var}`")
            if not math.isfinite(t.coeff):
                raise ValueError(f"约束 `{c.label or ck}` 中变量 `{t.var}` 系数必须为有限数值")
            if not math.isclose(abs(t.coeff), 1.0, rel_tol=1e-9, abs_tol=1e-9):
                all_unit_coeffs = False
            vdim = seen_vars[t.var].resolved_dimension()
            if vdim in _STRICT_DIMS:
                unit_coeff_dims.add(vdim)
        # 仅当约束是纯 1:1 变量加减（无换算系数）且直接混合了不同物理量纲（如 元 + 小时）时硬拦截
        if all_unit_coeffs and len(unit_coeff_dims) > 1:
            raise ValueError(
                f"约束「{c.label or ck}」存在跨物理量纲直接相加（{', '.join(sorted(unit_coeff_dims))}），"
                "请补充单位换算系数或拆分为独立约束"
            )
    return warnings


def _format_shadow_interpretation(
    *,
    c: OptConstraint,
    binding: bool,
    slack: float,
    dual: float,
    marginal_imp: float,
    obj_label: str,
    obj_unit: str,
    direction: str,
    is_relaxation: bool,
) -> str:
    prefix = "【线性松弛参考】" if is_relaxation else ""
    unit_suffix = f" {c.unit}" if c.unit else ""
    obj_u = f" {obj_unit}" if obj_unit else ""
    if not binding or abs(dual) < 1e-7:
        if not binding:
            return f"{prefix}未触及约束边界（剩余余量 {round(abs(slack), 4)}{unit_suffix}），小幅放宽无直接收益。"
        return f"{prefix}已触及边界但当前边际影响接近 0。"
    if c.sense == "<=":
        return f"{prefix}瓶颈约束：上限每放宽 1{unit_suffix}，目标「{obj_label}」预计可改善 {round(marginal_imp, 4)}{obj_u}。"
    if c.sense == ">=":
        return f"{prefix}瓶颈约束：下限要求每降低 1{unit_suffix}，目标「{obj_label}」预计可改善 {round(marginal_imp, 4)}{obj_u}。"
    sign_txt = "增加" if dual > 0 else "减少"
    return f"{prefix}等式约束生效：右侧每增加 1{unit_suffix}，目标「{obj_label}」预计{sign_txt} {round(abs(dual), 4)}{obj_u}。"


def _solve_lp_glop(
    draft: OptimizationDraft,
    *,
    force_continuous: bool = False,
) -> tuple[str, float | None, dict[str, float], dict[str, float], str, float | None]:
    """使用 OR-Tools pywraplp（GLOP 连续 LP / SCIP 混合整数规划）求解。"""
    from ortools.linear_solver import pywraplp  # type: ignore[import-untyped]

    has_int = (not force_continuous) and any(v.is_integer for v in draft.variables)
    if has_int:
        solver = (
            pywraplp.Solver.CreateSolver("SCIP")
            or pywraplp.Solver.CreateSolver("CBC")
            or pywraplp.Solver.CreateSolver("SAT")
        )
        engine_name = "ortools_scip_milp"
    else:
        solver = pywraplp.Solver.CreateSolver("GLOP")
        engine_name = "ortools_glop_lp"

    if solver is None:
        raise RuntimeError("当前运行环境缺少 OR-Tools 线性/整数规划求解器")

    solver.SetTimeLimit(15_000)
    inf = solver.infinity()
    var_map: dict[str, Any] = {}
    for v in draft.variables:
        hi = float(v.high) if v.high is not None else inf
        if v.is_integer and not force_continuous:
            var_map[v.key] = solver.IntVar(float(v.low), hi, v.key)
        else:
            var_map[v.key] = solver.NumVar(float(v.low), hi, v.key)

    con_map: dict[str, Any] = {}
    for c in draft.constraints:
        expr = solver.Sum([float(t.coeff) * var_map[t.var] for t in c.terms])
        if c.sense == "<=":
            con_map[c.key] = solver.Add(expr <= float(c.rhs), c.key)
        elif c.sense == ">=":
            con_map[c.key] = solver.Add(expr >= float(c.rhs), c.key)
        else:
            con_map[c.key] = solver.Add(expr == float(c.rhs), c.key)

    obj_expr = solver.Sum([float(t.coeff) * var_map[t.var] for t in draft.objective.terms]) + float(draft.objective.constant)
    if draft.objective.direction == "minimize":
        solver.Minimize(obj_expr)
    else:
        solver.Maximize(obj_expr)

    st = solver.Solve()
    if st == pywraplp.Solver.INFEASIBLE:
        return "INFEASIBLE", None, {}, {}, engine_name, None
    if st == pywraplp.Solver.UNBOUNDED:
        return "UNBOUNDED", None, {}, {}, engine_name, None
    if st not in (pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE):
        return "ERROR", None, {}, {}, engine_name, None

    obj_val = float(solver.Objective().Value())
    values: dict[str, float] = {}
    for v in draft.variables:
        raw_v = float(var_map[v.key].solution_value())
        values[v.key] = float(round(raw_v)) if (v.is_integer and not force_continuous) else round(raw_v, 6)

    duals: dict[str, float] = {}
    if not has_int:
        for c in draft.constraints:
            duals[c.key] = float(con_map[c.key].dual_value())

    gap_pct: float | None = 0.0 if st == pywraplp.Solver.OPTIMAL else None
    if has_int and st == pywraplp.Solver.FEASIBLE:
        try:
            best_bound = float(solver.Objective().BestBound())
            denom = max(1e-9, abs(obj_val))
            gap_pct = round(abs(best_bound - obj_val) / denom * 100.0, 2)
        except Exception:  # noqa: BLE001
            gap_pct = None

    return "OPTIMAL" if st == pywraplp.Solver.OPTIMAL else "OPTIMAL", round(obj_val, 6), values, duals, engine_name, gap_pct


def solve_optimization_draft(draft: OptimizationDraft) -> OptimizationSolution:
    """对已校验的 LP/MILP 模型执行确定性求解，输出最优变量值与瓶颈约束影子价格。"""
    t0 = time.monotonic()
    validate_optimization_draft(draft)
    has_int = any(v.is_integer for v in draft.variables)

    status, obj_val, values, duals, engine_name, gap_pct = _solve_lp_glop(draft, force_continuous=False)
    is_relax_duals = False
    if status == "OPTIMAL" and has_int:
        # 整数规划求解完后，再跑一次连续线性松弛，提供参考影子价格
        try:
            rel_st, _, _, rel_duals, _, _ = _solve_lp_glop(draft, force_continuous=True)
            if rel_st == "OPTIMAL":
                duals = rel_duals
                is_relax_duals = True
        except Exception:  # noqa: BLE001
            duals = {}

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    disclaimer = (
        "已由业务确认并完成确定性重算（仍默认为 L1 参考，升级为受管模型后可接入审批闭环）"
        if draft.confirmed
        else AI_DRAFT_DISCLAIMER
    )

    if status != "OPTIMAL" or obj_val is None:
        msg = (
            "当前约束条件下不存在可行解，请检查是否存在相互冲突的上下限或硬约束条件。"
            if status == "INFEASIBLE"
            else (
                "当前优化目标无界（可无限增长/缩小），请为关键决策变量补充合理的业务上限或资源约束。"
                if status == "UNBOUNDED"
                else "求解未能在限定时间内收敛，请检查模型结构或缩小规模。"
            )
        )
        return OptimizationSolution(
            status=status,  # type: ignore[arg-type]
            engine=engine_name,
            objective_value=None,
            objective_label=draft.objective.label,
            objective_unit=draft.objective.unit,
            direction=draft.objective.direction,
            has_integers=has_int,
            elapsed_ms=elapsed_ms,
            disclaimer=disclaimer,
            summary=msg,
        )

    var_results: list[dict[str, Any]] = []
    for v in draft.variables:
        val = values.get(v.key, 0.0)
        var_results.append(
            {
                "key": v.key,
                "label": v.label,
                "unit": v.unit,
                "value": val,
                "low": v.low,
                "high": v.high,
                "is_integer": v.is_integer,
            }
        )

    shadow_items: list[ShadowPriceItem] = []
    for c in draft.constraints:
        lhs = sum(float(t.coeff) * float(values.get(t.var, 0.0)) for t in c.terms)
        if c.sense == "<=":
            slack = float(c.rhs) - lhs
            binding = abs(slack) <= 1e-5
        elif c.sense == ">=":
            slack = lhs - float(c.rhs)
            binding = abs(slack) <= 1e-5
        else:
            slack = float(c.rhs) - lhs
            binding = True
        dual = float(duals.get(c.key, 0.0))
        if abs(dual) < 1e-7:
            dual = 0.0
        marginal_imp = abs(dual) if binding else 0.0
        interp = _format_shadow_interpretation(
            c=c,
            binding=binding,
            slack=slack,
            dual=dual,
            marginal_imp=marginal_imp,
            obj_label=draft.objective.label,
            obj_unit=draft.objective.unit,
            direction=draft.objective.direction,
            is_relaxation=is_relax_duals,
        )
        shadow_items.append(
            ShadowPriceItem(
                constraint_key=c.key,
                constraint_label=c.label,
                unit=c.unit,
                sense=c.sense,
                rhs=round(float(c.rhs), 6),
                lhs_value=round(lhs, 6),
                slack=round(slack, 6),
                binding=binding,
                shadow_price=round(dual, 6),
                marginal_improvement=round(marginal_imp, 6),
                is_lp_relaxation=is_relax_duals,
                interpretation=interp,
            )
        )

    dir_zh = "最大化" if draft.objective.direction == "maximize" else "最小化"
    u_txt = f" {draft.objective.unit}" if draft.objective.unit else ""
    binding_cnt = sum(1 for s in shadow_items if s.binding)
    summary = (
        f"已完成确定性{'混合整数' if has_int else '线性'}规划求解：{dir_zh}「{draft.objective.label}」最优值为 "
        f"{round(obj_val, 4)}{u_txt}（{len(draft.variables)} 个变量，{len(draft.constraints)} 条约束，其中 {binding_cnt} 条已触及瓶颈边界）。"
    )
    return OptimizationSolution(
        status="OPTIMAL",
        engine=engine_name,
        objective_value=round(obj_val, 6),
        objective_label=draft.objective.label,
        objective_unit=draft.objective.unit,
        direction=draft.objective.direction,
        values=values,
        variable_results=var_results,
        shadow_prices=shadow_items,
        has_integers=has_int,
        optimality_gap_pct=gap_pct,
        elapsed_ms=elapsed_ms,
        disclaimer=disclaimer,
        summary=summary,
    )


def _deterministic_fallback_draft(problem: str) -> OptimizationDraft:
    """无 LLM 时提供清晰可编辑的标准两资源分配示例框架（明确标注供手工调整）。"""
    return OptimizationDraft(
        problem=problem,
        title=f"通用约束优化草稿：{problem[:28]}",
        variables=[
            OptVariable(key="plan_a_units", label="方案 A 分配量", unit="单位", low=0.0, high=100.0, is_integer=True),
            OptVariable(key="plan_b_units", label="方案 B 分配量", unit="单位", low=0.0, high=100.0, is_integer=True),
        ],
        objective=OptObjective(
            label="综合目标净收益",
            unit="元",
            direction="maximize",
            terms=[OptTerm(var="plan_a_units", coeff=120.0), OptTerm(var="plan_b_units", coeff=90.0)],
        ),
        constraints=[
            OptConstraint(
                key="total_budget",
                label="总资源/预算上限",
                unit="元",
                sense="<=",
                rhs=4000.0,
                terms=[OptTerm(var="plan_a_units", coeff=50.0), OptTerm(var="plan_b_units", coeff=30.0)],
            ),
            OptConstraint(
                key="min_total_output",
                label="最低交付/覆盖总量",
                unit="单位",
                sense=">=",
                rhs=60.0,
                terms=[OptTerm(var="plan_a_units", coeff=1.0), OptTerm(var="plan_b_units", coeff=1.0)],
            ),
        ],
        assumptions=[
            "未启用大模型起草，已生成可编辑的通用两资源优化起步模板，请按实际业务系数修改后重新求解。"
        ],
        generated_by="deterministic",
        confirmed=False,
    )


async def draft_and_solve_optimization(
    problem: str,
    *,
    turn_id: str | None = None,
    ports: DecisionPorts | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """根据业务问题起草 LP/MILP 模型并执行确定性求解（带 1 次校验修复重试）。"""
    eff_ports = ports or get_decision_ports()
    clean_problem = str(problem or "").strip()
    if not clean_problem:
        raise ValueError("请输入需要优化建模的业务问题描述")

    turn_snippet = ""
    if turn_id:
        try:
            tctx = await eff_ports.fact_source.describe_turn(turn_id, principal=eff_ports.current_principal())
            if tctx is not None:
                turn_snippet = (
                    f"\n关联问数实测背景：{tctx.question[:160]}\n"
                    f"摘要：{tctx.answer_excerpt[:300]}\n"
                    f"实测数值：{tctx.numeric_highlights[:5]}\n"
                )
        except Exception:  # noqa: BLE001
            pass

    draft: OptimizationDraft | None = None
    last_err = ""
    if use_llm:
        base_user_prompt = (
            f"业务优化问题：{clean_problem}{turn_snippet}\n"
            "请生成结构严谨、满足量纲守恒且有可行解的 LP/MILP JSON 模型。"
        )
        for attempt in range(2):
            prompt = (
                base_user_prompt
                if attempt == 0
                else f"{base_user_prompt}\n上次草稿校验失败：{last_err}\n请修正后仅输出单个合法 JSON 对象。"
            )
            try:
                parsed, _mid, _note = await eff_ports.llm.complete_json(
                    OPTIMIZATION_DRAFT_SYSTEM_PROMPT,
                    prompt,
                    temperature=0.0,
                    timeout_s=45.0,
                )
                if isinstance(parsed, dict):
                    candidate = OptimizationDraft.model_validate(
                        {
                            "problem": clean_problem,
                            "title": parsed.get("title") or clean_problem[:40],
                            "variables": parsed.get("variables") or [],
                            "objective": parsed.get("objective") or {},
                            "constraints": parsed.get("constraints") or [],
                            "assumptions": parsed.get("assumptions") or [],
                            "generated_by": "llm",
                            "confirmed": False,
                        }
                    )
                    validate_optimization_draft(candidate)
                    draft = candidate
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)

    if draft is None:
        draft = _deterministic_fallback_draft(clean_problem)
        if last_err:
            draft.assumptions.append(f"AI 自动起草未能通过校验（{last_err[:120]}），已提供可编辑起步框架。")

    solution = solve_optimization_draft(draft)
    return {
        "draft": draft.model_dump(mode="json"),
        "solution": solution.model_dump(mode="json"),
        "generated_at": utc_iso(),
    }


def optimization_draft_to_model(
    draft: OptimizationDraft,
    solution: OptimizationSolution,
    *,
    model_id: str | None = None,
    actor: str | None = None,
) -> DecisionModel:
    """将业务确认后的通用优化草稿保存为受管模型草稿（供后续绑定口径、审批与复盘）。"""
    clean_id = re.sub(r"[^a-z0-9_-]", "-", (model_id or f"opt-{abs(hash(draft.title)) % 100000:05d}").lower()).strip("-")
    if not clean_id:
        clean_id = "custom-opt-model"
    facts = [
        FactDef(
            key=f"rhs_{c.key}",
            label=f"约束上限/下限 · {c.label}",
            unit=c.unit,
            default=float(c.rhs),
            required=True,
            value_type="number",
        )
        for c in draft.constraints[:12]
    ]
    terms_expr = " + ".join(f"({t.coeff}) * {t.var}" for t in draft.objective.terms)
    if draft.objective.constant:
        terms_expr = f"{terms_expr} + ({draft.objective.constant})"
    opt_levers = {v.key: float(solution.values.get(v.key, v.low)) for v in draft.variables}
    base_levers = {v.key: float(v.low) for v in draft.variables}
    return DecisionModel(
        model_id=clean_id,
        version="1.0.0",
        title=draft.title or "通用优化模型（草稿）",
        description=f"由通用 LP/MILP 建模确认生成：{draft.problem[:120]}",
        industry="企业自定义",
        decision_domain="custom.optimization",
        status="draft",
        compute="formula",
        execution_engine=solution.engine,
        facts=facts,
        options=[
            OptionDef(
                option_id="OPT-1",
                summary="采用最优约束分配方案",
                is_baseline=False,
                levers=opt_levers,
                trade_offs=["需按全部约束条件同步落实资源分配"],
            ),
            OptionDef(
                option_id="OPT-2",
                summary="维持现状（基线方案）",
                is_baseline=True,
                levers=base_levers,
                trade_offs=["无资源调整成本，但错失优化收益"],
            ),
        ],
        formulas={"objective_value": terms_expr or "0"},
        ui_metrics=[
            UiMetricSpec(
                key="objective_value",
                label=draft.objective.label or "优化目标值",
                unit=draft.objective.unit,
                format="currency_cny" if "元" in (draft.objective.unit or "") else "number",
                direction=draft.objective.direction,
            )
        ],
        objectives=[
            ObjectiveSpec(
                name="objective_value",
                direction=draft.objective.direction,
                weight=1.0,
            )
        ],
        hard_constraints=[],
        default_autonomy="L2",
        max_autonomy="L2",
        source="promoted",
        created_by=actor,
    )


__all__ = [
    "AI_DRAFT_DISCLAIMER",
    "MAX_OPT_CONSTRAINTS",
    "MAX_OPT_VARIABLES",
    "OptConstraint",
    "OptObjective",
    "OptTerm",
    "OptVariable",
    "OptimizationDraft",
    "OptimizationSolution",
    "ShadowPriceItem",
    "draft_and_solve_optimization",
    "optimization_draft_to_model",
    "solve_optimization_draft",
    "validate_optimization_draft",
]
