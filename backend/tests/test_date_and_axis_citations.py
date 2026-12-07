"""防止非关键时间/坐标维度（如 `hour`、`stat_date`）与简写日期区间（如 `2026-11-01 至 11-10`、`11-09`、`14 时`）
被误拆或过度回绑，同时确保真实编造数字、负数、数量区间和伪造字段名照常拦截。
"""
from __future__ import annotations

from app.chat.direct_evidence import collect_fast_allow_numbers, normalize_and_bind_fast_citations
from app.engine.evidence import build_catalog, compose_doc, verify_doc
from app.engine.issuance import extract_numbers


def _make_catalog_and_loader(
    snapshots: dict[str, dict],
    *,
    schema_tables: dict[str, list[str]] | None = None,
):
    ledger: list[dict] = []
    if schema_tables:
        ledger.append(
            {
                "kind": "schema",
                "node_id": "agent1",
                "exec": 1,
                "artifact": "art_schema_1",
                "source": "park",
                "tables": schema_tables,
            }
        )
    for idx, (art_id, snap) in enumerate(snapshots.items(), start=1):
        if art_id == "art_schema_1":
            continue
        ledger.append(
            {
                "kind": "query",
                "node_id": "agent1",
                "exec": 1,
                "artifact": art_id,
                "via": f"{idx:064x}",
                "call_id": f"call_{idx}",
                "tool": "db_query__park",
                "source": "park",
                "columns": snap["columns"],
                "rows": len(snap["rows"]),
                "truncated": False,
                **(
                    {"schema_artifact": "art_schema_1", "tables": list(schema_tables.keys())}
                    if schema_tables
                    else {}
                ),
            }
        )
    cat = build_catalog(nodes={}, ledger=ledger, inputs={"question": "客流明细与变化原因"}, loader=snapshots.get)
    return cat, snapshots.get


