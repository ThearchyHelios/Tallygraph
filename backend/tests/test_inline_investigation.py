"""A failed explanation must leave the measured breach and incident actionable."""
from datetime import timedelta

from httpx import ASGITransport, AsyncClient

from app.db.base import SessionLocal
from app.main import app
from app.monitoring import worker
from tests.test_observation_revisions import B, watch_case  # noqa: F401


async def test_source_interruption_returns_the_breach_and_can_retry(watch_case, monkeypatch):
    async def disconnected(session, *args, **kwargs):
        from sqlalchemy import text

        await session.execute(text("SELECT 1"))
        raise ValueError("复算数据暂时断开")

    path = "/api/monitoring/watches/" + watch_case.watch
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with monkeypatch.context() as context:
            context.setattr(worker, "execute_metric_diagnosis", disconnected)
            response = await client.post(path + "/check", json={"target_period": B, "run_diagnosis_inline": True})
        assert response.is_success, response.text
        result = response.json()
        assert result["status"] == "breached" and result["incident_id"] and result["version"] == 1
        assert result["observation"]["diagnosis_status"] == "retryable"
        assert not result["diagnosis_report"] and not result["diagnosis_run_id"] and not result["notifications_sent"]
        obs, = await watch_case.rows(B)
        assert obs.next_retry_at and obs.lease_until is None
        retry = obs.next_retry_at + timedelta(seconds=1)
        async with SessionLocal() as session:
            claimed = await worker.claim_pending_observations(session, worker_id="recovered", now=retry)
            assert obs.id in claimed
            resumed = await worker.process_claimed_observation(session, obs.id, now=retry)
            assert resumed["ok"], resumed
        updated, = await watch_case.rows(B)
        assert updated.diagnosis_status == "completed" and updated.diagnosis_run_id
        assert (await watch_case.incident()).id == result["incident_id"]
