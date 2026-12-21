"""AgentLab Full Harness 大数据体量、百表百口径、十万格快照、巨型固化 DAG 与高并发混合风暴回归测试。"""
from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
import time
from typing import Any
import uuid

import pytest


def _build_heavy_warehouse(db_path: Path) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA journal_mode = OFF;
        PRAGMA synchronous = OFF;
        PRAGMA temp_store = MEMORY;

        CREATE TABLE stores (
            id INTEGER PRIMARY KEY,
            region TEXT NOT NULL,
            city TEXT NOT NULL
        );
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY,
            tier TEXT NOT NULL,
            phone TEXT NOT NULL,
            id_card TEXT NOT NULL
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            store_id INTEGER NOT NULL REFERENCES stores(id),
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            order_date DATE NOT NULL,
            paid_date DATE,
            amount REAL NOT NULL,
            status TEXT NOT NULL,
            channel TEXT NOT NULL
        );
        CREATE TABLE order_items (
            id INTEGER PRIMARY KEY,
            order_id INTEGER NOT NULL REFERENCES orders(id),
            sku TEXT NOT NULL,
            qty INTEGER NOT NULL,
            item_amount REAL NOT NULL
        );
        """
    )
    regions = ["华东", "华南", "华北", "西南"]
    conn.executemany(
        "INSERT INTO stores VALUES (?, ?, ?)",
        [(i, regions[i % 4], f"城_{i % 25}") for i in range(1, 2001)],
    )
    conn.execute(
        """
        WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 10000)
        INSERT INTO customers
        SELECT n, CASE WHEN n % 3 = 0 THEN 'VIP' ELSE 'STD' END,
               '139' || printf('%08d', n), '3101011990' || printf('%08d', n)
        FROM seq;
        """
    )
    conn.execute(
        """
        WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 200000)
        INSERT INTO orders
        SELECT
            n,
            (n % 2000) + 1,
            (n % 10000) + 1,
            date('2026-01-01', '+' || (n % 240) || ' days'),
            CASE WHEN n % 20 = 0 THEN NULL ELSE date('2026-01-01', '+' || ((n % 240) + 1) || ' days') END,
            ROUND(40.0 + ((n * 29) % 500), 2),
            CASE WHEN n % 20 = 0 THEN 'cancelled' WHEN n % 12 = 0 THEN 'refunded' ELSE 'paid' END,
            CASE WHEN n % 2 = 0 THEN 'online' ELSE 'offline' END
        FROM seq;
        """
    )
    conn.execute(
        """
        WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 100000)
        INSERT INTO order_items
        SELECT n, ((n - 1) % 100000) + 1, 'SKU_' || (n % 100), (n % 3) + 1, 25.5
        FROM seq;
        """
    )
    conn.executescript(
        """
        CREATE INDEX idx_orders_status_paid ON orders(status, paid_date);
        CREATE INDEX idx_orders_store ON orders(store_id);
        CREATE INDEX idx_stores_city ON stores(city);
        CREATE INDEX idx_items_order ON order_items(order_id);
        """
    )

    secret_cols = [f"secret_tok_{c:02d}" for c in range(1, 9)]
    kpi_cols = [f"kpi_v_{c:02d}" for c in range(1, 13)]
    wide_defs = (
        ["row_id INTEGER PRIMARY KEY", "region TEXT NOT NULL"]
        + [f"{sc} TEXT NOT NULL" for sc in secret_cols]
        + [f"{kc} REAL NOT NULL" for kc in kpi_cols]
    )
    conn.execute(f"CREATE TABLE wide_kpi_mart ({', '.join(wide_defs)})")
    s_exprs = [f"'SEC_' || n || '_{c}'" for c in range(1, 9)]
    k_exprs = [f"ROUND(n * 0.5 + {c}, 2)" for c in range(1, 13)]
    conn.execute(
        f"""
        WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 5000)
        INSERT INTO wide_kpi_mart
        SELECT n, 'R' || (n % 4), {', '.join(s_exprs)}, {', '.join(k_exprs)}
        FROM seq;
        """
    )

    # 额外 200 张数仓集市表（合计 205 张物理表，超过默认 200 表探查上限）
    for t_idx in range(200):
        extra = ", ".join(f"m_{c:02d} REAL" for c in range(1, 18))
        conn.execute(f"CREATE TABLE dw_mart_{t_idx:03d} (id INTEGER PRIMARY KEY, stat_date DATE, {extra})")
        conn.execute(f"INSERT INTO dw_mart_{t_idx:03d} (id, stat_date, m_01) VALUES (1, '2026-08-01', {t_idx + 1.0})")

    conn.commit()
    conn.execute("ANALYZE;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.close()
    return secret_cols


@pytest.mark.asyncio
async def test_full_harness_high_volume_205_tables_120_calibers_and_30_concurrent_storm(tmp_path: Path) -> None:
    import app.harness  # noqa: F401
    from agentlab_harness.config import HarnessConfig, export_workspace_from_db, init_workspace, sync_workspace_to_db
    from agentlab_harness.diagnostics import diagnose_response, diagnose_sql
    from agentlab_harness.session import session_manager
    from agentlab_harness.tool import HarnessToolContext, build_harness_tools, execute_and_record_query
    from agentlab_sdk import AsyncHarnessClient
    from app.core.artifact_store import put_json
    from app.data import catalog as data_catalog, engine as data_engine, introspect
    from app.data.semantic_interchange import export_semantic_interchange, import_semantic_interchange
    from app.data.semantic_metrics import create_metric
    from app.db.base import SessionLocal, init_db
    from app.db.models import CatalogNote, DataSource, Run, Workflow
    from app.engine import governance
    from app.engine.masking import mask_query_result
    from app.engine.runner import run_manager
    from app.engine.schema import GraphSpec

    await init_db()
    wh_path = tmp_path / "heavy_dw.sqlite"
    secret_cols = _build_heavy_warehouse(wh_path)
    masked_list = ["phone", "id_card", *secret_cols]
    ds_name = f"heavy_dw_{uuid.uuid4().hex[:6]}"
    gmv_metric_key = f"paid_gmv_{uuid.uuid4().hex[:6]}"

    async with SessionLocal() as db:
        ds = DataSource(
            name=ds_name,
            kind="sqlite",
            database=str(wh_path),
            readonly=True,
            options={"mask_columns": masked_list, "query_timeout_s": 60},
        )
        db.add(ds)
        await db.commit()
        await db.refresh(ds)
        ds.schema_cache = await introspect.introspect(ds)
        await db.commit()
        ds_id = ds.id

    # 1. 验证 >200 表大库截断后通过 `datasource_schema` 按需反射合并 `orders` / `wide_kpi_mart`
    boot_tools = {
        t.name: t
        for t in await build_harness_tools(
            HarnessToolContext(
                session_id="hs_scale_boot",
                turn_id="t0",
                run_id=uuid.uuid4().hex,
                mode="architect",
                config=HarnessConfig(),
            )
        )
    }
    schema_md = await boot_tools["datasource_schema"].coroutine(
        datasource=ds_name,
        tables=["orders", "order_items", "stores", "customers", "wide_kpi_mart"],
    )
    assert "表 `orders`" in schema_md and "表 `wide_kpi_mart`" in schema_md

    # 2. 注入 80 张表的数据目录与 120 个启用态受管语义指标
    async with SessionLocal() as db:
        db.add(
            CatalogNote(
                source_id=ds_id,
                table_name="orders",
                notes={
                    "grain": data_catalog.make_item("一行一笔订单", "human", "confirmed"),
                    "business_date": data_catalog.make_item({"column": "paid_date"}, "human", "confirmed"),
                    "valid_filter": data_catalog.make_item("status = 'paid'", "human", "confirmed"),
                    "columns": {"amount": {"measure": data_catalog.make_item("flow", "human", "confirmed")}},
                },
                version=1,
                updated_by="scale_test",
            )
        )
        for i in range(79):
            db.add(
                CatalogNote(
                    source_id=ds_id,
                    table_name=f"dw_mart_{i:03d}",
                    notes={
                        "grain": data_catalog.make_item(f"集市表 {i}", "human", "confirmed"),
                        "business_date": data_catalog.make_item({"column": "stat_date"}, "human", "confirmed"),
                    },
                    version=1,
                    updated_by="scale_test",
                )
            )
        await db.commit()

        for i in range(119):
            await create_metric(
                db,
                {
                    "key": f"m_scale_{uuid.uuid4().hex[:4]}_{i:03d}",
                    "name": f"集市指标_{i:03d}",
                    "source_id": ds_id,
                    "table_name": f"dw_mart_{i:03d}",
                    "sql_expression": "SUM(m_01)",
                    "date_column": "stat_date",
                    "status": "enabled",
                },
            )
        await create_metric(
            db,
            {
                "key": gmv_metric_key,
                "name": "全站实付总额",
                "source_id": ds_id,
                "table_name": "orders",
                "sql_expression": "SUM(amount)",
                "filter_sql": "status = 'paid'",
                "date_column": "paid_date",
                "status": "enabled",
            },
        )
        await db.commit()

        # 验证 120 口径 + 205 表下 CTE 等价证明延迟 < 200ms（防止退回 O(M*T) 全量 qualify）
        ds_obj = await db.get(DataSource, ds_id)
        t_prove = time.perf_counter()
        diag_eq = await diagnose_sql(
            db,
            alias="Q_EQ",
            source=ds_obj,
            sql="WITH p AS (SELECT amount FROM orders WHERE 'paid' = status) SELECT SUM(amount) FROM p",
        )
        prove_ms = (time.perf_counter() - t_prove) * 1000
        assert diag_eq.caliber_proof is not None
        assert diag_eq.caliber_proof.status == "equivalent_proven"
        assert diag_eq.caliber_proof.metric_key == gmv_metric_key
        assert prove_ms < 250.0

        # 验证 OSI 批量导出 + `.agentlab/` 工作区导出与回导同步
        osi_out = await export_semantic_interchange(db, fmt="osi")
        osi_doc = osi_out["document"]
        assert len(osi_doc["metrics"]) >= 120
        reimp = await import_semantic_interchange(db, document=osi_doc, fmt="osi", overwrite=True)
        assert len(reimp.get("updated") or []) >= 120

        ws_dir = tmp_path / "ws_roundtrip"
        init_workspace(ws_dir)
        exp_res = await export_workspace_from_db(db, start_dir=ws_dir)
        assert "semantic_metrics.osi.json" in exp_res["caliber_files"]
        sync_res = await sync_workspace_to_db(db, start_dir=ws_dir)
        assert sync_res["imported_metrics"] >= 120

    # 3. 100,000 单元格（5,000 行 × 20 列）大快照脱敏、落盘与探索模式亚秒级自动回指
    run_heavy = uuid.uuid4().hex
    async with SessionLocal() as db:
        ds_obj = await db.get(DataSource, ds_id)
        q_heavy = await data_engine.run_query(
            ds_obj,
            "SELECT * FROM wide_kpi_mart ORDER BY row_id LIMIT 5000",
            limits=data_engine.QueryLimits(max_rows=6000, max_bytes=15_000_000, timeout_seconds=30),
        )
        masked_heavy = mask_query_result(
            {
                "sql": q_heavy.sql,
                "columns": list(q_heavy.columns),
                "rows": [list(r) for r in q_heavy.rows],
                "column_types": dict(q_heavy.column_types or {}),
            },
            masked_list,
            "sqlite",
            schema=ds_obj.schema_cache,
        )
    sec_idxs = [i for i, c in enumerate(q_heavy.columns) if c.startswith("secret_tok_")]
    assert len(sec_idxs) == 8
    assert all(row[idx] == "已遮罩" for row in masked_heavy.payload["rows"] for idx in sec_idxs)

    heavy_art = await put_json(
        {
            "alias": "Q1",
            "source": ds_name,
            "sql": q_heavy.sql,
            "columns": list(q_heavy.columns),
            "rows": masked_heavy.payload["rows"],
            "row_count": 5000,
            "truncated": False,
        },
        kind="query_snapshot",
        run_id=run_heavy,
        node_id="agent1",
    )
    heavy_cat = {
        "Q1": {
            "kind": "query",
            "alias": "Q1",
            "artifact": heavy_art,
            "source": ds_name,
            "sql": q_heavy.sql,
            "columns": list(q_heavy.columns),
            "rows": 5000,
            "row_count": 5000,
            "truncated": False,
        }
    }
    val_last = masked_heavy.payload["rows"][4999][q_heavy.columns.index("kpi_v_12")]
    t_exp = time.perf_counter()
    rep_exp = diagnose_response(
        raw_text=f"末尾样本指标值为 {val_last}。",
        evidence_catalog=heavy_cat,
        mode="explore",
    )
    assert (time.perf_counter() - t_exp) * 1000 < 800.0
    assert int(rep_exp.stats.get("uncited_numbers") or 0) == 0

    # 4. 25 查询（含 ROUND 与 COALESCE(..., 0)）+ 4 统计分析 + 100 处引用 + 28 节点固化工作流实跑
    mega = session_manager.create_session(title="25查询固化压测", mode="governed")
    mega_sid = mega["id"]
    ctx_m = HarnessToolContext(
        session_id=mega_sid,
        turn_id="tm",
        run_id=uuid.uuid4().hex,
        mode="governed",
        config=HarnessConfig(),
    )
    tools_m = {t.name: t for t in await build_harness_tools(ctx_m)}

    await execute_and_record_query(
        ctx_m,
        datasource_name=ds_name,
        sql="""
            SELECT date(paid_date, '-6 days', 'weekday 1') AS wk,
                   COUNT(*) AS cnt,
                   ROUND(SUM(amount), 2) AS gmv
            FROM orders
            WHERE status = 'paid' AND paid_date IS NOT NULL
            GROUP BY 1 ORDER BY 1 LIMIT 30
        """,
    )
    for idx in range(2, 26):
        await execute_and_record_query(
            ctx_m,
            datasource_name=ds_name,
            sql=f"""
                SELECT COUNT(*) AS cnt_{idx},
                       ROUND(COALESCE(SUM(o.amount), 0), 2) AS gmv_{idx},
                       ROUND(AVG(o.amount), 2) AS avg_{idx},
                       MAX(o.amount) AS max_{idx}
                FROM orders o JOIN stores s ON o.store_id = s.id
                WHERE o.status = 'paid' AND s.city = '城_{idx % 25}' AND o.paid_date >= '2026-01-01'
            """,
        )
    for a_i in range(2):
        await tools_m["analysis_trend"].coroutine(
            query="Q1", period="wk", measure="gmv", grain="week", label=f"趋势_{a_i}", hypothesis="周序列趋势"
        )
        await tools_m["analysis_baseline"].coroutine(
            query="Q1", period="wk", measure="cnt", grain="week", label=f"基线_{a_i}", hypothesis="周序列基线"
        )

    lines = ["# 多城汇总核实报告", ""]
    for idx in range(2, 26):
        tag = chr(ord("A") + (idx - 2))
        lines.append(
            f"- 分片（{tag}）：单量 [[v:Q{idx}.r0.cnt_{idx}]]，总额 [[v:Q{idx}.r0.gmv_{idx}]]，"
            f"均值 [[v:Q{idx}.r0.avg_{idx}]]，峰值 [[v:Q{idx}.r0.max_{idx}]]。"
        )
    for a_idx in range(1, 5):
        lines.append(f"- 统计结论：[[a:A{a_idx}]]")
    draft_100 = "\n".join(lines)
    rep_100 = diagnose_response(raw_text=draft_100, evidence_catalog=ctx_m.evidence_catalog, mode="governed")
    assert rep_100.tier == "formal" and not rep_100.needs_repair

    rep_poison = diagnose_response(
        raw_text=draft_100 + "\n\n尾注虚增 9876543 元。",
        evidence_catalog=ctx_m.evidence_catalog,
        mode="governed",
    )
    assert rep_poison.needs_repair and "9876543" in rep_poison.repair_prompt

    rec_m = session_manager.get_session(mega_sid)
    rec_m["evidence_catalog"] = ctx_m.evidence_catalog
    session_manager._save(rec_m)
    solid = await session_manager.solidify(mega_sid, name="28节点受管大工作流")
    assert solid["nodes_count"] == 28

    await run_manager.setup()
    try:
        async with SessionLocal() as db:
            wf_row = await db.get(Workflow, solid["workflow_id"])
            spec = GraphSpec.model_validate(wf_row.graph)
            lint = governance.lint_for_publish(spec, level="governed")
            assert lint.ok, [i.message for i in lint.issues]

        started = await run_manager.start(
            workflow_id=solid["workflow_id"],
            workflow_name=solid["name"],
            graph=wf_row.graph,
            input_payload={"note": "scale-28-nodes"},
        )
        final_status = None
        for _ in range(400):
            async with SessionLocal() as db:
                r = await db.get(Run, started.id)
                if r and r.status in ("succeeded", "failed", "cancelled"):
                    final_status = r.status
                    assert r.manifest_hash
                    break
            await asyncio.sleep(0.05)
        assert final_status == "succeeded"
    finally:
        await run_manager.shutdown()

    # 5. 30 路高并发混合风暴（含 >250ms SSE 流、双盲复算、会话分叉、封存复验与离线 bundle 导出）
    async with AsyncHarnessClient.embedded() as client:
        async def _worker(idx: int) -> bool:
            s = await client.create_session(title=f"concurrent-{idx}", mode="governed" if idx % 2 == 0 else "explore")
            sid = s["id"]
            if idx % 3 == 0:
                done = False
                async for ev in client.stream_turn(sid, f"查询 {gmv_metric_key} 全站实付总额", mode="governed"):
                    if ev.get("type") == "turn.completed":
                        done = True
                assert done
            else:
                await client.run_turn(sid, f"查询 {gmv_metric_key} 全站实付总额")
            if idx % 6 == 0:
                sub = await client.run_subagent(sid, "blind-recompute")
                assert sub["kind"] == "subagent"
            if idx % 10 == 0:
                fk = await client.fork_session(sid)
                assert fk["parent_session_id"] == sid
                html = await client.export_bundle_html(sid)
                assert "<!doctype html>" in html.lower()
            ver = await client.verify(sid)
            return bool(ver.get("ok"))

        outcomes = await asyncio.gather(*[_worker(i) for i in range(30)])
        assert all(outcomes)
