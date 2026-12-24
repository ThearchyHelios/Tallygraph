"""Check what was approved, what was executed, and what remains valid for diagnosis."""
import os

import pytest
from sqlalchemy import select

from app.chat import job, meaning
from app.chat.attribution_scope import comparison
from app.core.artifact_store import load
from app.db.models import Artifact, ConversationTurn, DataSource, Run, RunEvent
from app.db.models_metrics import SemanticMetric
from app.engine.runner import run_manager
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.semantics.directory import metric_entries
from app.semantics.execution import BINDINGS, RECEIPT, capture_scope
from app.tools.metrics import run_metric_query
from app.tools.registry import ToolContext
from tests.test_calendar_comparability import register
from tests.test_chat_metric_set import setup_metrics
from tests.test_chat_turns import _ask, _conversation
from tests.test_definition_continuity import _publish
from tests.test_definition_guide import CASES
from tests.test_metric_execution import query_scope
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.watch_browser_provider import configure_watch_provider


@pytest.fixture
async def running(iso_env):
    await run_manager.setup()
    try:
        yield iso_env
    finally:
        await job.shutdown()
        await run_manager.shutdown()


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
@pytest.mark.parametrize("depth", ["fast", "deep"])
async def test_approved_metric_and_evidence_stay_bound_through_diagnosis(running, scene, depth):
    iso_env = running
    session, client, _ = iso_env
    sid, name, _ = await setup_metrics(iso_env, scene)
    snapshot = await register(session, "eligible_total", {"business_day_cutoff_hour": 3})
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        await configure_watch_provider(session, model)
    await session.commit()
    entry, = await metric_entries(session, [sid], keys=["eligible_total"])
    cid = await _conversation(client, "核对" + name)
    tid = await _ask(client, cid, f"2026年12月20日{name}合计多少？", depth=depth, auto_route=False,
                     definition_ref=entry.ref, datasource_ids=[sid])
    await job.manager.wait(tid, timeout=75)
    turn = await session.get(ConversationTurn, tid)
    assert turn.status == "done" and turn.run_id, (turn.status, turn.answer[:150])
    run = await session.get(Run, turn.run_id)
    assert run.status == "succeeded"
    if model:
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=run.id, type="llm.end"))
        assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
    assert BINDINGS not in turn.meta["questionScope"] and "source_id" not in turn.meta["questionScope"]
    issued = run.options[BINDINGS]["eligible_total"]
    assert issued["definition_ref"] == entry.ref and issued["source_id"] == sid
    shot, = (await session.scalars(select(Artifact.id).filter_by(run_id=run.id, kind="query_snapshot"))).all()
    evidence = load(shot)
    assert evidence[RECEIPT] == issued
    assert evidence[meaning.OPTION] == run.options[meaning.OPTION]
    assert evidence["rows"] == [[1 if scene[0] == "subscriptions" else 53]]
    assert (await comparison(session, turn)).choose("eligible_total")
    check = DiagnosisRequest(metric_key="eligible_total", mode="check", base_period="2026-12-20",
                             target_period="2026-12-21", expected_binding=issued, origin_kind="chat_turn")
    report = await execute_metric_diagnosis(session, check)
    assert report["verification_context"][RECEIPT] == issued
    snapshot.applied_summary = {"effective_business_settings": {"business_day_cutoff_hour": 7}}
    await session.commit()
    assert (await comparison(session, turn)).reason
    with pytest.raises(ValueError, match="日历"):
        await execute_metric_diagnosis(session, check)
    assert "查询失败" in await run_metric_query(ToolContext(run_options=run.options), "eligible_total")
    assert load(shot) == evidence


@pytest.mark.parametrize("change", ["guidance", "connection", "calculation"])
async def test_no_same_edition_substitution_after_choice(iso_env, change):
    session, client, _ = iso_env
    sid, _, _ = await setup_metrics(iso_env, CASES[0])
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    scope = query_scope(metric)
    saved = await capture_scope(session, scope)
    ctx = ToolContext(run_options={meaning.OPTION: scope, BINDINGS: saved})
    version = metric.version
    if change == "guidance":
        target = {"ref": saved[metric.key]["definition_ref"], "datasource_ids": [sid]}
        await _publish(client, target, "核对收款归属", changes={"owner": "收入核对组"})
    elif change == "connection":
        source = await session.get(DataSource, sid)
        source.database += ".other"
    else:
        metric.filter_sql = ""
    await session.commit()
    assert metric.version == version
    assert "重新核对" in await run_metric_query(ctx, metric.key)
