"""四层输入口径与量级理智护栏 + `policy_overrides` 回归与全模型随机化测试。

覆盖真实线上缺陷 `dec_5117c29083d540`（张园问数轮次 `ee07605ac2fb443f8818897b4551022f`）：
1. Layer 1：严格问数预填（`effect_assumption` 禁止自动填入、`reference_hints` 给出历史 -15.8%、
   优先当期 `同期客流 1,124,720` 而非上月同期 `1,335,367`、抽取 `21天` 周期提示、移除宽松中文二字兜底）；
2. Layer 2：Stage 3 求解前输入数值边界门禁（`target_uplift_pct=1124720` 触发 `NEEDS_INPUT` 并说明 -100% 至 500%）；
3. Layer 3：Stage 4/5 求解后 10 倍基线放大与 100 倍增量 ROI 审计触发 `REFUSED` + Pre-Flight #5 拦截；
4. Bugfix：`DecisionRequest` 启用 `extra="forbid"`，误传 `policy` 返回 HTTP 422，`policy_overrides` 正确生效；
5. 全 10 个内置模型随机化 Fuzz 测试：合理输入零误杀且无 >10x 基线异常，超界百分比输入全部拦截。
"""
from __future__ import annotations

from dataclasses import replace
import random
from typing import Any

import httpx
import pytest

from agentlab_harness.decision import (
    DecisionEngine,
    DecisionModel,
    DecisionOutput,
    FactDef,
    OptionDef,
    UiMetricSpec,
    get_builtin_model,
    list_builtin_models,
    model_to_method_spec,
    run_preflight_checks,
)
from agentlab_harness.decision.grounding_turn import prefill_model_facts_from_turn
from agentlab_harness.decision.ports import TurnContext, get_decision_ports
from agentlab_harness.decision.registry import DecisionMethodRegistry
from agentlab_harness.decision.schema import DecisionOption, EvidenceRef, MethodUsed, ObjectiveSpec
from app.main import app


class _StaticTurnFactSource:
    def __init__(self, turn: TurnContext) -> None:
        self._turn = turn

    async def resolve(self, refs, *, fact_bindings=None, as_of_iso=None, principal=None):
        return await get_decision_ports().fact_source.resolve(
            refs, fact_bindings=fact_bindings, as_of_iso=as_of_iso, principal=principal
        )

    async def describe_turn(self, turn_id: str, *, principal=None) -> TurnContext | None:
        return self._turn if turn_id == self._turn.turn_id else None

    async def sample_table(self, datasource: str, table: str, *, limit: int = 300, principal=None):
        return None


class _MaliciousMappingLLM:
    """模拟 LLM 故意错配：把上月同期填入基准、把人次填入百分比。"""

    def __init__(self, mapping: dict[str, str | None]) -> None:
        self._mapping = mapping

    async def complete_json(self, system: str, user: str, *, temperature: float = 0.0, timeout_s: float = 20.0):
        return dict(self._mapping), "mock-llm", {}


def _zhangyuan_real_turn() -> TurnContext:
    return TurnContext(
        turn_id="ee07605ac2fb443f8818897b4551022f",
        question="张园本月客流与上月同期相比如何？如何提升客流？",
        root_question="张园本月客流与上月同期相比如何？",
        answer_excerpt=(
            "本月（2026-10-01 至数据最新有效日 2026-10-21，共 21天）客流 1,124,720人次，"
            "上月同期（2026-09-01 至 2026-09-21，与本月同天数对齐，共 21天）客流 1,335,367人次，"
            "客流变化量 -210,647人次、客流变化率 -15.8%，方向为降。"
        ),
        query_count=6,
        tables=["zy_traffic_daily"],
        numeric_highlights=[
            {"query": "Q5", "source": "zy_pg", "column": "上月同期合计客流", "latest": 1335367.0, "mean": 1335367.0, "count": 1},
            {"query": "Q6", "source": "zy_pg", "column": "同期客流", "latest": 1124720.0, "mean": 1124720.0, "count": 1},
        ],
    )


