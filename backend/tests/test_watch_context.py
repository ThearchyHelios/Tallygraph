"""A browser never needs SQL to carry a sealed check's rules to a watch."""
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.api import deps
from app.data.semantic_metrics import get_metric
from app.db.base import SessionLocal
from app.db.models_apps import App, AppGrant, AppVersion
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.main import app
from tests.appdb import isolated_sqlite_app_db
from tests.test_monitoring_check_sheet import (
    MFG_RECONCILE_SPEC, _build_mfg_edge_sqlite, _register_mfg_metric_and_factors,
)


@pytest.fixture
async def watch_source(tmp_path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        path = tmp_path / "sealed-source.db"
        _build_mfg_edge_sqlite(path)
        source, key = await _register_mfg_metric_and_factors(session, path)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/",
                               headers={"x-agentlab-request": "1"}) as client:
            yield session, client, source, key


async def _run(client, key):
    result = await client.post("checks?background=false", json={
        "metric_key": key, "scope": {"factory_code": "F01", "line_code": "L01"},
        "base_period": "2026-11-23", "target_period": "2026-11-30", "mode": "check",
        "reconcile_spec": MFG_RECONCILE_SPEC, "calendar_tags": {"2026-12-04": "holiday"},
    })
    assert result.is_success, result.text
    return result.json()["diagnosis_run_id"]


@pytest.mark.asyncio
async def test_authorized_draft_can_omit_technical_fields_and_genuine_gap_still_warns(watch_source, monkeypatch):
    session, client, source, key = watch_source
    user = deps.Principal(username="watch_reader", mode="local", role="user", verified=True)
    monkeypatch.setattr(deps, "auth_mode", lambda: "local")
    monkeypatch.setattr(deps, "current_principal", lambda: user)
    monkeypatch.setattr(deps, "restricted", lambda: True)
    application = App(id=uuid.uuid4().hex, name="检查单", published_version=1, status="active", created_by="admin")
    version = AppVersion(app_id=application.id, version=1, spec={}, spec_hash="v", pins=[],
                         bindings={"slots": {"main": {"source_id": source}}})
    grant = AppGrant(app_id=application.id, principal_kind="user", principal=user.username, role="use")
    session.add_all([application, version, grant])
    await session.commit()
    rid = await _run(client, key)
    draft = await client.get(f"checks/{rid}/watch-draft")
    assert draft.status_code == 200, draft.text
    config = draft.json()["draft_config"]
    assert "reconcile_spec" not in config
    config.pop("calendar_tags", None)
    missing = (await client.post("watches/preview-draft", json={"config": config})).json()
    assert "no_reconcile_spec" in {w["code"] for w in missing["warnings"]}
    preview = await client.post("watches/preview-draft", json={"config": config, "from_check_run_id": rid})
    assert preview.json()["valid"] and preview.json()["has_reconcile_spec"]
    assert not any(w["code"] == "no_reconcile_spec" for w in preview.json()["warnings"])
    create = await client.post("watches", json={
        "metric_key": key, "name": "只读规则", "draft_config": config, "from_check_run_id": rid,
    })
    assert create.status_code == 201, create.text
    wid = create.json()["id"]
    frozen = await client.post(f"watches/{wid}/versions", json={"expected_revision": create.json()["revision"],
                                                               "config": config})
    assert frozen.status_code == 201, frozen.text
    for response in [draft, preview, create, frozen, await client.get("watches"), await client.get(f"watches/{wid}"),
                     await client.get(f"watches/{wid}/versions")]:
        assert response.is_success
        assert "numerator_sql" not in response.text and "SUM(f." not in response.text
    async with SessionLocal() as s:
        saved = (await s.scalars(select(MetricWatchVersion).where(MetricWatchVersion.watch_id == wid))).one()
        assert saved.reconcile_spec["fact_table"] == MFG_RECONCILE_SPEC["fact_table"]
        assert saved.calendar_tags == {"2026-12-04": "holiday"}
    await session.delete(grant)
    await session.commit()
    assert (await client.post("watches/preview-draft", json={"config": config, "from_check_run_id": rid})).status_code == 403
    assert (await client.get(f"watches/{wid}/versions")).status_code == 403


@pytest.mark.asyncio
async def test_changed_metric_unreadable_run_and_definition_drift_do_not_inherit(watch_source, monkeypatch):
    session, client, source, key = watch_source
    rid = await _run(client, key)
    for route in ("watches/preview-draft", "watches"):
        config = {"metric_key": "unrelated"}
        resp = await client.post(route, json={"metric_key": "unrelated", "name": "改指标", "from_check_run_id": rid,
                                              "draft_config": config, "config": config})
        assert resp.status_code == 422 and resp.json()["code"] == "check_metric_mismatch"
    metric = await get_metric(session, key)
    metric.version += 1
    await session.commit()
    changed = await client.post("watches/preview-draft", json={"config": {"metric_key": key}, "from_check_run_id": rid})
    assert changed.status_code == 409 and changed.json()["code"] == "check_definition_changed"

    async def denied(*_):
        return False

    monkeypatch.setattr(deps, "can_read_run", denied)
    rejected = await client.post("watches", json={"metric_key": key, "name": "不可读", "from_check_run_id": rid})
    assert rejected.status_code == 403
    assert not (await session.scalars(select(MetricWatch))).all()


def test_switching_metrics_drops_old_calendar_sql_and_scope():
    from app.monitoring.watch_context import merge_watch_config

    result = merge_watch_config(
        {"metric_key": "prior", "reconcile_spec": {"fact_table": "old"}, "_check_origin": "run",
         "calendar_ref": "old", "scope": {"leaf": "prior"}, "rule": {"business_day_cutoff_hour": 5},
         "budget": {"max_queries": 1}},
        {"metric_key": "next", "rule": {"consecutive": 3}},
    )
    assert result == {"metric_key": "next", "rule": {"consecutive": 3}, "budget": {"max_queries": 1}}
