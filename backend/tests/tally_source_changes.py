"""Source-change tests with three disjoint synthetic projections and no rights to sign."""
from copy import deepcopy

from app.tally.host import learn_dispositions, learn_registration, learning
from tests.m6_interviews import _projection


async def open_pair(flow, text, tables, *, day, key, quote):
    assert not flow.sources
    matching = dict(day=day, keys=[key])
    plan = dict(fact=dict(table="T1", **matching), roster=dict(table="T2", **matching),
                name="记录数", unit="份", axes={},
                variants=[dict(meaning="按日计数", quote=quote, left=dict(op="count"))])
    flow.plan = deepcopy(plan)
    async with flow.sessions() as session:
        for alias in tables:
            src, snap, choice = _projection(flow.folder / f"{alias}.sqlite", alias,
                                            {day: ["2033-07-09"] * 2, key: ["x", "y"]})
            session.add_all((src, snap))
            flow.sources.append(choice)
        await session.commit()
        flow.body = learning.Begin(materials=text, zone="UTC", consent=flow.consent, sources=flow.sources)
        flow.script(plan)
        view = await learning.begin(session, flow.actor, flow.body)
    before = await flow.reload(view)
    assert [v["table"] for v in before.state["tables"].values()] == list(tables)
    assert before.results[0]["value"] == "2"
    assert len({t["source_id"] for t in before.state["tables"].values()}) == len(tables)
    return before


async def supplement(flow, prior, body, *, proposal=None):
    previous = learn_dispositions.checklist(prior.state, prior.options[0])
    current = await flow.answer(prior, body, plan=proposal, kind="correction", scope="roster")
    assert current.state["answers"][-1]["response"] == body
    assert current.offer["confirmed_option"] is None
    assert learn_registration.coverage(current.state) is None
    check = learn_dispositions.checklist(current.state, current.options[0])
    assert check["version"] != previous["version"]
    paragraphs = check["paragraphs"]
    assert paragraphs[0]["text"] == prior.state["materials"]
    new = [p for p in paragraphs if p["source"] == "answer-"+current.event["action_id"]]
    assert [part["text"] for part in new] == body.splitlines()
    assert all(body[p["position"]["start"]:p["position"]["end"]] == p["text"] for p in new)
    assert any(x["path"] == f"answers[{len(current.state['answers'])-1}]" and x["kind"] == "unavailable"
               for x in check["differences"])
    assert current.results[0]["proof"]["membership"] == prior.results[0]["proof"]["membership"]
    return current, check
