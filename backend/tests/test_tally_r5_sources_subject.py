"""Catalog subject and nominal role with no intervening verb."""
import pytest

from app.tally.host import agent, learn_registration
from tests.tally_logic_samples import differences
from tests.tally_source_controls import anchor, coordinates, propose, role_check, span


def named_pair(domain, clause, both):
    key, description = (("motor", "各车间逐班运转") if domain == "plant" else ("item", "全馆按次借还"))
    fact = clause.format(description=description)
    # Neither a unique projection nor the names of the uploads supply a role.
    tables = {name: dict(table=alias, columns={"stamp": "DATE", key: "TEXT"},
                         source_id=name, snapshot_id=alias)
              for name, alias in [("J3", "oak"), ("K7", "ash")]}
    text = f"{fact}。K7 为独立应报清单。{both} 按 stamp 日和 {key} 对应。逐日计数。"
    mapping = f"{both} 按 stamp 日和 {key} 对应"
    prop = dict(name="每日记录数", unit="个", axes={}, fact=dict(table="J3", day="stamp", keys=[key]),
                roster=dict(table="K7", day="stamp", keys=[key]),
                variants=[dict(meaning="逐日计数", quote="逐日计数", population=[], right=None,
                               left=dict(op="count", where=[], field=None))])
    refs = [anchor(text, "fact", "J3", fact),
            anchor(text, "roster", "K7", "K7 为独立应报清单"),
            dict(kind="requirement", slot="identity", quote=mapping, start=text.index(mapping), field=key)]
    return dict(materials=text, tables=tables, proposal=prop), refs


@pytest.mark.parametrize("domain", ["plant", "library"])
@pytest.mark.parametrize("clause", ["J3 {description}明细", "oak {description}的实报记录", "J3{description}明细表"])
@pytest.mark.parametrize("both", ["双方", "两张表", "BOTH"])
def test_nominal_head_and_joint_mapping_are_independent_operands(domain, clause, both):
    state, refs = named_pair(domain, clause, both)
    current = propose(state, refs)
    assert learn_registration.eligible_offer(current, current["mandate"])
    items = coordinates(current)
    assert [k["table"] for k in items["correspondence"]["value"]] == ["J3", "K7"]
    assert items["fact.keys[0]"]["value"] == items["roster.keys[0]"]["value"] == refs[2]["field"]
    assert {item["path"] for item in differences(current, propose(state, refs[:2]))} == {"grounding.claims"}
    reordered = propose(dict(state, tables=dict(reversed(list(state["tables"].items())))), refs)
    assert coordinates(reordered) == items
    prop = state["proposal"]
    prop["fact"], prop["roster"] = prop["roster"], prop["fact"]
    with pytest.raises(agent.Repair, match="来源绑定"):
        propose(state, refs)


@pytest.mark.parametrize("domain", ["plant", "library"])
@pytest.mark.parametrize("clause", [
    "J31 {description}明细", "J3 标签说明{description}明细", "J3 可能提供{description}明细",
    "J3 {description}明细的副本", "J3 只用于核对{description}明细", "旧版 J3 {description}明细",
    "J3 {description}的应报明细", "建议 J3 {description}明细", "字段 J3 对照{description}明细",
])
def test_non_role_cannot_use_the_shared_shape_to_satisfy_a_nominal_declaration(domain, clause):
    state, refs = named_pair(domain, clause, "双方")
    label = refs[0]["quote"]
    ctx = propose(state, refs[1:], pending=[label])
    assert not learn_registration.eligible_offer(ctx, ctx["mandate"])
    assert all(r["slot"] != "fact" for r in ctx["grounding"]["claims"])
    result = role_check(ctx["materials"], [("shape", "catalog", True, label)],
                        [span(ctx["materials"], label)], demanded="assignment")
    assert result["proofs"][0]["state"] == "unknown"


@pytest.mark.parametrize("domain", ["plant", "library"])
def test_shared_marker_stays_conditional_on_explicit_mapping(domain):
    state, refs = named_pair(domain, "J3 提供{description}明细", "一方")
    mapping = refs[2]["quote"]
    ctx = propose(state, refs[:2], pending=[mapping])
    assert not learn_registration.eligible_offer(ctx, ctx["mandate"])
    assert len(ctx["grounding"]["claims"]) == 2
    unresolved = role_check(state["materials"], [("both", "literal", True, mapping)],
                            [span(state["materials"], mapping)], demanded="ordered_pair")
    assert unresolved["proofs"][0]["state"] == "unknown"
