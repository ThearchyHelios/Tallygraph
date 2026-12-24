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
from tests.test_chat_watch_question import reader  # noqa: F401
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


@pytest.mark.parametrize(("daily_objects", "dimension", "ignored", "included"), [
    (SCENES[0], "班次", "夜班", "白班"),
    (SCENES[1], "渠道", "直营店", "加盟店"),
    (SCENES[2], "服务类型", "次日达", "当日达"),
], indirect=["daily_objects"])
async def test_independent_dimensions_and_yearly_comparison(iso_env, daily_objects, dimension, ignored, included, reader):
    from app.data.introspect import introspect
    from app.db.models import DataSource
    from app.db.models_metrics import SemanticMetric
    from app.db.models_ontology import CanonicalEntity

    session, _, tmp = iso_env
    ask, label, metric, original = daily_objects
    with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
        db.execute("ALTER TABLE facts ADD COLUMN segment TEXT DEFAULT 'normal'")
        db.execute("UPDATE facts SET segment = 'special' WHERE amount = 80")
    definition = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
    source = await session.get(DataSource, definition.source_id)
    source.schema_cache = await introspect(source)
    entity = CanonicalEntity(key="segment", label=dimension, bindings=[
        dict(source_id=source.id, source_name=source.name, table_name="facts", column_name="segment", status="confirmed")
    ], members=[dict(value=v, label=v, source_codes={source.name: raw})
                for v, raw in ((ignored, "special"), (included, "normal"))])
    session.add(entity)
    definition.dimensions = [*definition.dimensions,
                             dict(key="category", label=dimension, column="segment", entity_key=entity.key)]
    await session.commit()
    first, = await snapshots(session, await ask(f"1050{label} 12月22日的{metric}是多少？"))
    assert first["rows"] == [[original]]
    excluded, = await snapshots(session, await ask(f"去掉{ignored}呢？", follow=True))
    current = 1 if label == "网点" else 72
    assert excluded["rows"] == [[current]]
    assert "L_A" in excluded["sql"] and "special" in excluded["sql"]
    assert excluded[meaning.OPTION]["metric_exclusions"] == ["category"]
    comparison, = await snapshots(session, await ask("那跟去年同期比呢？", follow=True))
    baseline = 1 if label == "网点" else 88
    assert comparison["rows"] == [["2025-12-22", baseline, None], ["2026-12-22", current, current - baseline]]
    assert comparison["sql"].count("special") == 2 and comparison["sql"].count("L_A") == 2
    await snapshots(session, await ask("取消对比", follow=True))
    result = await ask(f"只看{included}", follow=True)
    positive, = await snapshots(session, result)
    assert "normal" in positive["sql"] and "special" not in positive["sql"] and "L_A" in positive["sql"]
    assert positive["rows"] == [[current]] and not positive[meaning.OPTION].get("metric_exclusions")
    from app.db.models_monitoring import MetricWatch
    from tests.test_chat_watch_question import save, selected, settings

    draft = await selected(session, reader, result)
    path, pinned = await save(session, reader, result, settings(draft), 1)
    assert pinned.scope == {"category": "normal", "site": "L_A"}
    watch = await session.scalar(select(MetricWatch).filter_by(id=pinned.watch_id))
    names = {(d["dimension"], d["value"]): d["name"] for d in watch.draft_config["question_labels"]}
    assert "1050" in names["site", "L_A"] and label in names["site", "L_A"]
    assert included in names["category", "normal"]
    replay = await reader.post(path + "/replay", json=dict(version=1, start_period="2026-12-21", end_period="2026-12-22"))
    assert replay.status_code == 200, replay.text
    assert replay.json()["daily_details"][-1]["value"] == current
    removed, = await snapshots(session, await ask(f"取消{dimension}筛选", follow=True))
    assert "L_A" in removed["sql"] and "segment" not in removed["sql"]
    assert removed["rows"] == [[original]]
