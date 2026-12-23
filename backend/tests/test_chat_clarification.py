"""问数的澄清选项和时间追问须沿用服务端记录的口径、版本和数据范围。"""
from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.chat import job, meaning
from app.core.artifact_store import load
from app.db.base import SessionLocal
from app.db.models import Artifact, Run
from app.db.portable import json_text
from app.providers import mock_model
from tests.fixtures.sources import drop_source
from tests.test_direct_ask_and_metrics import _create_park_fixture, _engine_lifecycle, client  # noqa: F401


_ALL = "全园有效客流"
_WEST = "西区有效客流"
_DAILY = {
    _ALL: [["2026-11-09", 2000], ["2026-11-10", 2400]],
    _WEST: [["2026-11-09", 1200], ["2026-11-10", 1500]],
}


@pytest.fixture
async def park_chat(client, tmp_path, monkeypatch):
    fx = await _create_park_fixture(tmp_path)
    try:
        metrics = {}
        for key, name, condition in [
            ("park_visits", _ALL, "status = 1"),
            ("west_visits", _WEST, "status = 1 AND zone_code = 'Z_WEST_04'"),
        ]:
            response = await client.post("/api/semantic-metrics", json={
                "key": key, "name": name, "aliases": ["客流", "一线到访量", "二次进园人次"], "unit": "人次",
                "source_id": fx["id"], "table_name": "park_traffic_daily",
                "sql_expression": "SUM(net_visitors)", "date_column": "stat_date", "filter_sql": condition,
            })
            assert response.status_code == 201, response.text
            metrics[name] = response.json()["metric"]

        # 模型只发起指标工具调用，不能靠它补上上轮用户选过的指标和日期。
        def decide(self, messages):
            if any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="按查询结果回答。")
            return AIMessage(content="", tool_calls=[
                dict(name="metric_query", id="visits", args={"metric": "park_visits"}),
            ])

        monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
        conv = await client.post("/api/conversations", json={"kind": "chat", "title": "核对客流口径"})
        assert conv.is_success, conv.text
        yield conv.json()["id"], fx["id"], metrics
    finally:
        await drop_source(fx["id"])


async def _ask(client, cid, sources, question, *, retry_of=None):
    response = await client.post("/api/chat/turns", json={
        "conversation_id": cid, "depth": "fast", "auto_route": True,
        **({"datasource_ids": sources} if sources is not None else {}),
        **({"retry_of": retry_of, "mode": "retry"} if retry_of else {"question": question}),
    })
    assert response.status_code == 202, response.text
    tid = response.json()["turn_id"]
    if retry_of:
        assert tid == retry_of
    await job.manager.wait(tid, timeout=30)
    result = await client.get(f"/api/chat/turns/{tid}")
    assert result.status_code == 200, result.text
    turn = result.json()["turn"]
    assert turn["question"] == question
    assert turn["status"] == "done" and turn["job"]["status"] == "succeeded", turn["error"]
    return turn


async def _assert_asked(turn, *, prior_runs=()):
    assert not turn["run_id"] and not turn["meta"].get("queries") and not turn["meta"].get("evidence")
    assert turn["answer"] and turn["answer"] == turn["meta"]["asked"]["question"]
    async with SessionLocal() as session:
        runs = await session.scalars(select(Run.id).where(json_text(Run.origin, "turn_id") == turn["id"]))
        assert set(runs) == set(prior_runs)


@pytest.fixture
async def pending(client, park_chat):
    cid, source, metrics = park_chat
    turn = await _ask(client, cid, [source], "2026年11月9日至10日客流一共多少？")
    await _assert_asked(turn)
    options = turn["meta"]["asked"]["options"]
    assert len(options) == 2 and set(options) == set(metrics)
    return turn


async def _assert_answer(client, turn, metric, grain):
    daily = _DAILY[metric["name"]]
    expected = daily if grain == "day" else [[sum(row[1] for row in daily)]]
    public = dict(start="2026-11-09", end="2026-11-10", grain=grain,
                  metric_name=metric["name"], metric_version=1, unit="人次")
    assert turn["meta"]["questionScope"] == public
    assert turn["meta"]["queries"] == 1 and turn["meta"]["evidence"]
    assert all(str(row[-1]) in turn["answer"].replace(",", "") for row in expected)
    async with SessionLocal() as session:
        run = await session.get(Run, turn["run_id"])
        assert run.status == "succeeded" and run.origin["turn_id"] == turn["id"]
        scope = dict(public, metric_id=metric["id"], metric_key=metric["key"])
        assert run.options[meaning.OPTION] == scope
        shot, = (await session.scalars(select(Artifact.id).where(
            Artifact.run_id == run.id, Artifact.kind == "query_snapshot"))).all()
        actual = load(shot)
        assert actual[meaning.OPTION] == scope
        # 测试库中的有效行刚好都在这两天内，单看结果无法发现遗漏的日期过滤。
        assert "2026-11-09" in actual["sql"] and "2026-11-11" in actual["sql"]
        assert actual["rows"] == expected
    verified = await client.get(f"/api/runs/{turn['run_id']}/verify")
    assert verified.status_code == 200 and verified.json()["ok"], verified.text


