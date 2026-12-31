"""In-memory contract checks. Substitute model transport and external source I/O only."""
from __future__ import annotations

import sqlite3
import unittest
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.tally import interpret_question
from app.auth import current_mode
from app.auth.sessions import principal_of
from app.db.base import Base, new_id, utcnow
from app.db.models import DataSource, SourceSnapshot, User
from app.db.models_tally import TallyEvent, TallyHead, TallyRelease
from app.tally.contracts import Refusal, digest
from app.tally.host import agent, governance, intent, intent_confirmation, service, verification
from app.tally.host.access import authorize
from app.tally.tse import reader
from app.tally.tse.request import Request
from app.tally.tsm import graph
from app.tally.tsm.binding import Definition


WINDOW = {"start": "2026-02-01", "end": "2026-02-02"}


def parts():
    return [dict(quote="M ", use="metric"), dict(quote="D", use="period", period=WINDOW),
            dict(quote=" X", use="filter", role="axis", op="in", members=["x"])]


class Intent(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", {"AGENTLAB_AUTH_MODE": "local"}))
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.s = await self.enterAsyncContext(async_sessionmaker(engine, expire_on_commit=False)())
        self.users = [User(username="owner-" + new_id(), role="admin", kind="person") for _ in range(2)]
        self.s.add_all(self.users)
        await self.s.flush()
        self.p, self.other = [await principal_of(self.s, u, current_mode()) for u in self.users]
        # Minimal immutable input catalog. No service creates, approves or
        # publishes a definition in this suite.
        self.sources = []
        tables = {}
        for tag in ("t", "r"):
            columns = dict(d="TEXT", k="TEXT", x="TEXT", n="INTEGER")
            schema = {"tables": {tag: {"columns": [{"name": k, "type": v} for k, v in columns.items()]}}}
            sid, snap = new_id(), new_id()
            src = DataSource(id=sid, name=tag, kind="sqlite", readonly=True, origin="upload",
                             current_snapshot_id=snap, schema_cache=schema)
            self.s.add_all([src, SourceSnapshot(id=snap, source_id=sid, schema_cache=schema, db_sha256=digest(tag))])
            tables[tag] = dict(source_id=sid, snapshot_id=snap, table=tag, columns=columns)
            self.sources.append(src)
        await self.s.flush()
        state = dict(object="tech", zone="UTC", tables=tables,
                     proposal=dict(name="scoped", unit="u", axes={"x": "axis"},
                                   fact=dict(table="t", day="d", keys=["k"]),
                                   roster=dict(table="r", day="d", keys=["k"]),
                                   variants=[dict(meaning="sum", quote="M", left=dict(op="sum", field="n"))]))
        learned = graph.compile_rule(SimpleNamespace(id=new_id(), revision=1, state=state), 0, self.p.username)
        # Materialize ordinary FactBinding objects exactly as a manual release
        # is decoded. A compiler DayBinding carries private clock/type metadata.
        manual = Definition(model=dict(learned.model.wire(), name="manual"), binding=learned.binding.wire())
        self.releases, self.heads = {}, {}
        for key, d in (("manual", manual), ("scoped", learned)):
            path = d.binding.implementations[0]
            source = (await reader.describe_sources(self.s, d.program.links(), self.p)
                      if isinstance(d, graph.Scoped) else await reader.describe_tables(self.s, path, self.p))
            uid, family = new_id(), new_id()
            manifest = dict(release_id=uid, family=family, version=1, definition=d.wire(),
                            model_revision=new_id(), binding_revision=new_id(),
                            contracts={"paths": {path.key: governance.pin_metadata(source)}})
            rel = TallyRelease(id=uid, family=family, version=1, manifest=manifest, fingerprint=digest(manifest),
                               space_id="tech", object_id=d.model.object_id, binding_key=d.binding.key,
                               draft_id=new_id(), actor="fixture", actor_id="fixture")
            self.heads[key] = TallyHead(family=family, release_id=uid)
            self.releases[key] = rel
            self.s.add_all([rel, self.heads[key]])
        await self.s.commit()
        self.calls = []
        self.reply = {"metric": "M1", "clauses": parts()}

        async def propose(s, p, consent, prompt, context, validate, **limits):
            self.calls.append((context, limits))
            return await validate(self.reply), {"steps": []}

        self.enterContext(patch.object(agent, "ask", propose))

    def body(self, name="scoped", **params):
        data = dict(text="M D X", release_id=self.releases[name].id if name else None,
                    consent=dict(provider="offline", approved=True, destination="isolated"))
        return intent.Question.model_validate(dict(data, **params))

    async def request(self, body, p=None):
        return await interpret_question(body, self.s, p or self.p)

    def decision(self, body, offer, accept=True, **changes):
        key = offer["confirmation"]
        answer = dict(token=key["token"], decision="reject")
        if accept:
            answer.update(decision="accept", execution_id=key["execution_id"],
                          segment_ids=[item["id"] for item in offer["preview"]["segments"]])
        return intent.Question.model_validate(dict(body.wire(), confirmation=dict(answer, **changes)))

    async def count(self, kind="bound_question"):
        return await self.s.scalar(select(func.count(TallyEvent.id)).where(TallyEvent.kind == kind))

    async def roundtrip(self, kind):
        body = self.body(kind)
        preview = await self.request(body)
        self.assertEqual(set(preview), {"preview", "confirmation"})
        self.assertEqual(await self.count(), 0)
        self.assertEqual(await self.count("question_preview"), 1)
        view = preview["preview"]
        self.assertEqual(view["learned"], kind == "scoped")
        self.assertEqual("".join(x["quote"] for x in view["segments"]), body.text)
        for item in view["segments"]:
            self.assertEqual(item["quote"], body.text[item["start"]:item["end"]])
            self.assertTrue(item["meaning"])
        self.assertEqual(view["execution"]["logic"], 0)
        self.assertEqual(view["execution"]["filters"][0]["members"], ["x"])
        signed = await self.request(self.decision(body, preview))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], {"tokens": 1600})
        self.assertEqual(await self.count(), 1)
        q = Request.model_validate(signed["request"])
        self.assertEqual(q.release_id, body.release_id)
        trace = await intent.lookup(self.s, self.p, q)
        self.assertEqual(trace["schema"], 4)
        self.assertEqual(trace["preview"], view)
        intent.check_reading(trace, q, await authorize(self.s, self.p, q.release_id))
        return q

    async def test_manual(self):
        q = await self.roundtrip("manual")
        self.assertIsNone(q.logic)

    async def test_both_definition_types_retain_all_conditions_before_any_confirmation(self):
        clauses = parts() + [dict(use="and", quote="&"),
                             dict(parts()[2], quote="Y", op="exclude", members=["y"])]
        self.reply["clauses"] = clauses
        text = "".join(c["quote"] for c in clauses)
        for kind in ("manual", "scoped"):
            body = self.body(kind, text=text)
            offer = await self.request(body)
            self.assertEqual(set(offer), {"preview", "confirmation"})
            view = offer["preview"]
            self.assertEqual(view["learned"], kind == "scoped")
            self.assertEqual([s["quote"] for s in view["segments"]], [c["quote"] for c in clauses])
            self.assertEqual([f["members"] for f in view["execution"]["filters"]], [["x"], ["y"]])
            for s in view["segments"]:
                self.assertEqual(s["quote"], text[s["start"]:s["end"]])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(await self.count("question_preview"), 2)
        self.assertEqual(await self.count(), 0)

    async def test_scoped_plan(self):
        q = await self.roundtrip("scoped")
        planned = await service.prepare(self.s, self.p, q)
        self.assertEqual(planned.plan["status"], "ready")
        self.assertEqual(planned.plan["context"]["intent"]["schema"], 4)

    async def test_reject_and_second_answer_are_terminal(self):
        body = self.body()
        view = await self.request(body)
        self.assertEqual(await self.request(self.decision(body, view, False)), {"rejected": True})
        for accept in (True, False):
            with self.assertRaises(Refusal):
                await self.request(self.decision(body, view, accept))
        self.assertEqual(await self.count(), 0)
        self.assertEqual(await self.count("question_rejected"), 1)
        self.assertEqual(len(self.calls), 1)

    async def test_confirmation_consumed_once_but_plan_can_be_rechecked(self):
        body = self.body()
        decision = self.decision(body, await self.request(body))
        result = await self.request(decision)
        q = Request.model_validate(result["request"])
        with self.assertRaises(Refusal):
            await self.request(decision)
        self.assertEqual(await self.count(), 1)
        for _ in range(2):
            self.assertEqual((await intent.lookup(self.s, self.p, q))["request_hash"], digest(q.wire()))
        with self.assertRaises(Refusal):
            await intent.lookup(self.s, self.other, q)
        for key, value in [("question", "other"), ("query_budget", 9), ("filters", []), ("groups", ["g"])]:
            with self.assertRaises(Refusal):
                await intent.lookup(self.s, self.p, q.model_copy(update={key: value}))
        self.assertEqual(len(self.calls), 1)

    async def test_new_preview_shadows_previous_confirmation(self):
        body = self.body()
        q = await self.roundtrip("scoped")
        earlier = await self.request(body)
        newer = await self.request(body)
        self.assertNotEqual(earlier["confirmation"]["token"], newer["confirmation"]["token"])
        with self.assertRaises(Refusal):
            await intent.lookup(self.s, self.p, q)
        with self.assertRaises(Refusal):
            await self.request(self.decision(body, earlier))
        await self.request(self.decision(body, newer, False))
        with self.assertRaises(Refusal):
            await intent.lookup(self.s, self.p, q)
        self.assertEqual(await self.count(), 1)

    async def test_unconfirmed_cannot_bind_even_with_exact_request(self):
        body = self.body()
        await self.request(body)
        rel = await authorize(self.s, self.p, body.release_id)
        q = intent.assemble(intent.Reading.model_validate(self.reply), body, rel, None)
        with self.assertRaises(Refusal):
            await service.prepare(self.s, self.p, q)
        self.assertEqual(await self.count(), 0)

    async def test_legacy_name_search_never_confirms_an_intent(self):
        from app.tally.host import active_learning, questions
        query = questions.Question(text="manual")
        with active_learning.without_hints():
            unranked = await questions.resolve(self.s, self.p, query)
        ranked = await questions.resolve(self.s, self.p, query)
        for result in (unranked, ranked):
            self.assertEqual(result["status"], "clarify")
            self.assertNotIn("request", result)
            self.assertEqual({r.id for r in self.releases.values()},
                             {r["release_id"] for r in result["choices"]})
        self.assertEqual(await self.count(), 0)
        self.assertEqual(await self.count("question_preview"), 0)

    async def test_manual_query_executes_with_replayable_receipt(self):
        for multi in (False, True):
            clauses = parts()
            if multi:
                clauses += [dict(use="and", quote="&"),
                            dict(parts()[2], quote="Y", op="exclude", members=["y"])]
            self.reply["clauses"] = clauses
            body = self.body("manual", text="".join(c["quote"] for c in clauses))
            offer = await self.request(body)
            q = Request.model_validate((await self.request(self.decision(body, offer)))["request"])
            uid, _ = await self._execute_confirmed(q)
            result = await service.verify(self.s, self.p, uid)
            self.assertEqual(result["levels"]["intent"]["status"], "verified")
            self.assertIsNone(q.logic)
            graph = await service.records.load(self.s, self.p, uid)
            sealed = graph[uid].body["plan"]["context"]["intent"]
            self.assertEqual(sealed["preview"], offer["preview"])
            for record in graph.values():
                if record.kind == "observation":
                    self.assertEqual(record.body["binding"]["intent"], sealed)
                    self.assertTrue((await service.verify(self.s, self.p, record.id))["verified"])
            rel = await authorize(self.s, self.p, q.release_id)
            with self.assertRaises(Refusal):
                verification.reading(rel, q, {"intent": sealed}, actor_id=self.other.user_id)
            if multi:
                bound = service.planning.bind(rel.d, q, "explore")
                for bad in (None, {"any": [0, 1]}, {"all": [1, 0]}, {"all": [False, 1]}):
                    with self.assertRaises(Refusal):
                        service.planning.confirmed_conjunction(bound, bad)

    async def test_manual_text_with_no_personal_confirmation_cannot_plan(self):
        q = await self.roundtrip("manual")
        altered = q.model_copy(update={"question": q.question + " extra"})
        with self.assertRaises(Refusal):
            await service.prepare(self.s, self.p, altered)
        with self.assertRaises(Refusal):
            await service.prepare(self.s, self.other, q)

    async def test_no_cross_user_input_source_or_provider_replay(self):
        body = self.body()
        offer = await self.request(body)
        with self.assertRaises(Refusal):
            await self.request(self.decision(body, offer), self.other)
        for changes in (dict(text="M D  X"), dict(text="M D X "), dict(previous="unrelated"),
                        dict(release_id=self.releases["manual"].id), dict(release_id=None),
                        dict(source_ids=[self.sources[0].id]),
                        dict(consent=dict(body.consent.wire(), destination="changed"))):
            edited = self.body(**changes)
            with self.assertRaises(Refusal):
                await self.request(self.decision(edited, offer))
        self.assertEqual((len(self.calls), await self.count()), (1, 0))

    async def test_all_occurrences_and_execution_signature_required(self):
        body = self.body()
        view = await self.request(body)
        ids = [i["id"] for i in view["preview"]["segments"]]
        for changes in (dict(token="0"*64), dict(execution_id="0"*64), dict(segment_ids=ids[::-1]),
                        dict(segment_ids=ids[1:]), dict(segment_ids=ids + ["extra"])):
            with self.assertRaises(Refusal):
                await self.request(self.decision(body, view, **changes))
        for changes in (dict(decision=True), dict(segment_ids=[ids[0]]*len(ids)),
                        dict(execution_id=None), dict(segment_ids=[]), dict(verified=True), dict(decision="reject")):
            with self.assertRaises(ValidationError):
                self.decision(body, view, **changes)
        self.assertEqual((len(self.calls), await self.count()), (1, 0))

    async def test_expiration_and_clock_rollback(self):
        body = self.body()
        choice = self.decision(body, await self.request(body))
        for dt in (timedelta(minutes=11), -timedelta(seconds=1)):
            with patch.object(intent_confirmation, "utcnow", return_value=utcnow()+dt):
                with self.assertRaises(Refusal) as error:
                    await self.request(choice)
                self.assertEqual(error.exception.code, "expired_confirmation")
        self.assertEqual(await self.count(), 0)

    async def test_business_day_rollover_invalidates_confirmation(self):
        body = self.body()
        choice = self.decision(body, await self.request(body))
        with patch.object(intent_confirmation, "today", return_value="2099-12-01"):
            with self.assertRaises(Refusal) as error:
                await self.request(choice)
        self.assertEqual(error.exception.code, "stale_confirmation")
        self.assertEqual(await self.count(), 0)

    async def test_scope_change_after_confirmation_blocks_lookup_not_history(self):
        q = await self.roundtrip("scoped")
        trace = await intent.lookup(self.s, self.p, q)
        self.heads["scoped"].generation += 1
        await self.s.flush()
        with self.assertRaises(Refusal):
            await intent.lookup(self.s, self.p, q)
        rel = await authorize(self.s, self.p, q.release_id)
        with patch.object(intent_confirmation, "utcnow", return_value=utcnow()+timedelta(days=30)):
            intent.check_reading(trace, q, rel)

    async def test_disabled_source_and_reenable_do_not_restore_challenge(self):
        body = self.body()
        answer = self.decision(body, await self.request(body))
        for enabled in (False, True):
            self.sources[0].enabled = enabled
            await self.s.flush()
            with self.assertRaises(Refusal):
                await self.request(answer)
        self.assertEqual(await self.count(), 0)

    async def test_role_change_then_return_cannot_confirm(self):
        body = self.body()
        answer = self.decision(body, await self.request(body))
        for role in ("builder", "admin"):
            self.users[0].role = role
            await self.s.flush()
            with self.assertRaises(Refusal):
                await self.request(answer)
        self.assertEqual(await self.count(), 0)

    async def test_release_disabled_during_confirmation(self):
        body = self.body()
        answer = self.decision(body, await self.request(body))
        self.heads["scoped"].disabled = ["C01"]
        await self.s.flush()
        with self.assertRaises(Refusal):
            await self.request(answer)
        self.assertEqual(await self.count(), 0)

    async def test_catalog_filters_before_contact(self):
        for req in (self.body(source_ids=[self.sources[0].id]), self.body("manual", source_ids=["missing"])):
            with self.assertRaises(Refusal):
                await self.request(req)
        self.assertFalse(self.calls)
        self.heads["scoped"].paused = True
        await self.s.flush()
        view = await self.request(self.body(None))
        self.assertEqual(view["preview"]["release_id"], self.releases["manual"].id)
        self.assertEqual(len(self.calls[0][0]["目录"]), 1)

    async def test_ambiguous_or_unsupported_model_answer_is_not_confirmation(self):
        for output in ({"verified": True}, dict(self.reply, verified=True),
                       dict(self.reply, clauses=[dict(parts()[0], role="axis"), *parts()[1:]]),
                       dict(self.reply, clauses=[parts()[0], dict(parts()[1], period=dict(WINDOW, start=0)), parts()[2]]),
                       dict(self.reply, clauses=[*parts()[:2], dict(parts()[2], op="other")])):
            self.reply = output
            with self.assertRaises(agent.Repair):
                await self.request(self.body())
        self.reply = {"question": "clarify"}
        self.assertEqual((await self.request(self.body()))["question"], "clarify")
        self.assertEqual(await self.count("question_preview"), 0)
        self.assertEqual(await self.count(), 0)

    async def test_no_loss_overlap_or_whitespace_normalization(self):
        for text in ("M D X ", "M  D X", "M X", "M DD X", "M\tD X", "M D X?"):
            with self.assertRaises(agent.Repair):
                await self.request(self.body(text=text))
        self.assertEqual(await self.count("question_preview"), 0)
        self.assertEqual(await self.count(), 0)

    async def test_nonexecuting_span_needs_its_own_human_confirmation(self):
        self.reply["clauses"].append(dict(use="connective", quote=" ⚬"))
        body = self.body(text="M D X ⚬")
        offer = await self.request(body)
        segments = offer["preview"]["segments"]
        self.assertEqual(segments[-1]["destination"], ["connective"])
        self.assertIn("无执行作用", segments[-1]["meaning"])
        with self.assertRaises(Refusal):
            await self.request(self.decision(body, offer, segment_ids=[x["id"] for x in segments[:-1]]))
        self.assertEqual(await self.count(), 0)

    async def test_negation_and_repeated_leaves_are_visible_and_distinct(self):
        clauses = parts() + [dict(use="or", quote="|"), dict(use="not", quote="!"), parts()[2]]
        self.reply["clauses"] = clauses
        text = "".join(c["quote"] for c in clauses)
        body = self.body(text=text)
        offer = await self.request(body)
        view = offer["preview"]
        self.assertEqual(view["execution"]["logic"], {"any": [0, {"not": 1}]})
        self.assertNotEqual(view["segments"][2]["id"], view["segments"][-1]["id"])
        self.assertNotEqual(view["segments"][2]["destination"], view["segments"][-1]["destination"])
        self.assertEqual((await self.request(self.decision(body, offer)))["request"]["logic"],
                         view["execution"]["logic"])
        with self.assertRaises(agent.Repair):
            await self.request(self.body("manual", text=text))
        self.assertEqual(await self.count(), 1)

    async def test_manual_conjunction_preserves_both_restrictions(self):
        clauses = parts() + [dict(use="and", quote="&"), dict(parts()[2], quote="Y", op="exclude", members=["y"])]
        self.reply["clauses"] = clauses
        body = self.body("manual", text="".join(x["quote"] for x in clauses))
        offer = await self.request(body)
        self.assertEqual(offer["preview"]["execution"]["logic"], {"all": [0, 1]})
        q = Request.model_validate((await self.request(self.decision(body, offer)))["request"])
        self.assertIsNone(q.logic)
        self.assertEqual([x.op for x in q.filters], ["in", "exclude"])
        await intent.lookup(self.s, self.p, q)

    async def test_schema_three_replays_only_as_history(self):
        rel = await authorize(self.s, self.p, self.releases["scoped"].id)
        reading = intent.Reading(metric="M1", clauses=[dict(parts()[0], quote="M"), parts()[1]])
        q = Request(release_id=rel.row.id, question="M D", period=WINDOW, operations=["C01"])
        trace = dict(schema=3, manifest=rel.row.fingerprint, reading=reading.wire(), prior=None, request_hash=digest(q.wire()),
                     routes=intent.destinations(reading, q, rel.d.model), summary=intent.title(q, rel.d.model))
        verification.reading(rel, q, {"intent": trace})
        with self.assertRaises(agent.Repair):
            intent.assemble(reading, self.body(text="M D"), rel, None)
        trace["routes"].pop()
        with self.assertRaises(Refusal):
            intent.check_reading(trace, q, rel)
        with self.assertRaises(Refusal):
            await intent.lookup(self.s, self.p, q)

    async def _execute_scoped(self):
        return await self._execute_confirmed(await self.roundtrip("scoped"))

    async def _execute_confirmed(self, q, *, extra=()):
        # Resolve only this suite's in-memory snapshots. Run the TSE compiled
        # projection in SQLite. Real reader, meters, sealing and replay remain.
        async def snapshot(session, source, pin):
            self.assertIn(source.id, {src.id for src in self.sources})
            self.assertEqual(source.current_snapshot_id, pin)
            return reader.table_versions.bind_snapshot(source, await session.get(SourceSnapshot, pin))

        async def query(source, branches, periods, principal, limits, statement):
            compiled = reader.sql_plan.compile_bound(source, branches, periods, principal)
            self.assertEqual(digest([compiled.sql, compiled.params]), statement)
            db = sqlite3.connect(":memory:")
            try:
                for name in ("r", "t"):
                    db.execute(f"create table {name} (d text, k text, x text, n integer)")
                    db.execute(f"insert into {name} values (?,?,?,?)", (WINDOW["start"], "k1", "x", 4))
                    db.executemany(f"insert into {name} values (?,?,?,?)", extra)
                db.execute("pragma query_only=on")
                cur = db.execute(compiled.sql, compiled.params)
                rows = [list(r) for r in cur.fetchall()]
                return SimpleNamespace(row_count=len(rows), rows=rows, columns=[c[0] for c in cur.description],
                                       sql=compiled.sql, truncated=False, elapsed_ms=1)
            finally:
                db.close()

        planned = await service.prepare(self.s, self.p, q)
        self.assertEqual(planned.plan["request"], q.wire())
        key = new_id()
        with patch.object(reader.table_versions, "resolve_source", snapshot), patch.object(reader.database, "execute", query):
            uid = await service.execute(self.s, self.p, q, plan_id=planned.plan["plan_id"], key=key)
            self.assertEqual(await service.execute(self.s, self.p, q, plan_id=planned.plan["plan_id"], key=key), uid)
        replay = await service.verify(self.s, self.p, uid)
        self.assertEqual(replay["id"], uid)
        self.assertTrue(replay["verified"])
        return uid, q

    async def test_owner_followup_from_original_analysis(self):
        uid, q = await self._execute_scoped()
        body = self.body(previous=uid, text="I")
        self.reply["clauses"] = [dict(quote="I", use="inherit")]
        offer = await self.request(body)
        self.assertIn("前次整组筛选", offer["preview"]["execution"]["inheritance"])
        with self.assertRaises(Refusal):
            await self.request(self.decision(body, offer, token="0" * 64))
        with self.assertRaises(Refusal):
            await self.request(body, self.other)
        follow = await self.request(self.decision(body, offer))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(follow["prior"], q.wire())
        self.assertEqual(follow["request"]["filters"], q.wire()["filters"])
        await intent.lookup(self.s, self.p, Request.model_validate(follow["request"]))

    async def test_scope_clear_is_displayed_and_requires_new_signature(self):
        uid, q = await self._execute_scoped()
        body = self.body(previous=uid, text="C")
        self.reply["clauses"] = [dict(quote="C", use="filter", op="clear", role="axis")]
        offer = await self.request(body)
        execution = offer["preview"]["execution"]
        self.assertIn("axis", execution["previous_scope"])
        self.assertEqual(execution["filters"], [])
        self.assertNotIn("前次整组筛选", execution["inheritance"])
        self.assertEqual(await self.count(), 1)
        with self.assertRaises(Refusal):
            await self.request(self.decision(self.body(text="C"), offer))
        signed = await self.request(self.decision(body, offer))
        self.assertEqual(signed["prior"], q.wire())
        self.assertEqual(signed["request"]["filters"], [])
        self.assertEqual(await self.count(), 2)

    async def test_source_change_during_interpretation_discards_offer(self):
        async def changed(s, p, consent, prompt, context, validate, **limits):
            result = await validate(self.reply)
            for enabled in (False, True):
                self.sources[0].enabled = enabled
                await self.s.flush()
            return result, {}

        with patch.object(agent, "ask", changed), self.assertRaises(Refusal) as error:
            await self.request(self.body())
        self.assertEqual(error.exception.code, "stale_confirmation")
        self.assertEqual(await self.count("question_preview"), 0)
        self.assertEqual(await self.count(), 0)

    async def test_explicit_comparison_binds_both_windows_and_direction(self):
        reference = {"start": "2026-02-02", "end": "2026-02-03"}
        self.reply["clauses"] = [*parts(), dict(quote="R", use="reference", period=reference),
                                 dict(quote="G", use="goal", goal="compare")]
        for kind in ("scoped", "manual"):
            body = self.body(kind, text="M D XRG")
            offer = await self.request(body)
            execution = offer["preview"]["execution"]
            self.assertEqual(execution["goal"], "compare")
            self.assertEqual(execution["windows"]["target"]["start"], WINDOW["start"])
            self.assertEqual(execution["windows"]["reference"]["end"], reference["end"])
            self.assertEqual(execution["comparison"], "difference")
            self.assertIn("C04", execution["operations"])
            signed = await self.request(self.decision(body, offer))
            self.assertEqual(signed["request"]["reference"]["period"], reference)
        self.assertEqual(len(self.calls), 2)

    async def test_only_interactive_owner_can_open_or_consume(self):
        from dataclasses import replace

        body = self.body()
        offer = await self.request(body)
        answer = self.decision(body, offer)
        for spoof in (replace(self.p, via="key"), replace(self.p, verified=False), replace(self.p, mode="off")):
            with self.assertRaises(Refusal):
                await self.request(body, spoof)
            with self.assertRaises(Refusal):
                await self.request(answer, spoof)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(await self.count(), 0)

    async def test_racing_accept_and_reject_have_one_winner(self):
        body = self.body()
        offer = await self.request(body)
        first = self.decision(body, offer)
        stale = await intent_confirmation.pending(self.s, self.p, self.decision(body, offer, False))
        await self.request(first)
        with self.assertRaises(Refusal):
            await intent_confirmation.settle(self.s, self.p, stale)
        self.assertEqual(await self.count(), 1)
        self.assertEqual(await self.count("question_rejected"), 0)

    async def test_preview_and_receipt_cannot_be_spliced(self):
        q = await self.roundtrip("scoped")
        rel = await authorize(self.s, self.p, q.release_id)
        original = await intent.lookup(self.s, self.p, q)
        for path, value in (("manifest", "tamper"), ("confirmation.segment_ids", []),
                            ("confirmation.event_id", "tamper"), ("confirmation.confirmed_at", "bad"),
                            ("preview.text", "change"), ("preview.execution.goal", "compare"),
                            ("preview.execution.logic", {"not": 0}), ("binding.path", "other"),
                            ("routes", []), ("confirmation", {})):
            copy = deepcopy(original)
            *parents, last = path.split(".")
            node = copy
            for parent in parents:
                node = node[parent]
            node[last] = value
            with self.assertRaises(Refusal):
                verification.reading(rel, q, {"intent": copy})

    async def test_operator_arity_scope_and_implicit_join_fail_closed(self):
        for connectors in ([], ["not"], ["open"], ["close"], ["and", "or"]):
            disputed = [dict(quote=op, use=op) for op in connectors]
            self.reply["clauses"] = parts() + disputed + [parts()[2]]
            text = "".join(c["quote"] for c in self.reply["clauses"])
            with self.assertRaises(agent.Repair):
                await self.request(self.body(text=text))
        self.assertEqual(await self.count("question_preview"), 0)
        self.assertEqual(await self.count(), 0)

    async def test_user_receipt_is_bound_to_original_actor_and_no_bearer_token_is_saved(self):
        body = self.body()
        offer = await self.request(body)
        token = offer["confirmation"]["token"]
        response = await self.request(self.decision(body, offer))
        q = Request.model_validate(response["request"])
        trace = await intent.lookup(self.s, self.p, q)
        rel = await authorize(self.s, self.p, q.release_id)
        intent.check_reading(trace, q, rel, actor_id=self.p.user_id)
        with self.assertRaises(Refusal):
            intent.check_reading(trace, q, rel, actor_id=self.other.user_id)
        for row in await self.s.scalars(select(TallyEvent)):
            self.assertNotIn(token, repr([row.id, row.subject_id, row.details]))
        self.assertNotIn(token, repr(response))
        self.assertNotIn(token, repr(self.calls))

    async def test_actual_business_cutoff_change_invalidates_even_before_ttl(self):
        from datetime import UTC, datetime, time

        # Exercise the calendar implementation on both sides of a real cutoff.
        rel = await authorize(self.s, self.p, self.releases["scoped"].id)
        cal = rel.d.binding.calendar.model_copy(update={"cutoff": time(6)})
        release = SimpleNamespace(d=SimpleNamespace(binding=SimpleNamespace(calendar=cal)))
        with patch.object(intent_confirmation, "utcnow", return_value=datetime(2026, 2, 2, 5, 59, tzinfo=UTC)):
            before = intent_confirmation._clock(release)
        with patch.object(intent_confirmation, "utcnow", return_value=datetime(2026, 2, 2, 6, tzinfo=UTC)):
            after = intent_confirmation._clock(release)
        self.assertEqual(before["civil"], after["civil"])
        self.assertNotEqual(before["business"], after["business"])
        body = self.body()
        with patch.object(intent_confirmation, "_clock", return_value=before), \
                patch.object(intent_confirmation, "today", return_value=before["civil"]):
            choice = self.decision(body, await self.request(body))
        with patch.object(intent_confirmation, "_clock", return_value=after), \
                patch.object(intent_confirmation, "today", return_value=after["civil"]), self.assertRaises(Refusal):
            await self.request(choice)
        self.assertEqual(await self.count(), 0)

    async def test_expiry_stops_new_execution_but_keeps_sealed_replay(self):
        uid, q = await self._execute_scoped()
        with patch.object(intent_confirmation, "utcnow", return_value=utcnow()+timedelta(minutes=12)):
            with self.assertRaises(Refusal) as error:
                await service.prepare(self.s, self.p, q)
            self.assertEqual(error.exception.code, "expired_confirmation")
            self.assertTrue((await service.verify(self.s, self.p, uid))["verified"])

    async def test_quote_change_keeps_structural_obligations_but_needs_separate_confirmation(self):
        traces = []
        plans = []
        for quotes in (("M ", "D", " X"), ("\tA", "🔹", "B ")):
            self.reply["clauses"] = [dict(part, quote=t) for part, t in zip(parts(), quotes, strict=True)]
            body = self.body(text="".join(quotes))
            view = await self.request(body)
            self.assertEqual(view["preview"]["text"], body.text)
            answer = self.decision(body, view)
            # No model or suggestion service can rescue a missing acknowledgment.
            with patch.object(agent, "ask", side_effect=AssertionError("unexpected interpretation")):
                with self.assertRaises(Refusal):
                    await self.request(self.decision(body, view, execution_id="0" * 64))
                if traces:
                    with self.assertRaises(Refusal):
                        await self.request(self.decision(body, view, segment_ids=traces[0]["confirmation"]["segment_ids"]))
                accepted = await self.request(answer)
                q = Request.model_validate(accepted["request"])
                plans.append((await service.prepare(self.s, self.p, q)).plan)
                traces.append(accepted)
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(traces[0]["confirmation"]["execution_id"], traces[1]["confirmation"]["execution_id"])
        self.assertEqual(traces[0]["routes"], traces[1]["routes"])
        self.assertEqual(plans[0]["context"]["obligations"], plans[1]["context"]["obligations"])
        self.assertEqual(plans[0]["needs"], plans[1]["needs"])
        self.assertEqual(plans[0]["selected"], plans[1]["selected"])

    async def test_legacy_frozen_reading_keeps_independent_integrity_checks(self):
        rel = await authorize(self.s, self.p, self.releases["scoped"].id)
        reading = intent.Reading(metric="M1", clauses=[dict(parts()[0], quote="M"), parts()[1]])
        q = Request(release_id=rel.row.id, question="M D", period=WINDOW, operations=["C01"])
        trace = dict(schema=3, reading=reading.wire(), prior=None, request_hash=digest(q.wire()),
                     manifest=rel.row.fingerprint, routes=intent.destinations(reading, q, rel.d.model),
                     summary=intent.title(q, rel.d.model))
        verification.reading(rel, q, {"intent": trace})
        for key, change in (("request_hash", ""), ("reading", {}), ("manifest", ""), ("routes", []),
                            ("summary", []), ("schema", 2)):
            with self.assertRaises(Refusal):
                verification.reading(rel, q, {"intent": dict(trace, **{key: change})})
        with self.assertRaises(Refusal):
            verification.reading(rel, q, {})
        self.assertFalse(self.calls)
        self.assertEqual(await self.count(), 0)
