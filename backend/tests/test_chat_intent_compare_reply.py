"""A short comparison carries the authorized metric, objects and target from the same chat."""
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
import os
import sqlite3

import pytest
from sqlalchemy import select

from app.chat import attribution_scope, intent, intent_compare_reply as reply, intent_comparison, meaning
from app.chat.clarification import Subject
from app.chat.period import Period
from app.core.artifact_store import load
from app.db.models import Artifact, RunEvent
from app.semantics.windows import period_days
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def _reader(monkeypatch, label, when):
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        return

    async def read(question, sources, day, *, context=None):
        if question.endswith("是多少？"):
            filters = [dict(dimension=label, value="1050")] if "1050" in question else []
            return intent.Reading(kind="lookup", date_text=when, filters=filters), {}
        # No operands in the model output. Require a literal reference and a verified previous turn.
        return intent.Reading(kind="compare"), {}

    monkeypatch.setattr(intent, "read", read)


async def _snapshot(session, turn, *, expect_values=True):
    meta = turn["meta"]
    assert turn["run_id"] and meta.get("queries") == 1, turn["answer"]
    assert bool(meta.get("evidence")) == expect_values, turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert meta["usage"]["copilot"]["output_tokens"] > 0
        events = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in e.get("model", "") and e.get("output_tokens", 0) > 0 for e in events)
    shot = (await session.scalars(select(Artifact.id).filter_by(run_id=turn["run_id"], kind="query_snapshot"))).one()
    return load(shot)


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
@pytest.mark.parametrize("when,as_of,question,grain,base,target,kind", [
    ("12月22日", "2026-12-24", "和前一天比一下", "day", "2026-12-21", "2026-12-22", ""),
    ("12月22日", "2026-12-24", "跟上周比呢？", "day", "2026-12-15", "2026-12-22", "previous_week"),
    ("12月22日", "2026-12-24", "和去年同期比呢？", "day", "2025-12-22", "2026-12-22", "year_over_year"),
    ("上周", "2026-12-30", "跟上周比呢？", "week", "2026-12-14", "2026-12-21", ""),
    ("上个月", "2027-01-06", "和上个月比一下", "month", "2026-11", "2026-12", ""),
    ("上周", "2026-12-30", "和去年同期比呢？", "week", "2025-12-22", "2026-12-21", "year_over_year"),
    ("上个月", "2027-01-06", "和去年同期比呢？", "month", "2025-12", "2026-12", "year_over_year"),
], ids=["yesterday", "same-weekday", "last-year", "week", "month", "iso-week-last-year", "month-last-year"])
async def test_reader_compares_previous_observation(
        iso_env, daily_objects, monkeypatch, when, as_of, question, grain, base, target, kind):
    session, _, tmp = iso_env
    ask, label, metric, expected = daily_objects
    _reader(monkeypatch, label, when)
    start, end = period_days(base, grain)
    if base in {"2026-12-15", "2026-12-14", "2026-11"}:
        with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
            db.execute("INSERT INTO facts VALUES (?, 'L_A', 92, 1, 100)", (start.isoformat(),))
    baseline = 1 if label == "网点" else 88 if base.startswith("2025") else 92
    if grain != "day":
        expected = {"工厂": 81.75, "门店": 327, "网点": 4}[label]

    first = await ask(f"1050{label}{when}的{metric}是多少？", as_of=as_of)
    original = await _snapshot(session, first)
    assert original["rows"] == [[expected]]
    # Deliberately cross a calendar boundary between turns.
    second = await ask(question, as_of="2027-02-05", follow=True)
    assert second["seq"] == first["seq"] + 1
    snap = await _snapshot(session, second)
    assert second["meta"]["intent"]["kind"] in {"compare", "reply"}
    assert snap["rows"] == [[base, baseline, None], [target, expected, expected - baseline]]
    scope = snap[meaning.OPTION]
    assert scope.get("comparison_kind", "") == kind
    assert scope["grain"] == grain and scope["comparison"] == {"base": base, "target": target}
    assert list(scope["metric_filters"]) == ["site"]
    for key in ("metric_id", "metric_name", "metric_key", "metric_version", "metric_filters", "unit"):
        assert scope[key] == original[meaning.OPTION][key]
    assert "L_A" in snap["sql"] and "L_B" not in snap["sql"]
    assert start.isoformat() in snap["sql"]
    diagnosis = attribution_scope.periods(scope)
    if kind:
        assert diagnosis.reason and not diagnosis.base and not diagnosis.target
        assert (end + timedelta(days=1)).isoformat() in snap["sql"]
        assert original[meaning.OPTION]["start"] in snap["sql"]
    else:
        assert (diagnosis.base, diagnosis.target) == (base, target)
    text = second["answer"].replace(" ", "")
    unit = "个百分点" if label == "工厂" else scope["unit"]
    assert all(x in text for x in ("1050", "差额", base, target, f"{expected - baseline}{unit}")), text
    assert "L_A" not in text


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True, ids=["retail"])
async def test_unfiltered_total_stays_unfiltered(iso_env, daily_objects, monkeypatch):
    ask, label, metric, _ = daily_objects
    _reader(monkeypatch, label, "12月22日")
    first = await ask(f"12月22日的{metric}是多少？")
    assert (await _snapshot(iso_env[0], first))["rows"] == [[249]]
    second = await ask("跟前一天比呢？", follow=True)
    snap = await _snapshot(iso_env[0], second)
    assert not snap[meaning.OPTION].get("metric_filters")
    assert snap["rows"] == [["2026-12-21", 92, None], ["2026-12-22", 249, 157]]


