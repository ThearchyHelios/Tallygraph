"""Continue an evidenced comparison without changing its operands implicitly."""
from contextlib import closing
from dataclasses import replace
from datetime import date
import os
import sqlite3

import pytest

from app.chat import intent, intent_compare_edit, intent_compare_reply, intent_comparison, intent_reply, meaning
from app.chat.clarification import Subject
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_intent_compare_reply import _snapshot
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def _setup(tmp, monkeypatch, label):
    with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
        db.executemany("INSERT INTO facts VALUES (?, 'L_B', ?, ?, 100)", [
            ("2026-12-21", 55, 1), ("2026-12-23", 80, 1), ("2026-12-23", 84, 1), ("2026-12-23", 999, 0),
            ("2025-12-23", 73, 1), ("2025-12-23", 73, 1), ("2025-12-23", 73, 1),
        ])
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        return

    async def read(question, sources, day, *, context=None):
        if "比" in question and "取消" not in question:
            return intent.Reading(kind="compare"), {}
        if question.endswith("是多少？"):
            return intent.Reading(kind="lookup", date_text="12月22日",
                                  filters=[dict(dimension=label, value="1050")]), {}
        if "1051" in question:
            return intent.Reading(kind="reply", filters=[dict(dimension=label, value="1051")]), {}
        return intent.Reading(kind="reply"), {}

    monkeypatch.setattr(intent, "read", read)


async def _compare(session, turn, previous, base, target, before, after, code, *, origin=None):
    assert turn["seq"] == previous["seq"] + 1 and turn["run_id"] != previous["run_id"]
    snap = await _snapshot(session, turn)
    scope = snap[meaning.OPTION]
    assert scope["comparison"] == {"base": base, "target": target}
    assert scope["metric_key"] == "reported_value"
    assert scope["metric_version"] == (origin or previous)["meta"]["questionScope"]["metric_version"]
    assert scope["metric_filters"] == {"site": code}
    assert snap["rows"] == sorted([[base, before, None], [target, after, after - before]])
    expected, blocked = ("L_A", "L_B") if code.startswith("1050") else ("L_B", "L_A")
    assert expected in snap["sql"] and blocked not in snap["sql"]
    text = turn["answer"].replace(" ", "")
    unit = "个百分点" if scope["unit"] == "%" else scope["unit"]
    assert all(x in text for x in (code, "差额", base, target, f"{after - before}{unit}")), text
    assert "L_A" not in text and "L_B" not in text


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_reader_changes_object_then_target_then_reference_then_cancels(iso_env, daily_objects, monkeypatch):
    session, _, tmp = iso_env
    ask, label, metric, expected = daily_objects
    _setup(tmp, monkeypatch, label)
    initial = await ask(f"1050{label}12月22日的{metric}是多少？")
    assert (await _snapshot(session, initial))["rows"] == [[expected]]
    compared = await ask("和前一天比一下", follow=True)
    await _compare(session, compared, initial, "2026-12-21", "2026-12-22", 1 if label == "网点" else 92,
                   expected, "1050" + label)

    switched = await ask(f"换成1051{label}呢？", follow=True)
    new = 1 if label == "网点" else 97
    await _compare(session, switched, compared, "2026-12-21", "2026-12-22", 1 if label == "网点" else 55,
                   new, "1051" + label)
    later = await ask("那12月23日呢？", follow=True)
    current = {"工厂": 82, "门店": 164, "网点": 2}[label]
    await _compare(session, later, switched, "2026-12-22", "2026-12-23", new, current, "1051" + label)

    yearly = await ask("和去年同期比呢？", follow=True)
    last_year = {"工厂": 73, "门店": 219, "网点": 3}[label]
    await _compare(session, yearly, later, "2025-12-23", "2026-12-23", last_year, current, "1051" + label)
    cancelled = await ask("取消对比，只看本期", follow=True)
    snap = await _snapshot(session, cancelled)
    scope = snap[meaning.OPTION]
    assert not scope.get("comparison") and not scope.get("comparison_kind")
    assert scope["start"] == scope["end"] == "2026-12-23" and scope["grain"] == "total"
    assert snap["rows"] == [[current]] and scope["metric_filters"] == {"site": "1051" + label}
    assert "2025-12-23" not in snap["sql"] and "差额" not in cancelled["answer"]
    restored = await ask("撤销上次修改", follow=True)
    await _compare(session, restored, cancelled, "2025-12-23", "2026-12-23", last_year, current, "1051" + label)


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True, ids=["retail"])
async def test_direct_comparison_edits_preserve_an_earlier_target(iso_env, daily_objects, monkeypatch):
    session, _, tmp = iso_env
    ask, label, metric, _ = daily_objects
    _setup(tmp, monkeypatch, label)
    first = await ask(f"1050{label}的{metric}，12月21日比12月22日相差多少？")
    assert (await _snapshot(session, first))["rows"] == [["2026-12-21", 92, -60], ["2026-12-22", 152, None]]
    switched = await ask("那1051呢？", follow=True)
    await _compare(session, switched, first, "2026-12-22", "2026-12-21", 97, 55, "1051")
    later = await ask("那12月22日呢？", follow=True)
    await _compare(session, later, switched, "2026-12-23", "2026-12-22", 164, 97, "1051")
    single = await ask("取消比较", follow=True)
    snap = await _snapshot(session, single)
    assert snap["rows"] == [[97]] and snap[meaning.OPTION]["start"] == snap[meaning.OPTION]["end"] == "2026-12-22"


