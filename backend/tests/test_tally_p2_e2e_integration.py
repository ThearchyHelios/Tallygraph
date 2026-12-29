"""End-to-end Phase 2 releases, version-store retention and sealed replay."""
from __future__ import annotations

import json
import sqlite3
import unittest
from contextlib import closing
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select, update

from app.core.crypto import encrypt
from app.data import introspect, table_versions, tally_readonly
from app.db.base import new_id, utcnow
from app.db.models import DataSource, SourceSnapshot, User
from app.db.models_tally import TallyPin, TallyRecord, TallyRegistration
from app.tally.contracts import Period, Refusal, digest, number
from app.tally.host import (
    access, actions, governance, learn_registration, learning, learning_checks, learning_turn, service, trials,
)
from app.tally.tse import assurance, executor_v2
from app.tally.tse.planner_v2 import build_logical_plan
from app.tally.tse.projection import ProbeBinding, verify_schema
from app.tally.tsm.binding import Calendar
from app.tally.tsm.knowledge import Proposal, semantic_projection
from app.tally.tsm.rules import DefaultRuleCompiler
from app.tally.v2_contracts import AlignNode, DisplaySpec, ExecutionRequestV2, ExecutionResultV2, TemporalProbeSpec
from tests import test_tally_p2_tse_temporal_multifact as tse, test_tally_v2_e2e_unified as phase1
from tests.test_tally_learning_checks import Turn
from tests.test_tally_learning_runtime import task  # noqa: F401
from tests.test_tally_m1_registration import packet_command
from tests.test_tally_p2_host_bitemporal_ui import AFTER, BEFORE, WINDOW, PhaseTwoFixture, proposal
from tests.test_tally_p2_tse_temporal_multifact import db  # noqa: F401
from tests.test_tally_r4_guard_models import reply, wire  # noqa: F401


class PublishedSnapshots(PhaseTwoFixture):
    async def test_gc_keeps_only_bound_dimension_outside_rollback_history(self):
        await self.setup_sources(immutable=True)
        release = await self.publish(proposal())
        edge = release.d.binding.relations["ordered"]
        source = await self.s.get(DataSource, edge.to_source_id)
        assert edge.snapshot_id == source.current_snapshot_id
        assert edge.to_source_id == self.choices[2].source_id

        # Expire trial pins and exceed the real rollback window. Only the head
        # manifest can protect the version bound to both roles before first use.
        await self.s.execute(update(TallyPin).values(expires_at=utcnow()))
        await self.s.commit()
        replacements = []
        for version in range(table_versions.SNAPSHOT_KEEP + 2):
            added = await table_versions.publish_upload(
                self.s, source, f"other\n{version}\n".encode(), "replacement.csv")
            replacements.append(added.snapshot_id)
        await table_versions.gc(self.s)
        obsolete = await self.s.get(SourceSnapshot, replacements[0], populate_existing=True)
        assert obsolete.retired_at and not Path(obsolete.db_path).exists()
        assert source.current_snapshot_id == replacements[-1] != edge.snapshot_id
        pinned = await table_versions.resolve_source(self.s, source, edge.snapshot_id)
        assert pinned.snapshot_id == edge.snapshot_id and Path(pinned.database).is_file()
        result = await service.execute_v2(self.s, self.actor, ExecutionRequestV2(
            release_id=release.row.id, period=WINDOW, as_of=AFTER, groups=["ordered", "current"]), key=new_id())
        assert result["parent_total"] == "70"
        assert len(result["assurance"]["fact_proofs"]["sales"]["join_proofs"]) == 2


REFERENCE = Period(start="2025-12-30", end="2026-01-01")
MATERIAL = "按订单发生日与期末部门核算达成率。自一月二日起仅计入优先渠道的订单，计划金额不变。"
GROUPS = ["order_dept", "current_dept"]


