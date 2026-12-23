"""Background replays have a frozen watch version even when they have no diagnosis."""
import pytest

from app.api import bg_jobs, monitoring
from app.core.bg_jobs import PlatformJobManager
from app.db.base import SessionLocal
from app.db.models import DataSource
from tests.fakes import auth_env
from tests.test_observation_revisions import A, B, watch_case  # noqa: F401


@pytest.mark.parametrize("operation,body", [
    ("replay", {"start_period": A, "end_period": B}),
    ("check", {"target_period": A, "run_diagnosis_inline": False}),
])
async def test_watch_jobs_follow_current_row_policy(watch_case, tmp_path, monkeypatch, operation, body):
    jobs = PlatformJobManager(storage_dir=tmp_path / "watch-jobs")
    monkeypatch.setattr(bg_jobs, "platform_jobs", jobs)
    monkeypatch.setattr(monitoring, "platform_jobs", jobs)
    route = f"/api/monitoring/watches/{watch_case.watch}/{operation}?background=true"
    async with auth_env.client() as client:
        response = await client.post(route, json=body)
        assert response.status_code == 202, response.text
        jid = response.json()["job_id"]
        job = await jobs.wait(jid, timeout=10)
        assert job["status"] == "succeeded", job["error"]
        assert not job["result"].get("diagnosis_run_id")
        path = "/api/jobs/" + jid
        before = await client.get(path)
        assert before.is_success and "F01" in before.text
        async with SessionLocal() as db:
            source = await db.get(DataSource, watch_case.source)
            source.options = {"rls_policies": [{"table": "mfg_shift_prod", "column": "factory_code",
                                                "allow_values": ["F02"], "enforce_all": True}]}
            await db.commit()
        for url in (path, path + "/events"):
            denied = await client.get(url)
            assert denied.status_code == 403 and "F01" not in denied.text
        for url in ("/api/jobs", "/api/jobs?include_result=true", "/api/jobs/summary"):
            assert jid not in (await client.get(url)).text


async def test_business_reader_gets_the_same_technical_redaction_as_watch_history(watch_case, tmp_path, monkeypatch):
    from contextlib import aclosing
    from app.db.base import new_id
    from app.db.models_apps import App, AppGrant, AppVersion
    from app.db.models_monitoring import MetricWatch

    jobs = PlatformJobManager(storage_dir=tmp_path / "reader-jobs")
    monkeypatch.setattr(bg_jobs, "platform_jobs", jobs)
    monkeypatch.setattr(monitoring, "platform_jobs", jobs)
    admin = await auth_env.turn_on_local("manager")
    try:
        async with SessionLocal() as db:
            watch = await db.get(MetricWatch, watch_case.watch)
            await auth_env.make_user(watch.owner, "user")
            app = App(id=new_id(), name="监控", published_version=1, status="active", created_by="manager")
            grant = AppGrant(app_id=app.id, principal_kind="user", principal=watch.owner, role="use")
            version = AppVersion(app_id=app.id, version=1, spec={}, spec_hash="v", pins=[],
                                 bindings={"slots": {"main": {"source_id": watch_case.source}}})
            db.add_all([app, version, grant])
            await db.commit()
        async with aclosing(await auth_env.login(watch.owner)) as client:
            route = f"/api/monitoring/watches/{watch.id}/check?background=true"
            response = await client.post(route, json={"target_period": A, "run_diagnosis_inline": False})
            assert response.status_code == 202, response.text
            jid = response.json()["job_id"]
            job = await jobs.wait(jid, timeout=10)
            assert job["status"] == "succeeded" and not job["result"].get("diagnosis_run_id")
            for url in ("/api/jobs/" + jid, "/api/jobs/" + jid + "/events", "/api/jobs?include_result=true"):
                public = await client.get(url)
                assert public.is_success and "F01" in public.text
                assert "quality_summary" not in public.text and "mfg_shift_prod" not in public.text
    finally:
        await admin.aclose()
        await auth_env.reset()


@pytest.mark.parametrize("cases_enabled", [False, True])
async def test_inline_diagnosis_keeps_its_envelope_and_uses_the_authorized_body(watch_case, tmp_path, monkeypatch, cases_enabled):
    monkeypatch.setenv("AGENTLAB_MONITORING_CASES", "1" if cases_enabled else "0")
    jobs = PlatformJobManager(storage_dir=tmp_path / "inline-jobs")
    monkeypatch.setattr(bg_jobs, "platform_jobs", jobs)
    monkeypatch.setattr(monitoring, "platform_jobs", jobs)
    route = f"/api/monitoring/watches/{watch_case.watch}/check?background=true"
    async with auth_env.client() as client:
        response = await client.post(route, json={"target_period": B, "run_diagnosis_inline": True})
        assert response.status_code == 202, response.text
        jid = response.json()["job_id"]
        job = await jobs.wait(jid, timeout=10)
        assert job["status"] == "succeeded", job["error"]
        result = (await client.get("/api/jobs/" + jid)).json()["result"]
        assert result["watch_id"] == watch_case.watch and result["observation"]["period_end"] == B
        rid = result["diagnosis_run_id"]
        current = await client.get("/api/monitoring/checks/" + rid)
        assert current.is_success and result["diagnosis_report"] == current.json()
        assert current.json()["cases_enabled"] is cases_enabled
