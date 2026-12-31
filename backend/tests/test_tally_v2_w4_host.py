"""Signed positive paths. Real session, imported databases, sealed trial and publication."""
from __future__ import annotations

import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, event, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api import tally as api
from app.api.deps import Principal
from app.core.config import settings
from app.data import table_versions
from app.db.base import new_id
from app.db.models import DataSource, SourceSnapshot, User
from app.db.models_identity import AuditEvent, Group, GroupMember
from app.db.models_tally import (
    TallyDependencyEdge, TallyLearningAction, TallyLearningEvent, TallyObligation, TallyRegistration,
    TallyRelease, TallyStudy,
)
from app.tally.contracts import Period, Refusal, digest
from app.tally.host import (
    access, governance, learn_library, learn_registration as registry, learn_signing, learning, probing, records,
    revision, service, trials,
)
from app.tally.tsm import graph
from app.tally.v2_contracts.tsm_ir import DefinitionGraph
from tests import test_tally_m1_registration as fixtures
from tests.test_tally_learning_runtime import task as runtime_task  # pytest fixture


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
        rel, _, _ = await self.publish(study, "L3")
        # Re-encode the actual publication in the historical learned format.
        legacy = rel.d.wire()
        legacy["program"]["rule"]["meaning"] = "MISLEADING V1"
        legacy["model"].update(description="MISLEADING V1", population="MISLEADING V1")
        rel.row.manifest = dict(rel.row.manifest, definition=legacy, format=graph.FORMAT)
        rel.row.fingerprint = digest(rel.row.manifest)
        await self.s.commit()
        self.assertIsNotNone(await access.authorize(self.s, self.actor, rel.row.id, historical=True))
        with self.assertRaises(Refusal) as archived:
            await access.authorize(self.s, self.actor, rel.row.id, purpose="explore")
        self.assertEqual(archived.exception.code, "assurance_required")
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

    async def approved(self, study, level, batch=None, continuity=None, *, reviewer=None, readers=None):
        uid = study["id"]
        period = Period(start="2026-01-01", end="2026-01-03" if level == "L2" else "2026-01-02")
        allow_empty_days = study.get("authorship") != "manual"
        packet = await registry.build_review_packet(self.s, self.actor, uid, registry.PacketRequest(
            variant_index=0, revision=study["revision"], period=period, batch=batch, allow_empty_days=allow_empty_days))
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
        self.assertEqual(receipt["verified_empty_days"], ["2026-01-02"] if level == "L2" else [])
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
            revision=3, request_id=new_id(), basis="Q", independent=level == "L3", index=0, continuity=continuity,
            readers=readers or []))
        approved = await api.draft_view(self.s, draft)
        self.assertTrue(approved["trust_label"].startswith(level))
        self.assertEqual(approved["rendered_definition"], packet.rendered_definition)
        definition = access.decode(draft.definition)
        preview = access.business_graph(definition, published=False)
        published = access.business_graph(definition, published=True)
        self.assertEqual(preview.assurance, published.assurance)
        self.assertEqual(preview.assurance, DefinitionGraph.model_validate(draft.definition).assurance)
        self.assertEqual(access.describe(definition)[0], packet.rendered_definition)
        policy = preview.assurance
        self.assertEqual((policy.minimum_publish_level, policy.enterprise_floor, policy.allow_empty_days),
                         (level, learn_signing.floor(), allow_empty_days))
        self.assertIn("发布门槛 " + level, packet.rendered_definition)
        self.assertIn("企业底线 " + policy.enterprise_floor, packet.rendered_definition)
        self.assertIn("允许已核实的空日" if allow_empty_days else "不允许空日", packet.rendered_definition)
        if level == "L3":
            self.assertFalse(policy.batch_controls)
            self.assertTrue(policy.roster.independent_attested)
            self.assertFalse(packet.recommended_roster.independent_attested)
            self.assertEqual(policy.roster.content_digest, packet.recommended_roster.content_digest)
            self.assertEqual(policy.roster.snapshot_id, packet.recommended_roster.snapshot_id)
            self.assertIn("独立清单", packet.rendered_definition)
        else:
            self.assertIsNone(policy.roster)
            control, = policy.batch_controls
            self.assertEqual(control.control_table, packet.recommended_roster.table)
            self.assertIn("按日控制总数", packet.rendered_definition)
        for step in ("model", "binding"):
            await governance.review(self.s, reviewer or self.actor, draft.id, step=step, reason="Confirmed",
                                    fingerprint=draft.fingerprint)
        await self.unrelated_upload()
        return draft, checked, period

    async def publish(self, study, level, batch=None, continuity=None, *, reviewer=None, readers=None):
        draft, checked, period = await self.approved(
            study, level, batch, continuity, reviewer=reviewer, readers=readers)
        rel = await governance.publish(self.s, reviewer or self.actor, draft.id)
        self.assertIsNotNone(await self.s.get(TallyRelease, rel.row.id))
        v2 = DefinitionGraph.model_validate(rel.row.manifest["definition"])
        self.assertEqual(v2.assurance.minimum_publish_level, level)
        self.assertTrue(rel.row.manifest["trust_label"].startswith(level))
        self.assertEqual(rel.row.manifest["trust_label"], access.publication_label(draft.definition))
        q = service.Request(release_id=rel.row.id, period=period, operations=["C01"])
        plan = await service.prepare(self.s, self.actor, q)
        public = records.public_plan(plan.plan, builder=False, definition=rel.d)["context"]["obligations"]
        self.assertEqual(public["rendered_definition"], (await api.draft_view(self.s, draft))["rendered_definition"])
        self.assertEqual(public["rendered_definition"], access.describe(v2)[0])
        self.assertEqual(public["trust_label"], rel.row.manifest["trust_label"])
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

    async def live(self, *, quote="αβ"):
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
        proposal["variants"] = [dict(meaning="MISLEADING", quote=quote, population=None,
                                    left=dict(op="sum", field=measure, where=dict(field="status", op="eq",
                                                                                values=[value])), right=None)
                                for measure, value in [("revenue", "paid"), ("cost", "refunded")]]
        self.live_proposal = proposal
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
        first, batch = await self.live()
        await self.publish(first, "L2", batch)
        with self.transport(self.live_proposal):
            study = await learning.begin(self.s, self.actor, self.request())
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
        self.assertEqual(row.revision, 3)
        await self.assert_revoked(self.s, study["id"], 3, "consequence_changed")

    async def assert_revoked(self, s, uid, revision, reason):
        task = await learning.study(s, self.actor, uid, revision)
        current = learning.view(task)
        self.assertFalse(task.in_flight)
        self.assertIsNone(task.live_signature)
        self.assertEqual(task.learning_gap, reason)
        self.assertFalse(current["progress"]["can_submit"])
        self.assertTrue(current["progress"]["registration"]["re_review_required"])
        reg = task.registration
        self.assertEqual((reg.status, reg.sealed_trial_id, reg.re_review_required), ("pending_trial", None, True))
        obligations = list(await s.scalars(select(TallyObligation).where(TallyObligation.registration_id == reg.id)))
        self.assertTrue(obligations)
        self.assertTrue(all(o.status == "pending" and o.evidence_refs == [] and o.revision == revision
                            for o in obligations))
        action = await s.get(TallyLearningAction, current["resources"]["action"], populate_existing=True)
        self.assertEqual((action.status, action.revision, action.kind), ("saved", revision, "trial"))
        journal = list(await s.scalars(select(TallyLearningEvent).where(
            TallyLearningEvent.study_id == uid).order_by(TallyLearningEvent.revision)))
        self.assertEqual([e.revision for e in journal], list(range(1, revision + 1)))
        self.assertEqual(journal[-1].action_id, action.id)
        return current

    async def test_changed_active_retrial_commits_revocation_before_409(self):
        first, batch = await self.live()
        original, baseline, rid = await self.publish(first, "L2", batch)
        self.assertEqual(baseline["trial"]["feedback"]["results"][0]["value"], "7")
        with self.transport(self.live_proposal):
            study = await learning.begin(self.s, self.actor, self.request())
        uid = study["id"]
        draft, checked, period = await self.approved(study, "L2", batch)
        self.assertEqual(checked["trial"]["feedback"]["results"][0]["value"], "7")
        old_id = checked["progress"]["registration"]["receipt"]["registration_id"]

        def decision(revision):
            return trials.Decision(revision=revision, request_id=new_id(), basis="Q", independent=False, index=0)

        waiting = await trials.decide(self.s, self.actor, uid, decision(3))
        pending_id, fingerprint, approved_id = waiting.id, waiting.fingerprint, draft.id
        request = service.Request(release_id=original.row.id, period=period, operations=["C01"])
        before = await service.prepare(self.s, self.actor, request)
        with closing(sqlite3.connect(settings.data_dir / "events.sqlite")) as conn, conn:
            conn.execute("UPDATE sales SET revenue=42 WHERE d='2026-01-01' AND k='a'")
        retry = trials.Trial(revision=3, request_id=new_id())
        for target, body in ((uid, retry), (first["id"], trials.Trial(revision=3, request_id=new_id()))):
            with self.assertRaises(Refusal) as changed:
                await trials.trial(self.s, self.actor, target, body)
            self.assertEqual((changed.exception.code, changed.exception.status), ("consequence_changed", 409))
            self.assertEqual(changed.exception.details["revision"], 4)
            await self.s.rollback()  # Simulate the outer HTTP exception handler.

        async with async_sessionmaker(self.s.bind, expire_on_commit=False)() as fresh:
            for target in (uid, first["id"]):
                revoked = await self.assert_revoked(fresh, target, 4, "consequence_changed")
                self.assertEqual(revoked["trial"]["feedback"]["results"][0]["value"], "42")
            with self.assertRaises(Refusal) as repeated:
                await trials.trial(fresh, self.actor, uid, retry)
            self.assertEqual(repeated.exception.code, "consequence_changed")
            with self.assertRaises(Refusal) as refused:
                await trials.decide(fresh, self.actor, uid, decision(4))
            self.assertEqual(refused.exception.code, "pending_knowledge")
            for step in ("model", "binding"):
                with self.assertRaises(Refusal) as stale:
                    await governance.review(fresh, self.actor, pending_id, step=step, reason="Q",
                                            fingerprint=fingerprint)
                self.assertEqual(stale.exception.code, "stale_learning")
            with self.assertRaises(Refusal) as stale:
                await governance.publish(fresh, self.actor, approved_id)
            self.assertEqual(stale.exception.code, "stale_learning")
            with self.assertRaises(Refusal) as blocked:
                await service.prepare(fresh, self.actor, request)
            self.assertEqual(blocked.exception.code, "registration_revoked")
            with self.assertRaises(Refusal) as stale_plan:
                await service.execute(fresh, self.actor, request, plan_id=before.plan["plan_id"], key=new_id())
            self.assertEqual(stale_plan.exception.code, "registration_revoked")
            self.assertTrue((await service.verify(fresh, self.actor, rid))["verified"])
            packet = await registry.build_review_packet(fresh, self.actor, uid, registry.PacketRequest(
                revision=4, variant_index=0, batch=batch, period=period))
            renewed = await registry.register_v2(fresh, self.actor, command(packet))
            self.assertFalse(renewed["progress"]["can_submit"])
            sealed = await trials.trial(fresh, self.actor, uid, trials.Trial(revision=5, request_id=new_id()))
            self.assertTrue(sealed["progress"]["can_submit"])
            self.assertEqual(sealed["trial"]["feedback"]["results"][0]["value"], "42")
            self.assertNotEqual(sealed["progress"]["registration"]["receipt"]["registration_id"], old_id)
            new = await trials.decide(fresh, self.actor, uid, decision(6))
            for step in ("model", "binding"):
                await governance.review(fresh, self.actor, new.id, step=step, reason="Q", fingerprint=new.fingerprint)
            release = await governance.publish(fresh, self.actor, new.id)
            query = service.Request(release_id=release.row.id, period=period, operations=["C01"])
            plan = await service.prepare(fresh, self.actor, query)
            record = await service.execute(fresh, self.actor, query, plan_id=plan.plan["plan_id"], key=new_id())
            observation, = (await records.present(fresh, self.actor, record))["observations"].values()
            self.assertEqual(observation["parent"]["value"], "42")

    async def test_unbound_inventory_revokes_prior_seal(self):
        from app.tally.host import learn_inventory

        study = await self.start()
        await self.publish(study, "L3")
        audit = learn_inventory.audit

        def missing_column(uid, state, signed):
            return dict(audit(uid, state, signed), unproved_columns=1)

        with patch.object(learn_inventory, "audit", missing_column):
            with self.assertRaises(Refusal) as error:
                await trials.trial(self.s, self.actor, study["id"], trials.Trial(revision=3, request_id=new_id()))
        self.assertEqual(error.exception.code, "unbound_evidence")
        await self.s.rollback()
        async with async_sessionmaker(self.s.bind, expire_on_commit=False)() as fresh:
            await self.assert_revoked(fresh, study["id"], 4, "unbound_evidence")

    async def test_changed_obligation_evidence_is_not_repaired_by_retrial(self):
        study = await self.start()
        await self.publish(study, "L3")
        row = await self.s.scalar(select(TallyObligation).where(TallyObligation.claim_kind == "derived"))
        row.evidence_refs = ["unrelated-receipt"]
        await self.s.commit()
        with self.assertRaises(Refusal) as error:
            await trials.trial(self.s, self.actor, study["id"], trials.Trial(revision=3, request_id=new_id()))
        self.assertEqual(error.exception.code, "obligation_changed")
        await self.s.rollback()
        async with async_sessionmaker(self.s.bind, expire_on_commit=False)() as fresh:
            await self.assert_revoked(fresh, study["id"], 4, "obligation_changed")

    async def test_new_discrepancy_exceeding_packet_limit_revokes_active_seal(self):
        materials = "\n\n".join(["αβ"] + [f"补充事项 {i}" for i in range(32)])
        typed = learning.validate_proposal(fixtures.proposed(), self.state["tables"], materials)
        study = await api.start_manual_study(self.s, self.actor, learning.ManualStudy(
            sources=self.choices, zone="UTC", materials=materials, proposal=typed["proposal"]))
        _, checked, _ = await self.publish(study, "L3")
        report = dict(source="ledger", version="v1", position="A1", period=checked["trial"]["feedback"]["period"],
                      unit="u", value="999")
        await trials.trial(self.s, self.actor, study["id"], trials.Trial(
            revision=3, request_id=new_id(), reported=report))
        await self.s.rollback()
        async with async_sessionmaker(self.s.bind, expire_on_commit=False)() as fresh:
            await self.assert_revoked(fresh, study["id"], 4, "exception_limit")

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

    async def start(self):
        with self.transport(fixtures.proposed()):
            return await learning.begin(self.s, self.actor, self.request())

    async def test_approval_bound_to_source_snapshot(self):
        await self.publish(await self.start(), "L3")
        study = await self.start()
        draft, _, _ = await self.approved(study, "L3")
        await self.s.execute(update(SourceSnapshot).where(
            SourceSnapshot.id == study["tables"]["T1"]["snapshot_id"]).values(db_sha256="0" * 64))
        with self.assertRaises(Refusal) as stale:
            await governance.publish(self.s, self.actor, draft.id)
        self.assertIn(stale.exception.code, ("stale_learning", "approval_drift", "snapshot_expired"))
        self.assertIsNone(await self.s.scalar(select(TallyRelease).where(TallyRelease.draft_id == draft.id)))

    async def test_no_manual_bypass_or_unlabelled_publication(self):
        from copy import deepcopy
        from app.tally.tsm.binding import Definition
        with patch.dict("os.environ", {"AGENTLAB_TALLY_ENTERPRISE_FLOOR": "L3"}):
            typed = learning.validate_proposal(fixtures.proposed(), self.state["tables"], self.state["materials"])
            authored = await api.start_manual_study(self.s, self.actor, learning.ManualStudy(
                sources=self.choices, zone="UTC", materials=self.state["materials"], proposal=typed["proposal"]))
            self.assertEqual(authored["authorship"], "manual")
            rel, _, _ = await self.publish(authored, "L3")
            study = await self.start()
            d = graph.compile_rule(await learning.study(self.s, self.actor, study["id"]), 0, "owner")
            manual = Definition.model_validate(dict(model=d.model.wire(), binding=d.binding.wire()))
            draft = await governance.submit(self.s, manual, self.actor, expected=None)
            for step in ("model", "binding"):
                await governance.review(self.s, self.actor, draft.id, step=step, reason="核对通过",
                                        fingerprint=draft.fingerprint)
            with self.assertRaises(Refusal) as blocked:
                await governance.publish(self.s, self.actor, draft.id)
            self.assertEqual(blocked.exception.code, "assurance_required")
            self.assertIsNone(await self.s.scalar(select(TallyRelease).where(TallyRelease.draft_id == draft.id)))
            for label in ("", "  ", "L2"):
                data = deepcopy(rel.row.manifest["definition"])
                data["provenance"]["evidence"]["trust_label"] = label
                with self.assertRaises(Refusal) as missing:
                    access.publication_label(data)
                self.assertEqual(missing.exception.code, "trust_label")

    async def test_floor_raised_after_l2_approval(self):
        first, batch = await self.live()
        await self.publish(first, "L2", batch)
        with self.transport(self.live_proposal):
            study = await learning.begin(self.s, self.actor, self.request())
        draft, _, _ = await self.approved(study, "L2", batch)
        with patch.dict("os.environ", {"AGENTLAB_TALLY_ENTERPRISE_FLOOR": "L3"}):
            with self.assertRaises(Refusal) as blocked:
                await governance.publish(self.s, self.actor, draft.id)
        self.assertEqual(blocked.exception.code, "assurance_floor")
        self.assertIsNone(await self.s.scalar(select(TallyRelease).where(TallyRelease.draft_id == draft.id)))

    async def test_roster_range_alone_never_proves_empty_days(self):
        self.choices = []
        for name, header in (("facts", "d,k"), ("roster", "day,id")):
            src = DataSource(id=new_id(), name=name, kind="sqlite", readonly=True, origin="upload")
            content = (header + "\n2026-01-01,a\n2026-01-03,b\n").encode()
            await table_versions.publish_upload(self.s, src, content, name + ".csv")
            await self.s.refresh(src)
            self.choices.append(learning.Source(source_id=src.id, table=next(iter(src.schema_cache["tables"]))))
        rel, _, _ = await self.publish(await self.start(), "L3")

        async def read(period):
            request = service.Request(release_id=rel.row.id, operations=["C01"], period=period)
            plan = await service.prepare(self.s, self.actor, request)
            rid = await service.execute(self.s, self.actor, request, plan_id=plan.plan["plan_id"], key=new_id())
            return await records.present(self.s, self.actor, rid)

        with self.assertRaises(Refusal) as gap:
            await read(Period(start="2026-01-02", end="2026-01-03"))
        self.assertEqual(gap.exception.code, "population_gap")
        self.assertEqual(gap.exception.details["missing_days"], ["2026-01-02"])
        self.assertEqual(gap.exception.details["verified_empty_days"], [])
        self.assertTrue(gap.exception.details["action_id"])
        outside = Period(start="2035-01-17", end="2035-01-18")
        with self.assertRaises(Refusal) as denied:
            await read(outside)
        self.assertEqual(denied.exception.code, "population_gap")
        self.assertEqual(denied.exception.details["missing_days"], ["2035-01-17"])
        self.assertEqual(denied.exception.details["verified_empty_days"], [])
        fresh = await self.start()
        with self.assertRaises(Refusal) as blocked:
            await registry.build_review_packet(self.s, self.actor, fresh["id"],
                registry.PacketRequest(revision=1, variant_index=0, period=outside))
        self.assertEqual(blocked.exception.code, "population_gap")
        self.assertEqual(blocked.exception.details, dict(missing_days=["2035-01-17"], verified_empty_days=[]))

    async def test_new_discrepancy_requires_new_review_before_activation(self):
        await self.publish(await self.start(), "L3")
        fresh = await self.start()
        uid = fresh["id"]
        agreement = await fixtures.review_command(self.s, self.actor, fresh)
        await registry.register_v2(self.s, self.actor, agreement)
        reported = dict(source="ledger", version="v1", position="A1", period=agreement.period, unit="u", value="999")
        observed = await trials.trial(self.s, self.actor, uid,
                                      trials.Trial(revision=2, request_id=new_id(), reported=reported))
        self.assertEqual(observed["trial"]["feedback"]["results"][0]["value"], "2")
        self.assertEqual(observed["reconciliation"]["status"], "different")
        self.assertFalse(observed["progress"]["can_submit"])
        self.assertTrue(observed["progress"]["registration"]["re_review_required"])
        row = await self.s.scalar(select(TallyRegistration).where(TallyRegistration.study_id == uid))
        self.assertEqual((row.status, row.sealed_trial_id, row.re_review_required), ("pending_trial", None, True))
        with self.assertRaises(Refusal):
            await trials.decide(self.s, self.actor, uid, trials.Decision(
                revision=3, request_id=new_id(), basis="Q", independent=True, index=0))
        with self.assertRaises(Refusal) as blocked:
            await trials.trial(self.s, self.actor, uid, trials.Trial(
                revision=3, request_id=new_id(), reported=dict(reported, value="2")))
        self.assertEqual(blocked.exception.code, "exception_coverage")
        packet = await registry.build_review_packet(self.s, self.actor, uid, registry.PacketRequest(
            revision=3, variant_index=0, period=agreement.period))
        self.assertTrue(any(e.kind == "domain_anomaly" and "999" in e.summary and "2" in e.summary
                            for e in packet.exceptions))
        self.assertEqual(len(packet.exceptions), len(agreement.exception_dispositions) + 1)
        renewed = await registry.register_v2(self.s, self.actor, command(packet))
        self.assertFalse(renewed["progress"]["can_submit"])
        checked = await trials.trial(self.s, self.actor, uid, trials.Trial(revision=4, request_id=new_id()))
        self.assertTrue(checked["progress"]["can_submit"])
        await self.s.refresh(row)
        self.assertEqual(row.status, "superseded")
        # A different value requires a new decision even after a successful seal.
        changed = await trials.trial(self.s, self.actor, uid, trials.Trial(
            revision=5, request_id=new_id(), reported=dict(reported, value="998")))
        self.assertFalse(changed["progress"]["can_submit"])
        self.assertTrue(changed["progress"]["registration"]["re_review_required"])
        await self.assert_revoked(self.s, uid, 6, "exception_coverage")
        decision = changed["progress"]["registration"]
        withdrawn = await learning.respond(self.s, self.actor, uid, learning.Continue(
            revision=changed["revision"], request_id=new_id(), issue_id=decision["issue_id"],
            selection=dict(action="withdraw", version=decision["version"],
                           registration_id=decision["receipt"]["registration_id"])))
        self.assertEqual(withdrawn["progress"]["registration"]["actions"], ["register"])

    async def test_grant_revocation_is_permanent_and_scoped(self):
        await self.publish(await self.start(), "L3")
        item = await self.start()
        uid = self.actor.user_id
        state = (await learning.study(self.s, self.actor, item["id"])).state
        old = await fixtures.review_command(self.s, self.actor, item)

        async def current():
            return await learn_signing.scoped_authority(self.s, self.actor, state)

        first = await current()
        await self.s.execute(update(User).where(User.id == uid).values(display_name="new label"))
        self.s.add(AuditEvent(action="user.update", subject_kind="user", subject_id=uid))
        await self.s.commit()
        self.assertEqual(first, await current())
        for role in ("user", "admin"):
            await self.s.execute(update(User).where(User.id == uid).values(role=role))
            await self.s.commit()
        second = await current()
        self.assertEqual(second.grant_generation, first.grant_generation + 2)
        self.assertNotEqual(first.digest, second.digest)
        with self.assertRaises(Refusal) as revoked:
            await registry.register_v2(self.s, self.actor, old)
        self.assertEqual(revoked.exception.code, "packet_changed")
        group = Group(name="test-grant")
        self.s.add(group)
        await self.s.flush()
        self.s.add(GroupMember(group_id=group.id, user_id=uid))
        await self.s.commit()
        await self.s.execute(delete(GroupMember).where(GroupMember.user_id == uid))
        await self.s.commit()
        third = await current()
        self.assertEqual(third.grant_generation, second.grant_generation + 2)
        self.assertNotEqual(second.digest, third.digest)

    async def test_reader_gets_only_logical_plan_and_obligations(self):
        reader = User(username="reader", kind="person", role="user")
        self.s.add(reader)
        await self.s.commit()
        person = await access.resolve_person(self.s, uid=reader.id)
        self.state["materials"] = "revenue status paid"
        study, batch = await self.live(quote=self.state["materials"])
        rel, _, _ = await self.publish(study, "L2", batch, readers=[reader.username])
        request = service.Request(release_id=rel.row.id, operations=["C01"],
                                  period=Period(start="2026-01-01", end="2026-01-02"))
        full = await api.plan(request, self.s, self.actor)
        self.assertIn("revenue", full["context"]["obligations"]["types"])
        self.assertEqual(access.descriptor(rel, self.actor)["basis"], self.state["materials"])
        plan = await api.plan(request, self.s, person)
        rid = await service.execute(self.s, person, request, plan_id=plan["plan_id"], key=new_id())
        result = await records.present(self.s, person, rid)
        self.assertTrue((await service.verify(self.s, person, rid))["verified"])
        self.assertNotIn(self.state["materials"], json.dumps(result, ensure_ascii=False))
        for data in (plan, result):
            public = (data.get("plan") or data)["context"]["obligations"]
            self.assertIn("收入", public["rendered_definition"])
            self.assertIn("已支付", public["rendered_definition"])
            for raw in ("revenue", "status", "paid"):
                self.assertNotIn(raw, json.dumps(public, ensure_ascii=False))
                self.assertNotIn('"' + raw + '"', json.dumps(data, ensure_ascii=False).replace('"status":', ''))

    async def test_bulk_obligations_reject_blank_or_nontext_evidence(self):
        await self.publish(await self.start(), "L3")
        for kind in ("factual", "derived"):
            row = await self.s.scalar(select(TallyObligation).where(TallyObligation.claim_kind == kind))
            valid = dict(study_id=row.study_id, revision=row.revision, control_key=new_id(), claim_kind=kind,
                         status="satisfied", evidence_refs=["known"])
            await self.s.execute(insert(TallyObligation).values(**valid))
            for refs in ([], [""], [" "], ["\t\n"], ["\u3000"], ["known", " "], [None], [0], {}):
                with self.subTest(kind=kind, refs=refs):
                    with self.assertRaises(IntegrityError):
                        async with self.s.begin_nested():
                            await self.s.execute(insert(TallyObligation).values(**dict(valid, evidence_refs=refs)))
                    with self.assertRaises(IntegrityError):
                        async with self.s.begin_nested():
                            await self.s.execute(update(TallyObligation).where(
                                TallyObligation.id == row.id).values(evidence_refs=refs))


