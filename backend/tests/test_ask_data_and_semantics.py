"""双轨问数自适应路由、多轮语义锚点继承、反馈蒸馏飞轮、时间智能对比与 OSI/MetricFlow 语义互操作回归测试。

覆盖：
1. `classify_question_depth` 自适应意图路由（`auto` / `auto_route=True` 自动升级复杂归因、拆解、相关性、预测、跨源对账、假设推演至 `deep`，显式 `fast` 严格兼容）；
2. `extract_conversation_context` 多轮上下文及 `meta["grounding"]` 语义锚点（指标卡片、标准业务实体、物理底表）提取；
3. 问数点赞/点踩反馈（`POST /api/chat-turns/{id}/feedback`）、坏案例队列（`GET /api/chat-turns/feedback-queue`）与自进化蒸馏（`POST /api/chat-turns/{id}/distill` 一键入库 `EvalSuite`）；
4. 独立语义指标库 `week` / `quarter` / `year` 多方言时间分桶与 `compare_mode`（`prev_period` 环比、`yoy` 同比、`pct_of_total` 占比）端到端 SQL 编译及实库执行；
5. `POST /api/semantic-metrics/{id}/promote-caliber` 口径卡晋升，以及 OSI（Open Semantic Interchange）与 dbt MetricFlow（JSON / YAML）双向无损导入导出；
6. 评测体系 `format_eval_history` 多轮前序上下文格式化与 `depth="fast"` 快速直查变体支持。
"""
from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.chat.router import classify_question_depth, extract_conversation_context
from app.core import artifact_store
from app.data.catalog import QUERY_SNAPSHOT_KIND
from app.data.semantic_metrics import compile_metric_sql, create_metric, preview_metric
from app.db.base import SessionLocal
from app.db.models import Artifact, Conversation, ConversationTurn, DataSource, Run
from app.db.models_eval import EvalCase, EvalSuite
from app.eval.answer import Driver as EvalDriver, TurnContext, format_eval_history
from app.main import app


def test_adaptive_intent_router_upgrades_complex_queries_and_preserves_legacy_fast():
    # 1. 存量显式传 depth="fast" 且未开启 auto_route 时，严格保持 fast 不变
    d0, r0 = classify_question_depth("为什么 10 月华东区净营收大幅下滑？", requested_depth="fast", auto_route=False)
    assert (d0, r0) == ("fast", None)

    # 2. depth="auto" 下，简单直查走 fast，复杂归因/拆解/相关性/预测/对账/推演自动升级 deep 并给出中文原因
    d_simple, r_simple = classify_question_depth("查询昨日各渠道订单总数", requested_depth="auto")
    assert (d_simple, r_simple) == ("fast", None)

    complex_samples = [
        "为什么上周客单价突然下跌？",
        "拆解 Q3 毛利率变化的各品类驱动贡献度",
        "分析广告投放费用与新客转化率的相关性和显著性",
        "预测未来 14 天门店客流走势",
        "核对订单库与财务账单两套账的跨库口径差异",
        "如果退货率下降 2 个百分点，净利会增加多少？",
    ]
    for q in complex_samples:
        depth, reason = classify_question_depth(q, requested_depth="auto")
        assert depth == "deep", f"问题应升级为 deep：{q}"
        assert reason and "深度分析" in reason

    # 3. depth="fast" 配合 auto_route=True 同样触发复杂意图升级
    d_auto, r_auto = classify_question_depth("帮我做一下华南区营收异动根因分析", requested_depth="fast", auto_route=True)
    assert d_auto == "deep"
    assert r_auto is not None


