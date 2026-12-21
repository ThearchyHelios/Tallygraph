"""Wave B 测试：受管模型接入问数实测、口径绑定与表格型工单三种录入方式等价性。"""
from __future__ import annotations

from dataclasses import replace
import json

import pytest

from agentlab_harness.decision import DecisionEngine
from agentlab_harness.decision.grounding_turn import map_table_rows_to_fact, prefill_model_facts_from_turn
from agentlab_harness.decision.models.builtin import get_builtin_model
from agentlab_harness.decision.ports import TurnContext, get_decision_ports
from agentlab_sdk import AsyncHarnessClient
from app.main import app


class _FakeTurnFactSource:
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


@pytest.mark.asyncio
async def test_b1_prefill_model_facts_from_turn_maps_scalars_and_leaves_unmapped_missing() -> None:
    """B1：从问数快照映射实测数值，标为 turn 来源，未映射的必填项留空并写入 missing_keys（绝不填示例值）。"""
    model = get_builtin_model("mfg-order-quote-gate")
    assert model is not None
    turn = TurnContext(
        turn_id="turn_b1_quote",
        question="查一下目前急单需求数量和产线可用工时",
        query_count=1,
        tables=["mes_line_capacity"],
        numeric_highlights=[
            {"query": "Q1", "source": "mes", "column": "order_qty", "latest": 600.0, "mean": 580.0, "count": 5},
            {"query": "Q1", "source": "mes", "column": "line_available_hours", "latest": 48.0, "mean": 45.0, "count": 5},
        ],
    )
    ports = replace(get_decision_ports(), fact_source=_FakeTurnFactSource(turn))
    res = await prefill_model_facts_from_turn(model, "turn_b1_quote", ports=ports, use_llm=False)

    assert res["facts"]["order_qty"] == 600
    assert res["facts"]["line_available_hours"] == 48.0
    assert res["fact_sources"]["order_qty"] == "turn"
    assert res["fact_sources"]["line_available_hours"] == "turn"
    # 未在问数中出现的必填字段必须留在 missing_keys，绝不能填模型示例值
    assert "target_unit_price" in res["missing_keys"]
    assert "target_unit_price" not in res["facts"]
    assert "unit_bom_cost" in res["missing_keys"]


@pytest.mark.asyncio
async def test_b3_table_fact_three_input_paths_produce_identical_schedule(tmp_path) -> None:
    """B3：问数快照导入、物理表列映射导入、CSV/手工表格（逗号分隔产线）三种路径产出完全一致的排程。"""
    model = get_builtin_model("mfg-job-sequencing")
    assert model is not None
    jobs_fact = next(f for f in model.facts if f.key == "jobs_json")
    assert jobs_fact.value_type == "table"
    assert len(jobs_fact.columns) >= 6

    # 1. 问数快照多行结果
    turn_rows = [
        {"job_id": "J-1", "duration_hours": 3.0, "due_hour": 6.0, "weight": 3.0, "family": "A", "eligible_lines": ["LINE-A", "LINE-B"]},
        {"job_id": "J-2", "duration_hours": 4.0, "due_hour": 10.0, "weight": 1.0, "family": "B", "eligible_lines": ["LINE-A", "LINE-B"]},
        {"job_id": "J-3", "duration_hours": 2.5, "due_hour": 7.0, "weight": 2.5, "family": "A", "eligible_lines": ["LINE-A"]},
        {"job_id": "J-4", "duration_hours": 3.5, "due_hour": 9.0, "weight": 1.5, "family": "B", "eligible_lines": ["LINE-B"]},
    ]
    turn = TurnContext(
        turn_id="turn_b3_jobs",
        question="查询本周待排工单表",
        query_count=1,
        queries=[{"alias": "Q1", "columns": list(turn_rows[0].keys()), "sample_rows": turn_rows}],
    )
    ports = replace(get_decision_ports(), fact_source=_FakeTurnFactSource(turn))
    prefilled = await prefill_model_facts_from_turn(model, "turn_b3_jobs", ports=ports, use_llm=False)
    path1_jobs = prefilled["facts"]["jobs_json"]
    assert prefilled["fact_sources"]["jobs_json"] == "turn"
    assert len(path1_jobs) == 4

    # 2. 数据表列映射（不同物理列名）
    db_rows = [
        {"wo_code": "J-1", "std_hrs": "3.0", "deadline_h": "6.0", "prio": "3.0", "prod_type": "A", "lines": "LINE-A,LINE-B"},
        {"wo_code": "J-2", "std_hrs": "4.0", "deadline_h": "10.0", "prio": "1.0", "prod_type": "B", "lines": "LINE-A;LINE-B"},
        {"wo_code": "J-3", "std_hrs": "2.5", "deadline_h": "7.0", "prio": "2.5", "prod_type": "A", "lines": "LINE-A"},
        {"wo_code": "J-4", "std_hrs": "3.5", "deadline_h": "9.0", "prio": "1.5", "prod_type": "B", "lines": "LINE-B"},
    ]
    path2_jobs = map_table_rows_to_fact(
        db_rows,
        jobs_fact,
        column_map={
            "job_id": "wo_code",
            "duration_hours": "std_hrs",
            "due_hour": "deadline_h",
            "weight": "prio",
            "family": "prod_type",
            "eligible_lines": "lines",
        },
    )

    # 3. 兼容旧 JSON 字符串（含逗号分隔产线，模拟 CSV/手工编辑）
    path3_jobs = json.dumps(
        [
            {"job_id": "J-1", "duration_hours": 3.0, "due_hour": 6.0, "weight": 3.0, "family": "A", "eligible_lines": "LINE-A, LINE-B"},
            {"job_id": "J-2", "duration_hours": 4.0, "due_hour": 10.0, "weight": 1.0, "family": "B", "eligible_lines": "LINE-A, LINE-B"},
            {"job_id": "J-3", "duration_hours": 2.5, "due_hour": 7.0, "weight": 2.5, "family": "A", "eligible_lines": "LINE-A"},
            {"job_id": "J-4", "duration_hours": 3.5, "due_hour": 9.0, "weight": 1.5, "family": "B", "eligible_lines": "LINE-B"},
        ],
        ensure_ascii=False,
    )

    eng = DecisionEngine(storage_dir=tmp_path)
    results = []
    for jobs_payload in (path1_jobs, path2_jobs, path3_jobs):
        out = await eng.evaluate(
            {
                "method_id": "mfg-job-sequencing",
                "decision_domain": "manufacturing.job_sequencing",
                "facts": {
                    "jobs_json": jobs_payload,
                    "lines_json": json.dumps(["LINE-A", "LINE-B"]),
                    "changeover_hours": 1.0,
                },
                "assumptions_override": {"seed": 42, "time_limit_seconds": 2.0},
            },
            persist=False,
            seal=False,
        )
        assert out.status == "RECOMMENDED"
        results.append(out.ui_schema["schedule_by_option"]["OPT-1"]["tasks"])

    assert results[0] == results[1] == results[2]