def achievement():
    edge = dict(dimension_table="T3", join_keys=[dict(fact_col="staff", dim_col="emp")],
                temporal_mode="scd2_interval", valid_from_col="since_d", valid_to_col="until_d",
                known_at_col="known", revision_col="rev", cancelled_col="cancelled",
                exposed_field="dept", unmatched_policy="reject")
    fact = dict(day="d", keys=["k"], known_at_col="known")
    return dict(
        name="达成率", unit="%", axes={},
        fact=dict(fact, table="T1", fact_id="sales", revision_mode="latest", revision_col="rev",
                  cancelled_col="cancelled", moved_day_policy="reject_moved_day"),
        extra_facts=[dict(fact, table="T4", fact_id="plan")],
        relations=[dict(edge, edge_id=f"{fid}_{role}", from_fact=fid, role=role, temporal_anchor=anchor)
                   for fid in ("sales", "plan") for role, anchor in zip(GROUPS, ("fact_day", "period_end"), strict=True)],
        rule_layers=[dict(layer_id="priority_only", target_scope="left", provenance_ref="section1",
                          effective=dict(start="2026-01-02", end="2026-02-01"),
                          predicate=dict(op="leaf", leaf=dict(term_id="channel", op="eq", values=["priority"])))],
        variants=[dict(meaning="实收占计划金额的比例", quote=MATERIAL, left=dict(op="sum", field="amount"),
                       right=dict(op="sum", field="amount", fact_id="plan"))],
    )


async def catalog(s, db):
    # Both windows have an employee transfer. The first day's old department
    # becomes the new one at period end. Each day's independent plan is 50.
    seen = db.stamp("2026-01-03 04:00:00")
    late = db.stamp("2026-01-04 00:00:00")
    await db.execute(
        f"""INSERT INTO {{departments}} VALUES
            (12,'old','2025-12-01','2025-12-31',{seen},1,0),
            (12,'corrected','2025-12-31',NULL,{seen},1,0)""",
        f"""INSERT INTO {{orders}} VALUES
            ('2025-12-30',4,12,'A',5,1,0,{seen},'store'),
            ('2025-12-31',5,12,'B',15,1,0,{seen},'online')""",
        "INSERT INTO {orders_n} VALUES ('2025-12-30',1),('2025-12-31',1)",
        "CREATE TABLE {capacity} (d DATE, k INTEGER, staff INTEGER, known {clock}, amount INTEGER)",
        "INSERT INTO {capacity} SELECT d,k,staff,known,50 FROM {orders}",
        "CREATE TABLE {capacity_n} (d DATE, n INTEGER)",
        "INSERT INTO {capacity_n} SELECT * FROM {orders_n}",
        f"INSERT INTO {{orders}} VALUES ('2026-01-01',1,11,'A',12,2,0,{late},'store')",
    )
    return await register_tables(s, db, "orders", "orders_n", "departments", "capacity", "capacity_n")


async def register_tables(s, db, *tables):
    names = [db.tables[k] for k in tables]
    async with db.engine.connect() as conn:
        schema = await conn.run_sync(introspect.reflect_names, None, names, set())
    source = DataSource(id=new_id(), name=new_id(), kind=db.dialect, readonly=True, origin="manual",
                        database=db.url.database, host=db.url.host, port=db.url.port, username=db.url.username,
                        password=encrypt(db.url.password), schema_cache=schema)
    s.add(source)
    await s.commit()
    return [learning.Source(source_id=source.id, table=name) for name in names]


async def test_probe_binds_wall_clock_and_instant_to_study_zone(task, db):
    # a_seen sorts first in the projection. It is a local clock, whereas
    # occurred is a UTC instant which can cross the business date boundary.
    local = "TIMESTAMP WITHOUT TIME ZONE" if db.dialect == "postgres" else "DATETIME"
    midnight = db.stamp("2025-12-31 16:00:00")
    previous = db.stamp("2025-12-31 15:59:59")
    await db.execute(
        "CREATE TABLE {returns} (k INTEGER, d DATE, a_seen " + local + ", occurred {clock})",
        f"""INSERT INTO {{returns}} VALUES
            (1,'2026-01-01','2026-01-03 12:00:00',{midnight}),
            (2,'2026-01-01','2026-01-03 12:00:01',{midnight}),
            (3,'2025-12-31','2026-01-03 11:00:00',{previous})""",
    )
    tables = await learning.tables(task.s, await register_tables(task.s, db, "returns"), task.p)
    state = dict(tables=tables, zone="Asia/Shanghai")
    tools = {t.name: t for t in learning_checks.make_tools(task.s, task.p, state, Turn())}
    for day in ("d", "occurred"):
        result = await tools["check_temporal_coverage"].ainvoke(dict(
            table="T1", day_col=day, key_cols=["k"], revision_mode="unique", known_at_col="a_seen",
            period=WINDOW.wire(), as_of="2026-01-03T04:00:00Z"))
        summary = result["summary"]
        assert summary["input_rows"] == summary["matched_rows"] == 1


