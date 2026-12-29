"""Production host, signed releases, real SQLite statements, sealed offline TAE replay."""
from __future__ import annotations

import json
import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

import httpx2
from fastapi import FastAPI
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api import tally as api
from app.core.config import settings
from app.data import table_versions, tally_readonly
from app.db.base import new_id, utcnow
from app.db.models import DataSource, User
from app.db.models_tally import TallyAction, TallyEvent, TallyRecord, TallyRegistration
from app.tally.contracts import Period, Refusal, digest, number
from app.tally.host import access, governance, learn_registration, learning, revision, service, trials
from app.tally.tse import executor_v2, reader
from app.tally.v2_contracts import DefinitionGraph, DisplaySpec, ExecutionRequestV2
from tests import test_tally_m1_registration as fixtures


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

    async def source(self, level, *, scale=False):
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
            await table_versions.publish_upload(self.s, roster, content.encode(), "independent.csv")
            await self.s.refresh(roster)
            self.choices[1] = learning.Source(source_id=roster.id, table=next(iter(roster.schema_cache["tables"])))

    async def publish(self, study, level, *, readers=(), continuity=None):
        uid = study["id"]
        packet = await learn_registration.build_review_packet(self.s, self.actor, uid, learn_registration.PacketRequest(
            revision=study["revision"], variant_index=0, period=BASE, batch=BATCH if level == "L2" else None))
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

    async def comparison(self, rel, level, actor):
        q = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION],
                               display=DisplaySpec(filters=[dict(dimension=REGION, members=["EAST"])], limit=1))
        app = FastAPI()
        app.include_router(api.router)
        app.dependency_overrides[api.current_principal] = lambda: actor
        app.dependency_overrides[api.get_session] = lambda: self.s
        client = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test/api/tally/v2/"))

        async def post(path, body):
            response = await client.post(path, json=body)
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

    async def test_signed_restatement_and_historical_verification(self):
        rel = await self.flagship("L2")
        q = ExecutionRequestV2(release_id=rel.row.id, period=TARGET, reference_period=BASE, groups=[REGION])
        original = await service.execute_v2(self.s, self.actor, q, key=new_id())
        fork = await revision.fork(self.s, self.actor, rel.row.id, revision.Revise(refresh=True, analysis=original["id"]))
        revised = await self.publish(fork, "L2", continuity={k: k for k in rel.d.program.domains})
        request = q.model_copy(update={"purpose": "restate", "release_id": revised.row.id})
        plan = await service.plan_v2(self.s, self.actor, request)
        result = await service.execute_v2(self.s, self.actor, request, plan_id=plan["plan_id"], key=new_id())
        assert result["analysis"]["views"]["C10"]["restated"] == result["analysis"]["comparison"]["value"] == "20"
        assert "C10" in {c["kind"] for c in result["claims"]}
        with patch.object(tally_readonly, "batch", side_effect=AssertionError("replay opened source")):
            for record in (original, result):
                assert (await service.verify_v2(self.s, self.actor, record["id"]))["verified"]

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
