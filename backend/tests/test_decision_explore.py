"""路径 A 假设推演工作表（`decision.explore`）单元测试：

覆盖：
- `measured`（实测）与 `assumption`（假设）来源强隔离（LLM 无法伪造实测来源）；
- AST 安全性与跨量纲加减拦截；
- 龙卷风单因素敏感性、二分盈亏平衡临界点与决定性假设（`decisive_assumptions`）；
- 一键升级为受管 `DecisionModel` 草稿并通过黄金样例校验。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agentlab_harness.decision.adapters.local import (
    CallableLLMPort,
    LocalCatalogPort,
    LocalFactSource,
    build_local_ports,
)
from agentlab_harness.decision.explore import (
    create_worksheet,
    evaluate_worksheet,
    promote_worksheet_to_model,
    rebuild_worksheet,
)
from agentlab_harness.decision.governed import GovernedDecisionEngine
from agentlab_harness.decision.ports import MetricInfo, TurnContext


@pytest.mark.asyncio
async def test_worksheet_preserves_measured_provenance_from_turn_and_metric(tmp_path: Path) -> None:
    turn = TurnContext(
        turn_id="turn_footfall_001",
        question="最近三个月门店日均客流是多少",
        query_count=1,
        tables=["store_daily_traffic"],
        numeric_highlights=[
            {"column": "visitor_count", "source": "retail_db", "count": 90, "mean": 12000.0, "latest": 11500.0}
        ],
        matched_metrics=[{"key": "daily_visitors", "name": "日均客流", "unit": "人", "actionable": True}],
    )
    metric = MetricInfo(
        key="daily_visitors",
        name="日均客流",
        unit="人",
        actionable=True,
        stats={"count": 90, "mean": 12500.0, "latest": 11800.0},
    )
    ports = build_local_ports(
        storage_dir=tmp_path,
        fact_source=LocalFactSource(turns={"turn_footfall_001": turn}),
        catalog=LocalCatalogPort(metrics=[metric]),
    )

    ws = await create_worksheet("如何才能够提升门店客流量？", turn_id="turn_footfall_001", ports=ports, use_llm=False)
    assert ws.turn_id == "turn_footfall_001"
    measured = [p for p in ws.parameters if p.provenance == "measured"]
    assumptions = [p for p in ws.parameters if p.provenance == "assumption"]
    assert len(measured) == 1
    assert measured[0].value == pytest.approx(12500.0)
    assert "metric://daily_visitors" in measured[0].source
    assert len(assumptions) >= 2
    assert any(o.is_baseline for o in ws.options)

    ev = evaluate_worksheet(ws)
    assert ev.best_option_id in {o.option_id for o in ws.options}
    assert ev.baseline_option_id is not None
    assert len(ev.tornado) == len(ws.parameters)
    assert len(ev.break_even) >= 1
    assert len(ev.decisive_assumptions) >= 1


@pytest.mark.asyncio
async def test_worksheet_rejects_dimensional_violation_from_llm_and_records_failure(tmp_path: Path) -> None:
    metric = MetricInfo(
        key="store_visitors",
        name="客流量",
        unit="人",
        actionable=True,
        stats={"count": 30, "mean": 5000.0, "latest": 5100.0},
    )
    prompts_seen: list[str] = []

    async def bad_unit_llm(system: str, user: str) -> dict[str, Any]:
        prompts_seen.append(user)
        return {
            "assumption_parameters": [
                {"key": "budget_cny", "label": "推广预算", "unit": "元", "value": 20000, "range": [5000, 50000]},
            ],
            "options": [
                {"option_id": "OPT-1", "summary": "方案一", "is_baseline": False, "levers": {"mult": 1.0}},
                {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "levers": {"mult": 0.0}},
            ],
            # 明显跨量纲加减：人 + 元，必须被量纲校验器拒收
            "formulas": {"broken_score": "baseline_metric + budget_cny * mult"},
            "outcome_key": "broken_score",
        }

    ports = build_local_ports(
        storage_dir=tmp_path,
        catalog=LocalCatalogPort(metrics=[metric]),
        llm=CallableLLMPort(bad_unit_llm, model_id="bad-llm"),
    )
    ws = await create_worksheet("如何提升客流量", ports=ports, use_llm=True)
    # 1. 自修重试提示中必须包含出错公式原文与变量量纲推断
    assert len(prompts_seen) == 2
    assert "baseline_metric + budget_cny * mult" in prompts_seen[1]
    assert "variable_dimensions" in prompts_seen[1]
    # 2. 两次均失败时绝不静默换成占位模板，而是记录 build_status="failed" 且无方案、无领先排名
    assert ws.build_status == "failed"
    assert ws.template_mode is False
    assert ws.build_failure is not None
    assert ws.build_failure.stage == "repair_retry"
    assert "baseline_metric + budget_cny * mult" in ws.build_failure.reason
    assert ws.build_failure.draft_excerpt and "broken_score" in ws.build_failure.draft_excerpt
    assert ws.options == []
    assert ws.formulas == {}
    ev = evaluate_worksheet(ws)
    assert ev.build_status == "failed"
    assert ev.best_option_id is None
    with pytest.raises(ValueError, match="建模未成功"):
        promote_worksheet_to_model(ws)


@pytest.mark.asyncio
async def test_worksheet_overrides_and_promote_passes_golden_check(tmp_path: Path) -> None:
    ports = build_local_ports(storage_dir=tmp_path)
    # 1. 离线模板标记 template_mode=True，支持滑块试算，但禁止直接升级为受管模型
    ws_tpl = await create_worksheet("预算 8 万元如何提升门店月营收", ports=ports, use_llm=False)
    assert ws_tpl.template_mode is True
    assert ws_tpl.build_status == "ready"

    ev_default = evaluate_worksheet(ws_tpl)
    assert ev_default.template_mode is True
    ev_low_uplift = evaluate_worksheet(ws_tpl, overrides={"target_uplift_pct": 0.01})
    assert ev_low_uplift.best_option_id == ev_low_uplift.baseline_option_id
    assert ev_default.per_option["OPT-1"][ev_default.outcome_key] != ev_low_uplift.per_option["OPT-1"][ev_low_uplift.outcome_key]

    with pytest.raises(ValueError, match="通用示例框架不可直接升级"):
        promote_worksheet_to_model(ws_tpl)

    # 2. 业务建模成功的非示例工作表可升级为受管模型并通过黄金样例校验，且描述不含「草稿」
    async def good_rev_llm(_system: str, _user: str) -> dict[str, Any]:
        return {
            "action_title": "门店月营收提升推演",
            "objectives": [{"key": "net_value_cny", "label": "预计净增量收益", "unit": "元", "direction": "maximize", "weight": 1.0}],
            "assumption_parameters": [
                {"key": "base_revenue", "label": "月基准营收", "unit": "元", "value": 1000000, "range": [500000, 1800000]},
                {"key": "gross_margin", "label": "毛利率", "unit": "%", "value": 0.35, "range": [0.15, 0.60]},
                {"key": "budget_cny", "label": "活动预算", "unit": "元", "value": 80000, "range": [20000, 160000]},
            ],
            "options": [
                {"option_id": "OPT-1", "summary": "全量营销", "is_baseline": False, "levers": {"uplift": 0.16, "spend_ratio": 1.0}},
                {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "levers": {"uplift": 0.0, "spend_ratio": 0.0}},
            ],
            "formulas": {
                "inc_rev_cny": "base_revenue * uplift",
                "spend_cny": "budget_cny * spend_ratio",
                "net_value_cny": "inc_rev_cny * gross_margin - spend_cny",
            },
            "ui_metrics": [
                {"key": "net_value_cny", "label": "预计净增量收益", "unit": "元", "format": "currency_cny", "direction": "maximize"},
            ],
        }

    llm_ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(good_rev_llm, model_id="rev-llm"))
    ws = await create_worksheet("预算 8 万元如何提升门店月营收", ports=llm_ports, use_llm=True)
    assert ws.template_mode is False
    assert ws.build_status == "ready"

    promoted = promote_worksheet_to_model(
        ws,
        model_id="retail-rev-growth-draft",
        title="门店营收提升受管模型",
        industry="商业零售",
        approver_role="区域总监审批",
    )
    assert promoted.model_id == "retail-rev-growth-draft"
    assert promoted.status == "draft"
    assert "草稿" not in promoted.description
    assert promoted.simulation is None  # 升级草稿默认不跑无依据的蒙特卡洛

    engine = GovernedDecisionEngine(ports=llm_ports)
    golden = await engine.verify_golden_cases(promoted)
    assert len(golden) == 1
    assert golden[0]["passed"] is True


@pytest.mark.asyncio
async def test_worksheet_from_ask_data_lookup_rewrites_action_title(tmp_path: Path) -> None:
    turn = TurnContext(
        turn_id="turn_lookup_002",
        question="昨天门店客流量是多少？",
        query_count=1,
        tables=["store_daily_traffic"],
        numeric_highlights=[
            {"column": "visitor_count", "source": "retail_db", "count": 30, "mean": 8200.0, "latest": 7900.0}
        ],
        matched_metrics=[{"key": "daily_visitors", "name": "门店日客流量", "unit": "人", "actionable": True}],
    )
    metric = MetricInfo(
        key="daily_visitors",
        name="门店日客流量",
        unit="人",
        actionable=True,
        stats={"count": 30, "mean": 8200.0, "latest": 7900.0},
    )

    # 1. 无 LLM 时，纯查数问句应自动改写为围绕实测指标的行动推演标题，同时保留原问题在 turn_summary
    ports_offline = build_local_ports(
        storage_dir=tmp_path / "offline",
        fact_source=LocalFactSource(turns={"turn_lookup_002": turn}),
        catalog=LocalCatalogPort(metrics=[metric]),
    )
    ws_offline = await create_worksheet(
        "昨天门店客流量是多少？",
        turn_id="turn_lookup_002",
        ports=ports_offline,
        use_llm=False,
    )
    assert ws_offline.problem != "昨天门店客流量是多少？"
    assert "门店日客流量" in ws_offline.problem
    assert ws_offline.turn_summary is not None
    assert ws_offline.turn_summary["question"] == "昨天门店客流量是多少？"

    # 2. 有 LLM 且返回 action_title 时，优先采用 LLM 改写的行动目标标题
    async def good_llm(system: str, user: str) -> dict[str, Any]:
        return {
            "action_title": "如何提升周末门店日均客流量",
            "assumption_parameters": [
                {"key": "promo_budget_cny", "label": "促销预算", "unit": "元", "value": 30000, "range": [10000, 80000]},
                {"key": "unit_val_cny", "label": "客均贡献", "unit": "元/人", "value": 25, "range": [10, 60]},
            ],
            "options": [
                {"option_id": "OPT-1", "summary": "周末全渠道引流", "is_baseline": False, "levers": {"uplift": 0.18, "spend_ratio": 1.0}},
                {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "levers": {"uplift": 0.0, "spend_ratio": 0.0}},
            ],
            "formulas": {
                "incremental_visitors": "baseline_metric * uplift",
                "action_spend_cny": "promo_budget_cny * spend_ratio",
                "net_value_cny": "incremental_visitors * unit_val_cny - action_spend_cny",
            },
            "outcome_key": "net_value_cny",
        }

    ports_llm = build_local_ports(
        storage_dir=tmp_path / "llm",
        fact_source=LocalFactSource(turns={"turn_lookup_002": turn}),
        catalog=LocalCatalogPort(metrics=[metric]),
        llm=CallableLLMPort(good_llm, model_id="test-llm"),
    )
    ws_llm = await create_worksheet(
        "昨天门店客流量是多少？",
        turn_id="turn_lookup_002",
        ports=ports_llm,
        use_llm=True,
    )
    assert ws_llm.problem == "如何提升周末门店日均客流量"
    assert ws_llm.generated_by == "llm"


@pytest.mark.asyncio
async def test_chinese_column_keys_never_produce_underscores_and_strip_percent_mul_100(tmp_path: Path) -> None:
    turn = TurnContext(
        turn_id="turn_cn_001",
        question="你应该在这里查询数据",
        root_question="张园最近一天的客流情况如何",
        query_count=2,
        tables=["footfall_daily_stat"],
        numeric_highlights=[
            {"column": "大张园总客流", "source": "db", "count": 4, "mean": 56000.0, "latest": 49267.0, "min": 32809.0, "max": 76694.0},
            {"column": "张园合计", "source": "db", "count": 4, "mean": 25120.0, "latest": 19176.0, "min": 19176.0, "max": 35891.0},
        ],
    )

    async def llm_with_pct_mul_100(system: str, user: str) -> dict[str, Any]:
        # 校验上下文已包含 root_question 与稳定非下划线键 measured_1
        assert "张园最近一天的客流情况如何" in user
        assert "____" not in user
        return {
            "action_title": "提升商业街区运营方月度净收益",
            "objectives": [
                {"key": "net_value_cny", "label": "运营方月净增收益", "unit": "元", "direction": "maximize", "weight": 1.0}
            ],
            "hard_constraints": [],
            "assumption_parameters": [
                {"key": "take_rate", "label": "运营方抽成比例", "unit": "%", "value": 0.12, "range": [0.06, 0.20]},
                {"key": "spend_per_visitor_cny", "label": "转化客均消费", "unit": "元/人次", "value": 30.0, "range": [15.0, 60.0]},
            ],
            "lever_meta": {
                "lift_rate": {"label": "预期客流拉动率", "unit": "%"},
                "promo_cost_cny": {"label": "月度活动预算", "unit": "元"},
            },
            "options": [
                {
                    "option_id": "OPT-1",
                    "summary": "主题营销引流",
                    "is_baseline": False,
                    "levers": {"lift_rate": 0.12, "promo_cost_cny": 50000.0},
                    "pros": ["增量客流明确"],
                    "cons": ["依赖活动转化"],
                },
                {
                    "option_id": "OPT-2",
                    "summary": "维持现状",
                    "is_baseline": True,
                    "levers": {"lift_rate": 0.0, "promo_cost_cny": 0.0},
                    "pros": ["零投入"],
                    "cons": ["无增量"],
                },
            ],
            "formulas": {
                "inc_flow": "measured_1 * lift_rate * 30",
                "gross_take_cny": "inc_flow * spend_per_visitor_cny * take_rate",
                "net_value_cny": "gross_take_cny - promo_cost_cny",
                # 故意写 * 100，校验器应自动剥离为小数比率避免前端重复乘 100
                "roi_percent": "net_value_cny / max(promo_cost_cny, 1) * 100",
            },
            "ui_metrics": [
                {"key": "net_value_cny", "label": "运营方月净增收益", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                {"key": "roi_percent", "label": "投入回报率", "unit": "%", "format": "percent", "direction": "maximize"},
            ],
        }

    ports = build_local_ports(
        storage_dir=tmp_path,
        fact_source=LocalFactSource(turns={"turn_cn_001": turn}),
        llm=CallableLLMPort(llm_with_pct_mul_100, model_id="mock-llm"),
    )
    ws = await create_worksheet("你应该在这里查询数据", turn_id="turn_cn_001", ports=ports, use_llm=True)
    # 无任何 ____ 键；未被引用的 baseline_metric 自动归入 unused_measured_parameters
    assert all(p.key != "____" and not set(p.key) == {"_"} for p in ws.parameters)
    assert any(p.key == "measured_1" and p.provenance == "measured" for p in ws.parameters)
    assert any(p.key == "baseline_metric" for p in ws.unused_measured_parameters)
    assert ws.turn_summary is not None
    assert ws.turn_summary["root_question"] == "张园最近一天的客流情况如何"
    # `* 100` 已被自动规范去掉
    assert "* 100" not in ws.formulas["roi_percent"]
    ev = evaluate_worksheet(ws)
    assert ev.per_option["OPT-1"]["roi_percent"] < 50.0  # 比率尺度而非乘了 100 的数值


def test_minimize_objective_hard_constraints_pareto_and_rank_flip_consistency() -> None:
    """产线产能缺口场景：验证 minimize 目标、硬约束一票否决、多目标权重/词典序、帕累托前沿与胜负翻转一致。"""
    from agentlab_harness.decision.model import OptionDef, Parameter, UiMetricSpec, Worksheet, WorksheetObjective

    ws = Worksheet(
        worksheet_id="ws_line_b_gap",
        problem="B 线下周产能缺口 600 件：加班、外协还是延期？",
        parameters=[
            Parameter(key="gap_qty", label="产能缺口", unit="件", value=600.0, provenance="measured", source="MES", range=(200.0, 1000.0), dimension="count"),
            Parameter(key="base_hours", label="基础班次工时", unit="小时", value=80.0, provenance="measured", source="MES", range=(60.0, 100.0), dimension="duration"),
            Parameter(key="takt_per_hour", label="产线节拍", unit="件/小时", value=25.0, provenance="measured", source="MES", range=(20.0, 30.0), dimension="throughput"),
            Parameter(key="overtime_cost_per_h", label="加班小时成本", unit="元/小时", value=450.0, provenance="assumption", source="AI 建议值", range=(200.0, 900.0), dimension="unit_value"),
            Parameter(key="outsource_unit_cost", label="外协单件成本", unit="元/件", value=28.0, provenance="assumption", source="AI 建议值", range=(10.0, 60.0), dimension="unit_value"),
        ],
        options=[
            OptionDef(
                option_id="OPT-OVERTIME",
                summary="周末加班补足 600 件",
                is_baseline=False,
                levers={"ot_hours": 24.0, "outsource_ratio": 0.0, "delay_days": 0.0},
                pros=["零交期延误"],
                cons=["产线负荷偏高"],
            ),
            OptionDef(
                option_id="OPT-OUTSOURCE",
                summary="外协加工补足 600 件",
                is_baseline=False,
                levers={"ot_hours": 0.0, "outsource_ratio": 1.0, "delay_days": 0.0},
                pros=["产线零超负荷、零延误"],
                cons=["外协单件费用随市场波动"],
            ),
            OptionDef(
                option_id="OPT-DELAY",
                summary="维持现状并顺延交期（基线）",
                is_baseline=True,
                levers={"ot_hours": 0.0, "outsource_ratio": 0.0, "delay_days": 3.0},
                pros=["零额外加班/外协费用"],
                cons=["客户交期延误 3 天"],
            ),
        ],
        formulas={
            "line_utilization": "(base_hours + ot_hours) / 100",
            "extra_cost_cny": "ot_hours * overtime_cost_per_h + gap_qty * outsource_ratio * outsource_unit_cost",
            "delivery_delay_days": "delay_days",
        },
        objectives=[
            WorksheetObjective(key="delivery_delay_days", label="交期延误天数", unit="天", direction="minimize", weight=0.6),
            WorksheetObjective(key="extra_cost_cny", label="额外处置成本", unit="元", direction="minimize", weight=0.4),
        ],
        hard_constraints=["line_utilization <= 1.0"],
        ui_metrics=[
            UiMetricSpec(key="delivery_delay_days", label="交期延误天数", unit="天", format="days", direction="minimize"),
            UiMetricSpec(key="extra_cost_cny", label="额外处置成本", unit="元", format="currency_cny", direction="minimize"),
            UiMetricSpec(key="line_utilization", label="产线负荷率", unit="%", format="percent", direction="minimize"),
        ],
    )

    ev = evaluate_worksheet(ws)
    # 1. OPT-OVERTIME 利用率 = (80+24)/100 = 1.04 > 1.0 → 不可行，严禁成为推荐方案
    assert ev.feasibility["OPT-OVERTIME"].feasible is False
    assert len(ev.feasibility["OPT-OVERTIME"].violations) == 1
    assert ev.feasibility["OPT-OUTSOURCE"].feasible is True
    assert ev.feasibility["OPT-DELAY"].feasible is True
    assert ev.best_option_id != "OPT-OVERTIME"
    assert ev.best_option_id == "OPT-OUTSOURCE"
    # 两个可行方案互不支配，都在帕累托前沿
    assert set(ev.pareto_option_ids) == {"OPT-OUTSOURCE", "OPT-DELAY"}
    # 产能规则包告警 OPT-OVERTIME 利用率超 100%
    assert any(f.code == "utilization_over_100pct" and f.option_id == "OPT-OVERTIME" for f in ev.plausibility_findings)

    # 2. 切换为 lexicographic（主目标优先：交期延误天数最小，打平再比成本），降低 base_hours=70 使加班可行
    ev_lex = evaluate_worksheet(ws, overrides={"base_hours": 70.0}, ranking_mode="lexicographic")
    assert ev_lex.feasibility["OPT-OVERTIME"].feasible is True
    # OPT-OVERTIME 延误 0 天、成本 10,800 < OPT-OUTSOURCE 成本 16,800 → 加班胜出
    assert ev_lex.best_option_id == "OPT-OVERTIME"

    # 3. 龙卷风中标记 flips_winner 的参数，必须在 break_even 中存在对应的 rank_flip 临界点（彻底消除左右矛盾）
    flip_params = {b.param_key for b in ev.tornado if b.flips_winner}
    rank_flip_params = {be.param_key for be in ev.break_even if be.kind == "rank_flip"}
    assert flip_params == rank_flip_params
    assert "base_hours" in rank_flip_params

    # 4. 当约束收紧导致全部方案（含基线）均不可行时，best_option_id 必须为 None 且 no_feasible_option=True
    ws_impossible = ws.model_copy(update={"hard_constraints": ["line_utilization <= 1.0", "delivery_delay_days <= 0", "extra_cost_cny <= 5000"]})
    ev_none = evaluate_worksheet(ws_impossible)
    assert ev_none.no_feasible_option is True
    assert ev_none.best_option_id is None


def test_legacy_worksheet_zero_migration_compat() -> None:
    """加载类似线上 ws_6581264997a2 的旧工作表（无 objectives/hard_constraints，含死键 ____ 与 15x ROI）：
    应零迁移自动补齐目标、隔离死键滑块、产出胜负翻转临界点，并触发合理性告警。"""
    from agentlab_harness.decision.model import Worksheet

    legacy_raw = {
        "worksheet_id": "ws_legacy_compat",
        "problem": "提升街区高峰承接与月净收益",
        "parameters": [
            {"key": "baseline_metric", "label": "峰值客流", "unit": "人次", "value": 3241.0, "provenance": "measured", "source": "metric://peak", "range": [1620.5, 4861.5], "dimension": "count"},
            {"key": "____", "label": "实测基线（旧中文死键）", "unit": "", "value": 19176.0, "provenance": "measured", "source": "turn", "range": [9588.0, 28764.0], "dimension": "scalar"},
            {"key": "daily_flow", "label": "日客流参考", "unit": "人次", "value": 19176.0, "provenance": "assumption", "source": "AI 建议值", "range": [15000.0, 22000.0], "dimension": "count"},
            {"key": "peak_hours", "label": "每日等效高峰小时", "unit": "小时", "value": 3.5, "provenance": "assumption", "source": "AI 建议值", "range": [2.0, 6.0], "dimension": "duration"},
            {"key": "spend", "label": "人均消费", "unit": "元/人次", "value": 38.0, "provenance": "assumption", "source": "AI 建议值", "range": [20.0, 80.0], "dimension": "unit_value"},
        ],
        "options": [
            {"option_id": "opt_peak", "summary": "高峰扩容", "is_baseline": False, "levers": {"p_lift": 0.22, "o_lift": 0.05, "cost": 117600.0}, "trade_offs": ["提升大", "需人力"]},
            {"option_id": "opt_offpeak", "summary": "平峰引流", "is_baseline": False, "levers": {"p_lift": 0.08, "o_lift": 0.20, "cost": 109200.0}, "trade_offs": ["平峰改善", "依赖活动"]},
            {"option_id": "opt_base", "summary": "维持现状", "is_baseline": True, "levers": {"p_lift": 0.0, "o_lift": 0.0, "cost": 0.0}, "trade_offs": ["零投入"]},
        ],
        "formulas": {
            "peak_base": "baseline_metric * peak_hours",
            "offpeak_base": "max(daily_flow - peak_base, 0)",
            "monthly_cost_cny": "cost",
            "monthly_net_value_cny": "(peak_base * p_lift + offpeak_base * o_lift) * 30 * spend * 0.55 - cost",
        },
        "outcome_key": "monthly_net_value_cny",
        "ui_metrics": [
            {"key": "monthly_net_value_cny", "label": "月净增价值", "unit": "元", "format": "currency_cny", "direction": "maximize"},
            {"key": "monthly_cost_cny", "label": "月增量投入", "unit": "元", "format": "currency_cny", "direction": "minimize"},
        ],
    }

    ws = Worksheet.model_validate(legacy_raw)
    assert len(ws.objectives) == 1
    assert ws.objectives[0].key == "monthly_net_value_cny"
    ev = evaluate_worksheet(ws)
    assert "____" in ev.unused_measured_keys
    assert all(b.param_key != "____" for b in ev.tornado)
    # 胜负翻转临界点与龙卷风一致
    assert any(be.kind == "rank_flip" and be.param_key == "peak_hours" for be in ev.break_even)
    # 15 倍月回报 & peak_hours=6 截断边界都触发合理性告警
    codes = {f.code for f in ev.plausibility_findings}
    assert "excessive_roi_multiple" in codes
    assert "clamp_floor_at_bound" in codes


@pytest.mark.asyncio
async def test_llm_validation_failure_triggers_single_repair_retry(tmp_path: Path) -> None:
    calls = 0

    async def flaky_then_valid_llm(system: str, user: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "action_title": "降低产线停机时长",
                "objectives": [{"key": "downtime_hours", "label": "停机时长", "unit": "小时", "direction": "minimize", "weight": 1.0}],
                "assumption_parameters": [{"key": "base_down", "label": "基线停机", "unit": "小时", "value": 12.0, "range": [4.0, 24.0]}],
                "options": [
                    {"option_id": "OPT-1", "summary": "预防维护", "is_baseline": False, "levers": {"reduce": 0.4}},
                    {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "levers": {"reduce": 0.0}},
                ],
                # 首次引用了未定义变量 undefined_var
                "formulas": {"downtime_hours": "base_down * (1 - reduce) + undefined_var"},
            }
        assert "undefined_var" in user
        return {
            "action_title": "降低产线月度停机时长",
            "objectives": [{"key": "downtime_hours", "label": "停机时长", "unit": "小时", "direction": "minimize", "weight": 1.0}],
            "assumption_parameters": [{"key": "base_down", "label": "基线停机", "unit": "小时", "value": 12.0, "range": [4.0, 24.0]}],
            "options": [
                {"option_id": "OPT-1", "summary": "预防维护", "is_baseline": False, "levers": {"reduce": 0.4}},
                {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "levers": {"reduce": 0.0}},
            ],
            "formulas": {"downtime_hours": "base_down * (1 - reduce)"},
        }

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(flaky_then_valid_llm, model_id="retry-llm"))
    ws = await create_worksheet("如何降低产线停机时长", ports=ports, use_llm=True)
    assert calls == 2
    assert ws.generated_by == "llm"
    ev = evaluate_worksheet(ws)
    assert ev.best_option_id == "OPT-1"
    assert ev.outcome_direction == "minimize"


@pytest.mark.asyncio
async def test_promote_multi_objective_minimize_worksheet_publish_and_evaluate_parity(tmp_path: Path) -> None:
    """验证带多目标（含 minimize）、硬约束（含杠杆引用）和排名模式的工作表升级为受管模型后，
    黄金校验、发布与受管评估的推荐结论及可行性与路径 A 完全一致，且修改目标权重/方向保存后持久化。"""
    from agentlab_harness.decision.model import OptionDef, Parameter, UiMetricSpec, Worksheet, WorksheetObjective
    from agentlab_harness.decision.schema import DecisionRequest

    ports = build_local_ports(storage_dir=tmp_path)
    ws = Worksheet(
        worksheet_id="ws_mfg_promote_001",
        problem="B 线产能缺口 600 件：加班、外协还是延期？",
        parameters=[
            Parameter(key="base_gap_qty", label="产能缺口", unit="件", value=600.0, provenance="measured", source="MES", range=(200.0, 1000.0), dimension="count"),
            Parameter(key="base_hours", label="正常已排工时", unit="小时", value=80.0, provenance="measured", source="MES", range=(60.0, 100.0), dimension="duration"),
            Parameter(key="ot_cap_qty", label="最大加班补产量", unit="件", value=600.0, provenance="assumption", source="AI 建议值", range=(200.0, 800.0), dimension="count"),
            Parameter(key="ot_unit_cost", label="加班单件成本", unit="元/件", value=80.0, provenance="assumption", source="AI 建议值", range=(50.0, 140.0), dimension="unit_value"),
            Parameter(key="os_unit_cost", label="外协单件成本", unit="元/件", value=120.0, provenance="assumption", source="AI 建议值", range=(80.0, 180.0), dimension="unit_value"),
            Parameter(key="delay_penalty", label="延期单件违约成本", unit="元/件", value=150.0, provenance="assumption", source="AI 建议值", range=(50.0, 250.0), dimension="unit_value"),
        ],
        options=[
            OptionDef(
                option_id="OPT-OT",
                summary="全量加班补产 600 件",
                is_baseline=False,
                levers={"overtime_qty": 600.0, "outsource_qty": 0.0, "delay_qty": 0.0, "ot_hours": 24.0, "delay_days": 0.0},
                lever_meta={
                    "overtime_qty": {"label": "加班补产量", "unit": "件"},
                    "outsource_qty": {"label": "外协补产量", "unit": "件"},
                    "delay_qty": {"label": "延期量", "unit": "件"},
                    "ot_hours": {"label": "加班工时", "unit": "小时"},
                    "delay_days": {"label": "交期延误", "unit": "天"},
                },
                pros=["零延误", "单件成本低"],
                cons=["负荷偏高"],
            ),
            OptionDef(
                option_id="OPT-OS",
                summary="全量外协补产 600 件",
                is_baseline=False,
                levers={"overtime_qty": 0.0, "outsource_qty": 600.0, "delay_qty": 0.0, "ot_hours": 0.0, "delay_days": 0.0},
                lever_meta={
                    "overtime_qty": {"label": "加班补产量", "unit": "件"},
                    "outsource_qty": {"label": "外协补产量", "unit": "件"},
                    "delay_qty": {"label": "延期量", "unit": "件"},
                    "ot_hours": {"label": "加班工时", "unit": "小时"},
                    "delay_days": {"label": "交期延误", "unit": "天"},
                },
                pros=["零超载、零延误"],
                cons=["外协费用较高"],
            ),
            OptionDef(
                option_id="OPT-BASE",
                summary="维持现状全部延期（基线）",
                is_baseline=True,
                levers={"overtime_qty": 0.0, "outsource_qty": 0.0, "delay_qty": 600.0, "ot_hours": 0.0, "delay_days": 5.0},
                lever_meta={
                    "overtime_qty": {"label": "加班补产量", "unit": "件"},
                    "outsource_qty": {"label": "外协补产量", "unit": "件"},
                    "delay_qty": {"label": "延期量", "unit": "件"},
                    "ot_hours": {"label": "加班工时", "unit": "小时"},
                    "delay_days": {"label": "交期延误", "unit": "天"},
                },
                pros=["无需现场调整"],
                cons=["延误 5 天且违约成本高"],
            ),
        ],
        formulas={
            "line_utilization": "(base_hours + ot_hours) / 100",
            "extra_cost_cny": "overtime_qty * ot_unit_cost + outsource_qty * os_unit_cost + delay_qty * delay_penalty",
            "delivery_delay_days": "delay_days",
        },
        objectives=[
            WorksheetObjective(key="delivery_delay_days", label="交期延误", unit="天", direction="minimize", weight=0.6),
            WorksheetObjective(key="extra_cost_cny", label="额外成本", unit="元", direction="minimize", weight=0.4),
        ],
        ranking_mode="lexicographic",
        hard_constraints=["line_utilization <= 1.0", "overtime_qty <= ot_cap_qty"],
        ui_metrics=[
            UiMetricSpec(key="delivery_delay_days", label="交期延误", unit="天", format="days", direction="minimize"),
            UiMetricSpec(key="extra_cost_cny", label="额外成本", unit="元", format="currency_cny", direction="minimize"),
            UiMetricSpec(key="line_utilization", label="产线利用率", unit="%", format="percent", direction="minimize"),
        ],
    )

    # 保存后再读取，验证目标权重、方向与 ranking_mode 完整持久化
    await ports.repository.save_worksheet(ws.model_dump(mode="json"))
    reloaded = Worksheet.model_validate(await ports.repository.get_worksheet(ws.worksheet_id))
    assert reloaded.ranking_mode == "lexicographic"
    assert [o.direction for o in reloaded.objectives] == ["minimize", "minimize"]
    assert [o.weight for o in reloaded.objectives] == [0.6, 0.4]

    # 1. 路径 A 推演：OPT-OT 利用率 1.04 > 1.0 不可行 → OPT-OS 胜出
    ev_a = evaluate_worksheet(reloaded)
    assert ev_a.feasibility["OPT-OT"].feasible is False
    assert ev_a.best_option_id == "OPT-OS"

    # 2. 升级为受管模型 → 校验黄金样例 → 发布 → 执行路径 B 受管评估，结论必须与路径 A 完全一致
    promoted = promote_worksheet_to_model(
        reloaded,
        model_id="mfg-line-b-gap-promoted",
        title="B 线产能缺口受管决策模型",
        industry="制造与生产排程",
        approver_role="生产计划经理审批",
    )
    assert promoted.ranking_mode == "lexicographic"
    assert len(promoted.objectives) == 2
    assert all(o.direction == "minimize" for o in promoted.objectives)
    assert "overtime_qty <= ot_cap_qty" in promoted.hard_constraints

    engine = GovernedDecisionEngine(ports=ports)
    golden = await engine.verify_golden_cases(promoted)
    assert len(golden) == 1
    assert golden[0]["passed"] is True, f"golden failed: {golden}"

    published = promoted.model_copy(update={"status": "published"})
    await ports.repository.save_model(published.model_dump(mode="json"))

    req = DecisionRequest(
        method_id=published.model_id,
        decision_domain=published.decision_domain,
        trigger_event="B 线产能缺口受管复测",
        facts={p.key: p.value for p in reloaded.parameters},
    )
    out_b = await engine.evaluate(req, persist=False, seal=False)
    assert out_b.status == "RECOMMENDED"
    assert out_b.recommended_option_id == ev_a.best_option_id == "OPT-OS"
    opt_ot_b = next(o for o in out_b.options if o.option_id == "OPT-OT")
    assert opt_ot_b.feasible is False
    assert any("line_utilization <= 1.0" in v for v in opt_ot_b.constraint_violations)


@pytest.mark.asyncio
async def test_worksheet_llm_empty_timeout_and_exception_persist_failed_and_rebuild(tmp_path: Path) -> None:
    """模型返回空、超时、抛异常三种情况均记录 build_status='failed'、无方案无领先；
    调用 rebuild_worksheet 成功后沿用同一编号变为 ready。"""
    import asyncio

    long_problem = (
        "下月仓库拣货人手不足 3 人：雇佣临时工、从包装线内部调岗还是延长现有班次？"
        "要求拣货差错率不超过 0.5%，且当月额外人力成本尽量低"
    )

    class _EmptyLLM:
        async def complete_json(self, system: str, user: str, *, temperature: float = 0.0, timeout_s: float = 30.0):
            return None, "prod-llm", "模型「prod-llm」输出非标准 JSON"

    class _TimeoutLLM:
        async def complete_json(self, system: str, user: str, *, temperature: float = 0.0, timeout_s: float = 30.0):
            return None, "prod-llm", "模型「prod-llm」调用超时（90 秒）"

    class _RaisingLLM:
        async def complete_json(self, system: str, user: str, *, temperature: float = 0.0, timeout_s: float = 30.0):
            raise RuntimeError("upstream 502 bad gateway")

    # 1. 返回空 / 非法 JSON
    p1 = build_local_ports(storage_dir=tmp_path / "c1", llm=_EmptyLLM())
    ws1 = await create_worksheet(long_problem, ports=p1, use_llm=True)
    assert ws1.build_status == "failed"
    assert ws1.build_failure is not None
    assert ws1.build_failure.stage == "initial_generate"
    assert "非标准 JSON" in ws1.build_failure.reason
    assert ws1.options == []
    assert evaluate_worksheet(ws1).best_option_id is None
    assert len(ws1.problem) <= 36
    assert ws1.source_problem == long_problem

    # 2. 超时
    p2 = build_local_ports(storage_dir=tmp_path / "c2", llm=_TimeoutLLM())
    ws2 = await create_worksheet(long_problem, ports=p2, use_llm=True)
    assert ws2.build_status == "failed"
    assert ws2.build_failure is not None
    assert "超时" in ws2.build_failure.reason
    assert evaluate_worksheet(ws2).best_option_id is None

    # 3. 抛异常，随后用正常 LLM 执行 rebuild_worksheet，验证沿用同一编号且恢复为 ready
    p3_fail = build_local_ports(storage_dir=tmp_path / "c3", llm=_RaisingLLM())
    ws3 = await create_worksheet(long_problem, ports=p3_fail, use_llm=True)
    assert ws3.build_status == "failed"
    assert ws3.build_failure is not None
    assert "RuntimeError" in ws3.build_failure.reason
    assert ws3.source_problem == long_problem
    orig_id = ws3.worksheet_id
    orig_created_at = ws3.created_at

    async def recovered_llm(_sys: str, user: str) -> dict[str, Any]:
        # rebuild 必须传回完整的 source_problem，而非截断标题
        assert "差错率不超过 0.5%" in user
        await asyncio.sleep(0)
        return {
            "action_title": "仓库拣货人手缺口 3 人补足方案推演",
            "objectives": [
                {"key": "extra_cost_cny", "label": "月额外人力成本", "unit": "元", "direction": "minimize", "weight": 0.6},
                {"key": "error_rate", "label": "拣货差错率", "unit": "%", "direction": "minimize", "weight": 0.4},
            ],
            "hard_constraints": ["error_rate <= 0.005"],
            "assumption_parameters": [
                {"key": "shortfall_staff", "label": "人手缺口", "unit": "人", "value": 3.0, "range": [1.0, 6.0]},
                {"key": "temp_monthly_cost", "label": "临时工人均月成本", "unit": "元/人", "value": 6500.0, "range": [4500.0, 9000.0]},
            ],
            "options": [
                {"option_id": "OPT-1", "summary": "雇佣 3 名临时工", "is_baseline": False, "levers": {"temp_ratio": 1.0, "err": 0.007}},
                {"option_id": "OPT-2", "summary": "从包装线内部调岗", "is_baseline": False, "levers": {"temp_ratio": 0.6, "err": 0.003}},
                {"option_id": "OPT-3", "summary": "维持现状不补充（基线）", "is_baseline": True, "levers": {"temp_ratio": 0.0, "err": 0.002}},
            ],
            "formulas": {
                "extra_cost_cny": "shortfall_staff * temp_monthly_cost * temp_ratio",
                "error_rate": "err",
            },
            "ui_metrics": [
                {"key": "extra_cost_cny", "label": "月额外人力成本", "unit": "元", "format": "currency_cny", "direction": "minimize"},
                {"key": "error_rate", "label": "拣货差错率", "unit": "%", "format": "percent", "direction": "minimize"},
            ],
        }

    p3_ok = build_local_ports(storage_dir=tmp_path / "c3", llm=CallableLLMPort(recovered_llm, model_id="ok-llm"))
    rebuilt = await rebuild_worksheet(orig_id, ports=p3_ok, use_llm=True)
    assert rebuilt.worksheet_id == orig_id
    assert rebuilt.created_at == orig_created_at
    assert rebuilt.build_status == "ready"
    assert rebuilt.build_failure is None
    assert rebuilt.template_mode is False
    ev_rebuilt = evaluate_worksheet(rebuilt)
    assert ev_rebuilt.feasibility["OPT-1"].feasible is False
    assert ev_rebuilt.best_option_id in ("OPT-2", "OPT-3")


@pytest.mark.asyncio
async def test_unit_normalization_and_boundary_rank_flip_copy(tmp_path: Path) -> None:
    """验证英文单位自动转中文，以及当前值就在临界点附近时给出边界敏感文案。"""
    async def english_units_llm(_sys: str, _user: str) -> dict[str, Any]:
        return {
            "action_title": "产线检修窗口时长权衡",
            "objectives": [
                {"key": "total_cost", "label": "总停机与维护成本", "unit": "cny", "direction": "minimize", "weight": 1.0},
            ],
            "assumption_parameters": [
                # 当前值正好落在翻转临界点 10 天（区间 0~20 天，1% 容差内）
                {"key": "lead_days", "label": "备件交付周期", "unit": "days", "value": 10.0, "range": [0.0, 20.0]},
                {"key": "daily_loss", "label": "日停机损失", "unit": "cny/day", "value": 5000.0, "range": [2000.0, 10000.0]},
            ],
            "lever_meta": {
                "expedite_fee": {"label": "加急空运费", "unit": "rmb"},
                "delay_ratio": {"label": "延误系数", "unit": "ratio"},
            },
            "options": [
                {"option_id": "OPT-1", "summary": "加急空运备件", "is_baseline": False, "levers": {"expedite_fee": 50000.0, "delay_ratio": 0.0}},
                {"option_id": "OPT-2", "summary": "维持常规采购（基线）", "is_baseline": True, "levers": {"expedite_fee": 0.0, "delay_ratio": 1.0}},
            ],
            "formulas": {
                "total_cost": "expedite_fee + lead_days * daily_loss * delay_ratio",
            },
            "ui_metrics": [
                {"key": "total_cost", "label": "总停机与维护成本", "unit": "cny", "format": "currency_cny", "direction": "minimize"},
            ],
        }

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(english_units_llm, model_id="unit-llm"))
    ws = await create_worksheet("检修备件是否加急空运", ports=ports, use_llm=True)
    by_key = {p.key: p for p in ws.parameters}
    assert by_key["lead_days"].unit == "天"
    assert by_key["daily_loss"].unit == "元/天"
    assert ws.objectives[0].unit == "元"
    assert ws.ui_metrics[0].unit == "元"
    assert ws.options[0].lever_meta["expedite_fee"]["unit"] == "元"
    assert ws.options[0].lever_meta["delay_ratio"]["unit"] == "比例"

    ev = evaluate_worksheet(ws)
    rf = next(b for b in ev.break_even if b.kind == "rank_flip" and b.param_key == "lead_days")
    assert "days" not in rf.summary
    assert "低于 10天 时最优为" in rf.summary
    assert "高于 10天 时最优为" in rf.summary
    assert "当前值 10天" in rf.summary
    assert "正处在临界点附近" in rf.summary


@pytest.mark.asyncio
async def test_worksheet_accepts_more_than_12_assumption_parameters(tmp_path: Path) -> None:
    """回归覆盖：模型生成超过 12 个假设参数时，不得在 [:12] 截断导致公式引用第 13+ 个参数报缺变量。"""
    params_15 = [
        {"key": f"p_{i}", "label": f"参数{i}", "unit": "元", "value": float(100 + i), "range": [50.0, 300.0]}
        for i in range(1, 16)
    ]

    async def rich_llm(_sys: str, _user: str) -> dict[str, Any]:
        return {
            "action_title": "多参数成本对比推演",
            "objectives": [{"key": "total_cost_cny", "label": "总成本", "unit": "元", "direction": "minimize", "weight": 1.0}],
            "assumption_parameters": params_15,
            "options": [
                {"option_id": "OPT-1", "summary": "方案一", "is_baseline": False, "levers": {"mult": 0.9}},
                {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "levers": {"mult": 1.0}},
            ],
            "formulas": {"total_cost_cny": "(p_1 + p_13 + p_14 + p_15) * mult"},
            "ui_metrics": [{"key": "total_cost_cny", "label": "总成本", "unit": "元", "format": "currency_cny", "direction": "minimize"}],
        }

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(rich_llm, model_id="rich-llm"))
    ws = await create_worksheet("多参数成本方案对比", ports=ports, use_llm=True)
    assert ws.build_status == "ready"
    assert len(ws.parameters) == 15
    ev = evaluate_worksheet(ws)
    assert ev.best_option_id == "OPT-1"


@pytest.mark.asyncio
async def test_wave3_worksheet_monte_carlo_and_causal_evidence_grades(tmp_path: Path) -> None:
    """Wave 3 验收：工作表向量化概率模拟（同种子可复现、违约拦截、独立声明）与因果证据等级流转。"""
    from agentlab_harness.decision.explore import simulate_worksheet
    from agentlab_harness.decision.governed import GovernedDecisionEngine
    from agentlab_harness.decision.model import OptionDef, Parameter, UiMetricSpec, Worksheet, WorksheetObjective
    from agentlab_harness.decision.schema import DecisionRequest

    ws = Worksheet(
        worksheet_id="ws_wave3_sim",
        problem="促销折扣与预算投产对比",
        parameters=[
            Parameter(
                key="base_rev",
                label="基准营收",
                unit="元",
                value=100000.0,
                provenance="measured",
                source="受管口径 metric://rev",
                range=(80000.0, 120000.0),
                dimension="currency",
                evidence_grade="deterministic_formula",
                evidence_source="metric://rev",
            ),
            Parameter(
                key="uplift_rate",
                label="活动拉动提升率",
                unit="%",
                value=0.22,
                provenance="assumption",
                source="历史相关性分析",
                range=(0.05, 0.40),
                dimension="rate",
                evidence_grade="statistical_correlation",
                evidence_source="turn://attr-001",
            ),
            Parameter(
                key="campaign_cost",
                label="全量活动预算",
                unit="元",
                value=18000.0,
                provenance="assumption",
                source="AI 建议值",
                range=(14000.0, 26000.0),
                dimension="currency",
                evidence_grade="explicit_assumption",
            ),
        ],
        options=[
            OptionDef(
                option_id="OPT-1",
                summary="全量推广活动",
                levers={"scale": 1.0},
                lever_meta={"scale": {"label": "投放规模", "unit": "倍", "evidence_grade": "statistical_correlation"}},
            ),
            OptionDef(
                option_id="OPT-2",
                summary="维持现状",
                is_baseline=True,
                levers={"scale": 0.0},
                lever_meta={"scale": {"label": "投放规模", "unit": "倍", "evidence_grade": "deterministic_formula"}},
            ),
        ],
        formulas={
            "net_value_cny": "(base_rev * uplift_rate - campaign_cost) * scale",
        },
        objectives=[
            WorksheetObjective(key="net_value_cny", label="预计净收益", unit="元", direction="maximize", weight=1.0)
        ],
        hard_constraints=["net_value_cny >= 0"],
        ui_metrics=[UiMetricSpec(key="net_value_cny", label="预计净收益", unit="元", format="currency_cny")],
    )

    # 1. 决定性假设中出现统计相关参数 -> 明确给出试点提示
    ev = evaluate_worksheet(ws)
    decisive_uplift = next(d for d in ev.decisive_assumptions if d["param_key"] == "uplift_rate")
    assert decisive_uplift["evidence_grade"] == "statistical_correlation"
    assert "仅统计相关" in str(decisive_uplift.get("correlation_warning") or "")

    # 2. 同种子蒙特卡洛完全可复现；实测参数默认不扰动；存在违约概率与独立声明
    sim_a = simulate_worksheet(ws, trials=5000, seed=1234)
    sim_b = simulate_worksheet(ws, trials=5000, seed=1234)
    assert sim_a.trials == 5000
    assert sim_a.win_probability_by_option == sim_b.win_probability_by_option
    assert sim_a.breach_probability_by_option == sim_b.breach_probability_by_option
    assert sim_a.percentiles_by_option == sim_b.percentiles_by_option
    assert "相互独立" in sim_a.assumptions_note
    perturbed_keys = {p["key"] for p in sim_a.perturbed_parameters}
    assert perturbed_keys == {"uplift_rate", "campaign_cost"}
    assert "base_rev" not in perturbed_keys
    assert sim_a.breach_probability_by_option["OPT-1"] > 0.0
    assert abs(sum(sim_a.win_probability_by_option.values()) - 1.0) < 1e-2

    # 3. 升级为受管模型后，证据等级与来源完整带过去，且受管评估发前自检给出非阻塞提醒
    promoted = promote_worksheet_to_model(ws, model_id="wave3-causal-promoted")
    f_uplift = next(f for f in promoted.facts if f.key == "uplift_rate")
    assert f_uplift.evidence_grade == "statistical_correlation"
    assert f_uplift.evidence_source == "turn://attr-001"

    ports = build_local_ports(storage_dir=tmp_path)
    published = promoted.model_copy(update={"status": "published"})
    await ports.repository.save_model(published.model_dump(mode="json"))
    engine = GovernedDecisionEngine(ports=ports)
    out = await engine.evaluate(
        DecisionRequest(
            method_id="wave3-causal-promoted",
            facts={"base_rev": 100000.0, "uplift_rate": 0.25, "campaign_cost": 18000.0},
        ),
        persist=False,
        seal=False,
    )
    assert out.status == "RECOMMENDED"
    assert out.recommended_option_id == "OPT-1"
    assert out.causal_advisories and "统计相关性" in out.causal_advisories[0]
    ck4 = next(c for c in out.preflight_checks if c.item == 4)
    assert ck4.passed is True and "提醒" in ck4.message




