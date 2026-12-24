"""Require the original scope and two independent metric buckets for a difference."""
from contextlib import closing
from datetime import date
import os
import sqlite3

import pytest
from sqlalchemy import select

from app.chat import direct_evidence, intent, intent_comparison as comparison, meaning
from app.core.artifact_store import load
from app.db.models import Artifact, RunEvent
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


TODAY = date(2026, 12, 24)


@pytest.mark.parametrize("phrase, grain, base, target", [
    ("昨天的签收件数比前天多多少？", "day", "2026-12-22", "2026-12-23"),
    ("前天的客流比昨天少多少？", "day", "2026-12-23", "2026-12-22"),
    ("12月22比12月21的实收金额差多少", "day", "2026-12-21", "2026-12-22"),
    ("2026年1月1日的交易数较前一天差多少", "day", "2025-12-31", "2026-01-01"),
    ("今日订单量较上一日涨了多少", "day", "2026-12-23", "2026-12-24"),
    ("对比一下上上周和上周的签收件数", "week", "2026-12-07", "2026-12-14"),
    ("上周比上上周的销售额变动了多少", "week", "2026-12-07", "2026-12-14"),
    ("上个月跟上上个月相比，实收金额差了多少？", "month", "2026-10", "2026-11"),
    ("比较2024年2月与2024年3月的会员人数", "month", "2024-02", "2024-03"),
])
def test_two_aligned_calendar_buckets(phrase, grain, base, target):
    plan = comparison.read(phrase, TODAY)
    assert plan.period.grain == grain
    assert plan.scope == {"comparison": dict(base=base, target=target)}
    assert not comparison.period._TOKEN.search(plan.lookup_text)


@pytest.mark.parametrize("phrase", [
    "昨天的营业额是多少", "对比昨天和上周", "昨天和前天营业额同比增长率", "上周与本周的营业额差异",
    "今天与前天的营业额相差多少", "对比上月和本月", "对比今天、昨天、前天", "上周比上上周为什么多",
    "对比12月31日和12月32日", "上周和上上周按天对比", "昨天和前天的销售额分别是多少",
    "12月21日到12月23日的签收件数是多少", "去年和今年比较", "上月环比增幅",
])
def test_incomplete_mixed_or_unsupported_comparisons_do_not_use_one_total(phrase):
    assert comparison.read(phrase, TODAY) is None


def _scope():
    plan = comparison.read("昨天的收入比前天多多少", TODAY)
    return {**meaning.bounds(plan.period), **plan.scope, "metric_id": "checked", "metric_name": "收入",
            "metric_key": "amount", "metric_version": 1, "unit": "元"}


@pytest.mark.parametrize("rows, valid", [
    ([["2026-12-22", 0, None], ["2026-12-23", 6, 6]], True),
    ([["2026-12-23", 3, -3], ["2026-12-22", 6, None]], True),
    ([["2026-12-22", 0.1, None], ["2026-12-23", 0.3, 0.3 - 0.1]], True),
    ([["2026-12-22", 8, None], ["2026-12-23", 6, 2]], False),
    ([["2026-12-21", 1, None], ["2026-12-23", 6, 5]], False),
    ([["2026-12-22", 8, None], ["2026-12-22", 6, -2]], False),
    ([["2026-12-22", None, None], ["2026-12-23", 6, 6]], False),
    ([["2026-12-22", 7, None], ["2026-12-23", 6, None]], False),
    ([["2026-12-23", 6, 6]], False),
])
def test_each_cell_must_be_citable_and_the_difference_must_match(rows, valid):
    snap = {"columns": ["period", "amount", "period_delta"], "rows": rows}
    info = direct_evidence._load_query_infos({"Q1": dict(kind="query", artifact="fact")}, loader=lambda _: snap)["Q1"]
    answer = comparison.answer(_scope(), info, [], "收入", "元", "")
    assert answer.count("[[v:") == (3 if valid else 0)
    assert "[[v:" not in comparison.answer(_scope(), info, [(TODAY, TODAY)], "收入", "元", "")


