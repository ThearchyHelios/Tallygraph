"""Same-batch synthetic tables, metered diagnostics and read-only replay."""
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import sqlite3

import pytest

from app.db.base import new_id
from app.db.models import DataSource, SourceSnapshot
from app.db.models_tally import TallyLearningAction
from app.tally.contracts import digest
from app.tally.host import active_learning, learn_eligibility, learn_signing, learning, trials
from tests.m6_interviews import Revision, reply

DAY = "2037-03-11"
PERIOD = {"start": DAY, "end": "2037-03-12"}


async def snapshot(flow, tables):
    """Materialize one synthetic upload. Separate calls produce separate source and snapshot IDs."""
    source_id, pin = new_id(), new_id()
    path = flow.folder / f"{pin}.sqlite"
    catalog = {}
    with closing(sqlite3.connect(path)) as db, db:
        for name, columns, rows in tables:
            assert name.isidentifier() and all(c.isidentifier() for c in columns)
            fields = ", ".join(f'"{c}" TEXT' for c in columns)
            db.execute(f'CREATE TABLE "{name}" ({fields})')
            db.executemany(f'INSERT INTO "{name}" VALUES ({",".join("?" for c in columns)})', rows)
            catalog[name] = dict(columns=[dict(name=c, type="TEXT") for c in columns])
    schema = dict(tables=catalog)
    # Display names are authorized catalog data. Never use a private ID as the test name.
    src = DataSource(id=source_id, name="catalog-" + new_id(), kind="sqlite", readonly=True, origin="upload",
                     schema_cache=schema, current_snapshot_id=pin)
    snap = SourceSnapshot(id=pin, source_id=source_id, db_path=str(path),
                          db_sha256=sha256(path.read_bytes()).hexdigest(), schema_cache=schema)
    async with flow.sessions() as session:
        session.add_all([src, snap])
        await session.commit()
    choices = [learning.Source(source_id=source_id, table=name) for name in catalog]
    flow.sources.extend(choices)
    return choices


async def reload_study(flow, view, kind="propose"):
    assert view["progress"]["can_submit"] is False
    assert view["progress"]["verification"]["submit"] is False
    assert not flow.transport.responses
    async with flow.sessions() as session:
        row = await learning.study(session, flow.actor, view["id"], view["revision"])
        event = learn_signing.projection(row)
        assert event["kind"] == kind and row.learning_head == event["head"]
        assert row.live_signature is None and not learn_eligibility.current(row)
        assert learning.view(row) == view
        with active_learning.without_hints():
            assert not learn_eligibility.current(row) and learning.view(row) == view
        action = await session.get(TallyLearningAction, event["action_id"])
        assert action.status == "saved" and action.study_id == row.id and action.revision == row.revision
        assert not action.usage.get("registration") and view["resources"]["used"]["registration_actions"] == 0
        if kind == "propose":
            assert view["hint_receipt"]["enabled"] is False and not view.get("proposal_failed")
            for entry in view["probes"]:
                if entry["status"] == "observed":
                    data = {k: entry[k] for k in ("summary", "vector", "receipts")}
                    assert learn_eligibility.receipts_match(data)
                    assert any(r["kind"] == "probe" and r.get("digest") == digest(data)
                               and r["adopted"] and r["complete"] for r in action.usage["reads"])
        if trial := view.get("trial"):
            assert learn_eligibility.receipts_match(trial)
            assert trial["binding"] == trials._binding(row, trial)
            assert trial["rule"] == digest(view["proposal"])
            linked = [view["tables"][proposal["table"]]
                      for role in ("fact", "roster") if (proposal := view["proposal"].get(role))]
            assert linked
            assert {(r["source_id"], r["snapshot"]) for r in trial["receipts"]} == {
                (item["source_id"], item["snapshot_id"]) for item in linked}
        return Revision(view, row.state["learning_events"])