@pytest.mark.asyncio
async def test_b2_and_b3_platform_context_tables_and_custom_binding_roundtrip() -> None:
    """B2 + B3 平台接口验证：/api/decisions/context 返回 tables 字段，自定义模型保存 FactDef.binding 生效。"""
    async with AsyncHarnessClient.embedded(app=app) as sdk:
        ctx = await sdk.decisions.context()
        assert "tables" in ctx and isinstance(ctx["tables"], list)

        # 保存带 metric:// 绑定的自定义模型
        m_payload = {
            "model_id": "wave-b2-bound-model",
            "version": "1.0.0",
            "title": "Wave B2 口径绑定测试模型",
            "status": "draft",
            "compute": "formula",
            "facts": [
                {"key": "rev", "label": "营收", "unit": "元", "binding": "metric://sample_rev", "default": 100000},
            ],
            "options": [
                {"option_id": "OPT-1", "summary": "提升方案", "levers": {"lift": 0.1}},
                {"option_id": "OPT-2", "summary": "维持现状", "is_baseline": True, "levers": {"lift": 0.0}},
            ],
            "formulas": {"net_value": "rev * lift"},
            "ui_metrics": [{"key": "net_value", "label": "净收益", "unit": "元"}],
            "objectives": [{"name": "net_value", "direction": "maximize", "weight": 1.0}],
            "hard_constraints": ["net_value >= 0"],
        }
        created = await sdk.decisions.create_model(m_payload)
        saved_m = created.get("model") or created
        assert saved_m["facts"][0]["binding"] == "metric://sample_rev"
        await sdk.decisions.delete_model("wave-b2-bound-model")


@pytest.mark.asyncio
async def test_b3_platform_list_tables_and_sample_table_with_real_sqlite(tmp_path) -> None:
    """B3 回归保护：DataSource 无 enabled 列时，list_tables 与 sample_table 必须正常返回物理表和行样本。"""
    import sqlite3
    from app.db.base import SessionLocal, init_db
    from app.db.models import DataSource
    from app.decision.adapters import PlatformCatalogPort, PlatformFactSource

    await init_db()
    db_file = tmp_path / "jobs_fixture.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE work_orders (job_id TEXT, duration_hours REAL, due_hours REAL, family TEXT)")
    conn.execute("INSERT INTO work_orders VALUES ('WO-1', 6.0, 12.0, 'A'), ('WO-2', 4.5, 10.0, 'B')")
    conn.commit()
    conn.close()

    ds_name = "wave_b3_sqlite_jobs"
    from sqlalchemy import delete

    async with SessionLocal() as db:
        await db.execute(delete(DataSource).where(DataSource.name == ds_name))
        db.add(
            DataSource(
                name=ds_name,
                kind="sqlite",
                database=str(db_file),
                readonly=True,
                schema_cache={
                    "tables": {
                        "work_orders": {
                            "columns": [
                                {"name": "job_id", "type": "TEXT"},
                                {"name": "duration_hours", "type": "REAL"},
                                {"name": "due_hours", "type": "REAL"},
                                {"name": "family", "type": "TEXT"},
                            ]
                        }
                    }
                },
            )
        )
        await db.commit()

    try:
        tables = await PlatformCatalogPort().list_tables()
        assert any(t["datasource"] == ds_name and t["table"] == "work_orders" for t in tables)

        sample = await PlatformFactSource().sample_table(ds_name, "work_orders", limit=10)
        assert sample is not None
        assert sample.sampled_rows == 2
        assert len(sample.rows) == 2
        assert sample.rows[0]["job_id"] == "WO-1"
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(DataSource).where(DataSource.name == ds_name))
            await db.commit()

