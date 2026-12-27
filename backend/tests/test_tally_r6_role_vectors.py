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
    "{}、{}分别为业务日、业务键、分组列。",
    "{}、{}对应业务日、业务键。",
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
