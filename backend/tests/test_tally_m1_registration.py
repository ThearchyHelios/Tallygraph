"""Isolated learning checks. Only the proposed model message crosses a test transport."""
from __future__ import annotations

import ast
import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx2
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import current_mode
from app.auth.sessions import principal_of
from app.core.config import settings
from app.data import table_versions
from app.db.base import Base, new_id
from app.db.models import DataSource, Provider, User
from app.db.models_identity import AuditEvent
from app.db.models_tally import TallyDraft
from app.tally.contracts import Period, Refusal, digest
from app.tally.host import (
    active_learning, agent, governance, learn_eligibility, learn_registration as registry,
    learn_signing, learning, learning_turn, trials,
)
from app.tally.tsm import graph


def proposed(quote="αβ"):
    return dict(name="Q", unit="u", axes={}, types={}, question="", unresolved=[],
                fact=dict(table="T1", day="d", keys=["k"]),
                roster=dict(table="T2", day="day", keys=["id"]),
                variants=[dict(meaning="op", quote=quote, population=None,
                               left=dict(op="count", field=None, where=None), right=None)])


def material(tables):
    text = "αβ γδ"
    return dict(object="m_tech", zone="UTC", tables=tables, materials=text,
                source_log=[dict(action="input", start=0, end=len(text), digest=digest(text))])


def structural():
    return material({tag: dict(source_id=tag, name=tag, table=tag, snapshot_id=tag,
                               domain=tag, source=tag, columns={name: "TEXT" for name in names})
                     for tag, names in [("T1", ("d", "k", "x")), ("T2", ("day", "id"))]})


def offer(state, raw, uid="task", actor="owner"):
    state.update(active_learning.candidate(state, raw))
    registry.propose(state, uid, 1, actor)
    return list(registry.options(state["mandate"]))[0]


def confirmation(version, option):
    return dict(action="register", version=version,
                registration=dict(study_id="task", packet_id="packet01", expected_head_revision=1,
                                  option_digest=option["id"], variant_index=option["index"], assurance_level="L3",
                                  period=dict(start="2026-01-01", end="2026-01-02"),
                                  roster_binding=dict(mode="L3_roster_snapshot", source_id="T2", table="T2",
                                                      snapshot_id="s", content_digest="a"*64, independent_attested=True),
                                  confirm_semantics=True, confirm_authority=True))


def packet_command(packet):
    return registry.RegistrationCommandV2(
        study_id=packet.study_id, packet_id=packet.packet_id, expected_head_revision=packet.head_revision,
        option_digest=packet.option_digest, variant_index=packet.selected_variant_index, period=packet.period,
        assurance_level=packet.achieved_assurance, confirm_semantics=True, confirm_authority=True,
        roster_binding=packet.recommended_roster.model_copy(update={"independent_attested": packet.achieved_assurance == "L3"}),
        exception_dispositions=[dict(item_id=item.item_id, action="apply") for item in packet.exceptions])


async def review_command(s, actor, item, index=0):
    packet = await registry.build_review_packet(s, actor, item["id"], registry.PacketRequest(
        revision=item["revision"], variant_index=index, period=Period(start="2026-01-01", end="2026-01-02")))
    return packet_command(packet)


class Structural(unittest.TestCase):
    def test_no_text_judge_on_the_active_path(self):
        retired = {"learn_review", "learn_evidence", "learn_knowledge", "learn_sources",
                   "learn_logic_text", "learn_assessment"}
        for mod in (active_learning, learning, trials, learn_eligibility, registry, learn_signing):
            tree = ast.parse(Path(mod.__file__).read_text())
            for statement in ast.walk(tree):
                if isinstance(statement, (ast.Import, ast.ImportFrom)):
                    names = [alias.name for alias in statement.names] + [getattr(statement, "module", None) or ""]
                    self.assertFalse({name.split(".")[-1] for name in names} & (retired | {"re", "regex"}))

    def test_quote_and_hints_cannot_define_obligations(self):
        signatures = []
        for quote in ("αβ", "γδ"):
            state = structural()
            option = offer(state, proposed(quote))
            m = state["mandate"]
            # Inspect controls only. This object has no signature or authorization.
            shape = dict(rule=option["execution"], agreement=confirmation(m["version"], option)["registration"])
            snapshot, uses = registry.obligations(state, shape)
            signatures.append(registry.core.plan(snapshot, uses))
            self.assertFalse(registry.core.check(snapshot, uses, [])["ready"])
            self.assertIsNone(registry.coverage(state))
        self.assertEqual(*signatures)

    def test_literal_selection_needs_a_unique_position(self):
        state = structural()
        state["materials"] += " αβ"
        with self.assertRaises(agent.Repair):
            offer(state, proposed())
        raw = proposed()
        raw["grounding"] = dict(version=1, claims=[
            dict(kind="source", slot="fact", quote="αβ", table="T1", start=6)])
        offer(state, raw)
        self.assertEqual(state["locations"], [[6, 8]])

    def test_v1_identity_order_and_source(self):
        raw = proposed()
        claim = dict(slot="identity", kind="identity", quote="αβ", field="id", table="T2")
        raw["grounding"] = dict(version=1, claims=[claim])
        offer(structural(), raw)
        claim["table"] = "T1"
        with self.assertRaises(agent.Repair):
            offer(structural(), raw)
        claim.update(slot="time", field="k")
        with self.assertRaises(agent.Repair):
            offer(structural(), raw)

    def test_same_column_distinct_positions(self):
        raw = proposed()
        a = dict(field="x", op="eq", values=["v"])
        b = dict(field="x", op="ne", values=["w"])
        raw["variants"][0]["population"] = {"any": [a, b]}
        raw["variants"][0]["left"]["where"] = a
        option = offer(structural(), raw)
        entries = [r for r in option["items"] if r["value"] == a]
        self.assertEqual(2, len(entries))
        self.assertNotEqual(entries[0]["id"], entries[1]["id"])

    def test_binding_and_gaps_precede_references(self):
        state = structural()
        option = offer(state, proposed())
        shape = dict(rule=option["execution"], agreement=confirmation("v", option)["registration"])
        snapshot, uses = registry.obligations(state, shape)
        normal = registry.core.check(snapshot, uses, [])
        changed = registry.core.check(snapshot, uses, [dict(use=uses[0]["id"], source="foreign", start=0, end=1)])
        self.assertEqual(normal["plan"], changed["plan"])
        self.assertFalse(changed["ready"])
        with_missing = registry.core.plan(snapshot, uses[1:])
        self.assertEqual(1, len(with_missing["unbound"]))
        self.assertEqual(len(uses), len(with_missing["instances"]))

    def test_shape_never_grants(self):
        for change in (dict(authorized=True), dict(selection={}), dict(registration={}), dict(can_submit=True)):
            with self.assertRaises(ValidationError):
                offer(structural(), {**proposed(), **change})
        with self.assertRaises(agent.Repair):
            offer(structural(), proposed("ξ"))
        with self.assertRaises(agent.Repair):
            offer(structural(), dict(proposed(), grounding={"version": 1, "claims": [
                dict(slot="fact", kind="source", table="T2", quote="αβ")]}))

    def test_decision_request_has_no_role_or_truth_channels(self):
        base = dict(request_id="r", issue_id="i", revision=1, selection=dict(action="defer", version="v"))
        self.assertIsNone(learning.Continue(**base).consent)
        for changes in (dict(actor="owner"), dict(response="x"), dict(can_submit=True),
                        dict(selection=dict(action="defer", version="v", authorized=True)),
                        dict(selection=dict(action="withdraw", version="v"))):
            with self.assertRaises(ValidationError):
                learning.Continue(**{**base, **changes})

    def test_missing_authority_and_independent_keys(self):
        state = structural()
        option = offer(state, proposed())
        m = state["mandate"]
        body = confirmation(m["version"], option)
        with self.assertRaises(Refusal):
            registry.apply_selection(state, m["issue_id"], registry.Selection(**body), task_id="task",
                                     revision=2, action_id="r", actor="owner", authority=None)
        self.assertIsNone(registry.confirmed(state))
        for k in ("confirm_authority", "confirm_semantics"):
            with self.assertRaises(ValidationError):
                registry.RegistrationCommandV2(**dict(body["registration"], **{k: False}))
        with self.assertRaises(ValidationError):
            registry.RegistrationCommandV2(**body["registration"], members=[])
        body["registration"]["roster_binding"]["independent_attested"] = False
        with self.assertRaises(ValidationError):
            registry.Selection(**body)

    def test_unresolved_requires_explicit_disposition(self):
        state = structural()
        offer(state, dict(proposed(), unresolved=["?"]))
        self.assertEqual(["register", "defer"], registry.actions(state, state["mandate"]))
        self.assertIsNone(registry.confirmed(state))

    def test_old_display_is_read_only(self):
        row = SimpleNamespace(id="t", revision=1, state={"progress": {"status": "review", "can_submit": True}})
        self.assertFalse(learning.view(row)["progress"]["can_submit"])
        self.assertFalse(learn_eligibility.current(row))


