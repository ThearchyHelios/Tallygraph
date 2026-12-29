"""The primary context, source positions and current items retain distinct identities."""
import json

import pytest

from app.tally.host import active_learning, agent
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.test_tally_r5_decision_revision import joined, proposed


@pytest.fixture(params=[("装订", "mark", "P", "F"), ("曲目", "band", "G", "N")])
async def offer(request, interview):
    domain = request.param
    _, field, x, y = domain
    saved = await joined(interview, domain)
    return interview, saved, domain, f"分子排除 {field}={x}", f"分子排除 {field}={y}"


async def test_partial_answer_retains_interview_in_model_context(offer):
    flow, before, domain, one, two = offer
    text = one+"；"+two+" 暂缓。"
    after = await flow.answer(before, text, plan=proposed(flow, domain, (0,)))
    after.offered_only(before, 1)
    assert after.state["notices"] == before.state["notices"][1:]
    assert after.state["answers"][0]["issue_id"] == before.offer["issue_id"]
    assert any(g["position"] == "notices[0]" for g in after.state["inquiry"]["gaps"])
    after.charge(1)

    # Inspect the actual serialized primary input, not a reconstructed prompt.
    contexts = [json.loads(m["content"]) for request in flow.transport.requests
                for m in json.loads(request.content)["messages"] if m["role"] == "user"]
    key = "历次补充线索（不属于原文或签认）"
    current, = [c for c in contexts if key in c]
    assert current[key] == [dict(revision=2, issue_id=before.offer["issue_id"], answer_kind="decision",
                                 scope="", response=text)]
    assert current["原文[位置，内容]"] == [[0, before.state["materials"]]]
    assert current["剩余访谈"] == before.view["resources"]["remaining"]["interviews"]
    restored = await flow.reload(after.view)
    assert restored.state["notices"] == after.state["notices"]
    restored.charge(1)


@pytest.mark.parametrize("reverse", [True, False])
async def test_withdraw_one_answer_invalidates_only_its_own_evidence(offer, reverse):
    flow, before, domain, one, two = offer
    text = two+"；"+one if reverse else one+"；"+two
    both = await flow.answer(before, text, plan=proposed(flow, domain, (0, 1)))
    both.offered_only(before, 0)
    a, b = both.state["grounding"]["claims"]
    assert [c["quote"] for c in (a, b)] == [n["quote"] for n in before.state["notices"]]
    assert a["start"] != b["start"] and a["values"] != b["values"]
    items = [i for i in both.options[0]["items"] if i["label"].startswith("left.any[0].all[")]
    assert [i["value"]["values"] for i in items] == [a["values"], b["values"]]
    assert items[0]["id"] != items[1]["id"]

    remaining = proposed(flow, domain, (1,))
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(both.state, dict(remaining, grounding=proposed(flow, domain, (0, 1))["grounding"]))
    after = await flow.answer(both, "撤回原决定。", kind="correction", plan=remaining)
    after.offered_only(before, 2)
    assert after.state["notices"] == before.state["notices"][:1]
    assert after.state["grounding"]["claims"] == [b]
    assert items[1] in after.options[0]["items"] and items[0] not in after.options[0]["items"]
    assert after.view["progress"]["effort"]["withdrawn"] == 0
    assert (await flow.reload(after.view)).events[:-1] == both.events
    after.charge(1)
