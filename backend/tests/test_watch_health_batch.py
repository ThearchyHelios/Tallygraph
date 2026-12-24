"""Watch health must agree across the maintenance worklist and individual checks."""
from datetime import timedelta

import pytest
from sqlalchemy import event

from app.data.semantic_metrics import get_metric
from app.db.base import utcnow
from app.db.models_monitoring import (
    MetricIncident, MetricObservation, MetricSchedulePeriod, MetricWatch, MetricWatchVersion,
)
from app.monitoring.quality import snapshot_metric_definition
from app.monitoring.schedule_coverage import DETAIL_LIMIT
from tests.test_chat_metric_set import setup_metrics
from tests.test_definition_guide import CASES
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_watch_maintenance import MAINT, ROOT


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_one_page_of_watch_health_has_a_fixed_read_budget(iso_env, scene):
    session, client, _ = iso_env
    sid, name, _ = await setup_metrics(iso_env, scene)
    metric = await get_metric(session, "eligible_total")
    snapshot = snapshot_metric_definition(metric, entities=[], timezone_name="Asia/Shanghai")
    now = utcnow()
    watches = [MetricWatch(name=name + str(i), metric_key=metric.key, active_version=1, latest_version=2,
                           state="active", next_check_at=now + timedelta(days=1)) for i in range(50)]
    session.add_all(watches)
    await session.flush()
    for i, watch in enumerate(watches):
        session.add(MetricWatchVersion(watch_id=watch.id, version=1, metric_key=metric.key, source_id=sid,
                                       timezone="UTC" if i == 4 else "Asia/Shanghai",
                                       scope_hash="all", definition_hash=snapshot.definition_hash if i else "old"))
        day = "2026-12-20"
        slot = dict(watch_id=watch.id, version=1, period_end=day, scope_hash="all")
        if i < 2:
            for j in range(DETAIL_LIMIT + 2):
                session.add(MetricSchedulePeriod(**{**slot, "scope_hash": f"missing-{j}"},
                                                 due_at=now, kind="scheduled"))
        session.add(MetricSchedulePeriod(**slot, due_at=now, kind="scheduled"))
        session.add_all([
            MetricObservation(**slot, period_start=day, gate_status="missing_data" if i == 2 else "normal",
                              observed_at=now, input_digest="live"),
            MetricObservation(**slot, period_start=day, gate_status="missing_data", is_superseded=True,
                              observed_at=now - timedelta(days=1), input_digest="old"),
            MetricObservation(**slot, period_start=day, gate_status="missing_data", is_replay=True,
                              observed_at=now - timedelta(days=2), input_digest="replay"),
            MetricObservation(**{**slot, "version": 2}, period_start=day, gate_status="missing_data", input_digest="new"),
        ])
        if i == 3:
            session.add(MetricIncident(watch_id=watch.id, watch_version=1, metric_key=metric.key,
                                       scope_hash="all", state="pending_review", episode_key="review"))
        session.add(MetricIncident(watch_id=watch.id, watch_version=2, metric_key=metric.key,
                                   scope_hash="all", state="pending_review", episode_key=f"future-{i}"))
    # A newer watch whose original source no longer matches must not take a page slot.
    moved = MetricWatch(name="旧来源", metric_key=metric.key, active_version=1, latest_version=1)
    session.add(moved)
    await session.flush()
    session.add(MetricWatchVersion(watch_id=moved.id, version=1, metric_key=metric.key, source_id="unavailable",
                                   scope_hash="all", definition_hash=snapshot.definition_hash))
    await session.commit()
    statements = []

    def count(_connection, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        small = await client.get(MAINT + "overview?limit=1")
        assert small.is_success, small.text
        few = len(statements)
        statements.clear()
        result = await client.get(MAINT + "overview?limit=50")
        assert result.is_success, result.text
        page_reads = len(statements)
        statements.clear()
        issues = await client.get(MAINT + "overview?limit=1&issues=1")
        assert issues.is_success and len(issues.json()["items"]) == 1 and issues.json()["next_cursor"]
        filtered_reads = len(statements)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert 0 < page_reads <= few <= 14, (few, page_reads)
    assert 0 < filtered_reads <= 14, filtered_reads
    items = {item["id"]: item for item in result.json()["items"]}
    assert len(items) == 50 and moved.id not in items and result.json()["next_cursor"] is None
    for i, watch in enumerate(watches):
        item = items[watch.id]
        assert item["definition_drifted"] == (i in (0, 4))
        assert item["quality_blocked_count"] == int(i == 2)
        assert item["followup_count"] == int(i == 3)
        schedule = item["schedule_coverage"]
        if i < 2:
            assert schedule["missing_records"] == DETAIL_LIMIT + 2 and len(schedule["items"]) == DETAIL_LIMIT
            assert all(row["scope_hash"].startswith("missing-") for row in schedule["items"])
        else:
            assert schedule["missing_records"] == 0
            assert schedule["items"][0]["checked_at"] == (now - timedelta(days=1)).isoformat()
        if i < 5:
            detail = await client.get(ROOT + "watches/" + watch.id + "/health")
            assert detail.is_success, detail.text
            for field in ("healthy", "definition_drifted", "followup_count", "quality_blocked_count", "schedule_coverage"):
                assert detail.json()[field] == item[field]
