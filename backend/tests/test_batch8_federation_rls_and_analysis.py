"""第八批（Batch 8）：跨源列式联邦引擎、AST 级 RLS 行级安全、脏表格/API 连接器与多维归因/留存/漏斗/预测/Goal-Seek 回归测试。

覆盖：
1. `data/rls.py` + `data/engine.py`：AST 级声明式行级权限（穿透 CTE / JOIN / 子查询、默认 `1 = 0` 拒绝泄露、管理员豁免与 `run_query` 实库拦截）；
2. `data/federated.py` + `tools/builtin/federated.py`：跨源联邦查询（突破旧 1,000 行内存限制、多数据源 JOIN 与敏感列/派生别名脱敏）；
3. `api/datasources.py` + `capabilities/sync.py` + `data/tabular.py` + `data/recipe_parsers.py`：脱敏样例预览 `/sample`、枚举码值推断 `/infer-codes`、分页 API 增量幂等 Upsert 与 SSRF 拦截、脏数值智能清洗与 `year_month`/`quarter` 交叉表轴解析；
4. `analysis/{holidays_cn,rca,cohort,funnel,forecast}.py`：中国法定节假日/调休/大促日历、多维 Adtributor 根因定位与剪枝、同期群留存与 NDR 扩张、漏斗瓶颈双比例统计检验、零样本季节性区间预测与月度目标流速 Pacing，以及全部算子 `recompute` 逐字段一致性；
5. `api/whatif.py`：多级口径卡 DAG 级联推演（`cascaded_cards`）与单卡/跨卡逆向目标求解（`POST /api/runs/{id}/whatif/goal-seek`）。
"""
from __future__ import annotations

import asyncio
from datetime import date
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import uuid

from httpx import ASGITransport, AsyncClient
import pytest

from app.analysis import holidays_cn
from app.capabilities.sync import UnsafeUrlError, sync_paginated_api_to_sqlite
from app.data.engine import run_query
from app.data.federated import FederatedEngine, FederatedTable
from app.data.recipe_parsers import parse_axis_cell
from app.data.rls import apply_rls
from app.data.tabular import load_into, parse_formatted_number
from app.db.base import SessionLocal
from app.db.models import DataSource, Run
from app.engine.runner import run_manager
from app.main import app
from app.tools.registry import ToolContext, Versions, build_tools
from tests.analysis_samples import analyze, snap


async def test_ast_rls_rewrites_cte_join_subqueries_and_enforces_in_run_query(tmp_path: Path):
    db_file = tmp_path / "rls_orders.sqlite"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE orders (id INT, region TEXT, amount REAL)")
        conn.execute("CREATE TABLE customers (id INT, region TEXT, tier TEXT)")
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [(1, "华东", 100.0), (2, "华南", 250.0), (3, "华北", 400.0)],
        )
        conn.executemany(
            "INSERT INTO customers VALUES (?, ?, ?)",
            [(1, "华东", "VIP"), (2, "华南", "VIP"), (3, "华北", "STD")],
        )
        conn.commit()

    ds = DataSource(
        id=f"ds-rls-{uuid.uuid4().hex[:8]}",
        name=f"rls_sales_{uuid.uuid4().hex[:6]}",
        kind="sqlite",
        database=str(db_file),
        options={
            "rls_policies": [
                {
                    "table": "*",
                    "column": "region",
                    "user_map": {"alice": ["华东"]},
                    "group_map": {"south_team": ["华南"]},
                }
            ]
        },
        enabled=True,
    )

    # 1. CTE + JOIN + 子查询均不能绕过 AST 改写
    complex_sql = """
    WITH regional_orders AS (
        SELECT id, region, amount FROM orders
    )
    SELECT ro.region, SUM(ro.amount) AS total
    FROM regional_orders ro
    JOIN (SELECT id, region FROM customers) c ON ro.id = c.id
    GROUP BY ro.region
    """
    alice = SimpleNamespace(username="alice", role="user", groups=())
    rewritten_alice = apply_rls(complex_sql, ds, principal=alice)
    assert "'华东'" in rewritten_alice

    res_alice = await run_query(ds, complex_sql, principal=alice)
    assert res_alice.rows == [["华东", 100.0]]

    # 2. 用户组叠加授权（alice + south_team -> 华东 + 华南）
    alice_south = SimpleNamespace(username="alice", role="user", groups=("south_team",))
    res_both = await run_query(ds, "SELECT region, amount FROM orders ORDER BY id", principal=alice_south)
    assert res_both.rows == [["华东", 100.0], ["华南", 250.0]]

    # 3. 未命中任何授权值的普通用户注入 1 = 0 默认拒绝泄露
    stranger = SimpleNamespace(username="mallory", role="user", groups=())
    res_empty = await run_query(ds, "SELECT * FROM orders", principal=stranger)
    assert res_empty.rows == []

    # 4. admin 默认豁免 RLS
    admin = SimpleNamespace(username="root", role="admin", groups=())
    res_admin = await run_query(ds, "SELECT COUNT(*) FROM orders", principal=admin)
    assert res_admin.rows == [[3]]


