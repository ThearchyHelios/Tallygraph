"""Ordered declarations in synthetic cold storage and observatory materials."""
import pytest

from tests.tally_logic_samples import cite, distinguish
from tests.tally_role_samples import (
    ambiguous, condition, declarations, evaluate, reject, revise, role, study,
)


@pytest.fixture(params=[("入库日", "封装日", "库区", "批次"), ("曝光日", "排期日", "星区", "镜号")])
def fields(request):
    return request.param


def options(fields, *, axis=False, composite=False):
    day, key, group, extra = fields
    return dict(day=day, keys=(key, extra) if composite else (key,), axes={group: group} if axis else {},
                columns=dict.fromkeys(reversed(fields), "TEXT"))


def materialize(fields, state, *, axis=False, composite=False):
    day, key, group, extra = fields
    # Both day and key are ISO text, but one date outside the window has an in-window key.
    data = [{day: "2026-05-17", key: "2026-05-16", group: "N", extra: "1"},
            {day: "2026-05-18", key: "2026-05-17", group: "S", extra: "1"}]
    if composite:
        data.append({day: "2026-05-17", key: "2026-05-16", group: "S", extra: "2"})
    evaluate(state, data, day=day, keys=[key, extra] if composite else [key],
             axes={group: group} if axis else {})


def dates(fields, statement):
    day, key, *_ = fields
    text = statement.format(day, key)
    state = study(text, role(text, "time", day), role(text, "identity", key), **options(fields))
    assert declarations(state) == [("day", day, day), ("key", key, key)]
    materialize(fields, state)
    reject(state, day=key, keys=[day])
    reversed_text = statement.format(key, day)
    reversed_state = study(reversed_text, role(reversed_text, "time", key), role(reversed_text, "identity", day),
                           **dict(options(fields), day=key, keys=(day,)))
    assert reversed_state["tables"] == state["tables"]
    reject(reversed_state, day=day, keys=[key])
    materialize((key, day, *fields[2:]), reversed_state)


@pytest.mark.parametrize("statement", [
    "{}、{}分别为业务日、业务键。",
    "业务日和业务键依次为{}和{}。",
])
def test_swap_only_column_order_with_equally_typed_dates(fields, statement):
    dates(fields, statement)


@pytest.mark.parametrize("statement", [
    "{}、{}、{}、{}逐项对应业务键、分组列、业务日、业务键。",
    "业务键、分组列、业务日、业务键一一对应{}、{}、{}、{}。",
])
def test_bind_in_order_including_a_group_and_two_distinct_keys(fields, statement):
    day, key, group, extra = fields
    text = statement.format(key, group, day, extra)
    refs = [role(text, name, col) for name, col in [
        ("identity", key), ("axis", group), ("time", day), ("identity", extra)]]
    state = study(text, *refs, **options(fields, axis=True, composite=True))
    assert declarations(state) == [("key", key, key), ("axis", group, group), ("day", day, day),
                                   ("key", extra, extra)]
    materialize(fields, state, axis=True, composite=True)
    axis_only = revise(state, claims=[role(text, "axis", group, text)])
    assert axis_only["grounding"]["claims"][0]["quote"] == text
    reject(state, axes=())
    reject(state, keys=(key,))
    reversed_keys = revise(state, keys=(extra, key))
    distinguish(state, reversed_keys, path="fact")


@pytest.mark.parametrize("statement", [
    "{}、{}分别不是业务日、业务键。",
    "并非{}、{}分别为业务日、业务键。",
    "{}、{}分别为业务日、业务键、分组列。",
    "{}、{}分别为业务日或业务键。",
    "{}、{}对应业务日、业务键。",
    "{}、{}为业务日、业务键。",
])
def test_incomplete_or_denied_pairing_is_not_a_positive_binding(fields, statement):
    text = statement.format(*fields)
    state = ambiguous(text, text, **options(fields))
    assert not declarations(state)
    assert [c["kind"] for c in state["grounding"]["claims"]] == ["requirement"]
    # A direct positive declaration remains usable with exactly the same catalog.
    dates(fields, "{}、{}分别为业务日、业务键。")