def test_probe_requires_exact_clock_coverage_and_an_unwindowed_read():
    source = DataSource(id="src", kind="sqlite")
    schema = {"tables": {"events": {"columns": [dict(name=c, type="DATETIME") for c in ("a", "z")]}}}

    def check(clocks, windowed=False):
        link = ProbeBinding(source_id=source.id, table="events", date_column="a",
                            fields={"c0": "a", "c1": "z"}, clocks=clocks)
        link._calendar = Calendar(zone="UTC")
        return verify_schema(schema, source, link, windowed=windowed)

    both = dict(a="local_time", z="local_time")
    assert check(both)
    for clocks, windowed, code in [(dict(a="local_time"), False, "clock_required"),
                                   (dict(both, extra="instant"), False, "clock_required"),
                                   (dict(both, z="instant"), False, "unsafe_cast"),
                                   (both, True, "clock_required")]:
        with pytest.raises(Refusal) as refused:
            check(clocks, windowed)
        assert refused.value.code == code


@pytest.mark.parametrize(("fact_clock", "timed_day"), [("a_seen", False), ("m_seen", False), ("m_seen", True)])
async def test_as_of_self_join_binds_both_clocks_in_one_metered_read(task, db, fact_clock, timed_day):
    # Only a_seen sorts ahead of d and k. Both fact clocks carry the same
    # local time, and the dimension sees the move before the fact does.
    local = "TIMESTAMP WITHOUT TIME ZONE" if db.dialect == "postgres" else "DATETIME"
    day, suffix = (local, " 09:00:00") if timed_day else ("DATE", "")
    if db.dialect == "sqlite":
        dimension, early, late = local, "'2026-01-03 11:00:00'", "'2026-01-03 12:00:00'"
    else:
        dimension, early, late = db.clock, db.stamp("2026-01-03 03:00:00"), db.stamp("2026-01-03 04:00:00")
    await db.execute(
        f"""CREATE TABLE {{returns}} (d {day}, k INTEGER, rev INTEGER,
            a_seen {local}, m_seen {local}, z_seen {dimension})""",
        f"""INSERT INTO {{returns}} VALUES
            ('2026-01-01{suffix}',1,1,'2026-01-03 20:00:00','2026-01-03 20:00:00',{early}),
            ('2026-01-02{suffix}',1,2,'2026-01-04 08:00:00','2026-01-04 08:00:00',{late})""",
    )
    sources = await register_tables(task.s, db, "returns")
    body = learning.Begin(materials=MATERIAL, zone="Asia/Shanghai", sources=sources,
                          share_values=True, consent=task.body.consent)
    state = dict(tables=await learning.tables(task.s, sources, task.p), zone=body.zone, materials=body.materials)
    turn = learning_turn.Turn(task.s, task.p, state, None, body, "begin")
    await turn.reserve()
    try:
        tools = {t.name: t for t in learning_checks.make_tools(task.s, task.p, state, turn)}
        args = dict(table="T1", dimension_table="T1", allow_self_join=True, role="peer",
                    join_keys=[dict(fact_col="k", dim_col="k")], temporal_mode="as_of",
                    fact_key_cols=["k"], fact_revision_mode="latest", fact_revision_col="rev",
                    fact_known_at_col=fact_clock, known_at_col="z_seen")
        for controls in (dict(fact_day_col="d", as_of=BEFORE), dict(fact_day_col="d", as_of=AFTER),
                         dict(as_of=BEFORE)):
            result = await tools["check_relation_cardinality"].ainvoke(args | controls)
            summary = result["summary"]
            if controls.get("fact_day_col") and controls["as_of"] == BEFORE:
                assert summary["input_rows"] == summary["matched_rows"] == 1
            else:
                assert summary["diagnostic_mode"] == "raw_only" and summary["input_rows"] == 2
                assert not summary["contrasts"] and not summary["matched_rows"] and not summary["unmatched_rows"]
            query, = turn.usage["reads"][-1]["queries"]
            receipt, = state["probes"][-1]["receipts"]
            assert query["query_id"] == receipt["query_id"] and query["rows"] == receipt["row_count"] == 2
        used = turn.resources["used"]
        assert used["reads"] == used["queries"] == used["receipts"] == 3
    finally:
        await turn.abort(RuntimeError())


