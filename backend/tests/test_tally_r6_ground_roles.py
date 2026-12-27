"""Synthetic transit and theatre material with several uses of the same columns."""
from types import SimpleNamespace

import pytest

from app.tally.host import agent, learn_protocol
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, anchors
from app.tally.host.learn_sources import Sources
from app.tally.host.learning import validate_proposal


def study(text, *, day="班日", keys=("车次",), axes=("站区",), total=None, where=None, population=None):
    columns = ({"班日": "DATE", "车次": "TEXT", "车组": "TEXT", "站区": "TEXT", "里程": "INT", "载重": "INT"}
               if day == "班日" else
               {"演出日": "DATE", "票号": "TEXT", "场号": "TEXT", "座区": "TEXT", "票价": "INT", "税额": "INT"})
    tables = {"T1": dict(columns=columns, table="合成明细", name="演示表")}
    book = Sources(dict(materials=text, tables=tables))
    term = dict(op="sum" if total else "count", field=total, where=where)
    rule = dict(quote=text, meaning=text, left=term, population=population)
    obj = dict(name="合成指标", unit="", fact=dict(table="T1", keys=list(keys), day=day),
               axes={name: name for name in axes}, variants=[rule])
    return book, validate_proposal(obj, tables, text)


def review(book, answer):
    turn = SimpleNamespace(uid="synthetic", actor="synthetic", revision=1, incoming=None)
    memory = Knowledge(dict(object="synthetic", tables=book.tables), turn, book)
    audit = Review(book, memory)
    audit.discover([])
    return audit.check(answer, {})


def signed(book, answer, *claims):
    return learn_protocol.validate(book, answer, dict(version=1, claims=claims))


def condition(column, op, value, quote):
    return dict(kind="condition", slot="left." + column, op=op, values=[value], quote=quote)


def declarations(book):
    return [(n.kind, n.value) for n in anchors(book) if n.kind in ("day", "key", "axis") and not n.background]


@pytest.mark.parametrize("text", [
    "班日为业务日、车次和车组为业务键、按站区分组。",
    "业务日为班日、业务键为车次和车组、分组列为站区。",
    "按站区分组并以班日为业务日且车次、车组为业务键。",
])
def test_transit_one_statement_preserves_both_key_operands_day_and_axis(text):
    book, answer = study(text, keys=("车次", "车组"))
    assert sorted(declarations(book)) == sorted([("day", "班日"), ("key", "车次"), ("key", "车组"), ("axis", "站区")])
    assert not review(book, answer)
    claims = [dict(kind="identity", field=f, slot=slot, quote=f)
              for f, slot in [("班日", "time"), ("车次", "identity"), ("车组", "identity")]]
    axis = dict(kind="axis", slot="axes.站区", quote="分组列为站区" if "分组列" in text else "按站区分组")
    assert signed(book, answer, axis, *claims)
    for wrong in (dict(keys=("车次",)), dict(keys=("车次", "车组", "站区"), axes=())):
        assert review(*study(text, **wrong))


def test_same_column_can_be_key_axis_and_filter_but_not_at_the_same_offset():
    text = "票号为业务键且按票号分组并且第一项只计票号=P8。"
    where = dict(field="票号", op="eq", values=["P8"])
    book, answer = study(text, day="演出日", keys=("票号",), axes=("票号",), where=where)
    assert not review(book, answer)
    key = dict(kind="identity", slot="identity", field="票号", quote="票号为业务键")
    axis = dict(kind="axis", slot="axes.票号", quote="按票号分组")
    test = condition("票号", "eq", "P8", "票号=P8")
    assert signed(book, answer, test, axis, key)
    for invalid in (dict(key, quote=axis["quote"]), dict(key, quote=test["quote"]),
                    dict(axis, quote=key["quote"]), dict(test, quote=axis["quote"])):
        with pytest.raises(agent.Repair):
            signed(book, answer, test, invalid)


def test_projection_cannot_be_borrowed_from_a_neighboring_filter():
    text = "按座区分组并且第一项合计票价且税额>=3。"
    where = dict(field="税额", op="ge", values=[3])
    params = dict(day="演出日", keys=("票号",), axes=("座区",), where=where)
    book, answer = study(text, total="票价", **params)
    assert not review(book, answer)
    test = condition("税额", "ge", 3, "税额>=3")
    axis = dict(kind="axis", slot="axes.座区", quote="按座区分组")
    total = dict(kind="measure", slot="left", field="票价", quote="合计票价")
    assert signed(book, answer, test, axis, total)
    assert review(*study(text, total="税额", **params))
    assert review(*study(text, total="票价", **dict(params, axes=())))
    for bad in (dict(axis, slot="axes.税额"), dict(total, field="税额"), dict(test, slot="population.税额")):
        with pytest.raises(agent.Repair):
            signed(book, answer, test, bad)


def test_projection_and_filter_on_same_field_cannot_exchange_occurrences():
    text = "第一项里程>=5合计里程。"
    book, answer = study(text, total="里程", axes=(), where=dict(field="里程", op="ge", values=[5]))
    test = condition("里程", "ge", 5, "里程>=5")
    total = dict(kind="measure", slot="left", field="里程", quote="合计里程")
    assert not review(book, answer)
    assert signed(book, answer, test, total)
    with pytest.raises(agent.Repair):
        signed(book, answer, test, dict(total, quote="里程>=5合计"))
