"""Historical simulation must never attribute today's formula to an old watch."""
import pytest

from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _ok, _team
from tests.test_definition_periods import _next, _trial
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def _save(client, ref):
    config = dict(metric_key="eligible_total", definition_ref=ref, scope={}, explicit_all_scope=True,
                  grain="day", baseline={"kind": "previous_period"}, rule={"threshold_delta": 1},
                  budget={"max_llm_calls": 0})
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
