"""Phase 3 acceptance through real registrations, managed SQLite and HTTP."""
from __future__ import annotations

import json
from copy import deepcopy
from unittest.mock import patch

from sqlalchemy import delete, select

from app.data import table_versions, tally_readonly
from app.db.base import new_id
from app.db.models import DataSource, SourceSnapshot, User
from app.db.models_tally import TallyDependencyEdge, TallyHead, TallyRecord
from app.tally.contracts import Refusal, digest
from app.tally.host import access, gateway, governance, learn_registration, learning, service, trials
from app.tally.tsm.knowledge import Proposal, metric_catalog
from app.tally.v2_contracts import EDITION_V3, ExecutionRequestV2
from tests import test_tally_m1_registration as fixtures, test_tally_p2_host_bitemporal_ui as phase2

TEXT = "按发生日期汇总两个指标的合计金额。"


class PhaseThree(phase2.PhaseTwoFixture):
    async def parent(self, releases, *, hybrid=False, readers=(), at=phase2.AFTER, ratio=False,
                     label="计算项", product_unit=None, draft_only=False):
        uid = "m_" + new_id()
        catalog = await learning.published_metrics(self.s, self.actor, [r.row.id for r in releases],
                                                   object_id=uid, zone="UTC")
        nodes = [dict(node_id="a", op="metric_ref", metric_ref="M1", label=label),
                 dict(node_id="b", op="metric_ref", metric_ref="M2" if len(releases) > 1 else "M1"),
                 dict(node_id="total", op="add", inputs=["a", "b"])]
        variant = dict(meaning=TEXT, quote=TEXT, formulas=nodes, output="total")
        raw = dict(name="合计金额", unit="元", axes={}, variants=[variant])
        if ratio or product_unit:
            if product_unit:
                nodes[2].update(op="multiply", unit=product_unit)
            else:
                raw.update(name="差额比率", unit="%")
                nodes[2]["op"] = "subtract"
            nodes.append(dict(node_id="margin", op="divide", inputs=["total", "a"]))
            variant["output"] = "margin"
        if hybrid:
            source = phase2.proposal(roles=False)
            raw.update(fact=source["fact"], axes=source["axes"])
            variant.update(left=dict(op="sum", field="private_amount", unit="元"), output="hybrid")
            nodes.append(dict(node_id="hybrid", op="add", inputs=["left", "total"]))
        proposal = Proposal.model_validate(raw, context={"metric_refs": metric_catalog(catalog)})
        tables = await learning.tables(self.s, self.choices[:2], self.actor) if hybrid else {}
        state = dict(object=uid, zone="UTC", tables=tables, authorship="manual", materials=TEXT,
                     published_metrics=catalog, **learning._validate_rules(proposal, tables, TEXT, []))
        study = await learning.save(self.s, self.actor, None, state)
        packet = await learn_registration.build_review_packet(self.s, self.actor, study["id"],
            learn_registration.PacketRequest(revision=study["revision"], variant_index=0, period=phase2.WINDOW,
                                             as_of=at, batch=phase2.BATCH if hybrid else None))
        assert packet.semantic_projection and bool(packet.fact_controls) == hybrid
        cmd = fixtures.packet_command(packet).model_copy(update={"fact_controls": packet.fact_controls})
        _, client = await self.api_client(self.actor)
        path = f"learning/{study['id']}"
        view = (await client.get(path)).raise_for_status().json()
        assert view["progress"]["registration"]["options"][0]["execution"]["composite"]
        signed = (await client.post(f"{path}/register-v2", json=cmd.wire())).raise_for_status().json()
        assert signed["progress"]["verification"]["trial_basis"]
        trial = (await client.post(f"{path}/trial", json=dict(
            revision=signed["revision"], request_id=new_id(), as_of=at))).raise_for_status().json()
        assert "replay_material" not in json.dumps(trial["trial"])
        assert trial["progress"]["can_submit"], trial["progress"]["verification"]
        draft = await trials.decide(self.s, self.actor, study["id"], trials.Decision(
            revision=trial["revision"], request_id=new_id(), basis=TEXT, index=0, independent=packet.achieved_assurance == "L3", readers=list(readers)))
        for step in ("model", "binding"):
            await governance.review(self.s, self.actor, draft.id, step=step, reason="核准", fingerprint=draft.fingerprint)
        return draft if draft_only else await governance.publish(self.s, self.actor, draft.id)

    async def test_pure_registration(self):
        await self.setup_sources(immutable=True)
        child = await self.publish(phase2.proposal())
        parent = await self.parent([child])
        await self.execute(parent, "140")
        assert await self.s.scalar(select(TallyDependencyEdge.id).where(
            TallyDependencyEdge.upstream_id == child.row.id, TallyDependencyEdge.downstream_id == parent.row.id))

    async def test_hybrid_registration(self):
        await self.setup_sources(immutable=True)
        child = await self.publish(phase2.proposal())
        parent = await self.parent([child], hybrid=True)
        assert parent.d.facts
        await self.execute(parent, "210")

    async def execute(self, parent, total):
        q = ExecutionRequestV2(release_id=parent.row.id, period=phase2.WINDOW, as_of=phase2.AFTER, query_budget=64)
        plan = await service.plan_v2(self.s, self.actor, q)
        result = await service.execute_v2(self.s, self.actor, q, plan_id=plan["plan_id"], key=new_id())
        assert result["parent_total"] == total and result["analysis"]["edition"] == EDITION_V3
        closure = result["watermark_closure"]
        assert bool(closure.get("parent_has_local_facts")) == bool(parent.d.facts)
        assert (parent.row.id in closure["incomplete_watermarks"]) == bool(parent.d.facts)
        assert closure["common_watermark"] is None and closure["minimum_achieved_level"] == "L2"
        assert result["reused_child_aliases"] and "private_" not in json.dumps(result)
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("offline replay opened database")):
            assert (await service.verify_v2(self.s, self.actor, result["id"]))["verified"]
        return result

    async def drivers(self, *, readers=()):
        self.immutable = True
        self.choices = await self.database("""
            CREATE TABLE private_sales(private_day DATE, private_key INTEGER, private_channel TEXT,
               private_region TEXT, private_amount INTEGER, private_rev INTEGER, private_known TEXT, private_void INTEGER);
            INSERT INTO private_sales VALUES
                ('2026-01-01',1,'online','East',30,1,'2026-01-03 01:00:00Z',0),
                ('2026-01-01',2,'shop','East',30,1,'2026-01-03 01:00:00Z',0),
                ('2026-01-02',3,'online','East',55,1,'2026-01-03 01:00:00Z',0),
                ('2026-01-02',4,'shop','East',5,1,'2026-01-03 01:00:00Z',0);
        """, ["private_sales"])
        self.choices += await self.database("""
            CREATE TABLE private_counts(ctl_d DATE,ctl_n INTEGER);
            INSERT INTO private_counts VALUES ('2026-01-01',2),('2026-01-02',2);
        """, ["private_counts"])
        prop = phase2.proposal(roles=False)
        prop["axes"]["private_channel"] = "渠道"
        return await self.publish(prop, readers=readers)

    async def test_discovery(self):
        reader = User(username="discovery-reader", role="user", kind="person")
        self.s.add(reader)
        await self.s.commit()
        actor = await access.resolve_person(self.s, uid=reader.id)
        child = await self.drivers(readers=[reader.username])
        parent = await self.parent([child], readers=[reader.username])
        _, client = await self.api_client(actor)
        q = dict(release_id=parent.row.id, period=dict(start="2026-01-02", end="2026-01-03"),
                 reference_period=dict(start="2026-01-01", end="2026-01-02"), query_budget=64)
        goal = dict(goal="multi_dim_discover", comparing=True)
        request = dict(request=q, goal=goal)
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("business read during planning")):
            plan = (await client.post("v2/plan-analysis", json=request)).raise_for_status().json()
        assert plan["analysis_plan"]["rejected_methods"] and plan["axis_discovery"]["rejected_axes"]
        assert len(plan["axis_discovery"]["common_axes"]) == 2 and len(plan["groups"]) == 2
        result = (await client.post("v2/discover", json=dict(
            request, plan_id=plan["plan_id"], key=new_id(), search=dict(max_candidates=3)))).raise_for_status().json()
        search = result["search"]
        assert search["marginal_cancellation_reserved"] and search["search_scope"] == "global"
        assert not search["complete"] and "已检查范围内" in search["scope_disclosure"]
        assert {"50", "-50", "0"} <= {c["global_net"] for c in search["candidates"]}
        public = json.dumps([plan, result])
        assert "private_" not in public and all(c.source_id not in public for c in self.choices)
        small = (await client.post("v2/plan-analysis", json=dict(
            request, goal=dict(goal, max_plan_nodes=1)))).raise_for_status().json()["analysis_plan"]
        assert not small["complete"] and small["unexplored_branches"]
        masked = (await client.post("v2/discover", json=dict(
            request, key=new_id(), request=dict(q, display=dict(limit=1, include_hidden_summary=False)),
            search=dict(max_candidates=3)))).raise_for_status().json()
        assert "certified_cells" not in json.dumps(masked) and masked["search"]["coverage"] is None
        assert masked["search"]["visited"] == search["visited"] and len(masked["search"]["candidates"]) <= 1
        assert (await client.post(f"v2/records/{masked['id']}/verify")).json()["verified"]
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("unexpected read")):
            assert (await client.post(f"v2/records/{result['id']}/verify")).json()["verified"]
            request.update(reuse_record_ids=[result["id"]])
            reused = (await client.post("v2/plan-analysis", json=request)).raise_for_status().json()
            step = reused["analysis_plan"]["selected_steps"][0]
            assert step["estimated_cost"] == 0 and len(step["reused_observations"]) == 2
            again = (await client.post("v2/discover", json=dict(
                request, plan_id=reused["plan_id"], key=new_id()))).raise_for_status().json()
            assert (await client.post(f"v2/records/{again['id']}/verify")).json()["verified"]
            other = dict(request, request=dict(q, release_id=child.row.id))
            different = (await client.post("v2/plan-analysis", json=other)).raise_for_status().json()
            assert not different["analysis_plan"]["selected_steps"][0]["reused_observations"]

        with self.assertRaises(Refusal) as denied:
            await client.post("v2/plan-analysis", json=dict(request=request["request"],
                                                           goal=dict(goal, groups=["private_channel"])))
        assert denied.exception.code == "private_label" and "private_channel" not in json.dumps(denied.exception.wire())

    async def test_restate_composite(self):
        await self.setup_sources(immutable=True)
        parent = await self.parent([await self.publish(phase2.proposal())])
        _, client = await self.api_client(self.actor)
        body = dict(original_release_id=parent.row.id, current_release_id=parent.row.id,
                    period=phase2.WINDOW.wire(), as_of_before=phase2.BEFORE, as_of_after=phase2.AFTER,
                    mode="symmetric", key=new_id())
        response = (await client.post("v2/restate", json=body)).raise_for_status().json()
        assert response["data_revision_delta"] == "40" and response["qualification_and_rule_delta"] == "0"
        row = await self.s.scalar(select(TallyRecord).where(TallyRecord.kind == "version"))
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("offline replay opened database")):
            assert (await client.post(f"v2/records/{row.id}/verify")).json()["verified"]
            assert (await client.post("v2/restate", json=body)).json() == response

    async def test_full_commit_rejects_redistribution(self):
        from app.tally.host import records
        first = await self.drivers()
        second = await self.publish(dict(phase2.proposal(roles=False), name="第二项"))
        parent = await self.parent([first, second])
        q = ExecutionRequestV2(release_id=parent.row.id, period=dict(start="2026-01-01", end="2026-01-02"),
                               query_budget=64)
        value = await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert value["parent_total"] == "120"
        row = await self.s.get(TallyRecord, value["id"])
        data = deepcopy(row.body)
        full = data["results"]["target"]
        for pin, amount in zip(full["watermark_closure"]["dependencies"], ["90", "30"], strict=True):
            rid = pin["release_id"]
            child = full["child_results"][rid]
            assert child["parent_total"] == "60"
            pin["parent_total"] = child["parent_total"] = child["parent_operands"]["left"] = amount
            node = pin["referenced_nodes"][0].split(":")[-1]
            full["parent_result"]["replay_material"]["metric_ref_values"][node] = amount
        data["committed_result_digest"] = records.result_digest(data["results"])
        row.body, row.fingerprint = data, digest(data)
        await self.s.commit()
        with self.assertRaises(Refusal) as changed:
            await service.verify_v2(self.s, self.actor, row.id)
        assert changed.exception.code == "result_mismatch"

    async def test_plan_and_discovery_validate_wire(self):
        _, client = await self.api_client(self.actor)
        query = dict(release_id="id", period=phase2.WINDOW.wire())
        goal = dict(goal="read")
        for path in ("v2/plan-analysis", "v2/discover"):
            extra = dict(key="once") if path.endswith("discover") else {}
            for stamp in ("0001-01-01T00:00:00+08:00", "9999-12-31T23:59:59-08:00", "2026-01-01T00:00:00"):
                body = dict(request=dict(query, as_of=stamp), goal=goal, **extra)
                assert (await client.post(path, json=body)).status_code == 422
        assert (await client.post("v2/discover", json=dict(request=query, key="x", cancellation_budget=0))).status_code == 422
        assert (await client.post("v2/plan-analysis", json=dict(
            request=query, goal=goal, existing_observations=[{}]))).status_code == 422

    async def test_transitive_retention_and_pins(self):
        await self.setup_sources(immutable=True)
        child = await self.publish(phase2.proposal())
        middle = await self.parent([child])
        root = await self.parent([middle])
        await self.execute(root, "280")
        forged = root.d.model_copy(deep=True)
        forged.formulas["a"].metric_ref.version += 1
        with self.assertRaises(Refusal):
            await governance.resolve_metrics(self.s, self.actor, governance.candidate_wrapper(forged))
        # Isolate the root as the only head, simulating two superseded children.
        await self.s.execute(delete(TallyHead).where(TallyHead.release_id.in_([child.row.id, middle.row.id])))
        live = [m async for m in table_versions._tally_live_manifests(self.s)]
        assert {m["definition"]["object_id"] for m in live} == {r.row.object_id for r in [root, middle, child]}
        pins = set().union(*(table_versions.tally_v2_snapshots(m["definition"]) for m in live))
        expected = {(await self.s.get(DataSource, c.source_id)).current_snapshot_id for c in self.choices[:3]}
        assert pins == expected

    async def test_grants_intersect_and_pause_blocks_fresh_reads(self):
        await self.setup_sources(immutable=True)
        user = User(username="composite-reader", role="user", kind="person")
        self.s.add(user)
        await self.s.commit()
        actor = await access.resolve_person(self.s, uid=user.id)
        child = await self.publish(phase2.proposal())
        root = await self.parent([child], readers=[user.username])
        q = ExecutionRequestV2(release_id=root.row.id, period=phase2.WINDOW, as_of=phase2.AFTER, query_budget=64)
        await access.authorize(self.s, actor, root.row.id)
        with self.assertRaises(Refusal):
            await service.plan_v2(self.s, actor, q)
        saved = await self.execute(root, "140")
        child.head.paused = True
        await self.s.commit()
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("unexpected read")):
            with self.assertRaises(Refusal) as rejected:
                await service.execute_v2(self.s, self.actor, q, key=new_id())
            assert rejected.exception.code == "paused"
            assert (await service.verify_v2(self.s, self.actor, saved["id"]))["verified"]

    async def test_independent_roster_child_without_parent_tables(self):
        await phase2.unified.UnifiedPipeline.source(self, "L3")
        raw = dict(name="营业额", unit="元", axes={"private_region": "区域"},
                   fact=dict(table="T1", day="private_day", keys=["private_key"]),
                   roster=dict(table="T2", day="roster_day", keys=["roster_key"]),
                   variants=[dict(meaning="金额合计", quote=TEXT, left=dict(op="sum", field="private_amount"))])
        study = await learning.begin_manual(self.s, self.actor, learning.ManualStudy(
            sources=self.choices, materials=TEXT, proposal=raw, zone="UTC"))
        child = await phase2.unified.UnifiedPipeline.publish(self, study, "L3")
        parent = await self.parent([child], at=None)
        assert parent.d.assurance.minimum_publish_level == "L3"
        pin = (await self.s.get(DataSource, self.choices[1].source_id)).current_snapshot_id
        assert pin in table_versions.tally_v2_snapshots(child.row.manifest["definition"])
        q = ExecutionRequestV2(release_id=parent.row.id, period=phase2.WINDOW, query_budget=64)
        result = await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert result["watermark_closure"]["minimum_achieved_level"] == "L3"
        assert (await service.verify_v2(self.s, self.actor, result["id"]))["verified"]

    async def test_ratio_formula_and_noncomposite_goal(self):
        first = await self.drivers()
        second = await self.publish(dict(phase2.proposal(roles=False), name="第二项"))
        root = await self.parent([first, second], ratio=True)
        _, client = await self.api_client(self.actor)
        for rel, goal in [(root, "formula_decompose"), (first, "compare")]:
            q = dict(release_id=rel.row.id, period=phase2.unified.TARGET.wire(),
                     reference_period=phase2.unified.BASE.wire(), query_budget=64)
            body = dict(request=q, goal=dict(goal=goal, comparing=True))
            plan = (await client.post("v2/plan-analysis", json=body)).raise_for_status().json()
            result = (await client.post("v2/execute", json=dict(
                body, plan_id=plan["plan_id"], key=new_id()))).raise_for_status().json()
            assert result["analysis"]["edition"] == EDITION_V3
            if rel == root:
                assert "C07" in result["analysis"]["views"] and result["parent_total"] == "0"
            assert "private_" not in json.dumps(result)
            assert (await client.post(f"v2/records/{result['id']}/verify")).json()["verified"]

    async def test_unsafe_composite_vocabulary_cannot_be_published(self):
        child = await self.drivers()
        middle = await self.parent([child])
        cases = [dict(label="private_amount"), dict(label="SELECT private_amount FROM private_sales"),
                 dict(product_unit="private_amount"), dict(product_unit="SELECT 1"),
                 dict(label="ctl_n"), dict(label=self.choices[0].source_id), dict(label="Authorization: example")]
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("unsafe proposal read facts")):
            for change in cases:
                with self.subTest(change=change):
                    with self.assertRaises(Refusal) as denied:
                        await self.parent([middle], **change)
                    assert denied.exception.code == "private_label"

    async def test_publication_and_record_recheck_transitive_catalog(self):
        reader = User(username="history-reader", role="user", kind="person")
        self.s.add(reader)
        await self.s.commit()
        readers = [reader.username]
        child = await self.drivers(readers=readers)
        middle = await self.parent([child], readers=readers)
        drafts = [await self.parent([middle], draft_only=True, label="reserved_column"),
                  await self.parent([middle], draft_only=True, product_unit="reserved_unit")]
        root = await self.parent([middle], readers=readers, product_unit="reserved_unit")
        actor = await access.resolve_person(self.s, uid=reader.id)
        _, client = await self.api_client(actor)
        q = dict(release_id=root.row.id, period=phase2.WINDOW.wire(), query_budget=64)
        saved = (await client.post("v2/execute", json=dict(request=q, key=new_id()))).raise_for_status().json()
        published = {r["release_id"]: r for r in (await client.get("catalog")).json()["releases"]}
        assert published[root.row.id]["formulas"]["a"]["label"] == "计算项"
        # Metadata outside the projected columns may change after approval.
        source = await self.s.get(DataSource, self.choices[0].source_id)
        snapshot = await self.s.get(SourceSnapshot, source.current_snapshot_id)
        catalog = deepcopy(snapshot.schema_cache)
        catalog["tables"]["another_table"] = dict(columns=[dict(name="reserved_column"), dict(name="reserved_unit")])
        snapshot.schema_cache = catalog
        await self.s.commit()
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("unexpected read")):
            for draft in drafts:
                with self.subTest(draft=draft.id):
                    with self.assertRaises(Refusal) as denied:
                        await governance.publish(self.s, self.actor, draft.id)
                    assert denied.exception.code == "private_label"
            for path in (f"records/{saved['id']}", f"releases/{root.row.id}"):
                with self.subTest(path=path):
                    with self.assertRaises(Refusal) as hidden:
                        await client.get(path)
                    assert hidden.exception.code == "private_label"
            assert "reserved_unit" not in json.dumps(await gateway.catalog(self.s, actor))
            assert root.row.id not in {r["release_id"] for r in (await client.get("catalog")).json()["releases"]}

    async def test_reader_cannot_render_previously_published_unsafe_nodes(self):
        reader = User(username="label-reader", role="user", kind="person")
        self.s.add(reader)
        await self.s.commit()
        readers = [reader.username]
        child = await self.drivers(readers=readers)
        middle = await self.parent([child], readers=readers)
        root = await self.parent([middle], readers=readers, product_unit="元平方")
        _, client = await self.api_client(await access.resolve_person(self.s, uid=reader.id))
        q = dict(release_id=root.row.id, period=phase2.unified.TARGET.wire(),
                 reference_period=phase2.unified.BASE.wire(), query_budget=64)
        goal = dict(goal="multi_dim_discover", comparing=True)
        paths = {"v2/plan": q, "v2/plan-analysis": dict(request=q, goal=goal),
                 "v2/execute": dict(request=q, key=new_id()), "v2/discover": dict(request=q, key=new_id(), goal=goal)}
        original = root.row.manifest
        # Simulate an older publication whose manifest was sealed before DAG-wide checks.
        for key, field, text in [("a", "label", "private_amount"), ("a", "label", "SELECT private_amount FROM private_sales"),
                                 ("total", "unit", "private_amount"), ("total", "unit", "SELECT 1"),
                                 ("a", "label", self.choices[1].source_id)]:
            manifest = deepcopy(original)
            manifest["definition"]["formulas"][key][field] = text
            root.row.manifest, root.row.fingerprint = manifest, digest(manifest)
            await self.s.commit()
            with patch.object(tally_readonly, "batch", side_effect=AssertionError("unsafe publication read facts")):
                for path, payload in paths.items():
                    with self.subTest(path=path, field=field, text=text):
                        with self.assertRaises(Refusal) as denied:
                            await client.post(path, json=payload)
                        assert denied.exception.code == "private_label"
                        assert text not in json.dumps(denied.exception.wire())