@pytest.mark.parametrize(("daily_objects", "question"), [
    (SCENES[0], "换成21051工厂呢？"),
    (SCENES[1], "那12月23日呢？只算夜班"),
    (SCENES[2], "那最近三天呢？"),
], indirect=["daily_objects"], ids=["partial-code", "extra-filter", "partial-bucket"])
async def test_ambiguous_edit_never_drops_comparison(iso_env, daily_objects, monkeypatch, question):
    session, _, tmp = iso_env
    ask, label, metric, expected = daily_objects
    _setup(tmp, monkeypatch, label)
    initial = await ask(f"1050{label}12月22日的{metric}是多少？")
    assert (await _snapshot(session, initial))["rows"] == [[expected]]
    compared = await ask("和前一天比一下", follow=True)
    await _compare(session, compared, initial, "2026-12-21", "2026-12-22", 1 if label == "网点" else 92,
                   expected, "1050" + label)
    uncertain = await ask(question, follow=True)
    await _assert_asked(uncertain)
    valid = await ask("那12月23日呢？", follow=True)
    await _compare(session, valid, uncertain, "2026-12-22", "2026-12-23", expected,
                   1 if label == "网点" else 83, "1050" + label, origin=compared)


def test_edit_rejects_modified_evidence_and_preserves_reverse_month_at_year_boundary():
    question = "2025年12月比2026年1月的收入相差多少"
    pair = intent_comparison.read(question, date(2026, 2, 1))
    subject = Subject(question, pair.period, selected=("income", 3), intent_kind="compare", calendar_day="2026-02-01")
    scope = {**meaning.bounds(pair.period), **pair.scope, "metric_id": "income", "metric_name": "收入",
             "metric_version": 3}
    prior = intent_reply.Prior(subject, {}, scope, {}, None, "turn", {})
    target = intent_compare_edit.for_edit(prior)
    assert (target.scope["start"], target.scope["end"]) == ("2025-12-01", "2025-12-31")
    resumed, issue = intent_compare_edit.resume(prior, target.subject)
    assert not issue and intent_compare_reply.plan(resumed).scope == pair.scope
    assert not intent_compare_edit.for_edit(replace(prior, scope={**scope, "metric_version": 4}))
    assert not intent_compare_edit.for_edit(replace(prior, scope={**scope, "comparison": {
        "base": "2025-12", "target": "2026-01"}}))
