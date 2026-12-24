"""A suggested name can refer to different authorized calculations."""
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import delete, select

from app.chat import intent
from app.core.artifact_store import load
from app.db.base import SessionLocal
from app.db.models import Artifact, Run
from app.db.models_apps import AppGrant
from app.providers import mock_model
from tests.test_chat_clarification import _ask, _assert_asked
from tests.test_chat_definition_choice import click, definitions, prepare
from tests.test_chat_published_calendar import assistant  # noqa: F401
from tests.test_chat_turns import _conversation, _done, people  # noqa: F401
from tests.test_chat_user_caliber import _child_runs
from tests.test_ledger_nlchange import _grant_app, cleanup_own_rows, engine_up, runs_total  # noqa: F401
from tests.test_metric_promotion import sales_source  # noqa: F401


@pytest.mark.parametrize("name,phrase,expr,issued,independent", [
    ("实收金额", "实际收到的钱", "SUM(paid)", 895, 95),
    ("已解决工单数", "已经处理完的工单数量", "COUNT(*)", 4, 3),
    ("活跃会员数", "活跃的会员人数", "COUNT(DISTINCT party)", 2, 2),
], ids=["retail", "support", "subscriptions"])
async def test_confirm_a_suggestion_by_its_source(
    people, sales_source, assistant, monkeypatch, name, phrase, expr, issued, independent,
):
    reader = people["uma"]
    _, asset, metric = await prepare(people["bob"], sales_source, name, expr)
    grant = await _grant_app(asset["workflow_id"], 1, who="uma")
    if not assistant:
        async def suggest(*args, **kwargs):
            return intent.Reading(kind="lookup", metrics=[name], metric_text=phrase, date_text="2026年9月"), {}

        def query(self, messages):
            if any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="已核对")
            return AIMessage(content="", tool_calls=[dict(name="metric_query", id="q", args={"metric": metric.key})])

        monkeypatch.setattr(intent, "read", suggest)
        monkeypatch.setattr(mock_model.MockChatModel, "_decide", query)

    for kind in ("published", "metric", "revoked"):
        before = await runs_total()
        cid = await _conversation(reader)
        first = await _ask(reader, cid, [sales_source], f"2026年9月的{phrase}是多少？")
        await _assert_asked(first)
        assert first["meta"]["intent"]["kind"] == "lookup"
        assert first["meta"]["asked"].get("compareDefinitions"), first["answer"]
        assert name in first["answer"] and "2026年9月" in first["answer"]
        if assistant:
            assert first["meta"]["usage"]["copilot"]["output_tokens"] > 0
            assert any(assistant.model in key for key in assistant.observed[-1]["by_model"])
        published, local = await definitions(reader, first)
        assert published["kind"] == "published" and local["kind"] == "metric"
        assert published["inclusion"] == "含撤销记录" and local["inclusion"] != published["inclusion"]
        assert await runs_total() == before
        if kind == "revoked":
            async with SessionLocal() as db:
                await db.execute(delete(AppGrant).where(AppGrant.app_id == grant))
                await db.commit()
            response = await reader.get(f"/api/chat/turns/{first['id']}/definitions")
            assert response.status_code == 409 and "含撤销记录" not in response.text
            attempt = await click(reader, cid, [sales_source], first, 0)
            if attempt.status_code == 202:
                tid = attempt.json()["turn_id"]
                await _done(tid)
                turn = (await reader.get(f"/api/chat/turns/{tid}")).json()["turn"]
                assert not turn["run_id"] and not turn["meta"].get("queries")
                assert "授权" in turn["error"] and "含撤销记录" not in turn["error"]
            else:
                assert attempt.status_code in (403, 409)
            assert await runs_total() == before
            continue
        choice = local if kind == "metric" else published
        turn = await _ask(reader, cid, [sales_source], choice["option"])
        expected = independent if kind == "metric" else issued
        assert turn["run_id"] and str(expected) in turn["answer"], turn["answer"]
        async with SessionLocal() as db:
            parent = await db.get(Run, turn["run_id"])
            assert parent.started_by == "uma" and parent.status == "succeeded"
            if kind == "published":
                run, = await _child_runs(parent.id)
                assert run.workflow_id == asset["workflow_id"] and run.version == 1
                assert run.input == {"start": "2026-09-01", "end": "2026-10-01"}
            else:
                run = parent
                scope = turn["meta"]["questionScope"]
                assert scope["metric_name"] == name and scope["start"] == "2026-09-01" and scope["end"] == "2026-09-30"
            shot = (await db.scalars(select(Artifact.id).filter_by(run_id=run.id, kind="query_snapshot"))).one()
            assert load(shot)["rows"] == [[expected]]