async def test_federated_engine_large_join_and_builtin_tool_masking(tmp_path: Path):
    # 1. FederatedEngine 支持超过旧 1,000 行上限的跨表关联聚合
    left_rows = [[i, f"cust_{i % 50}", float(i * 10)] for i in range(1, 2501)]
    right_rows = [[f"cust_{k}", "VIP" if k % 2 == 0 else "STD"] for k in range(50)]
    eng = FederatedEngine()
    out = eng.execute(
        [
            FederatedTable(alias="orders_stream", columns=["order_id", "cust_id", "amt"], rows=left_rows),
            FederatedTable(alias="crm_tiers", columns=["cust_id", "tier"], rows=right_rows),
        ],
        """
        SELECT c.tier, COUNT(*) AS cnt, SUM(o.amt) AS total_amt
        FROM orders_stream o
        JOIN crm_tiers c ON o.cust_id = c.cust_id
        GROUP BY c.tier
        ORDER BY c.tier
        """,
    )
    assert out.rows[0][0] == "STD" and int(out.rows[0][1]) == 1250
    assert out.rows[1][0] == "VIP" and int(out.rows[1][1]) == 1250

    # 2. db_federated_query 内置工具跨两个真实 SQLite 数据源 JOIN 并对敏感列及别名派生列脱敏
    db_a = tmp_path / "fed_erp.sqlite"
    db_b = tmp_path / "fed_crm.sqlite"
    with sqlite3.connect(db_a) as conn:
        conn.execute("CREATE TABLE t_orders (uid INT, gmv REAL)")
        conn.executemany("INSERT INTO t_orders VALUES (?, ?)", [(1, 300.0), (2, 700.0)])
        conn.commit()
    with sqlite3.connect(db_b) as conn:
        conn.execute("CREATE TABLE t_users (uid INT, city TEXT, phone TEXT)")
        conn.executemany(
            "INSERT INTO t_users VALUES (?, ?, ?)",
            [(1, "上海", "13800001111"), (2, "杭州", "13900002222")],
        )
        conn.commit()

    ds_erp_name = f"erp_{uuid.uuid4().hex[:6]}"
    ds_crm_name = f"crm_{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as session:
        session.add_all(
            [
                DataSource(
                    id=f"ds-{uuid.uuid4().hex[:8]}",
                    name=ds_erp_name,
                    kind="sqlite",
                    database=str(db_a),
                    enabled=True,
                ),
                DataSource(
                    id=f"ds-{uuid.uuid4().hex[:8]}",
                    name=ds_crm_name,
                    kind="sqlite",
                    database=str(db_b),
                    options={"mask_columns": ["phone"]},
                    enabled=True,
                ),
            ]
        )
        await session.commit()

        ctx = ToolContext(started_by="tester", data_versions=Versions.CURRENT, mask_results=True)
        tools = await build_tools(["db_federated_query"], ctx)
        assert len(tools) == 1
        raw_res = await tools[0].ainvoke(
            {
                "inputs": [
                    {"alias": "o", "datasource": ds_erp_name, "sql": "SELECT uid, gmv FROM t_orders"},
                    {"alias": "u", "datasource": ds_crm_name, "sql": "SELECT uid, city, phone AS mobile_alias FROM t_users"},
                ],
                "join_sql": "SELECT u.city, o.gmv, u.mobile_alias FROM o JOIN u ON o.uid = u.uid ORDER BY o.uid",
            }
        )
    parsed = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
    assert parsed["rows"][0][0] == "上海" and float(parsed["rows"][0][1]) == pytest.approx(300.0)
    assert parsed["rows"][0][2] == "***", "跨库联邦查询中的敏感遮罩派生列必须被统一打码"


