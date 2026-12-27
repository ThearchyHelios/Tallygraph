"""Catalog subject and nominal role with no intervening verb."""
import pytest

from app.tally.host import learn_evidence as proof
from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources


def named_pair(domain, clause, both):
    key, description = (("motor", "各车间逐班运转") if domain == "plant" else ("item", "全馆按次借还"))
    fact = clause.format(description=description)
    # Neither a unique projection nor the names of the uploads supply a role.
    tables = {name: dict(table=alias, columns={"stamp": "DATE", key: "TEXT"},
                         source_id=name, snapshot_id=alias)
              for name, alias in [("J3", "oak"), ("K7", "ash")]}
    text = f"{fact}。K7 为独立应报清单。{both} 按 stamp 日和 {key} 对应。逐日计数。"
    book = Sources(dict(materials=text, tables=tables))
    prop = dict(name="每日记录数", unit="个", axes={}, fact=dict(table="J3", day="stamp", keys=[key]),
                roster=dict(table="K7", day="stamp", keys=[key]),
                variants=[dict(meaning="逐日计数", quote="逐日计数", population=[], right=None,
                               left=dict(op="count", where=[], field=None))])
    return book, prop


def bind(book, prop):
    return proof.source_binding(book, prop, lambda part: not part.background, needs=anchors(book))


@pytest.mark.parametrize("domain", ["plant", "library"])
@pytest.mark.parametrize("clause", ["J3 {description}明细", "oak {description}的实报记录", "J3{description}明细表"])
@pytest.mark.parametrize("both", ["双方", "两张表", "BOTH"])
def test_nominal_head_and_joint_mapping_are_independent_operands(domain, clause, both):
    book, prop = named_pair(domain, clause, both)
    gap, relation = bind(book, prop)
    assert not gap and not relation["pending"]
    assert proof.source_roles(book, lambda part: True)[:2] == ({"J3"}, {"K7"})
    assert any(proof.BOTH.search(book.read(pointer)) for pointer in relation["references"])
    prop["fact"], prop["roster"] = prop["roster"], prop["fact"]
    assert bind(book, prop)[0]


@pytest.mark.parametrize("domain", ["plant", "library"])
@pytest.mark.parametrize("clause", [
    "J31 {description}明细", "J3 标签说明{description}明细", "J3 可能提供{description}明细",
    "J3 {description}明细的副本", "J3 只用于核对{description}明细", "旧版 J3 {description}明细",
    "J3 {description}的应报明细", "建议 J3 {description}明细", "字段 J3 对照{description}明细",
])
def test_non_role_cannot_use_the_shared_shape_to_satisfy_a_nominal_declaration(domain, clause):
    book, prop = named_pair(domain, clause, "双方")
    assert bind(book, prop)[0]


@pytest.mark.parametrize("domain", ["plant", "library"])
def test_shared_marker_stays_conditional_on_explicit_mapping(domain):
    book, prop = named_pair(domain, "J3 提供{description}明细", "一方")
    assert bind(book, prop)[0]
    assert not proof.BOTH.search("BOTH按")