def test_turn2_shorthand_date_ranges_and_clock_hours_no_false_uncited_or_axis_bind():
    """复现 `2026-11-01 至 11-10`、`2026-11-09/10`、`14 时`、`13–17 时`、`0–2 时`：
    绝不能把 `11-10` 拆成 `[[v:Q2.r11.hour]]-10` 导致 `-10` 误报无证据，正文整点时刻也不回绑 `hour` 列。
    """
    snap_q1 = {
        "columns": ["stat_date", "enter_cnt", "rows_cnt", "hours"],
        "column_types": {
            "stat_date": "text",
            "enter_cnt": "number",
            "rows_cnt": "number",
            "hours": "number",
        },
        "rows": [
            ["2026-11-04", 12511, 349, 24],
            ["2026-11-05", 20815, 385, 24],
            ["2026-11-06", 23563, 385, 24],
            ["2026-11-07", 36136, 384, 24],
            ["2026-11-08", 13826, 366, 24],
            ["2026-11-09", 14787, 370, 24],
            ["2026-11-10", 18516, 372, 24],
        ],
        "row_count": 7,
        "truncated": False,
        "sql": "SELECT stat_date, SUM(cnt) AS enter_cnt, COUNT(*) AS rows_cnt, COUNT(DISTINCT hour) AS hours FROM footfall_area_hourly GROUP BY stat_date",
    }
    snap_q2 = {
        "columns": ["hour", "h07", "h08"],
        "column_types": {"hour": "number", "h07": "number", "h08": "number"},
        "rows": [
            [h, 59 if h == 0 else (18 if h == 1 else (28 if h == 2 else (3510 if h == 13 else (4184 if h == 15 else 200 + h)))),
             147 if h == 0 else (89 if h == 1 else (76 if h == 2 else (1346 if h == 13 else (1366 if h == 14 else 100 + h))))]
            for h in range(24)
        ],
        "row_count": 24,
        "truncated": False,
        "sql": "SELECT hour, h07, h08 FROM hourly_cmp ORDER BY hour",
    }
    snap_q3 = {
        "columns": ["cur_cnt", "prev_cnt", "diff", "dod_pct", "ratio_pct"],
        "column_types": {
            "cur_cnt": "number",
            "prev_cnt": "number",
            "diff": "number",
            "dod_pct": "number",
            "ratio_pct": "number",
        },
        "rows": [[13826, 36136, -22310, -61.7, 38.3]],
        "row_count": 1,
        "truncated": False,
        "sql": "SELECT 13826 AS cur_cnt, 36136 AS prev_cnt, -22310 AS diff, -61.7 AS dod_pct, 38.3 AS ratio_pct",
    }
    cat, loader = _make_catalog_and_loader(
        {"art_q1": snap_q1, "art_q2": snap_q2, "art_q3": snap_q3},
        schema_tables={
            "footfall_area_hourly": ["stat_date", "hour", "event_type", "cnt"],
            "footfall_daily_audit": ["stat_date", "action"],
            "festival_activity": ["stat_date", "activity_name"],
            "festival": ["stat_date", "festival_name"],
        },
    )

    raw = (
        "### 一、核心数字与环比\n"
        "- 2026-11-08 进场客流 **[[v:Q3.r0.cur_cnt]] 人次**；2026-11-07 为 **[[v:Q3.r0.prev_cnt]] 人次**\n"
        "- 变化量 **[[v:Q3.r0.diff]] 人次**，环比 **[[v:Q3.r0.dod_pct]]%**（仅为前一天的 **[[v:Q3.r0.ratio_pct]]%**）\n"
        "- 当天覆盖完整 **24 个整点小时**，无整点缺档（明细见 `hours`=24 列）\n\n"
        "> 2026-11-07（周六）是这一周的绝对峰值（36,136），2026-11-08（周日）回落后，"
        "与 2026-11-09/10 的 1.48 万、1.85 万处于同一量级。\n\n"
        "关键时段：\n"
        "- 2026-11-08 峰值小时为 **14 时 [[v:Q2.r14.h08]] 人次**；2026-11-07 峰值小时为 **15 时 [[v:Q2.r15.h07]] 人次**，峰值时点前移 1 小时\n"
        "- 午后 13–17 时，2026-11-08 出现明显回落\n"
        "- 凌晨 0–2 时反而高于前一日：0 时 [[v:Q2.r0.h08]] 人次对 [[v:Q2.r0.h07]] 人次，1 时 [[v:Q2.r1.h08]] 人次对 [[v:Q2.r1.h07]] 人次，2 时 [[v:Q2.r2.h08]] 人次对 [[v:Q2.r2.h07]] 人次\n\n"
        "### 二、变化原因核查\n"
        "1. 当日及 2026-11-01 至 11-10 区间内，`footfall_daily_audit` 未返回记录。\n"
        "2. `festival_activity` 在 2026-11-01 至 11-10 未返回记录；`festival` 只有日序条目（`festival_name` 为空）。\n"
        "3. 13–20 时各时段普遍大幅回落。"
    )

    prepared = normalize_and_bind_fast_citations(raw, cat, loader=loader)
    assert ".hour]]" not in prepared
    assert "2026-11-01 至 11-10" in prepared
    assert "2026-11-09/10" in prepared
    assert "[[v:Q1.r5.enter_cnt|万]]" in prepared
    assert "[[v:Q1.r6.enter_cnt|万]]" in prepared

    allow = collect_fast_allow_numbers(prepared, cat, question="只看「2026-11-08」的明细与变化原因", loader=loader)
    doc = compose_doc(prepared, cat, allow_numbers=allow, entities=True, loader=loader)
    assert doc["violations"] == [], doc["violations"]
    assert verify_doc(doc, cat, allow_numbers=allow, entities=True, loader=loader)["ok"] is True