@pytest.mark.asyncio
async def test_layer1_zhangyuan_real_turn_prefill_blocks_uplift_and_prefers_current_period() -> None:
    """回归 `ee07605ac2fb443f8818897b4551022f` + `venue-event-ops`：绝不把客流人次填入提升率，且优先当期。"""
    model = get_builtin_model("venue-event-ops")
    assert model is not None
    turn = _zhangyuan_real_turn()
    base_ports = replace(get_decision_ports(), fact_source=_StaticTurnFactSource(turn))

    # 1. 无 LLM 严格确定性模式
    res_det = await prefill_model_facts_from_turn(model, turn.turn_id, ports=base_ports, use_llm=False)
    assert res_det["facts"]["baseline_metric"] == 1124720.0
    assert res_det["fact_sources"]["baseline_metric"] == "turn"
    assert "target_uplift_pct" not in res_det["facts"]
    assert "action_budget_cny" not in res_det["facts"]
    assert "unit_economic_value_cny" not in res_det["facts"]
    assert set(res_det["missing_keys"]) == {"target_uplift_pct", "action_budget_cny", "unit_economic_value_cny"}
    assert "-15.8%" in res_det["reference_hints"]["target_uplift_pct"]
    assert "不自动填入" in res_det["reference_hints"]["target_uplift_pct"]
    assert res_det["turn_summary"]["period_note"] and "21" in res_det["turn_summary"]["period_note"]
    assert len(res_det["mapped_details"]) == 1
    assert res_det["mapped_details"][0]["dimension_ok"] is True
    assert res_det["mapped_details"][0]["range_ok"] is True

    # 2. 即使 LLM 故意返回错配（上月同期 -> baseline_metric，同期客流 -> target_uplift_pct），确定性守卫必须纠偏并拦截
    bad_llm = _MaliciousMappingLLM({"baseline_metric": "h:0", "target_uplift_pct": "h:1"})
    ports_bad_llm = replace(base_ports, llm=bad_llm)
    res_llm = await prefill_model_facts_from_turn(model, turn.turn_id, ports=ports_bad_llm, use_llm=True)
    assert res_llm["facts"]["baseline_metric"] == 1124720.0
    assert "target_uplift_pct" not in res_llm["facts"]
    assert any(r["fact_key"] == "target_uplift_pct" for r in res_llm["rejected_mappings"])


def test_layer1_all_builtin_models_have_explicit_roles_and_percent_bounds() -> None:
    """全部 10 个内置模型的 FactDef 均须声明角色与合理百分比边界。"""
    models = list_builtin_models()
    assert len(models) == 10
    for m in models:
        for f in m.facts:
            assert f.role in ("historical_fact", "effect_assumption", "business_param"), (m.model_id, f.key)
            if f.is_percent or f.value_type == "percent" or (f.unit or "").strip() == "%":
                assert f.min is not None and f.max is not None, f"{m.model_id}.{f.key} 缺少百分比上下限"
                assert -1.0 <= f.min < f.max <= 5.0, (m.model_id, f.key, f.min, f.max)


@pytest.mark.asyncio
async def test_layer2_presolve_bounds_gate_blocks_unit_mismatch_with_needs_input(tmp_path) -> None:
    """Layer 2：直接传入 `target_uplift_pct=1124720` 必须在 Stage 3 被拦截为 NEEDS_INPUT，绝不进入求解产出万亿数字。"""
    eng = DecisionEngine(storage_dir=tmp_path)
    out = await eng.evaluate(
        {
            "method_id": "venue-event-ops",
            "decision_domain": "commerce.venue_event_ops",
            "trigger_event": "重现 dec_5117c29083d540 异常输入",
            "facts": {
                "baseline_metric": 1124720,
                "action_budget_cny": 200000,
                "target_uplift_pct": 1124720,
                "unit_economic_value_cny": 80,
            },
            "fact_sources": {
                "baseline_metric": "turn",
                "target_uplift_pct": "turn",
                "action_budget_cny": "user_entered",
                "unit_economic_value_cny": "user_entered",
            },
            "simulation_config": {"enable_monte_carlo": False},
        },
        persist=False,
        seal=False,
    )
    assert out.status == "NEEDS_INPUT"
    assert out.recommended_option_id is None
    assert out.options == []
    assert any(m.field == "target_uplift_pct" for m in out.missing_inputs)
    reason = next(m.reason for m in out.missing_inputs if m.field == "target_uplift_pct")
    assert "-100%" in reason and "500%" in reason


