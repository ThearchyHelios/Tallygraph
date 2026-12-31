"""Synthetic transit and theatre material with several uses of the same columns."""
import pytest

from tests.tally_logic_samples import Example
from tests.tally_role_samples import condition, declarations, evaluate, reject, role, shifted, study


@pytest.mark.parametrize("text", [
    Example("班日为业务日、车次和车组为业务键、按站区分组。", "按站区分组"),
    Example("业务日为班日、业务键为车次和车组、分组列为站区。", "分组列为站区"),
    Example("按站区分组并以班日为业务日且车次、车组为业务键。", "按站区分组"),
])
def test_transit_one_statement_preserves_both_key_operands_day_and_axis(text):
    text_value = str(text)
    claims = [role(text, slot, field) for field, slot in [
        ("班日", "time"), ("车次", "identity"), ("车组", "identity")]]
    axis = role(text, "axis", "站区", text.expression)
    state = study(text_value, axis, *claims, keys=("车次", "车组"))
    assert sorted((kind, field) for kind, field, _ in declarations(state)) == sorted([
        ("day", "班日"), ("key", "车次"), ("key", "车组"), ("axis", "站区")])
    data = [dict(班日="2026-05-17", 车次="K1", 车组=group, 站区=station)
            for group, station in [("1", "东"), ("2", "西")]]
    evaluate(state, data, day="班日", keys=("车次", "车组"), axes={"站区": "站区"})
    for wrong in (dict(keys=("车次",)), dict(keys=("车次", "车组", "站区"), axes=())):
        reject(state, **wrong)


def test_same_column_can_be_key_axis_and_filter_but_not_at_the_same_offset():
    text = "票号为业务键且按票号分组并且第一项只计票号=P8。"
    where = dict(field="票号", op="eq", values=["P8"])
    key = role(text, "identity", "票号", "票号为业务键")
    axis = role(text, "axis", "票号", "按票号分组")
    test = condition(text, "票号", "eq", "P8", "票号=P8")
    state = study(text, test, axis, key, day="演出日", keys=("票号",), axes=("票号",), where=where)
    assert len({r["start"] for r in state["grounding"]["claims"]}) == 3
    evaluate(state, [dict(演出日="2026-05-17", 票号=n) for n in ("P8", "P9")],
             day="演出日", keys=("票号",), axes={"票号": "票号"}, contributions={0: 1})
    for target, other in ((key, axis), (key, test), (axis, key), (test, axis)):
        shifted(state, target, other["quote"])


def test_projection_cannot_be_borrowed_from_a_neighboring_filter():
    text = "按座区分组并且第一项合计票价且税额>=3。"
    where = dict(field="税额", op="ge", values=[3])
    test = condition(text, "税额", "ge", 3, "税额>=3")
    axis = role(text, "axis", "座区", "按座区分组")
    total = role(text, "left", "票价", "合计票价")
    state = study(text, test, axis, total, day="演出日", keys=("票号",), axes=("座区",), where=where, total="票价")
    evaluate(state, [dict(演出日="2026-05-17", 票号=str(i), 座区="甲", 票价=amount, 税额=tax)
                     for i, (amount, tax) in enumerate(((10, 2), (50, 3), (30, 4)))],
             day="演出日", keys=("票号",), axes={"座区": "座区"}, contributions={1: 50, 2: 30})
    reject(state, total="税额")
    reject(state, axes=())
    for bad in (dict(axis, slot="axes.税额"), dict(total, field="税额"), dict(test, slot="population.税额")):
        reject(state, claims=[test, bad])


def test_projection_and_filter_on_same_field_cannot_exchange_occurrences():
    text = "第一项里程>=5合计里程。"
    test = condition(text, "里程", "ge", 5, "里程>=5")
    total = role(text, "left", "里程", "合计里程")
    state = study(text, test, total, total="里程", axes=(), where=dict(field="里程", op="ge", values=[5]))
    evaluate(state, [dict(班日="2026-05-17", 车次=str(i), 里程=v) for i, v in enumerate((4, 5, 6))],
             day="班日", keys=("车次",), contributions={1: 5, 2: 6})
    shifted(state, total, "里程>=5合计")
    shifted(state, test, total["quote"])
