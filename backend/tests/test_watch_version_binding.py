"""Historical simulation must never attribute today's formula to an old watch."""
import pytest

from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _ok, _team
from tests.test_definition_periods import _next, _trial
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def _save(client, ref, **settings):
    config = dict(metric_key="eligible_total", definition_ref=ref, scope={}, explicit_all_scope=True,
                  grain="day", baseline={"kind": "previous_period"}, rule={"threshold_delta": 1},
                  budget={"max_llm_calls": 0}, **settings)
    path = "/api/monitoring/watches"
    response = await client.post(path, json=dict(name="有效记录提醒", metric_key="eligible_total", draft_config=config))
    assert response.status_code == 201, response.text
    path += "/" + response.json()["id"]
    version = await client.post(path + "/versions", json={"expected_revision": response.json()["revision"]})
    assert version.is_success, version.text
    revision = (await client.get(path)).json()["revision"]
    state = await client.post(path + "/state", json=dict(expected_revision=revision, state="shadow", version=1))
    assert state.is_success, state.text
    return path


async def _publish(client, target, **draft):
    review = await _ok(client, target, "preview", **draft)
    target["ref"] = (await _ok(client, target, "publish", **draft, receipt=review["receipt"]))["ref"]


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_replay_cannot_silently_switch_population(iso_env, scene):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    before, after, later = (1, 2, 1) if scene[0] == "subscriptions" else (53, 853, 71)
    async with _team(session, "caliber_owner") as (_, _, client, *_):
        target = dict(datasource_ids=[sid], ref=(await _catalog(client, sid))["metric"]["ref"])
        path = await _save(client, target["ref"])
        request = dict(version=1, start_period="2026-12-20", end_period="2026-12-21")
        for edit in (False, True):
            if edit:
                await _publish(client, target, changes={"owner": "业务核对小组"}, reason="更换核对人")
            result = await client.post(path + "/replay", json=request)
            assert result.is_success, result.text
            assert [row["value"] for row in result.json()["daily_details"]] == [before, later]
        await _publish(client, target, changes={"population": "all"}, reason="改为全部记录并核对原始台账",
                       trial=_trial(after), samples=[_next(later)])
        for options in ({}, {"fast_preview": True}, {"override_rule": {"threshold_delta": 30}}):
            blocked = await client.post(path + "/replay", json={**request, **options})
            assert blocked.status_code == 409, blocked.text[:200]
            assert blocked.json()["code"] == "definition_hash_drifted"
            assert "daily_details" not in blocked.text and "eligible_total" not in blocked.text
        assert (await client.get(path)).json()["state"] == "shadow"
        check = await client.post(path + "/check", json=dict(target_period="2026-12-21", run_diagnosis_inline=False))
        assert check.json()["status"] == "paused_definition_drifted"


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_compare_thresholds_on_one_read_with_independent_baselines(iso_env, scene, monkeypatch):
    from unittest.mock import AsyncMock

    from app.monitoring import evaluator, replay

    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    async with _team(session, "caliber_owner") as (_, _, client, *_):
        path = await _save(client, (await _catalog(client, sid))["metric"]["ref"])
        query = AsyncMock(wraps=replay.fetch_metric_series)
        reconcile = AsyncMock(wraps=evaluator.reconcile_metric_periods)
        monkeypatch.setattr(replay, "fetch_metric_series", query)
        monkeypatch.setattr(evaluator, "reconcile_metric_periods", reconcile)
        request = dict(version=1, compare_version=1, start_period="2026-12-20", end_period="2026-12-21",
                       override_rule=dict(direction="up", change_unit="abs", threshold_delta=1, consecutive=1),
                       labeled_anomalies=[])
        response = await client.post(path + "/replay", json=request)
        assert response.status_code == 200, response.text
        result = response.json()
        assert query.await_count == reconcile.await_count == 1
        assert result["evidence"]["periods"] == result["total_checks"] == 2
        assert result["evidence"]["usable"] == result["evidence"]["excluded"] == 1
        assert result["evidence"]["verified"] == 0 and result["evidence"]["coverage"] == 0.5
        assert result["label_evaluation"] is None and result["companion"]["label_evaluation"] is None
        assert result["companion"]["breach_count"] == 0
        assert result["changes"]["comparable"] == 1
        assert [row["period"] for row in result["changes"]["excluded"]] == ["2026-12-20"]
        expected = [] if scene[0] == "subscriptions" else ["2026-12-21"]
        assert [row["period"] for row in result["changes"]["added"]] == expected
        assert not result["changes"]["removed"]
        assert not result["companion"]["what_if_override"] and result["what_if_override"]
        invalid = [dict(expected_active_version=2), dict(compare_version=3),
                   dict(override_rule=dict(skip_weekends=True)), dict(override_target=dict(mode="both"))]
        for option in invalid:
            rejected = await client.post(path + "/replay", json={**request, **option})
            assert rejected.status_code == 422
        assert query.await_count == 1
        assert (await client.get(path)).json()["state"] == "shadow"
