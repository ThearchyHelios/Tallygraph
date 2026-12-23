"""A manager inspects proposed edits while the previous publication remains in use."""
import pytest
from sqlalchemy import select

from app.db.models_metrics import SemanticMetric
from tests.test_attribution_plans import api
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_plan_trials import start, action
from tests.test_plan_versions import publish
from tests.test_plan_worker import pin, watch


@pytest.mark.parametrize("title,kind,unit", [("门店收入", "sum", "元"), ("客服评分", "weighted_average", "分")])
async def test_changes_watches_drift_and_no_write(iso_env, title, kind, unit):
    session, client, _ = iso_env
    path, plan = await start(client, title, kind, unit)
    monitor = await watch(client, plan["metric_key"])
    bound = await pin(client, await publish(client, path, plan), monitor)
    old = bound["draft"]
    updated = dict(old, nodes=[dict(old["nodes"][0], threshold=5, condition="drop")])
    diff = await action(client, path, bound, "impact", draft=updated)
    assert not diff["issues"] and "触发门槛" in str(diff["changes"]) and "移除" in str(diff["changes"])
    assert diff["watches"][0]["version"] == 1 and diff["watches"][0]["name"] == monitor["name"]
    assert diff["metrics"] == [bound["metric_name"]]
    assert bound == await api(client, "GET", path)
    updated["nodes"][0]["dimension"] = "removed"
    assert (await action(client, path, bound, "impact", draft=updated))["issues"]
    assert (await client.post(path + "/impact", json={"expected_revision": 1, "draft": old})).status_code == 409
    metric = await session.scalar(select(SemanticMetric).where(SemanticMetric.key == plan["metric_key"]))
    metric.version += 1
    await session.commit()
    assert (await api(client, "GET", path))["active_issues"]
    assert (await action(client, path, bound, "impact", draft=old))["issues"]
    fresh = await publish(client, path, bound)
    assert not fresh["active_issues"] and fresh["bindings"] == bound["bindings"]