def test_turn1_standalone_mm_dd_markdown_headers_and_device_ids():
    """复现独立月-日简写（`11-09`、`11-12 vs 11-11`）、Markdown 表头（`| 时段 | 11-12 | 11-11 |`）、
    整点（`09–18 点`、`19 点`）与连字符区域/设备号（`JCK-001-1362`、`cam-001-172-17-10-130`）。
    """
    snap_q1 = {
        "columns": ["stat_date", "cnt", "hours_cnt"],
        "column_types": {"stat_date": "text", "cnt": "number", "hours_cnt": "number"},
        "rows": [
            ["2026-11-09", 1708, 17],
            ["2026-11-10", 2619, 18],
            ["2026-11-11", 2815, 18],
            ["2026-11-12", 2466, 20],
        ],
        "row_count": 4,
        "truncated": False,
        "sql": "SELECT stat_date, SUM(cnt) AS cnt, COUNT(DISTINCT hour) AS hours_cnt FROM footfall_area_hourly GROUP BY stat_date",
    }
    snap_q2 = {
        "columns": ["hour", "cnt_1112", "cnt_1111", "diff"],
        "column_types": {"hour": "number", "cnt_1112": "number", "cnt_1111": "number", "diff": "number"},
        "rows": [
            [7, 1, 4, -3],
            [11, 198, 251, -53],
            [12, 357, 337, 20],
            [19, 95, 149, -54],
            [23, 2, 5, -3],
        ],
        "row_count": 5,
        "truncated": False,
        "sql": "SELECT hour, cnt_1112, cnt_1111, diff FROM hourly_detail",
    }
    snap_q3 = {
        "columns": ["camera_id", "area_id", "cnt"],
        "column_types": {"camera_id": "text", "area_id": "text", "cnt": "number"},
        "rows": [
            ["cam-001-172-17-10-130", "JKL42-43", 144],
            ["cam-001-172-17-10-136", "JCK-001-1362", 1741],
        ],
        "row_count": 2,
        "truncated": False,
        "sql": "SELECT camera_id, area_id, cnt FROM area_detail",
    }
    cat, loader = _make_catalog_and_loader({"art_t1_q1": snap_q1, "art_t1_q2": snap_q2, "art_t1_q3": snap_q3})

    raw = (
        "### 一、逐小时明细（11-12 vs 11-11）\n"
        "| 时段 | 11-12 | 11-11 | 变化 |\n"
        "|---|---|---|---|\n"
        "| 白天 09–18 点 | 2,466 | 2,815 | 减少 |\n\n"
        "- 19 点 95 vs 149（少 -54），晚间 19–23 点明显回落。\n"
        "- 区域 JCK-001-1362、JKL42-43 与摄像头 cam-001-172-17-10-130 采集正常。\n"
        "- 近几日客流：11-09 1,708、11-10 2,619、11-11 2,815、11-12 2,466 人次。\n"
    )

    prepared = normalize_and_bind_fast_citations(raw, cat, loader=loader)
    assert ".hour]]" not in prepared
    assert "| 时段 | 11-12 | 11-11 | 变化 |" in prepared
    assert "11-09 [[v:Q1.r0.cnt]]" in prepared
    assert "11-10 [[v:Q1.r1.cnt]]" in prepared
    assert "11-11 [[v:Q1.r2.cnt]]" in prepared
    assert "11-12 [[v:Q1.r3.cnt]]" in prepared

    allow = collect_fast_allow_numbers(prepared, cat, question="只看「2026-11-12」的明细与变化原因", loader=loader)
    doc = compose_doc(prepared, cat, allow_numbers=allow, loader=loader)
    assert doc["violations"] == [], doc["violations"]


def test_turn0_value_backticks_demoted_while_real_tables_linked_and_fake_columns_flagged():
    """模型用单反引号包裹真实查询枚举值（如 `` `enter_field` ``）时降级为 `'enter_field'` 消除误报；
    真实表名（`` `footfall_area_hourly` ``）保留实体绑定；编造字段名（`` `coupon_code` ``）照常拦截。
    """
    snap_q1 = {
        "columns": ["event_type", "cnt_sum"],
        "column_types": {"event_type": "text", "cnt_sum": "number"},
        "rows": [
            ["enter_field", 21038],
            ["crossline_enter", 21038],
            ["enter_area", 65400],
            ["point_enter", 92100],
        ],
        "row_count": 4,
        "truncated": False,
        "sql": "SELECT event_type, SUM(cnt) AS cnt_sum FROM footfall_area_hourly WHERE field_id = 'zy_east' GROUP BY event_type",
    }
    cat, loader = _make_catalog_and_loader(
        {"art_t0_q1": snap_q1},
        schema_tables={"footfall_area_hourly": ["stat_date", "event_type", "field_id", "cnt"]},
    )

    clean_raw = (
        "昨天进场客流为 [[v:Q1.r0.cnt_sum]] 人次。\n\n"
        "> 口径说明：底层表 `footfall_area_hourly` 的 `event_type` 中 `enter_field` 与 `crossline_enter` 数值相同，"
        "区域级 `enter_area`、点位级 `point_enter` 及过滤值 `zy_east` 不计入总客流。"
    )
    prepared_clean = normalize_and_bind_fast_citations(clean_raw, cat, loader=loader)
    assert "`footfall_area_hourly`" in prepared_clean
    assert "`event_type`" in prepared_clean
    assert "'enter_field'" in prepared_clean
    assert "'crossline_enter'" in prepared_clean
    assert "'zy_east'" in prepared_clean

    doc_clean = compose_doc(prepared_clean, cat, entities=True, loader=loader)
    assert doc_clean["violations"] == [], doc_clean["violations"]

    # 编造的不存在字段名仍保留反引号并被 unknown_entity 准确拦截
    hallucinated_raw = clean_raw + " 另参考字段 `coupon_code`。"
    prepared_bad = normalize_and_bind_fast_citations(hallucinated_raw, cat, loader=loader)
    assert "`coupon_code`" in prepared_bad
    doc_bad = compose_doc(prepared_bad, cat, entities=True, loader=loader)
    unknowns = [v for v in doc_bad["violations"] if v["code"] == "unknown_entity"]
    assert len(unknowns) == 1
    assert unknowns[0]["text"] == "coupon_code"


