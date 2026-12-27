"""Local SQLite, real saved interviews and trials, a scripted model transport only."""
from copy import deepcopy

import pytest

from app.db.base import SessionLocal
from app.tally.host import learning
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401


def alternatives(t, role):
    field = t.names[0]
    a, b = (t.rows[i][2] for i in (0, 3))
    terms = [f"{field}={v}" for v in (a, b)]
    conflicts = role == "population"
    lines = ([f"总体限定 {term}。" for term in terms] if conflicts else
             [f"条件采用 {terms[0]} 还是 {terms[1]} 待定。"])
    text = ("统计记录数。records 为实际明细表。register 是独立应报清单。"
            "业务日 stamp。唯一键 serial。两表按相同业务日和完整标识逐项对应。" + "".join(lines))
    body = t.body.model_copy(update={"materials": text})
    plan = deepcopy(t.plan)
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
    return body, plan


@pytest.mark.parametrize("study", [("dock", "crane", "pier", "hoist"), ("wood", "instrument", "maple", "viola")],
                         indirect=True)
@pytest.mark.parametrize("role,answer,valid", [
    ("population", "总体我选择第二项。", True),
    ("population", "我反对第二项。", False),
    ("left", "我选择第一输入的第二项。", True),
    ("left", "第一输入我选择第二项，即 {first}。", False),
])
async def test_saved_interview_has_one_charge_and_the_same_original_contrast(study, role, answer, valid):
    t = study
    body, plan = alternatives(t, role)
    scripted(t, plan, plan)
    before = await learning.begin(t.s, t.p, body)
    progress = before["progress"]
    assert progress["status"] == "interview", (progress, before["knowledge"]["gaps"])
    assert [r["value"] for r in before["trial"]["feedback"]["results"]] == ["2", "2"]
    assert before["resources"]["used"]["interviews"] == 1 and not progress["can_submit"]
    offer = progress["offer"]
    assert offer["variants"] == before["proposal"]["variants"] and offer["question"] == plan["question"]
    path = role+"."+t.names[0]
    issue, = before["knowledge"]["issues"]
    assert issue["paths"] == [path] and issue["id"] == progress["issue_id"]
    assert bool(issue.get("conflicts")) == (role == "population")
    if role == "left":
        assert issue["slot"] == "condition."+t.names[0]
    async with SessionLocal() as session:
        saved = await learning.study(session, t.p, before["id"], before["revision"])
        assert learning.view(saved)["progress"]["offer"] == offer
        reply = learning.Continue(revision=saved.revision, consent=body.consent, issue_id=issue["id"],
                                  response=answer.format(first=t.operands[0]), scope=path, answer_kind="decision")
        chosen = dict(plan, variants=[plan["variants"][1]], question="")
        t.wire.responses.clear()
        scripted(t, *([chosen if valid else plan] * 3))
        after = await learning.respond(session, t.p, saved.id, reply)
    async with SessionLocal() as session:
        final = learning.view(await learning.study(session, t.p, before["id"], after["revision"]))
        record, = final["knowledge"]["answers"]
        assert final["resources"]["used"]["interviews"] == 1
        assert sum(e["kind"] == "asked" for e in final["knowledge"]["events"]) == 1
        assert record["issue_id"] == issue["id"] and record["interview"] == issue["interview"]
        if valid:
            assert record["state"] == "decision" and record["applies"] == [path] and record["choice"] == 1
            assert final["progress"]["can_submit"], (final["progress"], final["knowledge"]["gaps"])
            assert not final["progress"]["open"] and not final["progress"]["conflicts"]
            assert final["proposal"]["variants"] == [offer["variants"][1]]
            claim, = final["knowledge"]["claims"]
            assert [n["slot"] for n in claim["conditions"]] == [path]
        else:
            assert record["state"] != "decision" and not record["applies"]
            assert not final["progress"]["can_submit"] and final["progress"]["offer"] == offer
            assert final["progress"]["open"] and not final["knowledge"]["excluded"]