async def test_extract_conversation_context_inherits_recent_turns_and_grounding_anchors():
    conv_id = f"conv-{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as session:
        session.add(Conversation(id=conv_id, title="多轮语义继承测试"))
        session.add_all(
            [
                ConversationTurn(
                    id=f"t1-{conv_id}",
                    conversation_id=conv_id,
                    seq=1,
                    question="查询 2026-10 华东区净销售额",
                    answer="2026-10 华东区净销售额为 [[v:128500.00]] 元。",
                    status="completed",
                    meta={
                        "grounding": {
                            "metrics": [{"key": "net_gmv", "name": "净销售额"}],
                            "entities": [
                                {
                                    "key": "region",
                                    "label": "销售大区",
                                    "matched_member": {"canonical_label": "华东大区"},
                                }
                            ],
                            "tables": [{"source_name": "erp_sales", "table_name": "dwd_orders"}],
                        }
                    },
                ),
                ConversationTurn(
                    id=f"t2-{conv_id}",
                    conversation_id=conv_id,
                    seq=2,
                    question="其中线上渠道占比多少？",
                    answer="线上渠道占比 64.2%。",
                    status="completed",
                    meta={},
                ),
                ConversationTurn(
                    id=f"t3-{conv_id}",
                    conversation_id=conv_id,
                    seq=3,
                    question="那按品类拆一下",
                    answer="",
                    status="running",
                    meta={},
                ),
            ]
        )
        await session.commit()

        ctx_text = await extract_conversation_context(session, conv_id, before_seq=3, limit=3)

    assert "问：查询 2026-10 华东区净销售额" in ctx_text
    assert "128500.00" in ctx_text and "[[v:" not in ctx_text
    assert "指标：净销售额（net_gmv）" in ctx_text
    assert "实体：华东大区" in ctx_text
    assert "底表：erp_sales.dwd_orders" in ctx_text
    assert "问：其中线上渠道占比多少？" in ctx_text
    assert "那按品类拆一下" not in ctx_text


@pytest.mark.parametrize("prefix", ["/api/chat-turns", "/api/chat/turns"])
async def test_turn_feedback_flywheel_distill_patches_and_promote_to_eval_suite(prefix):
    conv_id = f"conv-fb-{uuid.uuid4().hex[:8]}"
    turn_id = f"turn-fb-{uuid.uuid4().hex[:8]}"
    run_id = f"run-fb-{uuid.uuid4().hex[:8]}"
    suite_id = f"suite-fb-{uuid.uuid4().hex[:8]}"

    ds_id = f"ds-{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as session:
        session.add(Run(id=run_id, status="completed"))
        await session.commit()

    await artifact_store.put_json(
        {
            "source": "retail_dw",
            "sql": "SELECT SUM(pay_amount) AS gmv FROM fact_orders WHERE pay_dt >= '2026-10-01' AND status = 'PAID'",
            "columns": ["gmv"],
            "rows": [[98000.5]],
            "row_count": 1,
        },
        kind=QUERY_SNAPSHOT_KIND,
        run_id=run_id,
        node_id="q1",
        meta={"source_id": ds_id},
    )

    async with SessionLocal() as session:
        ds = DataSource(
            id=ds_id,
            name=f"retail_dw_{uuid.uuid4().hex[:6]}",
            kind="sqlite",
            database=":memory:",
            enabled=True,
        )
        session.add(ds)
        session.add(Conversation(id=conv_id, title="反馈飞轮测试"))
        session.add(
            ConversationTurn(
                id=turn_id,
                conversation_id=conv_id,
                seq=1,
                run_id=run_id,
                question="统计 10 月已支付净营收",
                answer="10 月净营收为 98000.5 元。",
                status="completed",
                meta={},
            )
        )
        session.add(
            EvalSuite(
                id=suite_id,
                name="线上反馈回归集",
                description="由点踩反馈自动沉淀",
            )
        )
        await session.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. 提交点踩反馈
        fb_resp = await client.post(
            f"{prefix}/{turn_id}/feedback",
            json={
                "rating": "down",
                "reason": "missing_filter",
                "note": "遗漏了退款剔除条件 is_refund = 0，且「直营门店」对应 DIRECT_STORE",
            },
        )
        assert fb_resp.status_code == 200, fb_resp.text
        fb_data = fb_resp.json()["feedback"]
        assert fb_data["rating"] == "down"
        assert fb_data["reason"] == "missing_filter"
        assert fb_data["distilled"] is False

        # 2. 坏案例队列能查出该条待处理反馈
        q_resp = await client.get(f"{prefix}/feedback-queue?unhandled_only=true")
        assert q_resp.status_code == 200, q_resp.text
        q_items = q_resp.json()["items"]
        assert any(item["turn_id"] == turn_id for item in q_items)

        # 3. 触发自进化蒸馏并一键写入目标 EvalSuite
        distill_resp = await client.post(
            f"{prefix}/{turn_id}/distill",
            json={"save_to_suite_id": suite_id},
        )
        assert distill_resp.status_code == 200, distill_resp.text
        distilled = distill_resp.json()
        assert distilled["metric_patch"]["table_name"] == "fact_orders"
        assert "SUM(pay_amount)" in distilled["metric_patch"]["sql_expression"]
        assert "is_refund = 0" in distilled["metric_patch"]["filter_sql"]
        assert distilled["entity_patch"] is not None
        assert distilled["saved_eval_case"] is not None
        saved_case_id = distilled["saved_eval_case"]["id"]

        # 4. 蒸馏后 unhandled_only 队列中不再重复出现
        q_after = await client.get(f"{prefix}/feedback-queue?unhandled_only=true")
        assert not any(item["turn_id"] == turn_id for item in q_after.json()["items"])

    async with SessionLocal() as session:
        case_row = await session.get(EvalCase, saved_case_id)
        assert case_row is not None
        assert case_row.suite_id == suite_id
        assert case_row.question == "统计 10 月已支付净营收"


