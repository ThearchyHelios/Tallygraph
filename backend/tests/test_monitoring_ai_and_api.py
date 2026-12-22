"""Backend API Comprehensive Tests.

Covers:
1. Three investigation modes (`deterministic`, `ai_assisted`, `autonomous`) with real AgentLab `Meter` usage tracking,
   strict Pydantic `StructuredInvestigationPlan`, server-side whitelist, hidden `<think>` stripping, and honest
   `is_real_llm=False` labeling for controlled stubs.
2. Enhanced deterministic Semantic Claim Verifier (10-point check: ungrounded numbers, pp vs pct conflation,
   period mismatch, invalid evidence refs, causal overclaim, closure contradiction -> automatic Fact Card fallback).
3. Three-mode AI Evaluation Benchmark (`run_three_mode_benchmark`) producing all 9 required benchmark metrics.
4. Full Product REST APIs:
   - `POST /api/monitoring/demo/init` & `POST /api/monitoring/demo/reset` (isolated 2-industry demo environment)
   - `GET /api/monitoring/briefing`
   - `POST /api/monitoring/watches/parse-nl` (with explicit ambiguities & safety locks)
   - `POST /api/monitoring/incidents/{id}/ask` & `/checks/{run_id}/ask` (frozen_evidence vs live_exploration)
   - Structured human review feedback (`root_cause_note`, `data_issue_flag`, `improvement_action`) + `GET /api/monitoring/reviews`
   - `GET /api/monitoring/reports/weekly` (JSON + `?format=markdown`)
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest

from app.db.base import SessionLocal
from app.main import app
from app.monitoring.claims import collect_allowed_ground_truth_numbers, validate_narrative_claims
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.monitoring.evaluation import EvaluationCase, run_three_mode_benchmark
from tests.test_monitoring_reliability import _setup_teep_env, _teardown_teep_env, _teep_reconcile_spec


class _ControlledStubChatModel:
    """Deterministic stub mimicking LangChain `BaseChatModel.ainvoke` with explicit hidden `<think>` tags."""

    model_name = "controlled-stub-v1"

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def ainvoke(self, _messages: Any, **_kwargs: Any) -> Any:
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return SimpleNamespace(
            content=self._responses[idx],
            usage_metadata={"input_tokens": 120, "output_tokens": 80, "total_tokens": 200},
            response_metadata={"model_name": self.model_name},
        )


# ---------------------------------------------------------------------------
# 1. Deterministic Semantic Claim Verifier (10-Point Anti-Hallucination Guard)
# ---------------------------------------------------------------------------


def test_ai_semantic_claim_verifier_catches_all_hallucination_classes() -> None:
    """Verify Claim Guard catches fabricated numbers, pp/pct conflation, bad dates, bad refs, closure lies & causal overclaims."""
    allowed_nums = collect_allowed_ground_truth_numbers(
        base_value=72.0,
        target_value=63.0,
        delta=-9.0,
        pct_change=-12.5,
        factor_decomp={
            "performed": True,
            "closure_verified": True,
            "factors": [{"metric_name": "设备计划利用率", "base_value": 80.0, "target_value": 70.0, "contribution": -9.0, "contribution_display": -9.0, "share": 1.0}],
        },
    )

    # A) Clean, faithful narrative passes with 0 violations!
    good = (
        "指标「TEEP」在 2026-11-30 为 63.00%，较 2026-11-23 的 72.00% 下降 9.00 个百分点（相对下降 12.50%）。"
        "设备计划利用率由 80.00% 降至 70.00%，贡献 -9.00 个百分点（证据 Q1）。关联事件仅作线索，尚待现场核实。"
    )
    assert validate_narrative_claims(
        good,
        metric_name="TEEP",
        unit="%",
        delta=-9.0,
        pct_change=-12.5,
        allowed_numbers=allowed_nums,
        allowed_periods=["2026-11-23", "2026-11-30"],
        allowed_evidence_refs=["Q1", "A1"],
        closure_verified=True,
        require_metric_name=True,
    ) == []

    # B) Fabricated business number -> rejected!
    bad_num = validate_narrative_claims(
        "指标「TEEP」下降 18.4 个百分点，需排查原因。",
        metric_name="TEEP",
        unit="%",
        delta=-9.0,
        pct_change=-12.5,
        allowed_numbers=allowed_nums,
        require_metric_name=True,
    )
    assert any(v["code"] == "ungrounded_number" for v in bad_num)

    # C) Conflating relative pct (-12.5%) as percentage points (-12.5 个百分点) -> rejected!
    bad_pp = validate_narrative_claims(
        "指标「TEEP」较基期下降 12.5 个百分点。",
        metric_name="TEEP",
        unit="%",
        delta=-9.0,
        pct_change=-12.5,
        allowed_numbers=allowed_nums,
    )
    assert any(v["code"] == "pp_pct_confusion" for v in bad_pp)

    # D) Hallucinated date -> rejected!
    bad_date = validate_narrative_claims(
        "指标「TEEP」在 2026-09-01 下降 9.0 个百分点。",
        metric_name="TEEP",
        unit="%",
        delta=-9.0,
        allowed_numbers=allowed_nums,
        allowed_periods=["2026-11-23", "2026-11-30"],
    )
    assert any(v["code"] == "period_mismatch" for v in bad_date)

    # E) Hallucinated evidence ref -> rejected!
    bad_ref = validate_narrative_claims(
        "指标「TEEP」下降 9.0 个百分点（参见 Q99）。",
        metric_name="TEEP",
        unit="%",
        delta=-9.0,
        allowed_numbers=allowed_nums,
        allowed_evidence_refs=["Q1", "A1"],
    )
    assert any(v["code"] == "invalid_evidence_ref" for v in bad_ref)

    # F) Causal overclaim & false closure claim -> rejected!
    bad_causal = validate_narrative_claims(
        "指标「TEEP」下降 9.0 个百分点，已证实根本原因由排产缩减必然导致，贡献完全闭合。",
        metric_name="TEEP",
        unit="%",
        delta=-9.0,
        allowed_numbers=allowed_nums,
        closure_verified=False,
    )
    codes = {v["code"] for v in bad_causal}
    assert "causal_overclaim" in codes
    assert "closure_contradiction" in codes


# ---------------------------------------------------------------------------
# 2. All Three Investigation Modes + Hidden CoT Stripping + 3-Mode Benchmark
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ai_three_modes_autonomous_plan_fallback_and_benchmark(tmp_path: Path) -> None:
    """Verify deterministic, ai_assisted, autonomous modes, hidden <think> stripping, fallback on bad narrative & benchmark."""
    fx = await _setup_teep_env(tmp_path)
    scen = fx["scenario"]
    try:
        async with SessionLocal() as session:
            # 1) Autonomous mode with controlled stub:
            #    Step 1: tries unauthorized dimension (server blocks!)
            #    Step 2: inspects enriched events (`inspect_events`)
            #    Step 3: stops with sufficient evidence (`stop`)
            #    Narrative: grounded JSON with `<think>SECRET_CHAIN_OF_THOUGHT</think>` stripped!
            plan_unauth = json.dumps({
                "hypothesis": "试探未授权维度",
                "known_facts": ["TEEP 下降 9.00 个百分点"],
                "missing_evidence": ["cost_center"],
                "next_action": "drill_dimension",
                "target_metric": fx["teep_key"],
                "target_object_or_dimension": "unauthorized_secret_dim",
                "selection_reason": "测试服务端白名单拦截",
                "expected_validation": "应被拦截",
                "stop_condition": "预算耗尽",
            })
            plan_events = json.dumps({
                "hypothesis": "核查夜班关联排产缩减事件",
                "known_facts": ["设备计划利用率贡献 -9.00 个百分点"],
                "missing_evidence": ["event_records"],
                "next_action": "inspect_events",
                "target_metric": fx["teep_key"],
                "target_object_or_dimension": None,
                "selection_reason": "验证 L3 富集事件是否与班次集中度一致",
                "expected_validation": "命中 SCHEDULE_REDUCTION 线索",
                "stop_condition": "事件线索已核实",
            })
            plan_stop = json.dumps({
                "hypothesis": "证据充分可以结束调查",
                "known_facts": ["TEEP 下降 9.00 个百分点", "SCHEDULE_REDUCTION 已富集"],
                "missing_evidence": ["现场工单签字"],
                "next_action": "stop",
                "target_metric": fx["teep_key"],
                "target_object_or_dimension": None,
                "selection_reason": "量化拆解与关联线索已完整",
                "expected_validation": "交由现场复核",
                "stop_condition": "evidence_sufficient",
            })
            good_narrative = "<think>SECRET_HIDDEN_COT_NEVER_PERSIST</think>" + json.dumps({
                "executive_summary": (
                    "指标「TEEP」在 2026-11-30 为 63.00%，较 2026-11-23 的 72.00% 下降 9.00 个百分点。"
                    "变化主要集中于设备计划利用率（贡献 -9.00 个百分点）与夜班切片（贡献 -6.00 个百分点）。"
                ),
                "factor_interpretation": ["设备计划利用率由 80.00% 降至 70.00%，贡献 -9.00 个百分点；有效 OEE 保持 90.00%。"],
                "counter_examples": ["例行开机校准事件在对照组同样高频发生，已排除为常规背景事件。"],
                "pending_checks": ["关联事件 SCHEDULE_REDUCTION 仅作记录线索，尚待现场核实具体业务原因。"],
                "recommended_actions": ["核对 2026-11-30 夜班排产变更单。"],
            }, ensure_ascii=False)

            stub = _ControlledStubChatModel([plan_unauth, plan_events, plan_stop, good_narrative])
            rep_auto = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period="2026-11-23",
                    target_period=scen.drop_days[1],
                    scope={"factory_code": "F01", "object_id": "L01"},
                    mode="diagnose",
                    as_of_date="2026-12-01",
                    force_drill=True,
                    reconcile_spec=_teep_reconcile_spec(),
                    investigation_config={
                        "enabled": True,
                        "mode": "autonomous",
                        "budget": {"max_queries": 15, "max_depth": 3, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 4},
                        "injected_model": stub,
                    },
                ),
            )
            inv = rep_auto["investigation"]
            assert inv["investigation_mode"] == "autonomous"
            assert inv["planner_mode"] == "ai_autonomous_planned"
            assert inv["unauthorized_proposals_blocked"] == 1
            assert any(s.get("selected_tool") == "inspect_events" and s.get("hypothesis_status") == "supported" for s in inv["steps"])
            assert rep_auto["narrative_mode"] == "ai_validated_narrative"
            assert "SECRET_HIDDEN_COT_NEVER_PERSIST" not in rep_auto["summary_markdown"]
            assert "SECRET_HIDDEN_COT_NEVER_PERSIST" not in json.dumps(inv, ensure_ascii=False)
            assert inv["ai_runtime"]["provider_kind"] == "controlled_stub"
            assert inv["ai_runtime"]["is_real_llm"] is False

            # 2) AI-assisted mode with hallucinated number -> MUST reject & fall back to deterministic Fact Card!
            bad_stub = _ControlledStubChatModel([
                json.dumps({
                    "executive_summary": "指标「TEEP」暴跌 25.5 个百分点，直接证明是设备损坏必然导致。",
                    "factor_interpretation": [],
                    "counter_examples": [],
                    "pending_checks": [],
                    "recommended_actions": [],
                }, ensure_ascii=False)
            ])
            rep_fallback = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=fx["teep_key"],
                    base_period="2026-11-23",
                    target_period=scen.drop_days[1],
                    scope={"factory_code": "F01", "object_id": "L01"},
                    mode="diagnose",
                    as_of_date="2026-12-01",
                    force_drill=True,
                    reconcile_spec=_teep_reconcile_spec(),
                    investigation_config={
                        "enabled": True,
                        "mode": "ai_assisted",
                        "budget": {"max_queries": 15, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 2},
                        "injected_model": bad_stub,
                    },
                ),
            )
            assert rep_fallback["narrative_mode"] == "fact_card_fallback"
            assert len(rep_fallback["narrative_guard_violations"]) >= 1
            assert "25.5" not in rep_fallback["summary_markdown"]

            # 3) Three-mode Evaluation Benchmark (deterministic vs ai_assisted vs autonomous)
            bench_stub = _ControlledStubChatModel([good_narrative, plan_events, plan_stop, good_narrative])
            bench = await run_three_mode_benchmark(
                session,
                cases=[
                    EvaluationCase(
                        case_id="teep_l01_drop",
                        metric_key=fx["teep_key"],
                        base_period="2026-11-23",
                        target_period=scen.drop_days[1],
                        scope={"factory_code": "F01", "object_id": "L01"},
                        expected_top_factor_key=fx["u_key"],
                        expected_top_slices=("night", "day"),
                        expected_event_types=("SCHEDULE_REDUCTION",),
                        reconcile_spec=_teep_reconcile_spec(),
                        as_of_date="2026-12-01",
                    )
                ],
                injected_model=bench_stub,
            )
            assert bench["ok"] is True
            assert bench["real_llm_verified"] is False
            for mode in ("deterministic", "ai_assisted", "autonomous"):
                m_res = bench["comparison"][mode]
                assert m_res["anomaly_localization_accuracy"] == pytest.approx(1.0)
                assert m_res["top3_object_hit_rate"] == pytest.approx(1.0)
                assert m_res["evidence_support_rate"] == pytest.approx(1.0)
                assert m_res["causal_overclaim_rate"] == pytest.approx(0.0)
                assert m_res["unexplained_change_ratio"] <= 0.05
    finally:
        await _teardown_teep_env(fx)


# ---------------------------------------------------------------------------
# 3. Full Product REST APIs & Isolated Demo Seeder End-to-End
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_monitoring_product_apis_briefing_nl_parse_followup_reviews_weekly_and_demo() -> None:
    """Verify isolated demo init/reset, executive briefing, NL watch draft, follow-up Q&A, reviews & weekly report."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        try:
            # 1) Initialize isolated 2-industry synthetic demo environment (TEEP + Fulfillment SLA)
            r_init = await client.post("/api/monitoring/demo/init")
            assert r_init.status_code == 200, r_init.text
            demo_out = r_init.json()
            assert demo_out["ok"] is True
            assert demo_out["teep_watch_id"]
            assert demo_out["sla_watch_id"]
            assert len(demo_out["teep_incident_ids"]) >= 1
            assert len(demo_out["sla_incident_ids"]) >= 1

            # 2) Executive Briefing (`GET /api/monitoring/briefing`)
            r_brief = await client.get("/api/monitoring/briefing")
            assert r_brief.status_code == 200, r_brief.text
            brief = r_brief.json()
            assert brief["has_demo_data"] is True
            assert brief["summary_counts"]["total_watches"] >= 2
            assert brief["summary_counts"]["quality_issue_count"] >= 1
            assert brief["summary_counts"]["pending_review_count"] >= 2
            assert brief["summary_counts"]["recovered_count"] >= 1
            assert len(brief["top_incidents"]) >= 2
            assert len(brief["key_trends"]) >= 2

            # 3) Natural Language Watch Draft Parser (`POST /api/monitoring/watches/parse-nl`)
            r_nl = await client.post(
                "/api/monitoring/watches/parse-nl",
                json={"prompt": "每天早上八点检查所有发泡线的 TEEP，连续两天比上周同日低三个点时自动分析原因。"},
            )
            assert r_nl.status_code == 200, r_nl.text
            nl = r_nl.json()
            assert nl["auto_activated"] is False
            assert nl["notifications_enabled"] is False
            assert nl["metric_key"] == "demo_mon_teep"
            assert nl["draft_config"]["schedule"]["cron"] == "0 8 * * *"
            assert nl["draft_config"]["baseline"]["kind"] == "same_weekday_prev_week"
            assert nl["draft_config"]["rule"]["drop_pp"] == pytest.approx(3.0)
            assert nl["draft_config"]["rule"]["change_unit"] == "pp"
            assert nl["draft_config"]["rule"]["consecutive"] == 2
            assert len(nl["ambiguities"]) >= 1  # Explicitly surfaces scope / recovery ambiguities!

            # 4) Contextual Follow-Up Q&A on TEEP incident: frozen_evidence vs live_exploration!
            teep_inc_id = demo_out["teep_incident_ids"][0]
            r_ask_frozen = await client.post(
                f"/api/monitoring/incidents/{teep_inc_id}/ask",
                json={"question": "为什么夜班下降最多？其他产线是否存在相同问题？", "allow_live_exploration": False},
            )
            assert r_ask_frozen.status_code == 200, r_ask_frozen.text
            ask_f = r_ask_frozen.json()
            assert ask_f["evidence_origin"] == "frozen_evidence"
            assert ask_f["live_exploration_executed"] is False
            assert ask_f["live_exploration_offered"] is True
            assert "night" in ask_f["answer_markdown"] or "夜班" in ask_f["answer_markdown"]

            r_ask_live = await client.post(
                f"/api/monitoring/incidents/{teep_inc_id}/ask",
                json={"question": "其他产线是否存在相同问题？最近三个月是否反复发生？", "allow_live_exploration": True},
            )
            assert r_ask_live.status_code == 200, r_ask_live.text
            ask_l = r_ask_live.json()
            assert ask_l["evidence_origin"] == "frozen_and_live_exploration"
            assert ask_l["live_exploration_executed"] is True
            kinds = {x["kind"] for x in ask_l["live_exploration"]}
            assert "peer_comparison" in kinds
            assert "recurrence_90d_scan" in kinds

            # 5) Structured Human Review Feedback + Review History (`GET /api/monitoring/reviews`)
            inc_detail = (await client.get(f"/api/monitoring/incidents/{teep_inc_id}")).json()
            r_rev = await client.post(
                f"/api/monitoring/incidents/{teep_inc_id}/actions",
                json={
                    "expected_revision": inc_detail["revision"],
                    "action": "confirm",
                    "reason": "现场已核对排产调减工单",
                    "root_cause_note": "客户临时调整夜班需求，排产缩减 96 分钟",
                    "data_issue_flag": False,
                    "improvement_action": "后续提前 24 小时同步排产计划变更至监控日历",
                    "evidence_refs": [f"run:{inc_detail['latest_diagnosis_run_id']}", "WO-SCH-L01-2026-11-30"],
                },
                headers={"Idempotency-Key": f"rev-check-{uuid.uuid4().hex[:6]}"},
            )
            assert r_rev.status_code == 200, r_rev.text
            assert r_rev.json()["resolution_state"] == "confirmed"

            r_reviews = await client.get("/api/monitoring/reviews")
            assert r_reviews.status_code == 200
            revs = r_reviews.json()["items"]
            assert any(
                r["incident_id"] == teep_inc_id and "排产缩减" in r["root_cause_note"] and "同步排产计划" in r["improvement_action"]
                for r in revs
            )

            # 6) Weekly Executive Report (JSON + Markdown export)
            r_wk = await client.get("/api/monitoring/reports/weekly?days=14")
            assert r_wk.status_code == 200, r_wk.text
            wk = r_wk.json()
            assert len(wk["overall_changes"]) >= 2
            assert len(wk["core_anomalies"]) >= 2
            assert len(wk["data_quality_issues"]) >= 1
            assert len(wk["improvement_tracking"]) >= 1
            assert any(a["link"] == f"/monitoring/incidents/{teep_inc_id}" for a in wk["core_anomalies"])

            r_wk_md = await client.get("/api/monitoring/reports/weekly?days=14&format=markdown")
            assert r_wk_md.status_code == 200
            assert "# AgentLab 经营分析周报" in r_wk_md.text
            assert teep_inc_id in r_wk_md.text
        finally:
            # 7) Clean reset leaves zero demo residue!
            r_reset = await client.post("/api/monitoring/demo/reset")
            assert r_reset.status_code == 200
            assert r_reset.json()["ok"] is True
