"""Metered, synthetic active-learning turns with a scripted transport and actual SQLite reads."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import sqlite3

import httpx2
import pytest

from app.db.base import new_id
from app.db.models import DataSource, SourceSnapshot
from app.db.models_tally import TallyLearningAction
from app.tally.contracts import digest
from app.tally.host import active_learning as active, learn_eligibility, learn_signing, learning, trials
from tests.m6_interviews import Revision, reply


BASE = "计算通行占比，单位 %。唯一键 node_id 和 seq。业务日 work_day。应报清单独立。"
RULE = "总体限定 pool=R。分子计数，排除 flag=X。分母只计 score>=5。"
QUESTION = "分母应包含分值恰为五的对象，还是只含高于五的对象？"
EITHER = "总体限定 pool=R。分子计数，排除 flag=X。分母按 score>=5 还是 score>5 待定。"
ALL = BASE + RULE

DAY = "2032-01-09"
KEYS = ["node_id", "seq"]
IDS = ["work_day", *KEYS]


def atom(field, op, value):
    return {"field": field, "op": op, "values": [value]}


def option(op="ge", quote=None):
    return dict(meaning="含边界" if op == "ge" else "不含边界", quote=quote or RULE,
                population=atom("pool", "eq", "R"),
                left=dict(op="count", field=None, where=atom("flag", "ne", "X")),
                right=dict(op="count", field=None, where=atom("score", op, 5)))


def plan(*, variants=None, question="", **kwargs):
    link = dict(day="work_day", keys=["node_id", "seq"])
    body = dict(name="通行占比", unit="%", fact=dict(table="T1", **link),
                roster=dict(table="T2", **link), axes={}, variants=variants or [option()],
                question=question, unresolved=[])
    return {**body, **kwargs}


def alternatives():
    return plan(variants=[option("ge", EITHER), option("gt", EITHER)], question=QUESTION)


def claim(slot, test, quote, **extra):
    return dict(slot=slot + "." + test["field"], kind="condition", op=test["op"], values=test["values"],
                quote=quote, **extra)


def bound(proposal, *claims):
    return dict(proposal, grounding=dict(version=1, claims=list(claims)))


def basic(text, where, *, population=None, **notes):
    return plan(unit="", variants=[dict(quote=text, meaning="计数", left=dict(op="count", where=where),
                                       population=population)], **notes)


def group(table="T1", *, where=None):
    return dict(tool="check_distribution", args=dict(table=table, columns=IDS, where=where,
                                                      types=dict(work_day="date", node_id="identity", seq="identity")))


def correspondence():
    return dict(tool="check_correspondence", args=dict(table="T1", keys=KEYS, day="work_day",
                other_table="T2", other_keys=KEYS, other_day="work_day"))


def retrieve(offset=0, query=""):
    return dict(tool="retrieve", args=dict(offset=offset, query=query))


def profile(*columns, table="T1"):
    return dict(tool="profile", args=dict(table=table, columns=list(columns)))


def rows(size=6, **overrides):
    def entry(i):
        return dict(work_day=DAY, other_day=DAY, node_id=f"node-{i//2}", seq=i%2+1, pool="RRRRBB"[i%6],
                    flag="XABQBA"[i%6], score=(5, 8, 4, 6, 6, 4)[i%6], amount=(2, 2, 9, 10, 9, 1)[i%6],
                    memo=("Y", "K", "H", "secret-code", "K", "H")[i%6])
    assert all(len(values) == size for values in overrides.values())
    return [dict(entry(i), **{col: values[i] for col, values in overrides.items()}) for i in range(size)]


async def dataset(flow, tables):
    """Use physical types from synthetic columns, including text or integer sequence numbers."""
    sid, pin = new_id(), new_id()
    file = flow.folder / f"{pin}.sqlite"
    catalog = {}
    with closing(sqlite3.connect(file)) as db, db:
        for table, data in tables:
            names = list(data[0])
            assert table.isidentifier() and all(k.isidentifier() for k in names)
            types = {k: "INTEGER" if any(type(r[k]) is int for r in data) else "TEXT" for k in names}
            columns = ", ".join(f'"{k}" {types[k]}' for k in names)
            db.execute(f'CREATE TABLE "{table}" ({columns})')
            db.executemany(f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in names)})',
                           [[r[k] for k in names] for r in data])
            catalog[table] = dict(columns=[dict(name=k, type=types[k]) for k in names])
    schema = {"tables": catalog}
    src = DataSource(id=sid, name=sid, kind="sqlite", readonly=True, origin="upload",
                     schema_cache=schema, current_snapshot_id=pin)
    snap = SourceSnapshot(id=pin, source_id=sid, db_path=str(file),
                          db_sha256=hashlib.sha256(file.read_bytes()).hexdigest(), schema_cache=schema)
    async with flow.sessions() as session:
        session.add_all([src, snap])
        await session.commit()
    choices = [learning.Source(source_id=sid, table=table) for table in catalog]
    flow.sources.extend(choices)
    return choices


def menu(purpose):
    async def choose(request):
        payload = json.loads(json.loads(request.content)["messages"][-1]["content"])
        choices = payload["menu"]
        chosen, = [a for a in choices["actions"] if a["purpose"] == purpose]
        answer = dict(action_id=chosen["action_id"], fingerprint=choices["fingerprint"])
        return httpx2.Response(200, json=reply(json.dumps(answer)), request=request)
    return choose


def sequence(flow, proposal, actions):
    assert not flow.transport.responses
    # Six requests exhaust the per-turn allowance. There is then no budget
    # for the host to request a separate extraction.
    if proposal is not None and len(actions) < 5:
        flow.script(proposal)
    elif proposal is not None:
        actions = [*actions, proposal]
    flow.transport.responses[:0] = [x if callable(x) else reply(json.dumps(x, ensure_ascii=False)) for x in actions]


class Active:
    def __init__(self, flow):
        self.flow = flow
        self.requests = []
        self.actions = []

    async def start(self, proposal=None, *, text=ALL, data=None, expected=None, actions=(), share=False,
                    trial=False, separate=False, spare=False):
        flow = self.flow
        data = rows() if data is None else data
        if expected is None:
            expected = [{k: r[k] for k in IDS} for r in data]
        tables = [("observed", data), ("expected", expected)]
        if spare:
            tables.append(("third", expected))
        if separate:
            choices = []
            for entry in tables:
                choices.extend(await dataset(flow, [entry]))
        else:
            choices = await dataset(flow, tables)
        flow.body = learning.Begin(materials=text, zone="UTC", consent=flow.consent, sources=choices,
                                   share_values=share, share_trial=trial, request_id=new_id())
        flow.plan = deepcopy(proposal)
        return await self._send(flow.body, proposal, actions)

    async def answer(self, before, text, proposal=None, *, actions=(), kind="decision", share=False, trial=False,
                     scope="", issue_id=None):
        body = learning.Continue(revision=before.view["revision"], request_id=new_id(), response=text, scope=scope,
                                 answer_kind=kind, share_values=share, share_trial=trial, consent=self.flow.consent,
                                 issue_id=before.view["progress"]["issue_id"] if issue_id is None else issue_id)
        after = await self._send(body, proposal, actions, before)
        assert after.state["answers"][-1]["response"] == text
        assert after.state["answers"][-1]["prior_head"] == before.event["head"]
        assert after.state["answers"][-1]["answer_kind"] == kind
        assert after.state["answers"][-1]["kind"] == "supplement"
        assert after.state["answers"][-1]["scope"] == scope
        assert after.state["answers"][-1]["issue_id"] == body.issue_id
        return after

    async def _send(self, body, proposal, actions, before=None):
        flow = self.flow
        start = len(flow.transport.requests)
        sequence(flow, proposal, actions)
        async with flow.sessions() as session:
            with active.without_hints():
                if before is None:
                    view = await learning.begin(session, flow.actor, body)
                else:
                    view = await learning.respond(session, flow.actor, before.view["id"], body)
        assert not view["progress"]["can_submit"] and not flow.transport.responses
        async with flow.sessions() as session:
            row = await learning.study(session, flow.actor, view["id"], view["revision"])
            assert not learn_eligibility.current(row) and not row.live_signature
            assert row.learning_head == learn_signing.projection(row)["head"]
            assert learning.view(row) == view
            rev = Revision(view, row.state["learning_events"])
            record = await session.get(TallyLearningAction, rev.event["action_id"])
            assert record.status == "saved" and record.actor_id == flow.actor.user_id
            assert record.usage["kind"] == ("answer" if before else "begin")
            assert record.study_id == view["id"] and record.revision == view["revision"]
            assert record.usage["attempt"] == 1 and not record.usage.get("registration")
            for check in view.get("probes", []):
                if check["status"] == "observed":
                    evidence = {k: check[k] for k in ("summary", "vector", "receipts")}
                    assert learn_eligibility.receipts_match(evidence)
                    assert any(r["kind"] == "probe" and r["digest"] == digest(evidence)
                               and r["complete"] and r["adopted"] for r in record.usage["reads"])
                elif check["status"] == "permission":
                    assert not body.share_values and record.usage["denied"]
                    assert not check.keys() & {"summary", "vector", "receipts"}
            self.actions.append(deepcopy(record.usage))
            if actual := view.get("trial"):
                assert learn_eligibility.receipts_match(actual)
                assert actual["binding"] == trials._binding(row, actual)
                assert actual["rule"] == digest(view["proposal"])
                assert any(r["kind"] == "trial" and r["adopted"] and r["complete"]
                           for r in record.usage["reads"])
        assert rev.event["kind"] == "propose" and not view["hint_receipt"]["enabled"]
        assert view["resources"]["used"]["registration_actions"] == 0
        assert not view["progress"]["verification"]["submit"]
        assert view["materials"] == flow.body.materials and "approved" not in view
        assert bool(view["question"]) == view["interview_open"] == (view["progress"]["status"] == "interview")
        requests = [json.loads(r.content)["messages"] for r in flow.transport.requests[start:]]
        assert 1 <= len(requests) == len(record.usage["models"]) <= 6
        assert all(m["dispatched"] for m in record.usage["models"])
        used = view["resources"]["used"]
        earlier = before.view["resources"]["used"]["model_dispatches"] if before else 0
        assert used["model_dispatches"] == used["model_returns"] == earlier + len(requests)
        assert all(sum(len(m["content"]) for m in row) <= 42000 for row in requests)
        self.requests.append(requests)
        if before:
            assert rev.events[:-1] == before.events
        if proposal is not None:
            assert rev.state["proposal"] == active.candidate(rev.state, proposal)["proposal"]
            assert rev.offer["status"] == "open" and rev.offer["confirmed_option"] is None
        return rev

    @property
    def context(self):
        return json.loads(self.requests[-1][0][-1]["content"])

    @property
    def trace(self):
        return self.actions[-1]["models"]

    @property
    def reads(self):
        return self.actions[-1]["reads"]


@pytest.fixture
def app(interview):
    return Active(interview)
