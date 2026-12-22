"""Only synthetic local application data. Verify the exported payload itself."""
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import deps
from app.core.artifact_store import put_json
from app.db.base import utcnow
from app.db.models import Artifact
from app.db.models_monitoring import MetricObservation, MetricWatch
from app.main import app
from app.monitoring import runtime_snapshot as snapshot
from tests.appdb import isolated_sqlite_app_db

PATH = "/api/monitoring/runtime-snapshot"


@pytest.mark.parametrize("role", ["user", "builder"])
async def test_snapshot_admin_only(monkeypatch, role):
    monkeypatch.setattr(deps, "current_principal", lambda: deps.Principal(
        username="operator", role=role, verified=True, mode="local",
    ))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(PATH)).status_code == 403


async def test_snapshot_limits_and_excludes_sensitive_values(tmp_path):
    sentinel = "PRIVATE_SITE_7711"
    async with isolated_sqlite_app_db(tmp_path) as session:
        watch = MetricWatch(name=sentinel, metric_key=sentinel, owner=sentinel, state="shadow",
                            next_check_at=utcnow() - timedelta(hours=2), last_error="timeout " + sentinel)
        session.add(watch)
        await session.flush()
        for i in range(4):
            session.add(MetricObservation(
                watch_id=watch.id, version=1, scope_hash=sentinel, scope_payload={"factory": sentinel},
                period_start="2026-04-10", period_end="2026-04-10", input_digest=str(i),
                gate_status=sentinel, trigger_kind=sentinel, diagnosis_status="failed", attempts=2,
                metric_value=123456.789, last_error=f"ORA-01017 {sentinel}", quality_summary={"sql": sentinel},
                is_replay=i == 1, is_superseded=i == 2, observed_at=utcnow() - timedelta(days=2 if i == 3 else 0),
            ))
        await session.commit()
        await put_json({
            "metric_name": sentinel, "status": "completed", "summary_markdown": sentinel,
            "ai_runtime": {"model_name": sentinel}, "investigation": {"planner_mode": sentinel},
            "factor_decomposition": {"status": "factor_scope_unverified", "note": sentinel},
            "conclusions": {"evidenced_associations": [{"kind": "enriched_event", "source_record_id": sentinel}]},
        }, run_id=sentinel, kind="diagnosis_report")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get(PATH, params={"days": 1})
            assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
            for hidden in (sentinel, "123456.789", watch.id, "2026-04-10", str(tmp_path)):
                assert hidden not in res.text
            data = res.json()
            assert data["current"]["overdue_by_5m"] == 1
            assert data["current"]["watch_errors"] == {"timeout": 1}
            assert data["observations"]["count"] == 1
            assert data["observations"]["errors"] == {"access": 1}
            assert data["observations"]["gate"] == {"other": 1}
            assert data["recent_reports"][0]["incomplete_trace_count"] == 1
            assert data["recent_reports"][0]["factor"] == "factor_scope_unverified"
            assert (await client.get(PATH)).json()["observations"]["count"] == 2
            for days in (0, 31):
                assert (await client.get(PATH, params={"days": days})).status_code == 422


async def test_snapshot_empty_instance_and_unavailable_artifact(tmp_path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        data = await snapshot.runtime_snapshot(session, 7)
        assert data["current"]["watches"] == {} and data["recent_reports"] == []
        session.add(Artifact(id="missing", kind="diagnosis_report", run_id="never-export"))
        await session.commit()
        data = await snapshot.runtime_snapshot(session, 7)
        assert data["recent_reports"] == [{"status": "unreadable"}]