async def test_semantic_time_intelligence_and_osi_metricflow_interchange(tmp_path: Path):
    db_file = tmp_path / "metrics_time_intel.sqlite"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            CREATE TABLE dwd_daily_sales (
                order_date TEXT NOT NULL,
                channel TEXT NOT NULL,
                status TEXT NOT NULL,
                revenue REAL NOT NULL
            )
            """
        )
        rows = [
            # 2025 Q1..Q4 (for YoY window LAG=4)
            ("2025-01-15", "app", "PAID", 100.0),
            ("2025-02-10", "web", "PAID", 100.0),
            ("2025-04-12", "app", "PAID", 250.0),
            ("2025-07-10", "app", "PAID", 300.0),
            ("2025-10-10", "web", "PAID", 350.0),
            # 2026 Q1 & Q2 (current year)
            ("2026-01-05", "app", "PAID", 150.0),
            ("2026-01-12", "web", "PAID", 150.0),
            ("2026-04-06", "app", "PAID", 450.0),
            ("2026-04-13", "web", "REFUND", 999.0),
        ]
        conn.executemany("INSERT INTO dwd_daily_sales VALUES (?, ?, ?, ?)", rows)
        conn.commit()

    ds_id = f"ds-ti-{uuid.uuid4().hex[:8]}"
    ds_name = f"sales_ti_{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as session:
        ds = DataSource(
            id=ds_id,
            name=ds_name,
            kind="sqlite",
            database=str(db_file),
            schema_cache={
                "tables": {
                    "dwd_daily_sales": {
                        "columns": [
                            {"name": "order_date", "type": "TEXT"},
                            {"name": "channel", "type": "TEXT"},
                            {"name": "status", "type": "TEXT"},
                            {"name": "revenue", "type": "REAL"},
                        ]
                    }
                }
            },
            enabled=True,
        )
        session.add(ds)
        await session.flush()

        metric, _ = await create_metric(
            session,
            {
                "key": f"paid_rev_{uuid.uuid4().hex[:6]}",
                "name": "已支付营收",
                "aliases": ["净营收", "实付GMV"],
                "unit": "元",
                "source_id": ds.id,
                "table_name": "dwd_daily_sales",
                "sql_expression": "SUM(revenue)",
                "date_column": "order_date",
                "filter_sql": "status = 'PAID'",
                "dimensions": [{"key": "channel", "label": "渠道", "column": "channel"}],
                "default_time_grain": "quarter",
            },
            actor="tester",
        )
        await session.commit()
        metric_id = metric.id
        metric_key = metric.key

        # 1. 验证多方言 week / quarter / year 时间分桶 SQL 生成
        for dialect_kind in ("sqlite", "postgresql", "mysql", "starrocks", "oracle"):
            fake_ds = DataSource(id="tmp", name="tmp", kind=dialect_kind, database="test")
            for grain in ("week", "quarter", "year"):
                sql_dialect, _ = compile_metric_sql(
                    metric,
                    source=fake_ds,
                    group_by_date=True,
                    time_grain=grain,
                )
                assert "SELECT" in sql_dialect

        # 2. 实库执行 quarter + prev_period（环比）
        prev_res = await preview_metric(
            session,
            metric_id=metric_id,
            date_from="2026-01-01",
            date_to="2026-06-30",
            group_by_date=True,
            time_grain="quarter",
            compare_mode="prev_period",
        )
        # 2026-Q1 = 300.0; 2026-Q2 = 450.0 -> prev_value = 300.0, change_pct = +50.0 (%)
        assert len(prev_res["rows"]) == 2
        q1_row, q2_row = prev_res["rows"][0], prev_res["rows"][1]
        assert q1_row[0] == "2026-Q1" and float(q1_row[1]) == pytest.approx(300.0)
        assert q2_row[0] == "2026-Q2" and float(q2_row[1]) == pytest.approx(450.0)
        assert float(q2_row[2]) == pytest.approx(300.0)
        assert float(q2_row[3]) == pytest.approx(50.0)

        # 3. 实库执行 quarter + yoy（同比：2025-Q1=200 -> 2026-Q1=300 (+50%)；2025-Q2=250 -> 2026-Q2=450 (+80%)）
        yoy_res = await preview_metric(
            session,
            metric_id=metric_id,
            date_from="2025-01-01",
            date_to="2026-06-30",
            group_by_date=True,
            time_grain="quarter",
            compare_mode="yoy",
        )
        by_period = {r[0]: r for r in yoy_res["rows"]}
        assert float(by_period["2026-Q1"][2]) == pytest.approx(200.0)
        assert float(by_period["2026-Q1"][3]) == pytest.approx(50.0)
        assert float(by_period["2026-Q2"][2]) == pytest.approx(250.0)
        assert float(by_period["2026-Q2"][3]) == pytest.approx(80.0)

        # 4. 实库执行 pct_of_total（渠道占比：2026 年 app=600, web=150，总计 750 -> 0.8 / 0.2）
        pct_res = await preview_metric(
            session,
            metric_id=metric_id,
            date_from="2026-01-01",
            date_to="2026-12-31",
            group_by=["channel"],
            compare_mode="pct_of_total",
        )
        by_ch = {r[0]: r for r in pct_res["rows"]}
        assert float(by_ch["app"][1]) == pytest.approx(600.0)
        assert float(by_ch["web"][1]) == pytest.approx(150.0)
        # pct_of_total 可能以比例 (0.8) 或百分比返回，检查 app 占比是 web 的 4 倍
        assert float(by_ch["app"][-1]) == pytest.approx(float(by_ch["web"][-1]) * 4.0)

    # 5. HTTP 端到端测试：promote-caliber + OSI 导出/导入 + dbt MetricFlow YAML 导入导出
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        prom_resp = await client.post(f"/api/semantic-metrics/{metric_id}/promote-caliber")
        assert prom_resp.status_code == 200, prom_resp.text
        prom_body = prom_resp.json()
        assert prom_body["metrics_node"]["type"] == "metrics"
        assert len(prom_body["caliber_draft"]["graph_draft"]["nodes"]) == 4

        osi_resp = await client.get(f"/api/semantic-metrics/export-osi?format=osi&metric_ids={metric_id}")
        assert osi_resp.status_code == 200, osi_resp.text
        osi_doc = osi_resp.json()["document"]
        assert any(m["key"] == metric_key for m in osi_doc.get("metrics", []))

        mf_yaml_resp = await client.get(f"/api/semantic-metrics/export-osi?format=metricflow_yaml&metric_ids={metric_id}")
        assert mf_yaml_resp.status_code == 200, mf_yaml_resp.text
        yaml_text = mf_yaml_resp.json()["yaml"]
        assert "semantic_models:" in yaml_text and "metrics:" in yaml_text

        # 导入外部 dbt MetricFlow YAML 生成新语义指标
        dbt_yaml = f"""
