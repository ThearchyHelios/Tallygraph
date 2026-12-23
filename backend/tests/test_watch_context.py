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


def test_changing_unit_and_clearing_event_override_replaces_editable_rules_only():
    from app.monitoring.watch_context import merge_watch_config

    saved = {"rule": {"drop_pp": 3, "rise_pp": 3, "recover_pp": 1, "change_unit": "pp",
                      "event_window_lag_periods": 4, "business_day_cutoff_hour": 8, "skip_weekends": True}}
    partial = merge_watch_config(saved, {"rule": {"consecutive": 3}})
    assert partial["rule"]["event_window_lag_periods"] == 4 and partial["rule"]["drop_pp"] == 3
    edit = {"change_unit": "abs", "direction": "down", "threshold_delta": 8, "recover_abs": 2,
            "consecutive": 1, "recover_periods": 1}
    updated = merge_watch_config(saved, {"rule": edit})
    assert updated["rule"] == {**edit, "business_day_cutoff_hour": 8, "skip_weekends": True}
    zero = merge_watch_config(updated, {"rule": {"event_window_lag_periods": 0}})
    assert zero["rule"]["event_window_lag_periods"] == 0
    assert "event_window_lag_periods" not in merge_watch_config(
        zero, {"rule": {"event_window_lag_periods": None}})["rule"]


def test_existing_mixed_version_uses_thresholds_of_explicit_unit():
    from app.monitoring.policy import SeriesPoint, evaluate_observation_point

    def check(value, **extra):
        return evaluate_observation_point(
            target_period="2026-11-30", target_value=value, history=[SeriesPoint("2026-11-23", 80)],
            baseline_config={"kind": "same_weekday_prev_week"},
            rule_config={"drop_pp": 3, "recover_pp": 1, "change_unit": "abs", "direction": "down",
                         "threshold_delta": 8, "recover_abs": 2, "consecutive": 1, "recover_periods": 1},
            **extra,
        )
    assert check(75).gate_status == "normal"
    assert check(72).triggered
    assert check(78, has_active_incident=True).recovered


@pytest.mark.asyncio
async def test_saved_rule_changes_survive_edit_preview_and_freeze(watch_source):
    _, client, _, key = watch_source
    rid = await _run(client, key)
    cfg = (await client.get(f"checks/{rid}/watch-draft")).json()["draft_config"]
    cfg["rule"].update(change_unit="pp", drop_pp=3, recover_pp=1, event_window_lag_periods=5)
    draft = (await client.post("watches", json={
        "metric_key": key, "name": "修改阈值", "draft_config": cfg, "from_check_run_id": rid,
    })).json()
    wid = draft["id"]
    changes = {"rule": {"change_unit": "pct", "direction": "up", "rise_pct": 12, "recover_pct": 2,
                        "consecutive": 1, "recover_periods": 1, "event_window_lag_periods": None}}
    preview = await client.post(f"watches/{wid}/validate", json={"config": changes})
    assert preview.json()["valid"], preview.text
    updated = await client.patch(f"watches/{wid}", json={"expected_revision": draft["revision"], "draft_config": changes})
    assert updated.is_success, updated.text
    frozen = await client.post(f"watches/{wid}/versions", json={"expected_revision": updated.json()["revision"]})
    assert frozen.status_code == 201, frozen.text
    for rule in (updated.json()["draft_config"]["rule"], frozen.json()["rule"]):
        assert rule["rise_pct"] == 12 and rule["recover_pct"] == 2
        assert not {"drop_pp", "recover_pp", "event_window_lag_periods"}.intersection(rule)
    assert frozen.json()["calendar_tags"] == {"2026-12-04": "holiday"}


@pytest.mark.parametrize("rule", [{"change_unit": "abs", "drop_pp": 3},
                                     {"change_unit": "pct", "direction": "up", "drop_pct": 3},
                                     {"change_unit": "bogus", "threshold_delta": 3}])
def test_mismatched_threshold_cannot_freeze_as_ineffective_rule(rule):
    from app.monitoring.policy import validate_policy_config

    issues = validate_policy_config(baseline_config={"kind": "same_weekday_prev_week"}, rule_config=rule)
    assert any(i["blocking"] for i in issues)


