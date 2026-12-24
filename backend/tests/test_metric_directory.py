"""Business readers must distinguish the source of a definition before requesting changes."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.data.metric_governance import metric_consumers
from app.db.models import WorkflowVersion
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingWorkspace
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _team
from tests.test_ledger_nlchange import _no_internals
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_plan_worker import watch


async def _assign(session, sid, *, legacy=False):
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    workspace = ModelingWorkspace(name="月度核对", source_ids=[sid], status="published")
    session.add(workspace)
    await session.flush()
    if not legacy:
        metric.owner_workspace_id = workspace.id
    session.add(ModelingCandidate(
        workspace_id=workspace.id, kind="metric", candidate_key="monthly", label=metric.name,
        status="published", target_ref=metric.key, baseline_payload={"technical": {"source_id": sid}},
    ))
    await session.commit()
    return metric, workspace


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_authorized_directory_routes_same_name_to_distinct_owners(iso_env, scene):
    session, client, _ = iso_env
    sid, asset = await prepare_guide(iso_env, scene)
    metric, workspace = await _assign(session, sid)
    async with _team(session, "domain_owner") as (reader, reviewer, builder, _, _):
        index = await _catalog(reader, sid)
        assert index["metric"]["origin"] == "modeling"
        assert index["published"]["origin"] == "workflow"
        assert index["published"]["release_level"] == "published"
        refs = [item["ref"] for item in index.values()]
        for user, publish in [(reader, False), (reviewer, True)]:
            details = await _catalog(user, sid, refs)
            assert details["metric"]["can_monitor"]
            assert not details["published"]["can_monitor"]
            for kind, row in details.items():
                assert row["origin"] == index[kind]["origin"]
                assert row["can_publish_guidance"] is publish
                assert row["impact"] == {"scope": "restricted"}
                assert "management" not in row
            for items in [index, details]:
                _no_internals(list(items.values()), workflow_id=asset["workflow_id"])
                assert all(value not in str(items) for value in (workspace.id, metric.key, sid, "biz_day"))
        managed = await _catalog(builder, sid, refs)
        assert managed["metric"]["management"] == {"workspace_id": workspace.id, "metric_key": metric.key}
        assert managed["published"]["management"] == {"workflow_id": asset["workflow_id"]}
        assert managed["published"]["impact"]["scope"] == "workflow"


async def test_legacy_publications_follow_source_and_never_take_over_an_unrelated_metric(iso_env):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    metric, workspace = await _assign(session, sid, legacy=True)
    item = (await _catalog(client, sid))["metric"]
    assert item["origin"] == "modeling"
    assert (await _catalog(client, sid, [item["ref"]]))["metric"]["management"]["workspace_id"] == workspace.id
    candidate = await session.scalar(select(ModelingCandidate).filter_by(workspace_id=workspace.id))
    candidate.baseline_payload = {"technical": {"source_id": "unrelated"}}
    await session.commit()
    assert not (await metric_consumers(session, [metric]))[metric.key].workspace_id
    assert (await _catalog(client, sid))["metric"]["origin"] == "independent"
    await watch(client, metric.key)
    detail = (await _catalog(client, sid, [item["ref"]]))["metric"]
    assert detail["impact"]["watches"] == 1
    assert detail["management"] == {"metric_id": metric.id}


@pytest.mark.parametrize("level", ["governed", None])
async def test_workflow_governance_uses_the_published_version_and_keeps_legacy_unknown(iso_env, level):
    session, client, _ = iso_env
    sid, asset = await prepare_guide(iso_env, CASES[1])
    version = await session.scalar(select(WorkflowVersion).filter_by(workflow_id=asset["workflow_id"], version=1))
    version.level = level
    await session.commit()
    item = (await _catalog(client, sid))["published"]
    assert item["release_level"] == (level or "unknown")
    assert (await _catalog(client, sid, [item["ref"]]))["published"]["release_level"] == item["release_level"]


async def test_visible_references_follow_owner_policy_and_run_version(iso_env):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[2])
    async with _team(session, "domain_owner") as (reader, reviewer, builder, admin, _):
        ref = (await _catalog(reader, sid))["metric"]["ref"]
        created = await watch(reader, "eligible_total")
        for client, title in ((builder, "当前用户的复核方案"), (admin, "其他用户的方案")):
            resp = await client.post("/api/monitoring/plans", json={
                "metric_key": "eligible_total", "draft": {"title": title}
            })
            assert resp.status_code == 201, resp.text
        detail = (await _catalog(reader, sid, [ref]))["metric"]
        published = (await _catalog(reader, sid))["published"]["ref"]
        assert detail == (await _catalog(reader, sid, [published, ref]))["metric"]
        assert detail["impact"] == {"scope": "restricted"}
        assert detail["related"] == dict(watches=[dict(
            id=created["id"], name="每月异常复盘", state="shadow", draft=True, active_edition=1
        )], plans=[], metrics=[])
        self_only = (await _catalog(reviewer, sid, [ref]))["metric"]
        assert "related" not in self_only
        assert created["id"] not in str(self_only)
        owned = (await _catalog(builder, sid, [ref]))["metric"]
        assert owned["impact"]["plans"] == 2
        assert owned["can_plan"]
        assert [p["name"] for p in owned["related"]["plans"]] == ["当前用户的复核方案"]
        assert "其他用户的方案" not in str(owned)
