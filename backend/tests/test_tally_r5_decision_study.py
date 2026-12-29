"""Reopen original interviews and compare actual members on synthetic projections."""
from copy import deepcopy

import pytest

from app.tally.host import learning
from tests.m6_interviews import interview, single, wire  # noqa: F401


def _contrast(field, a, b, role, plan):
    terms = [f"{field}={v}" for v in (a, b)]
    conflicts = role == "population"
    lines = ([f"总体限定 {term}。" for term in terms] if conflicts else
             [f"条件采用 {terms[0]} 还是 {terms[1]} 待定。"])
    text = ("统计记录数。records 为实际明细表。register 是独立应报清单。"
            "业务日 stamp。唯一键 serial。两表按相同业务日和完整标识逐项对应。" + "".join(lines))
    plan["question"] = ("总体" if conflicts else "条件") + f"按 {field} 的哪种解释执行？"
    plan["variants"] = []
    for i, code in enumerate((a, b)):
        v = dict(quote=lines[i if conflicts else 0], meaning=terms[i]+" 的记录", left=dict(op="count"))
        pred = dict(field=field, op="eq", values=[code])
        if conflicts:
            v["population"] = pred
        else:
            v["left"]["where"] = pred
        plan["variants"].append(v)
    return text, plan


def alternatives(t, role):
    """Also used by R8's disposable study fixture."""
    text, plan = _contrast(t.names[0], t.rows[0][2], t.rows[3][2], role, deepcopy(t.plan))
    return t.body.model_copy(update={"materials": text}), plan


@pytest.fixture
def study(request, interview):
    return interview, request.param


async def open_study(study, role):
    flow, (x, y, a, b) = study
    link = dict(day="stamp", keys=["serial"])
    base = dict(name="记录数", unit="", fact=dict(table="T1", **link), roster=dict(table="T2", **link), axes={})
    materials, plan = _contrast(x, a, "other", role, base)
    columns = {x: [a, a, "other", "other"], y: [b, "other", b, "other"]}
    before = await flow.begin(materials, plan, columns, day="stamp", key="serial", tables=("records", "register"))
    assert before.view["progress"]["status"] == "interview"
    assert [r["value"] for r in before.results] == ["2", "2"]
    assert before.results[0]["proof"]["membership"] != before.results[1]["proof"]["membership"]
    assert (before.state["locations"][0] != before.state["locations"][1]) == (role == "population")
    compare, = before.contrast(role+".any[0].all[0]")["comparisons"]
    assert compare["changes"]["members"] == 4 and not compare["value"]
    assert compare["changes"]["population"] == (4 if role == "population" else 0)
    assert before.state["proposal"]["question"] == plan["question"]
    before.charge(1)
    return await flow.reload(before.view)


async def historical(flow, before):
    calls = len(flow.transport.requests)
    async with flow.sessions() as session:
        replayed = await learning.begin(session, flow.actor, flow.body)
    assert len(flow.transport.requests) == calls
    assert replayed["historical"] and replayed["progress"]["status"] == "history"
    assert replayed["progress"]["can_submit"] is False
    assert not replayed["progress"]["issue_id"] and "registration" not in replayed["progress"]
    assert replayed["proposal"] == before.state["proposal"]
    assert replayed["trial"] == before.state["trial"]
    assert replayed["locations"] == before.state["locations"]


@pytest.mark.parametrize("study", [("dock", "crane", "pier", "hoist"), ("wood", "instrument", "maple", "viola")],
                         indirect=True)
@pytest.mark.parametrize("role,answer,valid", [
    ("population", "总体我选择第二项。", True),
    ("population", "我反对第二项。", False),
    ("left", "我选择第一输入的第二项。", True),
    ("left", "第一输入我选择第二项，即 {first}。", False),
])
async def test_saved_interview_has_one_charge_and_the_same_original_contrast(study, role, answer, valid):
    flow, (field, _, a, _) = study
    before = await open_study(study, role)
    plan = single(flow.plan, 1) if valid else flow.plan
    after = await flow.answer(before, answer.format(first=f"{field}={a}"), scope=role+"."+field, plan=plan)
    after.charge(1)
    assert after.state["answers"][0]["issue_id"] == before.offer["issue_id"]
    if valid:
        after.offered_only(before, 1)
        assert after.options[0]["execution"] != before.options[0]["execution"]
        assert after.state["inquiry"]["decisions"] == []
    else:
        assert after.contrast(role+".any[0].all[0]")["question_id"] == before.decisions[0]["question_id"]
        assert after.state["proposal"] == before.state["proposal"]
    await historical(flow, before)
    await flow.stale(after, before)