@pytest.mark.parametrize("postgres", [False, True])
def test_metering_socket_guard_only_allows_the_configured_postgres_endpoint(monkeypatch, postgres):
    import socket
    from sqlalchemy.engine import make_url
    from tests.m6_metering import _guard_study_sockets

    connections = []
    monkeypatch.setattr(socket.socket, "connect", lambda _, address: connections.append(address))
    url = "postgresql+asyncpg://127.0.0.1:15432/test" if postgres else "sqlite+aiosqlite:///test"
    _guard_study_sockets(monkeypatch, make_url(url))
    db = ("127.0.0.1", 15432)
    with socket.socket() as sock:
        for address in (("127.0.0.1", 1234), ("127.0.0.2", 15432), ("203.0.113.1", 443)):
            with pytest.raises(pytest.fail.Exception, match="Unexpected connection"):
                sock.connect(address)
        if postgres:
            sock.connect(db)
        else:
            with pytest.raises(pytest.fail.Exception, match="Unexpected connection"):
                sock.connect(db)
    assert connections == ([db] if postgres else [])


@pytest.mark.asyncio
async def test_metering_reopens_normalized_events_without_inline_history(runtime_task, monkeypatch):
    from tests.m6_metering import manual_pair, reopen, runtime_pair, watch
    plan = dict(name="备选", unit="项", axes={}, fact=dict(table="T1", keys=["seq"], day="day"),
                roster=dict(table="T2", keys=["seq"], day="day"), question="是否仅计编号 9？", variants=[
                    dict(meaning="部分", quote="编号 9", left=dict(op="count"),
                         population=dict(field="seq", op="eq", values=[9])),
                    dict(meaning="全部", quote="所有记录", left=dict(op="count"))])
    calls = watch(monkeypatch)
    flow, view = await runtime_pair(runtime_task, plan, monkeypatch)
    initial = await reopen(flow, view, calls, reads=1, hits=0, queries=1, rows=6)
    days = initial.state["trial"]["feedback"]["period"]
    _, measured, pair = await manual_pair(flow, initial, calls, period=days, reads=2, hits=0,
                                          queries=2, rows=12)
    assert pair.results == measured.results
    async with flow.sessions() as s:
        row = await learning.study(s, flow.actor, view["id"])
        assert "learning_events" not in row.state
        assert "learning_events" not in json.loads(json.dumps(row.state))
        assert row.state["learning_events"] == pair.events
        assert not s.dirty