@pytest.mark.parametrize("daily_objects", [SCENES[2]], indirect=True, ids=["logistics"])
async def test_missing_bucket_does_not_use_the_nearest_available_day(iso_env, daily_objects, monkeypatch):
    ask, label, metric, _ = daily_objects
    _reader(monkeypatch, label, "12月22日")
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    assert (await _snapshot(iso_env[0], first))["rows"] == [[2]]
    second = await ask("跟上周比呢？", follow=True)
    snap = await _snapshot(iso_env[0], second, expect_values=False)
    assert snap["rows"] == [["2026-12-22", 2, None]]
    assert "两期数据不完整" in second["answer"] and "差额（" not in second["answer"]


@pytest.mark.parametrize(("daily_objects", "question"), [
    (SCENES[0], "跟上周比呢？只算夜班"),
    (SCENES[1], "和前一天比一下，只看1051门店"),
    (SCENES[2], "和去年同期比，增长率是多少？"),
], indirect=["daily_objects"], ids=["extra-filter", "another-object", "rate"])
async def test_comparison_does_not_drop_additional_conditions(iso_env, daily_objects, monkeypatch, question):
    ask, label, metric, value = daily_objects
    _reader(monkeypatch, label, "12月22日")
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    assert (await _snapshot(iso_env[0], first))["rows"] == [[value]]
    second = await ask(question, follow=True)
    await _assert_asked(second)


def _subject(start, end, question):
    return Subject("查收入", Period(date.fromisoformat(start), date.fromisoformat(end), "total"),
                   comparison_reply=question, comparison_filters=(("site", "1050"),))


@pytest.mark.parametrize("start,end,question", [
    ("2024-02-29", "2024-02-29", "和去年同期比呢？"),
    ("2020-12-28", "2021-01-03", "跟去年同期比呢？"),
    ("2026-12-22", "2026-12-27", "跟上周比呢？"),
    ("2026-12-01", "2026-12-30", "跟上个月比呢？"),
    ("2026-12-01", "2026-12-31", "跟前一天比一下"),
    ("2026-12-21", "2026-12-27", "和前一天比一下"),
    ("2026-12-22", "2026-12-22", "和前一天比涨幅是多少？"),
])
def test_unmatched_periods_and_other_measures_are_not_differences(start, end, question):
    assert reply.candidate(question)
    assert reply.plan(_subject(start, end, question)) is None


def test_retry_preserves_leap_month_and_rejects_modified_comparison():
    subject = _subject("2024-02-01", "2024-02-29", "再跟去年同期比一下")
    original = reply.plan(subject)
    assert original == reply.plan(Subject.load(subject.dump()))
    scope = {**meaning.bounds(original.period), **original.scope, "metric_id": "confirmed"}
    assert intent_comparison.windows(scope) == (
        (date(2023, 2, 1), date(2023, 2, 28)), (date(2024, 2, 1), date(2024, 2, 29)))
    assert not intent_comparison.windows({**scope, "comparison": {"base": "2023-01", "target": "2024-02"}})
    assert not intent_comparison.windows({**scope, "start": "2023-02-02"})
    assert not intent_comparison.windows({**scope, "end": "2024-02-28"})
    assert not intent_comparison.windows({**scope, "comparison_kind": "previous_week"})
    adjacent = reply.plan(replace(subject, comparison_reply="跟上个月比呢？"))
    assert adjacent.scope == {"comparison": {"base": "2024-01", "target": "2024-02"}}