async def learn_and_publish(task, db, wire, author, reader):
    s = task.s
    choices = await catalog(s, db)
    raw = achievement()
    candidate = Proposal.model_validate(raw)
    relation = candidate.relations[0].probe(candidate.fact, period=WINDOW, as_of=AFTER)
    temporal = TemporalProbeSpec(table="T1", key_cols=["k"], day_col="d", revision_col="rev",
                                 revision_mode="latest", known_at_col="known", cancelled_col="cancelled",
                                 period=WINDOW, as_of=AFTER)
    # Only the model HTTP completions are synthetic. Both probes, the primary
    # extraction and its blind review go through the production learning turn.
    wire.responses.extend(reply(json.dumps(body, ensure_ascii=False)) for body in (
        dict(tool="check_relation_cardinality", args=relation.wire()),
        dict(tool="check_temporal_coverage", args=temporal.wire()), raw, raw))
    study = await learning.begin(s, author, learning.Begin(
        materials=MATERIAL, zone="UTC", sources=choices, request_id=new_id(), share_values=True,
        consent=task.body.consent))
    uid = study["id"]
    state = (await learning.study(s, author, uid)).state
    assert len(wire.requests) == 4
    role, history = state["probes"]
    assert all(p["status"] == "observed" and p["receipts"] for p in (role, history))
    assert role["summary"]["matched_rows"] == 2
    assert role["summary"]["contrasts"][0]["affected_row_count"] == 1
    assert (history["summary"]["input_rows"], history["summary"]["matched_rows"]) == (3, 2)
    assert state["independent_extraction"]["semantic_projection"] == [semantic_projection(candidate).combined_digest] * 2

    packet = await learn_registration.build_review_packet(s, author, uid, learn_registration.PacketRequest(
        revision=study["revision"], variant_index=0, period=WINDOW, as_of=AFTER,
        fact_controls=dict(sales=dict(table="T2", day="d", count="n"), plan=dict(table="T5", day="d", count="n"))))
    projection = semantic_projection(candidate, fact_controls=packet.fact_controls)
    assert packet.semantic_projection == projection and set(packet.fact_controls) == {"sales", "plan"}
    command = packet_command(packet).model_copy(update={"fact_controls": packet.fact_controls})
    signed = await learn_registration.register_v2(s, author, command)
    reg = await s.scalar(select(TallyRegistration).where(TallyRegistration.study_id == uid))
    assert reg.status == "pending_trial" and not signed["progress"]["can_submit"]
    trial = await trials.trial(s, author, uid, trials.Trial(
        revision=signed["revision"], request_id=new_id(), as_of=AFTER))
    await s.refresh(reg)
    assert reg.status == "active" and reg.sealed_trial_id == trial["resources"]["action"]
    assert trial["progress"]["can_submit"], trial["progress"]["verification"]
    assert reg.fact_controls == command.wire()["fact_controls"]
    observation, = trial["trial"]["feedback"]["results"]
    assert observation["value"] == "3/25"
    assert set(observation["proof"]["assurance"]["fact_proofs"]) == {"sales", "plan"}
    draft = await trials.decide(s, author, uid, trials.Decision(
        revision=trial["revision"], request_id=new_id(), basis=MATERIAL, index=0, independent=False,
        readers=[reader.username]))
    for step in ("model", "binding"):
        await governance.review(s, author, draft.id, step=step, reason="签署已核对规则和归属", fingerprint=draft.fingerprint)
    release = await governance.publish(s, author, draft.id)
    evidence = release.d.provenance["evidence"]["registration"]
    assert evidence["id"] == reg.id and evidence["sealed_trial_id"] == reg.sealed_trial_id
    assert evidence["semantic_projection"] == release.d.provenance["semantic_projection"] == projection.wire()
    return release


