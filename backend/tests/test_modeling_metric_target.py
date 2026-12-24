"""Maintain a specific published metric in a workspace containing an earlier candidate."""
import os
from contextlib import aclosing
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate
from app.db.models_monitoring import MetricWatch
from app.monitoring.watch_context import published_watch_context
from tests.fakes import auth_env
from tests.test_measure_journeys import api, fields, workspace
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


SCENES = {
    "support": ("客服工单数", "count", "件", [3, 4]),
    "subscriptions": ("月活用户", "distinct_count", "人", [2, 3]),
    "retail": ("门店营收增长率", "growth", "%", [300, -20]),
}


async def published(env, scene="support"):
    db, client, _ = env
    name, kind, unit, totals = SCENES[scene]
    path = await workspace(client, name)
    rows = [{"period": p, "expected_value": v} for p, v in zip(("2026-04", "2026-05"), totals, strict=True)]
    await api(client, "POST", path + "/documents", json={
        "title": "业务月报", "doc_role": "reference_answer", "raw_text": "台账核对",
        "structured_tables": [{"sheet": "月报", "columns": list(rows[0]), "rows": rows}],
    })
    await api(client, "PUT", path + "/field-mappings", json=fields(kind, unit))
    await api(client, "POST", path + "/verify", json={})
    detail = await api(client, "GET", path)
    candidate, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    key = candidate["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [key], "request_id": scene,
    })
    metric = (await db.scalars(select(SemanticMetric))).one()
    # An unrelated pending draft sorts first and must never be selected by the link.
    db.add(ModelingCandidate(workspace_id=detail["id"], candidate_key="000_other", kind="metric", label="另一项草稿"))
    await db.commit()
    reopened = await api(client, "GET", path)
    assert [c["candidate_key"] for c in reopened["candidates"] if c["kind"] == "metric"] == ["000_other", key]
    return path, key, dict(metric=metric.key, version=metric.version)


async def test_metric_link_pins_origin_edition_and_current_builder(iso_env):
    db, client, _ = iso_env
    path, key, target = await published(iso_env)
    detail = await api(client, "GET", path, params=target)
    assert detail["target_candidate"] == key
    other = await api(client, "POST", "/api/modeling/workspaces", json={"name": "另一个空间"})
    assert (await client.get("/api/modeling/workspaces/" + other["id"], params=target)).status_code == 409
    assert (await client.get(path, params={"metric": target["metric"]})).status_code == 409
    stale = {**target, "version": target["version"] + 1}
    assert (await client.get(path, params=stale)).status_code == 409
    requests = {
        "/verify": {"candidate_keys": [key]},
        "/impact-preview": {"selected_candidate_keys": [key]},
        "/publish": {"selected_candidate_keys": [key], "request_id": "maintain", "expected_revision": detail["revision"]},
        "/watch-draft": {"candidate_key": key, "explicit_all_scope": True},
        "/reimport-v2": {"candidate_key": key, "title": "修订说明", "raw_text": "事后核对"},
        "/v2-diff/apply": {"candidate_key": key, "accept_fields": [], "reject_fields": []},
    }
    for suffix, body in requests.items():
        r = await client.post(path + suffix, params=stale, json=body)
        assert r.status_code == 409, (suffix, r.text)
        wrong = {k: ["000_other"] if k.endswith("_keys") else "000_other" if k == "candidate_key" else v
                 for k, v in body.items()}
        r = await client.post(path + suffix, params=target, json=wrong)
        assert r.status_code == 409, (suffix, r.text)
    password = uuid4().hex
    admin = await auth_env.turn_on_local("maintainer", uuid4().hex)
    try:
        await auth_env.make_user("reader", "user", password)
        async with aclosing(await auth_env.login("reader", password)) as reader:
            assert (await reader.get(path)).status_code == 200
            assert (await reader.get(path, params=target)).status_code == 403
            for suffix, body in requests.items():
                assert (await reader.post(path + suffix, params=target, json=body)).status_code == 403
    finally:
        await admin.aclose()
        remember_settings({})
    assert not await db.scalar(select(MetricWatch))


async def test_unknown_revision_target_is_never_replaced_by_first_metric(iso_env):
    _, client, _ = iso_env
    path, _, _ = await published(iso_env)
    before = await api(client, "GET", path)
    result = await client.post(path + "/reimport-v2", json={
        "candidate_key": "not_available", "title": "已下线指标", "raw_text": "按日汇总",
    })
    assert result.status_code == 422
    after = await api(client, "GET", path)
    for field in ("documents", "candidates", "revision"):
        assert before[field] == after[field]