def test_delta_is_a_query_cell_and_never_uses_a_neighbor_outside_the_requested_bucket():
    sql = "SELECT day AS period, sum(receipt) AS amount FROM facts GROUP BY day"
    scope = _scope()
    compiled = comparison.statement(sql, scope, "sqlite")
    assert compiled and "LAG(" not in compiled.upper()
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE facts (day TEXT, receipt INT)")
        db.executemany("INSERT INTO facts VALUES (?, ?)", [("2026-12-21", 6), ("2026-12-23", 8)])
        assert db.execute(compiled).fetchall()[-1] == ("2026-12-23", 8, None)
        db.execute("INSERT INTO facts VALUES ('2026-12-22', 10)")
        assert db.execute(compiled).fetchall()[-1] == ("2026-12-23", 8, -2)
    scope["comparison"]["base"] = "2026-12-21"
    assert comparison.statement(sql, scope, "sqlite") is None


def _reader(monkeypatch):
    if not os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        async def read(*args, **kwargs):
            return intent.Reading(kind="compare"), {}
        monkeypatch.setattr(intent, "read", read)


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
@pytest.mark.parametrize("grain", ["day", "week", "month"])
async def test_reader_compares_two_periods_using_the_same_object(iso_env, daily_objects, monkeypatch, grain):
    _reader(monkeypatch)
    session, _, tmp = iso_env
    ask, label, metric, expected = daily_objects
    baseline = 1 if label == "网点" else 92
    if grain == "day":
        when, as_of = "12月22日比12月21日", "2026-12-24"
        base, target, exclusive = "2026-12-21", "2026-12-22", "2026-12-23"
    else:
        if grain == "week":
            when, as_of = "上周比上上周", "2026-12-30"
            base, target, exclusive = "2026-12-14", "2026-12-21", "2026-12-28"
        else:
            when, as_of = "上个月比上上个月", "2027-01-06"
            base, target, exclusive = "2026-11", "2026-12", "2027-01-01"
        with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
            db.execute("INSERT INTO facts VALUES (?, 'L_A', 92, 1, 100)", (base + "-01" if grain == "month" else base,))
        # The target contains four valid facts over three days. The rate is recomputed once per bucket.
        expected = {"工厂": 81.75, "门店": 327, "网点": 4}[label]

    turn = await ask(f"1050{label}的{metric}，{when}相差多少？", as_of=as_of)
    meta = turn["meta"]
    assert turn["run_id"] and meta.get("queries") == 1 and meta.get("evidence"), turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert meta["intent"]["kind"] == "compare" and meta["usage"]["copilot"]["output_tokens"] > 0
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
    shot = (await session.scalars(select(Artifact.id).filter_by(run_id=turn["run_id"], kind="query_snapshot"))).one()
    snap = load(shot)
    assert snap["rows"] == [[base, baseline, None], [target, expected, expected - baseline]]
    assert snap[meaning.OPTION]["comparison"] == {"base": base, "target": target}
    assert snap[meaning.OPTION]["grain"] == grain and list(snap[meaning.OPTION]["metric_filters"]) == ["site"]
    assert "L_A" in snap["sql"] and "L_B" not in snap["sql"] and exclusive in snap["sql"]
    text = turn["answer"].replace(" ", "")
    unit = "个百分点" if label == "工厂" else meta["questionScope"]["unit"]
    assert all(x in text for x in ("1050", "差额", base, target, f"{expected - baseline}{unit}")), text
    assert "L_A" not in text


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_comparison_never_discards_an_extra_filter(daily_objects, monkeypatch):
    _reader(monkeypatch)
    ask, label, metric, _ = daily_objects
    turn = await ask(f"1050{label}的{metric}，12月22日比12月21日相差多少？只算夜班")
    await _assert_asked(turn)


def test_diagnosis_keeps_the_requested_direction_and_rejects_a_third_date():
    from app.chat.attribution_scope import periods

    plan = comparison.read("前天比昨天的签收件数少多少？", TODAY)
    scope = {**meaning.bounds(plan.period), **plan.scope, "metric_id": "confirmed"}
    assert comparison._pair(scope) == ("2026-12-23", "2026-12-22")
    assert periods(scope).target == "2026-12-22"
    scope["comparison"]["base"] = "2026-12-21"
    assert periods(scope).reason and comparison._pair(scope) is None
