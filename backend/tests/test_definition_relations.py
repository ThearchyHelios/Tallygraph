"""The directory joins visible, current definitions without exposing private graph metadata."""
from __future__ import annotations

from copy import deepcopy

import pytest
from sqlalchemy import delete, select, update

from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from tests.fixtures.sources import sqlite_source
from tests.publication_samples import make_workflow, publish
from tests.test_chat_definition_choice import statement
from tests.test_definition_guide import CASES, ENDPOINT, prepare_guide
from tests.test_definition_maintenance import _ok, _team
from tests.test_ledger_nlchange import _no_internals
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def _read(client, *source_ids, refs=()):
    response = await client.post(ENDPOINT, json={"datasource_ids": source_ids, "refs": refs})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _metric(sid, key, name, links=()):
    return SemanticMetric(source_id=sid, key=key, name=name, status="enabled", table_name="facts",
                          sql_expression="SUM(amount)", date_column="biz_day", links=list(links))


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_shared_factor_follows_the_live_reference_and_both_source_grants(iso_env, scene):
    session, _, tmp = iso_env
    sid, asset = await prepare_guide(iso_env, scene)
    other = await sqlite_source("partner", tmp / "records.db", schema=True)
    target = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    first, second, external = ("当期" + scene[1], "累计" + scene[1], "外部参考")
    factor = dict(kind="factor", role="numerator", target_metric_key=target.key, status="confirmed",
                  reason="private detail", probe_evidence={"private": True}, entity_key="technical_name")
    upstream = dict(kind="upstream_driver", target_metric_key="partner_metric", lag_periods=2, status="verified")
    session.add_all([
        _metric(sid, "period_value", first, [factor, factor, upstream]),
        _metric(sid, "total_value", second, [{**factor, "role": "component", "status": "verified"}]),
        _metric(other, "partner_metric", external, [dict(upstream, target_metric_key="period_value")]),
    ])
    await session.commit()
    async with _team(session, "caliber_owner") as (reader, _, builder, *_):
        visible = await _read(reader, sid, other)
        _no_internals(visible, workflow_id=asset["workflow_id"])
        assert all(internal not in str(visible) for internal in
                   (sid, other, target.key, target.id, "period_value", "technical_name", "private", external))
        rows = {item["name"]: item for item in visible if item["kind"] == "metric"}
        ref = rows[scene[1]]["ref"]
        assert rows[first]["relations"] == [dict(ref=ref, kind="factor", role="numerator")]
        assert rows[second]["relations"] == [dict(ref=ref, kind="factor", role="component")]
        assert all("relations" not in item for item in visible if item["kind"] == "published")
        assert "relations" not in (await _read(reader, sid, refs=[rows[first]["ref"]]))[0]
        broad = {item["name"]: item for item in await _read(builder, sid, other)}
        assert broad[first]["relations"][1] == dict(ref=broad[external]["ref"], kind="upstream_driver", lag_periods=2)
        assert broad[external]["relations"] == [dict(ref=rows[first]["ref"], kind="upstream_driver", lag_periods=2)]
        narrow = {item["name"]: item for item in await _read(builder, sid)}
        assert narrow[first]["relations"] == rows[first]["relations"]
        assert "relations" not in (await _read(builder, other))[0]

        selection = dict(ref=ref, datasource_ids=[sid])
        change = dict(changes={"owner": "月报核对人"}, reason="核对负责人变更后两处引用的一致性")
        review = await _ok(builder, selection, "preview", **change)
        updated = await _ok(builder, selection, "publish", receipt=review["receipt"], **change)
        assert updated["ref"] != ref
        changed = {item["name"]: item for item in await _read(reader, sid) if item["kind"] == "metric"}
        assert changed[scene[1]]["ref"] == updated["ref"]
        for root in (first, second):
            assert changed[root]["relations"][0]["ref"] == updated["ref"]
        await session.execute(delete(AppGrant).filter_by(principal="reader"))
        await session.commit()
        assert await _read(reader, sid, other) == []


async def test_hidden_unapproved_and_malformed_links_never_create_directory_branches(iso_env):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[1])
    session.add(_metric(sid, "legacy", "历史服务量"))
    await session.flush()
    await session.execute(update(SemanticMetric).where(SemanticMetric.key == "legacy").values(links=7))
    factor = dict(kind="factor", target_metric_key="eligible_total", role="addend", status="confirmed")
    session.add(_metric(sid, "selected", "服务量", [
        *[dict(factor, status=s) for s in ("proposed", "rejected", None)],
        *[dict(factor, target_metric_key=k) for k in ("unknown", "unconfirmed", "selected", [])],
        dict(factor, kind="private"), dict(factor, role="private"), None,
        *[dict(kind="upstream_driver", target_metric_key="eligible_total", status="verified", lag_periods=lag)
          for lag in (-1, 13, True, "private")],
    ]))
    await session.commit()
    assert all("relations" not in item for item in await _read(client, sid))


async def test_identically_named_publications_and_sources_get_distinct_opaque_groups(iso_env):
    session, client, tmp = iso_env
    sid, old = await prepare_guide(iso_env, CASES[0])
    graph = statement("实收金额", "SUM(amount)", "db_query__retail", table="facts", column="biz_day")
    card = next(node for node in graph["nodes"] if node["id"] == "card")
    measures = card["data"]["config"]["metrics"]
    measures.append(dict(deepcopy(measures[0]), id="second", name="实收复核"))
    new = await make_workflow(graph=graph)
    await publish(client, new)
    # These two physical identifiers both have an empty business caption.
    left = await sqlite_source("bank_one", tmp / "records.db")
    right = await sqlite_source("bank_two", tmp / "records.db")
    session.add_all([_metric(left, "left_paid", "已支付"), _metric(right, "right_paid", "已支付")])
    await session.commit()
    index = await _read(client, sid, left, right)
    again = await _read(client, right, left, sid)
    assert index == again
    assert all(value not in str(index) for value in
               (old["workflow_id"], new["workflow_id"], left, right, "bank_one", "bank_two"))
    by_source = [row for row in index if row["name"] == "已支付"]
    assert len(by_source) == 2 and len({row["group_ref"] for row in by_source}) == 2
    by_card = [row for row in index if row["kind"] == "published"]
    assert len(by_card) == 3 and len({row["caption"] for row in by_card}) == 1
    assert len({row["group_ref"] for row in by_card}) == 2
    assert len({row["group_ref"] for row in by_card if row["name"] == "实收金额"}) == 2
    assert "group_ref" not in (await _read(client, left))[0]
    async with _team(session, "domain_owner") as (reader, *_):
        own = await _read(reader, sid, left, right)
        assert len(own) == 2 and all("group_ref" not in row for row in own)