async def test_watch_invalid_numbers_do_not_turn_into_defaults(iso_env):
    db, client, _ = iso_env
    path, key, _ = await published(iso_env)
    rule = dict(direction="up", change_unit="abs", threshold_delta=4, recover_abs=1,
                consecutive=2, recover_periods=2)
    for field, value in [("threshold_delta", n) for n in ["", "unknown", None, 0, -1, True]] + [
        ("consecutive", 1.2), ("consecutive", 0), ("recover_periods", 31), ("recover_abs", -3),
        ("change_unit", "pp"), ("direction", ""), ("consecutive", True),
    ]:
        r = await client.post(path + "/watch-draft", json={
            "candidate_key": key, "explicit_all_scope": True, "rule": {**rule, field: value},
        })
        assert r.status_code == 422, (field, value, r.status_code)
    assert not await db.scalar(select(MetricWatch))


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires production UI and Chrome")
@pytest.mark.parametrize("scene", SCENES)
async def test_card_to_model_and_watch_in_browser(iso_env, scene):
    db, _, tmp = iso_env
    _, key, target = await published(iso_env, scene)
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / scene
    out.mkdir(parents=True, exist_ok=True)
    await _run_browser(out, scene, key, script="check-modeling-maintenance.mjs")
    watch = (await db.scalars(select(MetricWatch))).one()
    assert watch.metric_key == target["metric"] and watch.state == "draft"
    rule = watch.draft_config["rule"]
    assert (rule["direction"], rule["change_unit"], rule["consecutive"], rule["recover_periods"]) == {
        "support": ("up", "abs", 1, 3), "subscriptions": ("both", "pct", 1, 3), "retail": ("down", "pp", 1, 3),
    }[scene]
    expected = {
        "support": {"threshold_delta": 4, "recover_abs": .5},
        "subscriptions": {"rise_pct": 8, "drop_pct": 8, "recover_pct": .5},
        "retail": {"drop_pp": 3, "recover_pp": .5},
    }[scene]
    assert expected.items() <= rule.items()


async def test_reopen_and_apply_only_the_reviewed_document(iso_env):
    _, client, _ = iso_env
    path, key, target = await published(iso_env)

    async def read():
        info = await api(client, "GET", path, params=target)
        return next(c for c in info["candidates"] if c["candidate_key"] == key)

    async def compare(note):
        await api(client, "POST", path + "/reimport-v2", params=target, json={
            "candidate_key": key, "title": "客服说明", "raw_text": note,
        })
        return (await read())["pending_revision"]

    first = await compare("口径定义为所有服务记录的数量。")
    second_text = "口径定义为所有客服渠道的服务记录，每条记录计一次。"
    latest = await compare(second_text)
    assert first["review_ref"] != latest["review_ref"]
    assert (await read())["pending_revision"] == latest
    request = dict(candidate_key=key, accept_fields=["business_summary"], review_ref=first["review_ref"])
    stale = await client.post(path + "/v2-diff/apply", params=target, json=request)
    assert stale.status_code == 409 and (await read())["pending_revision"] == latest
    request.update(review_ref=latest["review_ref"])
    await api(client, "POST", path + "/v2-diff/apply", params=target, json=request)
    current = await read()
    assert current["payload"]["business_summary"] == second_text
    assert current["pending_revision"] is None
    summary, = [f for f in current["draft_changes"] if f["field"] == "business_summary"]
    assert summary["draft"] == second_text and summary["previous"] != second_text
    assert (await read())["draft_changes"] == current["draft_changes"]
    duplicate = await client.post(path + "/v2-diff/apply", params=target, json=request)
    assert duplicate.status_code == 409


