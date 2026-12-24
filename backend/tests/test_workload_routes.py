"""Capacity is enforced before synchronous user actions start performing work."""
import asyncio

import pytest

from app.cluster import workloads
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_watch_version_binding import _save
from tests.test_workload_admission import _policy, _queued


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_waiting_replay_and_model_upload_do_not_block_watch_check(iso_env, scene, monkeypatch):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    _policy(monkeypatch, 3)
    async with _team(session, "caliber_owner") as (_, _, client, *_):
        path = await _save(client, (await _catalog(client, sid))["metric"]["ref"])
        base = "/api/modeling/workspaces"
        current = await client.post(base, json={"name": scene[1], "source_ids": [sid]})
        assert current.is_success
        workspace = base + "/" + current.json()["id"]
        document = dict(title="确认时间", raw_text="所有统计以业务发生日期为准。")
        body = dict(version=1, start_period="2026-12-20", end_period="2026-12-21")
        async with asyncio.timeout(15):
            async with workloads.admit("evaluation"):
                # One bulk slot, one interactive reserve and one slot available to checks.
                replay = asyncio.create_task(client.post(path + "/replay", json=body))
                upload = asyncio.create_task(client.post(workspace + "/documents", json=document))
                await _queued("model")
                await _queued("replay")
                response = await asyncio.create_task(client.post(path + "/check", json={
                    "target_period": "2026-12-21", "run_diagnosis_inline": False,
                }))
                assert response.is_success, response.text
                assert not replay.done() and not upload.done()
                upload.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await upload
                await _queued("model", 0)
                assert document["title"] not in (await client.get(workspace)).text
            output = await replay
            assert output.is_success
            expected = [1, 1] if scene[0] == "subscriptions" else [53, 71]
            assert [d["value"] for d in output.json()["daily_details"]] == expected
            saved = await client.post(workspace + "/documents", json=document)
            assert saved.is_success and document["title"] in (await client.get(workspace)).text
