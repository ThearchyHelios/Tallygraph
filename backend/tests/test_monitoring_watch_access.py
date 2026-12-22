"""Changes to row policies apply to linked history before pagination and aggregation."""
from contextlib import aclosing

import pytest

from app.db.base import SessionLocal, new_id
from app.db.models import DataSource
from app.db.models_apps import App, AppGrant, AppVersion
from app.db.models_monitoring import MetricWatch
from tests.fakes import auth_env
from tests.test_observation_revisions import C, watch_case  # noqa: F401


@pytest.mark.asyncio
async def test_owner_has_no_history_after_source_access_changes(watch_case):
    await watch_case.tick(C)
    inc = await watch_case.incident()
    rid = inc.latest_diagnosis_run_id
    async with SessionLocal() as db:
        w = await db.get(MetricWatch, watch_case.watch)
        admin = await auth_env.turn_on_local("manager")
        try:
            await auth_env.make_user(w.owner, "user")
            application = App(id=new_id(), name="监控", published_version=1, status="active", created_by="manager")
            version = AppVersion(app_id=application.id, version=1, spec={}, spec_hash="v", pins=[],
                                 bindings={"slots": {"main": {"source_id": watch_case.source}}})
            grant = AppGrant(app_id=application.id, principal_kind="user", principal=w.owner, role="use")
            db.add_all([application, version, grant])
            await db.commit()
            async with aclosing(await auth_env.login(w.owner)) as client:
                prefix = "/api/monitoring/"
                watch = "watches/" + w.id
                direct = ["checks/" + rid, "incidents/" + inc.id, watch, watch + "/versions",
                          watch + "/observations", watch + "/health"]
                lists = ["incidents", "briefing", "reports/weekly", "reviews", "watches"]
                for url in direct + lists:
                    before = await client.get(prefix + url)
                    assert before.is_success and "mfg_shift_prod" not in before.text, url
                    if url in ("incidents", "briefing", "reports/weekly", watch + "/observations"):
                        assert "62.22" in before.text, url
                manual = await client.post(prefix + watch + "/check", json={
                    "target_period": "2026-11-29", "run_diagnosis_inline": False,
                })
                assert manual.is_success and "observation" in manual.json()
                assert "quality_summary" not in manual.text and "mfg_shift_prod" not in manual.text
                replay = await client.post(prefix + watch + "/replay", json={
                    "start_period": "2026-11-29", "end_period": "2026-11-30",
                })
                assert replay.is_success and "mfg_shift_prod" not in replay.text
                ds = await db.get(DataSource, watch_case.source)
                for reason in ("rls", "mask", "disabled", "revoked"):
                    ds.enabled = reason != "disabled"
                    ds.options = {}
                    if reason == "rls":
                        ds.options = {"rls_policies": [{"column": "factory_code", "table": "mfg_shift_prod",
                                                       "allow_values": ["F02"]}]}
                    if reason == "mask":
                        ds.options = {"mask_columns": ["gross_qty"]}
                    if reason == "revoked":
                        await db.delete(grant)
                    await db.commit()
                    for url in direct + lists:
                        after = await client.get(prefix + url)
                        assert after.status_code == (403 if url in direct else 200), (reason, url)
                        assert all(t not in after.text for t in ("62.22", "F01", w.id, inc.id, rid)), (reason, url)
        finally:
            await admin.aclose()
            await auth_env.reset()


@pytest.mark.asyncio
async def test_manual_inline_result_reopens_report_and_preserves_observation(watch_case):
    from app.api import deps
    from app.api.monitoring import _manual_check_view

    await watch_case.tick(C)
    rid = (await watch_case.incident()).latest_diagnosis_run_id
    async with SessionLocal() as db:
        result = {"diagnosis_run_id": rid, "diagnosis_report": {"summary_markdown": "unverified"},
                  "observation": {"gate_status": "breached"}}
        view = await _manual_check_view(db, result, deps.current_principal())
        assert view["diagnosis_report"]["verified_claims"]
        assert view["observation"] == result["observation"]
        assert view["diagnosis_report"]["summary_markdown"] != "unverified"
        assert result["diagnosis_report"] == {"summary_markdown": "unverified"}
