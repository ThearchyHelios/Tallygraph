"""Preserved public review contracts on real study actions, no model or publication."""
from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import patch

from sqlalchemy import func, select

from app.db.base import new_id
from app.db.models_tally import TallyDraft
from app.tally.contracts import Refusal
from app.tally.host import governance, learning, learning_turn, trials
from app.tally.tsm import graph
from tests import test_tally_m1_registration as fixtures


class ReviewContracts(unittest.IsolatedAsyncioTestCase):
    # Use the same isolated, typed tables and the real reservation/transport boundary.
    asyncSetUp = fixtures.Offline.asyncSetUp
    transport = fixtures.Offline.transport
    request = fixtures.Offline.request
    start = fixtures.Joined.start
    command = fixtures.Joined.command
    compute = fixtures.Joined.compute
    send_body = fixtures.Joined.send_body

    async def test_approval_binds_the_original_material_and_the_exact_revision(self):
        signed = await self.command(await self.start(), "register")
        current = await self.compute(signed)
        self.assertTrue(current["progress"]["can_submit"])
        draft = await trials.decide(self.s, self.actor, current["id"], self.send_body(current))
        definition = graph.decode(draft.definition)
        await governance._current_learning(self.s, definition, pending=True)
        row = await learning.study(self.s, self.actor, current["id"])
        original = deepcopy(row.state)
        row.state = dict(original, materials=original["materials"] + " γ")
        await self.s.commit()
        with self.assertRaisesRegex(Refusal, "试算"):
            await governance._current_learning(self.s, definition, pending=True)
        row.state = original
        await self.s.commit()
        await governance._current_learning(self.s, definition, pending=True)
        latest = await self.compute(current)
        self.assertEqual(current["trial"]["feedback"], latest["trial"]["feedback"])
        with self.assertRaisesRegex(Refusal, "学习依据"):
            await governance._current_learning(self.s, definition, pending=True)

    async def test_manual_period_cannot_settle_the_registration_or_change_its_window(self):
        first = await self.start()
        signed = await self.command(first, "register")
        uid = signed["id"]
        period = signed["progress"]["registration"]["period"]
        altered = dict(period, end="2026-01-03")
        with self.assertRaises(Refusal) as bad:
            await trials.trial(self.s, self.actor, uid,
                               trials.Trial(revision=signed["revision"], period=altered, request_id=new_id()))
        self.assertEqual(bad.exception.code, "period_changed")
        blocked = learning.view(await learning.study(self.s, self.actor, uid))
        self.assertFalse(blocked["progress"]["can_submit"] or blocked["progress"]["verification"]["ready"])
        current = await self.compute(blocked)
        self.assertTrue(current["progress"]["can_submit"])
        withdrawn = await self.command(current, "withdraw")
        measured = await trials.trial(self.s, self.actor, uid,
                                      trials.Trial(revision=withdrawn["revision"], period=period, request_id=new_id()))
        self.assertFalse(measured["progress"]["can_submit"] or measured["progress"]["verification"]["ready"])
        self.assertEqual(measured["trial"]["feedback"]["period"], period)
        with self.assertRaises(Refusal):
            await trials.decide(self.s, self.actor, uid, self.send_body(measured), preview=True)
        self.assertEqual(await self.s.scalar(select(func.count()).select_from(TallyDraft)), 0)

    async def test_selection_recomputes_only_the_selected_alternative_and_pins_its_original(self):
        raw = fixtures.proposed()
        raw["question"] = "?"
        raw["variants"].append(dict(meaning="other", quote="γδ", population=dict(field="x", op="eq", values=["x"]),
                                    left=dict(op="count", field=None, where=None), right=None))
        with self.transport(raw):
            first = await learning.begin(self.s, self.actor, self.request())
        self.assertFalse(first["progress"]["can_submit"])
        self.assertEqual([r["value"] for r in first["trial"]["feedback"]["results"]], ["2", "1"])
        reg = first["progress"]["registration"]
        uid = first["id"]
        body = learning.Continue(issue_id=reg["issue_id"], revision=first["revision"], request_id=new_id(),
                                 selection=fixtures.confirmation(reg["version"], reg["options"][1]))
        signed = await learning.respond(self.s, self.actor, uid, body)
        self.assertFalse(signed["progress"]["can_submit"])
        self.assertNotIn("trial", signed)
        selected = await self.compute(signed)
        self.assertTrue(selected["progress"]["can_submit"])
        result = selected["trial"]["feedback"]
        self.assertEqual([r["value"] for r in result["results"]], ["1"])
        self.assertEqual(result["comparisons"], [])
        self.assertEqual(result["examples"], [])
        self.assertEqual(result["effects"]["pairs"], [])
        self.assertEqual(result["effects"]["complete"], [True])
        self.assertEqual({r["execution_id"] for r in selected["trial"]["receipts"]}, {selected["resources"]["action"]})
        repeated = await self.compute(selected)
        self.assertEqual(repeated["trial"]["feedback"], result)
        self.assertEqual(repeated["resources"]["used"]["reads"], selected["resources"]["used"]["reads"])
        with patch.object(learning_turn, "implementation", return_value="other/1.0.0"):
            old = learning.view(await learning.study(self.s, self.actor, uid))
            self.assertFalse(old["progress"]["can_submit"] or old["progress"]["verification"]["ready"])
            self.assertTrue(old["progress"]["trial_readonly"])
        self.assertEqual(await self.s.scalar(select(func.count()).select_from(TallyDraft)), 0)