@pytest.mark.parametrize("scene", SCENES)
async def test_unpublished_revision_preserves_the_previous_watch_rules(iso_env, scene):
    db, client, _ = iso_env
    path, key, target = await published(iso_env, scene)
    metric = (await db.scalars(select(SemanticMetric))).one()
    before = await published_watch_context(db, metric)
    assert before["reconcile_spec"]["fact_table"] == metric.table_name
    comparison = await api(client, "POST", path + "/reimport-v2", params=target, json={
        "candidate_key": key, "title": "新版说明", "raw_text": "口径定义为业务月报中完成复核的全部记录。",
    })
    await api(client, "POST", path + "/v2-diff/apply", params=target, json={
        "candidate_key": key, "accept_fields": ["business_summary"],
        "review_ref": comparison["diff_items"][0]["review_ref"],
    })
    candidate = await db.scalar(select(ModelingCandidate).where(ModelingCandidate.target_ref == metric.key)
                                .execution_options(populate_existing=True))
    assert candidate.status != "published"
    from app.modeling.analyzer import serialize_candidate
    reader_changes = serialize_candidate(candidate, include_technical=False)["draft_changes"]
    assert any(f["field"] == "business_summary" for f in reader_changes)
    assert all("previous" not in f and "technical" not in f for f in reader_changes)
    assert await published_watch_context(db, metric) == before
    # Even a locally verified edit must not replace the calculation before publication.
    candidate.status = "verified"
    candidate.payload = {**candidate.payload, "technical": {
        **candidate.payload["technical"], "reconcile_spec": {"fact_table": "unpublished"},
    }}
    await db.commit()
    assert await published_watch_context(db, metric) == before
    baseline = candidate.baseline_payload
    candidate.baseline_payload = {**baseline, "technical": {**baseline["technical"], "source_id": "unrelated"}}
    await db.commit()
    assert not await published_watch_context(db, metric)
    candidate.baseline_payload = {}
    await db.commit()
    assert not await published_watch_context(db, metric)


async def test_optional_business_spec_is_one_explicit_creation(iso_env):
    _, client, _ = iso_env
    root = "/api/modeling/workspaces"
    original = await api(client, "GET", root)
    for description in (" ", "就诊人次" * 15100):
        invalid = await client.post(root, json={
            "name": "医院门诊", "description": description, "save_description_as_spec": True,
        })
        assert invalid.status_code == 422
    assert (await api(client, "GET", root))["items"] == original["items"]

    description = "按自然月统计有过门诊记录的就诊人次。"
    for save in (False, True):
        body = dict(name="医院门诊", description=description)
        if save:
            body["save_description_as_spec"] = True
        created = await api(client, "POST", root, json=body)
        detail = await api(client, "GET", root + "/" + created["id"])
        assert detail["description"] == description
        assert detail["candidates"] == [] and not detail["active_snapshot_version"]
        assert [d["excerpt"] for d in detail["documents"]] == ([description] if save else [])
        if save:
            doc, = detail["documents"]
            assert doc["doc_role"] == "business_spec"
            assert doc["created_by"] == detail["owner"]


async def test_business_user_and_builder_compare_same_subject_without_cross_workspace_decisions(iso_env):
    db, _, _ = iso_env
    path, key, _ = await published(iso_env)
    password = uuid4().hex
    admin = await auth_env.turn_on_local("report_owner", uuid4().hex)
    try:
        await auth_env.make_user("specialist", "user", password)
        async with aclosing(await auth_env.login("specialist", password)) as user:
            first = await api(admin, "GET", path)
            other = await api(user, "POST", "/api/modeling/workspaces", json={"name": "客服交接"})
            other_path = "/api/modeling/workspaces/" + other["id"]
            db.add(ModelingCandidate(workspace_id=other["id"], candidate_key=key, kind="metric", label="交接工单数",
                                     payload={"business_summary": "客服交接总量"}, baseline_payload={"business_summary": "客服交接总量"}))
            await db.commit()

            body = {"candidate_key": key, "title": "客服说明", "raw_text": "口径定义为每月客服工单总件数。"}
            left = await api(admin, "POST", path + "/reimport-v2", json=body)
            right = await api(admin, "POST", other_path + "/reimport-v2", json=body)
            original = left["diff_items"][0]["review_ref"]
            assert right["diff_items"][0]["review_ref"] != original
            decision = dict(candidate_key=key, accept_fields=["business_summary"], review_ref=original)
            assert (await user.post(other_path + "/v2-diff/apply", json=decision)).status_code == 409
            assert (await user.post(path + "/v2-diff/apply", json={"candidate_key": key})).status_code == 409
            opened = await api(user, "GET", path)
            candidate = next(c for c in opened["candidates"] if c["candidate_key"] == key)
            review = candidate["pending_revision"]
            assert review["review_ref"] == original and "impact" not in review
            assert all("baseline_b" not in f for f in review["fields"])
            assert "technical" not in candidate["payload"] and "_pending_v2_diff" not in candidate["payload"]

            new = await api(admin, "POST", path + "/reimport-v2", json={**body, "raw_text": "口径定义为受理工单总件数。"})
            assert (await user.post(path + "/v2-diff/apply", json=decision)).status_code == 409
            decision.update(review_ref=new["diff_items"][0]["review_ref"])
            await api(user, "POST", path + "/v2-diff/apply", json=decision)
            updated = await api(admin, "GET", path)
            changed = next(c for c in updated["candidates"] if c["candidate_key"] == key)
            assert changed["decided_by"] == "specialist" and not changed["pending_revision"]
            assert changed["payload"]["business_summary"] == "口径定义为受理工单总件数。"
            assert updated["revision"] > first["revision"]
            assert changed["status"] != "published"
            stale_preview = await admin.post(path + "/publish", json={
                "request_id": "stale_preview", "expected_revision": first["revision"], "selected_candidate_keys": [key],
            })
            assert stale_preview.status_code == 409
            assert updated["active_snapshot_version"] == first["active_snapshot_version"]
            impact = updated["onboarding_state"]["last_document_change_impact"]
            assert [c["candidate_key"] for c in impact["affected_candidates"]] == [key]
    finally:
        await admin.aclose()
        remember_settings({})


