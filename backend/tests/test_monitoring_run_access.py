"""Shared read policy for the chat, evidence, download and run surfaces."""
import pytest
from sqlalchemy import select

from app.db.models import Artifact, ConversationTurn, Run
from tests.test_monitoring_job_access import attributed_turn, downgrade  # noqa: F401
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.mark.parametrize("policy", ["enforced", "mask", "disabled", "grant"])
async def test_saved_chat_and_generic_routes_follow_live_projection(attributed_turn, policy):
    db, source, admin, actor, grant, client, job = attributed_turn
    meta = job["meta"]
    rid = job["result"]["attribution_run_id"]
    aid = await db.scalar(select(Artifact.id).where(Artifact.run_id == rid, Artifact.kind == "query_snapshot"))
    turn = "/api/chat/turns/" + meta["turn_id"] + "/attribution-context"
    chat = "/api/conversations/" + meta["conversation_id"]
    run = "/api/runs/" + rid
    paths = ("/api/monitoring/checks/" + rid, run, run + "/artifacts", run + "/events", run + "/evidence",
             run + "/report.html", run + "/export?format=svg", "/api/artifacts/" + aid,
             "/api/harness/runs/" + rid + "/proof.json")
    assert "62.22" in (await client.get(turn)).text
    assert rid in (await client.get("/api/runs?origin_kind=harness")).text
    for route in paths[:5] + paths[-2:]:
        assert (await client.get(route)).is_success, route
    if policy == "enforced":
        source.options = {"rls_policies": [{"column": "factory_code", "table": "mfg_shift_prod",
                                            "allow_values": ["F02"], "enforce_all": True}]}
    elif policy == "mask":
        source.options = {"mask_columns": ["gross_qty"]}
    elif policy == "disabled":
        source.enabled = False
    elif policy == "grant":
        await downgrade(admin, actor)
        await db.delete(grant)
    await db.commit()
    for route in paths:
        response = await client.get(route)
        assert response.status_code == 403 and "62.22" not in response.text, route
    for route in (turn, chat, "/api/runs?origin_kind=harness"):
        response = await client.get(route)
        assert response.status_code == (403 if policy == "grant" and route.startswith("/api/runs") else 200)
        assert "62.22" not in response.text and rid not in response.text and "F01" not in response.text, route
    if policy == "grant":
        assert (await client.get(turn)).json()["candidate_metric"] is None


async def test_missing_report_does_not_release_raw_harness_body(attributed_turn):
    db, source, admin, actor, grant, client, job = attributed_turn
    rid = job["result"]["attribution_run_id"]
    run = await db.get(Run, rid)
    report = await db.scalar(select(Artifact).where(Artifact.run_id == rid, Artifact.kind == "diagnosis_report"))
    assert (await client.get("/api/runs/" + rid)).is_success
    await db.delete(report)
    await db.commit()
    assert (await client.get("/api/runs/" + rid)).status_code == 403
    assert rid not in (await client.get("/api/runs?origin_kind=harness")).text
    assert run.origin["kind"] == "harness" and run.origin["monitoring"] is True
    assert (await client.get("/api/artifacts/" + report.id)).status_code == 404


async def test_unbound_old_tree_cannot_be_verified_from_turn_metadata(attributed_turn):
    db, source, admin, actor, grant, client, job = attributed_turn
    meta = job["meta"]
    turn = await db.get(ConversationTurn, meta["turn_id"])
    historical = {"attribution_trees": [{"metric_key": "legacy", "summary_markdown": "unbound old tree"}]}
    turn.meta = None
    turn.review = {"meta": historical}
    await db.commit()
    for route in ("/api/chat/turns/" + turn.id + "/attribution-context",
                  "/api/conversations/" + meta["conversation_id"]):
        response = await client.get(route)
        assert response.is_success and "unbound old tree" not in response.text


async def test_local_run_still_requires_the_original_source(watch_source):
    from app.db.models import DataSource
    from tests.fakes import auth_env
    from tests.test_monitoring_facts import diagnosis

    db, client, source, key = watch_source
    report = await diagnosis(client, key)
    rid = report["diagnosis_run_id"]
    run = await db.get(Run, rid)
    assert run.origin["monitoring"] is True
    paths = ("/api/monitoring/checks/" + rid, "/api/runs/" + rid, "/api/runs/" + rid + "/evidence",
             "/api/artifacts/" + report["report_artifact"], "/api/harness/runs/" + rid + "/proof.json")
    async with auth_env.client() as reader:
        for path in paths:
            assert (await reader.get(path)).is_success, path
        (await db.get(DataSource, source)).enabled = False
        await db.commit()
        for path in paths:
            assert (await reader.get(path)).status_code == 403, path
        assert rid not in (await reader.get("/api/runs?origin_kind=harness")).text