def test_calendar_days_21_to_31_are_structural():
    """修复 `_structural_number` 原先 `value <= 20` 提前返回导致 `21 日`–`31 日` 死代码误判无证据的问题。"""
    snap_q1 = {
        "columns": ["total_cnt"],
        "column_types": {"total_cnt": "number"},
        "rows": [[12800]],
        "row_count": 1,
        "truncated": False,
        "sql": "SELECT 12800 AS total_cnt",
    }
    cat, loader = _make_catalog_and_loader({"art_days_q1": snap_q1})
    raw = "当月客流合计 [[v:Q1.r0.total_cnt]] 人次，其中 21 日、25 日午后及 31 日晚间均无设备离线。"
    doc = compose_doc(raw, cat, loader=loader)
    assert doc["violations"] == [], doc["violations"]


def test_adversarial_hallucinations_still_caught():
    """安全边界回归：真实负数（`-10`）、带量词/百分号的数值区间（`10-15 家`、`10-12%`）和增减点数（`减少 14 点`）绝不能漏检。"""
    snap_q1 = {
        "columns": ["cnt"],
        "column_types": {"cnt": "number"},
        "rows": [[500]],
        "row_count": 1,
        "truncated": False,
        "sql": "SELECT 500 AS cnt",
    }
    cat, loader = _make_catalog_and_loader({"art_adv_q1": snap_q1})

    # 1) 真实负数 "-10" 必须检出
    doc_neg = compose_doc("当日客流 [[v:Q1.r0.cnt]] 人次，较昨日变化 -10 人次。", cat, loader=loader)
    assert [v["text"] for v in doc_neg["violations"] if v["code"] == "uncited_number"] == ["-10"]

    # 2) 数值区间 "10-15 家"、"10-12%" 不得当作 MM-DD 日期免检
    nums_store = [t.value for t in extract_numbers("预计下月新增门店 10-15 家")]
    assert 10.0 in nums_store and (15.0 in nums_store or -15.0 in nums_store)
    doc_store = compose_doc("当前样本 [[v:Q1.r0.cnt]] 人次，预计新增门店 10-15 家。", cat, loader=loader)
    assert any(v["code"] == "uncited_number" for v in doc_store["violations"])

    nums_pct = [t.raw for t in extract_numbers("预计转化率增长 10-12%")]
    assert len(nums_pct) == 2
    doc_pct = compose_doc("当前样本 [[v:Q1.r0.cnt]] 人次，预计转化率增长 10-12%。", cat, loader=loader)
    assert any(v["code"] == "uncited_number" for v in doc_pct["violations"])

    # 3) 增减点数 "减少 14 点"、"提升 5 点" 不得当作整点时刻免检
    nums_pts = [t.value for t in extract_numbers("满意度减少 14 点，推荐值提升 5 点")]
    assert nums_pts == [14.0, 5.0]
    doc_pts = compose_doc("样本量 [[v:Q1.r0.cnt]]，满意度减少 14 点，推荐值提升 5 点。", cat, loader=loader)
    uncited_pts = [v["text"] for v in doc_pts["violations"] if v["code"] == "uncited_number"]
    assert uncited_pts == ["14", "5"]

    # 4) 查询快照里不存在的连字符产线/编码名（如 "KX-2050 线"）里的数字绝不能免检
    doc_code = compose_doc("KX-2050 线的样本量 [[v:Q1.r0.cnt]]。", cat, loader=loader)
    assert [v["text"] for v in doc_code["violations"] if v["code"] == "uncited_number"] == ["2050"]