async def start(flow, text, plan, tables, *, tools=(), values=False, share_trial=False):
    sources = await snapshot(flow, tables)
    flow.body = learning.Begin(materials=text, zone="UTC", sources=sources, consent=flow.consent,
                               share_values=values, share_trial=share_trial, request_id=new_id())
    flow.plan = deepcopy(plan)
    flow.script(plan)
    # A tool call or a rejected attempt precedes the proposal. The interview
    # transport owns the sequence of proposal and independent extraction.
    flow.transport.responses[:0] = [t if callable(t) else reply(json.dumps(t, ensure_ascii=False)) for t in tools]
    count = len(flow.transport.requests)
    async with flow.sessions() as session:
        with active_learning.without_hints():
            current = await learning.begin(session, flow.actor, flow.body)
    result = await reload_study(flow, current)
    assert current["resources"]["used"]["model_dispatches"] == len(flow.transport.requests) - count
    assert result.state["materials"] == text
    assert result.state["proposal"] == active_learning.candidate(result.state, plan)["proposal"]
    return result


async def supplement(flow, before, text, *, plan=None, kind="correction", tools=()):
    plan = flow.plan if plan is None else plan
    request = flow.request(before, text, kind=kind).model_copy(update={"share_values": flow.body.share_values})
    flow.script(plan)
    flow.transport.responses[:0] = [t if callable(t) else reply(json.dumps(t, ensure_ascii=False)) for t in tools]
    async with flow.sessions() as session:
        with active_learning.without_hints():
            view = await learning.respond(session, flow.actor, before.view["id"], request)
    after = await reload_study(flow, view)
    assert after.events[:-1] == before.events
    assert after.state["materials"] == before.state["materials"]
    assert after.state["proposal"] == active_learning.candidate(before.state, plan)["proposal"]
    assert after.state["answers"][-1]["response"] == text
    assert after.state["answers"][-1]["prior_head"] == before.event["head"]
    assert after.state["answers"][-1]["answer_kind"] == kind
    assert after.offer["issue_id"] != before.offer["issue_id"]
    return after


async def manual(flow, before, *, period=None, request_id=None):
    count = len(flow.transport.requests)
    body = trials.Trial(revision=before.view["revision"], request_id=request_id or new_id(), period=period)
    async with flow.sessions() as session:
        view = await trials.trial(session, flow.actor, before.view["id"], body)
    after = await reload_study(flow, view, "trial")
    assert after.events[:-1] == before.events
    assert view["revision"] == before.view["revision"] + 1
    assert view["trial"]["binding"] != before.state["trial"]["binding"]
    assert view["resources"]["used"]["model_dispatches"] == before.view["resources"]["used"]["model_dispatches"]
    assert len(flow.transport.requests) == count
    return after


async def conflict(flow, x, y, p, q, *, share_trial=False):
    day = "2033-07-09"
    rows = [(day, str(i), a, b) for i, (a, b) in enumerate(((p, q), (p, "other"), ("other", q),
                                                           ("other", "other")))]
    tables = [("records", ["stamp", "serial", x, y], rows),
              ("register", ["stamp", "serial"], [r[:2] for r in rows])]
    parts = [f"总体只纳入 {x}={rows[i][2]} 的记录。" for i in (0, 3)]
    text = ("统计记录数。records 为实际明细表。register 是独立应报清单。"
            "业务日 stamp。唯一键 serial。两表按相同业务日和完整标识逐项对应。" + "".join(parts))
    link = dict(day="stamp", keys=["serial"])
    plan = dict(name="记录数", unit="", fact=dict(table="T1", **link), roster=dict(table="T2", **link),
                axes={}, question=f"记录纳入条件应采用 {x}={p} 还是 {x}=other？", variants=[
                    dict(quote=quote, meaning=f"只纳入 {x}={code} 的记录", left=dict(op="count"),
                         population=dict(field=x, op="eq", values=[code]))
                    for quote, code in zip(parts, (p, "other"), strict=True)])
    before = await start(flow, text, plan, tables, share_trial=share_trial)
    assert before.view["progress"]["status"] == "interview"
    before.charge(1)
    assert [r["value"] for r in before.results] == ["2", "2"]
    assert before.results[0]["proof"]["membership"] != before.results[1]["proof"]["membership"]
    assert before.state["trial"]["feedback"]["comparisons"][0]["population_changed"] == 4
    return before


