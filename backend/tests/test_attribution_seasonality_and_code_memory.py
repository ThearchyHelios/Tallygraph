"""W1–W6 全量回归单测：实体作用域透传、日度周期性门禁、数据质量探针、决策工作表联动与编码记忆复用。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from agentlab_harness.agent import _render_governed_attribution_draft
from agentlab_harness.attribution.diagnostics import (
    evaluate_daily_seasonality,
    extract_scope_filters_for_metric,
    inspect_series_data_quality,
)
from agentlab_harness.config import DiagnosticsConfig, HarnessConfig
from agentlab_harness.decision.adapters.local import build_local_ports
from agentlab_harness.decision.explore import create_worksheet
from agentlab_harness.decision.ports import TurnContext
from agentlab_harness.diagnostics import diagnose_response
from agentlab_harness.tool import HarnessToolContext
from app.chat.code_memory import (
    apply_code_pattern,
    extract_code_tokens,
    infer_code_pattern,
    match_code_token_against_value,
    recall_code_hints_for_question,
    record_verified_code_hints_from_run,
)
from app.chat.grounding import _match_entities_fast, ground_question


def test_w1_scope_filter_extraction_handles_join_alias_and_skips_builtin() -> None:
    metric = SimpleNamespace(
        key="teep",
        name="TEEP（日/周期修正口径）",
        date_column="k.start_date_time",
        filter_sql="k.attribute_group = '009'",
        sql_template=(
            "SELECT {select_dims} ROUND(1, 2) AS teep "
            "FROM OWODS.vi_ike_iot_kpi_info k "
            "JOIN OWODS.vi_ike_iot_dn_productionline p "
            "  ON p.line_code = k.object_id AND p.plant_code = k.factory_code "
            "WHERE 1 = 1 AND k.attribute_group = '009' AND p.line_state <> '废弃' {and_where}"
        ),
        dimensions=[
            {"key": "line_code", "label": "产线", "column": "p.line_code", "entity_key": "production_line"},
            {"key": "plant_code", "label": "厂区", "column": "p.plant_code"},
        ],
    )
    turn_sql = (
        "SELECT TO_CHAR(k.start_date_time, 'YYYY-MM-DD') AS dt, k.attribute36 "
        "FROM OWODS.vi_ike_iot_kpi_info k "
        "WHERE k.attribute_group = '009' AND k.object_id = 'LN10500002' "
        "AND k.start_date_time >= DATE '2026-12-01'"
    )

    filters, label = extract_scope_filters_for_metric(
        metric=metric,
        source_name="yf_bi",
        grounding=None,
        sql_list=[turn_sql],
        use_turn_scope=True,
        dialect="oracle",
    )
    assert filters == {"line_code": "LN10500002"}
    assert "产线 = LN10500002" in label

    # 关闭本轮作用域时退回全量
    empty_f, empty_l = extract_scope_filters_for_metric(
        metric=metric,
        source_name="yf_bi",
        grounding=None,
        sql_list=[turn_sql],
        use_turn_scope=False,
        dialect="oracle",
    )
    assert empty_f == {}
    assert empty_l == ""


def test_w2_daily_seasonality_avoids_sunday_false_alarm_and_catches_tuesday_crash() -> None:
    # 构造 10 周（70 天）贴近真实产线 TEEP 分布：工作日 ~72%，周六 ~55%，周日真实波动 [29..63]
    start = date(2026, 10, 12)  # 周一
    weekday_base = [71.5, 73.0, 72.0, 74.0, 69.5, 55.0, 38.0]
    sunday_vals = [30.97, 36.43, 59.96, 29.07, 41.23, 27.85, 57.36, 39.11, 23.25, 47.53]
    sun_cursor = 0
    series: list[tuple[str, float]] = []
    for i in range(70):
        d = start + timedelta(days=i)
        if d.weekday() == 6:
            val = sunday_vals[sun_cursor]
            sun_cursor += 1
        else:
            jitter = ((i % 5) - 2) * 1.4
            val = weekday_base[d.weekday()] + jitter
        series.append((d.isoformat(), round(val, 2)))

    sun_res = evaluate_daily_seasonality(series, len(series) - 1)
    assert sun_res["applicable"] is True
    assert sun_res["target_weekday"] == "周日"
    assert sun_res["has_strong_seasonality"] is True
    assert sun_res["use_same_weekday_gate"] is True
    assert sun_res["wow_base_idx"] == 62
    # 47.53 相比历史周日中位数 ~38 位于正常或偏高区间，不被周六环比或上周日低基数误判
    assert sun_res["same_weekday_verdict"] == "within_band"

    # 测试工作日暴跌：在最后一个周二（第 64 天）模拟暴跌 -25%（73 -> 54.5）
    crashed = list(series)
    tue_idx = 64
    assert date.fromisoformat(crashed[tue_idx][0]).weekday() == 1
    crashed[tue_idx] = (crashed[tue_idx][0], 54.5)
    tue_res = evaluate_daily_seasonality(crashed, tue_idx)
    assert tue_res["target_weekday"] == "周二"
    assert tue_res["use_same_weekday_gate"] is True
    assert tue_res["same_weekday_verdict"] in ("outside_band", "far_outside_band")


def test_w3_data_quality_probes_and_governed_report_zero_uncited_numbers() -> None:
    pts = [
        *[((date(2026, 6, 11) + timedelta(days=i)).isoformat(), 0.95 + i * 0.02) for i in range(12)],
        *[((date(2026, 7, 1) + timedelta(days=i)).isoformat(), 65.0 + (i % 7)) for i in range(40)],
        ("2026-08-15", 121.43),
        ("2026-10-01", 0.0),
        ("2026-10-02", 0.0),
        ("2026-12-19", 63.64),
        ("2026-12-20", 47.53),
    ]
    warns = inspect_series_data_quality(
        pts,
        metric_name="TEEP（日/周期修正口径）",
        metric_key="teep",
        unit="%",
        sql_template="... / NULLIF(1 * 43200 * COUNT(DISTINCT k.object_id), 0)",
        physical_bounds=(0.0, 100.0),
    )
    codes = {w["code"] for w in warns}
    assert "ratio_over_100" in codes
    assert "scale_regime_shift" in codes
    assert "zero_periods_present" in codes
    over = next(w for w in warns if w["code"] == "ratio_over_100")
    assert over["peak_value"] == 121.43
    assert "43200" not in over["message"] and "100%" in over["message"]
    # A SQL constant, business name and display unit alone cannot establish a bound.
    for label in ("门店目标达成率", "服务 SLA", "TEEP"):
        warnings = inspect_series_data_quality(
            [("2026-01-01", -10), ("2026-01-02", 120)],
            metric_name=label, metric_key="rate", unit="%", sql_template="SUM(x) / 43200",
        )
        assert not warnings

    # 验证合规报告草稿：带统计范围、星期几、单位、完整度提示与质量告警，且 0 裸数字违规（tier == formal）
    ctx = HarnessToolContext(
        session_id="s1",
        turn_id="t1",
        run_id="r1",
        mode="governed",
        config=HarnessConfig(),
    )
    ctx.evidence_catalog["Q1"] = {
        "kind": "query",
        "alias": "Q1",
        "source": "yf_bi",
        "columns": ["period", "teep"],
        "row_count": len(pts),
        "rows": pts,
    }
    ctx.evidence_catalog["A1"] = {
        "kind": "analysis",
        "alias": "A1",
        "op": "baseline",
        "status": "ok",
        "verdict": "within_band",
        "label": "波动基线 · TEEP 在常规范围内",
    }
    tree = {
        "alias": "AT1",
        "metric_key": "teep",
        "metric_name": "TEEP（日/周期修正口径）",
        "unit": "%",
        "scope_label": "产线 = LN10500002",
        "base_period": "2026-12-13",
        "target_period": "2026-12-20",
        "verdict": "normal_fluctuation",
        "data_quality_warnings": [{**over, "peak_row_index": 52}],
        "stages": {
            "l0_gate": {
                "query_ref": "Q1",
                "analysis_ref": "A1",
                "base_period": "2026-12-13",
                "base_weekday": "周日",
                "target_period": "2026-12-20",
                "target_weekday": "周日",
                "base_row_index": len(pts) - 2,
                "target_row_index": len(pts) - 1,
                "prev_day_row_index": len(pts) - 2,
                "comparison_mode": "wow_same_weekday",
                "comparability_warning": "没能核对本期的数据是否到齐",
                "seasonality": {
                    "use_same_weekday_gate": True,
                    "target_weekday": "周日",
                    "prev_day_period": "2026-12-19",
                    "prev_day_weekday": "周六",
                },
            },
            "l1_factors": {"performed": False},
            "l2_entities": {"performed": False},
            "l3_topology_events": {"performed": False},
        },
    }
    draft = _render_governed_attribution_draft(tree, ctx)
    assert "产线 = LN10500002" in draft
    assert "2026-12-20（周日）" in draft
    assert "数据完整度提示" in draft
    assert "口径与数据质量提示" in draft
    rep = diagnose_response(
        raw_text=draft,
        evidence_catalog=ctx.evidence_catalog,
        mode="governed",
        run_id="r1",
        cfg=DiagnosticsConfig(),
    )
    assert rep.stats.get("uncited_numbers", 0) == 0


@pytest.mark.asyncio
async def test_w5_worksheet_inherits_attribution_early_stop_and_quality_notes() -> None:
    turn = TurnContext(
        turn_id="turn_teep_1",
        question="昨天10500002的teep如何？",
        root_question="昨天10500002的teep如何？",
        query_count=1,
        tables=["vi_ike_iot_kpi_info"],
        attribution_summaries=[
            {
                "metric_key": "teep",
                "metric_name": "TEEP（日/周期修正口径）",
                "verdict": "normal_fluctuation",
                "scope_label": "产线 = LN10500002",
                "base_period": "2026-12-13",
                "target_period": "2026-12-20",
                "data_quality_warnings": [
                    {"code": "ratio_over_100", "message": "历史序列有 4 期超出 100% 物理上限"}
                ],
            }
        ],
    )
    ports = build_local_ports()
    ws = await create_worksheet(
        problem="围绕 LN10500002 产线 TEEP 制定应对方案",
        turn=turn,
        ports=ports,
        use_llm=False,
        persist=False,
    )
    joined = "\n".join(ws.notes)
    assert "处于历史稳健正常波动区间（已早停）" in joined
    assert "超出 100% 物理上限" in joined
    assert ws.turn_summary is not None
    assert ws.turn_summary["attribution"][0]["scope_label"] == "产线 = LN10500002"


def test_w6_code_tokens_prefix_strip_and_entity_pattern_generalization() -> None:
    toks = extract_code_tokens("昨天 2026-12-20 产线 10500002 的 TEEP 如何？对比前 30 天")
    assert toks == ["10500002"]

    m = match_code_token_against_value("10500002", "LN10500002")
    assert m is not None and m["match_kind"] == "prefix_stripped" and m["prefix"] == "LN"

    pat = infer_code_pattern("LN10500002", token="10500002")
    assert pat is not None
    assert apply_code_pattern("10500009", pat) == "LN10500009"
    assert apply_code_pattern("LN10500009", pat) == "LN10500009"
    assert apply_code_pattern("99999999", pat) is None  # tight prefix 10xx protects unrelated numeric codes

    from app.db.models_ontology import CanonicalEntity

    # 标准业务实体只存了 LN10500002：既能反向命中 10500002，也能泛化命中从未录过的 10500009
    ent = CanonicalEntity(
        id="ent_line",
        key="production_line",
        label="产线",
        description="",
        aliases=["生产线"],
        members=[
            {"id": "m1", "value": "LN10500002", "label": "LN10500002", "aliases": [], "source_codes": {"yf_bi": "LN10500002"}}
        ],
        bindings=[
            {"source_id": "ds1", "source_name": "yf_bi", "table_name": "vi_ike_iot_kpi_info", "column_name": "object_id", "status": "confirmed"}
        ],
    )
    hits_exact = _match_entities_fast([ent], question="昨天10500002的teep如何？", allowed_source_names={"yf_bi"})
    assert len(hits_exact) == 1
    assert hits_exact[0]["matched_members"][0]["canonical_value"] == "LN10500002"

    hits_gen = _match_entities_fast([ent], question="帮我查一下10500009今天的良率", allowed_source_names={"yf_bi"})
    assert len(hits_gen) == 1
    assert hits_gen[0]["matched_members"][0]["canonical_value"] == "LN10500009"
    assert hits_gen[0]["matched_members"][0].get("pattern_inferred") is True


@pytest.mark.asyncio
async def test_w6_cross_session_code_memory_record_and_grounding_recall() -> None:
    from app.core import artifact_store
    from app.db.base import SessionLocal, init_db
    from app.db.models import Artifact, DataSource, Run

    await init_db()

    ds_id = f"ds_{uuid.uuid4().hex[:8]}"
    ds_name = f"yf_bi_{uuid.uuid4().hex[:6]}"
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    snap_ok_id = await artifact_store.put_json(
        {
            "alias": "Q1",
            "source": ds_name,
            "kind": "oracle",
            "sql": (
                "SELECT k.start_date_time, k.attribute36 "
                "FROM OWODS.vi_ike_iot_kpi_info k "
                "WHERE k.attribute_group = '009' AND k.object_id = 'LN10500002'"
            ),
            "columns": ["start_date_time", "attribute36"],
            "rows": [["2026-12-20", 56.78]],
            "row_count": 1,
        },
        kind="query",
        run_id=run_id,
        node_id="agent1",
    )
    snap_empty_id = await artifact_store.put_json(
        {
            "alias": "Q0",
            "source": ds_name,
            "kind": "oracle",
            "sql": "SELECT * FROM wrong_tbl WHERE wrong_col = '10500002'",
            "columns": ["wrong_col"],
            "rows": [],
            "row_count": 0,
        },
        kind="query",
        run_id=run_id,
        node_id="agent1",
    )

    async with SessionLocal() as session:
        ds = DataSource(
            id=ds_id,
            name=ds_name,
            kind="oracle",
            enabled=True,
            options={},
            schema_cache={
                "tables": {
                    "vi_ike_iot_kpi_info": {
                        "columns": [
                            {"name": "start_date_time", "type": "DATE"},
                            {"name": "object_id", "type": "VARCHAR2"},
                            {"name": "attribute36", "type": "NUMBER"},
                        ]
                    },
                    "wrong_tbl": {"columns": [{"name": "wrong_col", "type": "VARCHAR2"}]},
                }
            },
        )
        session.add(ds)
        session.add(Run(id=run_id, status="succeeded", graph={}, input={}, output={}))
        await session.commit()

        saved = await record_verified_code_hints_from_run(
            session,
            run_id=run_id,
            question="昨天10500002的teep如何？",
        )
        assert saved == 1  # 只记住非空查询，忽略 row_count=0 的 wrong_tbl

        # 全新会话询问相同编号 10500002 -> 精确召回
        bundle_same = await ground_question(session, "10500002 这周走势怎么样？", datasource_ids=[ds_id])
        assert any(
            h["table_name"] == "vi_ike_iot_kpi_info"
            and h["column_name"] == "object_id"
            and h["resolved_code"] == "LN10500002"
            and h["confidence"] == "verified_exact"
            for h in bundle_same.matched_code_hints
        )
        assert "vi_ike_iot_kpi_info.object_id = 'LN10500002'" in bundle_same.system_context

        # 全新会话询问从未出现过的同类产线编号 10500009 -> 规律泛化自动命中并选入底表
        bundle_sibling = await ground_question(session, "帮我看看 10500009 昨天的 TEEP", datasource_ids=[ds_id])
        assert any(
            h["table_name"] == "vi_ike_iot_kpi_info"
            and h["column_name"] == "object_id"
            and h["resolved_code"] == "LN10500009"
            and h["confidence"] == "verified_pattern"
            for h in bundle_sibling.matched_code_hints
        )
        assert any(t["table_name"] == "vi_ike_iot_kpi_info" for t in bundle_sibling.matched_tables)
        assert "vi_ike_iot_kpi_info.object_id = 'LN10500009'" in bundle_sibling.system_context

        # 确认不会误伤无关编码
        hints_unrelated = await recall_code_hints_for_question(
            session,
            question="订单 99887766 状态如何",
            sources=[ds],
        )
        assert hints_unrelated == []
