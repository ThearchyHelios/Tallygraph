"""Business dates must mean the same thing in questions and attribution."""
from datetime import date

import pytest
from sqlalchemy import event, select

from app.api import deps
from app.chat import clarification, meaning
from app.chat.metric_set import resolve
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingPublishSnapshot, ModelingWorkspace
from app.monitoring.plan_engine import validate_plan
from app.semantics.publication import comparable_contexts
from tests.test_chat_metric_set import setup_metrics
from tests.test_definition_guide import CASES
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_plan_engine import retail, run


async def register(session, key, settings):
    row = await session.scalar(select(SemanticMetric).filter_by(key=key))
    ws = ModelingWorkspace(name=row.name, source_ids=[row.source_id], status="published", active_snapshot_version=1)
    session.add(ws)
    await session.flush()
    row.owner_workspace_id = ws.id
    session.add(ModelingCandidate(
        workspace_id=ws.id, candidate_key=key, target_ref=key, kind="metric", label=row.name, status="published",
        baseline_payload={"technical": {"source_id": row.source_id, "table_name": row.table_name}},
    ))
    snapshot = ModelingPublishSnapshot(workspace_id=ws.id, snapshot_version=1, request_id=key, status="committed",
                                       applied_summary={"effective_business_settings": settings})
    session.add(snapshot)
    await session.flush()
    return snapshot


@pytest.mark.parametrize("scene,changed", [
    (CASES[0], {"calendar_ref": "workdays_mon_fri"}),
    (CASES[1], {"shift_mode": "two_shift"}),
    (CASES[2], {"non_working_dates": ["2026-12-20"]}),
    (CASES[0], {"non_working_days": ["Sun"]}),
    (CASES[1], {"business_day_cutoff_hour": 6}),
    (CASES[2], {"timezone": "America/Los_Angeles"}),
    (CASES[0], {"business_day_cutoff_hour": "invalid"}),
    (CASES[1], {"business_day_cutoff_hour": 0.3}),
    (CASES[2], {"non_working_days": [None]}),
    (CASES[0], {"non_working_dates": ["2026-02-29"]}),
])
async def test_group_uses_a_common_business_calendar_and_rechecks_before_followup(iso_env, scene, changed):
    session, _, _ = iso_env
    sid, first, other = await setup_metrics(iso_env, scene)
    question = f"2026年12月20日{first}和{other}分别是多少？"
    subject = clarification.Subject(question, meaning.question_period(question, date(2026, 12, 21)))
    snapshot = await register(session, "other_total", {"calendar_ref": "standard_daily", "shift_mode": "none"})
    saved, scope, error = await resolve(session, subject, [sid], None)
    assert not error and len(scope["metrics"]) == 2
    snapshot.applied_summary = {"effective_business_settings": changed}
    await session.flush()
    for read in (subject, clarification.Subject.load(saved.dump())):
        _, scope, error = await resolve(session, read, [sid], None)
        assert not scope and any(word in error for word in ("日历", "切日", "时区"))
    snapshot.applied_summary = {"effective_business_settings": {"timezone": "Asia/Shanghai"}}
    await session.flush()
    assert (await resolve(session, subject, [sid], None))[1]["start"] == "2026-12-20"


async def test_mismatched_child_calendar_stops_a_plan_before_reading_values(iso_env):
    session, client, _ = iso_env
    total, count, average = await retail(session, client)
    nodes = [dict(id="sales", kind="formula", label="成交量与客单价", operation="product",
                  operands=[count, average])]
    owner = await session.scalar(select(SemanticMetric.owner_workspace_id).filter_by(key=count))
    snapshot = await session.scalar(select(ModelingPublishSnapshot).filter_by(workspace_id=owner))
    old = snapshot.applied_summary
    snapshot.applied_summary = {**old, "effective_business_settings": {
        **old["effective_business_settings"], "non_working_dates": ["2026-04-01"]}}
    await session.flush()
    issues = await validate_plan(session, metric_key=total, draft={"title": "营业复查", "nodes": nodes},
                                 principal=deps.current_principal())
    assert issues and "日历" in issues[0]
    blocked = await run(session, total, nodes)
    assert blocked["status"] != "passed" and not blocked.get("evidence") and not blocked["results"]
    snapshot.applied_summary = old
    await session.flush()
    verified = await run(session, total, nodes)
    assert verified["status"] == "passed" and (verified["base_value"], verified["target_value"]) == (48, 40)


async def test_calendar_comparison_is_set_based_and_reuses_one_published_read(iso_env):
    session, _, _ = iso_env
    await setup_metrics(iso_env, CASES[0])
    await register(session, "eligible_total", {"non_working_days": ["Sat", "Sun"],
                                              "non_working_dates": ["2026-01-01", "2026-01-02"]})
    await register(session, "other_total", {"non_working_days": ["sun", "sat"],
                                           "non_working_dates": ["2026-01-02", "2026-01-01"]})
    keys = {"eligible_total", "other_total"}
    metrics = (await session.scalars(select(SemanticMetric).where(SemanticMetric.key.in_(keys)))).all()
    reads = []
    engine = session.bind.sync_engine

    def count(conn, cursor, statement, params, context, many):
        reads.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        contexts = await comparable_contexts(session, metrics)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(reads) == 1
    assert set(contexts) == keys and all(c["rule"]["skip_weekends"] for c in contexts.values())
