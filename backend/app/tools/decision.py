"""企业决策智能平台内置只读计算工具：`decision_methods`、`decision_evaluate`、`decision_simulate`。

将企业决策确定性求解器与十万级向量化仿真内核直接挂载到「问数据」与编排 Agent 工具链：
- 仅执行确定性计算、反事实仿真与 SHA-256 证据落盘，绝不跳过人工审批执行外部写回；
- 评估产出的 `DecisionOutput` 自动作为 `decision_snapshot` 工件关联到当前 `ctx.run_id`，
  以便问数据轮次在回答下方直接渲染交互式决策方案对比卡片，并一键带入 `/decisions` 发起审批或深度推演；
- 严格遵守 `deps.restricted()` 与 `owner` 隔离边界，跨账号不可模拟他人决策记录。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.api import deps
from app.core.artifact_store import put_json
from app.tools.registry import ToolContext, ToolGuide, register

DECISION_METHODS = "decision_methods"
DECISION_EVALUATE = "decision_evaluate"
DECISION_SIMULATE = "decision_simulate"
DECISION_TOOLS = (DECISION_METHODS, DECISION_EVALUATE, DECISION_SIMULATE)

DECISION_SNAPSHOT_KIND = "decision_snapshot"

DECISION_GUIDE = ToolGuide(
    id="enterprise_decision.method@1",
    text=(
        "【企业规范性决策纪律】\n"
        "当用户提出「应该选哪个方案 / 要不要打折或提价 / 预算怎么分配 / 要不要接急单 / 怎么处置库存 / 要不要扩容」等规范性决策问题时：\n"
        "1. 严禁由模型心算财务、利润、毛利率、ROI 或约束结果；\n"
        "2. 先调用 `metric_query` 或 `db_query__` 从真实数据源获取基准客观事实，再调用 `decision_methods` 确认适用的求解方法；\n"
        "3. 优先匹配垂直行业求解器；若属于 SaaS 定价、运营增长、人力扩容、通用投资或跨行业预算分配，请直接选用 "
        "`universal-scenario-decision@1.0.0`（支持自定义 `options_spec` 与 `metric_formulas`）或 `universal-resource-allocation@1.0.0`；\n"
        "4. 调用 `decision_evaluate` 输出多方案对比、硬约束校验、十万级风险分布与基线对照，再结合业务语境清晰向用户呈现利弊权衡与审批建议。"
    ),
)


class DecisionMethodsArgs(BaseModel):
    domain: str | None = Field(default=None, description="可选：按决策域过滤（留空列出全部通用与行业求解器）")


class DecisionEvaluateArgs(BaseModel):
    decision_domain: str = Field(
        default="",
        description="决策域，如 general.scenario_decision、general.resource_allocation、commercial.channel_promotion、manufacturing.order_acceptance",
    )
    method_id: str | None = Field(default=None, description="可选：指定求解方法 ID（如 universal-scenario-decision@1.0.0）")
    autonomy_level: Literal["L1", "L2", "L3", "L4"] | None = Field(default=None, description="可选：自动化等级，默认 L2")
    trigger_event: str = Field(default="", description="触发本次决策的业务问题摘要")
    facts: dict[str, Any] = Field(default_factory=dict, description="基于真实数据或用户输入整理的客观业务事实键值对（严禁伪造）")
    context_refs: list[str] = Field(default_factory=list, description="可选：关联的 metric://、entity://、caliber://、sql:// 上下文指针")
    fact_bindings: dict[str, str] = Field(default_factory=dict, description="可选：事实字段到 metric:// 或 sql:// 的实时拉数绑定")
    objectives: list[dict[str, Any]] = Field(default_factory=list, description="可选：优化目标列表 [{name, direction, weight}]")
    hard_constraints: list[str] = Field(default_factory=list, description="可选：硬约束表达式列表")
    policy_overrides: dict[str, Any] = Field(default_factory=dict, description="可选：策略红线覆盖参数")
    assumptions_override: dict[str, Any] = Field(default_factory=dict, description="可选：业务假设参数覆盖")
    mc_trials: int = Field(default=2000, ge=0, le=20000, description="蒙特卡洛模拟次数（默认 2,000，上限 20,000；模型未声明分布时忽略）")
    shadow: bool = Field(default=False, description="是否以演练模式评估")


class DecisionSimulateArgs(BaseModel):
    decision_id: str = Field(description="已评估生成的决策 ID（dec_…）")
    assumptions_override: dict[str, Any] = Field(default_factory=dict, description="可选：反事实假设覆盖")
    policy_overrides: dict[str, Any] = Field(default_factory=dict, description="可选：策略红线覆盖")
    facts_override: dict[str, Any] = Field(default_factory=dict, description="可选：反事实业务事实覆盖")
    mc_trials: int = Field(default=2000, ge=0, le=20000, description="压力测试模拟次数（默认 2,000，上限 20,000）")


def _resolve_owner(ctx: ToolContext) -> tuple[str | None, bool]:
    principal = deps.current_principal()
    owner = principal.username or getattr(principal, "user_id", None) or ctx.started_by or None
    return owner, bool(deps.restricted())


@register(
    name=DECISION_METHODS,
    description="列出所有已注册的企业决策确定性求解器（含跨行业通用情景/预算分配求解器与垂直行业求解器）、必填事实与硬约束说明",
    category="decision",
    args_schema=DecisionMethodsArgs,
    dangerous=False,
    needs_context=True,
    guide=DECISION_GUIDE,
)
async def run_decision_methods(ctx: ToolContext, domain: str | None = None) -> dict[str, Any]:
    import app.harness  # noqa: F401
    from agentlab_harness.decision import get_active_decision_engine

    _ = ctx
    methods = get_active_decision_engine().registry.list_methods(domain=domain)
    return {
        "count": len(methods),
        "methods": [
            {
                "method_id": m["method_id"],
                "decision_domain": m["decision_domain"],
                "title": m["title"],
                "description": m["description"],
                "required_facts": m["required_facts"],
                "default_objectives": m["default_objectives"],
                "default_hard_constraints": m["default_hard_constraints"],
                "supports_vectorized_mc": m.get("supports_vectorized_mc", False),
            }
            for m in methods
        ],
    }


@register(
    name=DECISION_EVALUATE,
    description="调用企业决策确定性求解器执行 7 阶段评估、硬约束门禁与向量化蒙特卡洛风险仿真，输出带基线对照与证据链的候选行动方案（严禁模型心算）",
    category="decision",
    args_schema=DecisionEvaluateArgs,
    dangerous=False,
    needs_context=True,
    guide=DECISION_GUIDE,
)
async def run_decision_evaluate(
    ctx: ToolContext,
    decision_domain: str = "",
    method_id: str | None = None,
    autonomy_level: str | None = None,
    trigger_event: str = "",
    facts: dict[str, Any] | None = None,
    context_refs: list[str] | None = None,
    fact_bindings: dict[str, str] | None = None,
    objectives: list[dict[str, Any]] | None = None,
    hard_constraints: list[str] | None = None,
    policy_overrides: dict[str, Any] | None = None,
    assumptions_override: dict[str, Any] | None = None,
    mc_trials: int = 10000,
    shadow: bool = False,
) -> dict[str, Any]:
    import app.harness  # noqa: F401
    from agentlab_harness.decision import DecisionRequest, get_active_decision_engine

    owner, _ = _resolve_owner(ctx)
    req_payload: dict[str, Any] = {
        "decision_domain": decision_domain or ("general.scenario_decision" if not method_id else ""),
        "method_id": method_id,
        "autonomy_level": autonomy_level,
        "trigger_event": trigger_event,
        "facts": dict(facts or {}),
        "context_refs": list(context_refs or []),
        "fact_bindings": dict(fact_bindings or {}),
        "objectives": list(objectives or []),
        "hard_constraints": list(hard_constraints or []),
        "policy_overrides": dict(policy_overrides or {}),
        "assumptions_override": dict(assumptions_override or {}),
        "simulation_config": {
            "mode": "monte_carlo",
            "mc_trials": max(0, min(200_000, int(mc_trials))),
            "run_monte_carlo": mc_trials > 0,
            "probe_margins": True,
            "compute_minimal_fixes": True,
        },
        "shadow": shadow,
        "actor": owner,
    }
    req = DecisionRequest.model_validate(req_payload)
    out = await get_active_decision_engine().evaluate(req, persist=True, seal=False, owner=owner)
    out_dict = out.model_dump()

    if ctx.run_id:
        try:
            await put_json(
                out_dict,
                kind=DECISION_SNAPSHOT_KIND,
                run_id=ctx.run_id,
                node_id=ctx.node_id or "agent1",
                meta={
                    "decision_id": out.decision_id,
                    "status": out.status,
                    "method_id": out.method_used.method_id if out.method_used else None,
                    "recommended_option_id": out.recommended_option_id,
                },
            )
        except Exception:  # noqa: BLE001
            pass

    return {
        "decision_id": out.decision_id,
        "status": out.status,
        "decision_domain": out.decision_domain,
        "method_used": out.method_used.model_dump() if out.method_used else None,
        "recommended_option_id": out.recommended_option_id,
        "baseline_option_id": out.baseline_option_id,
        "options": [o.model_dump() for o in out.options],
        "simulation_summary": out.simulation_summary.model_dump() if out.simulation_summary else None,
        "missing_inputs": [m.model_dump() for m in out.missing_inputs],
        "refusal_reason": out.refusal_reason,
        "hitl_required": out.hitl_required,
        "required_approver_role": out.required_approver_role,
        "decision_url": f"/decisions/{out.decision_id}",
    }


@register(
    name=DECISION_SIMULATE,
    description="基于已有决策单执行 What-If 反事实假设推演与十万级向量化压力测试（无副作用，不触发外部写回）",
    category="decision",
    args_schema=DecisionSimulateArgs,
    dangerous=False,
    needs_context=True,
    guide=DECISION_GUIDE,
)
async def run_decision_simulate(
    ctx: ToolContext,
    decision_id: str,
    assumptions_override: dict[str, Any] | None = None,
    policy_overrides: dict[str, Any] | None = None,
    facts_override: dict[str, Any] | None = None,
    mc_trials: int = 50000,
) -> dict[str, Any]:
    import app.harness  # noqa: F401
    from agentlab_harness.decision import get_active_decision_engine

    owner, is_restr = _resolve_owner(ctx)
    eng = get_active_decision_engine()
    if is_restr:
        rec = await eng.get_record(decision_id)
        if rec is None:
            raise ValueError(f"决策 `{decision_id}` 不存在或无权访问")
        if not owner or (rec.get("owner") != owner and rec.get("owner_key") != owner):
            raise PermissionError("没有权限推演其他账号的决策记录")

    out = await eng.simulate(
        decision_id,
        assumptions_override=dict(assumptions_override or {}),
        policy_overrides=dict(policy_overrides or {}),
        facts_override=dict(facts_override or {}),
        simulation_config={
            "mode": "monte_carlo",
            "mc_trials": max(0, min(20_000, int(mc_trials))),
            "run_monte_carlo": mc_trials > 0,
        },
    )
    return {
        "decision_id": decision_id,
        "status": out.status,
        "recommended_option_id": out.recommended_option_id,
        "options": [o.model_dump() for o in out.options],
        "simulation_summary": out.simulation_summary.model_dump() if out.simulation_summary else None,
    }