@pytest.mark.asyncio
async def test_rollback_restores_empty_fields_without_draft_or_new_publication_defaults(watch_source, monkeypatch):
    from app.monitoring import store

    session, client, _, key = watch_source
    create = await client.post("watches", json={
        "metric_key": key, "name": "可回退", "draft_config": {"scope": {"factory_code": "F01", "line_code": "L01"}},
    })
    wid = create.json()["id"]
    route = f"watches/{wid}"
    old = (await client.post(f"{route}/versions", json={"expected_revision": 1})).json()
    assert old["version"] == 1 and old["calendar_tags"] == {} and old["reconcile_spec"] is None
    newer = await client.post(f"{route}/versions", json={"expected_revision": 2, "config": {
        "calendar_ref": "new", "calendar_tags": {"2026-12-04": "holiday"},
        "rule": {"skip_weekends": True, "event_window_lag_periods": 2},
        "reconcile_spec": MFG_RECONCILE_SPEC, "schedule_id": "new-schedule",
    }})
    assert newer.status_code == 201, newer.text
    assert newer.json()["reconcile_spec"] and newer.json()["rule"]["skip_weekends"]

    before = (await client.get(f"{route}/versions")).json()["items"]

    async def new_publication(*_):
        return {"calendar_tags": {"2026-12-05": "holiday"}, "rule": {"business_day_cutoff_hour": 8},
                "reconcile_spec": MFG_RECONCILE_SPEC}

    monkeypatch.setattr(store, "published_watch_context", new_publication)
    restored = await client.post(f"{route}/rollback", json={"expected_revision": 3, "target_version": 1})
    assert restored.status_code == 201, restored.text
    result = restored.json()
    assert result["version"] == 3 and result["rolled_back_from_version"] == 1
    for field in ("calendar_tags", "calendar_ref", "rule", "reconcile_spec", "schedule_id", "event_policy",
                  "event_policy_meta", "budget", "scope", "monitoring_target", "definition_hash"):
        assert result[field] == old[field], field
    history = (await client.get(f"{route}/versions")).json()["items"]
    assert len(history) == 3 and [v for v in history if v["version"] < 3] == before
    metric = await get_metric(session, key)
    metric.version += 1
    await session.commit()
    drift = await client.post(f"{route}/rollback", json={"expected_revision": 4, "target_version": 1})
    assert drift.status_code == 409 and drift.json()["code"] == "rollback_definition_changed"
    assert (await client.get(route)).json()["latest_version"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_access", [False, True])
async def test_saved_unfrozen_draft_rechecks_origin_before_preview_as_well_as_freeze(watch_source, monkeypatch, lose_access):
    session, client, _, key = watch_source
    rid = await _run(client, key)
    draft = (await client.post("watches", json={
        "metric_key": key, "name": "未冻结", "from_check_run_id": rid,
    })).json()
    if lose_access:
        async def denied(*_):
            return False
        monkeypatch.setattr(deps, "can_read_run", denied)
    else:
        metric = await get_metric(session, key)
        metric.version += 1
        await session.commit()
    for action in ["validate", "versions"]:
        response = await client.post(f"watches/{draft['id']}/{action}", json={"expected_revision": 1})
        assert response.status_code == (403 if lose_access else 409), response.text
        assert "numerator_sql" not in response.text
    assert not (await session.scalars(select(MetricWatchVersion))).all()


@pytest.mark.asyncio
async def test_empty_pinned_context_is_not_replaced_by_later_publication(watch_source, monkeypatch):
    from app.monitoring import diagnose
    from app.monitoring.worker import execute_watch_check

    session, client, _, key = watch_source
    scope = {"factory_code": "F01", "line_code": "L01"}
    cfg = {"scope": scope, "baseline": {"kind": "same_weekday_prev_week"},
           "rule": {"drop_pp": 1, "consecutive": 1, "business_day_cutoff_hour": 3},
           "budget": {"max_llm_calls": 0}, "calendar_ref": "old"}
    draft = (await client.post("watches", json={"name": "历史核验", "metric_key": key, "draft_config": cfg})).json()
    wid = draft["id"]
    v1 = await client.post(f"watches/{wid}/versions", json={"expected_revision": 1})
    assert v1.status_code == 201 and not v1.json()["reconcile_spec"]

    async def latest(*_):
        return {"calendar_ref": "new", "calendar_tags": {"2026-12-04": "holiday"},
                "rule": {"business_day_cutoff_hour": 8}, "reconcile_spec": MFG_RECONCILE_SPEC}
    monkeypatch.setattr(diagnose, "published_watch_context", latest)
    out = await execute_watch_check(session, watch_id=wid, target_period="2026-11-30")
    assert out["diagnosis_run_id"], out
    report = out["diagnosis_report"]
    original = await diagnose.reevaluate_diagnosis_report(
        session, original_run_id=out["diagnosis_run_id"], use_current_policy=False)
    for result in [report, original]:
        snapshot = result["verification_context"]
        assert snapshot["calendar_ref"] == "old" and snapshot["calendar_rule"]["business_day_cutoff_hour"] == 3
        assert not snapshot["reconcile_spec"] and not snapshot["calendar_tags"]
    await session.commit()
    current = await diagnose.reevaluate_diagnosis_report(
        session, original_run_id=out["diagnosis_run_id"], use_current_policy=True)
    assert current["verification_context"]["calendar_ref"] == "new"
    assert current["verification_context"]["reconcile_spec"]["fact_table"] == MFG_RECONCILE_SPEC["fact_table"]


async def test_partial_watch_edit_keeps_history_window_and_delivery_settings(watch_source):
    _, client, _, key = watch_source
    draft = (await client.post("watches", json={
        "metric_key": key, "name": "履约下降提醒", "draft_config": {
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "baseline": {"kind": "same_weekday_median", "lookback_weeks": 6, "min_points": 4},
            "schedule": {"cron": "0 8 * * *", "on_data_update": True},
            "budget": {"max_queries": 6, "max_seconds": 45, "max_llm_calls": 1},
        },
    })).json()
    url = "watches/" + draft["id"]
    changes = {"rule": {"drop_pp": 6}, "baseline": {"min_points": 5},
               "schedule": {"cron": "0 9 * * *"}, "budget": {"max_seconds": 60}}
    body = {"expected_revision": draft["revision"], "draft_config": changes}
    updated = await client.patch(url, json=body)
    assert updated.is_success, updated.text
    assert (await client.patch(url, json=body)).status_code == 409
    frozen = await client.post(url + "/versions", json={"expected_revision": updated.json()["revision"]})
    assert frozen.is_success, frozen.text
    reopened = (await client.get(url)).json()
    for cfg in [updated.json()["draft_config"], frozen.json(), reopened["draft_config"]]:
        assert cfg["baseline"] == {"kind": "same_weekday_median", "lookback_weeks": 6, "min_points": 5}
        assert cfg["schedule"]["cron"] == "0 9 * * *" and cfg["schedule"]["on_data_update"]
        assert cfg["budget"]["max_queries"] == 6 and cfg["budget"]["max_seconds"] == 60
        assert cfg["budget"]["max_llm_calls"] == 1 and cfg["rule"]["drop_pp"] == 6
    assert reopened["state"] == "draft" and not reopened["active_version"]


def test_switching_comparison_does_not_reuse_old_lookback_or_replace_scope_with_a_union():
    from app.monitoring.watch_context import merge_watch_config

    saved = {"baseline": {"kind": "same_weekday_median", "lookback_weeks": 6},
             "scope": {"region": "华东", "store": "虹桥"}, "notifications": ["notify_channel"]}
    edits = {"baseline": {"kind": "previous_period"}, "scope": {"region": "华北"}, "notifications": []}
    assert merge_watch_config(saved, edits) == edits


def test_replacing_comparison_clears_obsolete_statistical_and_fixed_cutoffs_only():
    from app.monitoring.watch_context import merge_watch_config

    saved = {"rule": {"value": 70, "z_threshold": 1, "require_both_delta_and_z": True, "skip_weekends": True}}
    assert merge_watch_config(saved, {"budget": {"max_queries": 2}})["rule"] == saved["rule"]
    new = dict(direction="up", change_unit="abs", threshold_delta=10, consecutive=1, recover_periods=1)
    assert merge_watch_config(saved, {"rule": new})["rule"] == dict(new, skip_weekends=True)