async def field_case(flow, domain, pairs, *, notice="", mapping=False, values=True, tools=(),
                     assignment=None, spare=False, background=False, wrong=False, inquiry=None):
    title, x, y = domain
    rows = [(DAY, f"K{i}", a, b) for i, (a, b) in enumerate(pairs)]
    table = ["stamp", "serial", x, y]
    schedule = [r[:2] for r in rows]
    if assignment:
        schedule = [(*k, v) for k, v in zip(schedule, assignment, strict=True)]
    tables = [("details", table, rows), ("schedule", table[:2] + ([y] if assignment else []), schedule)]
    if spare:
        tables.append(("extras", table, []))
    quote = f"第一输入按记录计数，第一输入只计 {x}=AA。"
    selector = f"{x} 与 {y} 中，实际同时包含 AA 和 BB 的那一列表示对应列。" if mapping else ""
    text = (f"计算{title}记录数。T1 为实际记录，T2 是独立应报清单。"
            "业务日 stamp。唯一键 serial。两表按业务日和完整标识逐项对应。" + selector + quote + notice)
    claims = [dict(kind="source", slot="fact", table="T1", quote="T1 为实际记录"),
              dict(kind="source", slot="roster", table="T2", quote="T2 是独立应报清单。"),
              dict(kind="identity", slot="time", field="stamp", quote="业务日 stamp。"),
              dict(kind="identity", slot="identity", field="serial", quote="唯一键 serial。"),
              dict(kind="condition", slot=f"left.{x}", table="T1", op="eq", values=["AA"], quote=quote)]
    if selector:
        claims.append(dict(kind="requirement", slot="goal", quote=selector))
    if assignment:
        claims.append(dict(kind="axis", slot=f"axes.{y}", field=y, table="T1", quote=notice))
    if notice and not background:
        claims.append(dict(kind="requirement", slot="scope", quote=notice))
    link = dict(day="stamp", keys=["serial"])
    plan = dict(name=title+"记录数", unit="", fact=dict(table="T1", **link), roster=dict(table="T2", **link),
                grounding=dict(version=1, claims=claims), axes={y: "组别"} if assignment else {},
                variants=[dict(quote=quote, meaning="符合条件的记录数", left=dict(
                    op="count", field=None, where=dict(field=x, op="eq", values=["AA"])))])
    if background:
        plan["aside"] = [dict(quote=notice, reason="历史说明")]
    if wrong:
        bad = deepcopy(plan)
        bad["variants"][0]["left"]["where"]["field"] = y
        tools = [*tools, bad, bad]
    if inquiry:
        # Both possible bindings are proposed. Only the host may decide which
        # diagnostic handles exist and determine their effective arguments.
        candidates = deepcopy(plan)
        alternate = deepcopy(plan["variants"][0])
        alternate["left"]["where"]["field"] = y
        alternate.update(meaning=f"待查 {y} 列", quote=selector)
        candidates["variants"].append(alternate)
        candidates["grounding"]["claims"][4]["variant"] = 1
        candidates["issues"] = [dict(kind="fact", slot="left", quote=selector)]
        candidates["question"] = f"第一输入应采用 {x} 还是 {y}？"
        tools = [*tools, candidates, inquiry]
    return await start(flow, text, plan, tables, tools=tools, values=values, share_trial=inquiry is not None)


@pytest.fixture(params=[("滤片", "shade", "backing"), ("排期", "stage", "room")], ids=["optics", "theatre"])
async def example(request, interview):
    async def make(pairs, **settings):
        return await field_case(interview, request.param, pairs, **settings)
    return make