async def test_learn_sign_align_drill_down_and_replay(task, wire, db, monkeypatch):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    s = task.s
    s.add_all([User(username="author", role="admin", kind="person"),
               User(username="viewer", role="user", kind="person")])
    await s.commit()
    author = await access.resolve_person(s, name="author")
    reader = await access.resolve_person(s, name="viewer")
    release = await learn_and_publish(task, db, wire, author, reader)
    graph = release.d
    q = ExecutionRequestV2(release_id=release.row.id, period=WINDOW, reference_period=REFERENCE, as_of=AFTER,
                           query_budget=64, groups=GROUPS,
                           display=DisplaySpec(filters=[dict(dimension="order_dept", members=["old"])]))
    plan = await service.plan_v2(s, reader, q)
    result = await service.execute_v2(s, reader, q, key=new_id(), plan_id=plan["plan_id"])
    assert result["parent_operands"] == {"left": "12", "right": "100"}
    analysis = result["analysis"]
    assert analysis["status"] == "complete" and analysis["edition"] == "tae.graph/2.2.0"
    ratio, formula = analysis["views"]["C06"], analysis["views"]["C07"]
    assert result["displayed_rows"] == ratio["rows"]
    assert result["hidden_net"] == formula["hidden_net"] == "-15"
    for view in (ratio, formula["drilldown"]):
        row, = view["rows"]
        assert row["members"] == ["old", "corrected"] and row["net"] == "7"
        assert view["hidden_count"] == 1 and view["hidden_net"] == "-15"
        assert view["check"] == "verified" and view["delta"] == view["total"] == "-8"
        assert number(view["visible_net"]) + number(view["hidden_net"]) == number(analysis["comparison"]["value"])
    record = await s.get(TallyRecord, result["id"])
    target = record.body["results"]["target"]
    material = target["replay_material"]
    assert target["parent_total"] == "3/25" and record.body["results"]["reference"]["parent_total"] == "1/5"
    assert {tuple(row["members"]) for row in target["full_partitions"]} == {
        ("old", "corrected"), ("corrected", "corrected")}
    assert set(material["source_dialects"].values()) == {db.dialect}
    assert material["parent_support"] == {"sales": 2, "plan": 2}
    for fid in ("sales", "plan"):
        proofs = material["join_proofs"][fid]
        assert {p["role"]: p["temporal_anchor"] for p in proofs} == {
            "order_dept": "fact_day", "current_dept": "period_end"}
        assert all(p["joined_rows"] == p["input_fact_rows"] == 2 and not p["unmatched_rows"]
                   and p["to_table"] == db.tables["departments"] for p in proofs)
    logical = build_logical_plan(graph, q, release_fingerprint=release.row.fingerprint)
    align = logical.nodes["align"]
    assert isinstance(align, AlignNode) and len(align.input_ids) == 2 and align.align_terms == GROUPS
    schedule = DefaultRuleCompiler().compile_schedule(graph, WINDOW, fact_id="sales", target_scope="left")
    assert [part.active_layer_ids for part in schedule.slices] == [[], ["priority_only"]]
    assert material["rule_schedules"]["sales"]["left"] == schedule.wire()
    assert material["rule_schedule_digests"]["sales"]["left"] == digest(schedule.wire())
    with patch.object(tally_readonly, "batch", side_effect=AssertionError("replay opened a business source")), \
            patch.object(assurance, "verify_replay_proofs", wraps=assurance.verify_replay_proofs) as verify:
        check = await service.verify_v2(s, reader, result["id"])
        assert check["verified"] and check["edition"] == "tae.graph/2.2.0"
        assert sorted(call.kwargs["side"] for call in verify.call_args_list) == ["reference", "target"]
    public = json.dumps([plan, result, check])
    assert not any(name in public for name in (*db.tables.values(), *material["source_pins"],
                                              *material["source_pins"].values()))
    assert all(json.dumps(name) not in public for name in (
        "to_table", "to_source_id", "source_pin", "to_source_pin", "to_snapshot_id", "full_partitions",
        "staff", "emp", "dept", "since_d", "until_d", "known", "rev", "cancelled"))


async def post(client, path, **body):
    response = await client.post(path, json=body)
    assert response.status_code == 200, response.text
    return response.json()


