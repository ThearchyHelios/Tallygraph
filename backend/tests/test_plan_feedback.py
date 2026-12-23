"""No model substitutes. Invalid review paths must stop before model selection."""
import pytest
from sqlalchemy import select

from app.db.models_metrics import SemanticMetric
from tests.test_attribution_plans import PATH, api
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_plan_trials import GOOD, GAP, start, action
from tests.test_plan_versions import publish


@pytest.mark.parametrize("title,kind,unit", [("门店收入", "sum", "元"), ("客服评分", "weighted_average", "分"),
                                           ("订阅月活", "distinct_count", "人")])
async def test_feedback_tracks_the_execution_and_does_not_rewrite_a_release(iso_env, title, kind, unit):
    session, client, _ = iso_env
    path, plan = await start(client, title, kind, unit)
    v1 = await publish(client, path, plan)
    run = await action(client, path, v1, "trial", version=1, pairs=[GOOD])
    attempt = dict(mode="feedback", metric_key=plan["metric_key"], draft=plan["draft"], plan_id=plan["id"])
    assert (await client.post(PATH + "/assist", json=attempt)).status_code == 422
    note = dict(node_id="holidays", run_id=run["runs"][0]["id"], decision="uncertain", comment="还要问当地同事")
    recorded = await action(client, path, run, "feedback", **note)
    corrected = await action(client, path, recorded, "feedback", **dict(note, decision="rejected",
                             comment="已和一线核实，两个期间都没有节假日。"))
    feedback, = corrected["feedback"]
    assert feedback["decision"] == "rejected" and feedback["run_id"] == note["run_id"]
    assert corrected["versions"] == v1["versions"] and corrected["draft"] == v1["draft"]
    assert corrected["runs"] == run["runs"]
    assert (await client.post(PATH + "/assist", json={**attempt, "feedback": [note]})).status_code == 422
    assert (await client.post(PATH + "/assist", json=attempt)).status_code == 503  # eligible, offline
    plan["draft"]["nodes"][0]["threshold"] = 10
    assert (await client.post(PATH + "/assist", json=attempt)).status_code == 422  # ancestor changed
    m = await session.scalar(select(SemanticMetric).where(SemanticMetric.key == plan["metric_key"]))
    m.version += 1
    await session.commit()
    assert (await client.post(PATH + "/assist", json=dict(attempt, draft=v1["draft"]))).status_code == 422
    assert (await api(client, "GET", path))["feedback"] == [feedback]


async def test_feedback_cannot_cross_plans_or_attach_to_unexecuted_items(iso_env):
    _, client, _ = iso_env
    path, plan = await start(client)
    unrelated = await api(client, "POST", PATH, json={"metric_key": plan["metric_key"], "draft": plan["draft"]})
    bad = await action(client, path, plan, "trial", pairs=[GAP])
    draft = plan["draft"]
    draft["nodes"][1]["condition"] = "rise"
    edited = await api(client, "PUT", path, json=dict(expected_revision=bad["revision"], draft=draft))
    valid = await action(client, path, edited, "trial", pairs=[GOOD])
    for target, selected, run, node in [(path, valid, valid, "holidays"), (path, valid, valid, "unknown"),
                                        (path, valid, bad, "region"),
                                        (PATH + "/" + unrelated["id"], unrelated, valid, "region")]:
        res = await client.post(target + "/feedback", json=dict(run_id=run["runs"][0]["id"], node_id=node,
                                decision="confirmed", comment="核查过", expected_revision=selected["revision"]))
        assert res.status_code == 422
    assert not (await api(client, "GET", path))["feedback"]