def test_existing_direct_and_joint_declarations_are_independent(fields):
    day, key, group, extra = fields
    text = f"{day}为业务日、{key}和{extra}为业务键、按{group}分组。"
    refs = [role(text, name, col) for name, col in [
        ("time", day), ("identity", key), ("identity", extra), ("axis", group)]]
    state = study(text, *refs, **options(fields, axis=True, composite=True))
    assert declarations(state) == [("day", day, day), ("key", key, key), ("key", extra, extra),
                                   ("axis", group, group)]
    materialize(fields, state, axis=True, composite=True)
    reject(state, axes=())
    reject(state, keys=(key,))
    reject(state, keys=(extra,))


@pytest.mark.parametrize("statement", [
    "{}字段为业务日、{}为业务键。",
    "业务日列是{}、业务键为{}。",
    "业务日为字段{}、业务键为{}。",
    "{}列、{}字段分别为业务日字段、业务键列。",
    "业务日字段、业务键列分别为{}列、{}字段。",
])
def test_metadata_preserves_direct_and_ordered_roles(fields, statement):
    dates(fields, statement)


@pytest.mark.parametrize("gap", ["列不为", "字段合计为", "字段或", "列>=3且"])
def test_metadata_never_hides_an_intervening_operation(fields, gap):
    day, key, *_ = fields
    clause = f"{day}{gap}业务日"
    text = f"{clause}、{key}为业务键。"
    state = ambiguous(text, clause, role(text, "identity", key), **options(fields))
    assert declarations(state) == [("key", key, key)]
    assert cite(text, [(len(day), gap)]) == [gap]
    reject(state, keys=(fields[3],))


def test_vector_does_not_consume_a_predicate_on_a_second_occurrence(fields):
    day, key, *_ = fields
    text = f"{day}和{key}分别为业务日和业务键且第一项只计{key}=P8。"
    test = condition(text, key, "eq", "P8", key + "=P8")
    state = study(text, role(text, "time", day), role(text, "identity", key), test,
                  where=dict(field=key, op="eq", values=["P8"]), **options(fields))
    assert declarations(state) == [("day", day, day), ("key", key, key)]
    identity, = [c for c in state["grounding"]["claims"] if c["slot"] == "identity"]
    assert identity["start"] < test["start"] and test["quote"] == key + "=P8"
    evaluate(state, [{day: "2026-05-17", key: v} for v in ("P7", "P8", "P9")],
             day=day, keys=[key], contributions={1: 1})
    reject(state, where=None)
    reject(state, claims=[dict(test, start=identity["start"])])


def test_only_the_local_pair_of_lists_has_an_ordering_marker(fields):
    day, key, group, _ = fields
    text = f"按{group}分组且{day}、{key}分别是业务日、业务键。"
    state = study(text, role(text, "axis", group), role(text, "time", day), role(text, "identity", key),
                  **options(fields, axis=True))
    assert declarations(state) == [("axis", group, group), ("day", day, day), ("key", key, key)]
    materialize(fields, state, axis=True)
    reject(state, axes=())
    reject(state, day=key, keys=[day])


def test_history_cannot_supply_a_second_ordering_for_current_operands(fields):
    day, key, *_ = fields
    old = f"旧口径{key}、{day}分别为业务日、业务键。"
    text = old + f"现行{day}、{key}分别为业务日、业务键。"
    current = [role(text, "time", day, offset=len(old)), role(text, "identity", key, offset=len(old))]
    state = study(text, *current, aside=[dict(quote=old, reason="历史口径")], **options(fields))
    assert declarations(state) == [("day", day, day), ("key", key, key)]
    assert all(c["start"] >= len(old) for c in state["grounding"]["claims"])
    materialize(fields, state)
    reject(state, day=key, keys=[day])
    historical = revise(state, claims=[role(text, "time", day), role(text, "identity", key)])
    distinguish(state, historical, path="grounding.claims")