async def test_dirty_tabular_cleaning_crosstab_axes_sample_infer_codes_and_api_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1. 脏数值智能清洗：货币、千分位、百分比、中文万/亿；手机号与前导零编码严格保留文本
    assert parse_formatted_number("¥12,300.50") == pytest.approx(12300.5)
    assert parse_formatted_number("15.6%") == pytest.approx(0.156)
    assert parse_formatted_number("35万") == pytest.approx(350000.0)
    assert parse_formatted_number("1.2亿元") == pytest.approx(120000000.0)
    assert parse_formatted_number("0042") is None
    assert parse_formatted_number("13812345678") is None

    csv_bytes = (
        "store_code,pay_status,amount\n"
        '001,PAID,"¥1,200.00"\n'
        '002,REFUND,"¥300.50"\n'
        '003,PENDING,"¥500.00"\n'
        '004,PAID,"¥800.00"\n'
        '005,PAID,"¥1,000.00"\n'
        '006,PAID,"¥2,000.00"\n'
    ).encode("utf-8")
    loaded_db = tmp_path / "loaded_dirty.sqlite"
    load_into(str(loaded_db), csv_bytes, "dirty_sales.csv", clean_formatted_numbers=True)
    with sqlite3.connect(loaded_db) as conn:
        vals = [r[0] for r in conn.execute('SELECT "amount" FROM "dirty_sales" ORDER BY rowid').fetchall()]
        codes = [r[0] for r in conn.execute('SELECT "store_code" FROM "dirty_sales" ORDER BY rowid').fetchall()]
    assert vals[0] == pytest.approx(1200.0) and vals[1] == pytest.approx(300.5)
    assert codes[0] == "001"

    # 2. 交叉表 year_month 与 quarter 横轴解析
    assert parse_axis_cell("2026年03月", "year_month") is not None
    assert parse_axis_cell("2026-Q4", "quarter") is not None
    assert parse_axis_cell("第2季度", "quarter") is not None

    # 3. 数据源 /sample 脱敏预览与 /infer-codes 码值中文推断
    ds_id = f"ds-cat-{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as session:
        session.add(
            DataSource(
                id=ds_id,
                name=f"cat_src_{uuid.uuid4().hex[:6]}",
                kind="sqlite",
                database=str(loaded_db),
                options={"mask_columns": ["store_code"]},
                schema_cache={
                    "tables": {
                        "dirty_sales": {
                            "columns": [
                                {"name": "store_code", "type": "TEXT"},
                                {"name": "pay_status", "type": "TEXT"},
                                {"name": "amount", "type": "REAL"},
                            ]
                        }
                    }
                },
                enabled=True,
            )
        )
        await session.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        samp = await client.get(f"/api/datasources/{ds_id}/tables/dirty_sales/sample?limit=3")
        assert samp.status_code == 200, samp.text
        s_body = samp.json()
        assert len(s_body["rows"]) == 3
        sc_idx = s_body["columns"].index("store_code")
        assert all(r[sc_idx] == "***" for r in s_body["rows"])

        inf = await client.post(f"/api/datasources/{ds_id}/tables/dirty_sales/columns/pay_status/infer-codes")
        assert inf.status_code == 200, inf.text
        code_map = {item["value"]: item["label"] for item in inf.json()["codes"]}
        assert "PAID" in code_map and code_map["PAID"]

    # 4. 分页 API 连接器：SSRF 拒绝内网地址 + 飞书多维表 cursor 翻页幂等 Upsert
    sync_db = tmp_path / "api_sync.sqlite"
    with pytest.raises(UnsafeUrlError):
        await sync_paginated_api_to_sqlite(str(sync_db), "http://127.0.0.1:8080/internal")

    pages = {
        "": {
            "data": {
                "items": [
                    {"record_id": "rec_1", "fields": {"title": "门店A", "updated_at": "2026-10-01"}},
                    {"record_id": "rec_2", "fields": {"title": "门店B", "updated_at": "2026-10-02"}},
                ],
                "has_more": True,
                "page_token": "tok_2",
            }
        },
        "tok_2": {
            "data": {
                "items": [
                    {"record_id": "rec_2", "fields": {"title": "门店B-已更新", "updated_at": "2026-10-05"}},
                    {"record_id": "rec_3", "fields": {"title": "门店C", "updated_at": "2026-10-06"}},
                ],
                "has_more": False,
                "page_token": "",
            }
        },
    }

    async def fake_safe_request(method: str, url: str, **kwargs):
        params = kwargs.get("params") or {}
        token = str(params.get("page_token") or "")
        payload = pages.get(token, {"data": {"items": [], "has_more": False}})
        return httpx.Response(200, json=payload)

    import httpx

    monkeypatch.setattr("app.capabilities.sync.safe_request", fake_safe_request)
    sync_out = await sync_paginated_api_to_sqlite(
        str(sync_db),
        "https://open.feishu.example/bitable/records",
        table_name="feishu_stores",
        pagination={"mode": "cursor", "cursor_param": "page_token", "next_cursor_pointer": "/data/page_token", "has_more_pointer": "/data/has_more"},
        pk_column="record_id",
        watermark_column="updated_at",
    )
    assert sync_out["table"] == "feishu_stores" and sync_out["total_rows"] == 3
    with sqlite3.connect(sync_db) as conn:
        rows = conn.execute('SELECT "record_id", "title" FROM "feishu_stores" ORDER BY "record_id"').fetchall()
    assert rows == [("rec_1", "门店A"), ("rec_2", "门店B-已更新"), ("rec_3", "门店C")]


