"""Synthetic, unsigned interviews. Only the model's transport is scripted.

No issue, vote, trial, user authority or event is supplied by the test. The
two SQLite projections are disposable and the actor only has builder access.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import socket
import sqlite3

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import current_mode
from app.auth.sessions import principal_of
from app.data import engine as data_engine
from app.db.base import Base, new_id
from app.db.models import DataSource, Provider, SourceSnapshot, User
from app.db.models_tally import TallyEvent, TallyLearningEvent
from app.providers import factory
from app.tally.contracts import Refusal, digest
from app.tally.host import (
    active_learning, agent, learn_eligibility, learn_registration, learn_signing, learning, learning_events,
)
from tests.test_tally_r4_guard_models import reply, wire  # noqa: F401


def predicate(field, op, value):
    return dict(field=field, op=op, values=[value])


def variant(meaning, quote, *, population=None, left=None, right=None):
    return dict(meaning=meaning, quote=quote, population=population,
                left=dict(op="count", where=left),
                right=dict(op="count", where=right) if right else None)


def draft(name, question, variants, **notes):
    link = dict(day="date", keys=["unit_id"])
    return dict(name=name, unit="%" if variants[0].get("right") else "", axes={},
                fact=dict(table="T1", **link), roster=dict(table="T2", **link),
                question=question, variants=variants, **notes)


def single(plan, index):
    """A fresh proposal from the scripted transport, with no operator action."""
    return dict(plan, variants=[plan["variants"][index]], question="")


def issue(slot, quote, question):
    return dict(slot=slot, quote=quote, kind="decision", question=question)


@dataclass
class Revision:
    view: dict
    events: list

    @classmethod
    async def load(cls, session, row, view):
        """Recover prior assertions from the reverse deltas, checking each normalized seal."""
        assert "learning_events" not in row.state
        changes = await session.scalars(select(TallyEvent.details).where(
            TallyEvent.subject_id == row.id, TallyEvent.kind == "study_revision"))
        history = {change["revision"]: change for change in changes}
        state = row.state
        events = []
        for entry in reversed(row.journal):
            if entry["revision"] < row.revision:
                state = learning.restore_prior(state, history[entry["revision"]])
            original = await session.get(TallyLearningEvent, entry["event_id"])
            projected = learning_events.project_row(original, learn_signing.facts(state))
            assert projected["head"] == state["review_basis"] == entry["head"]
            events.append(learning_events.RevisionView(entry, projected["current"]))
        return cls(view, list(reversed(events)))

    @property
    def event(self):
        return self.events[-1]

    @property
    def state(self):
        return self.event["payload"]

    @property
    def offer(self):
        return self.view["progress"]["registration"]

    @property
    def options(self):
        return self.offer["options"]

    @property
    def decisions(self):
        return self.state["inquiry"]["decisions"]

    @property
    def results(self):
        return self.state["trial"]["feedback"]["results"]

    def charge(self, count):
        assert self.view["resources"]["used"]["interviews"] == count
        assert sum(e.entry["payload"]["interview"] for e in self.events) == count
        effort = self.view["progress"]["effort"]
        assert effort["asked"] == effort["distinct"] == count

    def contrast(self, path):
        row, = [d for d in self.decisions if d["position"] == path]
        assert row["status"] == "necessary"
        assert any(c["status"] == "different" and c["complete"] for c in row["comparisons"])
        return row

    def offered_only(self, original, index):
        option, = self.options
        prior = original.options[index]
        assert option["execution"] == prior["execution"]
        assert option["items"] == prior["items"]
        assert option["id"] != prior["id"]
        assert self.state["proposal"]["variants"] == [original.state["proposal"]["variants"][index]]
        assert self.state["locations"] == [original.state["locations"][index]]
        assert self.results[0]["value"] == original.results[index]["value"]
        assert self.results[0]["proof"]["membership"] == original.results[index]["proof"]["membership"]


def _projection(path, table, columns):
    names = list(columns)
    assert all(name.isidentifier() for name in names)
    schema = ", ".join(f'"{k}" {"INTEGER" if isinstance(v[0], int) else "TEXT"}' for k, v in columns.items())
    with sqlite3.connect(path) as db:
        db.execute(f'CREATE TABLE "{table}" ({schema})')
        db.executemany(f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in names)})',
                       list(zip(*columns.values(), strict=True)))
        info = list(db.execute(f'PRAGMA table_info("{table}")'))
    db.close()
    catalog = dict(tables={table: dict(columns=[dict(name=r[1], type=r[2]) for r in info])})
    sid, pin = new_id(), new_id()
    source = DataSource(id=sid, name=sid, kind="sqlite", readonly=True, origin="upload",
                        schema_cache=catalog, current_snapshot_id=pin)
    snapshot = SourceSnapshot(id=pin, source_id=sid, db_path=str(path),
                              db_sha256=sha256(path.read_bytes()).hexdigest(), schema_cache=catalog)
    return source, snapshot, learning.Source(source_id=sid, table=table)


class Interview:
    def __init__(self, sessions, folder, transport, actor, consent):
        self.sessions, self.folder, self.transport = sessions, folder, transport
        self.actor, self.consent = actor, consent
        self.sources = []

    def script(self, plan, *, new_original=False):
        assert not self.transport.responses
        self.transport.responses.append(reply(json.dumps(plan, ensure_ascii=False)))
        # The second transport receives originals only. In particular it cannot
        # be scripted from a revision based on a withheld decision.
        blind = plan if new_original else self.plan
        self.transport.responses.append(reply(json.dumps(blind, ensure_ascii=False)))

    async def begin(self, materials, plan, columns, *, day="date", key="unit_id", tables=("items", "register")):
        self.plan = deepcopy(plan)
        count = len(next(iter(columns.values())))
        ids = {day: ["2033-07-09"] * count, key: [str(i) for i in range(count)]}
        async with self.sessions() as session:
            for name, data in zip(tables, ({**ids, **columns}, ids), strict=True):
                src, snap, choice = _projection(self.folder / f"{name}.sqlite", name, data)
                session.add_all((src, snap))
                self.sources.append(choice)
            await session.commit()
            self.body = learning.Begin(materials=materials, zone="UTC", consent=self.consent, sources=self.sources)
            self.script(plan)
            view = await learning.begin(session, self.actor, self.body)
        return await self.reload(view)

    def request(self, before, text, *, kind="decision", scope="", issue_id=None):
        return learning.Continue(revision=before.view["revision"], consent=self.consent,
                                 issue_id=before.offer["issue_id"] if issue_id is None else issue_id,
                                 response=text, answer_kind=kind, scope=scope)

    async def answer(self, before, text, *, plan=None, **fields):
        body = self.request(before, text, **fields)
        plan = self.plan if plan is None else plan
        expected = active_learning.candidate(before.state, plan)
        self.script(plan)
        async with self.sessions() as session:
            with active_learning.without_hints():
                assert active_learning.candidate(before.state, plan) == expected
                view = await learning.respond(session, self.actor, before.view["id"], body)
        after = await self.reload(view)
        assert after.state["proposal"] == expected["proposal"]
        assert after.state["locations"] == expected["locations"]
        assert after.state["hint_receipt"]["enabled"] is False
        assert after.events[:-1] == before.events
        assert after.state["materials"] == before.state["materials"]
        assert after.state["source_log"] == before.state["source_log"]
        assert after.state["answers"] == [*before.state.get("answers", []), dict(
            kind="supplement", response=text, actor=self.actor.user_id,
            revision=body.revision + 1, issue_id=body.issue_id, scope=body.scope,
            answer_kind=body.answer_kind, action=after.event["action_id"], prior_head=before.event["head"])]
        assert after.offer["issue_id"] != before.offer["issue_id"]
        assert after.offer["version"] != before.offer["version"]
        assert after.state["inventory"]["version"] != before.state["inventory"]["version"]
        return after

    async def reload(self, view):
        assert view["progress"]["can_submit"] is False
        assert not self.transport.responses
        async with self.sessions() as session:
            row = await learning.study(session, self.actor, view["id"], view["revision"])
            assert learn_eligibility.current(row) is False
            assert row.learning_head == learn_signing.projection(row)["head"]
            assert learn_registration.confirmed(row.state) is None
            saved = learning.view(row)
            assert saved == view
            with active_learning.without_hints():
                assert learn_eligibility.current(row) is False
                assert learning.view(row) == saved
            rev = await Revision.load(session, row, saved)
        assert rev.event["kind"] == "propose" and rev.event["actor_id"] == self.actor.user_id
        assert rev.offer["status"] == "open" and rev.offer["confirmed_option"] is None
        assert not rev.offer["receipt"]["registration_id"] and not rev.offer["actions"]
        assert rev.offer["receipt"]["head"] == rev.event["head"]
        assert rev.state["mandate"]["original"] == view["proposal"]
        assert rev.state["mandate"]["positions"] == view["locations"]
        assert rev.state["mandate"]["answers"] == digest(view.get("answers", []))
        for v, (a, b) in zip(view["proposal"]["variants"], view["locations"], strict=True):
            assert view["materials"][a:b] == v["quote"]
        used = view["resources"]["used"]
        assert used["registration_actions"] == 0
        assert used["model_adopted"] == used["model_dispatches"] == 2 * len(rev.events)
        assert rev.state["independent_extraction"]["status"] == "compared"
        assert rev.state["independent_extraction"]["second"] == rev.events[0]["payload"]["proposal"]
        assert view["progress"]["effort"]["supplements"] == len(rev.events) - 1
        assert view["progress"]["verification"]["submit"] is False
        assert any(g["reason"] == "current_independent_basis_required" for g in rev.state["inquiry"]["gaps"])
        assert learn_eligibility.receipts_match(rev.state["trial"])
        assert len(rev.state["trial"]["receipts"]) == 2
        assert all(r["proof"]["complete"] for r in rev.results)
        return rev

    async def stale(self, current, old, text="第二项", **fields):
        body = self.request(current, text, issue_id=old.offer["issue_id"], **fields)
        async with self.sessions() as session:
            with pytest.raises(Refusal) as failure:
                await learning.respond(session, self.actor, current.view["id"], body)
            assert failure.value.code == "stale_issue"
        await self.reload(current.view)


@pytest.fixture
async def interview(tmp_path, wire, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("Unexpected socket in offline study")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(factory, "_resolve_key", lambda _: "synthetic")
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with sessions() as session:
            user = User(username="synthetic-editor", role="builder", kind="person")
            provider = Provider(name=new_id(), kind="openai_compatible",
                                base_url="https://offline.invalid", default_model="unused")
            session.add_all([user, provider])
            await session.commit()
            await session.refresh(provider)
            consent = agent.Consent(provider=provider.id, destination=agent.destination(provider), approved=True)
            actor = await principal_of(session, user, current_mode())
        flow = Interview(sessions, tmp_path, wire, actor, consent)
        yield flow
        for choice in flow.sources:
            await data_engine.engines.invalidate(choice.source_id, broadcast=False)
    finally:
        await engine.dispose()
