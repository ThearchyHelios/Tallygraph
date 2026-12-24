"""Follow up with only a new object, then only a new date, using the original reader account."""
from contextlib import closing
import os
import sqlite3

import pytest
from sqlalchemy import select

from app.chat import intent, meaning
from app.core.artifact_store import load
from app.db.models import Artifact, RunEvent
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_codes import _assert_selected, reports  # noqa: F401
from tests.test_chat_object_questions import SCENES, _assert_result, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def _reader(monkeypatch, label):
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        return

    async def read(question, sources, day, *, context=None):
        if "12月23日" in question:
            return intent.Reading(kind="reply", date_text="12月23日"), {}
        if "12月22日" in question:
            return intent.Reading(kind="lookup", date_text="12月22日",
                                  filters=[dict(dimension=label, value="1050")]), {}
        # Deliberately omit unexpected restrictions and shorten a longer code.
        # The application must still check the entire follow-up before running.
        value = "7050" if "7050" in question else "1051"
        return intent.Reading(kind="reply", filters=[dict(dimension=label, value=value)]), {}

    monkeypatch.setattr(intent, "read", read)


def _check_second_turn(first, switched):
    assert switched["seq"] == first["seq"] + 1
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert switched["meta"]["intent"]["kind"]
        assert switched["meta"]["usage"]["copilot"]["output_tokens"] > 0


async def _check_followup(session, turn, original, day, expected):
    meta = turn["meta"]
    assert turn["run_id"] and meta.get("queries") == 1 and meta.get("evidence"), turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in call.get("model", "") and call.get("output_tokens", 0) > 0 for call in calls)
    public = meta["questionScope"]
    assert public["start"] == public["end"] == f"2026-12-{day}"
    for key in ("metric_name", "metric_version", "unit", "grain"):
        assert public[key] == original[key]
    answer = turn["answer"].replace(" ", "")
    assert "1051" in answer and "1050" not in answer and "L_B" not in answer
    assert public["start"] in answer and f"{expected}{public['unit']}" in answer
    artifact = (await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one()
    snapshot = load(artifact)
    assert snapshot["rows"] == [[expected]]
    assert snapshot[meaning.OPTION]["metric_key"] == "reported_value"
    assert list(snapshot[meaning.OPTION]["metric_filters"]) == ["site"]
    assert "L_B" in snapshot["sql"] and "L_A" not in snapshot["sql"]
    assert public["start"] in snapshot["sql"] and f"2026-12-{day + 1}" in snapshot["sql"]


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
@pytest.mark.parametrize("reply", ["那1051呢？", "换成1051{label}呢？"], ids=["code", "named"])
async def test_reader_changes_object_then_day_in_the_same_conversation(iso_env, daily_objects, monkeypatch, reply):
    session, _, tmp = iso_env
    ask, label, metric, value = daily_objects
    _reader(monkeypatch, label)
    with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
        db.executemany("INSERT INTO facts VALUES ('2026-12-23', 'L_B', ?, ?, 100)", [
            (64, 1), (67, 1), (70, 1), (999, 0),
        ])
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    await _assert_result(session, first, metric, value, year=2026)
    original = first["meta"]["questionScope"]
    switched = await ask(reply.format(label=label), follow=True)
    _check_second_turn(first, switched)
    await _check_followup(session, switched, original, 22, 1 if label == "网点" else 97)
    later = await ask("那12月23日呢？", follow=True)
    assert later["seq"] == switched["seq"] + 1
    await _check_followup(session, later, original, 23, {"工厂": 67, "门店": 201, "网点": 3}[label])
    assert len({t["run_id"] for t in (first, switched, later)}) == 3


@pytest.mark.parametrize(("daily_objects", "reply"), [
    (SCENES[0], "那21051呢？"),
    (SCENES[1], "换成1051门店呢？只看夜班"),
    (SCENES[2], "那10519999网点呢？"),
], indirect=["daily_objects"], ids=["longer-code", "extra-filter", "longer-name"])
async def test_uncertain_replacement_cannot_run_with_previous_or_partial_filters(iso_env, daily_objects, monkeypatch, reply):
    ask, label, metric, value = daily_objects
    _reader(monkeypatch, label)
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    await _assert_result(iso_env[0], first, metric, value, year=2026)
    second = await ask(reply, follow=True)
    _check_second_turn(first, second)
    await _assert_asked(second)


@pytest.mark.parametrize("reports", ["mapped"], indirect=True)
async def test_a_partner_code_is_not_a_local_object_even_when_following_up(iso_env, reports, monkeypatch):
    _reader(monkeypatch, "工厂")
    first = await reports("1050工厂12月22日的teep是多少？", verbatim=True)
    await _assert_selected(iso_env[0], first, "plant", 76)
    second = await reports("那7050工厂呢？", reply=True)
    _check_second_turn(first, second)
    await _assert_asked(second)


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
@pytest.mark.parametrize("change", ["version", "grant"])
async def test_short_reply_cannot_reuse_a_revoked_context(iso_env, daily_objects, monkeypatch, change):
    from sqlalchemy import delete, update
    from app.db.models_apps import AppGrant
    from app.db.models_metrics import SemanticMetric

    ask, label, metric, value = daily_objects
    _reader(monkeypatch, label)
    session = iso_env[0]
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    await _assert_result(session, first, metric, value, year=2026)
    if change == "version":
        await session.execute(update(SemanticMetric).where(SemanticMetric.key == "reported_value")
                              .values(version=SemanticMetric.version + 1))
    else:
        await session.execute(delete(AppGrant).where(AppGrant.principal == "reader"))
    await session.commit()
    switched = await ask("那1051呢？", follow=True)
    await _assert_asked(switched)
    assert "重新" in switched["answer"]
