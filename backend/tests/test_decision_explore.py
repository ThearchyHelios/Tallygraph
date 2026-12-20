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
async def test_worksheet_rejects_dimensional_violation_from_llm_and_falls_back(tmp_path: Path) -> None:
    metric = MetricInfo(
        key="store_visitors",
        name="客流量",
        unit="人",
        actionable=True,
        stats={"count": 30, "mean": 5000.0, "latest": 5100.0},
    )

    async def bad_unit_llm(system: str, user: str) -> dict[str, Any]:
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
    assert ws.generated_by == "deterministic"
    assert "broken_score" not in ws.formulas
    assert any("未通过 AST 或量纲校验" in n for n in ws.notes)


@pytest.mark.asyncio
async def test_worksheet_overrides_and_promote_passes_golden_check(tmp_path: Path) -> None:
    ports = build_local_ports(storage_dir=tmp_path)
    ws = await create_worksheet("预算 8 万元如何提升门店月营收", ports=ports, use_llm=False)

    ev_default = evaluate_worksheet(ws)
    ev_low_uplift = evaluate_worksheet(ws, overrides={"target_uplift_pct": 0.01})
    # 当提升率降到极低（1%）时，维持现状基线应胜过全量投入
    assert ev_low_uplift.best_option_id == ev_low_uplift.baseline_option_id
    assert ev_default.per_option["OPT-1"][ev_default.outcome_key] != ev_low_uplift.per_option["OPT-1"][ev_low_uplift.outcome_key]

    promoted = promote_worksheet_to_model(
        ws,
        model_id="retail-rev-growth-draft",
        title="门店营收提升受管模型",
        industry="商业零售",
        approver_role="区域总监审批",
    )
    assert promoted.model_id == "retail-rev-growth-draft"
    assert promoted.status == "draft"
    assert promoted.simulation is None  # 升级草稿默认不跑无依据的蒙特卡洛

    engine = GovernedDecisionEngine(ports=ports)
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



