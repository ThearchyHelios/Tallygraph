"""Production host, signed releases, real SQLite statements, sealed offline TAE replay."""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import httpx2
from fastapi import FastAPI
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api import tally as api
from app.core.config import settings
from app.data import table_versions, tally_readonly
from app.db.base import new_id, utcnow
from app.db.models import DataSource, User
from app.db.models_tally import TallyAction, TallyEvent, TallyObligation, TallyPin, TallyRecord, TallyRegistration
from app.tally.contracts import Period, Refusal, digest, number
from app.tally.host import access, actions, governance, learn_registration, learning, probing, records, revision, service, trials
from app.tally.tse import database, executor_v2, reader
from app.tally.v2_contracts import DefinitionGraph, DisplaySpec, ExecutionRequestV2
from tests import test_tally_m1_registration as fixtures
from tests.tally_sqlite_writer import crash_control, spilled_control


BASE = Period(start="2026-01-01", end="2026-01-02")
TARGET = Period(start="2026-01-02", end="2026-01-03")
REGION = access.logical_id("private_region")
CHANNEL = access.logical_id("private_channel")
BATCH = dict(table="T2", day="control_day", count="control_count")


def fact_rows():
    # Both regions have 50 units in P in each window. The eligible amounts
    # change from 10+20 to 20+30. Each of P, U and Q excludes different rows.
    for day, amounts in [("2026-01-01", (10, 20)), ("2026-01-02", (20, 30))]:
        for region, amount in zip(("EAST", "WEST"), amounts, strict=True):
            for i, (x, p, u, q) in enumerate([(amount, 1, 1, 1), (40 - amount, 1, 0, 1),
                                               (10, 1, 1, 0), (1000, 0, 1, 1)]):
                yield day, region + str(i), region, "shop", x, p, u, q