class Offline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # No global application session or existing data file is used.
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(settings, "data_dir", Path(temp.name)))
        self.enterContext(patch.dict("os.environ", {"AGENTLAB_AUTH_MODE": "local"}))
        self.assertEqual("local", current_mode())
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.s = await self.enterAsyncContext(async_sessionmaker(engine, expire_on_commit=False)())
        user = User(username="local-test", role="admin", kind="person")
        provider = Provider(name=new_id(), kind="openai_compatible", base_url="https://local.invalid/v1",
                            default_model="offline", enabled=True)
        self.s.add_all([user, provider])
        await self.s.commit()
        self.actor = await principal_of(self.s, user, current_mode())
        self.provider = provider
        choices = []
        for name, text in [("a", "d,k,x\n2026-01-01,a,x\n2026-01-01,b,y\n"),
                           ("b", "day,id\n2026-01-01,a\n2026-01-01,b\n")]:
            source = DataSource(id=new_id(), name=name, kind="sqlite", readonly=True, origin="upload")
            await table_versions.publish_upload(self.s, source, text.encode(), name + ".csv")
            await self.s.refresh(source)
            table, = source.schema_cache["tables"]
            choices.append(learning.Source(source_id=source.id, table=table))
        self.choices = choices
        self.state = material(await learning.tables(self.s, choices, self.actor))

    def transport(self, raw):
        async def handle(transport, request):
            if str(request.url) != "https://local.invalid/v1/chat/completions":
                raise AssertionError("unexpected route")
            reply = raw(json.loads(request.content)["messages"]) if callable(raw) else raw
            if getattr(self, "verify_retry_format", False):
                self.assertEqual(json.loads(request.content)["response_format"], {"type": "json_object"})
            return httpx2.Response(200, request=request, json={
                "id": "offline", "object": "chat.completion", "created": 1, "model": "offline",
                "choices": [dict(index=0, finish_reason="stop",
                                 message={"role": "assistant", "content": json.dumps(reply, ensure_ascii=False)})],
                "usage": {"prompt_tokens": 100, "completion_tokens": 100, "total_tokens": 200}})
        return patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", handle)

    def request(self):
        return learning.Begin(materials=self.state["materials"], request_id=new_id(), zone="UTC",
                              sources=self.choices, consent=agent.Consent(provider=self.provider.id,
                                          destination=agent.destination(self.provider), approved=True))

    async def signed_inputs(self):
        with self.transport(proposed()):
            fresh = await learning.begin(self.s, self.actor, self.request())
        cmd = await review_command(self.s, self.actor, fresh)
        await registry.register_v2(self.s, self.actor, cmd)
        task = await learning.study(self.s, self.actor, fresh["id"])
        self.state.clear()
        self.state.update(deepcopy(task.state))
        return registry.confirmed(self.state)

    async def test_issued_scope_withdrawal_and_regrant(self):
        signed = await self.signed_inputs()
        state = self.state
        m = state["mandate"]
        old_id = signed["registration_id"]
        for kind in ("withdraw", "restore"):
            choice = registry.Selection(version=m["version"], registration_id=old_id, action=kind)
            registry.apply_selection(state, m["issue_id"], choice, task_id=m["task_id"], revision=3 if kind == "withdraw" else 4,
                                     action_id=new_id(), actor=self.actor.user_id,
                                     authority=await learn_signing.authority(self.s, self.actor, state))
            if kind == "withdraw":
                self.assertIsNone(registry.confirmed(state))
        self.assertNotEqual(old_id, registry.confirmed(state)["registration_id"])
        self.assertNotIn("trial", state)
        self.s.add(AuditEvent(action="user.update", subject_kind="user", subject_id=self.actor.user_id))
        await self.s.commit()
        self.assertEqual(signed["authority"], await learn_signing.authority(self.s, self.actor, state))
        with patch.dict("os.environ", {"AGENTLAB_TALLY_GRANT_GENERATION": "2"}):
            self.assertNotEqual(signed["authority"], await learn_signing.authority(self.s, self.actor, state))

    async def test_structured_trial_dependencies(self):
        signed = await self.signed_inputs()
        state = self.state
        task = SimpleNamespace(state=state, revision=3, id="task")
        definitions, links, old = await trials._plan(self.s, self.actor, task)
        self.assertIsNone(old)
        raw, receipts, vector = await learning.read_trial(self.s, self.actor, links)
        period = Period.model_validate(signed["agreement"]["period"])
        result, members = trials._result(definitions[0], raw, period)
        result, members = registry.compare_external(registry.coverage(state), period.wire(), result, members)
        self.assertEqual(result.get("value"), "2")
        trial = dict(receipts=receipts, vector=vector, rule=digest(state["proposal"]),
                     method=trials.active("observation", True)["fingerprint"],
                     feedback=trials._feedback(definitions, old, [result], [members], period))
        trial["binding"] = trials._binding(task, trial)
        state["trial"] = trial
        self.assertTrue(learn_eligibility.receipts_match(trial))
        report = registry.prove(state, signed)
        self.assertTrue(report["ready"], report["gaps"])
        self.assertTrue(all(r["witness"] for r in report["proofs"]))
        self.assertEqual({"factual", "hypothetical", "normative", "derived"}, set(report["claims"].values()))
        self.assertEqual(report["plan"]["version"], registry.review_receipt(state)["obligations"])
        self.assertNotIn("members", registry.review_receipt(state))
        with patch.object(active_learning, "hint_offset", return_value=-1) as disabled:
            await active_learning.Materials(state).retrieve(query="γδ")
            disabled.assert_called_once()
            self.assertEqual(report, registry.prove(state, signed))
        # The exact same declarative forest is retained for every deleted proof.
        snapshot, uses = registry.obligations(state, signed)
        snapshot["evidence"] = report["evidence"]
        quotes = [{k: c[k] for k in ("source", "use", "start", "end")} for c in report["citations"]]
        for i in range(len(quotes)):
            result = registry.core.check(snapshot, uses, quotes[:i] + quotes[i+1:])
            self.assertFalse(result["ready"])
            self.assertEqual(report["plan"], result["plan"])
        for entry in snapshot["evidence"]:
            entry["active"] = False
            result = registry.core.check(snapshot, uses, quotes)
            self.assertFalse(result["ready"])
            self.assertEqual(report["plan"], result["plan"])
            entry["active"] = True
        self.assertTrue(registry.core.check(snapshot, uses, quotes)["ready"])
        # No saved learning action/event means that even a positive local proof cannot submit.
        self.assertFalse(learn_eligibility.current(task))
        for change in ("keys", "membership", "external"):
            copy = deepcopy(state)
            copy["trial"]["feedback"]["results"][0]["proof"].pop(change)
            self.assertFalse(registry.prove(copy, signed)["ready"])
        copy = deepcopy(state)
        copy["source_log"] = []
        self.assertFalse(registry.prove(copy, signed)["ready"])
        copy = deepcopy(state)
        copy["locations"] = [[3, 5]]
        self.assertIsNone(registry.confirmed(copy))
        for field in ("packet_id", "option_digest", "confirm_semantics"):
            without = deepcopy(state)
            del without["mandate"]["signed"]["agreement"][field]
            self.assertIsNone(registry.confirmed(without))

    async def test_transport_and_diagnostic_read(self):
        from agentlab_harness.agent.structured import invocation_meter
        state = self.state
        state.pop("source_log")
        req = self.request()
        turn = learning_turn.Turn(self.s, self.actor, state, None, req, "begin")
        await turn.reserve()
        token = invocation_meter.set(turn.invoke)
        try:
            with self.transport(proposed()), turn.model_scope():
                await active_learning.run(self.s, self.actor, state, req.consent, turn)
            await turn.finish(state)
            self.assertEqual(len(turn.usage["models"]), 1)
            self.assertEqual(turn.usage["models"][0]["status"], "received")
            self.assertEqual(turn.usage["reads"][0]["status"], "received")
            self.assertEqual(state["trial"]["feedback"]["results"][0]["value"], "2")
            self.assertFalse(registry.coverage(state))
        finally:
            invocation_meter.reset(token)
            await self.s.rollback()

    async def test_heuristic_off_preserves_all_proofs_and_gaps(self):
        state = self.state
        signed = await self.signed_inputs()
        book = active_learning.Materials(dict(state, materials="z"*256 + state["materials"]))
        before = await book.retrieve(query="γδ")
        original = registry.prove(state, signed)
        with patch.object(active_learning, "hint_offset", return_value=-1) as disabled:
            after = await book.retrieve(query="γδ")
            disabled.assert_called_once()
            replay = registry.prove(state, signed)
        self.assertNotEqual(before, after)
        self.assertFalse(original["ready"])
        self.assertEqual(original, replay)

    async def test_read_meter_preserves_the_initial_receipt(self):
        # Exercise the real dispatch and receipt check inside an uncommitted
        # unit of work, without constructing a saved study or an event.
        state = self.state
        offer(state, proposed(), actor=self.actor.user_id)
        body = trials.Trial(request_id=new_id(), revision=1)
        turn = learning_turn.Turn(self.s, self.actor, state, None, body, "trial")
        await turn.reserve()
        try:
            trial = await trials.evaluate(self.s, self.actor, state, turn)
            await turn.finish(state)
            task = SimpleNamespace(id=turn.uid, actor_id=turn.actor, revision=turn.revision)
            value = {k: trial[k] for k in ("feedback", "receipts", "vector")}
            await learn_signing.check_original(self.s, task, turn.action_id, digest(value), turn.usage)
            value["receipts"].pop()
            with self.assertRaises(Refusal):
                await learn_signing.check_original(self.s, task, turn.action_id, digest(value), turn.usage)
        finally:
            await self.s.rollback()

    async def test_common_raw_object_is_not_independent(self):
        source = DataSource(id=new_id(), name=new_id(), kind="sqlite", readonly=True, origin="upload")
        content = b"d,k,x\n2026-01-01,a,x\n2026-01-01,b,y\n"
        await table_versions.publish_upload(self.s, source, content, "copy.csv")
        await self.s.refresh(source)
        table, = source.schema_cache["tables"]
        state = material(await learning.tables(self.s, [self.choices[0],
            learning.Source(source_id=source.id, table=table)], self.actor))
        raw = proposed()
        raw["roster"].update(day="d", keys=["k"])
        offer(state, raw, actor=self.actor.user_id)
        self.assertIsNone(await learn_signing.authority(self.s, self.actor, state))

    async def test_changed_scope_and_rule_retire_the_signature(self):
        await self.signed_inputs()
        for field in ("object", "zone", "materials"):
            state = deepcopy(self.state)
            state[field] += "-other"
            self.assertIsNone(registry.confirmed(state))
        state = deepcopy(self.state)
        state["proposal"]["variants"][0]["left"]["op"] = "sum"
        self.assertIsNone(registry.confirmed(state))
        state = deepcopy(self.state)
        state["tables"]["T1"]["snapshot_id"] = "changed"
        self.assertIsNone(registry.confirmed(state))

    async def test_option_switch_and_new_material_reopen(self):
        raw = proposed()
        raw["question"] = "?"
        other = dict(meaning="op2", quote="γδ", population=dict(field="x", op="eq", values=["x"]),
                     left=dict(op="count", field=None, where=None), right=None)
        raw["variants"].append(other)
        with self.transport(raw):
            item = await learning.begin(self.s, self.actor, self.request())
        ids = []
        for i in range(2):
            cmd = await review_command(self.s, self.actor, item, i)
            item = await registry.register_v2(self.s, self.actor, cmd)
            state = deepcopy((await learning.study(self.s, self.actor, item["id"])).state)
            m = state["mandate"]
            option = list(registry.options(m))[i]
            signed = registry.confirmed(state)
            ids.append(signed["registration_id"])
            self.assertEqual(state["proposal"]["variants"], [m["original"]["variants"][i]])
            self.assertEqual(signed["rule"], option["execution"])
        self.assertNotEqual(*ids)
        self.assertEqual(signed["replaces"], ids[0])
        state["materials"] += " ε"
        registry.propose(state, item["id"], 4, self.actor.user_id)
        self.assertIsNone(registry.confirmed(state))
        with self.assertRaises(Refusal):
            await registry.register_v2(self.s, self.actor, cmd)

    async def test_builder_grant_follows_policy(self):
        user = User(username="builder-test", role="builder", kind="person")
        self.s.add(user)
        await self.s.commit()
        other = await principal_of(self.s, user, current_mode())
        self.assertIsNotNone(await learn_signing.authority(self.s, other, self.state))
        with patch.dict("os.environ", {"AGENTLAB_TALLY_REGISTRATION_ROLE": "admin"}):
            self.assertIsNone(await learn_signing.authority(self.s, other, self.state))

    async def test_same_size_wrong_members(self):
        signed = await self.signed_inputs()
        state = self.state
        task = SimpleNamespace(state=state, revision=3, id="task")
        definitions, links, _ = await trials._plan(self.s, self.actor, task)
        raw, _, _ = await learning.read_trial(self.s, self.actor, links)
        period = Period.model_validate(signed["agreement"]["period"])
        result, members = trials._result(definitions[0], raw, period)
        self.assertTrue(result["proof"]["complete"])
        raw["expected"][1]["row"]["id"] = "c"
        other, members = trials._result(definitions[0], raw, period)
        self.assertIsNone(members)
        self.assertEqual(other["issue"]["code"], "population_gap")


