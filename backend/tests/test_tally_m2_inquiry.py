"""Public, synthetic pre-interview checks. No model, admission or approval fixtures."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import current_mode
from app.auth.sessions import principal_of
from app.core.config import settings
from app.data import table_versions
from app.db.base import Base, new_id
from app.db.models import DataSource, Provider, User
from app.tally.contracts import Refusal, digest
from app.tally.host import (active_learning, agent, learning, learning_checks, learning_turn, trials,
                            learn_consequences as consequences, learn_inquiry as inquiry)


def atom(field, value):
    return dict(field=field, op="eq", values=[value])


def variant(population=None, left=None, right=None, quote="alpha"):
    return dict(meaning="option", quote=quote, population=population,
                left=dict(op="count", field=None, where=left),
                right=None if right is None else dict(op="count", field=None, where=right))


class Structural(unittest.TestCase):
    def test_effort_distinguishes_unknown_scope_and_post_confirmation_from_automatic_proof(self):
        from app.tally.host.learn_effort import _current
        self.assertIsNone(_current([]))
        self.assertEqual(_current([dict(status="unknown"), dict(status="deferrable"),
                                   dict(status="eliminated", reason="verified_registration"),
                                   dict(status="eliminated", reason="tsm_permutation")]),
                         dict(unknown=1, deferrable=1, confirmed=1, equivalent=1))

    def test_positions_do_not_collapse_fields(self):
        rules = [variant([[atom("x", v)]], [[atom("x", v)]]) for v in ("a", "b")]
        rows = consequences.compare(rules, scope="s", fingerprint="f", feedback=None)
        self.assertEqual({r["position"] for r in rows}, {"population.any[0].all[0]", "left.any[0].all[0]"})
        self.assertTrue(all(r["status"] == "unknown" and r["missing"] and not r["window"] for r in rows))

    def test_change_to_group_boundaries_is_not_reordering(self):
        a, b = atom("x", "a"), atom("y", "b")
        rules = [variant([[a, b]], []), variant([[a], [b]], [])]
        row, = consequences.compare(rules, scope="s", fingerprint="f", feedback=None)
        self.assertEqual(row["position"], "population.split[1]")
        self.assertEqual(row["status"], "unknown")

    def test_missing_witness_cannot_defer(self):
        results = [{"issue": {}}, {"issue": {}}]
        report = consequences.effects(results, [None, None], None)
        self.assertEqual(report["complete"], [False, False])
        self.assertEqual(report["pairs"][0]["status"], "missing_evidence")


class Offline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(settings, "data_dir", Path(tmp)))
        self.enterContext(patch.dict("os.environ", {"AGENTLAB_AUTH_MODE": "local"}))
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.s = await self.enterAsyncContext(async_sessionmaker(engine, expire_on_commit=False)())
        user = User(username="local-tech", role="admin", kind="person")
        self.provider = Provider(name=new_id(), kind="openai_compatible", base_url="https://local.invalid/v1",
                                 default_model="offline", enabled=True)
        self.s.add_all([user, self.provider])
        await self.s.commit()
        self.p = await principal_of(self.s, user, current_mode())

    async def reserve(self, *, gap=False, values=False, summary=False):
        choices = []
        facts = "d,k,x,y,z,n\n" + "".join(
            f"2026-01-01,k{i},{x},{y},{x},{n}\n"
            for i, (x, y, n) in enumerate([("a", "c", 1), ("a", "e", 2), ("b", "c", 1), ("b", "e", 2)]))
        roster = "day,id\n" + "".join(f"2026-01-01,k{i}\n" for i in range(5 if gap else 4))
        for name, content in (("observations", facts), ("members", roster)):
            src = DataSource(id=new_id(), name=name, kind="sqlite", readonly=True, origin="upload")
            await table_versions.publish_upload(self.s, src, content.encode(), name + ".csv")
            await self.s.refresh(src)
            table, = src.schema_cache["tables"]
            choices.append(learning.Source(source_id=src.id, table=table))
        self.state = dict(object="technical", zone="UTC", tables=await learning.tables(self.s, choices, self.p),
                          materials="alpha beta gamma")
        req = learning.Begin(materials=self.state["materials"], request_id=new_id(), zone="UTC", sources=choices,
                             share_values=values, share_trial=summary,
                             consent=agent.Consent(provider=self.provider.id, destination=agent.destination(self.provider),
                                                   approved=True))
        self.turn = learning_turn.Turn(self.s, self.p, self.state, None, req, "begin")
        await self.turn.reserve()

    def propose(self, variants, **extra):
        raw = dict(name="technical", unit="u", axes={}, types={}, question="proposal?", unresolved=[],
                   fact=dict(table="T1", day="d", keys=["k"]), roster=dict(table="T2", day="day", keys=["id"]),
                   variants=variants)
        raw.update(extra)
        self.state.update(active_learning.candidate(self.state, raw))

    async def evaluate(self, *, hook=True):
        # Only wire the two teams' integration point. Keep real qualification,
        # reduction, witness maps, Turn.evidence, reads and durable receipts.
        original = trials._feedback

        def linked(defs, old, results, witnesses, period):
            feedback = original(defs, old, results, witnesses, period)
            n = len(feedback["results"])
            if hook:
                feedback["effects"] = consequences.effects(results[:n], witnesses[:n], period)
            else:
                feedback.pop("effects", None)
            return feedback

        with patch.object(trials, "_feedback", linked):
            self.state["trial"] = await trials.evaluate(self.s, self.p, self.state, self.turn)
        return await inquiry.inspect(self.state, self.turn)

    async def test_crossed_factors_equal_total_different_members(self):
        await self.reserve()
        self.propose([variant(atom("x", a), atom("y", b)) for a in ("a", "b") for b in ("c", "e")])
        report = await self.evaluate()
        self.assertEqual(self.turn.resources["used"]["reads"], 1)
        self.assertTrue(report["ask"], report["gaps"])
        self.assertEqual(len(report["decisions"]), 2)
        for decision in report["decisions"]:
            self.assertEqual(decision["status"], "necessary")
            self.assertEqual(len(decision["comparisons"]), 2)
            for pair in decision["comparisons"]:
                self.assertFalse(pair["value"])
                self.assertEqual(pair["inputs"]["left"]["added"], 1)
                self.assertEqual(pair["inputs"]["left"]["removed"], 1)
                self.assertEqual(pair["changes"]["population"], 4 if decision["position"].startswith("population") else 0)
                self.assertTrue(pair["complete"])
        self.assertEqual(self.turn.usage["models"], [])

    async def test_same_window_and_receipt_reuse_are_scoped(self):
        await self.reserve()
        self.propose([variant(atom("x", "a")), variant(atom("z", "a"))])
        one = await self.evaluate()
        item, = one["decisions"]
        self.assertEqual(item["status"], "deferrable")
        self.assertFalse(one["ask"])
        self.assertEqual(item["window"]["period"], self.state["trial"]["feedback"]["period"])
        self.assertTrue(item["window"]["conditions"])
        self.assertEqual(item["window"]["zone"], "UTC")
        self.assertEqual(item["window"]["scope"], self.turn.vector)
        self.assertEqual(item["window"]["receipts"], digest(self.state["trial"]["receipts"]))
        self.assertIn("grant", item["invalidates"])
        self.assertIn("snapshots", item["invalidates"])
        self.assertIn("registration", {x["position"] for x in one["gaps"]})
        self.propose([variant(atom("x", "a"), quote="beta"), variant(atom("z", "a"), quote="gamma")])
        reread = await self.evaluate()
        self.assertEqual(self.turn.usage["reads"][-1]["status"], "reused")
        self.assertNotEqual(reread["fingerprint"], one["fingerprint"])
        self.assertEqual(reread["decisions"][0]["id"], item["id"])
        self.assertEqual(reread["decisions"][0]["status"], "deferrable")
        self.assertEqual(self.turn.resources["used"]["reads"], 1)

    async def test_proven_order_equivalence_keeps_norm_and_notices(self):
        await self.reserve()
        a, b = atom("x", "a"), atom("y", "c")
        self.propose([variant({"all": [a, b]}), variant({"all": [b, a]})],
                     unresolved=["pending"], issues=[dict(slot="population", kind="decision")])
        report = await self.evaluate()
        self.assertFalse(report["ask"])
        self.assertEqual(report["decisions"][0]["status"], "eliminated")
        self.assertEqual(report["decisions"][0]["reason"], "tsm_permutation")
        self.assertEqual({g["position"] for g in report["gaps"]},
                         {"notices[0]", "unresolved[0]", "registration"})

    async def test_non_crossed_decisions_never_isolate_each_other(self):
        await self.reserve()
        self.propose([variant(atom("x", x), atom("y", y)) for x, y in [("a", "c"), ("b", "e")]])
        report = await self.evaluate()
        self.assertEqual(len(report["decisions"]), 2)
        self.assertTrue(all(r["status"] == "unknown" and r["missing"] for r in report["decisions"]))
        self.assertFalse(report["ask"])

    async def test_partial_cross_identifies_effect_but_does_not_defer_other(self):
        await self.reserve()
        self.propose([variant(atom(x, "a"), atom("y", y)) for x, y in [("x", "c"), ("x", "e"), ("z", "c")]])
        report = await self.evaluate()
        self.assertEqual([x["status"] for x in report["decisions"]], ["necessary", "unknown"])
        self.assertTrue(all(x["missing"] for x in report["decisions"]))
        self.assertTrue(report["ask"])

    async def test_right_side_qualified_members_observable_with_equal_total(self):
        await self.reserve()
        self.propose([variant(None, atom("x", "a"), atom("y", y)) for y in ("c", "e")])
        report = await self.evaluate()
        decision, = report["decisions"]
        self.assertEqual(decision["position"], "right.any[0].all[0]")
        row, = decision["comparisons"]
        self.assertFalse(row["value"])
        self.assertEqual(row["inputs"]["right"]["removed"], 2)
        self.assertEqual(row["inputs"]["left"]["removed"], 0)
        self.assertEqual(row["changes"]["eligibility"], 4)
        self.assertTrue(report["ask"])

    async def test_value_change_without_membership_change(self):
        from app.tally.host.learn_effort import impact
        await self.reserve()
        other = variant()
        other["left"].update(op="sum", field="n")
        self.propose([variant(), other])
        report = await self.evaluate()
        first = report["decisions"][0]
        self.assertEqual(first["status"], "necessary")
        row, = first["comparisons"]
        self.assertTrue(row["value"])
        self.assertEqual(row["changes"]["values"], 2)
        self.assertEqual(row["changes"]["eligibility"], 0)
        self.assertTrue(row["inputs"]["left"]["total"])
        effect = impact(row, self.state["trial"]["feedback"]["period"])
        self.assertEqual((effect["changed_rows"], effect["eligibility"], effect["values"]), (2, 0, 2))

    async def test_overlapping_changes_do_not_double_count_or_justify_a_question(self):
        from app.tally.host.learn_effort import impact

        await self.reserve()
        # All four keys switch denominator eligibility. Two of those same
        # keys also change numerator input from 1 to 2. There are no controls
        # with just one of the two changes, so neither effect is isolated.
        first = variant(right=atom("y", "c"))
        second = variant(right=atom("y", "e"))
        second["left"].update(op="sum", field="n")
        self.propose([first, second])
        self.state["trial"] = await trials.evaluate(self.s, self.p, self.state, self.turn)
        feedback = self.state["trial"]["feedback"]
        delta = consequences._pair(feedback, 0, 1)
        self.assertEqual(delta["status"], "different")
        self.assertEqual(delta["inputs"]["left"]["changed"], 2)
        self.assertEqual(delta["inputs"]["right"]["removed"], 2)
        self.assertEqual(delta["inputs"]["right"]["added"], 2)
        effect = impact(delta, feedback["period"])
        self.assertEqual((effect["changed_rows"], effect["eligibility"], effect["values"]), (4, 4, 2))
        report = await inquiry.inspect(self.state, self.turn)
        self.assertEqual([d["status"] for d in report["decisions"]], ["unknown", "unknown"])
        self.assertFalse(report["ask"])

    async def test_different_denominator_structures_cannot_defer(self):
        await self.reserve()
        self.propose([variant(), variant(right=atom("y", "e"))])
        report = await self.evaluate()
        self.assertFalse(report["ask"])
        self.assertTrue(report["decisions"])
        self.assertTrue(all(item["status"] == "unknown" for item in report["decisions"]))

    async def test_missing_hook_is_unknown_even_if_totals_match(self):
        await self.reserve()
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))])
        report = await self.evaluate(hook=False)
        self.assertEqual(report["decisions"][0]["status"], "unknown")
        self.assertEqual(report["gaps"][0]["reason"], "incomplete_witnesses")
        self.assertFalse(report["ask"])

    async def test_no_model_assertion_or_unbound_read(self):
        await self.reserve()
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))])
        self.state["probes"] = [dict(status="observed", adopted=True)]
        self.state["inquiry"] = dict(ask=True)
        no_trial = await inquiry.inspect(self.state, self.turn)
        self.assertFalse(no_trial["ask"])
        self.assertEqual(no_trial["gaps"][0]["reason"], "trial_missing")
        self.assertFalse(no_trial["actions"])
        self.assertTrue((await self.evaluate())["ask"])
        trial = self.state["trial"]
        original = deepcopy(trial)
        from types import SimpleNamespace
        task = SimpleNamespace(id=self.turn.uid, revision=self.turn.revision, state=self.state)
        for corrupt in ("receipt", "summary", "method", "source", "copy"):
            self.state["trial"] = trial = deepcopy(original)
            if corrupt == "receipt":
                trial["receipts"][0]["row_count"] += 1
            elif corrupt == "summary":
                trial["feedback"]["effects"]["pairs"][0]["changes"]["scope"] += 1
            elif corrupt == "method":
                trial["method"] = "unknown"
            elif corrupt == "source":
                trial["vector"][next(iter(trial["vector"]))]["snapshot"] = "other"
            else:
                self.propose([variant(atom("x", "b")), variant(atom("x", "a"))])
                trial["rule"] = digest(self.state["proposal"])
            trial["binding"] = trials._binding(task, trial)
            result = await inquiry.inspect(self.state, self.turn)
            self.assertEqual(result["decisions"][0]["status"], "unknown", corrupt)
            self.assertFalse(result["ask"])

    async def test_no_alternative_preserves_issue_without_a_question(self):
        await self.reserve()
        self.propose([variant()])
        report = await self.evaluate()
        self.assertFalse(report["ask"])
        self.assertFalse(report["decisions"])
        self.assertIn("missing_contrast", {item["reason"] for item in report["gaps"]})

    async def test_verification_actions_use_server_parameters_and_existing_meter(self):
        await self.reserve(gap=True, values=True, summary=True)
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))])
        first = await inquiry.inspect(self.state, self.turn)
        trial, = first["actions"]
        self.assertEqual(trial["kind"], "trial")
        pick = dict(action_id=trial["action_id"], fingerprint=first["fingerprint"])
        for invalid in ({}, dict(pick, args={}), dict(pick, verified=True), dict(pick, action_id="x"),
                        dict(pick, fingerprint="old")):
            with self.assertRaises(Refusal):
                await inquiry.select(self.state, self.turn, invalid)
        self.assertEqual(await inquiry.select(self.state, self.turn, pick), trial)
        with self.assertRaises(Refusal):
            await inquiry.select(self.state, self.turn, pick)
        failed = await self.evaluate()
        self.assertEqual(trial["binding"]["read_key"], self.turn.usage["reads"][-1]["key"])
        self.assertFalse(failed["ask"])
        self.assertEqual(failed["decisions"][0]["status"], "unknown")
        self.assertEqual(failed["gaps"][0]["reason"], "incomplete_observation")
        self.assertTrue(all("issue" in result for result in self.state["trial"]["feedback"]["results"]))
        self.assertEqual([r["complete"] for r in failed["checks"]], [False, False])
        self.assertTrue(all(a["binding"]["obligations"] == [failed["gaps"][0]["id"]]
                            for a in failed["actions"]))
        menu = inquiry.menu(failed)
        self.assertEqual({row["kind"] for row in menu["actions"]},
                         {"profile", "check_identity", "check_correspondence"})
        self.assertTrue(all("args" not in row and type(row["binding"]) is str for row in menu["actions"]))
        tools = {t.name: t for t in learning_checks.make_tools(self.s, self.p, self.state, self.turn)}
        for kind in ("check_identity", "check_correspondence", "profile"):
            report = await inquiry.inspect(self.state, self.turn)
            choice = next(a for a in inquiry.menu(report)["actions"] if a["kind"] == kind)
            pick = dict(action_id=choice["action_id"], fingerprint=report["fingerprint"])
            op = await inquiry.select(self.state, self.turn, pick)
            returned = await tools[kind].ainvoke(op["args"])
            self.assertIn("summary", returned)
            self.assertEqual(op["binding"]["read_key"], self.turn.usage["reads"][-1]["key"])
            with self.assertRaises(Refusal):
                await inquiry.select(self.state, self.turn, pick)
        final = await inquiry.inspect(self.state, self.turn)
        self.assertEqual(final["stop"], "probe_limit")
        self.assertFalse(final["actions"])
        self.assertEqual(self.turn.resources["used"]["probes"], 3)
        self.assertEqual(self.turn.resources["used"]["trials"], 1)
        self.assertFalse(final["ask"])
        self.assertTrue(final["gaps"])

    async def test_no_read_or_interview_when_out_of_budget(self):
        await self.reserve(summary=True)
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))])
        first = await inquiry.inspect(self.state, self.turn)
        trial, = first["actions"]
        pick = dict(action_id=trial["action_id"], fingerprint=first["fingerprint"])
        self.turn.steps_left = 0
        with self.assertRaises(Refusal):
            await inquiry.select(self.state, self.turn, pick)
        self.assertEqual((await inquiry.inspect(self.state, self.turn))["stop"], "budget_exhausted")
        self.turn.interviews_left = 0
        result = await self.evaluate()
        self.assertFalse(result["ask"])
        self.assertEqual(result["stop"], "interview_limit")
        self.assertEqual(self.turn.resources["used"]["interviews"], 0)

    async def test_permission_binding_change_is_not_a_valid_choice(self):
        await self.reserve(summary=True)
        self.propose([variant()])
        report = await inquiry.inspect(self.state, self.turn)
        self.turn.share_trial = False
        with self.assertRaises(Refusal):
            await inquiry.select(self.state, self.turn,
                                 dict(action_id=report["actions"][0]["action_id"], fingerprint=report["fingerprint"]))
        self.assertFalse(self.turn.usage["reads"])

    async def test_pending_choice_is_not_evidence_or_a_new_allowance(self):
        await self.reserve(summary=True, values=True)
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))],
                     issues=[dict(slot="left", kind="fact")])
        old = await inquiry.inspect(self.state, self.turn)
        choices = {a["kind"]: dict(action_id=a["action_id"], fingerprint=old["fingerprint"])
                   for a in old["actions"]}
        await inquiry.select(self.state, self.turn, choices["trial"])
        waiting = await inquiry.inspect(self.state, self.turn)
        self.assertEqual(waiting["stop"], "awaiting_dispatch")
        self.assertFalse(waiting["actions"] or waiting["ask"])
        self.assertEqual(self.turn.resources["used"]["reads"], 0)
        self.assertEqual(waiting["decisions"][0]["status"], "unknown")
        current = await self.evaluate()
        self.assertEqual(current["decisions"][0]["status"], "necessary")
        self.assertEqual(current["stop"], "investigate")
        self.assertFalse(current["ask"])
        self.assertNotEqual(old["fingerprint"], current["fingerprint"])
        with self.assertRaises(Refusal):
            await inquiry.select(self.state, self.turn, choices["profile"])
        self.assertEqual(self.turn.resources["used"]["reads"], 1)

    async def test_recheck_frozen_receipt_with_hints_disabled_and_quotation_changed(self):
        await self.reserve()
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))])
        first = await self.evaluate()
        with patch.object(active_learning, "hint_offset", side_effect=AssertionError("no ranking")):
            self.assertEqual(await inquiry.inspect(self.state, self.turn), first)
            self.propose([variant(atom("x", "a"), quote="beta"), variant(atom("x", "b"), quote="gamma")])
            second = await self.evaluate()
        stable = ("id", "status", "position", "reason", "comparisons", "missing", "question_id")
        self.assertEqual([{k: d[k] for k in stable} for d in first["decisions"]],
                         [{k: d[k] for k in stable} for d in second["decisions"]])
        self.assertEqual(self.turn.resources["used"]["reads"], 1)
        self.assertEqual(first["ask"], second["ask"])

    async def test_source_disable_invalidates_pending_selection(self):
        await self.reserve(summary=True)
        self.propose([variant()])
        before = await inquiry.inspect(self.state, self.turn)
        handle = dict(action_id=before["actions"][0]["action_id"], fingerprint=before["fingerprint"])
        src = await self.s.get(DataSource, self.state["tables"]["T1"]["source_id"])
        src.enabled = False
        await self.s.flush()
        with self.assertRaises(Refusal) as refusal:
            await inquiry.select(self.state, self.turn, handle)
        self.assertEqual(refusal.exception.code, "scope_changed")
        self.assertFalse(self.turn.usage["reads"])

    async def test_model_only_question_and_missing_roster(self):
        await self.reserve(values=True)
        self.state.update(active_learning.candidate(self.state, {"question": "query?"}))
        report = await inquiry.inspect(self.state, self.turn)
        self.assertFalse(report["ask"] or report["actions"])
        self.assertEqual(report["gaps"][0]["reason"], "missing_proposal")
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))], roster=None)
        report = await inquiry.inspect(self.state, self.turn)
        self.assertTrue(report["ask"])
        self.assertEqual(report["question"], "proposal?")
        self.assertEqual(report["gaps"][0]["reason"], "missing_roster")
        self.assertEqual(report["decisions"][0]["status"], "unknown")
        self.assertNotIn("trial", {a["kind"] for a in report["actions"]})

    async def test_unusable_denominator_and_coverage_are_not_equivalence(self):
        await self.reserve()
        self.propose([variant(right=atom("x", x)) for x in ("a", "unobserved")])
        report = await self.evaluate()
        self.assertIn("issue", self.state["trial"]["feedback"]["results"][1])
        self.assertFalse(report["ask"])
        self.assertEqual(report["decisions"][0]["status"], "unknown")
        self.assertIsNone(report["decisions"][0]["window"])

    async def test_same_snapshots_do_not_certify_a_changed_registration(self):
        await self.reserve()
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))])
        self.assertTrue((await self.evaluate())["ask"])
        self.state["mandate"] = {"status": "confirmed", "signed": {"authority": "not-a-grant"}}
        report = await inquiry.inspect(self.state, self.turn)
        self.assertEqual(report["gaps"][0]["reason"], "registration_unverified")
        self.assertEqual(report["decisions"][0]["status"], "unknown")
        self.assertFalse(report["ask"] or report["actions"])

    async def test_no_new_probe_after_trial_without_share_trial(self):
        await self.reserve(values=True, gap=True)
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))])
        report = await self.evaluate()
        self.assertEqual(report["stop"], "share_not_granted")
        self.assertEqual(inquiry.menu(report)["actions"], [])
        self.assertFalse(report["ask"])

    async def test_missing_operand_proof_never_falls_back_to_total(self):
        await self.reserve()
        self.propose([variant(atom("x", "a")), variant(atom("z", "a"))])
        positive = await self.evaluate()
        self.assertEqual(positive["decisions"][0]["status"], "deferrable")
        damaged = deepcopy(self.state["trial"]["feedback"])
        damaged["results"][0]["proof"]["complete"] = False
        damaged["effects"]["result"] = digest(damaged["results"])
        item, = consequences.compare(self.state["proposal"]["variants"], scope="fixed",
                                     fingerprint="fixed", feedback=damaged)
        self.assertEqual(item["status"], "unknown")
        self.assertEqual(item["comparisons"][0]["status"], "missing_evidence")

    async def test_incomparable_structure_never_equates_even_with_both_complete(self):
        await self.reserve()
        ratio = variant()
        ratio["right"] = dict(op="count", field=None, where=None)
        self.propose([variant(), ratio])
        report = await self.evaluate()
        self.assertEqual([c["complete"] for c in report["checks"]], [True, True])
        single, = report["decisions"]
        self.assertEqual(single["status"], "unknown")
        self.assertEqual(single["comparisons"][0]["status"], "incomparable")
        self.assertIsNone(single["window"])
        self.assertFalse(report["ask"])

    async def test_condition_digest_includes_fixed_atoms_and_window(self):
        await self.reserve()
        results = []
        for x in ("a", "b"):
            a, b = atom("x", x), atom("y", "c")
            self.propose([variant({"all": [a, b]}), variant({"any": [a, b]})])
            report = await self.evaluate()
            decision, = report["decisions"]
            self.assertEqual(decision["position"], "population.split[1]")
            self.assertTrue(report["ask"])
            self.assertEqual(decision["comparisons"][0]["changes"]["scope"], 2)
            results.append(decision)
        self.assertNotEqual(results[0]["comparisons"][0]["condition"], results[1]["comparisons"][0]["condition"])
        self.assertNotEqual(results[0]["question_id"], results[1]["question_id"])

    async def test_read_depletion_and_finished_action_prevent_further_dispatch(self):
        await self.reserve(summary=True)
        self.propose([variant(atom("x", "a")), variant(atom("x", "b"))])
        self.turn.caps["reads"] = 1
        report = await self.evaluate()
        self.assertTrue(report["ask"])
        self.assertEqual(self.turn.resources["remaining"]["reads"], 0)
        self.state.pop("trial")
        self.assertEqual((await inquiry.inspect(self.state, self.turn))["stop"], "budget_exhausted")
        self.state.update(progress={"status": "interview"}, question=report["question"])
        await self.turn.finish(self.state)
        self.assertEqual(self.turn.resources["used"]["interviews"], 1)
        with self.assertRaises(Refusal):
            await inquiry.inspect(self.state, self.turn)