async def test_declining_a_conflict_does_not_mark_omissions_as_custom_rules(iso_env):
    db, client, _ = iso_env
    path, key, target = await published(iso_env)
    row = await db.scalar(select(ModelingCandidate).where(ModelingCandidate.candidate_key == key))
    row.local_override_fields = ["business_summary"]
    await db.commit()
    comparison = await api(client, "POST", path + "/reimport-v2", params=target, json={
        "candidate_key": key, "title": "新版客服说明", "raw_text": "口径定义为各渠道受理工单总件数。",
    })
    item, = comparison["diff_items"]
    assert item["conflict_count"] == 1
    assert any(f["state"] == "missing" for f in item["fields"])
    result = await api(client, "POST", path + "/v2-diff/apply", params=target, json={
        "candidate_key": key, "reject_fields": [f["field"] for f in item["fields"]], "review_ref": item["review_ref"],
    })
    assert result["local_override_fields"] == ["business_summary"]
    info = await api(client, "GET", path)
    conflict, = [q for q in info["questions"] if q["category"] == "v2_diff"]
    assert conflict["status"] == "answered" and conflict["selected_option"] == "keep_local"
    assert not any(c["pending_revision"] for c in info["candidates"])


async def test_replacement_without_changes_cannot_revive_older_proposal(iso_env):
    db, client, _ = iso_env
    path, key, target = await published(iso_env)
    candidate = await db.scalar(select(ModelingCandidate).where(ModelingCandidate.candidate_key == key))
    candidate.local_override_fields = ["business_summary"]
    await db.commit()

    async def compare(note):
        res = await api(client, "POST", path + "/reimport-v2", params=target, json={
            "candidate_key": key, "title": "调整口径", "raw_text": note,
        })
        return res["diff_items"][0]

    prior = await compare("口径定义为全部服务记录数。")
    current = await compare("合同续签另行安排。")
    assert not current["review_ref"]
    info = await api(client, "GET", path)
    assert not any(c["pending_revision"] for c in info["candidates"])
    conflict, = [q for q in info["questions"] if q["category"] == "v2_diff"]
    assert conflict["status"] == "withdrawn"
    question = await client.post(path + "/questions/" + conflict["id"] + "/resolve", json={
        "action": "answer", "expected_revision": conflict["revision"], "selected_option": "accept_v2",
    })
    assert question.status_code == 409
    stale = await client.post(path + "/v2-diff/apply", params=target, json={
        "candidate_key": key, "review_ref": prior["review_ref"], "accept_fields": ["business_summary"],
    })
    assert stale.status_code == 409


async def test_question_and_comparison_resolve_each_rule_only_once(iso_env):
    db, client, _ = iso_env
    path, key, target = await published(iso_env)
    candidate = await db.scalar(select(ModelingCandidate).where(ModelingCandidate.candidate_key == key))
    candidate.local_override_fields = ["business_summary"]
    await db.commit()
    note = "口径定义为受理工单总量。"
    await api(client, "POST", path + "/reimport-v2", params=target, json={
        "candidate_key": key, "title": "客服说明", "raw_text": note,
    })
    info = await api(client, "GET", path)
    conflict, = [q for q in info["questions"] if q["category"] == "v2_diff"]
    active = next(c for c in info["candidates"] if c["candidate_key"] == key)
    prior = active["pending_revision"]["review_ref"]
    await api(client, "POST", path + "/questions/" + conflict["id"] + "/resolve", json={
        "action": "answer", "expected_revision": conflict["revision"], "selected_option": "accept_v2",
    })
    updated = await api(client, "GET", path)
    current = next(c for c in updated["candidates"] if c["candidate_key"] == key)
    assert current["pending_revision"] is None
    assert current["payload"]["business_summary"] == note
    stale = await client.post(path + "/v2-diff/apply", params=target, json={
        "candidate_key": key, "review_ref": prior, "reject_fields": ["business_summary"],
    })
    assert stale.status_code == 409