semantic_models:
  - name: sm_orders
    model: ref('dwd_daily_sales')
    defaults:
      agg_time_dimension: order_date
    dimensions:
      - name: order_date
        type: time
        type_params:
          time_granularity: day
      - name: channel
        type: categorical
    measures:
      - name: paid_order_cnt
        agg: count
        expr: "1"
---
metrics:
  - name: mf_order_count_{uuid.uuid4().hex[:4]}
    label: 支付订单笔数
    type: simple
    type_params:
      measure: paid_order_cnt
    filter: |
      {{{{ Dimension('order__status') }}}} = 'PAID'
"""
        imp_resp = await client.post(
            "/api/semantic-metrics/import-osi",
            json={
                "source_id": ds_id,
                "format": "metricflow_yaml",
                "content": dbt_yaml,
                "overwrite": True,
            },
        )
        assert imp_resp.status_code == 200, imp_resp.text
        imp_data = imp_resp.json()
        assert len(imp_data["created"]) == 1
        imported_metric = imp_data["created"][0]
        assert imported_metric["table_name"] == "dwd_daily_sales"
        assert "status = 'PAID'" in imported_metric["filter_sql"]


async def test_eval_multi_turn_history_formatting_and_fast_driver_dispatch(monkeypatch: pytest.MonkeyPatch):
    history_text = format_eval_history(
        [
            {"role": "user", "content": "查一下 2026-Q1 华东大区的净营收"},
            {"role": "assistant", "content": "2026-Q1 华东大区净营收为 320 万元。"},
            {"question": "拆成各月份呢？", "answer": "1 月 100 万、2 月 95 万、3 月 125 万。"},
        ]
    )
    assert "问：查一下 2026-Q1 华东大区的净营收\n答：2026-Q1 华东大区净营收为 320 万元。" in history_text
    assert "问：拆成各月份呢？\n答：1 月 100 万、2 月 95 万、3 月 125 万。" in history_text

    captured: dict[str, object] = {}

    class FakeDirectDriver:
        def __init__(self, exec_shim, *, question: str, datasource_ids: list[str], **kwargs):
            captured["history_text"] = getattr(exec_shim, "history_text", "")
            captured["question"] = question
            captured["datasource_ids"] = datasource_ids
            self.graph = None
            self.last_run = None
            self.launch_refused = None
            self.turn = None

        async def drive(self, **_kwargs):
            from app.chat.drive import Turn

            res = Turn(run_id="run-fast-eval")
            res.path = "ran"
            return res

    monkeypatch.setattr("app.chat.direct.DirectChatDriver", FakeDirectDriver)

    ctx = TurnContext(
        suite_id="s1",
        suite_name="快速直查评测集",
        eval_run_id="er1",
        case_id="c1",
        case_seq=1,
        actor="tester",
        depth="fast",
        history=[{"role": "user", "content": "查 3 月华东营收"}, {"role": "assistant", "content": "125 万"}],
    )
    drv = EvalDriver("占 Q1 总额的比重是多少？", datasource_ids=["ds-1"], ctx=ctx)
    turn_res = await drv.drive()

    assert turn_res.path == "ran"
    assert turn_res.run_id == "run-fast-eval"
    assert "查 3 月华东营收" in str(captured.get("history_text") or "")
