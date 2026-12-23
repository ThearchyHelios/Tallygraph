"""全形态 AgentLab Full Harness 端到端验收测试。

覆盖九大正交子系统及多端协议同构能力：
1. `config`      : `agentlab.json` 与 `.agentlab/` 工作区初始化及声明式数据源/OSI 语义指标入库同步；
2. `diagnostics` : 数据目录 7 类 SQL 语义防错检查、`sql_semantics` 口径等价证明、裸数字拦截与三档出具契约；
3. `permission`  : `allow / ask / deny` 策略判定与跨端异步审批放行（`once / always / reject`）；
4. `session` & `sdk-py` : `AsyncHarnessClient.embedded()` 会话创建、SSE 流式轮次、证据下钻、会话分叉；
5. `agent`       : `@blind-recompute` 双盲独立复算与主会话 SQL AST 语义对账；
6. `tool` (3A)   : 会话已查实证据一键固化为带口径卡与出具契约的受管 DAG `Workflow`；
7. `snapshot`    : SHA-256 事件清单与内容寻址工件封存核验、离线自包含 `bundle.html` 与 `proof.json` 导出；
8. `mcp` & `cli` : `/api/mcp` 暴露 `harness_*` 证据闭环原语及 `agentlab` CLI 子命令测试。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import uuid

from click.testing import CliRunner
import pytest


def _create_retail_sqlite(db_file: Path) -> None:
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            """
            CREATE TABLE retail_orders (
                order_id INTEGER PRIMARY KEY,
                biz_date TEXT NOT NULL,
                region TEXT NOT NULL,
                status TEXT NOT NULL,
                amount REAL NOT NULL,
                customer_phone TEXT NOT NULL
            )
            """
        )
        rows = [
            (1, "2026-11-01", "华东", "paid", 1200.0, "13800001111"),
            (2, "2026-11-01", "华南", "paid", 800.0, "13800002222"),
            (3, "2026-11-02", "华东", "cancelled", 5000.0, "13800003333"),
            (4, "2026-11-02", "华北", "paid", 1500.0, "13800004444"),
        ]
        conn.executemany("INSERT INTO retail_orders VALUES (?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_workspace_init_and_sync_osi_metrics(tmp_path: Path) -> None:
    import app.harness  # noqa: F401
    from agentlab_harness.config import init_workspace, load_config, sync_workspace_to_db
    from app.db.base import SessionLocal, init_db

    await init_db()
    ws_dir = tmp_path / "demo_ws"
    res = init_workspace(ws_dir, name="retail-harness-ws")
    assert Path(res["config_path"]).is_file()
    assert (ws_dir / ".agentlab" / "calibers").is_dir()

    ext_db = tmp_path / "retail_ext.sqlite"
    _create_retail_sqlite(ext_db)

    ds_name = f"retail_ws_{uuid.uuid4().hex[:6]}"
    metric_key = f"paid_gmv_{uuid.uuid4().hex[:6]}"

    cfg_json = json.loads((ws_dir / "agentlab.json").read_text(encoding="utf-8"))
    cfg_json["datasources"] = [
        {
            "name": ds_name,
            "kind": "sqlite",
            "database": str(ext_db),
            "readonly": True,
            "mask_columns": ["customer_phone"],
        }
    ]
    (ws_dir / "agentlab.json").write_text(json.dumps(cfg_json, ensure_ascii=False, indent=2), encoding="utf-8")

    osi_payload = {
        "osi_version": "1.0",
        "metrics": [
            {
                "key": metric_key,
                "name": "实付GMV",
                "source_name": ds_name,
                "table_name": "retail_orders",
                "expression": "SUM(amount)",
                "filter": "status = 'paid'",
                "date_column": "biz_date",
                "dimensions": [{"key": "region", "column": "region", "label": "大区"}],
            }
        ],
    }
    (ws_dir / ".agentlab" / "calibers" / "gmv.json").write_text(
        json.dumps(osi_payload, ensure_ascii=False),
        encoding="utf-8",
    )

    loaded_cfg, root, _ = load_config(ws_dir)
    assert loaded_cfg.name == "retail-harness-ws"
    assert root == ws_dir.resolve()

    async with SessionLocal() as db:
        sync_res = await sync_workspace_to_db(db, start_dir=ws_dir)
    assert ds_name in sync_res["synced_datasources"]
    assert sync_res["imported_metrics"] >= 1


@pytest.mark.asyncio
async def test_workspace_sync_restores_each_catalog_without_touching_namesake_workflows(tmp_path: Path) -> None:
    """多个来源各有同名表，工作流也允许同名。回导工作区应按来源恢复目录，保留本地编排。"""
    import app.harness  # noqa: F401
    from agentlab_harness.config import export_workspace_from_db, init_workspace, sync_workspace_to_db
    from sqlalchemy import select

    from app.db.models import CatalogNote, DataSource, Workflow
    from tests.appdb import isolated_sqlite_app_db

    root = tmp_path / "reporting"
    init_workspace(root)
    async with isolated_sqlite_app_db(tmp_path) as db:
        notes = []
        flows = []
        for channel in ("online", "store"):
            path = tmp_path / f"{channel}.sqlite"
            _create_retail_sqlite(path)
            source = DataSource(name=channel, kind="sqlite", database=str(path), readonly=True)
            graph = {"nodes": [{"id": channel, "type": "input"}], "edges": []}
            flow = Workflow(name="订单周报", description=channel, graph=graph)
            db.add_all([source, flow])
            await db.flush()
            flows.append(flow)
            notes.append(CatalogNote(source_id=source.id, table_name="retail_orders",
                                     notes={"grain": {"value": channel, "status": "confirmed", "source": "human"}}))
        db.add_all(notes)
        await db.commit()
        expected_notes = {note.source_id: note.notes for note in notes}
        expected_flows = {flow.id: (flow.description, flow.graph) for flow in flows}
        files = await export_workspace_from_db(db, start_dir=root)
        assert len(files["catalog_files"]) == len(files["workflow_files"]) == 2
        for note in notes:
            await db.delete(note)
        await db.commit()

        extra = {"name": "退款日报", "graph": {"nodes": [{"id": "refund", "type": "input"}], "edges": []}}
        (root / ".agentlab/workflows/refunds.json").write_text(json.dumps(extra), encoding="utf-8")
        synced = await sync_workspace_to_db(db, start_dir=root)
        assert synced["synced_catalog_tables"] == 2
        assert len(synced["synced_workflows"]) == 1 and synced["synced_workflows"][0].startswith("退款日报 (")
        again = await sync_workspace_to_db(db, start_dir=root)
        assert again["synced_workflows"] == []
        db.expire_all()
        restored = (await db.scalars(select(CatalogNote).where(CatalogNote.table_name == "retail_orders"))).all()
        assert {note.source_id: note.notes for note in restored} == expected_notes
        originals = (await db.scalars(select(Workflow).where(Workflow.name == "订单周报"))).all()
        assert {flow.id: (flow.description, flow.graph) for flow in originals} == expected_flows
        [created] = (await db.scalars(select(Workflow).where(Workflow.name == "退款日报"))).all()
        assert created.graph == extra["graph"]


@pytest.mark.parametrize(("table", "title"), [
    ("orders", "本期实收金额"), ("tickets", "本期处理工单"), ("subscriptions", "本期订阅收入"),
])
async def test_archive_report_does_not_warn_about_a_live_metric(
    tmp_path: Path, table: str, title: str,
) -> None:
    """历史台账、当前台账和漏筛的当前台账应给出三种不同的口径说明。"""
    import app.harness  # noqa: F401
    from agentlab_harness.config import HarnessConfig
    from agentlab_harness.tool import HarnessToolContext, execute_and_record_query
    from app.data.semantic_metrics import create_metric
    from app.db.models import DataSource
    from tests.appdb import isolated_sqlite_app_db

    path = tmp_path / "reports.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript(f"""
            CREATE TABLE {table} (amount INTEGER, valid INTEGER);
            INSERT INTO {table} VALUES (53, 1), (800, 0);
            CREATE TABLE {table}_archive (amount INTEGER, valid INTEGER);
            INSERT INTO {table}_archive VALUES (35, 1);
        """)
    conn.close()
    async with isolated_sqlite_app_db(tmp_path) as db:
        source = DataSource(name=table, kind="sqlite", database=str(path), readonly=True)
        db.add(source)
        await db.flush()
        await create_metric(db, {
            "key": "live_total", "name": title, "source_id": source.id,
            "table_name": table, "sql_expression": "SUM(amount)", "filter_sql": "valid = 1",
        })
        await db.commit()
        ctx = HarnessToolContext(
            session_id=uuid.uuid4().hex, turn_id="review", run_id=uuid.uuid4().hex,
            mode="governed", config=HarnessConfig(permissions={"datasource_read": "allow"}),
        )
        cases = [
            (f"SELECT SUM(amount) FROM {table}_archive", 35, "ad_hoc_reasoning"),
            (f"WITH past AS (SELECT * FROM {table}) SELECT SUM(amount) FROM {table}_archive",
             35, "ad_hoc_reasoning"),
            (f"WITH {table} AS (SELECT * FROM {table}_archive) SELECT SUM(amount) FROM {table}",
             35, "ad_hoc_reasoning"),
            (f"SELECT SUM(amount) FROM {table}", 853, "related_caliber"),
            (f'WITH p AS (SELECT amount FROM "{table.upper()}" WHERE valid = 1) SELECT SUM(amount) FROM p',
             53, "equivalent_proven"),
        ]
        for sql, expected, status in cases:
            _, snapshot, report = await execute_and_record_query(ctx, datasource_name=table, sql=sql)
            assert snapshot["rows"] == [[expected]]
            proof = report.caliber_proof
            assert proof is not None and proof.status == status
            assert proof.metric_key == (None if status == "ad_hoc_reasoning" else "live_total")
            assert any(d.code == "caliber.related_divergence" for d in report.diagnostics) == (
                status == "related_caliber"
            )


async def test_direct_caliber_must_be_live_and_belong_to_the_report_source(tmp_path: Path) -> None:
    import app.harness  # noqa: F401
    from agentlab_harness.diagnostics import diagnose_sql
    from app.db.models import DataSource
    from app.db.models_metrics import SemanticMetric
    from tests.appdb import isolated_sqlite_app_db

    async with isolated_sqlite_app_db(tmp_path) as db:
        source = DataSource(name="华东", kind="sqlite")
        other = DataSource(name="华西", kind="sqlite")
        db.add_all([source, other])
        await db.flush()
        metric = SemanticMetric(
            key="revenue", name="华东实收", source_id=source.id, table_name="orders",
            sql_expression="SUM(amount)",
        )
        db.add(metric)
        await db.flush()

        async def status(ds: DataSource) -> str:
            report = await diagnose_sql(
                db, alias="总额", source=ds, sql="SELECT SUM(amount) FROM orders",
                direct_metric_key=metric.key,
            )
            assert report.caliber_proof is not None
            return report.caliber_proof.status

        assert await status(source) == "caliber_direct"
        assert await status(other) == "ad_hoc_reasoning"
        metric.status = "disabled"
        await db.flush()
        assert await status(source) == "ad_hoc_reasoning"


@pytest.mark.asyncio
async def test_epistemic_lsp_sqlcheck_caliber_proof_and_citation_gate(tmp_path: Path) -> None:
    import app.harness  # noqa: F401
    from agentlab_harness.config import HarnessConfig
    from agentlab_harness.diagnostics import diagnose_response
    from agentlab_harness.tool import HarnessToolContext, build_harness_tools, execute_and_record_query
    from app.data.semantic_metrics import create_metric
    from app.db.base import SessionLocal, init_db
    from app.db.models import DataSource

    await init_db()
    ext_db = tmp_path / "orders_lsp.sqlite"
    _create_retail_sqlite(ext_db)

    ds_name = f"orders_src_{uuid.uuid4().hex[:6]}"
    metric_key = f"net_paid_gmv_{uuid.uuid4().hex[:6]}"

    async with SessionLocal() as db:
        ds = DataSource(
            name=ds_name,
            kind="sqlite",
            database=str(ext_db),
            readonly=True,
            options={"mask_columns": ["customer_phone"]},
        )
        db.add(ds)
        await db.commit()
        await db.refresh(ds)

        await create_metric(
            db,
            {
                "key": metric_key,
                "name": "净实付销售额",
                "source_id": ds.id,
                "table_name": "retail_orders",
                "sql_expression": "SUM(amount)",
                "filter_sql": "status = 'paid'",
                "date_column": "biz_date",
                "status": "enabled",
            },
        )
        await db.commit()

    ctx = HarnessToolContext(
        session_id=f"hs_test_{uuid.uuid4().hex[:8]}",
        turn_id="turn_1",
        run_id=uuid.uuid4().hex,
        mode="governed",
        config=HarnessConfig(permissions={"catalog_confirm": "allow", "datasource_read": "allow"}),
    )
    tools = {t.name: t for t in await build_harness_tools(ctx)}

    # 1. 先加载表结构，并写入一条「已确认」的数据目录有效记录条件（status = 'paid'）
    await tools["datasource_schema"].coroutine(datasource=ds_name)
    cat_msg = await tools["catalog_propose_fact"].coroutine(
        datasource=ds_name,
        table="retail_orders",
        grain="一行一笔零售订单",
        business_date="biz_date",
        valid_filter="status = 'paid'",
        confirm=True,
        reason="作废单不计入实付销售额",
    )
    assert "confirmed" in cat_msg

    # 2. 故意执行一条漏掉 `status = 'paid'` 且查了敏感列的 SQL：
    #    应同时触发：(a) 敏感列脱敏为「已遮罩」；(b) 数据目录 sqlcheck 漏筛告警；(c) 口径账本 `related_caliber` 差异识别！
    alias1, snap1, diag1 = await execute_and_record_query(
        ctx,
        datasource_name=ds_name,
        sql="SELECT SUM(amount) AS gmv, MAX(customer_phone) AS sample_phone FROM retail_orders",
    )
    assert alias1 == "Q1"
    assert snap1["rows"][0][1] == "已遮罩"
    assert any("sqlcheck" in d.code for d in diag1.diagnostics)
    assert diag1.caliber_proof is not None
    assert diag1.caliber_proof.status == "related_caliber"

    # 3. 执行与受管口径语义等价的查询（即使关键字大小写、列别名写法不同），证明 AST `equivalent_proven`！
    alias2, snap2, diag2 = await execute_and_record_query(
        ctx,
        datasource_name=ds_name,
        sql="select sum(amount) as value from retail_orders where 'paid' = status",
    )
    assert alias2 == "Q2"
    assert snap2["rows"][0][0] == 3500.0
    assert diag2.caliber_proof is not None
    assert diag2.caliber_proof.status == "equivalent_proven"
    assert diag2.caliber_proof.metric_key == metric_key

    # 4. 认知 LSP 核验草稿：在 governed 模式下手写裸数字 `9999` 必须被拦截并生成自愈提示词；
    #    正确写 `[[v:Q2.r0.value]]` 时自动填入 `3,500` 并判定完整出具！
    bad_rep = diagnose_response(
        raw_text="本期实付总额为 [[v:Q2.r0.value]] 元，但预计下周可达 9999 元。",
        evidence_catalog={"Q2": ctx.evidence_catalog["Q2"]},
        mode="governed",
    )
    assert bad_rep.needs_repair is True
    assert bad_rep.tier != "formal"
    assert "9999" in bad_rep.repair_prompt

    good_rep = diagnose_response(
        raw_text="本期净实付销售额为 [[v:Q2.r0.value]] 元。",
        evidence_catalog={"Q2": ctx.evidence_catalog["Q2"]},
        mode="governed",
    )
    assert good_rep.needs_repair is False
    assert good_rep.tier == "formal"
    assert "3,500" in good_rep.markdown or "3500" in good_rep.markdown


@pytest.mark.asyncio
async def test_embedded_sdk_session_blind_recompute_solidify_and_seal(tmp_path: Path) -> None:
    import app.harness  # noqa: F401
    from agentlab_sdk import AsyncHarnessClient
    from app.db.base import SessionLocal, init_db
    from app.db.models import DataSource

    await init_db()
    ext_db = tmp_path / "sdk_e2e.sqlite"
    _create_retail_sqlite(ext_db)
    ds_name = f"sdk_retail_{uuid.uuid4().hex[:6]}"

    async with SessionLocal() as db:
        db.add(DataSource(name=ds_name, kind="sqlite", database=str(ext_db), readonly=True))
        await db.commit()

    async with AsyncHarnessClient.embedded() as client:
        st = await client.status()
        assert st["version"] == "0.2.0"
        assert any(m["name"] == "governed" for m in st["modes"])

        session = await client.create_session(title="零售受管核查", mode="governed")
        sid = session["id"]

        # 1. SSE 流式执行主轮次
        streamed_types: list[str] = []
        async for ev in client.stream_turn(sid, f"查询数据源 {ds_name} 的 retail_orders 订单汇总"):
            streamed_types.append(ev["type"])
        assert "evidence.recorded" in streamed_types
        assert "turn.completed" in streamed_types

        # 2. 下钻核查单元格快照 Q1 与 SHA-256 校验
        ev_q1 = await client.get_evidence(sid, "Q1")
        assert ev_q1["sha256_verified"] is True
        assert ev_q1["snapshot"]["row_count"] >= 1

        # 3. 触发 @blind-recompute 双盲独立复算与 AST 语义对账
        blind_turn = await client.run_subagent(sid, "blind-recompute")
        assert blind_turn["kind"] == "subagent"
        assert blind_turn["reconciliation"]["compared"] is True
        assert blind_turn["reconciliation"]["sql_equivalent"] is True

        # 4. 方案 3A 核心：将当前已核实会话一键固化为带受控口径卡与三档出具契约的 DAG 工作流
        wf_info = await client.solidify(sid, name=f"固化零售日报_{uuid.uuid4().hex[:4]}")
        assert wf_info["workflow_id"]
        assert wf_info["nodes_count"] >= 4
        assert wf_info["metrics_count"] >= 1

        # 5. 分叉会话（继承全部已入账证据）
        forked = await client.fork_session(sid, title="分叉追问")
        assert forked["parent_session_id"] == sid
        assert "Q1" in forked["evidence_catalog"]

        # 6. SHA-256 封存防篡改核验 + 离线自包含 bundle.html 与 proof.json 导出
        verified = await client.verify(sid)
        assert verified["sealed"] is True
        assert verified["ok"] is True
        assert verified["artifacts_total"] >= 2

        bundle_html = await client.export_bundle_html(sid)
        assert "<!doctype html>" in bundle_html.lower()
        assert verified["run_id"] in bundle_html or "sha256" in bundle_html.lower()

        proof = await client.export_proof_json(sid)
        assert proof["schema"] == "agentlab.harness.proof.v1"
        assert proof["integrity"]["ok"] is True


@pytest.mark.asyncio
async def test_interactive_permission_broker_allow_and_reject() -> None:
    import app.harness  # noqa: F401
    from agentlab_harness.bus import HarnessBus
    from agentlab_harness.config import HarnessConfig
    from agentlab_harness.permission import PermissionBroker, PermissionDeniedError

    bus = HarnessBus()
    broker = PermissionBroker(bus=bus)
    cfg = HarnessConfig(permissions={"catalog_confirm": "ask"})
    always_set: set[str] = set()

    # 无头模式下遇到 ask 默认安全拒绝
    with pytest.raises(PermissionDeniedError):
        await broker.check_or_ask(
            session_id="hs_perm_1",
            turn_id="t1",
            category="catalog_confirm",
            tool_name="catalog_propose_fact",
            summary="确认数据目录事实",
            arguments={"table": "orders"},
            mode="governed",
            config=cfg,
            always_allowed=always_set,
            interactive_wait=False,
        )

    # 交互式模式下异步授权 `always`，本次与后续同类操作均直接放行
    async def _approver() -> None:
        for _ in range(30):
            pending = broker.list_pending("hs_perm_2")
            if pending:
                broker.reply(pending[0]["id"], "always", note="测试审批通过")
                return
            await asyncio.sleep(0.01)

    approver_task = asyncio.create_task(_approver())
    await broker.check_or_ask(
        session_id="hs_perm_2",
        turn_id="t2",
        category="catalog_confirm",
        tool_name="catalog_propose_fact",
        summary="确认数据目录事实",
        arguments={"table": "orders"},
        mode="governed",
        config=cfg,
        always_allowed=always_set,
        interactive_wait=True,
        timeout_s=3.0,
    )
    await approver_task
    assert "catalog_confirm:catalog_propose_fact" in always_set


@pytest.mark.asyncio
async def test_mcp_harness_tools_and_cli_commands(tmp_path: Path) -> None:
    import httpx

    import app.harness  # noqa: F401
    from agentlab_harness.cli import cli
    from app.db.base import SessionLocal, init_db
    from app.db.models import DataSource
    from app.main import app

    await init_db()
    ext_db = tmp_path / "mcp_cli.sqlite"
    _create_retail_sqlite(ext_db)
    ds_name = f"mcp_ds_{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        db.add(DataSource(name=ds_name, kind="sqlite", database=str(ext_db), readonly=True))
        await db.commit()

    # 1. 通过标准 `/api/mcp` JSON-RPC 2.0 驱动外部 Agent 证据闭环：
    #    open_session -> query_grounded (Q1) -> verify_draft (拦截裸数字 vs 放行引用标记)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://mcp.local",
        headers={"X-AgentLab-Request": "1"},
    ) as http:
        list_resp = await http.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert {"harness_open_session", "harness_query_grounded", "harness_verify_draft", "harness_solidify_workflow"} <= tool_names

        open_resp = await http.post(
            "/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "harness_open_session", "arguments": {"title": "MCP 外部接入", "mode": "governed"}},
            },
        )
        sid = open_resp.json()["result"]["structuredContent"]["session_id"]

        q_resp = await http.post(
            "/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "harness_query_grounded",
                    "arguments": {
                        "session_id": sid,
                        "datasource": ds_name,
                        "sql": "SELECT SUM(amount) AS paid_total FROM retail_orders WHERE status = 'paid'",
                    },
                },
            },
        )
        q_struct = q_resp.json()["result"]["structuredContent"]
        assert q_struct["alias"] == "Q1"
        assert q_struct["rows"][0][0] == 3500.0

        verify_resp = await http.post(
            "/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "harness_verify_draft",
                    "arguments": {
                        "session_id": sid,
                        "draft": "经核查实付总额为 [[v:Q1.r0.paid_total]] 元。",
                        "mode": "governed",
                    },
                },
            },
        )
        v_struct = verify_resp.json()["result"]["structuredContent"]
        assert v_struct["tier"] == "formal"
        assert v_struct["needs_repair"] is False

    # 2. 测试 `agentlab` CLI 的 `init` 子命令
    runner = CliRunner()
    cli_ws = tmp_path / "cli_init_ws"
    init_res = runner.invoke(cli, ["init", "--dir", str(cli_ws), "--name", "cli-test"])
    assert init_res.exit_code == 0, init_res.output
    assert (cli_ws / "agentlab.json").is_file()
