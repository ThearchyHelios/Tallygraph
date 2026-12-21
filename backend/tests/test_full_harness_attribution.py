"""对象—关系—事件自主归因层全链路对抗、治理门禁与多端同构测试套件。

覆盖五大核心能力闭环：
1. 模型辅助/确定性拓扑自动发现 + 只读 SQL 实测探针（N:1 vs 1:N 膨胀检测、PII 列剔除、因子算术闭合）+ `proposed` 未确认受管门禁；
2. L0 异动稳健基线门禁（常规波动期早停拒绝过度归因）与常规按日趋势查询 `anomaly.detected` 轻量提示；
3. 跨源（`commerce_dw` → `ops_events_db`）编码翻译 2 跳穿透、LMDI 因子拆解、对照组 Fisher/Holm 事件富集、全局背景噪声（`双十一返场换海报`）100% 剪除与脱敏零泄漏；
4. 因果认知 LSP 拦截（`attribution.spurious_event_claim` 伪背景归因拦截、`attribution.unconfirmed_topology_claim` 未确认拓扑断言拦截）与 ReAct 自动重修闭环；
5. 多端同构（Python SDK / CLI / MCP / OSI & MetricFlow 互转）及方案 3A 一键固化受管 DAG 工作流 G1–G5 门禁与 LangGraph 实跑。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from click.testing import CliRunner
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest
from sqlalchemy import select


def _build_dual_attribution_sqlite_dbs(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    """构造带全局背景促销噪声、跨源异构仓库编码与 PII 手机列的双物理 SQLite 数据源。"""
    dw_path = tmp_path / "commerce_dw.sqlite"
    ops_path = tmp_path / "ops_events_db.sqlite"

    warehouses = [
        ("WH_SZ_01", "SZ-WH-01", "华南"),
        ("WH_SZ_02", "SZ-WH-02", "华南"),
        ("WH_SH_01", "SH-WH-01", "华东"),
        ("WH_SH_02", "SH-WH-02", "华东"),
        ("WH_BJ_01", "BJ-WH-01", "华北"),
        ("WH_BJ_02", "BJ-WH-02", "华北"),
        ("WH_CD_01", "CD-WH-01", "西南"),
        ("WH_CD_02", "CD-WH-02", "西南"),
    ]
    dates = [f"2026-11-{d:02d}" for d in range(1, 13)]
    raw_pii_phones: list[str] = []

    # 1. 构建数仓 commerce_dw
    dw_conn = sqlite3.connect(str(dw_path))
    dw_conn.executescript(
        """
        CREATE TABLE dim_stores (
            store_id TEXT PRIMARY KEY,
            store_name TEXT NOT NULL,
            region TEXT NOT NULL,
            channel TEXT NOT NULL,
            warehouse_id TEXT NOT NULL,
            manager_phone TEXT NOT NULL
        );
        CREATE TABLE store_campaigns (
            store_id TEXT NOT NULL,
            campaign_id TEXT NOT NULL
        );
        CREATE TABLE dws_store_daily (
            stat_date TEXT NOT NULL,
            store_id TEXT NOT NULL,
            region TEXT NOT NULL,
            channel TEXT NOT NULL,
            uv INTEGER NOT NULL,
            paid_orders INTEGER NOT NULL,
            paid_gmv REAL NOT NULL,
            PRIMARY KEY (stat_date, store_id)
        );
        CREATE TABLE store_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_time TEXT NOT NULL,
            store_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            severity TEXT NOT NULL,
            summary TEXT NOT NULL,
            manager_phone TEXT NOT NULL
        );
        """
    )

    stores: list[tuple[str, str, str, str, str, str]] = []
    # 5 家受影响华南门店全部由 WH_SZ_02 供货
    for idx in range(1, 6):
        sid = f"S_SZ_0{idx}"
        ph = f"1380013890{idx}"
        raw_pii_phones.append(ph)
        stores.append((sid, f"深圳门店{idx}", "华南", "直营", "WH_SZ_02", ph))

    # 其余 35 家健康门店均匀分布在另外 7 个履约仓（每仓 5 家）
    other_whs = [w for w in warehouses if w[0] != "WH_SZ_02"]
    counter = 10
    for wh_dw, _wh_ops, reg in other_whs:
        for j in range(5):
            counter += 1
            sid = f"S_{wh_dw[-5:]}_{j + 1}"
            ch = "直营" if (j % 2 == 0) else "加盟"
            ph = f"1380099{counter:04d}"
            raw_pii_phones.append(ph)
            stores.append((sid, f"{reg}门店{counter}", reg, ch, wh_dw, ph))

    dw_conn.executemany("INSERT INTO dim_stores VALUES (?, ?, ?, ?, ?, ?)", stores)

    # 构造 1:N 膨胀噪声桥表 store_campaigns（每家店挂 3 个营销活动 -> 探针应标记 fanout_risk=True）
    campaign_rows = [
        (sid, cmp_id)
        for sid, *_ in stores
        for cmp_id in ("CMP_1111_MAIN", "CMP_MEMBER_GIFT", "CMP_LOCAL_LIFE")
    ]
    dw_conn.executemany("INSERT INTO store_campaigns VALUES (?, ?)", campaign_rows)

    daily_rows: list[tuple[str, str, str, str, int, int, float]] = []
    event_rows: list[tuple[str, str, str, str, str, str]] = []
    anom_store_ids = {f"S_SZ_0{i}" for i in range(1, 6)}
    uv_bumps = [0, 14, -10, 22, -16, 12, -18, 24, -12, 8, -6, 4]

    for d_idx, dt in enumerate(dates):
        # 每日拥有不重复的小幅波动（±1% 以内），确保历史 MAD 非退化且常规日落在稳健带内
        day_uv_bump = uv_bumps[d_idx]
        for s_idx, (sid, _sname, reg, ch, _wh, ph) in enumerate(stores):
            base_uv = 2000 + (s_idx % 5) * 30 + day_uv_bump
            if dt == "2026-11-12" and sid in anom_store_ids:
                # 异动日：流量 UV 与客单价 AOV（200 元）完全正常，唯独支付转化率从 ~10% 暴跌至 ~0.25%
                paid_orders = 5
                paid_gmv = float(paid_orders * 200.0)
            else:
                paid_orders = max(10, int(round(base_uv * 0.10)))
                paid_gmv = float(paid_orders * 200.0)
            daily_rows.append((dt, sid, reg, ch, base_uv, paid_orders, paid_gmv))

            # 全量背景噪声事件：异动日当天全部 40 家门店同步发生「双十一返场换海报」
            if dt == "2026-11-12":
                event_rows.append(
                    (
                        f"{dt} 07:30:00",
                        sid,
                        "双十一返场换海报",
                        "INFO",
                        "全渠道门店晨间例行更换返场活动物料",
                        ph,
                    )
                )
            # 真实第 0 跳富集事件：仅 5 家异常门店爆发 POS 结算网关锁库超时
            if dt == "2026-11-12" and sid in anom_store_ids:
                event_rows.append(
                    (
                        f"{dt} 09:15:00",
                        sid,
                        "POS_GATEWAY_TIMEOUT",
                        "CRITICAL",
                        f"门店 {sid} 因上游冷链仓锁库导致订单库存校验网关超时",
                        ph,
                    )
                )

    dw_conn.executemany("INSERT INTO dws_store_daily VALUES (?, ?, ?, ?, ?, ?, ?)", daily_rows)
    dw_conn.executemany(
        "INSERT INTO store_events (event_time, store_id, event_type, severity, summary, manager_phone) VALUES (?, ?, ?, ?, ?, ?)",
        event_rows,
    )
    dw_conn.commit()
    dw_conn.close()

    # 2. 构建跨源履约运维库 ops_events_db（采用异构编码 SZ-WH-02）
    ops_conn = sqlite3.connect(str(ops_path))
    ops_conn.executescript(
        """
        CREATE TABLE wh_daily_metrics (
            stat_date TEXT NOT NULL,
            wh_code TEXT NOT NULL,
            avg_delay_min REAL NOT NULL,
            PRIMARY KEY (stat_date, wh_code)
        );
        CREATE TABLE wh_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at TEXT NOT NULL,
            wh_code TEXT NOT NULL,
            event_type TEXT NOT NULL,
            detail TEXT NOT NULL,
            oncall_phone TEXT NOT NULL
        );
        """
    )

    wh_metric_rows: list[tuple[str, str, float]] = []
    wh_event_rows: list[tuple[str, str, str, str, str]] = []
    for d_idx, dt in enumerate(dates):
        for w_idx, (_wh_dw, wh_ops, _reg) in enumerate(warehouses):
            ops_phone = f"139668800{w_idx:02d}"
            if ops_phone not in raw_pii_phones:
                raw_pii_phones.append(ops_phone)
            if wh_ops == "SZ-WH-02" and dt in ("2026-11-11", "2026-11-12"):
                delay = 195.0 if dt == "2026-11-11" else 260.0
            else:
                delay = 12.0 + ((d_idx + w_idx) % 3) * 0.5
            wh_metric_rows.append((dt, wh_ops, delay))

            # 全仓例行背景噪声事件（每日全仓均有，空间与历史均不特异）
            wh_event_rows.append(
                (
                    f"{dt} 06:00:00",
                    wh_ops,
                    "DAILY_STOCK_CHECK",
                    "每日例行晨检盘点完成",
                    ops_phone,
                )
            )
            # 真实第 1 跳跨源富集事件：仅 SZ-WH-02 在 T-1 深夜与 T 晨间爆发冷链断链停机
            if wh_ops == "SZ-WH-02" and dt == "2026-11-12":
                wh_event_rows.append(
                    (
                        "2026-11-11 23:45:00",
                        wh_ops,
                        "COLD_CHAIN_OUTAGE",
                        "深圳二号冷链仓主压缩机跳闸触发安全锁库",
                        ops_phone,
                    )
                )
                wh_event_rows.append(
                    (
                        "2026-11-12 08:20:00",
                        wh_ops,
                        "COLD_CHAIN_OUTAGE",
                        "深圳二号冷链仓备用机组切换延迟导致出库冻结",
                        ops_phone,
                    )
                )

    ops_conn.executemany("INSERT INTO wh_daily_metrics VALUES (?, ?, ?)", wh_metric_rows)
    ops_conn.executemany(
        "INSERT INTO wh_events (occurred_at, wh_code, event_type, detail, oncall_phone) VALUES (?, ?, ?, ?, ?)",
        wh_event_rows,
    )
    ops_conn.commit()
    ops_conn.close()

    return dw_path, ops_path, raw_pii_phones


@pytest.mark.asyncio
async def test_autonomous_attribution_layer_end_to_end(tmp_path: Path) -> None:
    import app.harness  # noqa: F401
    import agentlab_harness.agent as agent_mod
    from agentlab_harness.agent import AGENT_PROFILES, execute_agent_loop
    from agentlab_harness.bus import harness_bus
    from agentlab_harness.cli import cli
    from agentlab_harness.config import HarnessConfig, export_workspace_from_db
    from agentlab_harness.diagnostics import diagnose_response
    from agentlab_harness.server import dispatch_mcp_harness_tool, mcp_harness_tool_definitions
    from agentlab_harness.session import session_manager
    from agentlab_harness.tool import HarnessToolContext, build_harness_tools
    from agentlab_sdk import AsyncHarnessClient
    from app.data import introspect
    from app.data.entities import create_entity, get_entity_by_key, update_entity
    from app.data.semantic_interchange import export_semantic_interchange
    from app.data.semantic_metrics import create_metric, get_metric
    from app.db.base import SessionLocal, init_db
    from app.db.models import DataSource, Run, Workflow
    from app.engine import governance
    from app.engine.runner import run_manager
    from app.engine.schema import GraphSpec

    await init_db()
    dw_path, ops_path, raw_pii_phones = _build_dual_attribution_sqlite_dbs(tmp_path)

    sfx = uuid.uuid4().hex[:6]
    dw_name = f"commerce_dw_{sfx}"
    ops_name = f"ops_events_db_{sfx}"

    k_gmv = f"paid_gmv_{sfx}"
    k_uv = f"visitor_uv_{sfx}"
    k_cvr = f"pay_cvr_{sfx}"
    k_aov = f"order_aov_{sfx}"
    k_delay = f"wh_fulfillment_delay_{sfx}"

    async with SessionLocal() as db:
        ds_dw = DataSource(
            name=dw_name,
            kind="sqlite",
            database=str(dw_path),
            readonly=True,
            options={"mask_columns": ["manager_phone"]},
        )
        ds_ops = DataSource(
            name=ops_name,
            kind="sqlite",
            database=str(ops_path),
            readonly=True,
            options={"mask_columns": ["oncall_phone"]},
        )
        db.add_all([ds_dw, ds_ops])
        await db.commit()
        await db.refresh(ds_dw)
        await db.refresh(ds_ops)

        ds_dw.schema_cache = await introspect.introspect(ds_dw)
        ds_ops.schema_cache = await introspect.introspect(ds_ops)
        await db.commit()

        store_dims = [
            {"key": "store_id", "label": "门店", "column": "store_id", "entity_key": "store"},
            {"key": "region", "label": "大区", "column": "region"},
            {"key": "channel", "label": "渠道", "column": "channel"},
        ]
        await create_metric(
            db,
            {
                "key": k_gmv,
                "name": "实付销售额",
                "source_id": ds_dw.id,
                "table_name": "dws_store_daily",
                "sql_expression": "SUM(paid_gmv)",
                "date_column": "stat_date",
                "dimensions": store_dims,
                "status": "enabled",
            },
        )
        await create_metric(
            db,
            {
                "key": k_uv,
                "name": "进店访客数",
                "source_id": ds_dw.id,
                "table_name": "dws_store_daily",
                "sql_expression": "SUM(uv)",
                "date_column": "stat_date",
                "dimensions": store_dims,
                "status": "enabled",
            },
        )
        await create_metric(
            db,
            {
                "key": k_cvr,
                "name": "支付转化率",
                "source_id": ds_dw.id,
                "table_name": "dws_store_daily",
                "sql_expression": "ROUND(SUM(paid_orders) * 1.0 / NULLIF(SUM(uv), 0), 6)",
                "date_column": "stat_date",
                "dimensions": store_dims,
                "status": "enabled",
            },
        )
        await create_metric(
            db,
            {
                "key": k_aov,
                "name": "实付客单价",
                "source_id": ds_dw.id,
                "table_name": "dws_store_daily",
                "sql_expression": "ROUND(SUM(paid_gmv) * 1.0 / NULLIF(SUM(paid_orders), 0), 6)",
                "date_column": "stat_date",
                "dimensions": store_dims,
                "status": "enabled",
            },
        )
        await create_metric(
            db,
            {
                "key": k_delay,
                "name": "履约仓出库延迟分钟",
                "source_id": ds_ops.id,
                "table_name": "wh_daily_metrics",
                "sql_expression": "AVG(avg_delay_min)",
                "date_column": "stat_date",
                "dimensions": [{"key": "wh_code", "label": "履约仓", "column": "wh_code", "entity_key": "warehouse"}],
                "status": "enabled",
            },
        )

        # 预置跨源仓库编码映射表（WH_SZ_02 <-> SZ-WH-02），验证跨源 translate_entity_value 精确下推
        wh_members = [
            {
                "value": dw_c,
                "label": f"履约仓{dw_c}",
                "aliases": [dw_c, ops_c],
                "source_codes": {dw_name: dw_c, ops_name: ops_c},
            }
            for dw_c, ops_c in [
                ("WH_SZ_01", "SZ-WH-01"),
                ("WH_SZ_02", "SZ-WH-02"),
                ("WH_SH_01", "SH-WH-01"),
                ("WH_SH_02", "SH-WH-02"),
                ("WH_BJ_01", "BJ-WH-01"),
                ("WH_BJ_02", "BJ-WH-02"),
                ("WH_CD_01", "CD-WH-01"),
                ("WH_CD_02", "CD-WH-02"),
            ]
        ]
        existing_wh = await get_entity_by_key(db, "warehouse")
        if existing_wh is None:
            await create_entity(
                db,
                {
                    "key": "warehouse",
                    "label": "履约仓",
                    "description": "跨数仓与运维库统一履约仓实体",
                    "value_kind": "id",
                    "members": wh_members,
                },
            )
        else:
            await update_entity(db, existing_wh.id, {"members": wh_members})
        await db.commit()
        dw_id, ops_id = ds_dw.id, ds_ops.id

    # =========================================================================
    # Suite 1: Auto-Discovery + Read-Only SQL Probes + `proposed` Governance Gate
    # =========================================================================
    async with AsyncHarnessClient.embedded() as client:
        disc = await client.discover_ontology(source_ids=[dw_id, ops_id], use_llm=False)
        assert disc["mode"] == "proposed"
        assert disc["relations_changed"] >= 2
        assert disc["event_bindings_changed"] >= 2
        assert disc["metric_links_changed"] >= 3

        ont_before = await client.inspect_ontology(include_proposed=True)
        ents_by_key = {e["key"]: e for e in ont_before["entities"]}
        assert "store" in ents_by_key and "warehouse" in ents_by_key

        store_ent = ents_by_key["store"]
        wh_ent = ents_by_key["warehouse"]

        # 核验 N:1 正常关系探针 vs 1:N 膨胀关系探针
        rel_wh = next((r for r in store_ent["relations"] if r["target_entity_key"] == "warehouse" and r["join_source_name"] == dw_name), None)
        assert rel_wh is not None and rel_wh["status"] == "proposed"
        assert rel_wh["probe_evidence"]["probed"] is True
        assert rel_wh["probe_evidence"]["empirical_cardinality"] in ("N:1", "1:1")
        assert rel_wh["probe_evidence"]["fanout_risk"] is False

        rel_cmp = next((r for r in store_ent["relations"] if r["target_entity_key"] == "campaign" and r["join_source_name"] == dw_name), None)
        assert rel_cmp is not None and rel_cmp["status"] == "proposed"
        assert rel_cmp["probe_evidence"]["probed"] is True
        assert rel_cmp["probe_evidence"]["empirical_cardinality"] in ("1:N", "M:N")
        assert rel_cmp["probe_evidence"]["fanout_risk"] is True

        # 核验离散事件表绑定探针与 PII 手机列自动剔除
        eb_store = next((eb for eb in store_ent["event_bindings"] if eb["source_name"] == dw_name and eb["table_name"] == "store_events"), None)
        assert eb_store is not None and eb_store["status"] == "proposed"
        assert "manager_phone" not in (eb_store.get("detail_columns") or [])
        assert eb_store["probe_evidence"]["total_rows"] > 0

        eb_wh = next((eb for eb in wh_ent["event_bindings"] if eb["source_name"] == ops_name and eb["table_name"] == "wh_events"), None)
        assert eb_wh is not None and eb_wh["status"] == "proposed"
        assert "oncall_phone" not in (eb_wh.get("detail_columns") or [])
        assert eb_wh["probe_evidence"]["total_rows"] > 0

        # 核验指标乘积因子算术闭合探针与跨源上游驱动候选
        metrics_by_key = {m["key"]: m for m in ont_before["semantic_metrics"]}
        gmv_links = metrics_by_key[k_gmv]["links"]
        fac_links = [lk for lk in gmv_links if lk["kind"] == "factor"]
        assert {lk["target_metric_key"] for lk in fac_links} == {k_uv, k_cvr, k_aov}
        assert all(lk["status"] == "proposed" and lk["probe_evidence"]["closed"] is True for lk in fac_links)
        up_links = [lk for lk in gmv_links if lk["kind"] == "upstream_driver" and lk["target_metric_key"] == k_delay]
        assert len(up_links) >= 1 and up_links[0]["status"] == "proposed"

        # 受管门禁测试 1A：人工确认前，`governed` 模式严禁穿越 `proposed` 候选拓扑与因子
        s_pre_gov = await client.create_session(title="确认前受管门禁", mode="governed")
        turn_pre_gov = await client.attribute(s_pre_gov["id"], k_gmv, max_object_hops=2)
        tree_pre_gov = turn_pre_gov["attribution_tree"]
        assert tree_pre_gov["used_unconfirmed_topology"] is False
        assert tree_pre_gov["stages"]["l0_gate"]["is_anomaly"] is True
        assert tree_pre_gov["stages"]["l1_factors"]["performed"] is False
        assert tree_pre_gov["stages"]["l3_topology_events"]["hops_traversed"] == []
        assert tree_pre_gov["stages"]["l3_topology_events"]["enriched_events"] == []

        # 受管门禁测试 1B：人工确认前，`explore` 模式允许穿透候选拓扑，但必须显式标记 `used_unconfirmed_topology=True`
        s_pre_exp = await client.create_session(title="确认前探索穿透", mode="explore")
        turn_pre_exp = await client.attribute(s_pre_exp["id"], k_gmv, max_object_hops=2)
        tree_pre_exp = turn_pre_exp["attribution_tree"]
        assert tree_pre_exp["used_unconfirmed_topology"] is True
        assert len(tree_pre_exp["unconfirmed_items"]) >= 3
        assert len(tree_pre_exp["stages"]["l3_topology_events"]["enriched_events"]) >= 1

        # 人工审阅闭环：确认 store/warehouse 绑定、确认 N:1 供货关系、驳回 1:N 营销膨胀关系、确认事件绑定与指标因果边
        for ent_key, ent_obj in (("store", store_ent), ("warehouse", wh_ent)):
            for b in ent_obj.get("bindings") or []:
                if b.get("status") == "proposed" and b.get("source_name") in (dw_name, ops_name):
                    await client.review_ontology(
                        subject_kind="entity",
                        subject_key=ent_key,
                        target_kind="binding",
                        item_id=b["id"],
                        status="confirmed",
                    )

        await client.review_ontology(
            subject_kind="entity",
            subject_key="store",
            target_kind="relation",
            item_id=rel_wh["id"],
            status="confirmed",
            reason="确认门店到履约仓 N:1 供货拓扑",
        )
        await client.review_ontology(
            subject_kind="entity",
            subject_key="store",
            target_kind="relation",
            item_id=rel_cmp["id"],
            status="rejected",
            reason="1:N 营销活动映射存在膨胀风险，不作为归因穿透边",
        )
        await client.review_ontology(
            subject_kind="entity",
            subject_key="store",
            target_kind="event_binding",
            item_id=eb_store["id"],
            status="confirmed",
        )
        await client.review_ontology(
            subject_kind="entity",
            subject_key="warehouse",
            target_kind="event_binding",
            item_id=eb_wh["id"],
            status="confirmed",
        )
        for lk in fac_links + up_links:
            await client.review_ontology(
                subject_kind="metric",
                subject_key=k_gmv,
                target_kind="link",
                item_id=lk["id"],
                status="confirmed",
            )
        for lk in metrics_by_key[k_cvr]["links"]:
            if lk["kind"] == "upstream_driver" and lk["target_metric_key"] == k_delay:
                await client.review_ontology(
                    subject_kind="metric",
                    subject_key=k_cvr,
                    target_kind="link",
                    item_id=lk["id"],
                    status="confirmed",
                )

        # 验证 `.agentlab/ontology/entities.json` 工作区声明式导出
        ws_dir = tmp_path / "ws_export"
        ws_dir.mkdir()
        (ws_dir / "agentlab.json").write_text("{}", encoding="utf-8")
        async with SessionLocal() as db:
            exp_res = await export_workspace_from_db(db, start_dir=ws_dir)
            assert "entities.json" in exp_res["ontology_files"]
            assert (ws_dir / ".agentlab" / "ontology" / "entities.json").is_file()

        # =====================================================================
        # Suite 2: L0 Normal-Period Early Stop & Regular Trend Query L0 Hint
        # =====================================================================
        s_norm = await client.create_session(title="历史常规波动期早停", mode="governed")
        turn_norm = await client.attribute(
            s_norm["id"],
            k_gmv,
            target_period="2026-11-10",
            base_period="2026-11-09",
        )
        tree_norm = turn_norm["attribution_tree"]
        assert tree_norm["verdict"] == "normal_fluctuation"
        assert tree_norm["stages"]["l0_gate"]["is_anomaly"] is False
        assert tree_norm["stages"]["l1_factors"]["performed"] is False
        assert tree_norm["stages"]["l2_entities"]["performed"] is False
        assert tree_norm["stages"]["l3_topology_events"]["performed"] is False

        # 常规 `caliber_query(group_by_date=True)` 触发零额外 SQL 的 `anomaly.detected` 总线提示
        ctx_hint = HarnessToolContext(
            session_id=f"hs_hint_{sfx}",
            turn_id="t_hint",
            run_id=uuid.uuid4().hex,
            mode="governed",
            config=HarnessConfig(),
        )
        tools_hint = {t.name: t for t in await build_harness_tools(ctx_hint)}
        q_out = await tools_hint["caliber_query"].coroutine(metric_key=k_gmv, group_by_date=True)
        assert "偏离历史稳健基线" in q_out and "attribution_investigate" in q_out
        assert sum(1 for v in ctx_hint.evidence_catalog.values() if v.get("kind") == "query") == 1  # 绝不擅自触发多跳重查询
        assert "AT1" not in ctx_hint.evidence_catalog
        hint_events = [
            ev for ev in harness_bus.history(session_id=ctx_hint.session_id) if ev.type == "anomaly.detected"
        ]
        assert len(hint_events) == 1 and hint_events[0].data["metric_key"] == k_gmv

        # =====================================================================
        # Suite 3: Cross-Source 2-Hop Attribution, Noise Pruning & PII Masking
        # =====================================================================
        s_attr = await client.create_session(title="跨源双跳归因正式会话", mode="governed")
        turn_attr = await client.attribute(s_attr["id"], k_gmv, max_object_hops=2)
        assert turn_attr["tier"] == "formal"

        tree = turn_attr["attribution_tree"]
        assert tree["verdict"] == "attributed"
        assert tree["used_unconfirmed_topology"] is False

        # L1 因子拆解必须锁定支付转化率 pay_cvr，剪除健康的 visitor_uv 与 order_aov
        l1 = tree["stages"]["l1_factors"]
        assert l1["performed"] is True
        assert l1["focal_metric_key"] == k_cvr
        assert k_uv in l1["pruned_factors"]
        assert k_aov in l1["pruned_factors"]

        # L2 多维实体定位必须精准捕获 5 家深圳异常门店，且与正常对照组严格不相交
        l2 = tree["stages"]["l2_entities"]
        assert l2["performed"] is True
        anom_set = set(l2["anomalous_cohort"])
        ctrl_set = set(l2["control_cohort"])
        assert anom_set == {"S_SZ_01", "S_SZ_02", "S_SZ_03", "S_SZ_04", "S_SZ_05"}
        assert len(ctrl_set) >= 10
        assert anom_set.isdisjoint(ctrl_set)

        # L3 跨源穿透 + 伴随波动检验 + 对照组事件富集 + 全局促销噪声 100% 剪除
        l3 = tree["stages"]["l3_topology_events"]
        assert l3["performed"] is True
        traversed_targets = {h["target_entity_key"] for h in l3["hops_traversed"]}
        assert "warehouse" in traversed_targets
        assert "campaign" not in traversed_targets  # 已驳回的 1:N 膨胀边绝不穿透

        wh_hop = next(h for h in l3["hops_traversed"] if h["target_entity_key"] == "warehouse")
        assert wh_hop["mapped_anomalous_entities"] == ["WH_SZ_02"]

        cochanged_keys = {d["driver_metric_key"] for d in l3["cochange_drivers"] if d.get("cochanged")}
        assert k_delay in cochanged_keys

        enriched_types = {e["event_type"]: e for e in l3["enriched_events"]}
        pruned_types = {e["event_type"]: e for e in l3["pruned_background_events"]}

        assert "POS_GATEWAY_TIMEOUT" in enriched_types
        assert enriched_types["POS_GATEWAY_TIMEOUT"]["hop"] == 0
        assert enriched_types["POS_GATEWAY_TIMEOUT"]["datasource"] == dw_name

        assert "COLD_CHAIN_OUTAGE" in enriched_types
        assert enriched_types["COLD_CHAIN_OUTAGE"]["hop"] == 1
        assert enriched_types["COLD_CHAIN_OUTAGE"]["datasource"] == ops_name

        # 全店同步发生的「双十一返场换海报」与全仓例行盘点必须被对照组剪除，不得混入富集异常事件
        assert "双十一返场换海报" in pruned_types
        assert "双十一返场换海报" not in enriched_types
        assert "DAILY_STOCK_CHECK" in pruned_types
        assert "DAILY_STOCK_CHECK" not in enriched_types

        # `@investigator` 子 Agent 对话入口同构核验
        s_inv = await client.create_session(title="子Agent调查入口", mode="governed")
        turn_inv = await client.run_turn(s_inv["id"], f"@investigator 归因 {k_gmv} 异动")
        assert turn_inv["tier"] == "formal"
        assert turn_inv["attribution_tree"]["verdict"] == "attributed"

        # 脱敏与防篡改核验：任何原始手机号绝不出现在回答、归因树工件、证据台账或离线 HTML 报告中
        bundle_html = await client.export_bundle_html(s_attr["id"])
        tree_json_str = json.dumps(turn_attr, ensure_ascii=False)
        for ph in raw_pii_phones:
            assert ph not in tree_json_str
            assert ph not in bundle_html

        seal_verify = await client.verify(s_attr["id"])
        assert seal_verify["ok"] is True

        # =====================================================================
        # Suite 4: Causal Epistemic LSP Interception & Bounded ReAct Repair
        # =====================================================================
        rec_attr = session_manager.get_session(s_attr["id"])
        ev_cat = rec_attr["evidence_catalog"]
        q1_ref = tree["stages"]["l0_gate"]["query_ref"]
        a1_ref = tree["stages"]["l0_gate"]["analysis_ref"]

        # 4A. 错误将已排除背景噪声「双十一返场换海报」当作异动根因 -> 必须触发 spurious_event_claim 阻断正式出具
        bad_spurious_draft = (
            f"实付销售额变动见 [[a:{a1_ref}]]，主要由于双十一返场换海报导致门店转化率大幅下跌。"
        )
        rep_spurious = diagnose_response(
            raw_text=bad_spurious_draft,
            evidence_catalog=ev_cat,
            mode="governed",
        )
        assert any(d.code == "attribution.spurious_event_claim" for d in rep_spurious.diagnostics)
        assert rep_spurious.needs_repair is True
        assert rep_spurious.tier != "formal"

        # 4B. 诚实陈述「双十一返场换海报已作为背景噪声排除」并绑定真实富集事件 -> 允许正式出具 (`tier == "formal"`)
        good_grounded_draft = (
            f"据 [[a:{a1_ref}]] 与趋势表 [[table:{q1_ref}]]，双十一返场换海报在正常对照组中同步出现，已作为全局背景噪声排除；"
            f"本次波动与门店端 `POS_GATEWAY_TIMEOUT` 及跨源履约仓 `COLD_CHAIN_OUTAGE` 呈现统计富集关联。"
        )
        rep_good = diagnose_response(
            raw_text=good_grounded_draft,
            evidence_catalog=ev_cat,
            mode="governed",
        )
        assert not any(d.code == "attribution.spurious_event_claim" for d in rep_good.diagnostics)
        assert rep_good.tier == "formal"

        # 4C. 未确认候选拓扑断言拦截 (`attribution.unconfirmed_topology_claim`)
        rec_unconf = session_manager.get_session(s_pre_exp["id"])
        ev_unconf = rec_unconf["evidence_catalog"]
        a_unconf = tree_pre_exp["stages"]["l0_gate"]["analysis_ref"]
        rep_unconf = diagnose_response(
            raw_text=f"[[a:{a_unconf}]] 归因已确认根因来自上游候选链路。",
            evidence_catalog=ev_unconf,
            mode="governed",
        )
        assert any(d.code == "attribution.unconfirmed_topology_claim" for d in rep_unconf.diagnostics)
        assert rep_unconf.needs_repair is True

        # 4D. ReAct 主循环自动重修：注入伪归因草稿 -> 认知 LSP 拦截 -> 模型重修为合规严谨表述
        class SpuriousRepairModel(BaseChatModel):
            step: int = 0

            @property
            def _llm_type(self) -> str:
                return "spurious-repair-llm"

            def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
                return self

            def _generate(
                self,
                messages: list[BaseMessage],
                stop: Any = None,
                run_manager: Any = None,
                **kwargs: Any,
            ) -> ChatResult:
                self.step += 1
                if self.step == 1:
                    msg = AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": "call_attr_1",
                                "name": "attribution_investigate",
                                "args": {"metric_key": k_gmv, "max_object_hops": 2},
                            }
                        ],
                    )
                elif self.step == 2:
                    msg = AIMessage(
                        content="[[a:A1]] 显示销售额下跌，原因是双十一返场换海报引发支付异常。"
                    )
                else:
                    msg = AIMessage(
                        content=(
                            "[[a:A1]]；双十一返场换海报已在对照组中作为背景噪声排除，"
                            "本次波动与 `POS_GATEWAY_TIMEOUT` 及 `COLD_CHAIN_OUTAGE` 呈现队列统计富集关联。"
                        )
                    )
                return ChatResult(generations=[ChatGeneration(message=msg)])

        orig_resolver = agent_mod._resolve_live_or_mock_model
        repair_llm = SpuriousRepairModel()

        async def _fake_repair_resolver(_cfg: Any) -> tuple[Any, str, bool]:
            return repair_llm, "spurious-repair-llm", False

        agent_mod._resolve_live_or_mock_model = _fake_repair_resolver
        try:
            ctx_loop = HarnessToolContext(
                session_id=f"hs_loop_{sfx}",
                turn_id="t_loop",
                run_id=uuid.uuid4().hex,
                mode="governed",
                config=HarnessConfig(),
            )
            loop_out = await execute_agent_loop(
                profile=AGENT_PROFILES["governed"],
                user_prompt=f"归因 {k_gmv} 异动原因",
                history_messages=[],
                ctx=ctx_loop,
            )
            assert loop_out["repairs_attempted"] == 1
            assert loop_out["report"].tier == "formal"
        finally:
            agent_mod._resolve_live_or_mock_model = orig_resolver

        # =====================================================================
        # Suite 5: Multi-Surface Parity (MCP / CLI / OSI) & 3A Solidification
        # =====================================================================
        mcp_names = {t["name"] for t in mcp_harness_tool_definitions()}
        assert {
            "harness_ontology_inspect",
            "harness_ontology_discover",
            "harness_attribution_investigate",
        }.issubset(mcp_names)

        mcp_ont = await dispatch_mcp_harness_tool("harness_ontology_inspect", {"include_proposed": False})
        assert any(e["key"] == "store" for e in mcp_ont["structuredContent"]["entities"])

        mcp_attr = await dispatch_mcp_harness_tool(
            "harness_attribution_investigate",
            {"metric_key": k_gmv, "max_object_hops": 2, "mode": "governed"},
        )
        assert mcp_attr["structuredContent"]["turn"]["tier"] == "formal"
        assert mcp_attr["structuredContent"]["turn"]["attribution_tree"]["verdict"] == "attributed"

        # CLI `agentlab ontology inspect` & `agentlab attribute <metric_key> --json`
        runner = CliRunner()
        cli_ont_res = await asyncio.to_thread(runner.invoke, cli, ["ontology", "inspect", "--confirmed-only"])
        assert cli_ont_res.exit_code == 0, cli_ont_res.output
        assert any(e["key"] == "store" for e in json.loads(cli_ont_res.output)["entities"])

        cli_res = await asyncio.to_thread(runner.invoke, cli, ["attribute", k_gmv, "--hops", "2", "--json"])
        assert cli_res.exit_code == 0, cli_res.output
        cli_payload = json.loads(cli_res.output)
        assert cli_payload["turn"]["tier"] == "formal"
        assert cli_payload["turn"]["attribution_tree"]["verdict"] == "attributed"

        # OSI JSON 与 dbt MetricFlow YAML 开放互转保留 `links`
        async with SessionLocal() as db:
            m_gmv = await get_metric(db, k_gmv)
            assert len(m_gmv.links or []) >= 3
            osi_out = await export_semantic_interchange(db, fmt="osi", metric_ids=[k_gmv])
            osi_doc = osi_out.get("document", osi_out)
            assert len(osi_doc["metrics"][0]["links"]) >= 3
            mf_out = await export_semantic_interchange(db, fmt="metricflow_yaml", metric_ids=[k_gmv])
            assert "links:" in mf_out["yaml"]

        # 方案 3A 双核协同：将含非数值事件样本查询的完整归因会话一键固化为受管 DAG 工作流并经 LangGraph 实跑通过
        solid = await client.solidify(s_attr["id"], name=f"跨源GMV异动归因受管流_{sfx}")
        assert solid["lint_valid"] is True, solid["lint_issues"]
        assert solid["lint_issues"] == []

        async with SessionLocal() as db:
            wf_obj = await db.get(Workflow, solid["workflow_id"])
            spec = GraphSpec.model_validate(wf_obj.graph)
            gov_lint = governance.lint_for_publish(spec, level="governed")
            assert gov_lint.ok is True

        await run_manager.setup()
        try:
            started = await run_manager.start(
                workflow_id=solid["workflow_id"],
                workflow_name=wf_obj.name,
                graph=wf_obj.graph,
                input_payload={"note": "attribution_solidify_eval"},
            )
            for _ in range(150):
                async with SessionLocal() as db:
                    r_row = await db.get(Run, started.id)
                    if r_row and (
                        (r_row.status == "succeeded" and bool(r_row.manifest_hash))
                        or r_row.status in ("failed", "cancelled")
                    ):
                        assert r_row.status == "succeeded" and bool(r_row.manifest_hash)
                        break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("固化归因工作流在超时时间内未完成")
        finally:
            await run_manager.shutdown()


@pytest.mark.asyncio
async def test_metric_factor_dag_cycle_rejection_and_force_drill(tmp_path: Path) -> None:
    """验证构成因子图有向无环（DAG）环路拦截与 `force_drill=True` 强制下钻门禁覆盖。"""
    import app.harness  # noqa: F401
    from agentlab_sdk import AsyncHarnessClient
    from app.data import introspect
    from app.data.semantic_metrics import MetricInvalid, create_metric, update_metric
    from app.db.base import SessionLocal, init_db
    from app.db.models import DataSource

    await init_db()
    dw_path, _, _ = _build_dual_attribution_sqlite_dbs(tmp_path)
    sfx = uuid.uuid4().hex[:6]
    ds_name = f"cycle_dw_{sfx}"
    ka = f"metric_a_{sfx}"
    kb = f"metric_b_{sfx}"

    async with SessionLocal() as db:
        ds = DataSource(name=ds_name, kind="sqlite", database=str(dw_path), readonly=True)
        db.add(ds)
        await db.commit()
        await db.refresh(ds)
        ds.schema_cache = await introspect.introspect(ds)
        await db.commit()

        ma, _ = await create_metric(
            db,
            {
                "key": ka,
                "name": "指标A",
                "source_id": ds.id,
                "table_name": "dws_store_daily",
                "sql_expression": "SUM(paid_gmv)",
                "date_column": "stat_date",
                "dimensions": [{"key": "region", "label": "大区", "column": "region"}],
                "links": [{"kind": "factor", "target_metric_key": kb, "role": "multiplier", "status": "confirmed"}],
                "status": "enabled",
            },
        )
        mb, _ = await create_metric(
            db,
            {
                "key": kb,
                "name": "指标B",
                "source_id": ds.id,
                "table_name": "dws_store_daily",
                "sql_expression": "SUM(uv)",
                "date_column": "stat_date",
                "dimensions": [{"key": "region", "label": "大区", "column": "region"}],
                "status": "enabled",
            },
        )
        await db.commit()

        # 反向添加 factor 边 kb -> ka 必须触发有向环拦截
        with pytest.raises(MetricInvalid):
            await update_metric(
                db,
                mb.id,
                {"links": [{"kind": "factor", "target_metric_key": ka, "role": "multiplier", "status": "confirmed"}]},
            )

        # upstream_driver 属于滞后统计驱动边，不构成同阶算术分解环路，允许保存
        updated_b, _ = await update_metric(
            db,
            mb.id,
            {"links": [{"kind": "upstream_driver", "target_metric_key": ka, "lag_periods": 1, "status": "confirmed"}]},
        )
        assert len(updated_b.links or []) == 1
        await db.commit()
        _ = ma

    # `force_drill=True` 在常规波动期仍可按用户显式指令穿透至实体定位层
    async with AsyncHarnessClient.embedded() as client:
        s_fd = await client.create_session(title="强制下钻测试", mode="governed")
        turn_fd = await client.attribute(
            s_fd["id"],
            ka,
            target_period="2026-11-10",
            base_period="2026-11-09",
            force_drill=True,
        )
        tree_fd = turn_fd["attribution_tree"]
        assert tree_fd["stages"]["l0_gate"]["is_anomaly"] is False
        assert tree_fd["stages"]["l2_entities"]["performed"] is True


@pytest.mark.asyncio
async def test_llm_assisted_ontology_discovery_never_overwrites_confirmed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证在线模型辅助发现 JSON 解析 + 只读 SQL 探针融合，且绝不覆盖人工已确认/已驳回决策。"""
    from app.data import catalog_assistant, entity_discovery, introspect
    from app.data.entities import get_entity_by_key, review_entity_item
    from app.db.base import SessionLocal, init_db
    from app.db.models import DataSource

    await init_db()
    dw_path, _, _ = _build_dual_attribution_sqlite_dbs(tmp_path)
    sfx = uuid.uuid4().hex[:6]
    ds_name = f"llm_disc_dw_{sfx}"
    store_key = f"store_{sfx}"
    wh_key = f"wh_{sfx}"

    class FakeDiscoveryLLM(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "fake-discovery-llm"

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: Any = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            ops_json = json.dumps(
                {
                    "operations": [
                        {"op": "upsert_entity", "entity_key": store_key, "label": "测试门店"},
                        {"op": "upsert_entity", "entity_key": wh_key, "label": "测试仓"},
                        {
                            "op": "upsert_relation",
                            "entity_key": store_key,
                            "relation_type": "supplied_by",
                            "target_entity_key": wh_key,
                            "cardinality": "N:1",
                            "join_source_name": ds_name,
                            "join_table": "dim_stores",
                            "from_column": "store_id",
                            "to_column": "warehouse_id",
                            "reason": "模型语义识别门店供货仓关系",
                        },
                        {
                            "op": "upsert_event_binding",
                            "entity_key": store_key,
                            "source_name": ds_name,
                            "table_name": "store_events",
                            "entity_column": "store_id",
                            "timestamp_column": "event_time",
                            "event_type_column": "event_type",
                            "severity_column": "severity",
                            "detail_columns": ["summary", "manager_phone"],
                            "reason": "模型语义识别门店异常事件流",
                        },
                    ]
                },
                ensure_ascii=False,
            )
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=ops_json))])

    async def _fake_resolve_model(_session: Any) -> tuple[Any, str]:
        return FakeDiscoveryLLM(), "fake-discovery-v1"

    monkeypatch.setattr(catalog_assistant, "resolve_model", _fake_resolve_model)

    async with SessionLocal() as db:
        ds = DataSource(
            name=ds_name,
            kind="sqlite",
            database=str(dw_path),
            readonly=True,
            options={"mask_columns": ["manager_phone"]},
        )
        db.add(ds)
        await db.commit()
        await db.refresh(ds)
        ds.schema_cache = await introspect.introspect(ds)
        await db.commit()

        res1 = await entity_discovery.discover_ontology_candidates(
            db,
            source_ids=[ds.id],
            use_llm=True,
            auto_apply_proposed=True,
        )
        assert res1["strategy"] == "fake-discovery-v1+sql_probe"

        ent = await get_entity_by_key(db, store_key)
        assert ent is not None
        rel = next(r for r in (ent.relations or []) if r["target_entity_key"] == wh_key)
        assert rel["status"] == "proposed"
        assert rel["probe_evidence"]["probed"] is True
        assert rel["probe_evidence"]["fanout_risk"] is False

        eb = next(e for e in (ent.event_bindings or []) if e["table_name"] == "store_events")
        assert eb["status"] == "proposed"
        # 即使模型在 detail_columns 中误填了遮罩敏感列 manager_phone，探针与补丁层也必须强制剥离
        assert "manager_phone" not in (eb.get("detail_columns") or [])

        # 人工驳回该关系后，再次执行自动发现绝不能把 rejected 覆盖回 proposed
        await review_entity_item(
            db,
            ent.id,
            target_kind="relation",
            item_id=rel["id"],
            status="rejected",
            reason="测试人工驳回锁定",
            actor="human_reviewer",
        )
        await db.commit()

        await entity_discovery.discover_ontology_candidates(
            db,
            source_ids=[ds.id],
            use_llm=True,
            auto_apply_proposed=True,
        )
        ent_after = await get_entity_by_key(db, store_key)
        rel_after = next(r for r in (ent_after.relations or []) if r["target_entity_key"] == wh_key)
        assert rel_after["status"] == "rejected"


