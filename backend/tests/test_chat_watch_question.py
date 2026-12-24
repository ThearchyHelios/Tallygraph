"""An ordinary reader can keep watching exactly the result that was checked."""
import os

import pytest
from sqlalchemy import delete, select

from app.db.models import DataSource, RunEvent
from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.db.models_ontology import CanonicalEntity
from tests.fakes import auth_env
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


WATCHES = "/api/monitoring/watches"


def offer(turn):
    return "/api/monitoring/questions/" + turn["id"] + "/watch-draft"


@pytest.fixture
async def reader(daily_objects):
    client = await auth_env.login("reader")
    try:
        yield client
    finally:
        await client.aclose()


def settings(draft, **pick):
    return dict(
        from_question=dict(turn_id=draft["turn_id"], **pick), definition_ref=draft["ref"],
        metric_key=draft["metric_key"], grain=draft["grain"], timezone=draft["timezone"],
        baseline={"kind": "previous_period"}, rule={"threshold_delta": 1, "change_unit": "abs"},
        schedule={"cron": "0 8 * * *"}, budget={"max_llm_calls": 0},
    )


async def selected(session, reader, turn):
    assert turn["run_id"] and turn["meta"]["queries"] == 1 and turn["meta"]["evidence"], turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert turn["meta"]["usage"]["copilot"]["output_tokens"] > 0
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
    result = await reader.get(offer(turn))
    assert result.status_code == 200, result.text
    draft = result.json()
    assert draft["watches"] == []
    assert draft["start"] == draft["end"] == "2026-12-22" and draft["grain"] == "day"
    assert draft["edition"] == turn["meta"]["questionScope"]["metric_version"]
    assert draft["name"] == turn["meta"]["questionScope"]["metric_name"]
    assert all(word not in result.text for word in ("L_A", "L_B", "location", "biz_day", "valid ="))
    assert not await session.scalar(select(MetricWatch.id))
    return draft


async def create(reader, config):
    return await reader.post(WATCHES, json=dict(name="问数结果持续跟踪", metric_key=config["metric_key"],
                                                draft_config=config))


