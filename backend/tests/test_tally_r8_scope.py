"""Effective citations and membership through the real Host on disposable uploads."""
import pytest

from app.db.base import SessionLocal, new_id
from app.tally.contracts import Refusal, digest
from app.tally.host import learning, trials
from app.tally.host.learn_sources import Sources
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401


def scenario(t, version, plan):
    x, y = t.names
    p, q = t.rows[0][2:]
    ratio = x == "plot"
    role = "分母" if ratio else "总体"
    quote = "分子计数。分母计数。" if ratio else "第一输入计数。"
    text = ("records 为实际明细表。register 是独立应报清单。业务日 stamp。唯一键 serial。"
            "两表按相同业务日和完整标识逐项对应。" + quote + f"分子只计 {y}={q}。")
    atom = f"{role} {x}={p}"
    old = f"{role}只计 {x}={p}"
    restore, again = "重新确认" + atom, "再次确认" + atom
    actions = dict(P=old, W="撤回" + atom, S=restore, X="撤销" + atom, R=again,
                   U=f"撤销分子 {x}={p}", H="旧版撤销" + atom)
    text += "。".join([f"旧版{role}只计 {x}=other", *(actions[k] for k in version)]) + "。"
    body = t.body.model_copy(update=dict(materials=text, request_id=new_id()))
    left = dict(field=y, op="eq", values=[q])
    test = dict(field=x, op="ne" if plan == "inverse" else "eq", values=[p])
    rule = dict(quote=quote, meaning="符合条件的记录比率" if ratio else "符合条件的记录数",
                left=dict(op="count", where=left))
    if ratio:
        rule["right"] = dict(op="count")
    if plan == "shift":
        rule["left"]["where"] = {"all": [left, test]}
    elif plan != "omit":
        if ratio:
            rule["right"]["where"] = test
        else:
            rule["population"] = test
    proposal = dict(t.plan, name="记录比率" if ratio else "记录数", variants=[rule])
    return body, proposal, actions, ratio


def check_members(result, ratio, active):
    # Independently enumerate the four day/serial keys, including rows outside scope.
    all_rows = {0, 1, 2, 3}
    population = {0, 1} if active and not ratio else all_rows
    sides = {"left": {0, 2} & population}
    if ratio:
        sides["right"] = {0, 1} if active else all_rows
    members = []
    for i in sorted(all_rows):
        state = dict(population=i in population, scope=i in population)
        if i in population:
            state.update(values={side: "1" for side, keys in sides.items() if i in keys},
                         **{side: i in keys for side, keys in sides.items()})
        members.append((("2033-07-09", str(i)), state))
    proof = result["proof"]
    assert proof["expected"] == proof["observed"] == 4 and proof["complete"]
    assert proof["membership"] == digest(members)
    assert proof["qualified"] == {side: len(keys) for side, keys in sides.items()}
    assert result["value"] == ("1" if active else "1/2" if ratio else "2")


async def examine(t, body, proposal):
    scripted(t, *([proposal] * 6))
    item = await learning.begin(t.s, t.p, body)
    calls = len(t.wire.requests)
    async with SessionLocal() as session:
        same = await learning.begin(session, t.p, body)
        row = await learning.study(session, t.p, item["id"], item["revision"])
        saved = learning.view(row)
        assert same == saved == item
        decision = trials.Decision(revision=item["revision"], index=0, independent=True, basis="合成原件核对")
        if item["progress"]["can_submit"]:
            assert (await trials.decide(session, t.p, row.id, decision, preview=True))["risk"] == "new"
        else:
            with pytest.raises(Refusal):
                await trials.decide(session, t.p, row.id, decision, preview=True)
    assert len(t.wire.requests) == calls == item["resources"]["used"]["model_dispatches"]
    return item


@pytest.mark.parametrize("version,active,plan", [
    ("PWSX", "", "keep"), ("PWSX", "", "omit"),
    ("PW", "", "omit"), ("PW", "", "keep"),
    ("PWS", "S", "keep"), ("PWS", "S", "omit"),
    ("PWSXR", "R", "keep"), ("PWSXR", "R", "omit"),
    ("PWSW", "", "keep"), ("PWSW", "", "omit"),
    ("PWSU", "S", "keep"), ("PWSH", "S", "keep"),
    ("PWS", "S", "inverse"), ("PWS", "S", "shift"),
])
async def test_retraction_and_fresh_authority(study, version, active, plan):
    t = study
    body, proposal, actions, ratio = scenario(t, version, plan)
    item = await examine(t, body, proposal)
    book = Sources(item)
    valid = plan == ("keep" if active else "omit")
    trial = item.get("trial")
    result = trial["feedback"]["results"][0] if trial else {}
    citations = {k: book.cite(actions[k]) for k in version}
    current = [k for k in ("P", "S", "R") if k in version and book.disposition(*citations[k][:2])["active"]]
    progress = item["progress"]
    if trial and plan in ("keep", "omit"):
        check_members(result, ratio, plan == "keep")
    assert progress["can_submit"] is valid, (current, result.get("value"), progress["reason"], item["knowledge"]["gaps"])
    assert current == list(active)
    if "X" in version:
        status = book.disposition(*citations["S"][:2])
        assert status["currency"] == "retired"
        assert status["basis"] == [citations["S"], citations["X"]]
        assert status["opposition"] == [citations["W"], citations["X"]]
    if not valid:
        assert not trial and item["knowledge"]["gaps"]
        return
    assert trial
    claim, = item["knowledge"]["claims"]
    slot = ("right." if ratio else "population.") + t.names[0]
    assert claim["support"].get(slot, []) == ([book.cite(actions[active])] if active else [])
    if version == "PWSX":
        update = trials.Trial(revision=item["revision"], request_id=new_id())
        latest = await trials.trial(t.s, t.p, item["id"], update)
        assert latest["progress"]["can_submit"]
        assert await trials.trial(t.s, t.p, item["id"], update) == latest
        old = await learning.begin(t.s, t.p, body)
        assert old["historical"] and not old["progress"]["can_submit"]
        assert old["trial"] == trial and old["resources"] == item["resources"]
        with pytest.raises(Refusal) as exc:
            await learning.study(t.s, t.p, item["id"], item["revision"])
        assert exc.value.code == "stale_study"


@pytest.mark.parametrize("citation", ["S", "R"])
async def test_only_the_new_occurrence_supports_the_same_execution(study, citation):
    body, proposal, actions, ratio = scenario(study, "PWSXR", "keep")
    proposal["variants"][0]["quote"] = actions[citation]
    item = await examine(study, body, proposal)
    if citation == "R":
        assert item["progress"]["can_submit"]
        check_members(item["trial"]["feedback"]["results"][0], ratio, True)
    else:
        assert not item["progress"]["can_submit"] and not item.get("trial")
        assert any(g["slot"] == "goal" for g in item["knowledge"]["gaps"])
