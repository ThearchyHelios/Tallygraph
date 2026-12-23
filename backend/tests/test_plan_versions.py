"""The version selected for a watch and the copy being edited have independent lifetimes."""
import pytest
from sqlalchemy import select

from app.db.models_metrics import SemanticMetric
from tests.test_attribution_plans import api
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_plan_trials import GOOD, GAP, start, action


async def publish(client, path, plan):
    verified = await action(client, path, plan, "trial", pairs=[GOOD])
    return await action(client, path, verified, "publish", reason="已复核业务两期变化")


async def denied(client, path, plan, endpoint="publish", **extra):
    res = await client.post(path + "/" + endpoint,
                            json={"expected_revision": plan["revision"], "reason": "复核", **extra})
    assert res.status_code in {409, 422}, res.text[:300]


@pytest.mark.parametrize("title,kind,unit", [
    ("零售收入", "sum", "元"), ("月活", "distinct_count", "人"), ("服务评分", "weighted_average", "分")])
async def test_release_execute_and_restore(iso_env, title, kind, unit):
    _, client, _ = iso_env
    path, plan = await start(client, title, kind, unit)
    await denied(client, path, plan)
    first = await publish(client, path, plan)
    assert first["active_version"] == 1
    changed = await api(client, "PUT", path, json={"expected_revision": first["revision"],
                        "draft": dict(plan["draft"], objective="每周先复盘例外情况")})
    await denied(client, path, changed)
    replay = await action(client, path, changed, "trial", version=1, pairs=[GOOD])
    assert replay["runs"][0]["draft"] == plan["draft"] and not replay["runs"][0]["current"]
    assert replay["draft"] == changed["draft"]
    await denied(client, path, replay)
    ok = await action(client, path, replay, "trial", pairs=[GOOD])
    blocked = await action(client, path, ok, "trial", pairs=[GOOD, GAP])
    await denied(client, path, blocked)
    second = await publish(client, path, blocked)
    assert second["active_version"] == 2
    restored = await action(client, path, second, "rollback", version=1, reason="恢复原来的按月复盘")
    assert restored["draft"] == first["draft"] and restored["active_version"] == 3
    assert restored["versions"][1:] == second["versions"] and restored["runs"] == [
        dict(r, current=r["draft"] == first["draft"]) for r in second["runs"]]
    await denied(client, path, second, "rollback", version=1)


async def test_existing_release_is_not_run_on_changed_metric(iso_env):
    session, client, _ = iso_env
    path, plan = await start(client)
    first = await publish(client, path, plan)
    m = await session.scalar(select(SemanticMetric).where(SemanticMetric.key == plan["metric_key"]))
    m.version += 1
    await session.commit()
    await denied(client, path, first)
    conflict = await client.post(path + "/trial", json={"expected_revision": first["revision"], "version": 1,
                                                        "pairs": [GOOD]})
    assert conflict.status_code == 409
    assert not (await api(client, "GET", path))["runs"][0]["current"]
    second = await publish(client, path, first)
    await denied(client, path, second, "rollback", version=1)


async def test_no_triggered_step_has_no_publication_proof(iso_env):
    _, client, _ = iso_env
    path, plan = await start(client)
    plan["draft"]["nodes"][0]["condition"] = "rise"
    revised = await api(client, "PUT", path, json={"expected_revision": 1, "draft": plan["draft"]})
    skipped = await action(client, path, revised, "trial", pairs=[GOOD])
    assert {step["status"] for step in skipped["runs"][0]["pairs"][0]["results"]} == {"skipped"}
    await denied(client, path, skipped)