class RestatementRoutes(PhaseTwoFixture):
    async def original(self, release, *, at=BEFORE):
        query = ExecutionRequestV2(release_id=release.row.id, period=WINDOW, as_of=at,
                                   groups=["ordered", "current"])
        return await post(self.client, "v2/execute", request=query.wire(), key=new_id())

    async def restate(self, original, current, *, before=BEFORE, mode="symmetric", via_record=False):
        body = dict(as_of_after=AFTER, mode=mode, key=new_id())
        if via_record:
            return await post(self.client, f"records/{original['id']}/restate", release_id=current.row.id, **body)
        return await post(self.client, "v2/restate", original_release_id=original["release_id"],
                          current_release_id=current.row.id, period=WINDOW.wire(), as_of_before=before,
                          groups=["ordered", "current"], **body)

    async def test_verified_data_rule_and_combined_through_both_routes(self):
        await self.setup_sources(immutable=True)
        _, self.client = await self.api_client(self.actor)
        first = await self.publish(proposal())
        early = await self.original(first)
        late = await self.original(first, at=AFTER)
        assert early["parent_total"] == "50" and late["parent_total"] == "70"

        async def check(original, current, data, rule, total, *, before=BEFORE, mode="symmetric"):
            for anchored in (False, True):
                result = await self.restate(original, current, before=before, mode=mode, via_record=anchored)
                assert result["status"] == "verified" and result["method"] == f"bitemporal.{mode}/1"
                assert result["original_reported"] == original["parent_total"]
                assert result["current_restated"] == ("70" if current == first else "25")
                assert (result["data_revision_delta"], result["qualification_and_rule_delta"],
                        result["total_delta"]) == (data, rule, total)
                assert "private_" not in json.dumps(result)

        await check(early, first, "20", "0", "20")
        revised = await self.publish(proposal(rule=True), first)
        await check(late, revised, "0", "-45", "-45", before=AFTER)
        # Crossed totals: old rule 50 -> 70, new rule 10 -> 25.
        await check(early, revised, "35/2", "-85/2", "-25")
        await check(early, revised, "20", "-45", "-25", mode="ordered_data_first")

        rows = list(await self.s.scalars(select(TallyRecord).where(TallyRecord.kind == "version")))
        assert len(rows) == 8 and sum(bool(row.parents) for row in rows) == 4
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("replay dispatched a live read")):
            for row in rows:
                if row.parents:
                    parent = late if row.body["request"]["as_of_before"] == AFTER else early
                    assert row.parents == [parent["id"]]
                    assert row.body["origin"] == {"id": parent["id"], "fingerprint": parent["fingerprint"]}
                verified = await post(self.client, f"v2/records/{row.id}/verify")
                assert verified["verified"] and verified["scope"] == "bitemporal"
                assert ("original_record" in verified["checks"]) == bool(row.parents)

    async def insufficient(self, original, current, code, *, via_record):
        result = await self.restate(original, current, via_record=via_record)
        assert result["status"] == "insufficient_evidence"
        assert any(code in reason for reason in result["uncertain_items"])
        assert all(result[k] is None for k in (
            "original_reported", "current_restated", "data_revision_delta", "qualification_and_rule_delta", "total_delta"))
        assert "private_" not in json.dumps(result)
        assert not await self.s.scalar(select(TallyRecord.id).where(TallyRecord.kind == "version"))

    async def test_mutable_connection_and_drifted_baseline(self):
        await self.setup_sources()
        _, self.client = await self.api_client(self.actor)
        release = await self.publish(proposal())
        original = await self.original(release)
        for anchored in (False, True):
            await self.insufficient(original, release, "unrepeatable_live_source", via_record=anchored)
        source = await self.s.get(DataSource, self.choices[0].source_id)
        with closing(sqlite3.connect(source.database)) as db, db:
            db.execute("UPDATE private_sales SET private_amount = 19 WHERE private_amount = 10")
        assert (await self.original(release))["parent_total"] == "59" != original["parent_total"]
        await self.insufficient(original, release, "reported_baseline_drift", via_record=True)

    async def test_crossed_cell_cannot_borrow_missing_dimension_history(self):
        await self.setup_sources(immutable=True, late_dimension=True)
        _, self.client = await self.api_client(self.actor)
        permissive = proposal()
        for edge in permissive["relations"]:
            edge["unmatched_policy"] = "allow_null"
        first = await self.publish(permissive)
        original = await self.original(first)
        revised = await self.publish(proposal(), first)
        # The old cutoff can be reconstructed under the old policy only.
        for anchored in (False, True):
            await self.insufficient(original, revised, "missing_history", via_record=anchored)


