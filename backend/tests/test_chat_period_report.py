"""固定窗口的回答沿用查询快照和单元格引用，不让报告重新选择窗口或改写计量单位。"""
from datetime import date
from types import SimpleNamespace

import pytest

from app.chat import direct_evidence as direct, meaning
from app.engine import evidence
from app.engine.nodes import report
from app.engine.runner import RUN_OPTIONS_KEY


SCOPE = {
    "start": "2026-12-28", "end": "2027-01-03", "grain": "total",
    "metric_id": "m1", "metric_version": 3, "metric_key": "quality", "metric_name": "合格率", "unit": "%",
}


def answer(monkeypatch, rows, *, scope=SCOPE, expr="AVG(v)", masks=None, **extra):
    cols = ["quality"] if scope["grain"] == "total" else ["period", "quality"]
    snap = {"columns": cols, "rows": rows, "sql": f"SELECT {expr} AS quality FROM checks",
            meaning.OPTION: scope, **extra}
    catalog = {"Q1": {"kind": "query", "artifact": "shot", "columns": cols}}

    def load(artifact):
        assert artifact == "shot"
        return snap

    monkeypatch.setattr(direct, "load_artifact", load)
    raw = direct.period_answer(scope, catalog, masks or {})
    assert raw
    text = direct.normalize_and_bind_fast_citations(raw, catalog, masked_columns=masks, loader=load)
    doc = evidence.compose_doc(text, catalog, node_id="answer", run_id="run", loader=load, cells_allowed=True)
    assert "⟦" not in doc["markdown"]
    return doc["markdown"], doc["stats"]["numbers_cited"]


@pytest.mark.parametrize(("expr", "stored", "expected"), [
    ("SUM(ok) * 1.0 / NULLIF(COUNT(*), 0)", 0.5, "50.0%"),
    ("SUM(ok) * 1.0 / NULLIF(COUNT(*), 0)", 1.25, "125.0%"),
    ("ROUND(SUM(ok) * 100.0 / NULLIF(COUNT(*), 0), 2)", 0.5, "0.5%"),
    ("100 * SUM(ok) / COUNT(*)", 50, "50%"),
    ("SUM(ok) * 1.0 / COUNT(*)", 0.00001, "0.00001（原始比率）"),
])
def test_percent_scale_comes_from_expression_not_magnitude(monkeypatch, expr, stored, expected):
    text, citations = answer(monkeypatch, [[stored]], expr=expr)
    assert f"为{expected}。" in text.replace(" ", "")
    assert citations == 1


@pytest.mark.parametrize("stored", [0.5, 50])
def test_precomputed_percent_scale_is_not_guessed(monkeypatch, stored):
    text, citations = answer(monkeypatch, [[stored]])
    assert "刻度未确认" in text and str(stored) in text and "%" not in text
    assert citations == 1


def test_zero_is_distinct_from_missing_data_and_other_columns(monkeypatch):
    scope = {**SCOPE, "metric_name": "抽检次数", "unit": "次"}
    for gap in ([], [{"columns": ["unrelated"]}], [{"columns": ["quality"], "window": ["2026-12-01", "2026-12-27"]}]):
        text, citations = answer(monkeypatch, [[0]], scope=scope, expr="COUNT(*)", no_data=gap)
        assert "为0次" in text.replace(" ", "") and citations == 1
    for rows in ([], [[None]], [[0]]):
        text, citations = answer(monkeypatch, rows, scope=scope, expr="COUNT(*)",
                                 no_data=[{"columns": ["QUALITY"], "message": "internal_table"}] if rows == [[0]] else [])
        assert "暂无数据" in text and "internal_table" not in text and citations == 0


def test_partial_gap_does_not_erase_covered_rows_or_support_a_full_total(monkeypatch):
    gap = [{"columns": ["quality"], "window": ["2026-12-29", "2026-12-30"]}]
    text, citations = answer(monkeypatch, [[0]], no_data=gap)
    assert "部分日期暂无数据" in text and citations == 0
    rows = [["2026-12-28", 0], ["2026-12-29", 0], ["2026-12-31", None], ["2027-01-03", 0.5]]
    text, citations = answer(monkeypatch, rows, scope={**SCOPE, "grain": "day"}, expr="SUM(ok)/COUNT(*)", no_data=gap)
    assert "2026-12-28 | 0.0%" in text and "2027-01-03 | 50.0%" in text
    assert "2026-12-29 | 暂无数据" in text and "2026-12-31 | 暂无数据" in text
    assert "部分时段未返回记录" in text and citations == 2