async def save(session, reader, turn, config, count):
    result = await reader.post(WATCHES + "/preview-draft", json={"config": config})
    assert result.status_code == 200 and result.json()["valid"], result.text
    assert result.json()["target_preview"]["estimated_checks_per_run"] == count
    assert not await session.scalar(select(MetricWatch.id))
    response = await create(reader, config)
    assert response.status_code == 201, response.text
    watch = response.json()
    assert watch["owner"] == "reader" and watch["state"] == "draft" and not watch["active_version"]
    path = WATCHES + "/" + watch["id"]
    version = await reader.post(path + "/versions", json=dict(expected_revision=watch["revision"], config=config))
    assert version.status_code == 201, version.text
    pinned = await session.scalar(select(MetricWatchVersion).filter_by(watch_id=watch["id"], version=1))
    assert pinned.metric_version == turn["meta"]["questionScope"]["metric_version"]
    assert pinned.grain == "day" and pinned.execution_principal_ref == "reader" and not pinned.notifications
    assert (await reader.get(path)).json()["state"] == "draft"
    linked = (await reader.get(offer(turn))).json()["watches"]
    assert linked == [{"name": watch["name"], "id": watch["id"], "state": "draft"}]
    return path, pinned


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_reader_replays_the_original_scoped_answer(iso_env, daily_objects, reader):
    session, _, _ = iso_env
    ask, label, term, expected = daily_objects
    turn = await ask(f"1050{label} 12月22日的{term}是多少？")
    draft = await selected(session, reader, turn)
    assert draft["filters"] and "1050" in draft["filters"][0] and not draft["objects"]
    cfg = settings(draft)
    for unsafe in (dict(scope={}), dict(grain="month"), dict(metric_key="different"),
                   dict(calendar_ref="holiday"), dict(rule={"business_day_cutoff_hour": 20}),
                   dict(monitoring_target={"mode": "both", "split_by": ["site"]})):
        assert (await create(reader, {**cfg, **unsafe})).status_code == 409
    path, pinned = await save(session, reader, turn, cfg, 1)
    assert pinned.scope == {"site": "L_A"}
    result = await reader.post(path + "/replay", json=dict(version=1, start_period="2026-12-21", end_period="2026-12-22"))
    assert result.status_code == 200, result.text
    assert result.json()["daily_details"][-1]["value"] == expected


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_reader_can_confirm_one_or_more_verified_groups(iso_env, daily_objects, reader):
    session, _, _ = iso_env
    ask, label, term, _ = daily_objects
    turn = await ask(f"帮我看下12月22日的{term}，按{label}分组")
    draft = await selected(session, reader, turn)
    refs = {i["label"]: i["ref"] for i in draft["objects"]}
    assert set(refs) == {"1050" + label, "1051" + label}
    first = refs["1050" + label]
    for objects in ([], [first, first], ["1050"], [first, "L_B"]):
        assert (await create(reader, settings(draft, objects=objects))).status_code == 409
    one = await reader.post(WATCHES + "/preview-draft", json={"config": settings(draft, objects=[first])})
    assert one.status_code == 200, one.text
    assert one.json()["target_preview"]["estimated_checks_per_run"] == 1, one.text
    path, pinned = await save(session, reader, turn, settings(draft, objects=list(refs.values())), 2)
    target = pinned.rule_config["monitoring_target"]
    assert target["mode"] == "per_object" and target["new_object_policy"] == "require_approval"
    assert {o["site"] for o in target["object_snapshot"]} == {"L_A", "L_B"}


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True, ids=["retail"])
@pytest.mark.parametrize("changed", ["version", "grants", "member", "masked"])
async def test_stale_or_private_answer_cannot_launch_a_watch(iso_env, daily_objects, reader, changed):
    session, _, _ = iso_env
    ask, *_ = daily_objects
    turn = await ask("1050门店 12月22日的实收金额是多少？")
    draft = await selected(session, reader, turn)
    cfg = settings(draft)
    other = await auth_env.login("reviewer")
    try:
        assert (await other.get(offer(turn))).status_code == 403
        assert (await create(other, cfg)).status_code == 403
    finally:
        await other.aclose()
    saved = await create(reader, cfg)
    assert saved.status_code == 201, saved.text
    path = WATCHES + "/" + saved.json()["id"]
    revision = {"expected_revision": saved.json()["revision"]}
    widened = await reader.patch(path, json={**revision, "draft_config": {"scope": {}}})
    assert widened.status_code == 409, widened.text
    if changed == "version":
        metric = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
        metric.version += 1
    elif changed == "masked":
        source = await session.scalar(select(DataSource).filter_by(name="daily_reports"))
        source.options = {**(source.options or {}), "mask_columns": ["location"]}
    elif changed == "member":
        entity = await session.scalar(select(CanonicalEntity).filter_by(key="location"))
        entity.members = [{**member, "source_codes": {"daily_reports": "L_B" if member["value"] == "1050" else "L_A"}}
                          for member in entity.members]
    else:
        await session.execute(delete(AppGrant).where(AppGrant.principal == "reader"))
    await session.commit()
    assert (await reader.get(offer(turn))).status_code == 409
    assert (await create(reader, cfg)).status_code == 409
    assert (await reader.post(path + "/versions", json=revision)).status_code in (403, 404, 409)
    assert not await session.scalar(select(MetricWatchVersion.id))


@pytest.mark.parametrize("daily_objects", [SCENES[2]], indirect=True, ids=["logistics"])
async def test_all_authorized_objects_need_a_separate_confirmation(iso_env, daily_objects, reader):
    session, _, _ = iso_env
    ask, *_ = daily_objects
    turn = await ask("12月22日的签收件数是多少？")
    draft = await selected(session, reader, turn)
    assert not draft["filters"] and not draft["objects"]
    assert (await create(reader, settings(draft))).status_code == 409
    _, pinned = await save(session, reader, turn, settings(draft, confirm_all=True), 1)
    assert pinned.scope == {}


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True, ids=["retail"])
@pytest.mark.parametrize("case", ["excluded", "year_over_year"])
async def test_unsupported_followup_cannot_be_monitored_as_a_positive_lookup(
    iso_env, daily_objects, reader, case, monkeypatch,
):
    session, _, _ = iso_env
    ask, label, term, _ = daily_objects
    if case == "excluded":
        await ask(f"12月22日的{term}一共多少？")
        turn = await ask(f"去掉1051{label}呢？", follow=True)
        expected = "排除"
    else:
        from tests.test_chat_intent_compare_reply import _reader

        _reader(monkeypatch, label, "12月22日")
        await ask(f"1050{label}12月22日的{term}是多少？")
        turn = await ask("和去年同期比呢？", follow=True)
        expected = "不相邻"
    assert turn["run_id"] and turn["meta"].get("evidence"), turn["answer"]
    blocked = await reader.get(offer(turn))
    assert blocked.status_code == 409 and expected in blocked.json()["detail"], blocked.text
    response = await create(reader, dict(metric_key="reported_value", from_question=dict(turn_id=turn["id"])))
    assert response.status_code == 409 and expected in response.json()["detail"]
    assert not await session.scalar(select(MetricWatch.id))
