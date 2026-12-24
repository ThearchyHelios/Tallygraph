"""An exact business choice must not reload workflow graphs or reuse a stale cached row."""
from contextlib import contextmanager

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select, update

from app.chat.definitions import directory
from app.chat.metric_choice import choose
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.monitoring.watch_definition import watch_definition
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_ledger_nlchange import _acting
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@contextmanager
def metric_reads(session):
    reads = []

    def log(conn, cursor, statement, params, context, many):
        if "FROM semantic_metrics" in statement:
            reads.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", log)
    try:
        yield reads
    finally:
        event.remove(engine, "before_cursor_execute", log)


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_confirmed_answer_and_watch_resolve_only_the_current_authorized_metric(iso_env, scene, monkeypatch):
    from app.ledger import nlchange

    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    with _acting("reader"):
        entries = await directory(session, [sid])
    original = next(e for e in entries if e.metric)

    async def forbid_workflows(*args, **kwargs):
        pytest.fail("A selected independent metric does not need to evaluate workflow definitions")

    monkeypatch.setattr(nlchange, "scoped_cards", forbid_workflows)
    with _acting("reader"), metric_reads(session) as queries:
        selected = await choose(session, scene[1], [sid], selected=original.revision)
        assert selected.metric.key == "eligible_total"
        watch = await watch_definition(session, original.ref, key=selected.metric.key)
        assert watch["name"] == scene[1]
        assert len(queries) == 2 and all("WHERE" in sql for sql in queries)
        assert "semantic_metrics.id" in queries[0].split("WHERE")[-1]
        assert "semantic_metrics." in queries[1].split("WHERE")[-1] and "key" in queries[1].split("WHERE")[-1]
        with pytest.raises(HTTPException) as exc:
            await watch_definition(session, original.ref, key="unconfirmed")
        assert exc.value.status_code == 409
    with _acting("other"):
        assert not (await choose(session, scene[1], [sid], selected=original.revision)).metric
        with pytest.raises(HTTPException):
            await watch_definition(session, original.ref, key="eligible_total")
    with _acting("reader"):
        await session.execute(update(DataSource).filter_by(id=sid).values(enabled=False))
        assert not (await choose(session, scene[1], [sid], selected=original.revision)).metric
        with pytest.raises(HTTPException):
            await watch_definition(session, original.ref, key="eligible_total")


async def test_republished_metric_is_not_read_from_the_session_cache(iso_env):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    row = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    original = next(e for e in await directory(session, [sid]) if e.metric)
    await session.execute(update(SemanticMetric).filter_by(id=row.id).values(
        version=row.version + 1).execution_options(synchronize_session=False))
    assert original.revision[1] == row.version
    with pytest.raises(HTTPException) as exc:
        await watch_definition(session, original.ref, key=row.key)
    assert exc.value.status_code == 409
    assert not (await choose(session, CASES[0][1], [sid], selected=original.revision)).metric
