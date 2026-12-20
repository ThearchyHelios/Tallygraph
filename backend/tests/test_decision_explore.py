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