async def test_business_analytics_rca_cohort_funnel_forecast_and_recompute():
    # 1. 中国法定节假日、调休补班与 618/双11 大促日历
    assert holidays_cn.day_kind(date(2026, 10, 1)) == "holiday"
    assert holidays_cn.promo_tag(date(2026, 11, 11)) is not None

    # 2. 多维交叉根因定位 (rca)：唯独 (华东 × 线上 × 数码) 从 500 暴跌至 100（analyze 内部同步校验 recompute 逐字段一致）
    rca_snap = snap(
        "Q_RCA",
        "SELECT period, region, channel, category, SUM(gmv) AS gmv FROM sales GROUP BY 1,2,3,4",
        ["period", "region", "channel", "category", "gmv"],
        [
            ["2026-09", "华东", "线上", "数码", 500],
            ["2026-10", "华东", "线上", "数码", 100],
            ["2026-09", "华东", "线上", "服饰", 300],
            ["2026-10", "华东", "线上", "服饰", 300],
            ["2026-09", "华东", "线下", "数码", 300],
            ["2026-10", "华东", "线下", "数码", 300],
            ["2026-09", "华南", "线上", "数码", 400],
            ["2026-10", "华南", "线上", "数码", 400],
        ],
    )
    rca_res = await analyze(
        "rca",
        snaps=[rca_snap],
        query="Q_RCA",
        period="period",
        base="2026-09",
        target="2026-10",
        measure="gmv",
        dimensions=["region", "channel", "category"],
    )
    assert rca_res["verdict"]["code"] in ("localized", "concentrated")

    # 3. 同期群留存与净金额留存 (cohort)：NDR > 100% 识别老客增购扩张
    cohort_snap = snap(
        "Q_COH",
        "SELECT cohort_month, age, users, rev FROM cohort_stats",
        ["cohort_month", "age", "users", "rev"],
        [
            ["2026-01", 0, 100, 10000],
            ["2026-01", 1, 85, 11500],
            ["2026-01", 2, 80, 12500],
            ["2026-02", 0, 120, 12000],
            ["2026-02", 1, 102, 13800],
        ],
    )
    cohort_res = await analyze(
        "cohort",
        snaps=[cohort_snap],
        query="Q_COH",
        cohort="cohort_month",
        age="age",
        users="users",
        revenue="rev",
    )
    assert cohort_res["verdict"]["code"] == "expansion"

    # 4. 转化漏斗与分组瓶颈显著性检验 (funnel)
    funnel_snap = snap(
        "Q_FUN",
        "SELECT step, os, uv FROM funnel_events",
        ["step", "os", "uv"],
        [
            ["浏览商品", "iOS", 1000],
            ["加入购物车", "iOS", 600],
            ["完成支付", "iOS", 480],
            ["浏览商品", "Android", 1000],
            ["加入购物车", "Android", 590],
            ["完成支付", "Android", 150],
        ],
    )
    funnel_res = await analyze(
        "funnel",
        snaps=[funnel_snap],
        query="Q_FUN",
        step="step",
        measure="uv",
        segment="os",
        steps=["浏览商品", "加入购物车", "完成支付"],
    )
    assert funnel_res["verdict"]["code"] == "segment_bottleneck"

    # 5. 季节性区间预测 (forecast) 与月度目标达成流速 (pacing)
    fc_rows = [[f"2026-09-{d:02d}", 100 + (d % 7) * 15 + d * 2] for d in range(1, 29)]
    fc_snap = snap("Q_FC", "SELECT dt, orders FROM daily_orders", ["dt", "orders"], fc_rows)
    fc_res = await analyze(
        "forecast",
        "forecast",
        snaps=[fc_snap],
        today=date(2026, 9, 29),
        query="Q_FC",
        period="dt",
        measure="orders",
        horizon=5,
    )
    assert fc_res["table"] is not None and len(fc_res["table"]["rows"]) == 5

    pace_rows = [[f"2026-10-{d:02d}", 10.0] for d in range(1, 16)]
    pace_snap = snap("Q_PACE", "SELECT dt, gmv FROM daily_gmv", ["dt", "gmv"], pace_rows)
    pace_res = await analyze(
        "forecast",
        "pacing",
        snaps=[pace_snap],
        today=date(2026, 10, 16),
        query="Q_PACE",
        period="dt",
        measure="gmv",
        target_value=500.0,
    )
    assert pace_res["verdict"]["code"] == "at_risk"


