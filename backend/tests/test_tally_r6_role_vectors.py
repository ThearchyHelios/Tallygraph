"""Ordered declarations in synthetic cold storage and observatory materials."""
from types import SimpleNamespace

import pytest

from app.tally.host import learn_protocol
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, anchors
from app.tally.host.learn_sources import Sources
from app.tally.host.learning import validate_proposal


@pytest.fixture(params=[("入库日", "封装日", "库区", "批次"), ("曝光日", "排期日", "星区", "镜号")])
def fields(request):
    return request.param


def study(fields, text, *, axis=False, composite=False):
    day, key, group, extra = fields
    # Both dates are ISO text columns. Either can type-check as day or identity.
    tables = {"T1": dict(columns=dict.fromkeys(reversed(fields), "TEXT"), table="合成明细", name="演示表")}
    book = Sources(dict(materials=text, tables=tables))
    fact = dict(table="T1", day=day, keys=[key, extra] if composite else [key])
    rule = dict(quote=text, meaning=text, left=dict(op="count"))
    obj = dict(name="合成计数", unit="", fact=fact, axes={group: group} if axis else {}, variants=[rule])
    return book, validate_proposal(obj, tables, text)


def review(book, answer):
    turn = SimpleNamespace(uid="synthetic", actor="synthetic", revision=1, incoming=None)
    audit = Review(book, Knowledge(dict(object="synthetic", tables=book.tables), turn, book))
    audit.discover([])
    return audit.check(answer, {})


def declarations(book):
    return [(n.kind, n.value, book.text[slice(*n.span)]) for n in anchors(book)
            if n.kind in ("day", "key", "axis") and not n.background]


@pytest.mark.parametrize("statement", [
    "{}、{}分别为业务日、业务键。",
    "业务日和业务键依次为{}和{}。",
])
def test_swap_only_column_order_with_equally_typed_dates(fields, statement):
    day, key, *_ = fields
    book, answer = study(fields, statement.format(day, key))
    assert not review(book, answer)
    assert review(*study(fields, statement.format(key, day)))
    assert declarations(book) == [("day", day, day), ("key", key, key)]


@pytest.mark.parametrize("statement", [
    "{}、{}、{}、{}逐项对应业务键、分组列、业务日、业务键。",
    "业务键、分组列、业务日、业务键一一对应{}、{}、{}、{}。",
])
def test_bind_in_order_including_a_group_and_two_distinct_keys(fields, statement):
    day, key, group, extra = fields
    text = statement.format(key, group, day, extra)
    book, answer = study(fields, text, axis=True, composite=True)
    assert declarations(book) == [("key", key, key), ("axis", group, group), ("day", day, day),
                                  ("key", extra, extra)]
    assert not review(book, answer)
    axis = dict(kind="axis", slot="axes." + group, quote=text)
    assert learn_protocol.validate(book, answer, dict(version=1, claims=[axis]))
    assert review(*study(fields, text, composite=True))
    assert review(*study(fields, text, axis=True))


@pytest.mark.parametrize("statement", [
    "{}、{}分别不是业务日、业务键。",
    "并非{}、{}分别为业务日、业务键。",
    "{}、{}分别为业务日、业务键、分组列。",
    "{}、{}分别为业务日或业务键。",
    "{}、{}对应业务日、业务键。",
    "{}、{}为业务日、业务键。",
])
def test_incomplete_or_denied_pairing_is_not_a_positive_binding(fields, statement):
    book, answer = study(fields, statement.format(*fields))
    assert review(book, answer)
    assert not declarations(book)


def test_existing_direct_and_joint_declarations_are_independent(fields):
    day, key, group, extra = fields
    text = f"{day}为业务日、{key}和{extra}为业务键、按{group}分组。"
    book, answer = study(fields, text, axis=True, composite=True)
    assert not review(book, answer)
    assert declarations(book) == [("day", day, day), ("key", key, key), ("key", extra, extra),
                                  ("axis", group, group)]


@pytest.mark.parametrize("statement", [
    "{}字段为业务日、{}为业务键。",
    "业务日列是{}、业务键为{}。",
    "业务日为字段{}、业务键为{}。",
    "{}列、{}字段分别为业务日字段、业务键列。",
    "业务日字段、业务键列分别为{}列、{}字段。",
])
def test_metadata_preserves_direct_and_ordered_roles(fields, statement):
    day, key, *_ = fields
    book, answer = study(fields, statement.format(day, key))
    assert declarations(book) == [("day", day, day), ("key", key, key)]
    assert not review(book, answer)
    assert review(*study(fields, statement.format(key, day)))


@pytest.mark.parametrize("gap", ["列不为", "字段合计为", "字段或", "列>=3且"])
def test_metadata_never_hides_an_intervening_operation(fields, gap):
    day, key, *_ = fields
    book, _ = study(fields, f"{day}{gap}业务日、{key}为业务键。")
    assert ("day", day, day) not in declarations(book)


def test_vector_does_not_consume_a_predicate_on_a_second_occurrence(fields):
    day, key, *_ = fields
    text = f"{day}和{key}分别为业务日和业务键且第一项只计{key}=P8。"
    book, answer = study(fields, text)
    assert declarations(book) == [("day", day, day), ("key", key, key)]
    predicate, = [n for n in anchors(book) if n.kind == "test"]
    assert book.text[slice(*predicate.span)] == key + "=P8"
    assert review(book, answer)


def test_only_the_local_pair_of_lists_has_an_ordering_marker(fields):
    day, key, group, _ = fields
    text = f"按{group}分组且{day}、{key}分别是业务日、业务键。"
    book, answer = study(fields, text, axis=True)
    assert declarations(book) == [("axis", group, group), ("day", day, day), ("key", key, key)]
    assert not review(book, answer)


def test_history_cannot_supply_a_second_ordering_for_current_operands(fields):
    day, key, *_ = fields
    old = f"旧口径{key}、{day}分别为业务日、业务键。"
    book, _ = study(fields, old + f"现行{day}、{key}分别为业务日、业务键。")
    assert declarations(book) == [("day", day, day), ("key", key, key)]
    assert all(n.span[0] >= len(old) for n in anchors(book) if n.kind in ("day", "key") and not n.background)
