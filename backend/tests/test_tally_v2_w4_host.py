"""Signed positive paths. Real session, imported databases, sealed trial and publication."""
from __future__ import annotations

import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy import event, select, update
from sqlalchemy.exc import IntegrityError

from app.api import tally as api
from app.api.deps import Principal
from app.core.config import settings
from app.data import table_versions
from app.db.base import new_id
from app.db.models import DataSource, SourceSnapshot, User
from app.db.models_identity import AuditEvent
from app.db.models_tally import (
    TallyDependencyEdge, TallyLearningEvent, TallyObligation, TallyRegistration, TallyRelease, TallyStudy,
)
from app.tally.contracts import Period, Refusal, digest
from app.tally.host import (
    access, governance, learn_library, learn_registration as registry, learning, probing, records,
    revision, service, trials,
)
from app.tally.tsm import graph
from app.tally.v2_contracts.tsm_ir import DefinitionGraph
from tests import test_tally_m1_registration as fixtures


command = fixtures.packet_command


class SignedHost(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.Offline.asyncSetUp
    request = fixtures.Offline.request
    transport = fixtures.Offline.transport

    async def test_mapped_paragraphs_do_not_create_checklists(self):
        from app.tally.host import learn_dispositions, learn_inventory
        state = self.state
        lines = [f"销售日期按业务日归期 第{i}条" for i in range(60)]
        state["materials"] = "\n\n".join(lines + ["核对范围外的说明"])
        raw = fixtures.proposed(quote=lines[0])
        raw["grounding"] = dict(version=1, claims=[
            dict(kind="identity", field="d", table="T1", slot="time", quote=line) for line in lines
        ])
        option = fixtures.offer(state, raw)
        learn_inventory.pin("task", state)
        issues = learn_dispositions.exceptions(state, option, {"complete": True})
        uncovered = [x.source_span for x in issues if x.kind == "unmapped_constraint"]
        self.assertEqual(uncovered, ["核对范围外的说明"])

    async def test_signed_l3(self):
        # Available in the study and replaceable while the chosen tables remain pinned.
        spare = DataSource(id=new_id(), name="unused", kind="sqlite", readonly=True, origin="upload")
        await table_versions.publish_upload(self.s, spare, b"other\nseed\n", "other.csv")
        await self.s.refresh(spare)
        self.spare = spare
        self.choices.append(learning.Source(source_id=spare.id, table=next(iter(spare.schema_cache["tables"]))))
        with self.transport(fixtures.proposed()):
            study = await learning.begin(self.s, self.actor, self.request())
        rel, _, _ = await self.publish(study, "L3", check_drift=True)
        # Re-encode the actual publication in the historical learned format.
        legacy = rel.d.wire()
        legacy["program"]["rule"]["meaning"] = "MISLEADING V1"
        legacy["model"].update(description="MISLEADING V1", population="MISLEADING V1")
        rel.row.manifest = dict(rel.row.manifest, definition=legacy, format=graph.FORMAT)
        rel.row.fingerprint = digest(rel.row.manifest)
        await self.s.commit()
        for refresh in (False, True):
            fork = await revision.fork(self.s, self.actor, rel.row.id, revision.Revise(refresh=refresh))
            self.assertNotIn("MISLEADING", fork["materials"])
            self.assertIn(legacy["program"]["rule"]["quote"], fork["materials"])

    async def test_local_single_user(self):
        with patch.dict("os.environ", {"AGENTLAB_AUTH_MODE": "off"}):
            self.actor = Principal(username=None, via="off")
            with self.transport(fixtures.proposed()):
                study = await learning.begin(self.s, self.actor, self.request())
            await self.publish(study, "L3")

    async def test_builder_registration(self):
        reviewer = self.actor
        user = User(username="builder", kind="person", role="builder")
        self.s.add(user)
        await self.s.commit()
        self.actor = await access.resolve_person(self.s, uid=user.id)
        with self.transport(fixtures.proposed()):
            study = await learning.begin(self.s, self.actor, self.request())
        await self.publish(study, "L3", reviewer=reviewer)

    async def publish(self, study, level, batch=None, continuity=None, *, check_drift=False, reviewer=None):
        uid = study["id"]
        period = Period(start="2026-01-01", end="2026-01-03")
        packet = await registry.build_review_packet(self.s, self.actor, uid,
                         registry.PacketRequest(variant_index=0, revision=study["revision"], period=period, batch=batch))
        self.assertEqual(packet.achieved_assurance, level)
        self.assertTrue(packet.contrasts[0].sample_witnesses)
        self.assertNotIn("members", packet.recommended_roster.wire())
        self.s.add(AuditEvent(action="user.update", subject_kind="user", subject_id=self.actor.user_id))
        await self.s.commit()
        await self.unrelated_upload()
        signed = await registry.register_v2(self.s, self.actor, command(packet))
        self.assertFalse(signed["progress"]["can_submit"])
        reg = await self.s.scalar(select(TallyRegistration).where(TallyRegistration.study_id == uid))
        self.assertEqual((reg.status, reg.sealed_trial_id), ("pending_trial", None))
        checked = await trials.trial(self.s, self.actor, uid, trials.Trial(revision=2, request_id=new_id()))
        self.assertTrue(checked["progress"]["can_submit"], checked["progress"]["verification"]["gaps"])
        await self.s.refresh(reg)
        self.assertEqual((reg.status, reg.sealed_trial_id), ("active", checked["resources"]["action"]))
        self.assertNotEqual(reg.sealed_trial_id, reg.action_id)
        trial = checked["trial"]
        self.assertEqual({r["execution_id"] for r in trial["receipts"]}, {reg.sealed_trial_id})
        self.assertEqual(trial["feedback"]["period"], period.wire())
        receipt = trial["feedback"]["results"][0]["proof"]["assurance"]
        self.assertEqual(receipt["verified_empty_days"], ["2026-01-02"])
        self.assertEqual(receipt["missing_days"], [])
        study_row = await self.s.get(TallyStudy, uid)
        self.assertNotIn("learning_events", study_row.state)
        journal = list(await self.s.scalars(select(TallyLearningEvent).where(
            TallyLearningEvent.study_id == uid).order_by(TallyLearningEvent.revision)))
        self.assertEqual([r.kind for r in journal], ["propose", "register", "trial"])
        self.assertTrue(all("materials" not in e.delta and len(json.dumps(e.delta)) < 4096 for e in journal))
        proofs = list(await self.s.scalars(select(TallyObligation).where(TallyObligation.registration_id == reg.id)))
        self.assertEqual({o.claim_kind for o in proofs}, {"normative", "derived", "factual", "hypothetical"})
        self.assertTrue(all(o.status == "satisfied" and o.evidence_refs for o in proofs))
        draft = await trials.decide(self.s, self.actor, uid, trials.Decision(
            revision=3, request_id=new_id(), basis="Q", independent=level == "L3", index=0, continuity=continuity))
        approved = await api.draft_view(self.s, draft)
        self.assertTrue(approved["trust_label"].startswith(level))
        self.assertEqual(approved["rendered_definition"], packet.rendered_definition)
        for step in ("model", "binding"):
            await governance.review(self.s, reviewer or self.actor, draft.id, step=step, reason="Confirmed",
                                    fingerprint=draft.fingerprint)
        await self.unrelated_upload()
        if check_drift:
            async with self.s.begin_nested() as savepoint:
                await self.s.execute(update(SourceSnapshot).where(
                    SourceSnapshot.id == study["tables"]["T1"]["snapshot_id"]).values(db_sha256="0" * 64))
                with self.assertRaises(Refusal) as stale:
                    await governance.publish(self.s, self.actor, draft.id)
                self.assertIn(stale.exception.code, ("stale_learning", "approval_drift", "snapshot_expired"))
                await savepoint.rollback()
        rel = await governance.publish(self.s, reviewer or self.actor, draft.id)
        self.assertIsNotNone(await self.s.get(TallyRelease, rel.row.id))
        v2 = DefinitionGraph.model_validate(rel.row.manifest["definition"])
        self.assertEqual(v2.assurance.minimum_publish_level, level)
        self.assertTrue(rel.row.manifest["trust_label"].startswith(level))
        q = service.Request(release_id=rel.row.id, period=period, operations=["C01"])
        plan = await service.prepare(self.s, self.actor, q)
        rid = await service.execute(self.s, self.actor, q, plan_id=plan.plan["plan_id"], key=new_id())
        result = await records.present(self.s, self.actor, rid)
        self.assertTrue(result["trust_label"].startswith(level))
        self.assertTrue((await service.verify(self.s, self.actor, rid))["verified"])
        edges = {(r.upstream_kind, r.downstream_kind) for r in await self.s.scalars(select(TallyDependencyEdge))}
        self.assertTrue({("registration", "release"), ("obligation", "release"), ("release", "record"),
                         ("source", "registration"), ("registration", "obligation")} <= edges)
        if level == "L3":
            self.assertIn(("snapshot", "registration"), edges)
        return rel, checked, rid

    async def unrelated_upload(self):
        src = getattr(self, "spare", None) or DataSource(
            id=new_id(), name=new_id(), kind="sqlite", readonly=True, origin="upload")
        await table_versions.publish_upload(self.s, src, f"other\n{new_id()}\n".encode(), "other.csv")

    async def live(self):
        path = settings.data_dir / "events.sqlite"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE sales(d DATE, k TEXT, x TEXT, revenue INTEGER, cost INTEGER, status TEXT);
                INSERT INTO sales VALUES('2025-12-31','a','east',2,1,'paid'),
                                        ('2026-01-01','a','east',7,3,'paid'),
                                        ('2026-01-01','b','west',5,2,'refunded');
                CREATE TABLE controls(d DATE, n INTEGER);
                INSERT INTO controls VALUES('2025-12-31',1),('2026-01-01',2),('2026-01-02',0);
            """)
            schema = {name: {"columns": [dict(name=r[1], type=r[2]) for r in conn.execute(
                f"PRAGMA table_info({name})")]} for name in ("sales", "controls")}
        schema["sales"]["columns"][-1]["codebook"] = {"paid": "已支付", "refunded": "已退款"}
        src = DataSource(id=new_id(), name=new_id(), kind="sqlite", readonly=True, origin="manual",
                         database=str(path), schema_cache={"tables": schema})
        self.s.add(src)
        await self.s.commit()
        self.choices = [learning.Source(source_id=src.id, table=k) for k in schema]
        proposal = fixtures.proposed()
        proposal.update(roster=None, axes={"x": "区域"}, question="选择收入还是成本？")
        proposal["variants"] = [dict(meaning="MISLEADING", quote="αβ", population=None,
                                    left=dict(op="sum", field=measure, where=dict(field="status", op="eq",
                                                                                values=[value])), right=None)
                                for measure, value in [("revenue", "paid"), ("cost", "refunded")]]
        with self.transport(proposal):
            study = await learning.begin(self.s, self.actor, self.request())
        return study, dict(table="T2", day="d", count="n")

    async def test_glossary_diff(self):
        item, _ = await self.live()
        task = await learning.study(self.s, self.actor, item["id"])
        labels = task.state["tables"]["T1"]["labels"]
        graphs = []
        for index in (0, 1):
            d = graph.compile_rule(task, index, "owner")
            graphs.append(access.business_graph(d, glossary=access.vocabulary(d, labels)))
        diff = access.GlossaryRenderer().render_diff(*graphs)
        for term in ("收入", "成本", "已支付", "已退款"):
            self.assertIn(term, diff)
        for private in ("MISLEADING", "revenue", "cost", "status", "paid", "refunded", "须同时满足"):
            self.assertNotIn(private, diff)

    async def test_signed_l2_live(self):
        evidence = self.choices[0]
        item, batch = await self.live()
        rel, checked, rid = await self.publish(item, "L2", batch)
        self.assertEqual(checked["trial"]["feedback"]["results"][0]["value"], "7")
        holiday = service.Request(release_id=rel.row.id, operations=["C01"],
                                  period=Period(start="2026-01-02", end="2026-01-03"))
        plan = await service.prepare(self.s, self.actor, holiday)
        self.assertEqual(plan.plan["context"]["obligations"]["roster"], "dated_control_totals")
        empty = await service.execute(self.s, self.actor, holiday, plan_id=plan.plan["plan_id"], key=new_id())
        self.assertTrue((await service.verify(self.s, self.actor, empty))["verified"])
        answer = await records.present(self.s, self.actor, empty)
        self.assertTrue(answer["trust_label"].startswith("L2"))
        point, = answer["observations"].values()
        self.assertEqual(point["parent"]["value"], "0")
        self.assertEqual(point["coverage"]["base"]["obligation"]["assurance"]["verified_empty_days"],
                         ["2026-01-02"])
        q = service.Request(release_id=rel.row.id, period=Period(start="2026-01-01", end="2026-01-02"),
                            groups=list(rel.d.program.roles), reference=dict(kind="actual", previous=True),
                            operations=["C05"])
        plan = await service.prepare(self.s, self.actor, q)
        rid = await service.execute(self.s, self.actor, q, plan_id=plan.plan["plan_id"], key=new_id())
        result = await records.present(self.s, self.actor, rid)
        self.assertTrue(result["analysis"]["views"]["C05"])
        self.assertTrue((await service.verify(self.s, self.actor, rid))["verified"])
        req = probing.ProbeRequest(source=evidence, lineage="independent", materials="Check x",
                                   consent=self.request().consent)
        replies = iter([dict(hypotheses=["A", "B"], tests=[dict(
            question="x", quote="Check x", relation=dict(table="T1", keys=["k"], day="d"),
            condition=dict(field="x", op="eq", values=["x"]), expect=["yes", "no"])], need="more"),
            dict(next="check again")])
        with self.transport(lambda _: next(replies)):
            probe = await probing.run(self.s, self.actor, rid, req)
        self.assertTrue(probe["history"])
        self.assertTrue((await probing.verify(self.s, self.actor, rid))["verified"])
        fork = await revision.fork(self.s, self.actor, rel.row.id, revision.Revise(refresh=True, analysis=rid))
        self.assertNotIn("MISLEADING", fork["materials"])
        self.assertIn("αβ", fork["materials"])
        self.assertIn("收入", fork["materials"])
        self.assertIn("已支付", fork["materials"])
        self.assertFalse(fork["progress"]["can_submit"])
        updated, _, _ = await self.publish(fork, "L2", batch, continuity={k: k for k in rel.d.program.domains})
        before = await revision.restate(self.s, self.actor, rid, revision.Restatement(release_id=updated.row.id))
        after = await revision.restate(self.s, self.actor, rid, revision.Restatement(
            release_id=updated.row.id, plan_id=before["plan"]["plan_id"], key=new_id()))
        self.assertEqual(after["origin"]["original"], rid)
        self.assertTrue((await service.verify(self.s, self.actor, after["id"]))["verified"])

    async def test_read_and_reused_parent_have_no_write_locks(self):
        with self.transport(fixtures.proposed()):
            item = await learning.begin(self.s, self.actor, self.request())
        rel, checked, _ = await self.publish(item, "L3")
        ref = checked["progress"]["registration"]["receipt"]["registration_id"]
        child = await learn_library.reuse(self.s, self.actor, item["id"], learn_library.Reuse(
            request_id=new_id(), revision=3, registration_id=ref))
        sql = []
        engine = self.s.bind.sync_engine
        def capture(conn, cursor, statement, params, context, many):
            sql.append(statement)
            # SQLite elides row-lock syntax. Inspect the actual clause as well.
            compiled = context.compiled
            if compiled is not None:
                self.assertIsNone(getattr(compiled.statement, "_for_update_arg", None))
        event.listen(engine, "before_cursor_execute", capture)
        try:
            for view in (item, child):
                result = await api.get_learning(view["id"], self.s, self.actor)
                self.assertEqual(result["id"], view["id"])
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        self.assertTrue(sql)
        self.assertTrue(all("FOR UPDATE" not in statement.upper() and statement.startswith("SELECT") for statement in sql))
        fresh = await fixtures.review_command(self.s, self.actor, child)
        with self.transport(fixtures.proposed()):
            another = await learning.begin(self.s, self.actor, self.request())
        unsealed = await fixtures.review_command(self.s, self.actor, another)
        signed = await registry.register_v2(self.s, self.actor, fresh)
        self.assertFalse(signed["progress"]["can_submit"])
        snap = await self.s.get(SourceSnapshot, item["tables"]["T1"]["snapshot_id"])
        snap.db_sha256 = "0" * 64
        await self.s.commit()
        with self.assertRaises(Refusal):
            await registry.register_v2(self.s, self.actor, unsealed)
        with self.assertRaises(Refusal):
            await trials.trial(self.s, self.actor, child["id"], trials.Trial(revision=2, request_id=new_id()))

    async def test_50000_row_roster_is_a_reference(self):
        self.choices = []
        lines = "".join(f"2026-01-01,k{i}\n" for i in range(50_000))
        for name, header in (("facts", "d,k"), ("roster", "day,id")):
            src = DataSource(id=new_id(), name=name, kind="sqlite", readonly=True, origin="upload")
            await table_versions.publish_upload(self.s, src, (header + "\n" + lines).encode(), name + ".csv")
            await self.s.refresh(src)
            table, = src.schema_cache["tables"]
            self.choices.append(learning.Source(source_id=src.id, table=table))
        with self.transport(fixtures.proposed()):
            study = await learning.begin(self.s, self.actor, self.request())
        cmd = await fixtures.review_command(self.s, self.actor, study)
        self.assertEqual(cmd.roster_binding.row_count, 50000)
        self.assertLess(len(cmd.model_dump_json()), 4096)
        pending = await registry.register_v2(self.s, self.actor, cmd)
        trial = await trials.trial(self.s, self.actor, study["id"],
                                   trials.Trial(request_id=new_id(), revision=pending["revision"]))
        self.assertTrue(trial["progress"]["can_submit"])
        reg = await self.s.scalar(select(TallyRegistration))
        self.assertLess(len(json.dumps(reg.roster_binding)), 1024)
        self.assertEqual(reg.status, "active")

    async def test_live_change_requires_a_new_review(self):
        study, batch = await self.live()
        request = registry.PacketRequest(revision=1, variant_index=0, batch=batch,
                                         period=Period(start="2026-01-01", end="2026-01-03"))
        packet = await registry.build_review_packet(self.s, self.actor, study["id"], request)
        await registry.register_v2(self.s, self.actor, command(packet))
        with closing(sqlite3.connect(settings.data_dir / "events.sqlite")) as conn, conn:
            conn.execute("UPDATE sales SET revenue=42 WHERE d='2026-01-01' AND k='a'")
        with self.assertRaises(Refusal) as changed:
            await trials.trial(self.s, self.actor, study["id"], trials.Trial(revision=2, request_id=new_id()))
        self.assertEqual(changed.exception.code, "consequence_changed")
        row = await self.s.get(TallyStudy, study["id"], populate_existing=True)
        self.assertEqual(row.revision, 2)
        self.assertEqual((await self.s.scalar(select(TallyRegistration))).status, "pending_trial")

    async def test_scoped_approval_and_d3(self):
        with self.transport(fixtures.proposed()):
            item = await learning.begin(self.s, self.actor, self.request())
        rel, checked, _ = await self.publish(item, "L3")
        reg = await self.s.scalar(select(TallyRegistration))
        row = await self.s.scalar(select(TallyObligation).where(
            TallyObligation.registration_id == reg.id, TallyObligation.claim_kind == "factual"))
        key = row.id
        with self.assertRaises(IntegrityError), self.s.no_autoflush:
            async with self.s.begin_nested():
                await self.s.execute(update(TallyObligation).where(TallyObligation.id == key).values(evidence_refs=[]))
        with self.assertRaises(ValidationError):
            async with self.s.begin_nested():
                row.evidence_refs = [" "]
                await self.s.flush()
        with patch.dict("os.environ", {"AGENTLAB_TALLY_ENTERPRISE_FLOOR": "L3"}):
            live, batch = await self.live()
            with self.assertRaises(Refusal) as denied:
                await registry.build_review_packet(self.s, self.actor, live["id"], registry.PacketRequest(
                    revision=1, variant_index=0, period=Period(start="2026-01-01", end="2026-01-03"), batch=batch))
            self.assertEqual(denied.exception.code, "assurance_floor")
