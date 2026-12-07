"""防止已是百分数刻度（0~100）的查询列被误加 `|pct` 二次乘以 100（如 `11.1` 变成 `1,110.0%`）。

覆盖场景：
1. SQL 显式乘 100（含窗口函数日环比、CTE 透传、`metric_query` 的 `compare_mode`）+ `[[v:Q1.r0.dod_pct|pct]]` -> `11.1%`；
2. 流式渲染 `StreamRenderer`（逐字符切块）、`render_markers`、`compose_doc` 与 `verify_doc` 四方结果逐字一致；
3. 快速直查 `normalize_and_bind_fast_citations` 对 `|pct`、紧跟 `%`/`％`、以及 `11.1% [[v:...|pct]]` 重复尾注的归一化；
4. 真正的 `0~1` 小数比率（含超过 `100%` 的真实倍率如 `1.534` -> `153.4%`，SQL 未乘 100）照常乘以 100 渲染。
"""
from __future__ import annotations

from app.chat.direct_evidence import normalize_and_bind_fast_citations
from app.engine.cell_format import percent_columns
from app.engine.evidence import StreamRenderer, build_catalog, compose_doc, render_markers, verify_doc


DOD_SQL = (
    "WITH daily AS ("
    "  SELECT stat_date, SUM(cnt) AS cnt_sum FROM park_traffic GROUP BY stat_date"
    ") "
    "SELECT stat_date, cnt_sum, "
    "cnt_sum - LAG(cnt_sum) OVER (ORDER BY stat_date) AS dod_diff, "
    "ROUND((cnt_sum - LAG(cnt_sum) OVER (ORDER BY stat_date)) * 100.0 "
    "      / LAG(cnt_sum) OVER (ORDER BY stat_date), 1) AS dod_pct "
    "FROM daily ORDER BY stat_date DESC"
)

METRIC_COMPARE_SQL = (
    'WITH base AS (SELECT stat_date, SUM(cnt) AS visits FROM park_traffic GROUP BY stat_date) '
    'SELECT base.*, LAG(base.visits, 1) OVER (ORDER BY base.stat_date ASC) AS "prev_value", '
    'ROUND(100.0 * (base.visits - LAG(base.visits, 1) OVER (ORDER BY base.stat_date ASC)) '
    '      / NULLIF(LAG(base.visits, 1) OVER (ORDER BY base.stat_date ASC), 0), 2) AS "change_pct" '
    'FROM base ORDER BY base.stat_date ASC'
)

RATIO_SQL = (
    "SELECT stat_date, "
    "(cnt_sum - prev_cnt) * 1.0 / prev_cnt AS dod_ratio "
    "FROM daily_pairs"
)


def _make_catalog_and_loader(snapshots: dict[str, dict]):
    ledger = [
        {
            "kind": "query",
            "node_id": "agent1",
            "exec": 1,
            "artifact": art_id,
            "via": "b" * 64,
            "call_id": f"call_{idx}",
            "tool": "db_query__park",
            "source": "park",
            "columns": snap["columns"],
            "rows": len(snap["rows"]),
            "truncated": False,
        }
        for idx, (art_id, snap) in enumerate(snapshots.items(), start=1)
    ]
    cat = build_catalog(nodes={}, ledger=ledger, inputs={})
    return cat, snapshots.get


def test_sql_times_100_dod_pct_never_double_multiplies():
    snap_q1 = {
        "columns": ["stat_date", "cnt_sum", "dod_diff", "dod_pct"],
        "column_types": {
            "stat_date": "text",
            "cnt_sum": "number",
            "dod_diff": "number",
            "dod_pct": "number",
        },
        "rows": [
            ["2026-11-13", 21038, 2098, "11.1"],
            ["2026-11-12", 18940, -1138, "-5.7"],
            ["2026-11-09", 14787, 961, "7.0"],
            ["2026-11-08", 13826, -22310, "-61.7"],
            ["2026-11-07", 36136, 12573, "53.4"],
            ["2026-11-06", 23563, None, None],
        ],
        "row_count": 6,
        "truncated": False,
        "sql": DOD_SQL,
    }
    assert percent_columns(snap_q1) == frozenset({"dod_pct"})

    cat, loader = _make_catalog_and_loader({"art_dod_1": snap_q1})
    raw = (
        "| 日期 | 进场客流 | 日环比 |\n"
        "| --- | --- | --- |\n"
        "| 2026-11-13 | [[v:Q1.r0.cnt_sum]] | +[[v:Q1.r0.dod_diff]]（[[v:Q1.r0.dod_pct|pct]]） |\n"
        "| 2026-11-12 | [[v:Q1.r1.cnt_sum]] | [[v:Q1.r1.dod_diff]]（[[v:Q1.r1.dod_pct|pct]]） |\n"
        "| 2026-11-09 | [[v:Q1.r2.cnt_sum]] | +[[v:Q1.r2.dod_diff]]（[[v:Q1.r2.dod_pct|pct]]） |\n"
        "| 2026-11-06 | [[v:Q1.r5.cnt_sum]] | [[v:Q1.r5.dod_pct|pct]] |\n\n"
        "昨天较周四回升 [[v:Q1.r0.dod_pct|pct]]。[[see:Q1]]"
    )

    doc = compose_doc(raw, cat, loader=loader)
    assert doc["violations"] == [], doc["violations"]
    assert "1,110.0%" not in doc["markdown"]
    assert "-570.0%" not in doc["markdown"]
    assert "700.0%" not in doc["markdown"]
    assert "+2,098（11.1%）" in doc["markdown"]
    assert "-1,138（-5.7%）" in doc["markdown"]
    assert "+961（7.0%）" in doc["markdown"]
    assert "| 2026-11-06 | 23,563 | — |" in doc["markdown"]
    assert "回升 11.1%。" in doc["markdown"]
    assert verify_doc(doc, cat, loader=loader)["ok"] is True

    # 逐字符流式渲染、一次性 render_markers 与 compose_doc.markdown 完全一致
    rendered_once = render_markers(raw, cat, loader=loader)
    assert rendered_once == doc["markdown"]
    stream = StreamRenderer(cat, loader=loader)
    chunks = [stream.feed(ch) for ch in raw]
    chunks.append(stream.flush())
    assert "".join(chunks) == doc["markdown"]