async def test_three_fact_align_with_temporal_rule_on_orders_only(db):
    await tse.add_facts(db)
    rule = dict(layer_id="transferred", provenance_ref="section2", target_scope="orders", effective=WINDOW.wire(),
                predicate=dict(op="all", children=[tse.leaf("order_dept", "eq", "old"),
                                                   tse.leaf("current_dept", "eq", "corrected")]))
    graph = tse.graph(db, mode="latest", roles=tse.ROLES[:2], n_facts=3, rules=[rule])
    query = tse.request(as_of=AFTER, query_budget=64, display={"filters": [{"dimension": "region", "members": ["A"]}]})
    executor = await db.executor()
    plan = executor.preview(graph, query)
    align = plan.logical.nodes["align"]
    assert isinstance(align, AlignNode) and len(set(align.input_ids)) == 3
    result = await tse.parity(executor, graph, query, engine="hybrid_streaming")
    # The rule admits the transfer on day one, excludes day two and expires
    # before day three. Orders, refunds and capacity retain independent totals.
    assert result.parent_operands == {"orders": "40", "returns": "13", "capacity": "110"}
    assert result.parent_total == "137"
    assert result.displayed_rows[0]["value"] == "140" and result.hidden_net["value"] == "-3"
    assert {fid for fid, fp in result.assurance.fact_proofs.items()
            if fp.rule_schedule_digests or fp.join_proofs} == {"orders"}


class HistoricalAnalysis(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = phase1.UnifiedPipeline.asyncSetUp
    request = phase1.UnifiedPipeline.request
    transport = phase1.UnifiedPipeline.transport
    source = phase1.UnifiedPipeline.source
    publish = phase1.UnifiedPipeline.publish

    async def test_pre_proof_grouped_receipt_replays_alongside_22(self):
        release = await phase1.UnifiedPipeline.flagship(self, "L2")
        q = ExecutionRequestV2(release_id=release.row.id, period=phase1.TARGET, reference_period=phase1.BASE,
                               groups=[phase1.REGION], display=DisplaySpec(limit=1))

        # Emit the Phase 1 writer's shape (81dd2e89) before the host seals the
        # action and commits its independent read evidence. No replay is patched.
        reserve, execute = actions.reserve, executor_v2.execute_request

        async def reserve_20(*args, **kwargs):
            kwargs["budget"].pop("fact_proofs")
            return await reserve(*args, **kwargs)

        async def execute_20(*args, **kwargs):
            data = (await execute(*args, **kwargs)).wire()
            data["assurance"].pop("fact_proofs")
            for key in ("source_dialects", "proof_inputs", "statement_digests", "fact_proofs", "join_proofs",
                        "rule_schedules", "rule_schedule_digests", "proof_digest"):
                data["replay_material"].pop(key)
            return ExecutionResultV2.model_validate(data)

        with patch.object(actions, "reserve", reserve_20), patch.object(executor_v2, "execute_request", execute_20), \
                patch.object(service, "_analyze_v2", partial(service._analyze_v2, edition="tae.graph/2.0.0")):
            old = await service.execute_v2(self.s, self.actor, q, key=new_id())
        current = await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert "drilldown" not in old["analysis"]["views"]["C07"]
        assert current["analysis"]["views"]["C07"]["drilldown"]["hidden_net"] == old["hidden_net"] == "10"
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("offline replay opened a source")):
            for result, edition in [(old, "tae.graph/2.0.0"), (current, "tae.graph/2.2.0")]:
                checked = await service.verify_v2(self.s, self.actor, result["id"])
                assert checked["verified"] and checked["edition"] == result["analysis"]["edition"] == edition
                record = await self.s.get(TallyRecord, result["id"], populate_existing=True)
                assert record.body["method_manifest"]["edition"] == edition
                assert record.fingerprint == result["fingerprint"] == digest(record.body)
