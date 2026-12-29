"""Subject qualifiers may only identify a predicate outside its original operand."""
import pytest

from tests.test_tally_r5_logic_trial import study, wire  # noqa: F401
from tests.test_tally_r8_scope import examine, scenario


@pytest.mark.parametrize("form", ["dependent", "before-role", "all", "reported", "wrong-owner", "wrong-role",
                                  "negated", "period", "modifier"])
async def test_owner_extent(study, form):
    t = study
    body, proposal, actions, ratio = scenario(t, "PWS", "omit")
    target = actions["S"]
    role = "分母" if ratio else "总体"
    predicate = t.operands[0]
    text = body.materials
    if form == "all":
        text = text.replace(predicate, "records " + predicate)
        target = target.replace(predicate, "records " + predicate)
    qualified = actions["X"].replace(predicate, "T1 " + predicate)
    action = {
        "dependent": qualified.replace("T1", "T1 的"),
        "before-role": actions["X"].replace(role, " T1 " + role),
        "all": qualified,
        "reported": "转述" + qualified,
        "wrong-owner": qualified.replace("T1", "T2"),
        "wrong-role": qualified.replace(role, "分子"),
        "negated": "没有" + qualified,
        "period": "2034年" + qualified,
        "modifier": qualified.replace("T1", "T1 可能"),
    }[form]
    retired = form in ("all", "dependent", "before-role")
    body = body.model_copy(update=dict(materials=text + action + "。"))
    item = await examine(t, body, proposal, "omit", scoped=not retired)
    assert item["materials"].rindex(target) < item["materials"].rindex(action)
    assert item["proposal"]["fact"]["table"] == "T1"


@pytest.mark.parametrize("study", [("shelf", "format_id", "T2", "audio"), ("plot", "phase", "T2", "bud")],
                         ids=["library", "greenhouse"], indirect=True)
@pytest.mark.parametrize("qualified,quoted", [(False, False), (False, True), (True, False)])
@pytest.mark.parametrize("plan", ["omit", "keep"])
async def test_code_is_not_a_table_qualifier(study, qualified, quoted, plan):
    body, proposal, actions, ratio = scenario(study, "PWSX", plan)
    text = body.materials
    if qualified:
        text = text.replace(actions["X"], actions["X"].replace(" ", " T1 "))
    if quoted:
        text = text.replace("=T2", "=“T2”")
    item = await examine(study, body.model_copy(update=dict(materials=text)), proposal, plan, scoped=False)
    rule = item["proposal"]["variants"][0]
    where = rule["right"]["where"] if ratio else rule["population"]
    if plan == "keep":
        assert where[0][0]["field"] == study.names[0] and where[0][0]["values"] == ["T2"]
    else:
        assert not where
    assert item["proposal"]["fact"]["table"] == "T1"
    assert item["proposal"]["roster"]["table"] == "T2"