class UnifiedPipeline(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.Offline.asyncSetUp
    request = fixtures.Offline.request
    transport = fixtures.Offline.transport

    async def source(self, level, *, scale=False, gap=False):
        path = settings.data_dir / "orders.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE private_orders(private_day DATE, private_key TEXT, private_region TEXT,
                    private_channel TEXT, private_amount INTEGER, private_pool INTEGER,
                    private_eligible INTEGER, private_qualified INTEGER);
                CREATE TABLE private_totals(control_day DATE, control_count INTEGER);
                INSERT INTO private_totals VALUES ('2026-01-01',8), ('2026-01-02',8);
            """)
            db.executemany("INSERT INTO private_orders VALUES (?,?,?,?,?,?,?,?)", fact_rows())
            if gap:
                db.executescript("""
                    UPDATE private_orders SET private_day='2026-01-03' WHERE private_day='2026-01-02';
                    UPDATE private_totals SET control_count=0 WHERE control_day='2026-01-02';
                    INSERT INTO private_totals VALUES ('2026-01-03',8);
                """)
            if scale:
                # Present before registration. The reviewed day stays small.
                db.executescript("""
                    WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<500000)
                    INSERT INTO private_orders SELECT '2026-01-03', i,
                        CASE WHEN i%2=0 THEN 'EAST' ELSE 'WEST' END, 'shop', i, 1, 1, 1 FROM seq;
                    INSERT INTO private_totals VALUES ('2026-01-03',500000);
                """)
            schema = {name: {"columns": [dict(name=r[1], type=r[2]) for r in db.execute(
                f"PRAGMA table_info({name})")]} for name in ("private_orders", "private_totals")}
        src = DataSource(id=new_id(), name=new_id(), kind="sqlite", readonly=True, origin="manual",
                         database=str(path), schema_cache={"tables": schema})
        self.s.add(src)
        await self.s.commit()
        self.choices = [learning.Source(source_id=src.id, table=k) for k in schema]
        if level == "L3":
            roster = DataSource(id=new_id(), name=new_id(), kind="sqlite", readonly=True, origin="upload")
            content = "roster_day,roster_key\n" + "".join(f"{r[0]},{r[1]}\n" for r in fact_rows())
            if gap:
                content = content.replace("2026-01-02", "2026-01-03")
                self.choices.append(self.choices[1])
            self.roster_content = content
            await table_versions.publish_upload(self.s, roster, content.encode(), "independent.csv")
            await self.s.refresh(roster)
            self.choices[1] = learning.Source(source_id=roster.id, table=next(iter(roster.schema_cache["tables"])))

    async def publish(self, study, level, *, readers=(), continuity=None, period=BASE, **controls):
        uid = study["id"]
        packet = await learn_registration.build_review_packet(self.s, self.actor, uid, learn_registration.PacketRequest(
            revision=study["revision"], variant_index=0, period=period,
            **({"batch": BATCH} if level == "L2" else controls)))
        assert packet.achieved_assurance == level
        signed = await learn_registration.register_v2(self.s, self.actor, fixtures.packet_command(packet))
        registration = await self.s.scalar(select(TallyRegistration).where(TallyRegistration.study_id == uid))
        assert not signed["progress"]["can_submit"] and registration.status == "pending_trial"
        assert registration.sealed_trial_id is None
        checked = await trials.trial(self.s, self.actor, uid, trials.Trial(
            revision=signed["revision"], request_id=new_id()))
        await self.s.refresh(registration)
        assert checked["progress"]["can_submit"] and registration.status == "active"
        assert registration.sealed_trial_id == checked["resources"]["action"] != registration.action_id
        if level == "L3" and controls.get("batch"):
            proof = checked["trial"]["feedback"]["results"][0]["proof"]
            assert proof["assurance"]["verified_empty_days"] == ["2026-01-02"]
        assert {r["execution_id"] for r in checked["trial"]["receipts"]} == {registration.sealed_trial_id}
        draft = await trials.decide(self.s, self.actor, uid, trials.Decision(
            revision=checked["revision"], request_id=new_id(), basis="已核对业务日、金额及范围", index=0,
            independent=level == "L3", readers=list(readers), continuity=continuity))
        for step in ("model", "binding"):
            await governance.review(self.s, self.actor, draft.id, step=step, reason="已核对",
                                    fingerprint=draft.fingerprint)
        rel = await governance.publish(self.s, self.actor, draft.id)
        graph = DefinitionGraph.model_validate(rel.row.manifest["definition"])
        assert rel.row.manifest["format"] == graph.format == "tallygraph/2"
        assert graph.lifecycle == "published" and graph.assurance.minimum_publish_level == level
        return rel

    async def flagship(self, level, *, readers=()):
        await self.source(level)
        text = "计算总体中符合资格且达标的金额占比，按区域和渠道核对。"
        prop = dict(name="达标占比", unit="%", axes={"private_region": "区域", "private_channel": "渠道"},
                    fact=dict(table="T1", day="private_day", keys=["private_key"]),
                    roster=dict(table="T2", day="roster_day", keys=["roster_key"]) if level == "L3" else None,
                    variants=[dict(meaning="按金额核对", quote=text,
                                   population=dict(field="private_pool", op="eq", values=[1]),
                                   left=dict(op="sum", field="private_amount", where={"all": [
                                       dict(field="private_eligible", op="eq", values=[1]),
                                       dict(field="private_qualified", op="eq", values=[1])]}),
                                   right=dict(op="sum", field="private_amount"))])
        self.state["materials"] = text
        with self.transport(prop):
            study = await learning.begin(self.s, self.actor, self.request())
        assert study["resources"]["used"]["model_adopted"] == 2
        return await self.publish(study, level, readers=readers)

    async def api_client(self, actor):
        app = FastAPI()
        app.include_router(api.router)
        app.dependency_overrides[api.current_principal] = lambda: actor
        app.dependency_overrides[api.get_session] = lambda: self.s
        client = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test/api/tally/"))
        return app, client

    async def comparison(self, rel, level, actor):
        q = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION],
                               display=DisplaySpec(filters=[dict(dimension=REGION, members=["EAST"])], limit=1))
        app, client = await self.api_client(actor)

        async def post(path, body):
            response = await client.post("v2/" + path, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        statements = []

        def observe(conn, cursor, statement, params, context, many):
            statements.append(statement.upper())

        with patch.object(tally_readonly, "batch", side_effect=AssertionError("preview opened a business connection")):
            event.listen(self.s.bind.sync_engine, "before_cursor_execute", observe)
            try:
                plan = await post("plan", q.wire())
            finally:
                event.remove(self.s.bind.sync_engine, "before_cursor_execute", observe)
        assert statements and all(sql.lstrip().startswith("SELECT") and "FOR UPDATE" not in sql for sql in statements)
        assert plan["engine"] == "sql_pushdown" and plan["assurance"]["target_level"] == level
        assert plan["dimensions"][REGION] == "区域" and plan["source_pins"]
        body = dict(request=q.wire(), plan_id=plan["plan_id"], key=new_id())
        with patch.object(reader, "read", side_effect=AssertionError("legacy bounded read")):
            result = await post("execute", body)
        assert result["trust_label"] == result["assurance"]["trust_label"] == plan["trust_label"]
        assert result["trust_label"] == rel.row.manifest["trust_label"]
        assert result["assurance"]["achieved_level"] == level
        assert result["kind"] == "analysis_v2" and result["plan_id"] == plan["plan_id"]
        assert result["parent_operands"] == {"left": "50", "right": "100"}
        analysis = result["analysis"]
        assert analysis["status"] == "complete" and not analysis["missing"]
        assert all(c["state"] == "satisfied" and c["code"] != "membership_gap" for c in analysis["checks"])
        assert analysis["comparison"]["value"] == "20"
        view = analysis["views"]["C06"]
        assert view["check"] == "verified" and view["unassigned"] == "0" and view["total"] == "20"
        assert view["rows"] == result["displayed_rows"] and len(view["rows"]) == 1
        assert view["rows"][0]["members"] == ["EAST"] and view["rows"][0]["net"] == "10"
        assert view["hidden_count"] == 1 and result["hidden_net"] == view["hidden_net"] == "10"
        assert number(view["visible_net"]) + number(view["hidden_net"]) == number(view["delta"])
        assert result["claims"] == analysis["claims"]
        assert {c["kind"] for c in result["claims"]} == {"C01", "C02", "C04", "C06", "C07"}
        assert all(a["trust_label"] == result["trust_label"]
                   for claim in result["claims"] for a in claim["payload"]["assurance"].values())
        for obj in (plan, result):
            wire = json.dumps(obj, ensure_ascii=False)
            assert "private_" not in wire and "roster_key" not in wire and "control_count" not in wire
            assert "full_partitions" not in wire and "WEST" not in wire and "SELECT " not in wire
        row = await self.s.get(TallyRecord, result["id"])
        action = await self.s.get(TallyAction, row.action_id)
        assert action.state == "committed" and action.result_id == row.id and action.consumed["queries"] >= 6
        assert row.fingerprint == digest(row.body) and row.body["unified"]
        assert {e.kind for e in await self.s.scalars(select(TallyEvent).where(TallyEvent.subject_id == action.id))} >= {
            "reserved", "dispatched", "read_dispatched", "read_received", "committed"}
        for side, amount in [("target", "50"), ("reference", "30")]:
            receipt = row.body["results"][side]
            assert receipt["parent_operands"] == {"left": amount, "right": "100"}
            assert [r["members"] for r in receipt["full_partitions"]] == [["EAST"], ["WEST"]]
            assert receipt["replay_material"]["decision"]["row_limit_mode"] == "unbounded_pushdown"
            assert receipt["replay_material"]["parent_support"] == {"base": 6}
            assert receipt["replay_material"]["raw_counts"] == {"base": 8}
        async with async_sessionmaker(self.s.bind, expire_on_commit=False)() as fresh:
            app.dependency_overrides[api.get_session] = lambda: fresh
            with patch.object(executor_v2, "execute_request", side_effect=AssertionError("re-dispatch")), \
                    patch.object(tally_readonly, "batch", side_effect=AssertionError("replay opened source")):
                assert await post("execute", body) == result
                verified = await post(f"records/{result['id']}/verify", {})
                assert verified["verified"] and verified["trust_label"] == result["trust_label"]
        return q, result

    async def test_signed_l3_flagship_reader_and_joint_attribution(self):
        user = User(username="analyst", role="user", kind="person")
        self.s.add(user)
        await self.s.commit()
        actor = await access.resolve_person(self.s, uid=user.id)
        rel = await self.flagship("L3", readers=[user.username])
        q, result = await self.comparison(rel, "L3", actor)
        joint = q.model_copy(update={"groups": [REGION, CHANNEL], "display": None})
        full = await service.execute_v2(self.s, actor, joint, key=new_id())
        assert [r["net"] for r in full["displayed_rows"]] == ["10", "10"]
        assert full["analysis"]["views"]["C08"]["candidates"]
        assert (await service.verify_v2(self.s, actor, full["id"]))["verified"]
        with self.assertRaises(Refusal) as wrong_owner:
            await service.verify_v2(self.s, self.actor, result["id"])
        assert wrong_owner.exception.code == "record_unavailable"

    async def test_reader_grant_epoch_invalidates_the_preview_and_in_flight_dispatch(self):
        user = User(username="review-reader", role="user", kind="person")
        self.s.add(user)
        await self.s.commit()
        actor = await access.resolve_person(self.s, uid=user.id)
        rel = await self.flagship("L2", readers=[user.username])
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE)
        old = await service.plan_v2(self.s, actor, q)
        original = await service.execute_v2(self.s, actor, q, plan_id=old["plan_id"], key=new_id())

        async def toggle():
            for disabled in (True, False):
                await self.s.execute(update(User).where(User.id == actor.user_id).values(disabled=disabled))
                await self.s.commit()

        initial = await access.grant_generation(self.s, actor)
        await toggle()
        assert await access.grant_generation(self.s, actor) == initial + 2
        fresh = await service.plan_v2(self.s, actor, q)
        assert fresh["plan_id"] != old["plan_id"]
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("stale grant opened a source")):
            with self.assertRaises(Refusal) as stale:
                await service.execute_v2(self.s, actor, q, plan_id=old["plan_id"], key=new_id())
            assert stale.exception.code == "stale_plan"
            assert (await service.verify_v2(self.s, actor, original["id"]))["verified"]

        reserve = actions.reserve

        async def changed_after_reservation(*args, **kwargs):
            action = await reserve(*args, **kwargs)
            await toggle()
            return action

        with patch.object(actions, "reserve", changed_after_reservation), \
                patch.object(tally_readonly, "batch", side_effect=AssertionError("revoked grant opened a source")):
            with self.assertRaises(Refusal) as fenced:
                await service.execute_v2(self.s, actor, q, plan_id=fresh["plan_id"], key=new_id())
            assert fenced.exception.code == "stale_plan"

    async def check_withdrawal(self, level):
        rel = await self.flagship(level)
        q = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION])
        plan = await service.plan_v2(self.s, self.actor, q)
        original = await service.execute_v2(self.s, self.actor, q, key=new_id(), plan_id=plan["plan_id"])
        uid = rel.d.program.study
        task = await learning.study(self.s, self.actor, uid)
        decision = learning.view(task)["progress"]["registration"]
        rid = decision["receipt"]["registration_id"]
        await learning.respond(self.s, self.actor, uid, learning.Continue(
            revision=task.revision, request_id=new_id(), issue_id=decision["issue_id"],
            selection=dict(action="withdraw", version=decision["version"], registration_id=rid)))
        row = await self.s.get(TallyRegistration, rid, populate_existing=True)
        assert row.status == "withdrawn" and not row.re_review_required
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("withdrawn source was opened")):
            with self.assertRaises(Refusal) as preview:
                await service.plan_v2(self.s, self.actor, q)
            with self.assertRaises(Refusal) as execute:
                await service.execute_v2(self.s, self.actor, q, key=new_id(), plan_id=plan["plan_id"])
            assert preview.exception.code == execute.exception.code == "registration_revoked"
            assert (await service.verify_v2(self.s, self.actor, original["id"]))["verified"]

    async def test_withdrawn_l2_disallows_fresh_reads_only(self):
        await self.check_withdrawal("L2")

    async def test_withdrawn_l3_disallows_fresh_reads_only(self):
        await self.check_withdrawal("L3")

    async def test_final_guard_rechecks_every_obligation(self):
        rel = await self.flagship("L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE)
        original = await service.execute_v2(self.s, self.actor, q, key=new_id())
        rid = rel.d.program.evidence["registration"]["id"]
        proof_id = await self.s.scalar(select(TallyObligation.id).where(TallyObligation.registration_id == rid))
        guard = actions.Dispatch.guard

        async def revoke(work):
            if work.result:
                await self.s.execute(update(TallyObligation).where(TallyObligation.id == proof_id).values(status="violated"))
            await guard(work)

        with patch.object(actions.Dispatch, "guard", revoke):
            with self.assertRaises(Refusal) as late:
                await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert late.exception.code == "obligation_changed"
        failed = await self.s.get(TallyAction, late.exception.details["action_id"])
        assert failed.state == "failed" and not failed.result_id and failed.consumed["queries"] > 0
        await self.s.execute(update(TallyObligation).where(TallyObligation.id == proof_id).values(status="pending"))
        await self.s.commit()
        with self.assertRaises(Refusal) as blocked:
            await service.plan_v2(self.s, self.actor, q)
        assert blocked.exception.code == "obligation_changed"
        assert (await service.verify_v2(self.s, self.actor, original["id"]))["verified"]

    async def test_offline_replay_rejects_resealed_changes_to_either_execution_receipt(self):
        rel = await self.flagship("L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION])
        original = await service.execute_v2(self.s, self.actor, q, key=new_id())
        row = await self.s.get(TallyRecord, original["id"])
        sealed = row.body
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("offline replay read a source")):
            assert (await service.verify_v2(self.s, self.actor, row.id))["verified"]
            for side in ("target", "reference"):
                for path, value in (
                    (("replay_material", "queries", 0, "statement_digest"), "0" * 64),
                    (("replay_material", "queries", 0, "source_id"), "another-source"),
                    (("replay_material", "raw_counts", "base"), 0),
                    (("replay_material", "aggregate_rows"), 9876),
                    (("replay_material", "source_pins"), {}),
                    (("assurance", "control_digest"), "0" * 64),
                    (("parent_total",), "9876"), (("full_partitions",), []),
                ):
                    with self.subTest(side=side, changed=path):
                        altered = deepcopy(sealed)
                        field = altered["results"][side]
                        for part in path[:-1]:
                            field = field[part]
                        field[path[-1]] = value
                        await self.s.execute(update(TallyRecord).where(TallyRecord.id == row.id).values(
                            body=altered, fingerprint=digest(altered)))
                        with self.assertRaises(Refusal) as changed:
                            await service.verify_v2(self.s, self.actor, row.id)
                        assert changed.exception.code in {"receipt_gap", "action_mismatch"}
            await self.s.execute(update(TallyRecord).where(TallyRecord.id == row.id).values(
                body=sealed, fingerprint=digest(sealed)))
            assert (await service.verify_v2(self.s, self.actor, row.id))["verified"]
            receipt = await self.s.scalar(select(TallyEvent).where(
                TallyEvent.subject_id == row.action_id, TallyEvent.kind == "read_received"))
            await self.s.execute(update(TallyEvent).where(TallyEvent.id == receipt.id).values(
                details=dict(receipt.details, sequence=999)))
            with self.assertRaises(Refusal) as changed:
                await service.verify_v2(self.s, self.actor, row.id)
            assert changed.exception.code == "receipt_gap"
            with self.assertRaises(Refusal) as probe:
                await probing.inspect(self.s, self.actor, row.id)
            assert probe.exception.code == "receipt_gap"

    async def test_private_identifiers_are_not_units_names_or_public_vocabulary(self):
        rel = await self.flagship("L2")
        checked = await service.execute_v2(self.s, self.actor, ExecutionRequestV2(
            release_id=rel.row.id, period=BASE), key=new_id())
        assert (await service.verify_v2(self.s, self.actor, checked["id"]))["verified"]
        text = "按区域核对发生金额。"
        proposal = dict(name="发生金额", unit="元", axes={"private_region": "区域"},
                        fact=dict(table="T1", day="private_day", keys=["private_key"]),
                        variants=[dict(meaning=text, quote=text, left=dict(op="sum", field="private_amount"))])
        for change in (dict(unit="private_amount"), dict(axes={"private_region": "private_channel"}),
                       dict(name="private_totals"), dict(unit="CONTROL_COUNT"), dict(name="总计 private_orders")):
            with self.subTest(change=change):
                study = await learning.begin_manual(self.s, self.actor, learning.ManualStudy(
                    sources=self.choices, zone="UTC", materials=text, proposal={**proposal, **change}))
                with self.assertRaises(Refusal) as collision:
                    await learn_registration.build_review_packet(self.s, self.actor, study["id"],
                        learn_registration.PacketRequest(revision=1, variant_index=0, period=BASE, batch=BATCH))
                assert collision.exception.code == "private_label"
        for change in ("aliases", "display_name", "codebook", "unit"):
            with self.subTest(field=change):
                graph = DefinitionGraph.model_validate(rel.row.manifest["definition"])
                if change == "aliases":
                    graph.aliases = ["private_orders"]
                elif change == "unit":
                    graph.unit = "private_amount"
                else:
                    setattr(graph.glossary.terms[REGION], change,
                            {"EAST": "control_day"} if change == "codebook" else "private_channel")
                with self.assertRaises(Refusal) as publication:
                    access.publication_label(graph.wire())
                with self.assertRaises(Refusal) as render:
                    access.describe(graph)
                assert publication.exception.code == render.exception.code == "private_label"
        row = await self.s.get(TallyRecord, checked["id"])
        altered = deepcopy(row.body)
        altered["analysis"]["claims"][0]["payload"]["unit"] = "control_day"
        await self.s.execute(update(TallyRecord).where(TallyRecord.id == row.id).values(
            body=altered, fingerprint=digest(altered)))
        with self.assertRaises(Refusal) as public:
            await records.present(self.s, self.actor, row.id)
        assert public.exception.code == "private_label"

    async def test_masked_columns_stay_private_even_outside_the_model_catalog(self):
        rel = await self.flagship("L2")
        await self.comparison(rel, "L2", self.actor)
        source = await self.s.get(DataSource, self.choices[0].source_id)
        source.options = {"mask_columns": ["private_channel"]}
        await self.s.commit()
        text = "按区域核对发生金额。"
        proposal = dict(name="发生金额", unit="元", axes={"private_region": "private_channel"},
                        fact=dict(table="T1", day="private_day", keys=["private_key"]),
                        variants=[dict(meaning=text, quote=text, left=dict(op="sum", field="private_amount"))])
        study = await learning.begin_manual(self.s, self.actor, learning.ManualStudy(
            sources=self.choices, zone="UTC", materials=text, proposal=proposal))
        task = await learning.study(self.s, self.actor, study["id"])
        assert "private_channel" not in task.state["tables"]["T1"]["columns"]
        with self.assertRaises(Refusal) as collision:
            await learn_registration.build_review_packet(self.s, self.actor, study["id"],
                learn_registration.PacketRequest(revision=1, variant_index=0, period=BASE, batch=BATCH))
        assert collision.exception.code == "private_label"

    async def sales_studies(self, *, daily=None, direct=False):
        fact, totals, alias = (settings.data_dir / f"{name}.sqlite" for name in ("fact", "totals", "alias"))
        for path in (fact, totals):
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE sales(control_day DATE, order_key TEXT, amount INTEGER, control_count INTEGER);
                    INSERT INTO sales VALUES ('2026-01-01','A',7,1);
                """)
                schema = {"sales": {"columns": [dict(name=r[1], type=r[2])
                                                for r in db.execute("PRAGMA table_info(sales)")]}}

        def point_to(path):
            alias.unlink(missing_ok=True)
            alias.symlink_to(path)

        if daily:
            with closing(sqlite3.connect(fact)) as db, db:
                db.executescript(f"""
                    CREATE TABLE {daily}(control_day DATE, order_key TEXT, amount INTEGER, control_count INTEGER);
                    INSERT INTO {daily} VALUES ('2026-01-01','A',7,1);
                """)
            schema[daily] = schema["sales"]
        point_to(fact if daily else totals)
        control = totals if direct else alias
        sources = [DataSource(id=new_id(), name=new_id(), kind="sqlite", readonly=True, origin="manual",
                              database=str(path), schema_cache={"tables": schema}) for path in (fact, control)]
        self.s.add_all(sources)
        await self.s.commit()
        choices = [learning.Source(source_id=sources[0].id, table="sales"),
                   learning.Source(source_id=sources[1].id, table=daily or "sales")]
        text = "按业务日汇总发生金额。"
        prop = dict(name="发生金额", unit="元", axes={}, fact=dict(table="T1", day="control_day", keys=["order_key"]),
                    variants=[dict(meaning=text, quote=text, left=dict(op="sum", field="amount"))])

        async def begin():
            return await learning.begin_manual(self.s, self.actor, learning.ManualStudy(
                sources=choices, zone="UTC", materials=text, proposal=prop))

        request = learn_registration.PacketRequest(revision=1, variant_index=0, period=BASE, batch=BATCH)
        return begin, request, fact, totals, alias, point_to

    async def test_dated_control_identity_rechecked_at_packet_registration_trial_and_execution(self):
        begin, request, fact, totals, _, point_to = await self.sales_studies()
        uid = (await begin())["id"]
        packet = await learn_registration.build_review_packet(self.s, self.actor, uid, request)
        cmd = fixtures.packet_command(packet)
        point_to(fact)
        with self.assertRaises(Refusal) as denied:
            await learn_registration.build_review_packet(self.s, self.actor, uid, request)
        assert denied.exception.code == "control_scope"
        with self.assertRaises(Refusal) as denied:
            await learn_registration.register_v2(self.s, self.actor, cmd)
        assert denied.exception.code == "control_scope"
        point_to(totals)
        packet = await learn_registration.build_review_packet(self.s, self.actor, uid, request)
        signed = await learn_registration.register_v2(self.s, self.actor, fixtures.packet_command(packet))
        point_to(fact)
        with self.assertRaises(Refusal) as denied:
            await trials.trial(self.s, self.actor, uid, trials.Trial(revision=signed["revision"], request_id=new_id()))
        assert denied.exception.code == "control_scope"
        point_to(totals)
        rel = await self.publish(await begin(), "L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE)
        plan = await service.plan_v2(self.s, self.actor, q)
        record = await service.execute_v2(self.s, self.actor, q, plan_id=plan["plan_id"], key=new_id())
        assert record["parent_total"] == "7"
        point_to(fact)
        with self.assertRaises(Refusal) as denied:
            await service.execute_v2(self.s, self.actor, q, plan_id=plan["plan_id"], key=new_id())
        assert denied.exception.code == "invalid_control"
        assert (await service.verify_v2(self.s, self.actor, record["id"]))["verified"]

    async def check_control_view(self, name):
        begin, request, fact, _, _, _ = await self.sales_studies(daily=name)
        rel = await self.publish(await begin(), "L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE)
        valid = await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert valid["parent_total"] == "7"
        uid = (await begin())["id"]
        packet = await learn_registration.build_review_packet(self.s, self.actor, uid, request)
        # Preserve names, columns and the catalog cache. Inspect the actual
        # relation on every checked transaction, including after preview.
        with closing(sqlite3.connect(fact)) as db, db:
            db.execute(f"DROP TABLE {name}")
            db.execute("CREATE VIEW daily AS SELECT * FROM sales")
            if name == "daily2":
                db.execute("CREATE VIEW daily2 AS SELECT * FROM daily")
        with self.assertRaises(Refusal) as review:
            await learn_registration.build_review_packet(self.s, self.actor, uid, request)
        with self.assertRaises(Refusal) as register:
            await learn_registration.register_v2(self.s, self.actor, fixtures.packet_command(packet))
        with self.assertRaises(Refusal) as execute:
            await service.execute_v2(self.s, self.actor, q, plan_id=valid["plan_id"], key=new_id())
        assert review.exception.code == register.exception.code == execute.exception.code == "invalid_control"
        assert (await service.verify_v2(self.s, self.actor, valid["id"]))["verified"]

    async def test_direct_control_view_cannot_certify_the_fact(self):
        await self.check_control_view("daily")

    async def test_nested_control_view_cannot_certify_the_fact(self):
        await self.check_control_view("daily2")

    async def test_sqlite_control_path_restored_after_connect_cannot_certify_the_fact(self):
        begin, request, fact, totals, alias, point_to = await self.sales_studies()
        rel = await self.publish(await begin(), "L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE)
        plan = await service.plan_v2(self.s, self.actor, q)
        uid = (await begin())["id"]
        with closing(sqlite3.connect(totals)) as db, db:
            db.execute("UPDATE sales SET control_count=99")
        compare = database.same_relation
        opened = []

        async def restore(left, lt, right, rt):
            assert alias.samefile(fact)
            opened.append((left.file_identity, right.file_identity))
            replacement = alias.with_suffix(".restore")
            replacement.symlink_to(totals)
            replacement.replace(alias)
            assert alias.samefile(totals) and not alias.samefile(fact)
            return await compare(left, lt, right, rt)

        with patch.object(database, "same_relation", restore):
            point_to(fact)
            with self.assertRaises(Refusal) as review:
                await learn_registration.build_review_packet(self.s, self.actor, uid, request)
            point_to(fact)
            with self.assertRaises(Refusal) as execute:
                await service.execute_v2(self.s, self.actor, q, plan_id=plan["plan_id"], key=new_id())
        identity = (fact.stat().st_dev, fact.stat().st_ino)
        assert opened == [(identity, identity)] * 2
        assert review.exception.code == execute.exception.code == "snapshot_changed"
        with self.assertRaises(Refusal) as independent:
            await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert independent.exception.code == "control_mismatch"

    async def check_spilled_control(self, journal):
        begin, request, _, totals, alias, _ = await self.sales_studies()
        control = await self.s.scalar(select(DataSource).where(DataSource.database == str(alias)))
        control.options = {"query_timeout_s": 1}
        await self.s.commit()
        rel = await self.publish(await begin(), "L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE, timeout_s=2)
        plan = await service.plan_v2(self.s, self.actor, q)
        uid = (await begin())["id"]
        with closing(sqlite3.connect(totals)) as db:
            db.executescript("CREATE TABLE padding(data BLOB); UPDATE sales SET control_count=99;")
        writer = totals if journal == "DELETE" else alias
        with spilled_control(writer, journal, "UPDATE sales SET control_count=1"):
            assert not os.path.exists(str(alias) + "-journal")
            with closing(sqlite3.connect(alias.as_uri() + "?mode=ro&immutable=1", uri=True)) as bypass:
                assert bypass.execute("SELECT control_count FROM sales").fetchone() == (1,)
            with self.assertRaises(Refusal) as review:
                await learn_registration.build_review_packet(self.s, self.actor, uid, request)
            with self.assertRaises(Refusal) as execute:
                await service.execute_v2(self.s, self.actor, q, plan_id=plan["plan_id"], key=new_id())
        if journal == "DELETE":
            assert review.exception.code == execute.exception.code == "snapshot_changed"
        else:
            assert review.exception.code in {"invalid_control", "read_timeout"}
            assert execute.exception.code in {"read_unavailable", "read_timeout"}
        assert not await self.s.scalar(select(TallyRecord.id).where(
            TallyRecord.kind == "analysis_v2", TallyRecord.release_id == q.release_id))
        with closing(sqlite3.connect(alias)) as db:
            assert db.execute("SELECT control_count FROM sales").fetchone() == (99,)
        with self.assertRaises(Refusal) as mismatch:
            await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert mismatch.exception.code == "control_mismatch"

    async def test_hidden_rollback_journal_cannot_certify_an_uncommitted_control(self):
        await self.check_spilled_control("DELETE")

    async def test_memory_journal_cannot_certify_an_uncommitted_control(self):
        await self.check_spilled_control("MEMORY")

    async def test_overlapping_control_readers_never_certify_spilled_pages(self):
        begin, request, _, totals, alias, _ = await self.sales_studies()
        rel = await self.publish(await begin(), "L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE, timeout_s=2)
        plan = await service.plan_v2(self.s, self.actor, q)
        uid = (await begin())["id"]
        control = await self.s.scalar(select(DataSource).where(DataSource.database == str(alias)))
        with closing(sqlite3.connect(totals)) as db:
            db.executescript("CREATE TABLE padding(data BLOB); UPDATE sales SET control_count=99;")
        for journal in ("MEMORY", "DELETE"):
            async with tally_readonly.batch(control, 10) as first:
                async with tally_readonly.batch(control, 5) as second:
                    assert first.file_identity == second.file_identity
                with spilled_control(totals, journal, "UPDATE sales SET control_count=1"):
                    with self.assertRaises(Refusal) as review:
                        await learn_registration.build_review_packet(self.s, self.actor, uid, request)
                    with self.assertRaises(Refusal) as execute:
                        await service.execute_v2(self.s, self.actor, q, plan_id=plan["plan_id"], key=new_id())
                    if journal == "DELETE":
                        assert review.exception.code == execute.exception.code == "snapshot_changed"
                    else:
                        assert review.exception.code == "batch_mismatch"
                        assert execute.exception.code == "control_mismatch"
                    result = await first.conn.exec_driver_sql("SELECT control_count FROM sales")
                    assert result.scalar_one() == 99
        assert not await self.s.scalar(select(TallyRecord.id).where(
            TallyRecord.kind == "analysis_v2", TallyRecord.release_id == q.release_id))

    async def check_crashed_control(self, *, direct):
        begin, request, _, totals, alias, _ = await self.sales_studies(direct=direct)
        rel = await self.publish(await begin(), "L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE)
        plan = await service.plan_v2(self.s, self.actor, q)
        uid = (await begin())["id"]
        packet = await learn_registration.build_review_packet(self.s, self.actor, uid, request)
        with closing(sqlite3.connect(totals)) as db:
            db.executescript("CREATE TABLE padding(data BLOB); UPDATE sales SET control_count=99;")
        crash_control(totals, "UPDATE sales SET control_count=1")
        if not direct:
            alias.unlink()
            alias.hardlink_to(totals)
            assert not os.path.exists(str(alias) + "-journal")
        with closing(sqlite3.connect(alias.as_uri() + "?mode=ro&immutable=1", uri=True)) as bypass:
            assert bypass.execute("SELECT control_count FROM sales").fetchone() == (1,)
        with self.assertRaises(Refusal) as review:
            await learn_registration.build_review_packet(self.s, self.actor, uid, request)
        with self.assertRaises(Refusal) as register:
            await learn_registration.register_v2(self.s, self.actor, fixtures.packet_command(packet))
        with self.assertRaises(Refusal) as execute:
            await service.execute_v2(self.s, self.actor, q, plan_id=plan["plan_id"], key=new_id())
        assert review.exception.code == register.exception.code == execute.exception.code == "snapshot_changed"
        assert not await self.s.scalar(select(TallyRecord.id).where(
            TallyRecord.kind == "analysis_v2", TallyRecord.release_id == q.release_id))
        assert os.path.exists(str(totals) + "-journal")
        with closing(sqlite3.connect(totals)) as db:
            assert db.execute("SELECT control_count FROM sales").fetchone() == (99,)

    async def test_crashed_control_refused_at_original_path(self):
        await self.check_crashed_control(direct=True)

    async def test_crashed_control_refused_through_hard_link(self):
        await self.check_crashed_control(direct=False)

    async def test_sqlite_control_swap_inside_sqlite_connect_cannot_certify_the_fact(self):
        begin, request, fact, totals, alias, point_to = await self.sales_studies()
        rel = await self.publish(await begin(), "L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=BASE)
        valid = await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert valid["parent_total"] == "7"
        uid = (await begin())["id"]
        with closing(sqlite3.connect(totals)) as db, db:
            db.execute("UPDATE sales SET control_count=99")

        # Hook the connection factory inside sqlite3.connect. The alias points
        # at the fact only during sqlite3_open, between the two path checks.
        factory = tally_readonly.engine._DqsOffConnection
        original = factory.__init__
        opened = []

        def swap(connection, database, *args, **kwargs):
            if not isinstance(connection, tally_readonly._TallySQLiteConnection):
                return original(connection, database, *args, **kwargs)
            path = unquote(urlsplit(str(database)).path)
            target = os.fstat(int(path.split("/")[-1])) if path.startswith("/dev/fd/") else os.stat(path)
            if not os.path.samestat(target, alias.stat()):
                return original(connection, database, *args, **kwargs)
            opened.append(path)
            point_to(fact)
            try:
                original(connection, database, *args, **kwargs)
            finally:
                point_to(totals)

        with patch.object(factory, "__init__", swap):
            with self.assertRaises(Refusal) as review:
                await learn_registration.build_review_packet(self.s, self.actor, uid, request)
            with self.assertRaises(Refusal) as execute:
                await service.execute_v2(self.s, self.actor, q, plan_id=valid["plan_id"], key=new_id())
        assert len(opened) == 2 and all(path.startswith("/dev/fd/") for path in opened)
        assert review.exception.code == "batch_mismatch"
        assert execute.exception.code == "control_mismatch"
        assert (await service.verify_v2(self.s, self.actor, valid["id"]))["verified"]

    async def test_signed_l2_flagship_fences_and_offline_parity(self):
        rel = await self.flagship("L2")
        q, result = await self.comparison(rel, "L2", self.actor)
        with self.assertRaises(Refusal) as stale:
            await service.execute_v2(self.s, self.actor, q.model_copy(update={"display": None}),
                                     plan_id=result["plan_id"], key=new_id())
        assert stale.exception.code == "stale_plan"
        with self.assertRaises(Refusal) as future:
            await service.plan_v2(self.s, self.actor, q.model_copy(update={"as_of": utcnow() + timedelta(days=1)}))
        assert future.exception.code == "future_cutoff"
        with self.assertRaises(Refusal) as limited:
            await service.execute_v2(self.s, self.actor, q.model_copy(update={"query_budget": 3}), key=new_id())
        assert limited.exception.code == "query_budget"
        failed = await self.s.get(TallyAction, limited.exception.details["action_id"])
        assert failed.state == "failed" and failed.consumed["queries"] == 3 and not failed.result_id
        row = await self.s.get(TallyRecord, result["id"])
        # A recomputed outer digest alone cannot make a changed projection valid.
        sealed = row.body
        for key, value in (("hidden_net", "0"), ("displayed_rows", []), ("claims", []), ("analysis", {}),
                           ("trust_label", "L1"), ("assurance", {}), ("vector", {})):
            with self.subTest(changed=key):
                altered = {**sealed, key: value}
                await self.s.execute(update(TallyRecord).where(TallyRecord.id == row.id).values(
                    body=altered, fingerprint=digest(altered)))
                with self.assertRaises(Refusal) as drift:
                    await service.verify_v2(self.s, self.actor, row.id)
                assert drift.exception.code == ("scope_changed" if key == "vector" else "analysis_mismatch")

    async def test_v2_probe_requires_a_verified_displayed_contribution(self):
        await self.source("L2")
        text = "按区域核对符合资格的金额。"
        eligible = dict(field="private_eligible", op="eq", values=[1])
        proposal = dict(name="符合资格的金额", unit="元", axes={"private_region": "区域"},
                        fact=dict(table="T1", day="private_day", keys=["private_key"]),
                        variants=[dict(meaning=text, quote=text,
                                       left=dict(op="sum", field="private_amount", where=[[eligible]]))])
        study = await learning.begin_manual(self.s, self.actor, learning.ManualStudy(
            sources=self.choices, zone="UTC", materials=text, proposal=proposal))
        rel = await self.publish(study, "L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION],
                               display=DisplaySpec(filters=[dict(dimension=REGION, members=["WEST"])]))
        original = await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert original["analysis"]["views"]["C05"]["check"] == "verified"
        state, _ = await probing.inspect(self.s, self.actor, original["id"])
        focus = state["focus"]
        assert (focus["member"], focus["subject"], focus["net"], focus["unit"]) == ("WEST", ["WEST"], "10", "元")
        tied = await service.execute_v2(self.s, self.actor, q.model_copy(update={"display": None}), key=new_id())
        state, _ = await probing.inspect(self.s, self.actor, tied["id"])
        assert set(state["focus"]["members"]) == {"EAST", "WEST"} and state["focus"]["subject"] is None
        solo = await service.execute_v2(self.s, self.actor, q.model_copy(update={"reference_period": None}), key=new_id())
        with self.assertRaises(Refusal) as no_comparison:
            await probing.inspect(self.s, self.actor, solo["id"])
        assert no_comparison.exception.code == "no_proof"

    async def probed_analysis(self):
        rel = await self.flagship("L2")
        _, client = await self.api_client(self.actor)
        q = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION],
                               display=DisplaySpec(filters=[dict(dimension=REGION, members=["EAST"])], limit=1))
        original = await service.execute_v2(self.s, self.actor, q, key=new_id())
        probe = f"records/{original['id']}/probe"
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("reopened the business source")):
            response = await client.get(probe)
        assert response.status_code == 200
        focus = response.json()["focus"]
        assert (focus["axis"], focus["member"], focus["net"], focus["unit"]) == ("区域", "EAST", "10", "个百分点")
        assert focus["level"] == "partition" and focus["keys"] == ["区域"] and focus["subject"] == ["EAST"]
        assert focus["window"] == TARGET.wire() and "WEST" not in response.text and "private_" not in response.text
        evidence = DataSource(id=new_id(), name=new_id(), kind="sqlite", readonly=True, origin="upload")
        await table_versions.publish_upload(self.s, evidence, b"d,k,x\n2026-01-02,EAST,x\n", "evidence.csv")
        await self.s.refresh(evidence)
        body = dict(source=dict(source_id=evidence.id, table=next(iter(evidence.schema_cache["tables"]))),
                    lineage="independent", materials="Check x", consent=self.request().consent.wire())
        replies = iter([dict(hypotheses=["A", "B"], tests=[dict(
            question="x", quote="Check x", relation=dict(table="T1", keys=["k"], day="d"),
            condition=dict(field="x", op="eq", values=["x"]), expect=["yes", "no"])], need="more"),
            dict(next="check again")])
        with self.transport(lambda _: next(replies)):
            checked = (await client.post(probe, json=body)).raise_for_status().json()
        assert checked["focus"] == focus and checked["history"]
        assert (await client.get(probe + "/verify")).raise_for_status().json()["verified"]
        return rel, client, q, original, probe, checked

    async def test_unverified_probe_lead_cannot_be_displayed_or_copied_into_revision(self):
        rel, _, _, original, _, checked = await self.probed_analysis()
        uid = original["id"]
        row = await self.s.get(TallyEvent, checked["id"])
        pristine = deepcopy(row.details)
        request = revision.Revise(refresh=True, analysis=uid)

        async def blocked(code):
            await self.s.commit()
            with self.assertRaises(Refusal) as display:
                await probing.inspect(self.s, self.actor, uid)
            with self.assertRaises(Refusal) as fork:
                await revision.fork(self.s, self.actor, rel.row.id, request)
            assert display.exception.code == fork.exception.code == code

        row.details = dict(pristine, next="altered")
        await blocked("probe_drift")
        # Recomputing the envelope cannot change the sealed follow-up response.
        row.details = dict(row.details, seal=probing.seal(row))
        await blocked("probe_drift")
        row.details = dict(pristine, dependencies=dict(pristine["dependencies"], analysis=new_id()))
        row.details["seal"] = probing.seal(row)
        await blocked("scope_drift")
        row.details = pristine
        await self.s.commit()
        state, _ = await probing.inspect(self.s, self.actor, uid)
        assert state["next"] == "check again"
        record = await self.s.get(TallyRecord, uid)
        pin = await self.s.get(TallyPin, (record.action_id, pristine["sources"][-1]["snapshot"]))
        assert pin
        await self.s.delete(pin)
        await blocked("evidence_expired")

    async def test_signed_restatement_and_historical_verification(self):
        rel, client, q, original, probe, checked = await self.probed_analysis()
        single = await service.execute_v2(self.s, self.actor, q.model_copy(update={"reference_period": None}),
                                          key=new_id())
        fork = await revision.fork(self.s, self.actor, rel.row.id, revision.Revise(refresh=True, analysis=original["id"]))
        study = await learning.study(self.s, self.actor, fork["id"])
        assert study.state["lead"] == checked["next"] == "check again"
        assert study.state["feedback"]["probe"] == checked["id"]
        revised = await self.publish(fork, "L2", continuity={k: k for k in rel.d.program.domains})
        request = q.model_copy(update={"purpose": "restate", "release_id": revised.row.id})
        plan = await service.plan_v2(self.s, self.actor, request)
        result = await service.execute_v2(self.s, self.actor, request, plan_id=plan["plan_id"], key=new_id())
        assert result["analysis"]["views"]["C10"]["restated"] == result["analysis"]["comparison"]["value"] == "20"
        assert "C10" in {c["kind"] for c in result["claims"]}
        route = f"records/{original['id']}/restate"
        body = dict(release_id=revised.row.id)
        preview = (await client.post(route, json=body)).raise_for_status().json()
        assert preview["origin"]["original"] == original["id"]
        assert preview["plan"]["plan_id"] != plan["plan_id"]
        body.update(plan_id=preview["plan"]["plan_id"], key=new_id())
        after = (await client.post(route, json=body)).raise_for_status().json()
        assert after["origin"] == preview["origin"]
        assert after["analysis"]["views"]["C10"]["restated"] == "20"
        assert (await client.post(f"v2/records/{after['id']}/verify", json={})).raise_for_status().json()["verified"]
        assert (await client.get(probe + "/verify")).raise_for_status().json()["verified"]
        assert (await self.s.get(TallyRecord, after["id"])).parents == [original["id"]]
        assert (await client.post(route, json=body)).json() == after
        single_route = f"records/{single['id']}/restate"
        single_body = dict(release_id=revised.row.id)
        one = (await client.post(single_route, json=single_body)).raise_for_status().json()
        single_body.update(plan_id=one["plan"]["plan_id"], key=new_id())
        restated = (await client.post(single_route, json=single_body)).raise_for_status().json()
        assert restated["parent_total"] == single["parent_total"] and restated["origin"]["original"] == single["id"]
        assert not restated["analysis"]["comparison"] and "C10" not in restated["analysis"]["views"]
        unequal = request.model_copy(update={"period": Period(start="2026-01-02", end="2026-01-04")})
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("invalid window paid for a read")):
            for operation in (service.plan_v2, service.execute_v2):
                with self.assertRaises(Refusal) as mismatch:
                    await operation(self.s, self.actor, unequal, **({"key": new_id()} if operation == service.execute_v2 else {}))
                assert mismatch.exception.code == "calendar_mismatch"
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("replay opened source")):
            for record in (original, result, after, restated):
                assert (await service.verify_v2(self.s, self.actor, record["id"]))["verified"]

    async def test_refreshed_roster_is_rejected_before_either_restatement_read(self):
        rel = await self.flagship("L3")
        q = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION])
        original = await service.execute_v2(self.s, self.actor, q, key=new_id())
        roster = await self.s.get(DataSource, self.choices[1].source_id)
        content = self.roster_content + "2026-01-04,additional\n"
        await table_versions.publish_upload(self.s, roster, content.encode(), "independent.csv")
        await self.s.refresh(roster)
        fork = await revision.fork(self.s, self.actor, rel.row.id, revision.Revise(refresh=True, analysis=original["id"]))
        updated = await self.publish(fork, "L3", continuity={k: k for k in rel.d.program.domains})
        assert updated.d.program.evidence["pins"] != rel.d.program.evidence["pins"]
        request = q.model_copy(update={"purpose": "restate", "release_id": updated.row.id})
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("incompatible pins opened a source")):
            with self.assertRaises(Refusal) as preview:
                await service.plan_v2(self.s, self.actor, request)
            with self.assertRaises(Refusal) as execute:
                await service.execute_v2(self.s, self.actor, request, key=new_id())
            assert preview.exception.code == execute.exception.code == "different_scope"
            assert (await service.verify_v2(self.s, self.actor, original["id"]))["verified"]

    async def test_l3_requires_dated_zero_obligations_for_intervening_days(self):
        await self.source("L3", gap=True)
        period = Period(start="2026-01-01", end="2026-01-04")
        text = "按业务日逐键核对应报记录数。"
        roster = dict(table="T2", day="roster_day", keys=["roster_key"])
        proposal = dict(name="实收记录", unit="项", axes={},
                        fact=dict(table="T1", day="private_day", keys=["private_key"]), roster=roster,
                        variants=[dict(meaning=text, quote=text, left=dict(op="count"))])

        async def begin():
            return await learning.begin_manual(self.s, self.actor, learning.ManualStudy(
                sources=self.choices, zone="UTC", materials=text, proposal=proposal))

        approved = await self.publish(await begin(), "L3", period=period, roster=roster, batch=dict(BATCH, table="T3"))
        q = ExecutionRequestV2(release_id=approved.row.id, period=period, requested_assurance="L3")
        full = await service.execute_v2(self.s, self.actor, q, key=new_id())
        assert full["parent_total"] == "16" and full["assurance"]["verified_empty_days"] == ["2026-01-02"]
        assert (await service.verify_v2(self.s, self.actor, full["id"]))["verified"]
        study = await begin()
        with self.assertRaises(Refusal) as packet:
            await learn_registration.build_review_packet(self.s, self.actor, study["id"], learn_registration.PacketRequest(
                revision=1, variant_index=0, period=period, allow_empty_days=True))
        assert packet.exception.code == "population_gap" and packet.exception.details["missing_days"] == ["2026-01-02"]
        trial = await trials.trial(self.s, self.actor, study["id"], trials.Trial(revision=1, period=period, request_id=new_id()))
        assert trial["trial"]["feedback"]["results"][0]["issue"]["code"] == "population_gap"
        assert not trial["progress"]["can_submit"]
        single = await self.publish(await begin(), "L3")
        with self.assertRaises(Refusal) as gap:
            await service.execute_v2(self.s, self.actor, q.model_copy(update={"release_id": single.row.id}), key=new_id())
        assert gap.exception.code == "population_gap"
        assert gap.exception.details["assurance"]["missing_days"] == ["2026-01-02"]

    async def test_published_half_million_rows_pushdown_equals_streamed_reference(self):
        await self.source("L2", scale=True)
        text = "按区域核对金额合计。"
        proposal = dict(name="金额", unit="元", axes={"private_region": "区域"},
                        fact=dict(table="T1", day="private_day", keys=["private_key"]),
                        variants=[dict(meaning=text, quote=text, left=dict(op="sum", field="private_amount"))])
        study = await api.start_manual_study(self.s, self.actor, learning.ManualStudy(
            sources=self.choices, zone="UTC", materials=text, proposal=proposal))
        rel = await self.publish(study, "L2")
        pair = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION])
        comparison = await service.execute_v2(self.s, self.actor, pair, key=new_id())
        assert comparison["analysis"]["views"]["C05"]["total"] == "0"
        assert "C05" in {c["kind"] for c in comparison["claims"]}
        assert (await service.verify_v2(self.s, self.actor, comparison["id"]))["verified"]
        q = ExecutionRequestV2(release_id=rel.row.id, groups=[REGION], timeout_s=180,
                               period=dict(start="2026-01-03", end="2026-01-04"))
        plan = await service.plan_v2(self.s, self.actor, q)
        with patch.object(reader, "read", side_effect=AssertionError("bounded legacy reader")):
            pushed = await service.execute_v2(self.s, self.actor, q, plan_id=plan["plan_id"], key=new_id())
            exact = await service.execute_v2(self.s, self.actor, q, key=new_id(), force_reference_engine=True)
        assert pushed["engine"] == "sql_pushdown" and exact["engine"] == "python_exact_ref"
        assert pushed["aggregate_rows"] == 3 <= 10
        assert pushed["parent_total"] == exact["parent_total"] == "125000250000"
        assert pushed["parent_operands"] == exact["parent_operands"] == {"left": "125000250000"}
        assert pushed["displayed_rows"] == exact["displayed_rows"]
        assert {r["members"][0]: r["value"] for r in pushed["displayed_rows"]} == {
            "EAST": "62500250000", "WEST": "62500000000"}
        for result in (pushed, exact):
            row = await self.s.get(TallyRecord, result["id"])
            assert row.body["results"]["target"]["replay_material"]["raw_counts"] == {"base": 500000}
            action = await self.s.get(TallyAction, row.action_id)
            assert action.consumed["rows"] == (5 if result is pushed else 500002)
            assert (await service.verify_v2(self.s, self.actor, row.id))["verified"]
