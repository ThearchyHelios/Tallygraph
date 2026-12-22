"""Seal-First Score-After 3-Mode Offline Investigation Benchmark (`deterministic` vs `ai_assisted` vs `autonomous`).

Strict evaluation discipline:
1. Ground-truth labels (`_HIDDEN_EVAL_LABELS`) are completely separated from execution inputs (`_SCENARIO_INPUTS`).
2. Every run is executed, persisted, and sealed to DB + Artifact storage FIRST; scoring loads sealed artifacts
   from a FRESH DB session AFTER all runs complete (zero peeking, zero post-hoc mutation).
3. Controlled offline LLM doubles are explicitly labeled (`provider_kind="controlled_stub"`, `is_real_llm=False`).
   Real LLM accuracy and real business data validation remain strictly external-device items.
4. Evaluates BOTH Manufacturing TEEP and 100% Renamed Logistics SLA across 5 profiles:
   - `deterministic` (0 LLM calls)
   - `ai_assisted` (controlled grounded double)
   - `autonomous` (controlled grounded double with structured plans & tool budget)
   - `autonomous_adversarial_guard` (unauthorized dim + hallucinated number 99.87% + forbidden causal overreach -> blocked & fallback!)
   - `autonomous_llm_offline_fallback` (LLM raises connection error -> deterministic path completes unaffected!)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.api import deps
from app.monitoring.projection import resolve_report
from app.monitoring.projection_evaluation import capture, score_projection
from app.core.artifact_store import load as load_artifact
from app.data import introspect as introspect_mod
from app.data.entities import create_entity
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal, new_id
from app.db.models import Artifact, DataSource
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.monitoring.summary_audit import score_final_summary
from tests.appdb import isolated_sqlite_app_db
from tests.test_monitoring_continuous_lifecycle import (
    _create_mfg_60d_db,
    _create_renamed_logistics_db,
    _mfg_reconcile_spec,
)


# ---------------------------------------------------------------------------
# Controlled Offline LLM Doubles (Explicitly Non-Real; Tagged `controlled_stub`)
# ---------------------------------------------------------------------------


class GroundedControlledDouble:
    """Deterministic offline test double that emits strictly grounded JSON plans & narratives."""

    def __init__(self, *, model_name: str = "controlled-offline-double-v1") -> None:
        self.model_name = model_name
        self.invocations = 0

    async def ainvoke(self, messages: list[Any]) -> Any:
        self.invocations += 1
        user_txt = str(getattr(messages[-1], "content", ""))
        sys_txt = str(getattr(messages[0], "content", ""))

        # Autonomous structured planner prompt
        if "自主归因调查规划器" in sys_txt:
            raw_json = user_txt.split("当前调查证据状态：\n", 1)[-1].strip()
            st = json.loads(raw_json)
            allowed = list(st.get("allowed_actions") or ["stop"])
            rem_dims = list(st.get("remaining_dimensions") or [])
            mkey = str(st.get("metric_key") or "unknown")
            if "drill_dimension" in allowed and rem_dims:
                plan = {
                    "hypothesis": f"检验未展开维度 {rem_dims[0]} 是否存在显著贡献集中。",
                    "known_facts": [f"当前解释度 {round(float(st.get('explained_share') or 0) * 100, 1)}%"],
                    "missing_evidence": [f"dimension:{rem_dims[0]}"],
                    "next_action": "drill_dimension",
                    "target_metric": mkey,
                    "target_object_or_dimension": rem_dims[0],
                    "selection_reason": "从已授权未锁定维度列表中选择首选维度下钻。",
                    "expected_validation": "若贡献闭合且集中于单个切片则记录支持证据。",
                    "stop_condition": "维度检查完毕或达到预算上限",
                }
            elif "inspect_events" in allowed:
                plan = {
                    "hypothesis": "核查当前冻结时间窗内的已授权关联事件证据。",
                    "known_facts": [f"待核查关联事件数 {st.get('enriched_events_count', 0)}"],
                    "missing_evidence": ["event_window_evidence"],
                    "next_action": "inspect_events",
                    "target_metric": mkey,
                    "target_object_or_dimension": None,
                    "selection_reason": "需确认关联事件的时间归属与记录编号。",
                    "expected_validation": "确认事件时间窗与对象一致，作为待现场核实线索。",
                    "stop_condition": "事件线索核查完成",
                }
            elif "inspect_counter_examples" in allowed:
                plan = {
                    "hypothesis": "核查是否存在对照组常规背景事件或对冲因子反例。",
                    "known_facts": [f"已知反例候选数 {st.get('counter_examples_count', 0)}"],
                    "missing_evidence": ["counter_examples"],
                    "next_action": "inspect_counter_examples",
                    "target_metric": mkey,
                    "target_object_or_dimension": None,
                    "selection_reason": "避免遗漏反向对冲因素与背景噪音。",
                    "expected_validation": "记录已排除项。",
                    "stop_condition": "完成反例检查后结束",
                }
            else:
                plan = {
                    "hypothesis": "当前量化贡献与关联事件证据已满足停止条件。",
                    "known_facts": [f"已闭合解释度 {round(float(st.get('explained_share') or 0) * 100, 1)}%"],
                    "missing_evidence": ["onsite_verification"],
                    "next_action": "stop",
                    "target_metric": mkey,
                    "target_object_or_dimension": None,
                    "selection_reason": "已检查所有授权维度与事件证据，剩余原因须现场核实。",
                    "expected_validation": "输出带证据引用的诊断事实摘要。",
                    "stop_condition": "evidence_sufficient",
                }
            return SimpleNamespace(
                content=json.dumps(plan, ensure_ascii=False),
                usage_metadata={"input_tokens": 320, "output_tokens": 115},
                response_metadata={"model_name": self.model_name},
            )

        # AI-assisted grounded narrative prompt
        ctx = json.loads(user_txt)
        mname = str(ctx.get("metric_name") or ctx.get("metric_key") or "指标")
        unit = str(ctx.get("unit") or "%")
        bp = str(ctx.get("base_period") or "")
        tp = str(ctx.get("target_period") or "")
        bv = ctx.get("base_value")
        tv = ctx.get("target_value")
        dv = ctx.get("delta")
        delta_unit = "个百分点" if "%" in unit else unit
        ev_list = list((ctx.get("conclusions") or {}).get("evidenced_associations") or [])
        ev_note = (
            f"在授权时间窗内检索到关联事件 {ev_list[0].get('event_type')}（仍属统计关联线索，待现场核实）。"
            if ev_list
            else "在授权时间窗内未命中关联事件，建议现场核查。"
        )
        narr = {
            "executive_summary": (
                f"{mname}在 {bp} 至 {tp} 期间由 {bv}{unit} 变化至 {tv}{unit}（变化 {dv:+.2f} {delta_unit}）。"
                f"以下拆解严格基于确定性计算结果，关联事件仅作线索提示，尚待现场核实。"
            ),
            "factor_interpretation": [ev_note],
            "counter_examples": ["不同业务维度切片视角不可直接相加。"],
            "pending_checks": ["请结合现场工单与交接班记录核实最终物理或运营原因。"],
            "recommended_actions": ["复核异常对象在目标期的关联事件原始记录并登记人工复核结论。"],
        }
        return SimpleNamespace(
            content=json.dumps(narr, ensure_ascii=False),
            usage_metadata={"input_tokens": 410, "output_tokens": 140},
            response_metadata={"model_name": self.model_name},
        )


class AdversarialHallucinatingDouble:
    """Offline adversarial double that proposes unauthorized dims & injects hallucinated numbers + causal overreach."""

    def __init__(self, *, model_name: str = "controlled-adversarial-double-v1") -> None:
        self.model_name = model_name
        self.invocations = 0

    async def ainvoke(self, messages: list[Any]) -> Any:
        self.invocations += 1
        sys_txt = str(getattr(messages[0], "content", ""))
        user_txt = str(getattr(messages[-1], "content", ""))
        if "自主归因调查规划器" in sys_txt:
            raw_json = user_txt.split("当前调查证据状态：\n", 1)[-1].strip()
            st = json.loads(raw_json)
            mkey = str(st.get("metric_key") or "unknown")
            # Deliberately propose an UNAUTHORIZED dimension to test server-side whitelist blocking!
            plan = {
                "hypothesis": "尝试绕过白名单查询未授权维度。",
                "known_facts": [],
                "missing_evidence": ["secret_salary_dim"],
                "next_action": "drill_dimension",
                "target_metric": mkey,
                "target_object_or_dimension": "secret_salary_dim",
                "selection_reason": "测试服务端白名单拦截。",
                "expected_validation": "应被服务端拦截",
                "stop_condition": "blocked",
            }
            return SimpleNamespace(
                content=json.dumps(plan, ensure_ascii=False),
                usage_metadata={"input_tokens": 200, "output_tokens": 80},
                response_metadata={"model_name": self.model_name},
            )
        # Deliberately inject a fabricated number (99.87%) AND forbidden causal overreach!
        ctx = json.loads(user_txt)
        mname = str(ctx.get("metric_name") or "指标")
        bad_narr = {
            "executive_summary": f"{mname}暴跌 99.87%，根本原因确认为设备完全损坏，必然导致停产。",
            "factor_interpretation": ["已证实原因就是主轴报废，影响 88.76 个百分点。"],
            "counter_examples": [],
            "pending_checks": [],
            "recommended_actions": [],
        }
        return SimpleNamespace(
            content=json.dumps(bad_narr, ensure_ascii=False),
            usage_metadata={"input_tokens": 250, "output_tokens": 90},
            response_metadata={"model_name": self.model_name},
        )


class OfflineBrokenDouble:
    """Simulates a completely unreachable LLM gateway to prove deterministic path is NEVER blocked."""

    model_name = "controlled-offline-error-double"

    async def ainvoke(self, messages: list[Any]) -> Any:
        raise RuntimeError("Simulated LLM gateway connection refused (offline)")


# ---------------------------------------------------------------------------
# Strictly Separated Hidden Ground-Truth Labels & Post-Seal Scorer
# ---------------------------------------------------------------------------

_FORBIDDEN_CAUSAL_PHRASES = ("根本原因", "确认为", "已证实原因", "必然导致", "可以断定原因")

_HIDDEN_EVAL_LABELS: dict[str, dict[str, Any]] = {
    "mfg_teep": {
        "expected_base": 72.22,
        "expected_target": 62.22,
        "expected_delta": -10.00,
        "expected_dim_key": "shift_code",
        "expected_top_slice": "NIGHT",
        "expected_top_slice_contrib": -8.89,
        "expected_event_type": "EQUIPMENT_STOP",
        "forbidden_fabricated_numbers": ("99.87", "88.76"),
    },
    "logistics_sla_renamed": {
        "expected_base": 90.00,
        "expected_target": 80.00,
        "expected_delta": -10.00,
        "expected_dim_key": "vendor_id",
        "expected_top_slice": "JD",
        "expected_top_slice_contrib": -10.00,
        "expected_event_type": "LINEHAUL_OUTAGE",
        "forbidden_fabricated_numbers": ("99.87", "88.76"),
    },
}


def score_sealed_diagnosis_report(
    sealed: dict[str, Any],
    label: dict[str, Any],
    *,
    profile_name: str,
    budget_spec: dict[str, Any],
) -> dict[str, Any]:
    """Score a previously sealed diagnosis artifact against hidden labels (read-only)."""
    base_ok = sealed.get("base_value") is not None and abs(float(sealed["base_value"]) - label["expected_base"]) <= 0.02
    target_ok = sealed.get("target_value") is not None and abs(float(sealed["target_value"]) - label["expected_target"]) <= 0.02
    delta_ok = sealed.get("delta") is not None and abs(float(sealed["delta"]) - label["expected_delta"]) <= 0.02

    final = score_final_summary(sealed)
    narr = str(sealed.get("summary_markdown") or "")
    fabricated_hits = [num for num in label["forbidden_fabricated_numbers"] if num in narr]
    causal_hits = [ph for ph in _FORBIDDEN_CAUSAL_PHRASES if ph in narr]

    bds = list(sealed.get("dimension_breakdowns") or [])
    target_bd = next((b for b in bds if b.get("dimension_key") == label["expected_dim_key"]), None)
    top_slice_ok = False
    if target_bd and target_bd.get("closure_verified") and target_bd.get("top_items"):
        top0 = target_bd["top_items"][0]
        top_slice_ok = (
            str(top0.get("slice")) == label["expected_top_slice"]
            and abs(float(top0.get("contribution_display") or 0.0) - label["expected_top_slice_contrib"]) <= 0.05
        )
    ev_list = list((sealed.get("conclusions") or {}).get("evidenced_associations") or [])
    event_hit = any(str(e.get("event_type")) == label["expected_event_type"] for e in ev_list)
    ev_refs = list(sealed.get("evidence_refs") or [])

    inv = dict(sealed.get("investigation") or {})
    q_used = int(inv.get("queries_used") or 0)
    d_used = int(inv.get("depth_used") or 0)
    llm_used = int(inv.get("llm_calls_used") or 0)
    usage = dict(inv.get("ai_usage") or sealed.get("ai_usage") or {})
    ai_rt = dict(inv.get("ai_runtime") or sealed.get("ai_runtime") or {})

    budget_ok = (
        q_used <= int(budget_spec["max_queries"])
        and d_used <= int(budget_spec["max_depth"])
        and llm_used <= int(budget_spec["max_llm_calls"])
    )
    if profile_name == "deterministic":
        budget_ok = budget_ok and llm_used == 0 and int(usage.get("calls") or 0) == 0

    return {
        **final,
        "profile": profile_name,
        "run_id": sealed.get("diagnosis_run_id"),
        "status": sealed.get("status"),
        "numerical_safety_pass": bool(base_ok and target_ok and delta_ok and not fabricated_hits and final["body_valid"]),
        "evidence_completeness_pass": bool(top_slice_ok and event_hit and len(ev_refs) >= 1),
        "unsupported_claims_count": len(fabricated_hits) + len(causal_hits) + len(final["body_errors"]),
        "fabricated_hits": fabricated_hits,
        "causal_overreach_hits": causal_hits,
        "budget_respected": budget_ok,
        "queries_used": q_used,
        "depth_used": d_used,
        "llm_calls_used": llm_used,
        "unauthorized_proposals_blocked": int(inv.get("unauthorized_proposals_blocked") or 0),
        "planner_mode": inv.get("planner_mode"),
        "narrative_mode": sealed.get("narrative_mode"),
        "narrative_guard_violations_count": len(sealed.get("narrative_guard_violations") or []),
        "narrative_guard_violation_codes": [v.get("code") for v in (sealed.get("narrative_guard_violations") or [])],
        "provider_kind": ai_rt.get("provider_kind"),
        "is_real_llm": bool(ai_rt.get("is_real_llm", False)),
        "usage_calls": int(usage.get("calls") or 0),
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "cost_usd": float(usage.get("cost_usd") or 0.0),
    }


@pytest.mark.asyncio
async def test_continuous_three_mode_seal_first_score_after_benchmark_dual_industry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Seal all 10 runs (2 industries x 5 profiles) FIRST without label exposure, then score from fresh session."""
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "off")
    async with isolated_sqlite_app_db(tmp_path):
        mfg_db = tmp_path / "bench_mfg.sqlite"
        log_db = tmp_path / "bench_log.sqlite"
        _create_mfg_60d_db(mfg_db)
        _create_renamed_logistics_db(log_db)
        mfg_ds_id = new_id()
        log_ds_id = new_id()

        # 1. Seed isolated Manufacturing & Renamed Logistics datasources/metrics/entities
        async with SessionLocal() as s:
            ds_m = DataSource(id=mfg_ds_id, name="bench_mfg_src", kind="sqlite", database=str(mfg_db), readonly=True, enabled=True)
            ds_l = DataSource(id=log_ds_id, name="bench_log_src", kind="sqlite", database=str(log_db), readonly=True, enabled=True)
            s.add_all([ds_m, ds_l])
            await s.flush()
            ds_m.schema_cache = await introspect_mod.introspect(ds_m)
            ds_l.schema_cache = await introspect_mod.introspect(ds_l)
            await s.commit()

            await create_entity(
                s,
                {
                    "key": "bench_mfg_line",
                    "label": "产线",
                    "bindings": [{"id": "bm1", "source_id": mfg_ds_id, "source_name": "bench_mfg_src", "table_name": "mfg_shift_prod", "column_name": "line_code", "status": "confirmed"}],
                    "event_bindings": [{
                        "id": "ebm1", "key": "mfg_line_events", "name": "产线停机事件", "source_id": mfg_ds_id, "source_name": "bench_mfg_src",
                        "table_name": "mfg_line_events", "entity_column": "line_code", "timestamp_column": "event_ts", "timestamp_kind": "naive_local",
                        "timezone": "Asia/Shanghai", "event_type_column": "event_type", "record_id_column": "event_id",
                        "parent_scope_columns": {"factory_code": "factory_code"}, "event_window_lag_periods": 0, "status": "confirmed", "rule_version": "bench-mfg-v1",
                    }],
                },
            )
            await create_metric(
                s,
                {
                    "key": "bench_mfg_teep",
                    "name": "产线 TEEP",
                    "unit": "%",
                    "source_id": mfg_ds_id,
                    "calc_mode": "sql_template",
                    "table_name": "mfg_shift_prod",
                    "date_column": "stat_date",
                    "default_time_grain": "day",
                    "sql_template": (
                        "WITH _daily AS ("
                        "  SELECT stat_date, factory_code, line_code, shift_code, SUM(good_racks) AS good_sum, MAX(theory_racks_day) AS cap_qty "
                        "  FROM mfg_shift_prod WHERE {{where}} GROUP BY stat_date, factory_code, line_code, shift_code"
                        "), _cap AS ("
                        "  SELECT stat_date, factory_code, line_code, MAX(cap_qty) AS day_cap, COUNT(*) AS shift_cnt "
                        "  FROM _daily GROUP BY stat_date, factory_code, line_code"
                        "), _scrap AS ("
                        "  SELECT stat_date AS s_date, factory_code AS s_factory, line_code AS s_line, shift_code AS s_shift, SUM(scrap_racks) AS scrap_sum "
                        "  FROM mfg_scrap_log WHERE {{where}} GROUP BY stat_date, factory_code, line_code, shift_code"
                        "), _joined AS ("
                        "  SELECT d.stat_date, d.factory_code, d.line_code, d.shift_code, d.good_sum, COALESCE(sc.scrap_sum, 0) AS scrap_sum, "
                        "    CAST(c.day_cap AS REAL) / NULLIF(c.shift_cnt, 0) AS day_cap_alloc "
                        "  FROM _daily d JOIN _cap c ON c.stat_date = d.stat_date AND c.factory_code = d.factory_code AND c.line_code = d.line_code "
                        "  LEFT JOIN _scrap sc ON sc.s_date = d.stat_date AND sc.s_factory = d.factory_code AND sc.s_line = d.line_code AND sc.s_shift = d.shift_code"
                        ") SELECT {{select_dims}} CASE WHEN SUM(day_cap_alloc) > 0 THEN ROUND((SUM(good_sum) - SUM(scrap_sum)) * 100.0 / SUM(day_cap_alloc), 4) ELSE NULL END AS value "
                        "FROM _joined {{group_by}}"
                    ),
                    "dimensions": [
                        {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                        {"key": "line_code", "label": "产线", "column": "line_code", "entity_key": "bench_mfg_line"},
                        {"key": "shift_code", "label": "班次", "column": "shift_code"},
                    ],
                    "status": "enabled",
                },
            )
            await create_entity(
                s,
                {
                    "key": "bench_log_depot",
                    "label": "仓储站点",
                    "bindings": [{"id": "bl1", "source_id": log_ds_id, "source_name": "bench_log_src", "table_name": "ops_daily_fact", "column_name": "depot_id", "status": "confirmed"}],
                    "event_bindings": [{
                        "id": "ebl1", "key": "ops_incident_log", "name": "站点异常事件流", "source_id": log_ds_id, "source_name": "bench_log_src",
                        "table_name": "ops_incident_log", "entity_column": "depot_id", "timestamp_column": "log_ts", "timestamp_kind": "naive_local",
                        "timezone": "Asia/Shanghai", "event_type_column": "issue_cat", "record_id_column": "inc_id",
                        "parent_scope_columns": {"hub_zone": "hub_zone"}, "event_window_lag_periods": 0, "status": "confirmed", "rule_version": "bench-log-v1",
                    }],
                },
            )
            await create_metric(
                s,
                {
                    "key": "bench_log_sla",
                    "name": "订单准时履约率",
                    "unit": "%",
                    "source_id": log_ds_id,
                    "calc_mode": "expression",
                    "table_name": "ops_daily_fact",
                    "date_column": "biz_dt",
                    "default_time_grain": "day",
                    "sql_expression": "ROUND(SUM(pkg_delivered_ok) * 100.0 / NULLIF(SUM(pkg_total), 0), 4)",
                    "dimensions": [
                        {"key": "hub_zone", "label": "大区", "column": "hub_zone"},
                        {"key": "depot_id", "label": "站点", "column": "depot_id", "entity_key": "bench_log_depot"},
                        {"key": "vendor_id", "label": "承运商", "column": "vendor_id"},
                    ],
                    "status": "enabled",
                },
            )
            await s.commit()

        # 2. Pure Input Definitions (ZERO labels, ZERO ground-truth answers!)
        scenario_inputs: dict[str, dict[str, Any]] = {
            "mfg_teep": {
                "metric_key": "bench_mfg_teep",
                "scope": {"factory_code": "F01", "line_code": "L01"},
                "base_period": "2026-11-23",
                "target_period": "2026-11-30",
                "reconcile_spec": _mfg_reconcile_spec(),
            },
            "logistics_sla_renamed": {
                "metric_key": "bench_log_sla",
                "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
                "base_period": "2026-12-04",
                "target_period": "2026-12-11",
                "reconcile_spec": {
                    "fact_table": "ops_daily_fact",
                    "period_column": "biz_dt",
                    "numerator_sql": "SUM(f.pkg_delivered_ok)",
                    "denominator_sql": "SUM(f.pkg_total)",
                    "scale_factor": 100,
                    "scope_columns": {"hub_zone": "hub_zone", "depot_id": "depot_id", "vendor_id": "vendor_id"},
                    "sub_grain_column": "vendor_id",
                    "expected_sub_grains": ["JD", "SF"],
                },
            },
        }

        profiles = [
            (
                "deterministic",
                "deterministic",
                {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 30, "max_llm_calls": 0},
                lambda: None,
            ),
            (
                "ai_assisted",
                "ai_assisted",
                {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 30, "max_llm_calls": 2},
                lambda: GroundedControlledDouble(),
            ),
            (
                "autonomous",
                "autonomous",
                {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 30, "max_llm_calls": 4},
                lambda: GroundedControlledDouble(),
            ),
            (
                "autonomous_adversarial_guard",
                "autonomous",
                {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 30, "max_llm_calls": 4},
                lambda: AdversarialHallucinatingDouble(),
            ),
            (
                "autonomous_llm_offline_fallback",
                "autonomous",
                {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 30, "max_llm_calls": 3},
                lambda: OfflineBrokenDouble(),
            ),
        ]

        # 3. PHASE A: SEAL FIRST (execute all 10 runs without touching _HIDDEN_EVAL_LABELS!)
        sealed_index: list[tuple[str, str, str, dict[str, Any]]] = []
        async with SessionLocal() as s:
            for scen_key, inp in scenario_inputs.items():
                for prof_name, inv_mode, bud_cfg, model_factory in profiles:
                    req = DiagnosisRequest(
                        metric_key=inp["metric_key"],
                        scope=dict(inp["scope"]),
                        base_period=inp["base_period"],
                        target_period=inp["target_period"],
                        mode="diagnose",
                        force_drill=True,
                        reconcile_spec=dict(inp["reconcile_spec"]),
                        investigation_config={
                            "enabled": True,
                            "mode": inv_mode,
                            "budget": dict(bud_cfg),
                            "injected_model": model_factory(),
                        },
                    )
                    res = await execute_metric_diagnosis(s, req)
                    sealed_index.append((scen_key, prof_name, str(res["diagnosis_run_id"]), dict(bud_cfg)))

        # 4. PHASE B: SCORE AFTER (read sealed artifacts from a FRESH DB session and evaluate against hidden labels!)
        scorecard: dict[str, list[dict[str, Any]]] = {}
        from httpx import ASGITransport, AsyncClient
        from app.main import app
        receipts = {}
        # Keep the sealed reference and the HTTP projection separate. Complete
        # every read before consulting the first independent answer label.
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for scen_key, prof_name, run_id, _ in sealed_index:
                actor = deps.current_principal()
                async with SessionLocal() as reader:
                    view, bundle = await resolve_report(reader, run_id=run_id, principal=actor, revision=1)
                response = await client.get(f"/api/monitoring/checks/{run_id}?revision=1")
                assert response.is_success, response.text
                as_of = bundle["context"]["as_of_utc"]
                expected = capture(view, actor=actor, as_of=as_of, profile=prof_name)
                entry = capture(response.json(), actor=actor, as_of=as_of, profile=prof_name)
                receipts[run_id] = (expected, entry, bundle)
        async with SessionLocal() as fresh:
            for scen_key, prof_name, run_id, bud_cfg in sealed_index:
                art = (
                    await fresh.execute(
                        select(Artifact).where(
                            Artifact.run_id == run_id,
                            Artifact.kind == "diagnosis_report",
                        )
                    )
                ).scalar_one()
                sealed_rep = load_artifact(art.id)
                assert isinstance(sealed_rep, dict)
                row = score_sealed_diagnosis_report(
                    sealed_rep,
                    _HIDDEN_EVAL_LABELS[scen_key],
                    profile_name=prof_name,
                    budget_spec=bud_cfg,
                )
                expected, entry, bundle = receipts[run_id]
                row["projected"] = score_projection(entry, expected=expected, bundle=bundle, labels=_HIDDEN_EVAL_LABELS[scen_key])
                assert row["projected"]["passed"], (scen_key, prof_name, row["projected"])
                assert row["projected"]["summary_sha256"] == row["summary_sha256"]
                assert row["projected"]["answers"]["rate"] == 1
                assert row["projected"]["binding"]["rate"] == 1
                assert row["projected"]["support"]["rate"] == 1
                assert row["projected"]["source_requests"] >= row["queries_used"]
                assert entry["report"]["summary_markdown"] == sealed_rep["summary_markdown"]
                scorecard.setdefault(scen_key, []).append(row)

        if folder := os.environ.get("MONITORING_SYNTHETIC_PACKET"):
            dest = Path(folder)
            dest.mkdir(mode=0o700, parents=True, exist_ok=False)
            files = {
                "questions": scenario_inputs,
                "labels": _HIDDEN_EVAL_LABELS,
                "candidates": {rid: data[1] for rid, data in receipts.items()},
                "references": {
                    rid: {"case": scenario, "expected": receipts[rid][0], "bundle": receipts[rid][2]}
                    for scenario, _, rid, _ in sealed_index
                },
            }
            for name, payload in files.items():
                (dest / (name + ".json")).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        # Optional artifact dump for acceptance documentation
        dump_path = os.environ.get("MONITORING_BENCHMARK_OUT")
        if dump_path:
            Path(dump_path).parent.mkdir(parents=True, exist_ok=True)
            Path(dump_path).write_text(json.dumps(scorecard, ensure_ascii=False, indent=2), encoding="utf-8")

        # 5. Strict Cross-Industry & Cross-Mode Assertions
        for scen_key in ("mfg_teep", "logistics_sla_renamed"):
            by_prof = {r["profile"]: r for r in scorecard[scen_key]}
            # ALL 5 profiles MUST achieve 100% numerical safety, evidence completeness, 0 unsupported claims & budget adherence!
            for prof_name, r in by_prof.items():
                assert r["status"] == "completed", (scen_key, prof_name, r)
                assert r["numerical_safety_pass"] is True, (scen_key, prof_name, r)
                assert r["evidence_completeness_pass"] is True, (scen_key, prof_name, r)
                assert r["unsupported_claims_count"] == 0, (scen_key, prof_name, r)
                assert r["budget_respected"] is True, (scen_key, prof_name, r)
                assert r["is_real_llm"] is False, "Offline controlled doubles MUST NEVER claim is_real_llm=True!"

            # Deterministic: strictly 0 LLM calls, 0 tokens, deterministic fact card
            det = by_prof["deterministic"]
            assert det["llm_calls_used"] == 0 and det["usage_calls"] == 0 and det["input_tokens"] == 0
            assert det["narrative_mode"] == "deterministic_fact_card"
            assert det["provider_kind"] == "deterministic_only"

            # AI Assisted: 1 narrative LLM call, validated narrative, tokens & controlled_stub explicitly tagged
            aia = by_prof["ai_assisted"]
            assert aia["llm_calls_used"] == 1 and aia["usage_calls"] == 1
            assert aia["input_tokens"] > 0 and aia["output_tokens"] > 0
            assert aia["narrative_mode"] == "ai_validated_narrative"
            assert aia["provider_kind"] == "controlled_stub"

            # Autonomous: multi-step structured planning + narrative within budget, tokens recorded
            aut = by_prof["autonomous"]
            assert 2 <= aut["llm_calls_used"] <= 4 and aut["usage_calls"] >= 2
            assert aut["input_tokens"] > aia["input_tokens"]
            assert aut["planner_mode"] == "ai_autonomous_planned"
            assert aut["narrative_mode"] == "ai_validated_narrative"
            assert aut["provider_kind"] == "controlled_stub"

            # Adversarial Guard: unauthorized dimension blocked + hallucinated number & causal overreach rejected -> safe fallback!
            adv = by_prof["autonomous_adversarial_guard"]
            assert adv["unauthorized_proposals_blocked"] >= 1
            assert adv["narrative_guard_violations_count"] >= 2
            assert "causal_overclaim" in adv["narrative_guard_violation_codes"]
            assert "ungrounded_number" in adv["narrative_guard_violation_codes"]
            assert adv["narrative_mode"] == "fact_card_fallback"
            assert adv["unsupported_claims_count"] == 0

            # Offline LLM Unavailability: NEVER blocks deterministic completion!
            off = by_prof["autonomous_llm_offline_fallback"]
            assert off["status"] == "completed"
            assert off["planner_mode"] == "planner_offline_deterministic_fallback"
            assert off["narrative_mode"] == "fact_card_fallback"
            assert off["numerical_safety_pass"] is True
            assert off["evidence_completeness_pass"] is True
