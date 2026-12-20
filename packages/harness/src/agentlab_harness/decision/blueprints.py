"""13o. `decision.blueprints` — 企业受管决策蓝图库（Decision Blueprints）与一键固化持久化存储。

将临时可行的决策建模沉淀为可版本化、可复用、可审计的企业决策资产（对标平台受管口径与受管工作流）：
- 内置 4 套跨行业标准决策蓝图（商业园区/门店主题活动、SaaS 续费定价、多渠道预算分配、服务/算力扩容 SLA）；
- 支持企业自定义创建、发布、实例化蓝图（实例化时自动绑定受管口径 `metric://` 与实体 `entity://` 并通过量纲与 AST 校验）；
- 支持将任意已验证的 Ad-hoc 决策单一键固化为受管企业决策蓝图（`solidify_from_log`）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agentlab_harness.decision.constraints import ConstraintSyntaxError, validate_expression_ast
from agentlab_harness.decision.schema import utc_iso
from agentlab_harness.decision.semantics import infer_dimension, validate_formula_dimensions


def _builtin_blueprints() -> list[dict[str, Any]]:
    """内置 4 套跨行业标准受管蓝图（零制造业偏科，均含明确量纲与正 ROI 经济底线）。"""
    return [
        {
            "blueprint_id": "bp_venue_event_ops",
            "key": "venue_event_ops",
            "version": "1.0.0",
            "name": "商业园区 / 门店主题活动与客流增长评估",
            "industry": "商业运营与文旅零售",
            "description": "围绕真实客流基线（人/人次）对比主题快闪、精准试点与常规运营，内置预算红线与正净贡献经济护栏。",
            "status": "published",
            "builtin": True,
            "decision_domain": "general.scenario_decision",
            "method_id": "universal-scenario-decision@1.0.0",
            "approver_role": "园区/门店运营负责人与财务分析联合审批",
            "default_autonomy": "L2",
            "bound_metrics": [],
            "bound_entities": [],
            "fact_definitions": [
                {"key": "baseline_metric", "label": "基准周期客流量", "unit": "人", "dimension": "count", "is_percent": False, "default_value": 20000.0, "is_assumption": True, "hint": "建议绑定真实客流受管口径"},
                {"key": "action_budget_cny", "label": "全量活动投入预算", "unit": "元", "dimension": "currency", "is_percent": False, "default_value": 60000.0, "is_assumption": True, "hint": "场地、搭建、推广与人力总预算"},
                {"key": "target_uplift_pct", "label": "全量方案预期客流提升", "unit": "%", "dimension": "rate", "is_percent": True, "default_value": 0.18, "is_assumption": True, "hint": "参考过往同类活动真实增幅"},
                {"key": "unit_economic_value_cny", "label": "单客综合商业贡献", "unit": "元/人", "dimension": "unit_value", "is_percent": False, "default_value": 30.0, "is_assumption": True, "hint": "客单消费/商户分成折算的单人贡献"},
            ],
            "policy_definitions": [
                {"key": "max_investment_cny", "label": "单次活动预算红线上限", "unit": "元", "is_percent": False, "default_value": 120000.0, "hint": "超过上限的方案不可推荐"},
            ],
            "options_spec": [
                {
                    "option_id": "OPT-1",
                    "summary": "主题快闪 + 全渠道联名推广（100% 计划预算全量推进）",
                    "is_baseline": False,
                    "params": {"uplift_factor": 1.0, "budget_ratio": 1.0, "execution_risk": 0.12},
                    "trade_offs": ["客流拉动峰值最高，但单次现金预算与天气/客流波动敞口最大"],
                },
                {
                    "option_id": "OPT-2",
                    "summary": "周末高峰/夜间延时精准试点（55% 计划预算定向激活）",
                    "is_baseline": False,
                    "params": {"uplift_factor": 0.72, "budget_ratio": 0.55, "execution_risk": 0.05},
                    "trade_offs": ["单位获客成本最低、抗波动能力最强，但总客流峰值低于全量投入"],
                },
                {
                    "option_id": "OPT-3",
                    "summary": "维持常规运营不新增专项预算（基线对照方案）",
                    "is_baseline": True,
                    "params": {"uplift_factor": 0.0, "budget_ratio": 0.0, "execution_risk": 0.0},
                    "trade_offs": ["零预算消耗与亏损风险，但难以扭转淡季或周末客流回落"],
                },
            ],
            "metric_formulas": {
                "projected_metric": "baseline_metric * max(0.3, 1 + target_uplift_pct * uplift_factor * (1 + demand_shock) - execution_risk * max(0, risk_shock))",
                "incremental_metric": "projected_metric - baseline_metric",
                "action_spend_cny": "action_budget_cny * budget_ratio * (1 + cost_shock)",
                "estimated_net_value_cny": "incremental_metric * unit_economic_value_cny - action_spend_cny",
            },
            "ui_metrics_spec": [
                {"key": "projected_metric", "label": "预计周期客流量", "unit": "人", "format": "number", "direction": "maximize"},
                {"key": "incremental_metric", "label": "预计新增客流", "unit": "人", "format": "number", "direction": "maximize"},
                {"key": "action_spend_cny", "label": "预计活动预算", "unit": "元", "format": "currency_cny", "direction": "minimize"},
                {"key": "estimated_net_value_cny", "label": "预计综合净贡献", "unit": "元", "format": "currency_cny", "direction": "maximize"},
            ],
            "objectives": [
                {"name": "estimated_net_value_cny", "direction": "maximize", "weight": 0.6},
                {"name": "projected_metric", "direction": "maximize", "weight": 0.4},
            ],
            "hard_constraints": [
                "action_spend_cny <= policy_max_investment_cny",
                "projected_metric >= baseline_metric * 0.85",
            ],
            "stress_distributions": [
                {"variable": "demand_shock", "label": "外部客流与活动响应波动", "kind": "normal", "mean": 0.0, "std": 0.14, "low": -0.45, "high": 0.45, "apply_mode": "absolute"},
                {"variable": "cost_shock", "label": "搭建与执行成本超支波动", "kind": "triangular", "mean": 0.03, "std": 0.06, "low": -0.08, "mode": 0.02, "high": 0.22, "apply_mode": "absolute"},
                {"variable": "risk_shock", "label": "客流转化不及预期风险", "kind": "normal", "mean": 0.0, "std": 0.20, "low": -0.4, "high": 0.8, "apply_mode": "absolute"},
            ],
        },
        {
            "blueprint_id": "bp_saas_pricing_retention",
            "key": "saas_pricing_retention",
            "version": "1.0.0",
            "name": "SaaS / 会员续费折扣与分层定价权衡",
            "industry": "软件服务与订阅商业",
            "description": "评估激进年付折扣、分层阶梯优惠、定向提价升级与维持原价对净利、营收与毛利率的影响。",
            "status": "published",
            "builtin": True,
            "decision_domain": "general.scenario_decision",
            "method_id": "universal-scenario-decision@1.0.0",
            "approver_role": "商业化负责人与财务总监联合审批",
            "default_autonomy": "L2",
            "bound_metrics": [],
            "bound_entities": [],
            "fact_definitions": [
                {"key": "base_revenue", "label": "基准周期续费/订阅营收", "unit": "元", "dimension": "currency", "is_percent": False, "default_value": 2000000.0, "is_assumption": True},
                {"key": "base_cost", "label": "基准周期交付与服务成本", "unit": "元", "dimension": "currency", "is_percent": False, "default_value": 1240000.0, "is_assumption": True},
            ],
            "policy_definitions": [
                {"key": "min_margin_rate", "label": "最低净利率红线", "unit": "%", "is_percent": True, "default_value": 0.15},
                {"key": "max_investment_cny", "label": "权益与促销投入上限", "unit": "元", "is_percent": False, "default_value": 200000.0},
            ],
            "options_spec": [
                {"option_id": "OPT-1", "summary": "激进年付让利（统一 85 折拉动短期回款与续费）", "is_baseline": False, "params": {"price_change_pct": -0.15, "volume_uplift_pct": 0.24, "churn_delta_pct": -0.03, "campaign_cost_cny": 60000.0}, "trade_offs": ["回款最快，但单位毛利率明显承压"]},
                {"option_id": "OPT-2", "summary": "分层精细化定价（高价值客群稳价 + 阶梯优惠 6%）", "is_baseline": False, "params": {"price_change_pct": -0.06, "volume_uplift_pct": 0.12, "churn_delta_pct": -0.02, "campaign_cost_cny": 30000.0}, "trade_offs": ["兼顾净利与留存，抗价格弹性波动最稳健"]},
                {"option_id": "OPT-3", "summary": "维持现行定价不变（基线对照方案）", "is_baseline": True, "params": {"price_change_pct": 0.0, "volume_uplift_pct": 0.0, "churn_delta_pct": 0.0, "campaign_cost_cny": 0.0}, "trade_offs": ["零客群摩擦，但未释放续费提效空间"]},
            ],
            "metric_formulas": {
                "projected_revenue_cny": "base_revenue * (1 + price_change_pct) * max(0.2, 1 + volume_uplift_pct * (1 + demand_shock) - churn_delta_pct * (1 + risk_shock))",
                "net_value_cny": "projected_revenue_cny - base_cost * max(0.3, 1 + volume_uplift_pct * 0.55) * (1 + cost_shock) - campaign_cost_cny",
                "margin_rate": "net_value_cny / max(1, projected_revenue_cny)",
                "cash_outflow_cny": "campaign_cost_cny",
            },
            "ui_metrics_spec": [
                {"key": "net_value_cny", "label": "预计净利", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                {"key": "projected_revenue_cny", "label": "预计营收", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                {"key": "margin_rate", "label": "净利率", "unit": "%", "format": "percent", "direction": "maximize"},
                {"key": "cash_outflow_cny", "label": "促销权益投入", "unit": "元", "format": "currency_cny", "direction": "minimize"},
            ],
            "objectives": [
                {"name": "net_value_cny", "direction": "maximize", "weight": 0.65},
                {"name": "margin_rate", "direction": "maximize", "weight": 0.35},
            ],
            "hard_constraints": [
                "margin_rate >= policy_min_margin_rate",
                "cash_outflow_cny <= policy_max_investment_cny",
            ],
            "stress_distributions": [
                {"variable": "demand_shock", "label": "价格弹性与续费响应波动", "kind": "normal", "mean": 0.0, "std": 0.14, "low": -0.5, "high": 0.5, "apply_mode": "absolute"},
                {"variable": "cost_shock", "label": "履约与服务成本波动", "kind": "triangular", "mean": 0.02, "std": 0.05, "low": -0.08, "mode": 0.01, "high": 0.18, "apply_mode": "absolute"},
                {"variable": "risk_shock", "label": "客户流失敏感度波动", "kind": "normal", "mean": 0.0, "std": 0.25, "low": -0.5, "high": 1.0, "apply_mode": "absolute"},
            ],
        },
        {
            "blueprint_id": "bp_channel_budget_alloc",
            "key": "channel_budget_alloc",
            "version": "1.0.0",
            "name": "多渠道营销与增长预算最优分配",
            "industry": "全行业通用",
            "description": "基于边际收益递减 KKT 求解器，在单渠道份额红线与综合 ROI 约束下求取多方向最优资金配置。",
            "status": "published",
            "builtin": True,
            "decision_domain": "general.resource_allocation",
            "method_id": "universal-resource-allocation@1.0.0",
            "approver_role": "增长负责人与财务预算委员会审批",
            "default_autonomy": "L2",
            "bound_metrics": [],
            "bound_entities": [],
            "fact_definitions": [
                {"key": "total_budget_cny", "label": "可分配总预算", "unit": "元", "dimension": "currency", "is_percent": False, "default_value": 1000000.0, "is_assumption": True},
                {"key": "bucket_a_roi", "label": "核心高回报方向边际 ROI", "unit": "倍", "dimension": "scalar", "is_percent": False, "default_value": 3.2, "is_assumption": True},
                {"key": "bucket_b_roi", "label": "老客留存复购方向边际 ROI", "unit": "倍", "dimension": "scalar", "is_percent": False, "default_value": 2.6, "is_assumption": True},
                {"key": "bucket_c_roi", "label": "新渠道探索方向边际 ROI", "unit": "倍", "dimension": "scalar", "is_percent": False, "default_value": 2.1, "is_assumption": True},
            ],
            "policy_definitions": [
                {"key": "max_single_bucket_share", "label": "单一方向最大份额红线", "unit": "%", "is_percent": True, "default_value": 0.55},
                {"key": "min_blended_roi", "label": "最低综合 ROI 红线", "unit": "倍", "is_percent": False, "default_value": 1.5},
            ],
            "options_spec": [],
            "metric_formulas": {},
            "ui_metrics_spec": [],
            "objectives": [
                {"name": "net_value_cny", "direction": "maximize", "weight": 0.7},
                {"name": "portfolio_volatility", "direction": "minimize", "weight": 0.3},
            ],
            "hard_constraints": [
                "max_bucket_share <= policy_max_single_bucket_share",
                "blended_roi >= policy_min_blended_roi",
            ],
            "stress_distributions": [
                {"variable": "roi_env_shock_pct", "label": "大盘 ROI 波动", "kind": "normal", "mean": 0.0, "std": 0.14, "low": -0.45, "high": 0.45, "apply_mode": "absolute"},
                {"variable": "execution_cost_overrun_pct", "label": "投放执行超支波动", "kind": "triangular", "mean": 0.03, "std": 0.06, "low": -0.05, "mode": 0.01, "high": 0.20, "apply_mode": "absolute"},
            ],
        },
        {
            "blueprint_id": "bp_service_capacity_sla",
            "key": "service_capacity_sla",
            "version": "1.0.0",
            "name": "服务 / 排班 / 算力扩容与 SLA 违约权衡",
            "industry": "运营服务与基础设施",
            "description": "面对业务峰值波动，对比全量固定扩容、核心扩容加弹性外包与维持现状在成本与违约损失间的平衡。",
            "status": "published",
            "builtin": True,
            "decision_domain": "general.scenario_decision",
            "method_id": "universal-scenario-decision@1.0.0",
            "approver_role": "运营交付总监与财务经理审批",
            "default_autonomy": "L2",
            "bound_metrics": [],
            "bound_entities": [],
            "fact_definitions": [
                {"key": "base_revenue", "label": "基准周期业务收入", "unit": "元", "dimension": "currency", "is_percent": False, "default_value": 2000000.0, "is_assumption": True},
                {"key": "base_cost", "label": "基准周期运营成本", "unit": "元", "dimension": "currency", "is_percent": False, "default_value": 1300000.0, "is_assumption": True},
                {"key": "sla_penalty_base", "label": "峰值 SLA 违约/客诉风险敞口", "unit": "元", "dimension": "currency", "is_percent": False, "default_value": 160000.0, "is_assumption": True},
            ],
            "policy_definitions": [
                {"key": "min_margin_rate", "label": "最低净利率红线", "unit": "%", "is_percent": True, "default_value": 0.12},
                {"key": "max_investment_cny", "label": "扩容固定投入上限", "unit": "元", "is_percent": False, "default_value": 320000.0},
            ],
            "options_spec": [
                {"option_id": "OPT-1", "summary": "全量固定扩容（+35% 容量，最大化消除高峰违约）", "is_baseline": False, "params": {"fixed_expand_cost": 208000.0, "sla_reduction": 0.88, "revenue_capture": 0.09}, "trade_offs": ["服务最稳，但淡季固定闲置成本偏高"]},
                {"option_id": "OPT-2", "summary": "核心扩容 + 弹性外包/伸缩（+20% 固定 + 峰值兜底）", "is_baseline": False, "params": {"fixed_expand_cost": 117000.0, "sla_reduction": 0.72, "revenue_capture": 0.07}, "trade_offs": ["弹性性价比最佳，极端长峰值有少量溢价"]},
                {"option_id": "OPT-3", "summary": "维持现有容量不扩容（基线对照方案）", "is_baseline": True, "params": {"fixed_expand_cost": 0.0, "sla_reduction": 0.0, "revenue_capture": 0.0}, "trade_offs": ["零新增固定开支，但高峰面临违约赔付与流失"]},
            ],
            "metric_formulas": {
                "sla_loss_cny": "sla_penalty_base * max(0, 1 - sla_reduction) * max(0.2, 1 + demand_shock * 1.6 + risk_shock)",
                "net_value_cny": "base_revenue * (1 + revenue_capture * (1 + demand_shock)) - base_cost * (1 + cost_shock) - fixed_expand_cost - sla_loss_cny",
                "margin_rate": "net_value_cny / max(1, base_revenue * (1 + revenue_capture * (1 + demand_shock)))",
                "cash_outflow_cny": "fixed_expand_cost",
            },
            "ui_metrics_spec": [
                {"key": "net_value_cny", "label": "预计净收益", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                {"key": "sla_loss_cny", "label": "预计 SLA 违约损失", "unit": "元", "format": "currency_cny", "direction": "minimize"},
                {"key": "margin_rate", "label": "净利率", "unit": "%", "format": "percent", "direction": "maximize"},
                {"key": "cash_outflow_cny", "label": "新增固定投入", "unit": "元", "format": "currency_cny", "direction": "minimize"},
            ],
            "objectives": [
                {"name": "net_value_cny", "direction": "maximize", "weight": 0.6},
                {"name": "sla_loss_cny", "direction": "minimize", "weight": 0.4},
            ],
            "hard_constraints": [
                "margin_rate >= policy_min_margin_rate",
                "cash_outflow_cny <= policy_max_investment_cny",
            ],
            "stress_distributions": [
                {"variable": "demand_shock", "label": "业务峰值流量/工单波动", "kind": "lognormal", "mean": 0.0, "std": 0.16, "low": -0.35, "high": 0.80, "apply_mode": "absolute"},
                {"variable": "cost_shock", "label": "人力与资源费率波动", "kind": "normal", "mean": 0.02, "std": 0.05, "low": -0.10, "high": 0.25, "apply_mode": "absolute"},
                {"variable": "risk_shock", "label": "SLA 违约放大系数", "kind": "triangular", "mean": 0.05, "std": 0.15, "low": -0.20, "mode": 0.0, "high": 0.60, "apply_mode": "absolute"},
            ],
        },
    ]


class DecisionBlueprintStore:
    """受管企业决策蓝图持久化仓库（支持独立运行与主平台共享目录，原子写盘）。"""

    def __init__(self, storage_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._storage_dir = storage_dir
        self._custom: dict[str, dict[str, Any]] = {}
        self._builtins: dict[str, dict[str, Any]] = {bp["blueprint_id"]: bp for bp in _builtin_blueprints()}
        self._load()

    def _file_path(self) -> Path | None:
        if self._storage_dir is None:
            return None
        return self._storage_dir / "decision_blueprints.json"

    def _load(self) -> None:
        fp = self._file_path()
        if fp is None or not fp.exists():
            return
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item.get("blueprint_id"):
                        self._custom[str(item["blueprint_id"])] = item
        except Exception:  # noqa: BLE001
            pass

    def _save(self) -> None:
        fp = self._file_path()
        if fp is None:
            return
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.with_suffix(".tmp")
        tmp.write_text(json.dumps(list(self._custom.values()), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, fp)

    def list(self, *, status: str | None = None, industry: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            merged = list(self._custom.values()) + list(self._builtins.values())
        out: list[dict[str, Any]] = []
        for bp in merged:
            if status and bp.get("status") != status:
                continue
            if industry and industry.lower() not in str(bp.get("industry") or "").lower():
                continue
            out.append(dict(bp))
        out.sort(key=lambda x: (bool(x.get("builtin", False)), str(x.get("updated_at") or x.get("name") or "")))
        return out

    def get(self, blueprint_id_or_key: str) -> dict[str, Any] | None:
        needle = str(blueprint_id_or_key or "").strip()
        if not needle:
            return None
        with self._lock:
            if needle in self._custom:
                return dict(self._custom[needle])
            if needle in self._builtins:
                return dict(self._builtins[needle])
            for bp in (*self._custom.values(), *self._builtins.values()):
                if bp.get("key") == needle:
                    return dict(bp)
        return None

    def create(self, payload: Mapping[str, Any], *, actor: str = "operator") -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("蓝图名称不能为空")
        formulas = dict(payload.get("metric_formulas") or {})
        constraints = [str(c).strip() for c in (payload.get("hard_constraints") or []) if str(c).strip()]
        for mk, expr in formulas.items():
            try:
                validate_expression_ast(str(expr))
            except ConstraintSyntaxError as exc:
                raise ValueError(f"蓝图公式 `{mk}` 语法或安全性校验失败：{exc}") from exc
        for c in constraints:
            try:
                validate_expression_ast(c)
            except ConstraintSyntaxError as exc:
                raise ValueError(f"蓝图硬约束 `{c}` 校验失败：{exc}") from exc

        var_dims: dict[str, Any] = {}
        for fdef in (payload.get("fact_definitions") or []):
            if isinstance(fdef, Mapping) and fdef.get("key"):
                var_dims[str(fdef["key"])] = fdef.get("dimension") or infer_dimension(
                    unit=str(fdef.get("unit") or ""),
                    key=str(fdef["key"]),
                    label=str(fdef.get("label") or ""),
                )
        if formulas:
            dim_check = validate_formula_dimensions(formulas, var_dims, constraints)
            if not dim_check["ok"]:
                raise ValueError("蓝图量纲校验未通过：" + "；".join(i["message"] for i in dim_check["issues"]))

        raw_key = str(payload.get("key") or "").strip()
        clean_key = re.sub(r"[^a-z0-9_]", "_", raw_key.lower()) if raw_key else f"bp_{uuid.uuid4().hex[:8]}"
        bp_id = str(payload.get("blueprint_id") or f"bp_{uuid.uuid4().hex[:10]}")
        now = utc_iso()
        record = {
            "blueprint_id": bp_id,
            "key": clean_key,
            "version": str(payload.get("version") or "1.0.0"),
            "name": name[:80],
            "industry": str(payload.get("industry") or "企业自定义").strip()[:40],
            "description": str(payload.get("description") or "").strip()[:240],
            "status": str(payload.get("status") or "published"),
            "builtin": False,
            "decision_domain": str(payload.get("decision_domain") or "general.scenario_decision"),
            "method_id": str(payload.get("method_id") or "universal-scenario-decision@1.0.0"),
            "approver_role": str(payload.get("approver_role") or "业务负责人与财务分析联合审批"),
            "default_autonomy": str(payload.get("default_autonomy") or "L2"),
            "bound_metrics": [str(x) for x in (payload.get("bound_metrics") or []) if str(x).strip()],
            "bound_entities": [str(x) for x in (payload.get("bound_entities") or []) if str(x).strip()],
            "fact_definitions": list(payload.get("fact_definitions") or []),
            "policy_definitions": list(payload.get("policy_definitions") or []),
            "options_spec": list(payload.get("options_spec") or []),
            "metric_formulas": formulas,
            "ui_metrics_spec": list(payload.get("ui_metrics_spec") or []),
            "objectives": list(payload.get("objectives") or []),
            "hard_constraints": constraints,
            "stress_distributions": list(payload.get("stress_distributions") or []),
            "source_decision_id": payload.get("source_decision_id"),
            "created_by": actor,
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._custom[bp_id] = record
            self._save()
        return dict(record)

    def delete(self, blueprint_id: str) -> bool:
        with self._lock:
            if blueprint_id in self._builtins:
                raise ValueError("内置标准决策蓝图不可删除")
            if blueprint_id not in self._custom:
                return False
            del self._custom[blueprint_id]
            self._save()
            return True

    def solidify_from_log(
        self,
        log_record: Mapping[str, Any],
        *,
        name: str | None = None,
        industry: str = "企业固化蓝图",
        description: str = "",
        actor: str = "operator",
    ) -> dict[str, Any]:
        """将任意已验证的决策单记录一键固化为可版本化、可复用的受管企业决策蓝图。"""
        req = dict(log_record.get("request") or {})
        out = dict(log_record.get("output") or {})
        facts = dict(log_record.get("facts_snapshot") or req.get("facts") or {})
        policy = dict(log_record.get("policy_snapshot") or req.get("policy_overrides") or {})

        bp_name = (name or "").strip() or f"固化蓝图：{str(log_record.get('trigger_event') or log_record.get('decision_id') or '')[:32]}"
        fact_defs: list[dict[str, Any]] = []
        for k, v in facts.items():
            if str(k).startswith("_") or not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            dim = infer_dimension(key=str(k))
            fact_defs.append(
                {
                    "key": str(k),
                    "label": str(k),
                    "unit": "%" if dim == "rate" else ("元" if dim == "currency" else ""),
                    "dimension": dim,
                    "is_percent": dim == "rate",
                    "default_value": float(v),
                    "is_assumption": True,
                }
            )
        policy_defs = [
            {
                "key": str(k),
                "label": str(k),
                "unit": "%" if infer_dimension(key=str(k)) == "rate" else "元",
                "is_percent": infer_dimension(key=str(k)) == "rate",
                "default_value": float(v),
            }
            for k, v in policy.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        ]
        ctx_refs = list(req.get("context_refs") or [])
        return self.create(
            {
                "name": bp_name,
                "industry": industry,
                "description": description or f"由已验证决策单 `{log_record.get('decision_id')}` 一键固化沉淀的标准蓝图",
                "decision_domain": str(log_record.get("decision_domain") or req.get("decision_domain") or "general.scenario_decision"),
                "method_id": str(log_record.get("method_id") or req.get("method_id") or "universal-scenario-decision@1.0.0"),
                "approver_role": str(out.get("required_approver_role") or "业务负责人与财务分析联合审批"),
                "default_autonomy": str(out.get("autonomy_level") or "L2"),
                "bound_metrics": [r for r in ctx_refs if str(r).startswith("metric://")],
                "bound_entities": [r for r in ctx_refs if str(r).startswith("entity://")],
                "fact_definitions": fact_defs,
                "policy_definitions": policy_defs,
                "options_spec": list(facts.get("options_spec") or []),
                "metric_formulas": dict(facts.get("metric_formulas") or {}),
                "ui_metrics_spec": list((out.get("ui_schema") or {}).get("primary_metrics") or facts.get("ui_metrics_spec") or []),
                "objectives": list(req.get("objectives") or []),
                "hard_constraints": list(req.get("hard_constraints") or []),
                "stress_distributions": list((req.get("simulation_config") or {}).get("stress_distributions") or []),
                "source_decision_id": log_record.get("decision_id"),
            },
            actor=actor,
        )