@pytest.mark.parametrize("name", [_ALL, _WEST])
async def test_metric_option_then_daily_followup_queries_the_chosen_definition(client, park_chat, pending, name):
    cid, source, metrics = park_chat
    selected = next(label for label in pending["meta"]["asked"]["options"] if label == name)
    total = await _ask(client, cid, [source], selected)
    await _assert_answer(client, total, metrics[name], "total")
    daily = await _ask(client, cid, [source], "按天看")
    await _assert_answer(client, daily, metrics[name], "day")
    assert total["run_id"] != daily["run_id"]


@pytest.mark.parametrize("alias", ["一线到访量", "二次进园人次"])
async def test_metric_name_keeps_its_initial_character_through_a_choice(client, park_chat, monkeypatch, alias):
    from datetime import date

    monkeypatch.setattr(meaning, "business_day", lambda *_: date(2026, 11, 18))
    cid, source, metrics = park_chat
    pending = await _ask(client, cid, [source], f"上周{alias}每天有多少？")
    await _assert_asked(pending)
    assert set(pending["meta"]["asked"]["options"]) == set(metrics)
    selected = await _ask(client, cid, [source], _WEST)
    assert selected["meta"]["queries"] == 1 and selected["meta"]["evidence"]
    scope = selected["meta"]["questionScope"]
    assert (scope["start"], scope["end"], scope["grain"]) == ("2026-11-09", "2026-11-15", "day")
    assert all(str(row[1]) in selected["answer"].replace(",", "") for row in _DAILY[_WEST])
    sunday = await _ask(client, cid, [source], "那上周日呢？")
    scope = sunday["meta"]["questionScope"]
    assert scope["start"] == scope["end"] == "2026-11-15"
    assert scope["metric_name"] == _WEST


@pytest.mark.parametrize("action", ["select", "followup", "retry"])
async def test_changed_definition_requires_reconfirmation_before_query(client, park_chat, pending, action):
    cid, source, metrics = park_chat
    metric = metrics[_WEST]
    if action != "select":
        total = await _ask(client, cid, [source], _WEST)
        await _assert_answer(client, total, metric, "total")
    updated = await client.put(f"/api/semantic-metrics/{metric['id']}", json={
        "expected_version": 1, "filter_sql": "status = 1",
    })
    assert updated.status_code == 200 and updated.json()["metric"]["version"] == 2, updated.text
    if action == "retry":
        turn = await _ask(client, cid, None, _WEST, retry_of=total["id"])
        await _assert_asked(turn, prior_runs=[total["run_id"]])
    else:
        turn = await _ask(client, cid, [source], "按天看" if action == "followup" else _WEST)
        await _assert_asked(turn)


@pytest.mark.parametrize("answer", ["第二个", _WEST])
async def test_changing_source_scope_invalidates_the_last_options(client, park_chat, pending, answer):
    cid, _, _ = park_chat
    # 放宽到所有数据源后原指标仍然可见，单凭指标存在不能继续用原来的选项。
    turn = await _ask(client, cid, [], answer)
    await _assert_asked(turn)
    assert not turn["meta"]["asked"].get("options")


@pytest.mark.parametrize("action", ["followup", "retry"])
async def test_explicit_scope_change_cannot_reuse_a_confirmed_choice(client, park_chat, pending, action):
    cid, source, metrics = park_chat
    total = await _ask(client, cid, [source], _WEST)
    await _assert_answer(client, total, metrics[_WEST], "total")
    if action == "retry":
        turn = await _ask(client, cid, [], _WEST, retry_of=total["id"])
        await _assert_asked(turn, prior_runs=[total["run_id"]])
    else:
        turn = await _ask(client, cid, [], "按天看")
        await _assert_asked(turn)


async def test_retry_uses_server_scope_even_after_client_resets_it(client, park_chat, pending):
    cid, source, metrics = park_chat
    total = await _ask(client, cid, [source], _WEST)
    await _assert_answer(client, total, metrics[_WEST], "total")
    patched = await client.patch(f"/api/conversations/{cid}/turns/{total['id']}", json={
        "meta": {**total["meta"], "scope": []},
    })
    assert patched.status_code == 200, patched.text
    retried = await _ask(client, cid, None, _WEST, retry_of=total["id"])
    assert retried["meta"].get("scope") == total["meta"]["scope"]
    assert retried["run_id"] != total["run_id"]
    await _assert_answer(client, retried, metrics[_WEST], "total")


async def test_client_metadata_cannot_reorder_options_or_replace_the_confirmed_scope(client, park_chat, pending):
    cid, source, metrics = park_chat
    first, second = pending["meta"]["asked"]["options"]
    meta = {**pending["meta"], "asked": {**pending["meta"]["asked"], "options": [second, first]}}
    patched = await client.patch(f"/api/conversations/{cid}/turns/{pending['id']}", json={"meta": meta})
    assert patched.status_code == 200, patched.text
    total = await _ask(client, cid, [source], "第二个")
    await _assert_answer(client, total, metrics[second], "total")

    forged = dict(total["meta"]["questionScope"], start="2026-11-10", metric_name=first,
                  metric_id=metrics[first]["id"], metric_key=metrics[first]["key"])
    patched = await client.patch(f"/api/conversations/{cid}/turns/{total['id']}", json={
        "meta": {**total["meta"], "questionScope": forged},
    })
    assert patched.status_code == 200, patched.text
    daily = await _ask(client, cid, [source], "按天看")
    await _assert_answer(client, daily, metrics[second], "day")
