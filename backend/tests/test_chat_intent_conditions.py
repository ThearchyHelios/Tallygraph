"""Follow a shared request across definitions, grouping, edits and exclusions."""
from contextlib import closing
import os
import sqlite3

import pytest
from sqlalchemy import select

from app.chat import meaning
from app.core.artifact_store import load
from app.db.models import Artifact
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_multi_object_scope import _companion
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def snapshots(session, turn, count=1):
    assert turn["run_id"] and turn["meta"].get("queries") == count, turn["answer"]
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert turn["meta"]["intent"]["kind"] and turn["meta"]["usage"]["copilot"]["output_tokens"] > 0
    result = [load(key) for key in await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))]
    assert len(result) == count
    assert "L_A" not in turn["answer"] and "L_B" not in turn["answer"]
    return result


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_keep_shared_object_when_editing_two_metrics(iso_env, daily_objects, monkeypatch):
    session, _, _ = iso_env
    ask, label, metric, _ = daily_objects
    other, _, _ = await _companion(session, label, monkeypatch)
    first = await ask(f"1050{label} 12月21日的{metric}和{other}分别是多少？")
    await snapshots(session, first, 2)
    changed = await ask(f"改成1051{label}，12月22日呢？", follow=True)
    results = await snapshots(session, changed, 2)
    assert {snap[meaning.OPTION]["metric_key"] for snap in results} == {"reported_value", "companion"}
    for snap in results:
        scope = snap[meaning.OPTION]
        assert scope["start"] == scope["end"] == "2026-12-22"
        assert "L_B" in snap["sql"] and "L_A" not in snap["sql"]
        assert snap["rows"] == [[1 if scope["unit"] in ("件", "笔") else 97]]
    only = await ask(f"只看{other}呢？", follow=True)
    snap, = await snapshots(session, only)
    assert "L_B" in snap["sql"] and snap[meaning.OPTION]["metric_key"] == "companion"
    assert snap["rows"] == [[1 if label == "门店" else 97]]


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_breakdown_then_exclude_preserves_unlisted_members(iso_env, daily_objects):
    session, _, tmp = iso_env
    ask, label, metric, _ = daily_objects
    first = await ask(f"12月22日的{metric}一共多少？")
    await snapshots(session, first)
    grouped = await ask(f"按{label}分组呢？", follow=True)
    by_object, = await snapshots(session, grouped)
    assert {r[0] for r in by_object["rows"]} == {"1050" + label, "1051" + label}
    await snapshots(session, await ask("合起来看", follow=True))
    with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
        db.execute("INSERT INTO facts VALUES ('2026-12-22', 'new', 61, 1, 100)")
        db.execute("INSERT INTO facts VALUES ('2026-12-22', 'L_A', 1000, 0, 100)")
    excluded = await ask(f"去掉1051{label}呢？", follow=True)
    shot, = await snapshots(session, excluded)
    assert shot["rows"] == [[{"工厂": 71, "门店": 213, "网点": 3}[label]]]
    assert "排除" in excluded["answer"] and "1051" in excluded["answer"]
    assert "L_B" in shot["sql"] and "L_A" not in shot["sql"]
    assert "site" not in str(excluded["meta"]["questionScope"])
    await _assert_asked(await ask(f"再排除9999{label}", follow=True))
    day, = await snapshots(session, await ask("改为12月21日", follow=True))
    assert "L_B" in day["sql"] and day["rows"] == [[1 if label == "网点" else 92]]
    included, = await snapshots(session, await ask(f"换成1050{label}呢？", follow=True))
    assert "L_A" in included["sql"] and "L_B" not in included["sql"]
    assert included["rows"] == [[1 if label == "网点" else 92]]