@pytest.mark.asyncio
async def test_layer3_postsolve_magnitude_audit_refuses_extreme_amplification_and_roi(tmp_path) -> None:
    """Layer 3：即使绕过 Stage 3 边界校验，求解后 >10 倍基线放大或 >100 倍 ROI 也必须强制 REFUSED 且 Pre-Flight #5 拦截。"""
    amp_model = DecisionModel(
        model_id="test-extreme-amp-model",
        version="1.0.0",
        title="极端量级放大测试模型",
        status="published",
        compute="formula",
        facts=[
            FactDef(key="base_vol", label="基准量", unit="人", dimension="count", default=1000.0, required=True),
            FactDef(key="mult", label="倍数因子", unit="", dimension="scalar", default=1.0, required=True),
            FactDef(key="unit_val", label="单单位价值", unit="元/人", dimension="unit_value", default=100.0, required=True),
            FactDef(key="spend", label="投入", unit="元", dimension="currency", default=10000.0, required=True),
        ],
        options=[
            OptionDef(option_id="OPT-1", summary="异常激进方案", levers={"k": 1.0}),
            OptionDef(option_id="OPT-2", summary="维持现状", is_baseline=True, levers={"k": 0.0}),
        ],
        formulas={
            "projected_metric": "base_vol * (1 + k * mult)",
            "action_spend_cny": "spend * k",
            "estimated_net_value_cny": "(projected_metric - base_vol) * unit_val - action_spend_cny",
        },
        ui_metrics=[
            UiMetricSpec(key="projected_metric", label="预计量", unit="人"),
            UiMetricSpec(key="estimated_net_value_cny", label="预计净收益", unit="元", format="currency_cny"),
        ],
        objectives=[ObjectiveSpec(name="estimated_net_value_cny", direction="maximize", weight=1.0)],
        hard_constraints=["estimated_net_value_cny >= 0"],
    )
    reg = DecisionMethodRegistry(register_builtins=False)
    reg.register_spec(model_to_method_spec(amp_model))
    eng = DecisionEngine(storage_dir=tmp_path, registry=reg)

    # Case A: 50x baseline amplification + extreme ROI
    out_amp = await eng.evaluate(
        {
            "method_id": "test-extreme-amp-model",
            "facts": {"base_vol": 1000.0, "mult": 50.0, "unit_val": 100.0, "spend": 10000.0},
            "fact_sources": {"base_vol": "turn", "mult": "user_entered", "unit_val": "user_entered", "spend": "user_entered"},
            "simulation_config": {"enable_monte_carlo": False},
        },
        persist=False,
        seal=False,
    )
    assert out_amp.status == "REFUSED"
    assert out_amp.recommended_option_id is None
    assert out_amp.economic_audit is not None
    assert out_amp.economic_audit["magnitude_anomaly"] is True
    assert out_amp.economic_audit["passed"] is False
    assert out_amp.refusal_reason and "疑似输入单位错配" in out_amp.refusal_reason

    # Case B: 2x baseline (<10x) but 250x ROI (>100x)
    out_roi = await eng.evaluate(
        {
            "method_id": "test-extreme-amp-model",
            "facts": {"base_vol": 30000.0, "mult": 1.0, "unit_val": 100.0, "spend": 10000.0},
            "fact_sources": {"base_vol": "turn", "mult": "user_entered", "unit_val": "user_entered", "spend": "user_entered"},
            "simulation_config": {"enable_monte_carlo": False},
        },
        persist=False,
        seal=False,
    )
    assert out_roi.status == "REFUSED"
    assert out_roi.economic_audit is not None
    assert out_roi.economic_audit["magnitude_anomaly"] is True
    assert any(f.get("code") == "extreme_roi_anomaly" for f in out_roi.economic_audit["findings"])

    # Pre-Flight #5 direct unit check: RECOMMENDED with magnitude_anomaly=True MUST FAIL check #5
    forged = DecisionOutput(
        decision_id="dec_forged_bad",
        request_id="req_forged_bad",
        decision_domain="commerce.venue_event_ops",
        status="RECOMMENDED",
        autonomy_level="L2",
        method_used=MethodUsed(method_id="venue-event-ops@1.0.0", version="1.0.0", execution_engine="deterministic_vectorized_ast_solver"),
        recommended_option_id="OPT-1",
        baseline_option_id="OPT-3",
        options=[
            DecisionOption(option_id="OPT-1", summary="A", feasible=True, projected_metrics={"projected_metric": 1e12}),
            DecisionOption(option_id="OPT-3", summary="B", is_baseline=True, feasible=True, projected_metrics={"projected_metric": 1e6}),
        ],
        evidence_refs=[EvidenceRef(claim="c", source="turn://t#baseline_metric", snapshot_time="2026-12-20T00:00:00Z")],
        measured_fact_count=1,
        economic_audit={"passed": False, "magnitude_anomaly": True, "anomalous_option_ids": ["OPT-1"], "findings": []},
        hitl_required=True,
        required_approver_role="总监",
    )
    checks = run_preflight_checks(forged)
    c5 = next(c for c in checks if c.item == 5)
    assert c5.passed is False
    assert "量级审计" in c5.message


