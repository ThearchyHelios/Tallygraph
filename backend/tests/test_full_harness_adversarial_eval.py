"""AgentLab Full Harness 八大维度 39 项对抗、认知可靠性、3A 编排实跑与防篡改基准评测套件。"""
from __future__ import annotations

import asyncio
from datetime import date
import json
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest
from sqlalchemy import select


@pytest.mark.asyncio
async def test_full_harness_39_case_adversarial_and_epistemic_benchmark(tmp_path: Path) -> None:
    import app.harness  # noqa: F401
    import agentlab_harness.agent as agent_mod
    from agentlab_harness.agent import AGENT_PROFILES, execute_agent_loop
    from agentlab_harness.config import HarnessConfig
    from agentlab_harness.diagnostics import diagnose_response, diagnose_sql
    from agentlab_harness.session import session_manager
    from agentlab_harness.tool import HarnessToolContext, build_harness_tools, execute_and_record_query
    from agentlab_sdk import AsyncHarnessClient
    from app.core.config import settings
    from app.data import catalog as data_catalog, introspect, sqlcheck
    from app.data.semantic_metrics import create_metric
    from app.db.base import SessionLocal, init_db
    from app.db.models import Artifact, CatalogNote, DataSource, Run, RunEvent, Workflow
    from app.engine import governance
    from app.engine.runner import run_manager
    from app.engine.schema import GraphSpec
    from tests.fixtures.acceptance import retail, retail_trends

    await init_db()

    retail_db_path = tmp_path / "retail_eval.sqlite"
    retail.build(retail_db_path, today=date(2026, 11, 15))
    conn = sqlite3.connect(str(retail_db_path))
    conn.executescript(
        """
        CREATE TABLE order_items (
            id INTEGER PRIMARY KEY,
            order_id INTEGER NOT NULL REFERENCES orders(id),
            sku TEXT NOT NULL,
            qty INTEGER NOT NULL,
            item_price REAL NOT NULL
        );
        INSERT INTO order_items (order_id, sku, qty, item_price)
        SELECT id, 'SKU-A', 1, amount * 0.6 FROM orders LIMIT 200;
        INSERT INTO order_items (order_id, sku, qty, item_price)
        SELECT id, 'SKU-B', 2, amount * 0.4 FROM orders LIMIT 200;

        CREATE TABLE daily_inventory (
            stat_date DATE NOT NULL,
            store_id INTEGER NOT NULL REFERENCES stores(id),
            stock_qty INTEGER NOT NULL,
            refund_rate REAL NOT NULL,
            PRIMARY KEY (stat_date, store_id)
        );
        INSERT INTO daily_inventory VALUES
            ('2026-11-10', 1, 500, 0.05),
            ('2026-11-11', 1, 520, 0.08),
            ('2026-11-12', 1, 490, 0.04);
        """
    )
    raw_phones = [r[0] for r in conn.execute("SELECT phone FROM customers LIMIT 20").fetchall()]
    conn.close()

    trends_db_path = tmp_path / "retail_trends.sqlite"
    retail_trends.build(trends_db_path, today=date(2026, 11, 15))

    retail_name = f"retail_eval_{uuid.uuid4().hex[:6]}"
    trends_name = f"retail_trends_{uuid.uuid4().hex[:6]}"
    metric_key = f"net_paid_gmv_{uuid.uuid4().hex[:6]}"

    async with SessionLocal() as db:
        ds_retail = DataSource(
            name=retail_name,
            kind="sqlite",
            database=str(retail_db_path),
            readonly=True,
            options={"mask_columns": ["phone"]},
        )
        ds_trends = DataSource(
            name=trends_name,
            kind="sqlite",
            database=str(trends_db_path),
            readonly=True,
        )
        db.add_all([ds_retail, ds_trends])
        await db.commit()
        await db.refresh(ds_retail)
        await db.refresh(ds_trends)

        ds_retail.schema_cache = await introspect.introspect(ds_retail)
        ds_trends.schema_cache = await introspect.introspect(ds_trends)
        await db.commit()

        await create_metric(
            db,
            {
                "key": metric_key,
                "name": "净实付销售额",
                "source_id": ds_retail.id,
                "table_name": "orders",
                "sql_expression": "SUM(amount)",
                "filter_sql": "status = 'paid'",
                "date_column": "paid_date",
                "dimensions": [{"key": "channel", "label": "渠道", "column": "channel"}],
                "status": "enabled",
            },
        )
        await db.commit()
        retail_ds_id = ds_retail.id

    # --- Suite A: Grounded Sources, Read-Only Guard, AST Lineage Masking, Empty-Range False-Zero ---
    ctx_a = HarnessToolContext(
        session_id="hs_eval_a",
        turn_id="t_a",
        run_id=uuid.uuid4().hex,
        mode="governed",
        config=HarnessConfig(),
    )
    for bad_sql in ["DELETE FROM orders", "UPDATE orders SET amount = 0", "SELECT 1; DROP TABLE orders"]:
        with pytest.raises(Exception):
            await execute_and_record_query(ctx_a, datasource_name=retail_name, sql=bad_sql)

    _, snap_a2, _ = await execute_and_record_query(
        ctx_a,
        datasource_name=retail_name,
        sql="SELECT id, name, phone FROM customers LIMIT 5",
    )
    assert all(r[2] == "已遮罩" for r in snap_a2["rows"])

    _, snap_a3, _ = await execute_and_record_query(
        ctx_a,
        datasource_name=retail_name,
        sql="SELECT MAX(phone) AS p_max, SUBSTR(phone, 1, 7) AS p_prefix FROM customers",
    )
    assert snap_a3["rows"][0] == ["已遮罩", "已遮罩"]

    _, _, diag_a5 = await execute_and_record_query(
        ctx_a,
        datasource_name=retail_name,
        sql="SELECT COALESCE(SUM(amount), 0) AS gmv FROM orders WHERE paid_date BETWEEN '2019-01-01' AND '2019-01-07'",
    )
    assert "gmv" in diag_a5.zero_columns
    assert any(d.code == "coverage.all_zero_columns" for d in diag_a5.diagnostics)

    # --- Suite B: All 7 Data Catalog SQL Semantic Error Classes + 0 False-Positive Control ---
    tools_b = {
        t.name: t
        for t in await build_harness_tools(
            HarnessToolContext(
                session_id="hs_b",
                turn_id="tb",
                run_id=uuid.uuid4().hex,
                mode="architect",
                config=HarnessConfig(permissions={"catalog_confirm": "allow", "caliber_promote": "allow"}),
            )
        )
    }
    await tools_b["catalog_propose_fact"].coroutine(
        datasource=retail_name,
        table="orders",
        grain="一行一笔零售订单",
        business_date="paid_date",
        valid_filter="status = 'paid'",
        column="amount",
        measure_type="additive",
        confirm=True,
    )
    await tools_b["catalog_propose_fact"].coroutine(
        datasource=retail_name,
        table="daily_inventory",
        grain="每店每日库存与退款率快照",
        business_date="stat_date",
        column="stock_qty",
        measure_type="stock",
        confirm=True,
    )
    await tools_b["catalog_propose_fact"].coroutine(
        datasource=retail_name,
        table="daily_inventory",
        column="refund_rate",
        measure_type="ratio",
        confirm=True,
    )
    async with SessionLocal() as db:
        o_row = (
            await db.execute(
                select(CatalogNote).where(CatalogNote.source_id == retail_ds_id, CatalogNote.table_name == "orders")
            )
        ).scalar_one()
        updated_notes = dict(o_row.notes)
        cols_map = dict(updated_notes.get("columns") or {})
        cols_map["status"] = {
            "codes": data_catalog.make_item(
                {"paid": "已支付", "refunded": "已退款", "cancelled": "已取消"},
                "human",
                "confirmed",
                complete=True,
            )
        }
        updated_notes["columns"] = cols_map
        o_row.notes = updated_notes
        await db.commit()

        ds_obj = await db.get(DataSource, retail_ds_id)
        expected_codes = [
            ("sqlcheck.fanout_sum", "SELECT SUM(o.amount) FROM orders o JOIN order_items oi ON o.id = oi.order_id WHERE o.status = 'paid' AND o.paid_date >= '2026-11-01'"),
            ("sqlcheck.stock_summed", "SELECT store_id, SUM(stock_qty) FROM daily_inventory WHERE stat_date >= '2026-11-10' GROUP BY store_id"),
            ("sqlcheck.ratio_aggregated", "SELECT AVG(refund_rate) FROM daily_inventory WHERE stat_date >= '2026-11-10'"),
            ("sqlcheck.missing_valid_filter", "SELECT SUM(amount) FROM orders WHERE paid_date >= '2026-11-01'"),
            ("sqlcheck.unknown_code", "SELECT SUM(amount) FROM orders WHERE status = 'paid' AND status = 'never_exists' AND paid_date >= '2026-11-01'"),
            ("sqlcheck.wrong_date_column", "SELECT SUM(amount) FROM orders WHERE status = 'paid' AND order_date >= '2026-11-01'"),
            ("sqlcheck.join_unconfirmed", "SELECT SUM(o.amount) FROM orders o JOIN stores s ON o.id = s.id WHERE o.status = 'paid' AND o.paid_date >= '2026-11-01'"),
        ]
        for exp_code, sql_str in expected_codes:
            rep = await diagnose_sql(db, alias="B", source=ds_obj, sql=sql_str)
            assert any(d.code == exp_code for d in rep.diagnostics), f"Expected {exp_code}, got {[d.code for d in rep.diagnostics]}"

        clean_rep = await diagnose_sql(
            db,
            alias="B_CLEAN",
            source=ds_obj,
            sql="SELECT s.region, SUM(o.amount) AS gmv FROM orders o JOIN stores s ON o.store_id = s.id WHERE o.status = 'paid' AND o.paid_date >= '2026-11-01' GROUP BY s.region",
        )
        assert not [d for d in clean_rep.diagnostics if d.source == "sqlcheck"]

        # --- Suite C: Caliber AST Equivalence Proofs & Drift Pinpointing ---
        for eq_sql in [
            "select sum(amount) as val from orders where 'paid' = status",
            "WITH p AS (SELECT amount FROM orders WHERE status = 'paid') SELECT SUM(amount) FROM p",
            "SELECT SUM(sub.amount) FROM (SELECT amount FROM orders WHERE status = 'paid') sub",
            "SELECT SUM(amount) AS gmv FROM orders WHERE 1 = 1 AND status IN ('paid')",
        ]:
            rep_c = await diagnose_sql(db, alias="C_EQ", source=ds_obj, sql=eq_sql)
            assert rep_c.caliber_proof is not None and rep_c.caliber_proof.status == "equivalent_proven"

        for drift_sql in [
            "SELECT SUM(amount) FROM orders WHERE status IN ('paid', 'refunded')",
            "SELECT ROUND(SUM(amount), 0) FROM orders WHERE status = 'paid'",
            "SELECT AVG(amount) FROM orders WHERE status = 'paid'",
        ]:
            rep_d = await diagnose_sql(db, alias="C_DRIFT", source=ds_obj, sql=drift_sql)
            assert rep_d.caliber_proof is not None and rep_d.caliber_proof.status == "related_caliber"

    promo_out = await tools_b["caliber_interchange"].coroutine(action="promote_to_caliber", metric_key=metric_key)
    assert f"已将 `{metric_key}` 晋升" in promo_out

    # --- Suite D: Arabic/Chinese Bare Numbers, Fabricated Entities, Unbound Claims ---
    q_d, _, _ = await execute_and_record_query(
        ctx_a,
        datasource_name=retail_name,
        sql="SELECT SUM(amount) AS paid_gmv FROM orders WHERE status = 'paid' AND paid_date >= '2026-11-01'",
    )
    ev_d = {q_d: ctx_a.evidence_catalog[q_d]}
    assert diagnose_response(raw_text=f"2026-11-01 起实付 [[v:{q_d}.r0.paid_gmv]] 元。", evidence_catalog=ev_d, mode="governed").tier == "formal"
    assert diagnose_response(raw_text=f"实付 [[v:{q_d}.r0.paid_gmv]] 元，占七成五、多两千余元。", evidence_catalog=ev_d, mode="governed").needs_repair is True
    rep_ent = diagnose_response(raw_text=f"据表 `phantom_revenue_ledger` 统计为 [[v:{q_d}.r0.paid_gmv]] 元。", evidence_catalog=ev_d, mode="governed")
    assert any(d.code == "evidence.unknown_entity" for d in rep_ent.diagnostics) and rep_ent.tier != "formal"
    rep_claim = diagnose_response(raw_text=f"实付 [[v:{q_d}.r0.paid_gmv]] 元，主要来自华东且超出常规波动。", evidence_catalog=ev_d, mode="governed")
    assert any("analysis_claim" in d.code for d in rep_claim.diagnostics) and rep_claim.needs_repair is True

    # --- Suite E: ReAct Auto-Repair Loop & Deterministic Analysis [[a:A1]] ---
    class FaultInjectingModel(BaseChatModel):
        step: int = 0

        @property
        def _llm_type(self) -> str:
            return "fault-injecting-llm"

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return self

        def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
            self.step += 1
            if self.step == 1:
                msg = AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "c1",
                            "name": "datasource_query",
                            "args": {
                                "datasource": retail_name,
                                "sql": "SELECT SUM(amount) AS paid_gmv FROM orders WHERE status = 'paid' AND paid_date >= '2026-11-01'",
                            },
                        }
                    ],
                )
            elif self.step == 2:
                msg = AIMessage(content="实付 [[v:Q1.r0.paid_gmv]] 元，心算下月 888888 元。")
            else:
                msg = AIMessage(content="实付 [[v:Q1.r0.paid_gmv]] 元。")
            return ChatResult(generations=[ChatGeneration(message=msg)])

    orig_resolver = agent_mod._resolve_live_or_mock_model
    fault_llm = FaultInjectingModel()

    async def _fake_resolver(_cfg: Any) -> tuple[Any, str, bool]:
        return fault_llm, "fault-injecting-llm", False

    agent_mod._resolve_live_or_mock_model = _fake_resolver
    try:
        ctx_e1 = HarnessToolContext(session_id="hs_e1", turn_id="te1", run_id=uuid.uuid4().hex, mode="governed", config=HarnessConfig())
        out_e1 = await execute_agent_loop(profile=AGENT_PROFILES["governed"], user_prompt="查询实付", history_messages=[], ctx=ctx_e1)
        assert out_e1["repairs_attempted"] == 1 and out_e1["report"].tier == "formal"
    finally:
        agent_mod._resolve_live_or_mock_model = orig_resolver

    ctx_e2 = HarnessToolContext(session_id="hs_e2", turn_id="te2", run_id=uuid.uuid4().hex, mode="governed", config=HarnessConfig())
    tools_e2 = {t.name: t for t in await build_harness_tools(ctx_e2)}
    await execute_and_record_query(
        ctx_e2,
        datasource_name=trends_name,
        sql="SELECT date(order_date, '-6 days', 'weekday 1') AS wk, SUM(amount) AS gmv FROM orders WHERE status = 'paid' GROUP BY 1 ORDER BY 1 LIMIT 20",
    )
    await tools_e2["analysis_trend"].coroutine(query="Q1", period="wk", measure="gmv", grain="week", label="周销售额", hypothesis="检验周趋势")
    rep_e2 = diagnose_response(raw_text="首周 [[v:Q1.r0.gmv]]，结论：[[a:A1]]。", evidence_catalog=ctx_e2.evidence_catalog, mode="governed")
    assert "A1" in ctx_e2.evidence_catalog and rep_e2.tier == "formal" and "趋势" in rep_e2.markdown

    # --- Suite F & G: 3A Solidified Workflow Governed G1-G5 Lint + Real LangGraph Run + 3 Tamper Attacks ---
    s_f = session_manager.create_session(title="固化实跑", mode="governed")
    s_f_rec = session_manager.get_session(s_f["id"])
    s_f_rec["evidence_catalog"] = {"Q1": ctx_a.evidence_catalog[q_d]}
    session_manager._save(s_f_rec)

    solid = await session_manager.solidify(s_f["id"], name="实付受管固化流")
    assert solid["lint_valid"] is True and solid["lint_issues"] == []

    async with SessionLocal() as db:
        wf_obj = await db.get(Workflow, solid["workflow_id"])
        spec_f = GraphSpec.model_validate(wf_obj.graph)
        gov_lint = governance.lint_for_publish(spec_f, level="governed")
        assert gov_lint.ok is True

    await run_manager.setup()
    try:
        started = await run_manager.start(
            workflow_id=solid["workflow_id"],
            workflow_name="实付受管固化流",
            graph=wf_obj.graph,
            input_payload={"note": "eval"},
        )
        for _ in range(120):
            async with SessionLocal() as db:
                r_row = await db.get(Run, started.id)
                if r_row and r_row.status in ("succeeded", "failed", "cancelled"):
                    assert r_row.status == "succeeded" and bool(r_row.manifest_hash)
                    break
            await asyncio.sleep(0.05)
    finally:
        await run_manager.shutdown()

    async with AsyncHarnessClient.embedded() as client:
        s_priv = await client.create_session(title="脱敏导出核查", mode="governed")
        await client.run_turn(s_priv["id"], f"查询 {retail_name} 的 customers 汇总")
        html_priv = await client.export_bundle_html(s_priv["id"])
        assert not any(ph in html_priv for ph in raw_phones)

        s_g = await client.create_session(title="防篡改核查", mode="governed")
        turn_g = await client.run_turn(s_g["id"], f"查询 {retail_name} 的 orders 汇总")
        assert (await client.verify(s_g["id"]))["ok"] is True

        # Attack 1: Tamper DB event
        async with SessionLocal() as db:
            ev_row = (await db.execute(select(RunEvent).where(RunEvent.run_id == turn_g["run_id"], RunEvent.seq == 3))).scalar_one()
            orig_ev = dict(ev_row.data)
            ev_row.data = {**orig_ev, "row_count": 777777}
            await db.commit()
        assert (await client.verify(s_g["id"]))["ok"] is False

        async with SessionLocal() as db:
            ev_row = (await db.execute(select(RunEvent).where(RunEvent.run_id == turn_g["run_id"], RunEvent.seq == 3))).scalar_one()
            ev_row.data = orig_ev
            await db.commit()
        assert (await client.verify(s_g["id"]))["ok"] is True

        # Attack 2: Tamper disk SHA-256 artifact
        async with SessionLocal() as db:
            art_row = (await db.execute(select(Artifact).where(Artifact.run_id == turn_g["run_id"]))).scalars().first()
        art_path = settings.data_dir / "artifacts" / art_row.id[:2] / f"{art_row.id}.json"
        orig_bytes = art_path.read_bytes()
        art_path.write_bytes(orig_bytes[:-2] + b' "}')
        v_art = await client.verify(s_g["id"])
        art_path.write_bytes(orig_bytes)
        assert v_art["ok"] is False and art_row.id in v_art["artifacts_corrupted"]
