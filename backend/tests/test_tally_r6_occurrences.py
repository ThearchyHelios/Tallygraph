"""Regression for competing projection and column declarations, through public structures."""
import pytest
from pydantic import ValidationError

from tests.tally_logic_samples import distinguish
from tests.tally_role_samples import (
    ambiguous, condition, declarations, evaluate, reject, revise, role, shifted, study,
)
from tests.tally_scope_samples import requirement


@pytest.mark.parametrize("date_col,object_col", [("opened", "gate"), ("loaded", "cart")])
def test_a_list_link_is_not_a_postfix_role_of_its_last_column(date_col, object_col):
    columns = {date_col: "TEXT", object_col: "TEXT"}
    args = dict(day=date_col, keys=(object_col,), axes=(), columns=columns)
    text = f"{date_col} 和 {object_col} 对应业务日和对象。"
    unresolved = ambiguous(text, text, **args)
    assert not declarations(unresolved)
    direct = f"业务日 {date_col}、业务键 {object_col}。"
    state = study(direct, role(direct, "time", date_col), role(direct, "identity", object_col), **args)
    assert declarations(state) == [("day", date_col, date_col), ("key", object_col, object_col)]
    evaluate(state, [{date_col: "2026-05-17", object_col: "2026-05-16"}], day=date_col, keys=[object_col])
    reject(state, day=object_col, keys=(date_col,))


@pytest.mark.parametrize("day,key,metric", [("班日", "车次", "里程"), ("演出日", "票号", "票价")])
def test_filter_operand_is_not_independent_sum_evidence(day, key, metric):
    kw = dict(day=day, keys=(key,), total=metric, axes=(), where=dict(field=metric, op="ge", values=[30]))
    single = f"第一项合计{metric}>=30的记录。"
    test = condition(single, metric, "ge", 30, metric + ">=30")
    unlocated = ambiguous(single, single, test, **kw)
    assert [r["kind"] for r in unlocated["grounding"]["claims"]] == ["condition", "requirement"]
    missing = dict(kind="measure", slot="left", field=metric, op="sum", quote="合计" + metric,
                   start=single.index(metric) + len(metric))
    reject(unlocated, claims=[test, missing])
    text = f"第一项{metric}>=30合计{metric}。"
    test = condition(text, metric, "ge", 30, metric + ">=30")
    total = role(text, "left", metric, "合计" + metric)
    valid = study(text, test, total, **kw)
    shifted(valid, total, test["quote"])
    evaluate(valid, [{day: "2026-05-17", key: str(i), metric: amount}
                     for i, amount in enumerate((29, 30, 31))],
             day=day, keys=[key], contributions={1: 30, 2: 31})


@pytest.mark.parametrize("day,key,first,second,one,two", [
    ("班日", "车次", "车组", "站区", "丙", "丁"),
    ("演出日", "票号", "场号", "座区", "区域甲", "类别乙"),
])
@pytest.mark.parametrize("connector", ["和", "、"])
def test_a_shared_role_over_an_ordered_list_preserves_each_label(day, key, first, second, one, two, connector):
    source = f"{first}{connector}{second}分别为分类 {one} {connector} {two}。"
    labels = {first: one, second: two}
    kw = dict(day=day, keys=(key,))
    state = study(source, role(source, "axis", first), role(source, "axis", second),
                  requirement(source, one, field=first), requirement(source, two, field=second),
                  axes=labels, **kw)
    rows = [{day: "2026-05-17", key: str(i), first: x, second: y}
            for i, (x, y) in enumerate([("甲", "丁"), ("乙", "丙")])]
    evaluate(state, rows, day=day, keys=[key], axes=labels)
    swapped = {first: two, second: one}
    changed = revise(state, axes=swapped)
    evaluate(changed, rows, day=day, keys=[key], axes=swapped)
    distinguish(state, changed, path="axes")
    reject(state, axes={first: one})
    with pytest.raises(ValidationError):
        revise(state, axes={first: one, second: one})
    for denied in (source.replace(two, one), source.replace("分别为", "分别不是")):
        unclear = ambiguous(denied, denied, axes=labels, **kw)
        assert not declarations(unclear)