async def test_cascading_whatif_and_goal_seek_solver_across_caliber_dag():
    await run_manager.setup()
    try:
        graph = {
            "nodes": [
                {"id": "in1", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "入参", "config": {}}},
                {
                    "id": "c_rev",
                    "type": "metrics",
                    "position": {"x": 200, "y": 0},
                    "data": {
                        "label": "营收卡",
                        "config": {
                            "caliber": "营收核算",
                            "caliber_version": "v1",
                            "metrics": [
                                {
                                    "id": "gmv",
                                    "name": "总成交额",
                                    "unit": "元",
                                    "decimals": 2,
                                    "format": "thousands",
                                    "expression": "input.traffic * input.conv_rate * input.price",
                                }
                            ],
                        },
                    },
                },
                {
                    "id": "c_profit",
                    "type": "metrics",
                    "position": {"x": 400, "y": 0},
                    "data": {
                        "label": "利润卡",
                        "config": {
                            "caliber": "利润核算",
                            "caliber_version": "v1",
                            "metrics": [
                                {
                                    "id": "net_profit",
                                    "name": "净利润",
                                    "unit": "元",
                                    "decimals": 2,
                                    "format": "thousands",
                                    "expression": "nodes.c_rev.metrics[0].value * 0.6 - input.fixed_cost",
                                }
                            ],
                        },
                    },
                },
                {
                    "id": "out1",
                    "type": "output",
                    "position": {"x": 600, "y": 0},
                    "data": {
                        "label": "输出",
                        "config": {"fields": [{"name": "净利润", "value": "{{ nodes.c_profit.metrics[0].rendered }}"}]},
                    },
                },
            ],
            "edges": [
                {"source": "in1", "target": "c_rev"},
                {"source": "c_rev", "target": "c_profit"},
                {"source": "c_profit", "target": "out1"},
            ],
        }

        started_run = await run_manager.start(
            graph=graph,
            input_payload={"traffic": 1000.0, "conv_rate": 0.05, "price": 200.0, "fixed_cost": 4000.0},
        )
        run_id = started_run.id
        for _ in range(200):
            await asyncio.sleep(0.05)
            async with SessionLocal() as session:
                row = await session.get(Run, run_id)
            if row and row.status in ("succeeded", "failed") and row.manifest_seq is not None:
                break
        assert row is not None and row.status == "succeeded", getattr(row, "error", None)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. 多级口径卡正向级联推演：把 input.traffic 从 1000 调为 1500 -> gmv=15000 -> 下游 c_profit.net_profit 自动重算为 5000
            wf_resp = await client.post(
                f"/api/runs/{run_id}/evidence/whatif",
                json={"card": "c_rev", "overrides": {"inputs": {"input.traffic": 1500.0}}},
            )
            assert wf_resp.status_code == 200, wf_resp.text
            wf_body = wf_resp.json()
            root_by_id = {m["id"]: m for m in wf_body["metrics"]}
            assert root_by_id["gmv"]["new"] == pytest.approx(15000.0)
            cascaded = {c["card"]["node_id"]: c for c in wf_body.get("cascaded_cards", [])}
            assert "c_profit" in cascaded
            down_by_id = {m["id"]: m for m in cascaded["c_profit"]["metrics"]}
            assert down_by_id["net_profit"]["new"] == pytest.approx(5000.0)

            # 2. 跨卡逆向 Goal-Seek：要让下游 c_profit 的 net_profit 达到 8000 元，反推上游 c_rev 的 input.traffic 需达到 2000
            gs_resp = await client.post(
                f"/api/runs/{run_id}/whatif/goal-seek",
                json={
                    "card": "c_profit",
                    "target_metric": "net_profit",
                    "target_value": 8000.0,
                    "variable_card": "c_rev",
                    "variable_path": "input.traffic",
                    "lower_bound": 500.0,
                    "upper_bound": 5000.0,
                },
            )
            assert gs_resp.status_code == 200, gs_resp.text
            gs_body = gs_resp.json()
            assert gs_body["status"] == "converged"
            assert gs_body["solved_value"] == pytest.approx(2000.0, abs=1e-2)
            assert gs_body["achieved_value"] == pytest.approx(8000.0, abs=1e-2)
    finally:
        await run_manager.shutdown()
