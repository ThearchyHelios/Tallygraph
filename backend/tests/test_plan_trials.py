"""Business-facing historical comparison journeys via the actual HTTP surface."""
import pytest

from tests.test_attribution_plans import PATH, api, prepare
from tests.test_modeling_onboarding import iso_env  # noqa: F401

GOOD = {"base_period": "2026-04", "target_period": "2026-05"}
GAP = dict(GOOD, base_period="2026-03")


async def start(client, title="零售收入", kind="sum", unit="元"):
    key, draft = await prepare(client, title, kind, unit)
    plan = await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
    return PATH + "/" + plan["id"], plan


async def action(client, path, plan, endpoint, **args):
    return await api(client, "POST", path + "/" + endpoint, json={"expected_revision": plan["revision"], **args})


@pytest.mark.parametrize("title,kind,unit,values", [
    ("零售收入", "sum", "元", (48, 40)), ("订阅用户", "distinct_count", "人", (2, 3)),
    ("服务评分", "weighted_average", "分", (236 / 12, 424 / 50)),
])
async def test_trial_keeps_all_pairs_and_the_exact_draft(iso_env, title, kind, unit, values):
    _, client, _ = iso_env
    path, plan = await start(client, title, kind, unit)
    multi = await action(client, path, plan, "trial", pairs=[GOOD, GAP])
    batch, = multi["runs"]
    first, gap = batch["pairs"]
    assert batch["status"] == gap["status"] == "blocked" and gap["issues"]
    assert first["status"] == "passed" and first["results"][1]["status"] == "pending"
    assert (first["base_value"], first["target_value"]) == pytest.approx(values, abs=0.0001)
    for pair in ([GOOD, GOOD], [], [GOOD] * 6):
        assert (await client.post(path + "/trial", json={"expected_revision": 2, "pairs": pair})).status_code == 422
    passed = await action(client, path, multi, "trial", pairs=[GOOD])
    assert passed["runs"][0]["current"] and passed["runs"][0]["status"] == "passed"
    revised = await api(client, "PUT", path, json={"expected_revision": 3,
                        "draft": dict(plan["draft"], title="调整后的复盘")})
    assert all(not r["current"] and r["draft"] == plan["draft"] for r in revised["runs"])
    assert revised["runs"][1] == dict(batch, current=False)


async def test_scope_and_grain_never_expand_silently(iso_env):
    _, client, _ = iso_env
    path, plan = await start(client)
    for scope in ({"region": "未知区域"}, {"unknown": "A"}, {"region": ""}):
        assert (await client.post(path + "/trial", json={"expected_revision": 1, "scope": scope,
                                                         "pairs": [GOOD]})).status_code == 422
    bad = await action(client, path, plan, "trial", pairs=[dict(GOOD, base_period="2026-04-01")])
    assert bad["runs"][0]["status"] == "blocked"
    draft = dict(plan["draft"], nodes=[{"id": "manual", "kind": "investigation", "label": "拜访区域主管"}])
    edited = await api(client, "PUT", path, json={"expected_revision": bad["revision"], "draft": draft})
    passed = await action(client, path, edited, "trial", pairs=[GOOD], scope={"region": "A"})
    scoped = passed["runs"][0]
    assert scoped["status"] == "passed" and scoped["scope"] == {"region": "A"}
    assert scoped["pairs"][0]["base_value"] == scoped["pairs"][0]["target_value"] == 24