@pytest.mark.asyncio
async def test_ask_data_chat_turn_attribution_audit_and_solidify_endpoints(tmp_path: Path) -> None:
    """验证归位后的 Web 主链路：数据→业务本体拓扑发现、问数据轮次 L0 异动提示、临时候选试探、双盲/反方核查与固化至编排。"""
    from httpx import ASGITransport, AsyncClient

    import app.harness  # noqa: F401
    from agentlab_harness.config import HarnessConfig
    from agentlab_harness.snapshot import persist_and_seal_harness_run
    from agentlab_harness.tool import HarnessToolContext, execute_and_record_query
    from app.data import introspect
    from app.data.entities import create_entity, get_entity_by_key, update_entity
    from app.data.semantic_metrics import compile_metric_sql, create_metric
    from app.db.base import SessionLocal, init_db
    from app.db.models import Conversation, ConversationTurn, DataSource, Run
    from app.main import app

    await init_db()
    dw_path, ops_path, _ = _build_dual_attribution_sqlite_dbs(tmp_path)
    sfx = uuid.uuid4().hex[:6]
    dw_name = f"chat_dw_{sfx}"
    ops_name = f"chat_ops_{sfx}"
    k_gmv = f"chat_gmv_{sfx}"
    k_uv = f"chat_uv_{sfx}"
    k_cvr = f"chat_cvr_{sfx}"
    k_aov = f"chat_aov_{sfx}"

    async with SessionLocal() as db:
        ds_dw = DataSource(
            name=dw_name,
            kind="sqlite",
            database=str(dw_path),
            readonly=True,
            options={"mask_columns": ["manager_phone"]},
        )
        ds_ops = DataSource(
            name=ops_name,
            kind="sqlite",
            database=str(ops_path),
            readonly=True,
            options={"mask_columns": ["oncall_phone"]},
        )
        db.add_all([ds_dw, ds_ops])
        await db.commit()
        await db.refresh(ds_dw)
        await db.refresh(ds_ops)
        ds_dw.schema_cache = await introspect.introspect(ds_dw)
        ds_ops.schema_cache = await introspect.introspect(ds_ops)
        await db.commit()

        dims = [
            {"key": "store_id", "label": "门店", "column": "store_id", "entity_key": "store"},
            {"key": "region", "label": "大区", "column": "region"},
        ]
        m_gmv, _ = await create_metric(
            db,
            {
                "key": k_gmv,
                "name": "问数实付销售额",
                "source_id": ds_dw.id,
                "table_name": "dws_store_daily",
                "sql_expression": "SUM(paid_gmv)",
                "date_column": "stat_date",
                "dimensions": dims,
                "status": "enabled",
            },
        )
        await create_metric(
            db,
            {
                "key": k_uv,
                "name": "问数访客数",
                "source_id": ds_dw.id,
                "table_name": "dws_store_daily",
                "sql_expression": "SUM(uv)",
                "date_column": "stat_date",
                "dimensions": dims,
                "status": "enabled",
            },
        )
        await create_metric(
            db,
            {
                "key": k_cvr,
                "name": "问数转化率",
                "source_id": ds_dw.id,
                "table_name": "dws_store_daily",
                "sql_expression": "ROUND(SUM(paid_orders) * 1.0 / NULLIF(SUM(uv), 0), 6)",
                "date_column": "stat_date",
                "dimensions": dims,
                "status": "enabled",
            },
        )
        await create_metric(
            db,
            {
                "key": k_aov,
                "name": "问数客单价",
                "source_id": ds_dw.id,
                "table_name": "dws_store_daily",
                "sql_expression": "ROUND(SUM(paid_gmv) * 1.0 / NULLIF(SUM(paid_orders), 0), 6)",
                "date_column": "stat_date",
                "dimensions": dims,
                "status": "enabled",
            },
        )

        wh_members = [
            {"value": "WH_SZ_02", "label": "深圳二仓", "aliases": ["WH_SZ_02", "SZ-WH-02"], "source_codes": {dw_name: "WH_SZ_02", ops_name: "SZ-WH-02"}},
        ]
        ex_wh = await get_entity_by_key(db, "warehouse")
        if ex_wh is None:
            await create_entity(db, {"key": "warehouse", "label": "履约仓", "value_kind": "id", "members": wh_members})
        else:
            await update_entity(db, ex_wh.id, {"members": wh_members})

        trend_sql, _ = compile_metric_sql(m_gmv, source=ds_dw, group_by_date=True, time_grain="day", limit=30)
        await db.commit()
        dw_id, ops_id = ds_dw.id, ds_ops.id

    # 模拟一轮已完成的「问数据」趋势查询（落有真实 Run 与 query_snapshot）
    init_run_id = uuid.uuid4().hex
    t_ctx = HarnessToolContext(
        session_id="chat_conv_init",
        turn_id="turn_init",
        run_id=init_run_id,
        mode="explore",
        config=HarnessConfig(),
    )
    await execute_and_record_query(t_ctx, datasource_name=dw_name, sql=trend_sql, direct_metric_key=k_gmv)
    await persist_and_seal_harness_run(
        run_id=init_run_id,
        session_id="chat_conv_init",
        turn_id="turn_init",
        title="问数据趋势查询",
        mode="explore",
        question="查看近12日问数实付销售额趋势",
        raw_answer="趋势已查出。",
        compiled_markdown="趋势已查出。",
        report_doc={"blocks": [], "stats": {}},
        tier="formal",
        evidence_catalog=t_ctx.evidence_catalog,
        diagnostics=[],
        caliber_matches={},
    )

    async with SessionLocal() as db:
        conv = Conversation(title="问数据归因融合测试", kind="chat")
        db.add(conv)
        await db.flush()
        turn = ConversationTurn(
            conversation_id=conv.id,
            seq=1,
            question="查看近12日问数实付销售额趋势",
            answer="趋势已查出。",
            run_id=init_run_id,
            status="done",
            meta={"depth": "fast", "runId": init_run_id, "grounding": {"metrics": [{"key": k_gmv, "name": "问数实付销售额"}]}},
        )
        db.add(turn)
        await db.commit()
        turn_id = turn.id

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        # 1. 「数据 → 业务本体」调用 /api/ontology/discover-topology 生成待确认候选拓扑
        disc_r = await http.post(
            "/api/ontology/discover-topology",
            json={"source_ids": [dw_id, ops_id], "use_llm": False},
        )
        assert disc_r.status_code == 200, disc_r.text
        assert disc_r.json()["relations_changed"] >= 1

        # 2. 「问数据」轮次自动识别 L0 异动提示与全局待确认拓扑数
        ctx_r = await http.get(f"/api/chat/turns/{turn_id}/attribution-context")
        assert ctx_r.status_code == 200, ctx_r.text
        ctx_data = ctx_r.json()
        assert ctx_data["has_queries"] is True
        assert ctx_data["anomaly_hint"] is not None and ctx_data["anomaly_hint"]["is_anomaly"] is True
        assert ctx_data["pending_topology"]["total"] >= 3

        # 3A. 默认归因严格遵守已确认边界（allow_proposed=False），不擅自穿透未确认候选
        attr_gov_r = await http.post(f"/api/chat/turns/{turn_id}/attribute", json={"allow_proposed": False})
        assert attr_gov_r.status_code == 200, attr_gov_r.text
        attr_gov = attr_gov_r.json()
        assert attr_gov["attribution_tree"]["used_unconfirmed_topology"] is False
        assert attr_gov["attribution_run_id"]

        # 3B. 点击「仅本轮带未确认标记临时试探」（allow_proposed=True）可预览候选拓扑线索，且不篡改全局本体状态
        attr_exp_r = await http.post(f"/api/chat/turns/{turn_id}/attribute", json={"allow_proposed": True})
        assert attr_exp_r.status_code == 200, attr_exp_r.text
        attr_exp = attr_exp_r.json()
        assert attr_exp["attribution_tree"]["used_unconfirmed_topology"] is True
        assert attr_exp["pending_topology"]["total"] >= 3  # 全局仍保持 proposed 未被偷改

        # 4. 轮次底部事后「双盲复算」与「反方审稿」均生成可落入「记录（/runs）」的标准封存 Run
        for audit_kind in ("blind_recompute", "adversary"):
            aud_r = await http.post(f"/api/chat/turns/{turn_id}/audit", json={"kind": audit_kind})
            assert aud_r.status_code == 200, aud_r.text
            aud_run_id = aud_r.json()["audit"]["run_id"]
            async with SessionLocal() as db:
                r_obj = await db.get(Run, aud_run_id)
                assert r_obj is not None and bool(r_obj.manifest_hash)

        # 5. 轮次底部「固化为受管工作流」生成通过 G1–G5 门禁的工作流并指向「编排（/studio/:id）」
        sol_r = await http.post(f"/api/chat/turns/{turn_id}/solidify", json={"name": f"问数据固化流_{sfx}"})
        assert sol_r.status_code == 200, sol_r.text
        sol_wf = sol_r.json()["workflow"]
        assert sol_wf["lint_valid"] is True
        assert sol_wf["studio_path"] == f"/studio/{sol_wf['workflow_id']}"