@pytest.mark.asyncio
async def test_policy_overrides_bugfix_and_extra_forbid_422() -> None:
    """Bugfix：`POST /api/decisions` 误传 `policy` 必须 HTTP 422 拒绝，`policy_overrides` 必须真实覆盖预算红线。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        base_body: dict[str, Any] = {
            "method_id": "venue-event-ops",
            "decision_domain": "commerce.venue_event_ops",
            "trigger_event": "测试预算红线覆盖",
            "facts": {
                "baseline_metric": 100000,
                "action_budget_cny": 200000,
                "target_uplift_pct": 0.15,
                "unit_economic_value_cny": 30,
            },
            "fact_sources": {
                "baseline_metric": "turn",
                "action_budget_cny": "user_entered",
                "target_uplift_pct": "user_entered",
                "unit_economic_value_cny": "user_entered",
            },
            "simulation_config": {"enable_monte_carlo": False},
        }

        # 1. 误传未知字段 `policy` -> 422
        r_bad = await client.post("/api/decisions", json={**base_body, "policy": {"max_investment_cny": 300000}})
        assert r_bad.status_code == 422

        # 2. 不传 policy_overrides（默认 120,000 红线）-> OPT-1（200,000）超限不可行，推荐 OPT-2
        r_def = await client.post("/api/decisions", json=base_body)
        assert r_def.status_code == 200
        d_def = r_def.json()
        opt1_def = next(o for o in d_def["options"] if o["option_id"] == "OPT-1")
        assert opt1_def["feasible"] is False

        # 3. 正确传入 `policy_overrides: {"max_investment_cny": 300000}` -> OPT-1 可行且被推荐
        r_ov = await client.post(
            "/api/decisions",
            json={**base_body, "policy_overrides": {"max_investment_cny": 300000}},
        )
        assert r_ov.status_code == 200
        d_ov = r_ov.json()
        opt1_ov = next(o for o in d_ov["options"] if o["option_id"] == "OPT-1")
        assert opt1_ov["feasible"] is True
        assert d_ov["recommended_option_id"] == "OPT-1"


@pytest.mark.asyncio
async def test_all_10_builtin_models_randomized_fuzz_and_out_of_range_rejection(tmp_path) -> None:
    """对全部 10 个内置模型执行随机化合理输入 Fuzz（零误杀/无 >10x 异常）+ 超界百分比拦截验证。"""
    rng = random.Random(20261221)
    eng = DecisionEngine(storage_dir=tmp_path)
    models = list_builtin_models()
    assert len(models) == 10

    for model in models:
        golden_facts = dict((model.golden_cases or [{}])[0].get("facts") or {})
        trials = 4 if model.model_id == "mfg-job-sequencing" else 12
        for _ in range(trials):
            sample_facts = dict(golden_facts)
            for f in model.facts:
                if f.value_type in ("table", "string"):
                    continue
                base_v = sample_facts.get(f.key, f.default)
                if not isinstance(base_v, (int, float)) or isinstance(base_v, bool):
                    continue
                factor = rng.uniform(0.75, 1.30)
                val = float(base_v) * factor
                if f.min is not None:
                    val = max(float(f.min), val)
                if f.max is not None:
                    val = min(float(f.max), val)
                if f.value_type == "integer":
                    val = int(round(val))
                    if f.min is not None:
                        val = max(int(f.min), val)
                else:
                    val = round(val, 4)
                sample_facts[f.key] = val

            out = await eng.evaluate(
                {
                    "method_id": model.model_id,
                    "decision_domain": model.decision_domain,
                    "trigger_event": f"fuzz:{model.model_id}",
                    "facts": sample_facts,
                    "simulation_config": {"enable_monte_carlo": False},
                    "assumptions_override": {"time_limit_seconds": 1.0} if model.model_id == "mfg-job-sequencing" else {},
                },
                persist=False,
                seal=False,
            )
            assert not (out.economic_audit or {}).get("magnitude_anomaly"), (
                f"{model.model_id} 合理输入误触发量级异常：{sample_facts} -> {out.economic_audit}"
            )

        # 每个带百分比 FactDef 的模型，传入 10000.0（单位错配）必须被 Layer 2 拦成 NEEDS_INPUT
        for f in model.facts:
            if f.is_percent or f.value_type == "percent" or (f.unit or "").strip() == "%":
                bad_facts = dict(golden_facts)
                bad_facts[f.key] = 10000.0
                out_bad = await eng.evaluate(
                    {
                        "method_id": model.model_id,
                        "decision_domain": model.decision_domain,
                        "trigger_event": f"fuzz-oob:{model.model_id}:{f.key}",
                        "facts": bad_facts,
                        "simulation_config": {"enable_monte_carlo": False},
                    },
                    persist=False,
                    seal=False,
                )
                assert out_bad.status == "NEEDS_INPUT", (model.model_id, f.key, out_bad.status)
                assert any(m.field == f.key for m in out_bad.missing_inputs)


@pytest.mark.asyncio
async def test_dec_4603_optimistic_assumption_cause_cac_coupling_and_residual_cleanup(tmp_path) -> None:
    """回归 `dec_4603caeedb684f`：区分假设过乐观与单位错配、给出 +130% vs +30% 提示，并清空拒答态残留压测胜率与评分。"""
    eng = DecisionEngine(storage_dir=tmp_path)
    out = await eng.evaluate(
        {
            "method_id": "venue-event-ops",
            "decision_domain": "commerce.venue_event_ops",
            "trigger_event": "重现 dec_4603caeedb684f 过乐观增幅",
            "facts": {
                "baseline_metric": 1124720,
                "action_budget_cny": 150000,
                "target_uplift_pct": 1.3,
                "unit_economic_value_cny": 30,
            },
            "fact_sources": {
                "baseline_metric": "turn",
                "action_budget_cny": "user_entered",
                "target_uplift_pct": "user_entered",
                "unit_economic_value_cny": "user_entered",
            },
            "policy_overrides": {"max_investment_cny": 120000},
            "simulation_config": {"enable_monte_carlo": True, "mc_trials": 200},
        },
        persist=False,
        seal=False,
    )
    assert out.status == "REFUSED"
    assert out.recommended_option_id is None
    assert out.economic_audit is not None
    assert out.economic_audit["magnitude_anomaly"] is True
    assert out.economic_audit["anomaly_cause"] == "optimistic_assumption_or_scale_mismatch"
    assert out.refusal_reason and "商业假设过乐观" in out.refusal_reason
    assert "30%" in out.refusal_reason
    assert "¥0.10" in out.refusal_reason or "¥0.08" in out.refusal_reason
    # 整单拒答后不得残留帕累托名次、评分或压测胜率
    for opt in out.options:
        assert opt.weighted_score is None
        assert opt.pareto_rank is None
    assert out.simulation_summary is not None
    assert out.simulation_summary.win_probability_by_option == {}
    assert out.simulation_summary.feasible_count == 0
    opt1 = next(o for o in out.options if o.option_id == "OPT-1")
    assert opt1.projected_metrics["implied_cac_cny"] == pytest.approx(150000.0 / (1124720.0 * 1.3), rel=1e-3)


@pytest.mark.asyncio
async def test_venue_event_ops_min_cac_floor_catches_low_cac_even_under_100x_roi(tmp_path) -> None:
    """`venue-event-ops` 的 `min_cac_cny` 下限在 ROI 未破 100 倍时也能拦截过低隐含获客成本，且设为 0 时允许显式放行。"""
    eng = DecisionEngine(storage_dir=tmp_path)
    base_req: dict[str, Any] = {
        "method_id": "venue-event-ops",
        "decision_domain": "commerce.venue_event_ops",
        "trigger_event": "测试隐含 CAC 下限护栏",
        "facts": {
            "baseline_metric": 1124720,
            "action_budget_cny": 100000,
            "target_uplift_pct": 0.25,
            "unit_economic_value_cny": 10,
        },
        "fact_sources": {
            "baseline_metric": "turn",
            "action_budget_cny": "user_entered",
            "target_uplift_pct": "user_entered",
            "unit_economic_value_cny": "user_entered",
        },
        "simulation_config": {"enable_monte_carlo": False},
    }
    # 默认 min_cac_cny=0.5：单客获客成本仅 ~¥0.27–¥0.36，ROI ~27 倍 (<100 倍)，但仍被 CAC 下限拦截
    out_blocked = await eng.evaluate(base_req, persist=False, seal=False)
    assert out_blocked.status == "REFUSED"
    assert out_blocked.economic_audit is not None
    assert out_blocked.economic_audit["anomaly_cause"] == "optimistic_assumption_or_scale_mismatch"
    assert any(f.get("code") == "unrealistic_low_cac" for f in out_blocked.economic_audit["findings"])

    # 显式把 min_cac_cny 设为 0（例如纯自然传播活动）后放行
    out_open = await eng.evaluate(
        {**base_req, "policy_overrides": {"min_cac_cny": 0.0}},
        persist=False,
        seal=False,
    )
    assert out_open.status == "RECOMMENDED"
    assert out_open.recommended_option_id == "OPT-1"


@pytest.mark.asyncio
async def test_worksheet_percent_normalization_and_suggest_promotion_guardrails(tmp_path) -> None:
    """验证工作表 0–100 百分数指标归一化（TEEP）、复合单位保护，以及升级受管模型 AI 语义识别与确定性守卫。"""
    from agentlab_harness.decision import (
        OptionDef,
        Parameter,
        Worksheet,
        WorksheetObjective,
        promote_worksheet_to_model,
        suggest_worksheet_promotion,
    )
    from agentlab_harness.decision.explore import _normalize_percent_scale_if_needed
    from agentlab_harness.decision.ports import EntityInfo, MetricInfo

    # 1. 0–100 百分数指标归一化（如 TEEP=63.088, P10=1.148, P90=93.284 -> 0–1 小数比率）
    v, lo, hi, std, scaled = _normalize_percent_scale_if_needed(63.088, lo=1.148, hi=93.284, std=20.0, unit="%", dim="rate")
    assert scaled is True
    assert v == pytest.approx(0.63088, rel=1e-4)
    assert lo == pytest.approx(0.01148, rel=1e-4)
    assert hi == pytest.approx(0.93284, rel=1e-4)
    assert std == pytest.approx(0.20, rel=1e-4)

    # 0–1 小数比率不重复缩放；复合单位 比例/小时 不缩放
    v2, _, _, _, scaled2 = _normalize_percent_scale_if_needed(0.6553, lo=0.356, hi=0.858, unit="%", dim="rate")
    assert scaled2 is False and v2 == pytest.approx(0.6553)
    v3, _, _, _, scaled3 = _normalize_percent_scale_if_needed(2.5, lo=1.0, hi=4.0, unit="比例/小时", dim="rate_per_duration")
    assert scaled3 is False and v3 == pytest.approx(2.5)

    # 2. 构造类似产线排程工作表（含实测达成率、TEEP、复合斜率假设与效果假设）
    ws = Worksheet(
        worksheet_id="ws_test_promote_sug",
        problem="软饰产线当班计划达成率偏低，加班、外协与排程调整怎么选？",
        parameters=[
            Parameter(
                key="baseline_metric",
                label="基准软饰产线当班计划达成率（加权）",
                unit="%",
                value=0.6553,
                provenance="measured",
                source="受管口径「软饰产线当班计划达成率（加权）」（metric://plan_achievement_rate）",
                range=(0.356, 0.858),
                dimension="rate",
                evidence_source="metric://plan_achievement_rate",
            ),
            Parameter(
                key="teep_base",
                label="基准TEEP（日/周期修正口径）",
                unit="%",
                value=0.6309,
                provenance="assumption",
                source="用户填写",
                range=(0.0115, 0.9328),
                dimension="rate",
            ),
            Parameter(
                key="overtime_gain_per_h",
                label="每加班1小时计划达成率提升",
                unit="比例/小时",
                value=0.025,
                provenance="assumption",
                source="AI 建议值",
                range=(0.01, 0.04),
                dimension="rate_per_duration",
            ),
            Parameter(
                key="outsource_gain",
                label="外协分担比例每提高10%的达成率提升",
                unit="比例/比例",
                value=0.4,
                provenance="assumption",
                source="AI 建议值",
                range=(0.25, 0.5),
                dimension="rate",
            ),
        ],
        options=[
            OptionDef(option_id="OPT-1", summary="周末加班补产", levers={"ot_hours": 4.0, "out_ratio": 0.0}),
            OptionDef(option_id="OPT-2", summary="维持现状", is_baseline=True, levers={"ot_hours": 0.0, "out_ratio": 0.0}),
        ],
        formulas={
            "plan_achievement": "min(1.0, baseline_metric + overtime_gain_per_h * ot_hours + outsource_gain * out_ratio)",
        },
        objectives=[WorksheetObjective(key="plan_achievement", label="计划达成率", unit="%", direction="maximize", weight=1.0)],
        hard_constraints=["plan_achievement >= 0.5"],
        outcome_key="plan_achievement",
        ui_metrics=[UiMetricSpec(key="plan_achievement", label="计划达成率", unit="%", format="percent", direction="maximize")],
    )

    class _FakeCatalog:
        async def list_metrics(self, *, principal=None):
            return [
                MetricInfo(key="plan_achievement_rate", name="软饰产线当班计划达成率（加权）", unit="%", actionable=True),
                MetricInfo(key="teep", name="TEEP（日/周期修正口径）", unit="%", actionable=True),
                MetricInfo(key="daily_output_qty", name="产线日产量", unit="件", actionable=True),
            ]

        async def list_entities(self, *, principal=None):
            return [EntityInfo(key="prod_line", label="软饰产线", constraint_count=1, action_count=0)]

        async def list_tables(self, *, principal=None):
            return []

        async def get_metric_history(self, metric_key, *, limit=60, principal=None):
            return None

    # 模拟 LLM 给出合理绑定 + 故意试图把产量(件)错绑到效果假设 + 故意给非法公式变量约束
    class _MockSuggestLLM:
        async def complete_json(self, system: str, user: str, *, temperature: float = 0.0, timeout_s: float = 25.0):
            return (
                {
                    "title": "软饰产线计划达成率排程决策模型",
                    "industry": "制造业与生产运营",
                    "approver_role": "生产计划经理与制造总监联合审批",
                    "bindings": [
                        {"param_key": "baseline_metric", "metric_key": "plan_achievement_rate", "confidence": "high", "reason": "直接对应计划达成率"},
                        {"param_key": "teep_base", "metric_key": "teep", "confidence": "high", "reason": "匹配受管 TEEP 口径"},
                        {"param_key": "overtime_gain_per_h", "metric_key": "daily_output_qty", "confidence": "high", "reason": "错误尝试"},
                        {"param_key": "outsource_gain", "metric_key": "nonexistent_metric", "confidence": "high", "reason": "幻觉指标"},
                    ],
                    "hard_constraints": [
                        {"expr": "plan_achievement >= 0.70", "reason": "达标红线"},
                        {"expr": "hallucinated_var <= 10", "reason": "不存在的变量应被过滤"},
                    ],
                },
                "mock-llm",
                "",
            )

    ports = replace(get_decision_ports(), catalog=_FakeCatalog(), llm=_MockSuggestLLM())
    sug = await suggest_worksheet_promotion(ws, ports=ports, use_llm=True)

    assert sug["generated_by"] == "llm"
    assert sug["industry"] == "制造业与生产运营"
    by_pk = {b["param_key"]: b for b in sug["suggested_bindings"]}
    assert by_pk["baseline_metric"]["binding"] == "metric://plan_achievement_rate"
    assert by_pk["baseline_metric"]["already_bound"] is True
    assert by_pk["teep_base"]["binding"] == "metric://teep"
    assert by_pk["teep_base"]["dimension_ok"] is True
    # 效果假设严禁进入推荐绑定，且幻觉指标/非法变量硬约束必须被确定性守卫过滤
    assert "overtime_gain_per_h" not in by_pk
    assert "outsource_gain" not in by_pk
    assert {u["param_key"] for u in sug["unmatched_params"]} == {"overtime_gain_per_h", "outsource_gain"}
    c_exprs = [c["expr"] for c in sug["suggested_hard_constraints"]]
    assert "plan_achievement >= 0.5" in c_exprs
    assert "plan_achievement >= 0.70" in c_exprs
    assert "hallucinated_var <= 10" not in c_exprs

    # 升级模型时，复合单位 比例/小时 与 比例/比例 不应被标为纯 is_percent=True
    promoted = promote_worksheet_to_model(ws, fact_bindings={"teep_base": "metric://teep"})
    f_by_k = {f.key: f for f in promoted.facts}
    assert f_by_k["baseline_metric"].is_percent is True and f_by_k["baseline_metric"].role == "historical_fact"
    assert f_by_k["teep_base"].binding == "metric://teep" and f_by_k["teep_base"].is_percent is True
    assert f_by_k["overtime_gain_per_h"].is_percent is False and f_by_k["overtime_gain_per_h"].role == "effect_assumption"
    assert f_by_k["outsource_gain"].is_percent is False and f_by_k["outsource_gain"].role == "effect_assumption"

    # 3. 无关领域比率参数（如续费率）不得因同含英文词 `rate` 误绑到审核通过率指标
    ws_saas = Worksheet(
        worksheet_id="ws_test_no_false_rate_bind",
        problem="企业版续费率 82% 提升方案推演",
        parameters=[
            Parameter(
                key="baseline_renewal_rate",
                label="现状企业版续费率",
                unit="比例",
                value=0.82,
                provenance="assumption",
                source="用户输入",
                range=(0.6, 0.95),
                dimension="rate",
            ),
        ],
        options=[
            OptionDef(option_id="OPT-1", summary="专属服务", levers={"lift": 0.05}),
            OptionDef(option_id="OPT-2", summary="维持现状", is_baseline=True, levers={"lift": 0.0}),
        ],
        formulas={"renewal": "min(0.99, baseline_renewal_rate + lift)"},
        objectives=[WorksheetObjective(key="renewal", label="续费率", unit="%", direction="maximize", weight=1.0)],
        outcome_key="renewal",
        ui_metrics=[UiMetricSpec(key="renewal", label="续费率", unit="%", format="percent", direction="maximize")],
    )

    class _UnrelatedRateCatalog(_FakeCatalog):
        async def list_metrics(self, *, principal=None):
            return [MetricInfo(key="zy_narrative_approved_rate", name="月报AI总结审核通过率", unit="%", actionable=True)]

    ports_det = replace(get_decision_ports(), catalog=_UnrelatedRateCatalog())
    sug_det = await suggest_worksheet_promotion(ws_saas, ports=ports_det, use_llm=False)
    assert sug_det["suggested_bindings"] == []



