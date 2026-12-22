"""Offline aggregate boundaries, using only temporary local app data."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from app.core.artifact_store import _path_of, canonical_json, content_hash
from app.db.models import Artifact, User
from app.db.models_monitoring import MetricObservation, MetricWatch
from app.monitoring import runtime_snapshot as snapshot
from tests.appdb import isolated_sqlite_app_db
from tests.fakes import auth_env
from tests.test_monitoring_runtime_snapshot import PATH

NOW = datetime(2026, 12, 4, 10, 30, tzinfo=timezone.utc)


def watch(state="shadow"):
    return MetricWatch(id="watch", name="private", metric_key="private", owner="owner", state=state,
                       next_check_at=NOW - timedelta(minutes=5), active_version=1)


def observation(i, at=NOW, **kwargs):
    return MetricObservation(
        id=f"o{i:06}", watch_id="watch", version=1, observed_at=at,
        period_start="private", period_end="private", scope_hash="scope", input_digest=str(i), **kwargs,
    )


def artifact(session, run_id, at, **data):
    raw = canonical_json(data).encode()
    digest = content_hash(raw)
    path = _path_of(digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    session.add(Artifact(id=digest, run_id=run_id, size=len(raw), created_at=at, kind="diagnosis_report"))
    return digest


@pytest.fixture
async def samples(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot, "utcnow", lambda: NOW)
    async with isolated_sqlite_app_db(tmp_path) as session:
        yield session


async def test_closed_window_exact_edges_and_strict_integer_http(samples):
    w = watch()
    samples.add(w)
    await samples.flush()
    samples.add_all([observation(i, NOW - delta) for i, delta in enumerate([
        timedelta(microseconds=-1), timedelta(0), timedelta(days=1), timedelta(days=1, microseconds=1),
        timedelta(days=2), timedelta(days=7), timedelta(days=30), timedelta(days=30, microseconds=1),
    ])])
    for i, day in enumerate([-1, 0, 1, 7, 30, 31]):
        artifact(samples, f"run-{i}", NOW - timedelta(days=day), row=i, status="completed")
    await samples.commit()
    async with auth_env.client() as client:
        default = (await client.get(PATH)).json()
        assert default["window_days"] == 7 and default["current"]["overdue_by_5m"] == 0
        for days, obs_count, run_count in [(1, 2, 2), (2, 4, 2), (7, 5, 3), (30, 6, 4)]:
            res = await client.get(PATH, params={"days": days})
            assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
            data = res.json()
            assert data["observations"]["count"] == obs_count and len(data["recent_reports"]) == run_count
            assert data["current"] == default["current"]
        for invalid in ["0", "31", "1.0", "1.5", "1e0", "PRIVATE_INPUT", ""]:
            rejected = await client.get(PATH, params={"days": invalid})
            assert rejected.status_code == 422 and "PRIVATE_INPUT" not in rejected.text
        assert (await client.get(PATH + "?days=1&days=30")).status_code == 422


@pytest.mark.parametrize("n", [999, 1000, 1001])
async def test_filter_precedes_stable_limit(samples, n):
    samples.add(watch())
    await samples.flush()
    samples.add_all(observation(i, gate_status="warning" if not i else "normal") for i in range(n))
    samples.add_all([observation(3000, is_replay=True), observation(3001, is_superseded=True)])
    await samples.commit()
    first = (await snapshot.runtime_snapshot(samples, 7))["observations"]
    assert first == (await snapshot.runtime_snapshot(samples, 7))["observations"]
    assert first["count"] == min(n, 1000) and first["truncated"] is (n > 1000)
    assert first["gate"].get("warning", 0) == int(n <= 1000)


@pytest.mark.parametrize("n", [19, 20, 21])
async def test_rank_reports_by_distinct_run_before_bounding_including_legacy(samples, n):
    # 90 newer artifacts of a single run must not hide all other runs.
    for i in range(90):
        artifact(samples, "many", NOW - timedelta(seconds=i), status="failed" if i else "completed", row=i)
    for i in range(1, n):
        artifact(samples, "" if i <= 2 else f"older-{i}", NOW - timedelta(hours=i), row=i, status="completed")
    await samples.commit()
    result = await snapshot.runtime_snapshot(samples, 7)
    assert len(result["recent_reports"]) == min(n, 20)
    assert result["reports_truncated"] is (n > 20)
    assert {r["status"] for r in result["recent_reports"]} == {"completed"}


async def test_local_roles_logout_downgrade_and_auth_off(samples):
    await auth_env.reset()
    try:
        async with auth_env.client() as anon:
            assert (await anon.get(PATH)).is_success
            admin = await auth_env.turn_on_local()
            try:
                assert (await anon.get(PATH)).status_code == 401
                success = await admin.get(PATH)
                assert success.is_success and success.headers.get("cache-control") == "no-store"
                for role in ("builder", "user", "admin"):
                    await auth_env.make_user(f"local-{role}", role)
                    client = await auth_env.login(f"local-{role}")
                    try:
                        if role == "admin":
                            assert (await client.get(PATH)).is_success
                            await samples.execute(update(User).where(User.username == "local-admin").values(role="user"))
                            await samples.commit()
                        refused = await client.get(PATH)
                        assert refused.status_code == 403 and "observations" not in refused.text
                    finally:
                        await client.aclose()
                await admin.post("/api/auth/logout")
                assert (await admin.get(PATH)).status_code == 401
            finally:
                await admin.aclose()
    finally:
        await auth_env.reset()


async def test_rank_query_runs_on_configured_database_in_a_rolled_back_transaction(monkeypatch):
    from app.db.base import SessionLocal

    now = NOW.replace(year=2037)
    monkeypatch.setattr(snapshot, "utcnow", lambda: now)
    async with SessionLocal() as s:
        for i in range(24):
            s.add(Artifact(id=f"missing-{i}", run_id="same" if i < 22 else "",
                           created_at=now, kind="diagnosis_report"))
        await s.flush()
        result = await snapshot.runtime_snapshot(s, 1)
        assert result["recent_reports"] == [{"status": "unreadable"}] * 3
        assert not result["reports_truncated"]
        await s.rollback()