class Joined(unittest.IsolatedAsyncioTestCase):
    """Run against the real event module once the two product changes are joined."""

    asyncSetUp = Offline.asyncSetUp
    transport = Offline.transport
    request = Offline.request

    async def start(self):
        from app.tally.host import learning_events
        self.assertTrue(callable(learning_events.project))
        with self.transport(proposed()):
            first = await learning.begin(self.s, self.actor, self.request())
        self.assertFalse(first["progress"]["can_submit"])
        self.assertEqual(first["trial"]["feedback"]["results"][0]["value"], "2")
        return first

    async def command(self, current, action, member="b"):
        r = current["progress"]["registration"]
        if action == "register":
            cmd = await review_command(self.s, self.actor, current)
            if member != "b":
                cmd.roster_binding.content_digest = digest(member)
            result = await registry.register_v2(self.s, self.actor, cmd)
            self.assertFalse(result["progress"]["can_submit"])
            self.assertNotIn("trial", result)
            self.assertEqual(result["revision"], current["revision"] + 1)
            return result
        elif action == "defer":
            selection = dict(action=action, version=r["version"])
        else:
            selection = dict(action=action, version=r["version"], registration_id=r["receipt"]["registration_id"])
        body = learning.Continue(revision=current["revision"], request_id=new_id(), issue_id=r["issue_id"],
                                 selection=selection)
        result = await learning.respond(self.s, self.actor, current["id"], body)
        self.assertFalse(result["progress"]["can_submit"])
        self.assertNotIn("trial", result)
        self.assertEqual(result["revision"], current["revision"] + 1)
        return result

    async def compute(self, current):
        return await trials.trial(self.s, self.actor, current["id"],
                                  trials.Trial(request_id=new_id(), revision=current["revision"]))

    def send_body(self, current):
        return trials.Decision(request_id=new_id(), revision=current["revision"], basis="Q", independent=True, index=0)

    async def test_reopened_trial_is_read_only_when_original_disappears_or_changes(self):
        from app.db.models_tally import TallyLearningAction as Action
        signed = await self.command(await self.start(), "register")
        trial = await self.compute(signed)
        # Post-registration trials always dispatch a fresh read.
        again = await self.compute(trial)
        uid = again["id"]
        action = await self.s.get(Action, again["resources"]["action"])
        read, = [r for r in action.usage["reads"] if r["kind"] == "trial"]
        self.assertEqual(read["status"], "received")
        self.assertNotEqual(action.id, trial["resources"]["action"])
        origin = action
        original = deepcopy(origin.evidence)
        altered = deepcopy(original)
        record = next(r for r in altered.values() if r["digest"] == read["digest"])
        record["value"]["feedback"]["results"][0]["value"] = "999"
        record["digest"] = digest(record["value"])
        total = select(func.count()).select_from(Action).where(Action.study_id == uid)
        before = await self.s.scalar(total)
        for value, code in (({}, "missing_evidence"), (altered, "invalid_evidence")):
            with self.subTest(code=code):
                origin.evidence = value
                await self.s.commit()
                current = learning.view(await learning.study(self.s, self.actor, uid))
                progress = current["progress"]
                self.assertFalse(progress["can_submit"] or progress["verification"]["ready"])
                self.assertTrue(progress["trial_readonly"])
                self.assertEqual(progress["verification"]["gaps"], [{"reason": code}])
                self.assertNotIn("registration", progress)
                with self.assertRaises(Refusal) as denied:
                    await self.compute(current)
                self.assertEqual((denied.exception.code, denied.exception.status), (code, 409))
                self.assertEqual(await self.s.scalar(total), before)
                with self.assertRaises(Refusal):
                    await trials.decide(self.s, self.actor, uid, self.send_body(current), preview=True)
                self.assertEqual(await self.s.scalar(select(func.count()).select_from(TallyDraft)), 0)
        origin.evidence = original
        await self.s.commit()
        restored = learning.view(await learning.study(self.s, self.actor, uid))
        self.assertEqual(restored, again)

    async def test_method_change_keeps_previous_receipt_without_reserving_a_new_action(self):
        from app.db.models_tally import TallyLearningAction as Action
        signed = await self.command(await self.start(), "register")
        uid = signed["id"]
        body = trials.Trial(request_id=new_id(), revision=signed["revision"])
        original = await trials.trial(self.s, self.actor, uid, body)
        total = select(func.count()).select_from(Action).where(Action.study_id == uid)
        before = await self.s.scalar(total)
        with patch.object(learning_turn, "implementation", return_value="99.0.0"):
            old = await trials.trial(self.s, self.actor, uid, body)
            self.assertFalse(old["progress"]["can_submit"] or old["progress"]["verification"]["ready"])
            self.assertTrue(old["progress"]["trial_readonly"])
            self.assertNotIn("registration", old["progress"])
            self.assertEqual(old["trial"], original["trial"])
            self.assertEqual(old["resources"], original["resources"])
            with self.assertRaises(Refusal) as denied:
                await self.compute(old)
            self.assertEqual(denied.exception.code, "prior_method")
            self.assertEqual(await self.s.scalar(total), before)

    async def test_missing_event_chain_in_this_version_is_not_an_old_method(self):
        first = await self.start()
        task = await learning.study(self.s, self.actor, first["id"])
        from app.db.models_tally import TallyLearningEvent
        self.assertNotIn("learning_events", task.state)
        await self.s.delete(await self.s.scalar(select(TallyLearningEvent).where(TallyLearningEvent.study_id == task.id)))
        await self.s.commit()
        blocked = learning.view(await learning.study(self.s, self.actor, first["id"]))
        progress = blocked["progress"]
        self.assertFalse(progress["can_submit"] or progress["verification"]["ready"])
        self.assertTrue(progress["trial_readonly"])
        self.assertFalse(progress["verification"]["trial_basis"] or progress["verification"]["probe_basis"])
        self.assertEqual(progress["verification"]["gaps"], [{"reason": "invalid_history"}])
        with self.assertRaises(Refusal) as denied:
            await self.command(first, "register")
        self.assertEqual(denied.exception.code, "invalid_history")

    async def test_measured_question_survives_replay_without_reopening_after_defer(self):
        raw = proposed()
        raw["question"] = "?"
        other = dict(meaning="op2", quote="γδ", population=dict(field="x", op="eq", values=["x"]),
                     left=dict(op="count", field=None, where=None), right=None)
        raw["variants"].append(other)
        with self.transport(raw):
            first = await learning.begin(self.s, self.actor, self.request())
        self.assertFalse(first["progress"]["can_submit"])
        self.assertEqual(first["progress"]["status"], "interview")
        self.assertTrue(first["question"])
        effort = first["progress"]["effort"]
        self.assertEqual(effort["asked"], 1)
        self.assertEqual(effort["distinct"], 1)
        self.assertEqual(effort["current"], {"necessary": 1})
        self.assertEqual(effort["impact"]["changed_rows"], 1)
        self.assertEqual(effort["impact"]["eligibility"], 1)
        self.assertEqual(effort["impact"]["values"], 0)
        self.assertTrue(effort["impact"]["value_changed"])
        self.assertEqual(effort["impact"]["period"], first["trial"]["feedback"]["period"])
        reg = first["progress"]["registration"]
        body = learning.Continue(revision=first["revision"], request_id=new_id(), issue_id=reg["issue_id"],
                                 selection=dict(action="defer", version=reg["version"]))
        later = await learning.respond(self.s, self.actor, first["id"], body)
        duplicate = await learning.respond(self.s, self.actor, first["id"], body)
        self.assertEqual(duplicate, later)
        self.assertFalse(later["progress"]["can_submit"] or later["question"])
        self.assertNotEqual(later["progress"]["status"], "interview")
        cost = later["progress"]["effort"]
        self.assertEqual((cost["asked"], cost["distinct"], cost["deferred"]), (1, 1, 1))
        self.assertIsNone(cost["current"])
        self.assertNotIn("impact", cost)
        manual = await self.compute(later)
        self.assertFalse(manual["progress"]["can_submit"] or manual["question"])
        self.assertNotIn("trial_readonly", manual["progress"], manual["progress"]["verification"]["gaps"])
        self.assertEqual({r["execution_id"] for r in manual["trial"]["receipts"]}, {manual["resources"]["action"]})
        self.assertEqual(manual["resources"]["used"]["reads"], later["resources"]["used"]["reads"] + 1)
        self.assertEqual(manual["progress"]["effort"]["asked"], 1)
        self.assertEqual(manual["progress"]["effort"]["current"], {"necessary": 1})
        self.assertNotIn("impact", manual["progress"]["effort"])
        second = await self.compute(manual)
        self.assertEqual(second["resources"]["used"]["reads"], manual["resources"]["used"]["reads"])
        self.assertEqual(second["progress"]["effort"], manual["progress"]["effort"])
        self.assertFalse(second["progress"]["can_submit"] or second["question"])
        registered = await self.command(second, "register")
        cost = (await self.compute(registered))["progress"]["effort"]
        self.assertEqual(cost["current"], {"confirmed": 1})
        self.assertEqual((cost["registrations"], cost["observations"], cost["asked"]), (1, 0, 1))

    async def test_unlinked_interview_usage_is_unknown_instead_of_zero(self):
        from app.db.models_tally import TallyLearningAction as Action
        first = await self.start()
        action = await self.s.get(Action, first["resources"]["action"])
        action.usage = dict(action.usage, interview=True, inquiry_question=new_id())
        await self.s.commit()
        later = learning.view(await learning.study(self.s, self.actor, first["id"]))
        self.assertIsNone(later["progress"]["effort"])
        self.assertFalse(later["progress"]["can_submit"])

    async def test_missing_historical_supplement_meter_cannot_be_reported_as_free(self):
        from app.db.models_tally import TallyLearningAction as Action
        first = await self.start()
        body = learning.Continue(request_id=new_id(), revision=first["revision"], response="ζ",
                                 scope="T1", answer_kind="decision", issue_id=first["progress"]["issue_id"],
                                 consent=self.request().consent)
        with self.transport(proposed()):
            response = await learning.respond(self.s, self.actor, first["id"], body)
        deferred = await self.command(response, "defer")
        self.assertEqual(deferred["progress"]["effort"]["supplements"], 1)
        used = await self.s.get(Action, response["resources"]["action"])
        self.assertIn("supplement", used.usage)
        used.usage = {k: v for k, v in used.usage.items() if k != "supplement"}
        await self.s.commit()
        current = learning.view(await learning.study(self.s, self.actor, first["id"]))
        self.assertFalse(current["progress"]["can_submit"] or current["progress"]["verification"]["ready"])
        self.assertEqual(current["answers"], response["answers"])
        self.assertIsNone(current["progress"]["effort"])

    async def test_registered_submission_replay_and_withdrawal(self):
        fresh = await self.start()
        uid = fresh["id"]
        with self.assertRaises(Refusal):
            await trials.decide(self.s, self.actor, uid, self.send_body(fresh))
        self.assertEqual(await self.s.scalar(select(func.count()).select_from(TallyDraft)), 0)
        signed = await self.command(fresh, "register")
        checked = await self.compute(signed)
        self.assertTrue(checked["progress"]["can_submit"])
        self.assertEqual(checked["trial"]["feedback"]["results"][0]["value"], "2")
        repeated = await self.compute(checked)
        self.assertTrue(repeated["progress"]["can_submit"])
        self.assertEqual(checked["progress"]["verification"]["plan"], repeated["progress"]["verification"]["plan"])
        with patch.object(active_learning, "hint_offset", return_value=-1):
            reopened = learning.view(await learning.study(self.s, self.actor, uid))
            self.assertEqual(repeated["progress"]["verification"], reopened["progress"]["verification"])
        body = self.send_body(repeated)
        await trials.decide(self.s, self.actor, uid, body, preview=True)
        draft = await trials.decide(self.s, self.actor, uid, body)
        same = await trials.decide(self.s, self.actor, uid, body)
        self.assertEqual(draft.id, same.id)
        self.assertEqual(await self.s.scalar(select(func.count()).select_from(TallyDraft)), 1)
        await governance._current_learning(self.s, governance.decode(draft.definition), pending=True)
        withdrawn = await self.command(repeated, "withdraw")
        with self.assertRaises(Refusal):
            await governance._current_learning(self.s, governance.decode(draft.definition), pending=True)
        with self.assertRaises(Refusal):
            await trials.decide(self.s, self.actor, uid, self.send_body(withdrawn), preview=True)
        restored = await self.command(withdrawn, "restore")
        self.assertNotEqual(restored["progress"]["registration"]["receipt"]["registration_id"],
                            signed["progress"]["registration"]["receipt"]["registration_id"])
        current = await self.compute(restored)
        self.assertTrue(current["progress"]["can_submit"])
        with self.assertRaises(Refusal):
            await governance._current_learning(self.s, governance.decode(draft.definition), pending=True)
        self.assertEqual(current["resources"]["used"]["model_dispatches"], 2)

    async def test_incomplete_or_wrong_external_evidence(self):
        checked = await self.compute(await self.command(await self.start(), "register"))
        self.assertTrue(checked["progress"]["can_submit"])
        draft = await trials.decide(self.s, self.actor, checked["id"], self.send_body(checked))
        for step in ("model", "binding"):
            await governance.review(self.s, self.actor, draft.id, step=step, reason="核对通过",
                                    fingerprint=draft.fingerprint)
        published = await governance.publish(self.s, self.actor, draft.id)
        self.assertTrue(published.row.manifest["trust_label"].startswith("L3"))
        fresh = await self.start()
        bad = await review_command(self.s, self.actor, fresh)
        self.assertTrue(bad.exception_dispositions)
        bad.exception_dispositions.pop()
        with self.assertRaises(Refusal) as err:
            await registry.register_v2(self.s, self.actor, bad)
        self.assertEqual(err.exception.code, "exception_coverage")
        with self.assertRaises(Refusal) as err:
            await self.command(fresh, "register", member="c")
        self.assertEqual(err.exception.code, "packet_changed")
        self.assertEqual(await self.s.scalar(select(func.count()).select_from(TallyDraft)), 1)

    async def test_auth_change_and_forged_projection(self):
        checked = await self.compute(await self.command(await self.start(), "register"))
        self.assertTrue(checked["progress"]["can_submit"])
        row = await learning.study(self.s, self.actor, checked["id"])
        mutated = deepcopy(row.state)
        mutated["locations"] = [[3, 5]]
        mutated["proposal"]["variants"][0]["quote"] = "γδ"
        altered = SimpleNamespace(**{k: getattr(row, k) for k in (
            "learning_head", "actor_id", "revision", "id", "registration_grant", "live_signature")}, state=mutated)
        self.assertFalse(learn_eligibility.current(altered))
        self.s.add(AuditEvent(action="user.update", subject_kind="user", subject_id=self.actor.user_id))
        await self.s.commit()
        reopened = learning.view(await learning.study(self.s, self.actor, checked["id"]))
        self.assertTrue(reopened["progress"]["can_submit"])
        with patch.dict("os.environ", {"AGENTLAB_TALLY_GRANT_GENERATION": "2"}):
            with self.assertRaises(Refusal):
                await trials.decide(self.s, self.actor, checked["id"], self.send_body(checked))

    async def test_search_disabled_does_not_promote_any_checkpoint(self):
        from contextlib import nullcontext

        async def verdict(item):
            task = await learning.study(self.s, self.actor, item["id"], item["revision"])
            current = learn_eligibility.assess(task)
            with patch.object(active_learning, "hint_offset", return_value=-1):
                replayed = learn_eligibility.assess(task)
                projected = learning.view(task)["progress"]["can_submit"]
            self.assertEqual(current, replayed)
            self.assertEqual(current["ready"], projected)
            self.assertEqual(projected, item["progress"]["can_submit"])
            return projected

        # Exercise both the full sequence and the same stored revision, not
        # only the predicate helper or a pair of uniformly rejected inputs.
        outcomes = []
        for disabled in (False, True):
            mask = patch.object(active_learning, "hint_offset", return_value=-1) if disabled else nullcontext()
            with mask:
                book = active_learning.Materials(dict(self.state, materials="x" * 500 + "ω"))
                page = await book.retrieve(query="ω")
                self.assertEqual(page["段落"][0][0], 0 if disabled else 400)
                results = []
                for member in ("b", "c"):
                    fresh = await self.start()
                    results.append(await verdict(fresh))
                    if member != "b":
                        with self.assertRaises(Refusal) as err:
                            await self.command(fresh, "register", member)
                        self.assertEqual(err.exception.code, "packet_changed")
                        await self.s.refresh(self.provider)
                        continue
                    signed = await self.command(fresh, "register", member)
                    results.append(await verdict(signed))
                    trial = await self.compute(signed)
                    results.append(await verdict(trial))
                    self.assertEqual(results[-1], member == "b")
                    results.append(await verdict(await self.command(trial, "withdraw")))
                outcomes.append(results)
        self.assertEqual(outcomes[0], [False, False, True, False, False])
        self.assertEqual(*outcomes)

    async def test_supplement_cannot_extend_original_or_act_as_registration(self):
        first = await self.start()
        old = await self.compute(await self.command(first, "register"))
        self.assertTrue(old["progress"]["can_submit"])
        issue = old["progress"]["issue_id"]
        new = learning.Continue(request_id=new_id(), revision=old["revision"], issue_id=issue,
                                response="ζ new information", scope="T1", answer_kind="decision",
                                consent=self.request().consent)
        with self.transport(proposed()):
            changed = await learning.respond(self.s, self.actor, old["id"], new)
        self.assertFalse(changed["progress"]["can_submit"])
        self.assertEqual(changed["progress"]["registration"]["status"], "open")
        self.assertEqual(changed["progress"]["effort"]["supplements"], 1)
        self.assertEqual(changed["progress"]["effort"]["registrations"], 1)
        self.assertNotEqual(changed["progress"]["issue_id"], issue)
        self.assertEqual(changed["materials"], first["materials"])
        self.assertEqual(changed["source_log"], first["source_log"])
        row = await learning.study(self.s, self.actor, old["id"])
        head = learn_signing.projection(row)
        entry, = head["current"]["answers"]
        self.assertEqual(entry["prior_head"], old["progress"]["registration"]["receipt"]["head"])
        self.assertEqual(entry["action"], head["action_id"])
        self.assertEqual(entry["response"], new.response)
        self.assertEqual(entry["issue_id"], issue)
        self.assertEqual(entry["actor"], self.actor.user_id)
        self.assertEqual(entry["kind"], "supplement")
        self.assertIsNone(registry.confirmed(row.state))
        with self.assertRaises(agent.Repair):
            active_learning.candidate(row.state, proposed(new.response))
        with self.assertRaises(Refusal):
            await learning.respond(self.s, self.actor, row.id, new.model_copy(
                update={"request_id": new_id(), "revision": changed["revision"]}))
        replay = await learning.respond(self.s, self.actor, row.id, new)
        self.assertEqual(replay["revision"], changed["revision"])
        self.assertEqual(replay["answers"], [entry])
        self.assertFalse(replay["progress"]["can_submit"])

    async def test_progress_is_a_projection_even_with_a_forged_display_cache(self):
        item = await self.start()
        task = await learning.study(self.s, self.actor, item["id"])
        expected = learning.view(task)["progress"]
        self.assertNotIn("progress", task.state)
        task.state["progress"] = dict(status="review", resume="forged", can_submit=True,
                                      issue_id="forged", verification={"ready": True})
        self.assertEqual(learning.view(task)["progress"], expected)
        self.assertFalse(expected["can_submit"])
        self.assertNotEqual(expected["status"], "review")

    async def test_reusable_registration_never_transfers_eligibility_and_parent_remains_live(self):
        from app.tally.host import learn_library

        parent = await self.compute(await self.command(await self.start(), "register"))
        self.assertTrue(parent["progress"]["reusable"])
        registration = parent["progress"]["registration"]["receipt"]["registration_id"]
        body = learn_library.Reuse(request_id=new_id(), revision=parent["revision"],
                                   registration_id=registration)
        with self.assertRaises(Refusal):
            await learn_library.reuse(self.s, self.actor, parent["id"],
                                      body.model_copy(update={"registration_id": "a" * 64}))
        child = await learn_library.reuse(self.s, self.actor, parent["id"], body)
        self.assertNotEqual(child["id"], parent["id"])
        self.assertNotIn("trial", child)
        self.assertEqual(child["progress"]["registration"]["status"], "open")
        self.assertFalse(child["progress"]["can_submit"])
        self.assertNotEqual(child["progress"]["issue_id"], parent["progress"]["issue_id"])
        replay = await learn_library.reuse(self.s, self.actor, parent["id"], body)
        self.assertEqual(replay["id"], child["id"])
        current = await self.compute(await self.command(child, "register"))
        self.assertTrue(current["progress"]["can_submit"])
        self.assertFalse(current["progress"]["reusable"])
        self.assertEqual(current["progress"]["verification"]["dependencies"]["source_registration"], registration)

        withdrawn = await self.command(parent, "withdraw")
        after = learning.view(await learning.study(self.s, self.actor, current["id"]))
        self.assertFalse(after["progress"]["can_submit"])
        with self.assertRaises(Refusal):
            await trials.decide(self.s, self.actor, current["id"], self.send_body(current), preview=True)
        replacement = await self.compute(await self.command(withdrawn, "restore"))
        self.assertTrue(replacement["progress"]["can_submit"])
        after_restore = learning.view(await learning.study(self.s, self.actor, current["id"]))
        self.assertFalse(after_restore["progress"]["can_submit"])

    async def test_exploration_and_batch_control_have_no_submit_path(self):
        raw = proposed()
        raw["roster"] = None
        for total in (2, 7):
            src = DataSource(id=new_id(), name="control" + str(total), kind="sqlite", readonly=True, origin="upload")
            data = f"day,count\n2026-01-01,{total}\n".encode()
            await table_versions.publish_upload(self.s, src, data, "daily.csv")
            await self.s.refresh(src)
            table, = src.schema_cache["tables"]
            self.choices.append(learning.Source(source_id=src.id, table=table))
        with self.transport(raw):
            start = await learning.begin(self.s, self.actor, self.request())
        self.assertFalse(start.get("trial"))
        self.assertTrue(start["progress"]["observation_allowed"])
        reg = start["progress"]["registration"]
        option, = reg["options"]
        period = dict(start="2026-01-01", end="2026-01-02")
        choice = dict(version=reg["version"], option_id=option["id"], item_ids=[i["id"] for i in option["items"]])

        async def run(current, observation):
            body = trials.Trial(request_id=new_id(), revision=current["revision"],
                                period=period, observation=observation)
            return await trials.trial(self.s, self.actor, start["id"], body)

        for wrong in (None, dict(choice, item_ids=choice["item_ids"][1:]), dict(choice, option_id="unknown")):
            with self.assertRaises(Refusal):
                await run(start, wrong)
        item = start
        for batch, expected in [(None, "L1"), (dict(table="T3", day="day", count="count"), "L2"),
                                (dict(table="T4", day="day", count="count"), "L1")]:
            item = await run(item, dict(choice, batch=batch))
            self.assertFalse(item["progress"]["can_submit"])
            self.assertEqual(item["progress"]["verification"]["levels"], [expected])
            result, = item["trial"]["feedback"]["results"]
            self.assertEqual(result["value"], "2")
            self.assertIsNone(result["proof"]["expected"])
            self.assertFalse(result["proof"]["complete"])
            with self.assertRaises(Refusal):
                await trials.decide(self.s, self.actor, start["id"], self.send_body(item), preview=True)
        self.assertEqual(await self.s.scalar(select(func.count()).select_from(TallyDraft)), 0)

    async def test_independent_keys_require_matching_evidence_for_l3(self):
        trial = await self.compute(await self.command(await self.start(), "register"))
        self.assertTrue(trial["progress"]["can_submit"])
        self.assertEqual(trial["progress"]["verification"]["levels"], ["L3"])
        with self.assertRaises(Refusal) as exc:
            await self.command(await self.start(), "register", "c")
        self.assertEqual(exc.exception.code, "packet_changed")

    async def test_reverse_inventory_does_not_disappear_with_a_shorter_quote(self):
        from app.tally.host import learn_inventory
        base = self.request()
        base.materials = "αβ γδ\nω"
        with self.transport(proposed()):
            first = await learning.begin(self.s, self.actor, base)
        checked = await self.compute(await self.command(first, "register"))
        scan = checked["progress"]["verification"]["inventory"]
        self.assertEqual(scan["semantic_coverage"], "unknown")
        self.assertEqual(scan["unproved_columns"], 0)
        self.assertGreaterEqual(scan["common_omissions"], 1)
        self.assertIn({"source": "original", "position": {"start": 6, "end": 7}}, scan["pending"])
        row = await learning.study(self.s, self.actor, checked["id"])
        state = deepcopy(row.state)
        signed = registry.confirmed(state)
        state["locations"] = [[0, 1]]
        state["proposal"]["variants"][0]["quote"] = "α"
        shorter = learn_inventory.audit(checked["id"], state, signed)
        self.assertEqual(scan["version"], shorter["version"])
        self.assertEqual(scan["units"], shorter["units"])
        self.assertEqual(scan["unproved_columns"], shorter["unproved_columns"])
        mapping = state["trial"]["receipts"][0]["layout"]["0"][1]
        a, b = list(mapping)[:2]
        mapping[a], mapping[b] = mapping[b], mapping[a]
        with self.assertRaises(Refusal):
            learn_inventory.audit(checked["id"], state, signed)

    async def test_no_open_question_before_a_verifiable_contrast(self):
        calls = []
        def respond(messages):
            calls.append(len(messages))
            return {"question": "?"} if len(calls) == 1 else proposed()
        with self.transport(respond):
            task = await learning.begin(self.s, self.actor, self.request())
        self.assertEqual(len(calls), 3)
        self.assertEqual(task["question"], "")
        self.assertFalse(task["progress"]["can_submit"])
        self.assertEqual(task["resources"]["used"]["interviews"], 0)
        self.assertEqual(task["trial"]["feedback"]["results"][0]["value"], "2")
        self.assertFalse(task["inquiry"]["ask"])

    async def test_unreserved_or_mismatched_turn_never_invokes_proposal_or_reads_data(self):
        from agentlab_harness.agent.structured import invocation_meter
        req = self.request()
        state = self.state
        turn = learning_turn.Turn(self.s, self.actor, state, None, req, "begin")

        async def denied(candidate, data):
            with self.assertRaises(Refusal) as caught:
                await active_learning.run(self.s, self.actor, data, req.consent, candidate)
            self.assertEqual(caught.exception.code, "unreserved_turn")

        with patch.object(agent, "ask") as model, patch.object(trials, "evaluate") as read:
            await denied(object(), state)
            await denied(turn, state)
            await turn.reserve()
            try:
                with turn.model_scope():
                    await denied(turn, state)
                    token = invocation_meter.set(turn.invoke)
                    try:
                        await denied(turn, deepcopy(state))
                    finally:
                        invocation_meter.reset(token)
            finally:
                await self.s.rollback()
            model.assert_not_called()
            read.assert_not_called()

    async def test_model_calls_and_metered_diagnostic_do_not_replace_registration(self):
        task = await self.start()
        self.assertEqual(task["resources"]["used"]["model_dispatches"], 2)
        self.assertEqual(task["resources"]["used"]["reads"], 1)
        self.assertNotIn("approved", task)
        confirmed = await self.command(task, "register")
        self.assertEqual(confirmed["resources"]["used"]["model_dispatches"], 2)
        renewed = await self.compute(confirmed)
        self.assertTrue(renewed["progress"]["can_submit"])
        self.assertEqual(renewed["resources"]["used"]["model_dispatches"], 2)
        self.assertEqual(renewed["trial"]["feedback"]["results"][0]["value"], "2")
        withdrawn = await self.command(renewed, "withdraw")
        self.assertFalse(withdrawn["progress"]["can_submit"])
        self.assertEqual(await self.s.scalar(select(func.count()).select_from(TallyDraft)), 0)

    async def test_unsupported_source_claim_requests_a_specific_correction(self):
        raw = proposed()
        raw["roster"] = None
        raw["grounding"] = dict(version=1, claims=[
            dict(kind="source", quote="αβ", slot="roster", table="unsupported-source")])
        with self.assertRaises(agent.Repair) as caught:
            active_learning.candidate(self.state, raw)
        self.assertIn("grounding.claims.0", str(caught.exception))
        self.assertNotIn("unsupported-source", str(caught.exception))
        self.assertIn('"table": "T1"', str(caught.exception))

    async def test_repair_categories_are_per_step_and_do_not_grant_a_trial_or_count_as_an_interview(self):
        raw = proposed()
        raw["roster"] = None
        bad_source = dict(raw, grounding=dict(version=1, claims=[
            dict(kind="source", quote="αβ", slot="fact", table="untrusted-table")]))
        replies = iter([bad_source, dict(raw, axes=[]), raw, raw])
        with self.transport(lambda _: next(replies)):
            item = await learning.begin(self.s, self.actor, self.request())
        steps = item["audit"]["steps"]
        self.assertEqual([s["action"] for s in steps], ["repair", "repair", "submit", "independent"])
        self.assertEqual([s.get("repair_kind") for s in steps], ["source_binding", "proposal_schema", None, None])
        self.assertNotIn("untrusted-table", json.dumps(steps))
        self.assertEqual(item["resources"]["used"]["model_dispatches"], 4)
        self.assertEqual(item["resources"]["used"]["interviews"], 0)
        self.assertEqual(item["progress"]["effort"]["observations"], 0)
        self.assertNotIn("trial", item)
        self.assertFalse(item["progress"]["can_submit"])
        reread = learning.view(await learning.study(self.s, self.actor, item["id"]))
        self.assertEqual(reread["audit"]["steps"], steps)
        self.assertFalse(reread["progress"]["can_submit"])

    async def test_broken_json_does_not_repeat_indefinitely_or_echo_untrusted_text(self):
        async def handle(transport, request):
            if str(request.url) != "https://local.invalid/v1/chat/completions":
                raise AssertionError("unexpected route")
            return httpx2.Response(200, request=request, json={
                "id": "offline", "object": "chat.completion", "created": 1, "model": "offline",
                "choices": [dict(index=0, finish_reason="stop",
                                 message={"role": "assistant", "content": '{"private-notice":,}'})],
                "usage": {"prompt_tokens": 100, "completion_tokens": 100, "total_tokens": 200}})
        with patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", handle):
            item = await learning.begin(self.s, self.actor, self.request())
        self.assertFalse(item["progress"]["can_submit"])
        self.assertTrue(item["proposal_failed"])
        self.assertEqual(item["resources"]["used"]["model_dispatches"], 2)
        self.assertTrue(item["audit"]["steps"][-1]["repeated"])
        self.assertEqual([s["repair_kind"] for s in item["audit"]["steps"]], ["json_syntax", "json_syntax"])
        self.assertNotIn("private-notice", json.dumps(item["audit"]))

    async def test_format_retry_cannot_rewrite_answers_or_reset_usage(self):
        request = self.request()
        request.observed_only = True
        with self.transport({"name": "broken"}):
            first = await learning.begin(self.s, self.actor, request)
        self.assertTrue(first["proposal_failed"])
        self.assertFalse(first["progress"]["can_submit"])
        body = dict(request_id=new_id(), revision=first["revision"], retry_format=True, consent=request.consent)
        for extra in ({"response": "decide"}, {"share_values": True}, {"share_trial": True}, {"issue_id": "x"}):
            with self.assertRaises(ValidationError):
                learning.Continue(**body, **extra)
        raw = proposed()
        raw["roster"] = None
        self.verify_retry_format = True
        with self.transport(raw):
            second = await learning.respond(self.s, self.actor, first["id"], learning.Continue(**body))
        self.assertFalse(second["progress"]["can_submit"])
        self.assertTrue(second["progress"]["observation_allowed"])
        self.assertTrue(second["retry_of"])
        self.assertTrue(second["observed_only"])
        self.assertEqual(second.get("answers", []), [])
        self.assertEqual(second["materials"], first["materials"])
        self.assertEqual(second["resources"]["used"]["model_dispatches"],
                         first["resources"]["used"]["model_dispatches"] + 2)
        self.assertEqual(second["resources"]["used"]["interviews"], 0)
        self.assertEqual(second["resources"]["used"]["turns"], 2)
        self.assertEqual((await learning.study(self.s, self.actor, first["id"])).revision, second["revision"])
        body.update(revision=second["revision"], request_id=new_id())
        with self.assertRaises(Refusal) as invalid:
            await learning.respond(self.s, self.actor, first["id"], learning.Continue(**body))
        self.assertEqual(invalid.exception.code, "no_failed_proposal")

    async def test_difference_examples_are_json_before_persist_and_after_lookup(self):
        source = DataSource(id=new_id(), name="gapped", kind="sqlite", readonly=True, origin="upload")
        await table_versions.publish_upload(self.s, source, b"day,id\n2026-01-01,c\n2026-01-01,c\n", "gap.csv")
        await self.s.refresh(source)
        table, = source.schema_cache["tables"]
        self.choices[1] = learning.Source(source_id=source.id, table=table)
        with self.transport(proposed()):
            result = await learning.begin(self.s, self.actor, self.request())
        loaded = learning.view(await learning.study(self.s, self.actor, result["id"]))
        self.assertFalse(loaded["progress"]["can_submit"])
        self.assertEqual(loaded["trial"]["feedback"], result["trial"]["feedback"])
        issue = loaded["trial"]["feedback"]["results"][0]["issue"]
        self.assertEqual(issue["code"], "population_gap")
        self.assertEqual(issue["examples"]["missing"], [["2026-01-01", "c"]])
        self.assertEqual(issue["examples"]["duplicate_obligations"], [["2026-01-01", "c"]])
        self.assertEqual(issue["examples"]["extra"], [["2026-01-01", "a"], ["2026-01-01", "b"]])
        self.assertFalse(issue["proof"]["complete"])

    async def test_sealed_heuristic_scope_and_individual_positions(self):
        from contextlib import nullcontext
        rows = []
        for enabled in (True, False):
            with nullcontext() if enabled else active_learning.without_hints():
                book = active_learning.Materials(dict(self.state, materials="x" * 8000 + "ω"))
                page = book.context(SimpleNamespace(fresh=True))
                self.assertEqual(len(page["原文[位置，内容]"]), 2 if enabled else 1)
                page = await book.retrieve(query="ω")
                self.assertEqual(page["段落"][0][0], 7900 if enabled else 0)
                self.assertEqual(book.ranked, int(enabled))
                item = await self.start()
                self.assertIs(item["hint_receipt"]["enabled"], enabled)
                signed = await self.command(item, "register")
                report = (await self.compute(signed))["progress"]["verification"]
                self.assertTrue(report["ready"])
                rows.append({report["positions"][r["control"]]: r["state"] for r in report["proofs"]})
                self.assertEqual(len(rows[-1]), len(report["proofs"]))
                self.assertEqual(set(rows[-1].values()), {"proven"})
                loaded = learning.view(await learning.study(self.s, self.actor, item["id"]))
                self.assertEqual(loaded["hint_receipt"], item["hint_receipt"])
        self.assertEqual(*rows)
        self.assertTrue(active_learning.Materials(self.state).hints)

    async def test_retained_unknowns_only_in_explicit_observation(self):
        raw = proposed()
        raw.update(roster=None, unresolved=["pending", "pending"])
        for mode, request in [(False, self.request()), (True, self.request())]:
            with self.transport(raw):
                request.observed_only = mode
                start = await learning.begin(self.s, self.actor, request)
            progress = start["progress"]
            self.assertEqual(progress["observation_allowed"], mode)
            self.assertFalse(progress["can_submit"])
            reg = progress["registration"]
            self.assertEqual("register" in reg["actions"], not mode)
            option, = reg["options"]
            offer = dict(version=reg["version"], option_id=option["id"], item_ids=[i["id"] for i in option["items"]])
            pending = [i["id"] for i in progress["retained"]]
            self.assertEqual(len(set(pending)), 2 if mode else 0)

            async def explore(retained, control=None):
                body = trials.Trial(request_id=new_id(), revision=start["revision"],
                                    period=dict(start="2026-01-01", end="2026-01-02"),
                                    observation=dict(offer, retained=retained, batch=control))
                return await trials.trial(self.s, self.actor, start["id"], body)

            for missing in [[], ["invented"], pending[:1], pending[::-1]]:
                with self.assertRaises(Refusal) as caught:
                    await explore(missing)
                self.assertIn(caught.exception.code, ("observation_unresolved", "observation_scope"))
            if not mode:
                continue
            with self.assertRaises(Refusal) as rejected:
                await explore(pending, dict(table="T2", day="day", count="id"))
            self.assertEqual(rejected.exception.code, "observation_unresolved")
            item = await explore(pending)
            self.assertFalse(item["progress"]["can_submit"])
            self.assertEqual(item["progress"]["verification"]["levels"], ["L1"])
            self.assertEqual(item["proposal"]["unresolved"], raw["unresolved"])
            self.assertEqual(item["observation"]["decision"]["retained"], pending)
            cost = item["progress"]["effort"]
            self.assertEqual((cost["registrations"], cost["observations"], cost["retained"]), (0, 1, 2))
            self.assertEqual(cost["asked"], 0)
            self.assertIsNone(cost["current"])
            with self.assertRaises(Refusal):
                await trials.decide(self.s, self.actor, start["id"], self.send_body(item), preview=True)

    async def test_observed_only_scope_never_acquires_a_roster(self):
        state = structural()
        normal = registry.scope_of(state)
        state["observed_only"] = True
        self.assertNotEqual(registry.scope_of(state), normal)
        with self.assertRaises(agent.Repair):
            active_learning.candidate(state, proposed())
        self.assertFalse(registry.eligible_offer(state, {"original": proposed()}))

    async def test_proposal_repairs_use_public_paths_and_preserve_rejection(self):
        invalid = proposed()
        invalid["axes"] = []
        invalid["variants"][0]["left"]["field"] = "untrusted-raw-name"
        invalid["unexpected_property_1234"] = "sensitive_text"
        with self.transport(invalid):
            item = await learning.begin(self.s, self.actor, self.request())
        self.assertFalse(item["progress"]["can_submit"])
        self.assertFalse(item.get("proposal"))
        self.assertEqual(item["audit"]["error"], "agent_incomplete")
        first, second = item["audit"]["steps"]
        self.assertEqual(first["reason"], second["reason"])
        self.assertTrue(second["repeated"])
        self.assertEqual([first["repair_kind"], second["repair_kind"]], ["proposal_schema", "proposal_schema"])
        self.assertIn("dict_type", first["reason"])
        self.assertNotIn("untrusted-raw-name", first["reason"])
        self.assertNotIn("unexpected_property_1234", first["reason"])
        self.assertNotIn("sensitive_text", first["reason"])
        self.assertEqual(item["resources"]["used"]["model_dispatches"], 2)

    async def test_repair_exposes_grounding_path_then_allows_a_corrected_proposal(self):
        raw = proposed()
        raw["roster"] = None
        raw["grounding"] = dict(version=1, claims=[dict(slot="unknown_slot", kind="requirement", quote="αβ")])
        seen = []

        def reply(messages):
            seen.append(messages[-1]["content"])
            if len(seen) == 2:
                raw["grounding"]["claims"][0]["slot"] = "goal"
            return raw

        with self.transport(reply):
            item = await learning.begin(self.s, self.actor, self.request())
        self.assertIn("grounding.claims.0 value_error", seen[1])
        self.assertEqual(len(seen), 3)
        self.assertTrue(item["progress"]["observation_allowed"])
        self.assertFalse(item["progress"]["can_submit"])

    async def test_one_bound_action_can_guide_revision_using_original_model_budget(self):
        seen = []
        def respond(messages):
            body = json.loads(messages[-1]["content"])
            seen.append(body)
            if len(seen) == 1:
                return dict(proposed(), roster=None)
            if len(seen) == 2:
                menu = body["menu"]
                read = next(a for a in menu["actions"] if a["kind"] == "check_identity")
                return dict(action_id=read["action_id"], fingerprint=menu["fingerprint"])
            return proposed()
        req = self.request().model_copy(update={"share_values": True, "share_trial": True})
        with self.transport(respond):
            task = await learning.begin(self.s, self.actor, req)
        self.assertEqual(len(seen), 4)
        self.assertIn("summary", seen[2]["本次查证"])
        self.assertEqual(task["probes"][0]["status"], "observed")
        self.assertEqual(task["resources"]["used"]["model_dispatches"], 4)
        self.assertEqual(task["trial"]["feedback"]["results"][0]["value"], "2")
        self.assertFalse(task["progress"]["can_submit"])
        step, = task["investigations"]
        self.assertNotEqual(step["before"], step["after"])
        self.assertFalse(task["inquiry"]["ask"])
