"""Phase 2 through the production host, real managed SQLite reads and offline proofs."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

from sqlalchemy import select, update

from app.core.config import settings
from app.data import table_versions, tally_readonly
from app.db.base import new_id
from app.db.models import DataSource, User
from app.db.models_tally import TallyRecord, TallyRegistration, TallyStudy
from app.tally.contracts import Period, Refusal
from app.tally.host import access, governance, learn_registration, learn_signing, learning, revision, service, trials, versions
from app.tally.tse import assurance, executor_v2
from app.tally.tsm.knowledge import semantic_projection
from app.tally.v2_contracts import ExecutionRequestV2
from tests import test_tally_m1_registration as fixtures, test_tally_v2_e2e_unified as unified

BEFORE = "2026-01-03T12:00:00Z"
AFTER = "2026-01-05T12:00:00Z"
WINDOW = Period(start="2026-01-01", end="2026-01-03")
MATERIAL = "按发生时及期末部门归属，计入已核准的金额。"
BATCH = dict(table="T2", day="ctl_d", count="ctl_n")
PLAN = dict(table="T5", day="ctl_d", count="ctl_n")


def layer(value=1):
    return dict(layer_id="approved", target_scope="left", effect="require", provenance_ref="section1",
                predicate=dict(op="leaf", leaf=dict(term_id="private_status", op="eq", values=[value])))


def proposal(*, roles=True, rule=False, multi=False):
    edge = dict(dimension_table="T3", join_keys=[dict(fact_col="private_staff", dim_col="private_emp")],
                temporal_mode="scd2_interval", valid_from_col="private_since", valid_to_col="private_until",
                known_at_col="private_seen", revision_col="private_drev", cancelled_col="private_dvoid",
                exposed_field="private_dept", unmatched_policy="reject")
    return dict(name="核算指标", unit="%" if multi else "元", axes={"private_region": "地区"},
                fact=dict(table="T1", day="private_day", keys=["private_key"], fact_id="sales",
                          revision_mode="latest", revision_col="private_rev", known_at_col="private_known",
                          cancelled_col="private_void", moved_day_policy="reject_moved_day"),
                extra_facts=[dict(table="T4", fact_id="plan", day="private_day", keys=["private_key"],
                                  known_at_col="private_known")] if multi else [],
                relations=[dict(edge, role="ordered"), dict(edge, role="current", temporal_anchor="period_end")]
                if roles else [], rule_layers=[layer()] if rule else [],
                variants=[dict(meaning="已核准的金额", quote=MATERIAL, left=dict(op="sum", field="private_amount"),
                               right=dict(op="sum", field="private_goal", fact_id="plan") if multi else None)])


class PhaseTwoFixture(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.Offline.asyncSetUp
    api_client = unified.UnifiedPipeline.api_client

    async def database(self, script, names):
        path = (settings.uploads_dir if self.immutable else settings.data_dir) / (new_id() + ".sqlite")
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(script)
            schema = {name: {"columns": [dict(name=r[1], type=r[2]) for r in db.execute(
                f"PRAGMA table_info({name})")]} for name in names}
        source = DataSource(id=new_id(), name=new_id(), kind="sqlite", readonly=True,
                            origin="upload" if self.immutable else "manual")
        if self.immutable:
            async def catalog(view, info):
                return {"tables": schema}

            raw = path.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            await table_versions.publish_build(
                self.s, source, tmp_db=path, build_id=table_versions.build_id(source.id, sha, {}),
                build_options={}, engine_ver=table_versions.ENGINE_VER, report={}, raw=raw, raw_sha=sha,
                file_name=path.name, file_size=len(raw), schema_cache_for=catalog, import_fields={})
            await self.s.refresh(source)
        else:
            source.database, source.schema_cache = str(path), {"tables": schema}
            self.s.add(source)
            await self.s.commit()
        return [learning.Source(source_id=source.id, table=name) for name in names]

    async def setup_sources(self, *, immutable=False, late_dimension=False):
        self.immutable = immutable
        self.choices = await self.database("""
            CREATE TABLE private_sales(private_day DATE, private_key INTEGER, private_staff INTEGER,
                private_region TEXT, private_amount INTEGER, private_status INTEGER,
                private_rev INTEGER, private_known TEXT, private_void INTEGER);
            INSERT INTO private_sales VALUES
                ('2026-01-01',1,42,'East',10,1,1,'2026-01-03 01:00:00Z',0),
                ('2026-01-01',1,42,'East',25,1,2,'2026-01-04 01:00:00Z',0),
                ('2026-01-02',2,42,'East',40,0,1,'2026-01-03 01:00:00Z',0),
                ('2026-01-02',2,42,'East',45,0,2,'2026-01-04 01:00:00Z',0);
        """, ["private_sales"])
        self.choices += await self.database("""
            CREATE TABLE private_counts(ctl_d DATE,ctl_n INTEGER);
            INSERT INTO private_counts VALUES ('2026-01-01',1),('2026-01-02',1);
        """, ["private_counts"])
        self.choices += await self.database("""
            CREATE TABLE private_org(private_emp INTEGER,private_dept TEXT,private_since DATE,private_until DATE,
                private_seen TEXT,private_drev INTEGER,private_dvoid INTEGER);
            INSERT INTO private_org VALUES
                (42,'West','2025-10-01','2026-01-02','2026-01-03 01:00:00Z',1,0),
                (42,'East','2026-01-02',NULL,'2026-01-03 01:00:00Z',1,0);
        """.replace("2026-01-03", "2026-01-04" if late_dimension else "2026-01-03"), ["private_org"])
        self.choices += await self.database("""
            CREATE TABLE private_plan(private_day DATE, private_key INTEGER, private_region TEXT, private_goal INTEGER,
                private_known TEXT);
            INSERT INTO private_plan VALUES
                ('2026-01-01',1,'East',50,'2026-01-03 01:00:00Z'),
                ('2026-01-02',2,'East',100,'2026-01-03 01:00:00Z');
        """, ["private_plan"])
        self.choices += await self.database("""
            CREATE TABLE private_targets(ctl_d DATE,ctl_n INTEGER);
            INSERT INTO private_targets VALUES ('2026-01-01',1),('2026-01-02',1);
        """, ["private_targets"])

    async def study(self, prop, previous=None):
        request = learning.ManualStudy(sources=self.choices, materials=MATERIAL, proposal=prop, zone="UTC")
        if not previous:
            return await learning.begin_manual(self.s, self.actor, request)
        state = dict(object=previous.row.object_id, previous=previous.row.id, base={}, zone="UTC",
                     tables=await learning.tables(self.s, self.choices, self.actor), authorship="manual",
                     materials=MATERIAL, **learning._validate_rules(request.proposal,
                         await learning.tables(self.s, self.choices, self.actor), MATERIAL, []))
        return await learning.save(self.s, self.actor, None, state)

    async def packet(self, study, multi=False):
        return await learn_registration.build_review_packet(self.s, self.actor, study["id"],
            learn_registration.PacketRequest(revision=study["revision"], variant_index=0, period=WINDOW,
                                             as_of=AFTER, batch=BATCH, fact_controls={"plan": PLAN} if multi else {}))

    async def publish(self, prop, previous=None, *, readers=()):
        study = await self.study(prop, previous)
        packet = await self.packet(study, multi=bool(prop["extra_facts"]))
        cmd = fixtures.packet_command(packet).model_copy(update={"fact_controls": packet.fact_controls})
        signed = await learn_registration.register_v2(self.s, self.actor, cmd)
        uid = study["id"]
        trial = await trials.trial(self.s, self.actor, uid, trials.Trial(
            revision=signed["revision"], request_id=new_id(), as_of=AFTER))
        assert trial["progress"]["can_submit"], trial["progress"]["verification"]
        row = await self.s.scalar(select(TallyRegistration).where(TallyRegistration.study_id == uid))
        assert row.status == "active" and row.fact_controls == cmd.wire()["fact_controls"]
        draft = await trials.decide(self.s, self.actor, uid, trials.Decision(
            revision=trial["revision"], request_id=new_id(), basis="核对独立依据", index=0, independent=False, readers=list(readers)))
        for step in ("model", "binding"):
            await governance.review(self.s, self.actor, draft.id, step=step, reason="核准", fingerprint=draft.fingerprint)
        return await governance.publish(self.s, self.actor, draft.id)


class PhaseTwo(PhaseTwoFixture):
    async def test_roles_and_pure_data(self):
        await self.setup_sources(immutable=True)
        rel = await self.publish(proposal())
        q = ExecutionRequestV2(release_id=rel.row.id, period=WINDOW, as_of=AFTER, groups=["ordered", "current"])
        plan = await service.plan_v2(self.s, self.actor, q)
        assert set(plan["source_pins"]) == {self.choices[i].source_id for i in (0, 1, 2)}
        result = await service.execute_v2(self.s, self.actor, q, key=new_id(), plan_id=plan["plan_id"])
        assert result["parent_total"] == "70" and "private_" not in json.dumps(result)
        assert len(result["assurance"]["fact_proofs"]["sales"]["join_proofs"]) == 2
        _, client = await self.api_client(self.actor)
        request = dict(original_release_id=rel.row.id, current_release_id=rel.row.id,
                       period=WINDOW.wire(), as_of_before=BEFORE, as_of_after=AFTER, mode="symmetric", key=new_id())
        response = await client.post("v2/restate", json=request)
        assert response.status_code == 200, response.text
        data = response.json()
        assert (data["original_reported"], data["current_restated"], data["total_delta"]) == ("50", "70", "20")
        assert (data["data_revision_delta"], data["qualification_and_rule_delta"]) == ("20", "0")
        row = await self.s.scalar(select(TallyRecord).where(TallyRecord.kind == "version"))
        assert len(row.body["results"]) == 2
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("offline replay opened database")):
            assert (await service.verify_v2(self.s, self.actor, result["id"]))["verified"]
            assert (await service.verify_v2(self.s, self.actor, row.id))["verified"]
            assert (await client.post("v2/restate", json=request)).json() == data

    async def test_multifact_controls_and_grouped_drilldown(self):
        await self.setup_sources()
        prop = proposal(multi=True)
        study = await self.study(prop)
        with self.assertRaises(Refusal):
            await self.packet(study)
        packet = await self.packet(study, True)
        assert packet.semantic_projection == semantic_projection(prop, fact_controls=packet.fact_controls)
        assert set(packet.fact_controls) == {"sales", "plan"}
        cmd = fixtures.packet_command(packet)
        for bindings in ({}, {"sales": packet.fact_controls["plan"], "plan": packet.fact_controls["sales"]}):
            with self.assertRaises(Refusal):
                await learn_registration.register_v2(self.s, self.actor, cmd.model_copy(update={"fact_controls": bindings}))
        rel = await self.publish(prop)
        q = ExecutionRequestV2(release_id=rel.row.id, period=unified.TARGET, reference_period=unified.BASE,
                               groups=[access.logical_id("private_region")], as_of=AFTER, query_budget=32)
        result = await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert result["analysis"]["edition"] == "tae.graph/2.2.0"
        assert "drilldown" in result["analysis"]["views"]["C07"]
        assert set(result["assurance"]["fact_proofs"]) == {"sales", "plan"}
        with patch.object(assurance, "verify_replay_proofs", wraps=assurance.verify_replay_proofs) as verify:
            assert (await service.verify_v2(self.s, self.actor, result["id"]))["verified"]
        assert sorted(call.kwargs["side"] for call in verify.call_args_list) == ["reference", "target"]
        uid = rel.d.provenance["evidence"]["registration"]["id"]
        await self.s.execute(update(TallyRegistration).where(TallyRegistration.id == uid).values(fact_controls={}))
        await self.s.commit()
        with self.assertRaises(Refusal) as changed:
            await service.plan_v2(self.s, self.actor, q)
        assert changed.exception.code == "registration_changed"

    async def test_combined_and_rule_only_across_different_source_sets(self):
        await self.setup_sources(immutable=True)
        before = await self.publish(proposal(roles=False))
        after = await self.publish(proposal(rule=True), before)
        for mode, split in [("ordered_data_first", ("20", "-45")), ("ordered_rule_first", ("15", "-40")),
                            ("symmetric", ("35/2", "-85/2"))]:
            q = versions.BiTemporalRequest(original_release_id=before.row.id, current_release_id=after.row.id,
                period=WINDOW, as_of_before=BEFORE, as_of_after=AFTER, mode=mode)
            result = await versions.restate_bitemporal(self.s, self.actor, q)
            assert result.status == "verified" and result.total_delta == "-25"
            assert (result.data_revision_delta, result.qualification_and_rule_delta) == split
        same = q.model_copy(update={"as_of_before": q.as_of_after})
        result = await versions.restate_bitemporal(self.s, self.actor, same)
        assert (result.data_revision_delta, result.qualification_and_rule_delta) == ("0", "-45")

    async def test_mdd_conflict_and_lifecycle_projection(self):
        await self.setup_sources()
        prop = proposal(rule=True)
        prop["rule_layers"].append(dict(layer(0), layer_id="alternative"))
        study = await self.study(prop)
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("conflict read data")):
            packet = await self.packet(study)
        assert packet.rule_conflicts and packet.recommended_roster is None and packet.achieved_assurance == "L1"
        original = study["proposal"]
        for change in ("anchor", "lifecycle", "layer"):
            changed = deepcopy(original)
            if change == "anchor":
                changed["relations"][0]["temporal_anchor"] = "period_end"
            elif change == "lifecycle":
                changed["fact"]["moved_day_policy"] = "day_scoped"
            else:
                changed["rule_layers"][1]["effect"] = "exclude"
            assert learn_registration.execution(original, 0) != learn_registration.execution(changed, 0)
            assert trials._key(study, WINDOW.wire(), "test") != trials._key(
                dict(study, proposal=changed), WINDOW.wire(), "test")

    async def test_reader_masking_and_insufficient_history(self):
        await self.setup_sources(immutable=True)
        user = User(username="temporal-reader", role="user", kind="person")
        self.s.add(user)
        await self.s.commit()
        actor = await access.resolve_person(self.s, uid=user.id)
        rel = await self.publish(proposal(), readers=[user.username])
        _, client = await self.api_client(actor)
        q = dict(release_id=rel.row.id, period=WINDOW.wire(), as_of=AFTER, groups=["ordered"])
        plan = (await client.post("v2/plan", json=q)).raise_for_status().json()
        result = (await client.post("v2/execute", json=dict(request=q, key=new_id(),
                                                           plan_id=plan["plan_id"]))).raise_for_status().json()
        catalog = (await client.get("catalog")).raise_for_status().json()
        assert result["release"]["supports_as_of"] and result["analysis"]["edition"] == "tae.graph/2.0.0"
        assert result["assurance"]["fact_proofs"]["sales"]["join_proofs"][0]["role"] in ("ordered", "current")
        early = "2026-01-01T00:00:00Z"
        with self.assertRaises(Refusal) as bad:
            await client.post("v2/execute", json=dict(request=dict(q, as_of=early), key=new_id()))
        assert bad.exception.status == 422
        req = dict(original_release_id=rel.row.id, current_release_id=rel.row.id,
                   period=WINDOW.wire(), as_of_before=early, as_of_after=AFTER)
        gap = (await client.post("v2/restate", json=req)).raise_for_status().json()
        assert gap["status"] == "insufficient_evidence" and gap["uncertain_items"]
        assert all(gap[k] is None for k in ("total_delta", "data_revision_delta", "qualification_and_rule_delta"))
        assert (await client.post("v2/restate", json=dict(req, as_of_after=BEFORE, as_of_before=AFTER))).status_code == 422
        assert (await client.post("v2/restate", json=dict(req, as_of_before=BEFORE[:-1]))).status_code == 422
        public = json.dumps([plan, result, catalog, bad.exception.wire(), gap])
        assert "private_" not in public and all(c.source_id not in public for c in self.choices)
        for edge in rel.d.binding.relations.values():
            for col in (edge.to_table, edge.to_source_id, edge.valid_from_col, edge.valid_to_col, edge.known_at_col,
                        edge.revision_col, edge.cancelled_col, *edge.exposed_terms.values(), *edge.physical_types):
                with self.assertRaises(Refusal):
                    access.check_public_graph(rel.d, labels=[col])

    async def test_l3_per_fact_review_via_api_and_signed_knowledge_time(self):
        await self.setup_sources()
        roster = DataSource(id=new_id(), name=new_id(), kind="sqlite", readonly=True, origin="upload")
        await table_versions.publish_upload(self.s, roster, b"rd,rk\n2026-01-01,1\n2026-01-02,2\n", "roster.csv")
        await self.s.refresh(roster)
        self.choices.append(learning.Source(source_id=roster.id, table=next(iter(roster.schema_cache["tables"]))))
        study = await self.study(proposal(multi=True))
        _, client = await self.api_client(self.actor)
        path = "learning/" + study["id"]
        request = dict(revision=study["revision"], variant_index=0, period=WINDOW.wire(), as_of=AFTER,
                       fact_controls=dict(sales=dict(table="T6", day="rd", keys=["rk"]), plan=PLAN))
        response = await client.post(path + "/review-packet", json=request)
        assert response.status_code == 200, response.text
        packet = learn_registration.ReviewPacketV2.model_validate(response.json())
        assert packet.achieved_assurance == "L2" and packet.fact_controls["sales"].mode == "L3_roster_snapshot"
        assert packet.semantic_projection and packet.as_of and not packet.fact_controls["sales"].independent_attested
        command = fixtures.packet_command(packet).wire()
        command["fact_controls"] = packet.wire()["fact_controls"]
        assert (await client.post(path + "/register-v2", json=command)).status_code == 422
        command["fact_controls"]["sales"]["independent_attested"] = True
        signed = (await client.post(path + "/register-v2", json=command)).raise_for_status().json()
        assert signed["progress"]["registration"]["fact_controls"] == command["fact_controls"]
        body = dict(revision=signed["revision"], period=WINDOW.wire(), as_of=BEFORE, request_id=new_id())
        with self.assertRaises(Refusal) as stale:
            await client.post(path + "/trial", json=body)
        assert stale.exception.code == "as_of_changed"
        body.update(as_of="2026-01-05T20:00:00+08:00", request_id=new_id())
        response = await client.post(path + "/trial", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["progress"]["can_submit"]

    async def test_temporal_exploration_then_refresh_keeps_full_definition(self):
        await self.setup_sources(immutable=True)
        prop = proposal()
        study = await self.study(prop)
        reg = study["progress"]["registration"]
        option, = reg["options"]
        observed = await trials.trial(self.s, self.actor, study["id"], trials.Trial(
            revision=study["revision"], request_id=new_id(), period=WINDOW, as_of=BEFORE,
            observation=dict(version=reg["version"], option_id=option["id"], item_ids=[i["id"] for i in option["items"]])))
        result, = observed["trial"]["feedback"]["results"]
        assert result["value"] == "50" and result["proof"]["assurance"]["achieved_level"] == "L1"
        assert not observed["progress"]["can_submit"]
        rel = await self.publish(prop)
        fork = await revision.fork(self.s, self.actor, rel.row.id, revision.Revise(refresh=True))
        assert semantic_projection(fork["proposal"]) == semantic_projection(prop)
        packet = await self.packet(fork)
        assert packet.semantic_projection and packet.as_of
        original = await service.execute_v2(self.s, self.actor, ExecutionRequestV2(
            release_id=rel.row.id, period=WINDOW, as_of=BEFORE), key=new_id())
        result = await revision.restate(self.s, self.actor, original["id"], revision.Restatement(
            release_id=rel.row.id, as_of_after=AFTER, mode="ordered_rule_first"))
        assert result["data_revision_delta"] == "20" and result["qualification_and_rule_delta"] == "0"
        child = await self.s.scalar(select(TallyRecord).where(TallyRecord.kind == "version"))
        assert child.parents == [original["id"]]
        assert child.body["origin"] == {"id": original["id"], "fingerprint": original["fingerprint"]}
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("replay reopened business DB")):
            assert (await service.verify_v2(self.s, self.actor, child.id))["scope"] == "bitemporal"
        # The child cannot silently keep verifying when its parent seal is no longer authentic.
        await self.s.execute(update(TallyRecord).where(TallyRecord.id == original["id"]).values(fingerprint="0" * 64))
        await self.s.commit()
        with self.assertRaises(Refusal) as invalid:
            await service.verify_v2(self.s, self.actor, child.id)
        assert invalid.exception.code == "record_mismatch"

    async def test_review_measures_temporal_role_and_changed_partitions(self):
        await self.setup_sources()
        prop = proposal()
        prop["variants"].append(dict(prop["variants"][0], meaning="仅计入已核准金额", rule_layers=[layer()]))
        prop["question"] = "是否限于已核准金额？"
        study = await self.study(prop)
        packet = await self.packet(study)
        primary, *others = packet.contrasts
        assert set(primary.variant_values.values()) == {"70元", "25元"}
        assert primary.affected_row_count == 1
        assert any("发生日" in item.summary for item in others)
        assert any("期末" in item.summary for item in others)

    async def test_record_restatement_refuses_backdated_baseline(self):
        await self.setup_sources()
        rel = await self.publish(proposal())
        original = await service.execute_v2(self.s, self.actor, ExecutionRequestV2(
            release_id=rel.row.id, period=WINDOW, as_of=BEFORE, groups=["ordered"]), key=new_id())
        assert original["parent_total"] == "50"
        source = await self.s.get(DataSource, self.choices[0].source_id)
        with closing(sqlite3.connect(source.database)) as db, db:
            db.execute("UPDATE private_sales SET private_amount = 19 WHERE private_amount = 10")
        fresh = await service.execute_v2(self.s, self.actor, ExecutionRequestV2(
            release_id=rel.row.id, period=WINDOW, as_of=BEFORE, groups=["ordered"]), key=new_id())
        assert fresh["parent_total"] == "59"
        _, client = await self.api_client(self.actor)
        for at in (AFTER, BEFORE):
            request = dict(release_id=rel.row.id, as_of_after=at, mode="symmetric", key=new_id())
            response = await client.post(f"records/{original['id']}/restate", json=request)
            data = response.raise_for_status().json()
            assert data["status"] == "insufficient_evidence" and any("原报" in x for x in data["uncertain_items"])
            assert data["original_reported"] != "59"
            assert all(data[k] is None for k in ("total_delta", "data_revision_delta", "qualification_and_rule_delta"))
        assert not await self.s.scalar(select(TallyRecord).where(TallyRecord.kind == "version"))

    async def test_no_mixed_live_reads_for_pure_rule_change(self):
        await self.setup_sources()
        before = await self.publish(proposal(roles=False))
        after = await self.publish(proposal(rule=True), before)
        source = await self.s.get(DataSource, self.choices[0].source_id)
        path = source.database
        calls, run = [], executor_v2.PlanExecutor.run

        async def change_after_first_read(executor, graph, request, **kwargs):
            cell = await run(executor, graph, request, **kwargs)
            calls.append(cell.parent_total)
            if len(calls) == 1:
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE private_sales SET private_amount = 34 WHERE private_amount = 25")
            return cell

        q = versions.BiTemporalRequest(original_release_id=before.row.id, current_release_id=after.row.id,
            period=WINDOW, as_of_before=AFTER, as_of_after="2026-01-05T20:00:00+08:00", mode="symmetric")
        with patch.object(executor_v2.PlanExecutor, "run", change_after_first_read):
            result = await versions.restate_bitemporal(self.s, self.actor, q)
        assert result.status == "insufficient_evidence", (calls, result)
        assert result.qualification_and_rule_delta is None and any("快照" in x for x in result.uncertain_items)
        assert not calls

    async def test_dimension_known_too_late_is_missing_history(self):
        await self.setup_sources(immutable=True, late_dimension=True)
        rel = await self.publish(proposal())
        _, client = await self.api_client(self.actor)
        request = dict(original_release_id=rel.row.id, current_release_id=rel.row.id, period=WINDOW.wire(),
                       groups=["ordered"], as_of_before=BEFORE, as_of_after=AFTER, mode="symmetric")
        response = await client.post("v2/restate", json=request)
        result = response.raise_for_status().json()
        assert result["status"] == "insufficient_evidence"
        assert any("unmatched_relation" in item for item in result["uncertain_items"])
        assert result["data_revision_delta"] is result["qualification_and_rule_delta"] is None

    async def test_missing_dimension_at_same_utc_instant_across_releases_and_modes(self):
        await self.setup_sources(immutable=True, late_dimension=True)
        permissive = proposal()
        for relation in permissive["relations"]:
            relation["unmatched_policy"] = "allow_null"
        original = await self.publish(permissive)
        current = await self.publish(proposal(), original)
        assert original.row.id != current.row.id
        _, client = await self.api_client(self.actor)
        request = dict(original_release_id=original.row.id, current_release_id=current.row.id,
                       period=WINDOW.wire(), groups=["ordered"], as_of_before="2026-01-03T12:00:00+00:00")
        for mode in ("ordered_data_first", "ordered_rule_first", "symmetric"):
            for instant in (request["as_of_before"], "2026-01-03T20:00:00+08:00"):
                with self.subTest(mode=mode, as_of_after=instant):
                    response = await client.post("v2/restate", json=dict(request, mode=mode, as_of_after=instant))
                    assert response.status_code == 200, response.text
                    result = response.json()
                    assert result["status"] == "insufficient_evidence"
                    assert any("unmatched_relation" in item for item in result["uncertain_items"])
                    assert result["total_delta"] is None
                    assert result["data_revision_delta"] is result["qualification_and_rule_delta"] is None

    async def test_unrepresentable_utc_at_every_ingress(self):
        _, client = await self.api_client(self.actor)
        for extreme in ("0001-01-01T00:00:00+08:00", "9999-12-31T23:59:59-08:00"):
            query = dict(release_id="id", period=WINDOW.wire(), as_of=extreme)
            restate = dict(original_release_id="id", current_release_id="id", period=WINDOW.wire(),
                           as_of_before=BEFORE, as_of_after=AFTER)
            for path, body in (
                ("v2/plan", query), ("v2/execute", dict(request=query, key="once")),
                ("v2/restate", dict(restate, as_of_before=extreme)), ("v2/restate", dict(restate, as_of_after=extreme)),
                ("records/id/restate", dict(release_id="id", as_of_after=extreme)),
                ("learning/id/trial", dict(revision=1, as_of=extreme)),
                ("learning/id/review-packet", dict(revision=1, period=WINDOW.wire(), variant_index=0, as_of=extreme)),
            ):
                response = await client.post(path, json=body)
                assert response.status_code == 422, (path, response.text)

    async def test_collision_preserves_proofs_and_authority_requires_actual_selection(self):
        await self.setup_sources()
        prop = proposal()
        prop["fact"]["fact_id"] = "source_pins"
        rel = await self.publish(prop)
        result = await service.execute_v2(self.s, self.actor, ExecutionRequestV2(
            release_id=rel.row.id, period=WINDOW, as_of=AFTER, groups=["ordered"]), key=new_id())
        assert "private_" not in json.dumps(result)
        for receipt in (result["assurance"], result["claims"][0]["payload"]["assurance"]["target"],
                        result["analysis"]["receipts"]["C01"]["observed"]["target"]["assurance"]):
            proof = receipt["fact_proofs"]["source_pins"]
            assert proof["fact_id"] == "source_pins" and "source_pin" not in proof
            assert proof["join_proofs"] and "to_table" not in proof["join_proofs"][0]
        task = await self.s.get(TallyStudy, rel.d.provenance["study"])
        state = deepcopy(task.state)
        grant = await learn_signing.scoped_authority(self.s, self.actor, state)
        assert grant and grant.digest == state["mandate"]["signed"]["authority"]
        state["proposal"]["relations"][0]["temporal_anchor"] = "period_end"
        assert await learn_signing.scoped_authority(self.s, self.actor, state) is None
