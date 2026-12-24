"""A configured watch cannot send through a guessed address or a borrowed login."""
from datetime import datetime, timezone

import pytest

from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_monitoring_channels import ENDPOINT, add_channel, reference

WATCHES = "/api/monitoring/watches"


def watch_config(channels):
    return dict(metric_key="eligible_total", scope={}, explicit_all_scope=True, grain="day",
                baseline={"kind": "previous_period"}, rule={"threshold_delta": 1},
                budget={"max_llm_calls": 0}, notifications=channels)


async def create(client, channels, **extra):
    cfg = {**watch_config(channels), **extra}
    return await client.post(WATCHES, json=dict(name="确认异常后提醒", metric_key="eligible_total", draft_config=cfg))


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_can_create_internal_watch_but_cannot_borrow_a_login_or_redirect_a_channel(iso_env, scene):
    session, _, _ = iso_env
    await prepare_guide(iso_env, scene)
    async with _team(session, "caliber_owner") as (reader, _, builder, *_):
        await add_channel(session, scene[1])
        await session.commit()
        [row] = (await builder.get(ENDPOINT)).json()["items"]
        target = reference(row)
        assert (await create(reader, [target])).status_code == 403
        assert (await create(reader, [], execution_principal_ref="builder")).status_code == 403
        assert (await create(builder, [], execution_principal_ref="editor")).status_code == 403
        for bad in [dict(target, revision="changed"), dict(kind="webhook", target="https://example.invalid")]:
            assert (await create(builder, [bad])).status_code == 422
        watch = await create(reader, [])
        assert watch.status_code == 201, watch.text
        path = WATCHES + "/" + watch.json()["id"]
        for unsafe in (dict(notifications=[target]), dict(execution_principal_ref="editor")):
            draft = await reader.patch(path, json=dict(expected_revision=1, draft_config=unsafe))
            assert draft.status_code == 403, draft.text
            version = await reader.post(path + "/versions", json=dict(expected_revision=1, config=unsafe))
            assert version.status_code == 403, version.text
        saved = await reader.post(path + "/versions", json=dict(expected_revision=1))
        assert saved.is_success and saved.json()["notifications"] == []


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_no_external_activation_without_independent_check_and_current_recipient(iso_env, scene, monkeypatch):
    session, _, _ = iso_env
    await prepare_guide(iso_env, scene)
    async with _team(session, "caliber_owner") as (_, _, builder, admin, _):
        await add_channel(session, scene[1])
        await session.commit()
        [row] = (await builder.get(ENDPOINT)).json()["items"]
        watch = await create(builder, [reference(row)])
        assert watch.status_code == 201, watch.text
        path = WATCHES + "/" + watch.json()["id"]
        saved = await builder.post(path + "/versions", json=dict(expected_revision=1))
        assert saved.is_success, saved.text
        shadow = await builder.post(path + "/state", json=dict(expected_revision=2, state="shadow", version=1))
        assert shadow.is_success, shadow.text
        now = datetime(2026, 12, 22, 8, tzinfo=timezone.utc)
        monkeypatch.setattr("app.monitoring.store.utcnow", lambda: now)
        monkeypatch.setattr("app.db.base.utcnow", lambda: now)
        preview = path + "/activation?version=1"
        observed = (await builder.get(preview)).json()
        assert observed["evidence"]["status"] == "observed"
        assert not observed["allowed"] and not observed["notification_eligible"]
        assert (await admin.patch("/api/notify/channels/" + row["id"], json={"enabled": False})).is_success
        invalid = (await builder.get(preview)).json()
        assert not invalid["allowed"] and invalid["eligible_channels"] == []
        assert "渠道" in invalid["message"]
        active = dict(expected_revision=3, state="active", version=1)
        assert (await builder.post(path + "/state", json=active)).status_code == 422
        removed = await builder.post(path + "/versions", json=dict(expected_revision=3, config=dict(notifications=[])))
        assert removed.is_success, removed.text
        current = (await builder.get(path + "/activation?version=2")).json()
        assert current["allowed"] and not current["notification_eligible"]
        assert (await builder.get(path + "/versions")).json()["items"][1]["notifications"] == [reference(row)]