@pytest.mark.parametrize(("grain", "axis"), [
    ("week", "2026-12-28"), ("month", "2026-12"), ("quarter", "2026-Q4"), ("year", "2026"),
    ("hour", "2026-12-30 17:00"),
])
def test_a_partial_gap_intersects_an_entire_bucket(monkeypatch, grain, axis):
    text, citations = answer(monkeypatch, [[axis, 33]], scope={**SCOPE, "grain": grain},
                             no_data=[{"columns": ["quality"], "window": ["2026-12-30", "2026-12-30"]}])
    assert ("暂无数据" if grain == "hour" else "数据不完整") in text
    assert "33" not in text and "2,026" not in text and citations == 0


@pytest.mark.parametrize("kwargs", [
    {"masked_whole": True}, {"masked_at_query": ["quality"]}, {"masked_cells": [[0, 0]]},
    {"masks": {"shot": {"quality": "hidden"}}},
])
def test_mask_precedes_reporting_values_or_coverage(monkeypatch, kwargs):
    text, citations = answer(monkeypatch, [[317]], no_data=[{"columns": ["quality"]}], **kwargs)
    assert "权限保护" in text and "317" not in text and "暂无数据" not in text and citations == 0


def test_version_mismatch_cannot_fall_back_to_generated_numbers(monkeypatch):
    text, citations = answer(monkeypatch, [[317]], **{meaning.OPTION: {**SCOPE, "metric_version": 2}})
    assert "无法核对" in text and "317" not in text and citations == 0


@pytest.mark.parametrize("rows", [
    [["2026-12-28", 1], ["2026-12-28", 2]],  # 同一期间重复
    [["2026-12-27", 1]],  # 窗口外
    [["2026-12", 2]],  # 粒度不符
])
def test_grouping_must_match_before_citing(monkeypatch, rows):
    text, citations = answer(monkeypatch, rows, scope={**SCOPE, "grain": "day"})
    assert "无法核对" in text and citations == 0


def test_writer_uses_fixed_interval_without_consulting_the_servers_current_week(monkeypatch):
    monkeypatch.setattr(report, "run_today", lambda: date(2027, 1, 3))
    options = {meaning.OPTION: {**SCOPE, "grain": "day"}}
    ctx = SimpleNamespace(run=SimpleNamespace(extra={RUN_OPTIONS_KEY: options}),
                          cfg=lambda key, default: default, render_str=lambda val, state: val)
    writer = SimpleNamespace(text="查询结果", guarded=False)
    prompt = report._messages(ctx, {}, writer)[-1].content
    assert "2026-12-28 至 2027-01-03" in prompt and "按天" in prompt
    assert "2026-12-21" not in prompt and "可以接着给出" not in prompt
    options.clear()
    assert "上周是 2026-12-21 至 2026-12-27" in report._messages(ctx, {}, writer)[-1].content


@pytest.mark.parametrize(("predicate", "accepted"), [
    ("eligible = 1", True), ("f.eligible = 1", True),
    ("eligible = 0", False), ("eligible = 1 OR eligible = 0", False), ("1=1", False),
])
def test_only_the_confirmed_effective_filter_and_named_sum_are_reported(monkeypatch, predicate, accepted):
    from app.data.catalog import make_item

    scope = dict(start="2026-12-28", end="2027-01-03", grain="day")
    source = SimpleNamespace(kind="sqlite")
    entries = {"facts": SimpleNamespace(notes={
        "columns": {"amount": {"label": make_item("实收金额", "human"), "unit": make_item("元", "human")}},
        "valid_filter": make_item("eligible = 1", "human"),
    })}
    sql = ("SELECT SUBSTR(biz_day,1,10) AS d, COUNT(*) AS n, SUM(amount) AS revenue "
           f"FROM facts f WHERE ({predicate}) AND biz_day >= '2026-12-28' AND biz_day < '2027-01-04' GROUP BY d")
    assert not meaning.sql_mismatch(sql, source, entries, scope)
    result, error = meaning.catalog_sum(sql, source, entries, scope, "每天的实收金额各是多少？只看有效记录")
    if not accepted:
        assert error and not result
        return
    assert not error and result == {"label": "实收金额", "unit": "元", "indices": [0, 2]}
    assert meaning.catalog_sum(sql, source, entries, scope, "每天到账笔数多少？") == ({}, "")
    snap = {"columns": ["d", "n", "revenue"], "rows": [["2027-01-03", 2, 58]], "sql": sql,
            meaning.OPTION: scope, "catalog_sum": result}
    monkeypatch.setattr(direct, "load_artifact", lambda _: snap)
    catalog = {"Q1": {"kind": "query", "artifact": "shot", "columns": snap["columns"]}}
    raw = direct.period_answer(scope, catalog, {})
    assert "实收金额" in raw and "[[v:Q1.r0.revenue]] 元" in raw and ".n]]" not in raw
    snap["masked_whole"] = True
    assert "结果受权限保护" in direct.period_answer(scope, catalog, {})