def test_fast_direct_citation_normalizer_handles_already_pct_and_echoes():
    snap_q1 = {
        "columns": ["stat_date", "visits", "prev_value", "change_pct"],
        "column_types": {
            "stat_date": "text",
            "visits": "number",
            "prev_value": "number",
            "change_pct": "number",
        },
        "rows": [
            ["2026-11-12", 10000, 9996, "0.04"],
            ["2026-11-13", 11125, 10000, "11.25"],
        ],
        "row_count": 2,
        "truncated": False,
        "sql": METRIC_COMPARE_SQL,
    }
    assert percent_columns(snap_q1) == frozenset({"change_pct"})

    cat, loader = _make_catalog_and_loader({"art_metric_cmp": snap_q1})
    raw = (
        "2026-11-12 微增 [[v:Q1.r0.change_pct|pct]]，"
        "2026-11-13 增长 [[v:Q1.r1.change_pct|pct]]%，"
        "即 11.25% [[v:Q1.r1.change_pct|pct]]。"
    )
    prepared = normalize_and_bind_fast_citations(raw, cat, loader=loader)
    doc = compose_doc(prepared, cat, loader=loader)
    assert doc["violations"] == [], doc["violations"]
    assert doc["markdown"] == "2026-11-12 微增 0.04%，2026-11-13 增长 11.25%，即 11.25%。"
    assert verify_doc(doc, cat, loader=loader)["ok"] is True


def test_genuine_unscaled_ratios_including_over_100_pct_still_multiply_by_100():
    snap_ratio = {
        "columns": ["stat_date", "dod_ratio"],
        "column_types": {"stat_date": "text", "dod_ratio": "number"},
        "rows": [
            ["2026-11-12", "0.111"],
            ["2026-11-13", "1.534"],
        ],
        "row_count": 2,
        "truncated": False,
        "sql": RATIO_SQL,
    }
    assert percent_columns(snap_ratio) == frozenset()

    cat, loader = _make_catalog_and_loader({"art_ratio": snap_ratio})
    raw = "周四增长 [[v:Q1.r0.dod_ratio|pct]]，周五暴涨 [[v:Q1.r1.dod_ratio|pct]]。[[see:Q1]]"
    doc = compose_doc(raw, cat, loader=loader)
    assert doc["violations"] == [], doc["violations"]
    assert doc["markdown"] == "周四增长 11.1%，周五暴涨 153.4%。"


def test_cte_passthrough_and_stored_share_columns_detected():
    cte_snap = {
        "columns": ["stat_date", "dod_pct"],
        "rows": [["2026-11-13", 0.4]],
        "sql": (
            "WITH calc AS ("
            "  SELECT stat_date, (cnt - prev) * 100.0 / NULLIF(prev, 0) AS dod_pct FROM t"
            ") SELECT stat_date, ROUND(dod_pct, 1) AS dod_pct FROM calc"
        ),
    }
    # 即使数值只有 0.4（+0.4%），因 CTE 里已乘 100.0，仍精确识别为百分数列，绝不误乘成 40.0%
    assert percent_columns(cte_snap) == frozenset({"dod_pct"})

    share_snap = {
        "columns": ["zone", "share"],
        "rows": [["东区", 62.5], ["西区", 37.5]],
        "sql": "SELECT zone, share FROM zone_summary",
    }
    assert percent_columns(share_snap) == frozenset({"share"})
