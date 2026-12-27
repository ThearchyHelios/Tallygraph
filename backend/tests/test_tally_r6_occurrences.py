"""Regression for competing projection and column declarations, through public structures."""
import pytest

from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources
from tests.test_tally_r6_ground_roles import study, review


@pytest.mark.parametrize("date_col,object_col", [("opened", "gate"), ("loaded", "cart")])
def test_a_list_link_is_not_a_postfix_role_of_its_last_column(date_col, object_col):
    tables = {"T1": dict(columns={date_col: "TEXT", object_col: "TEXT"}, table="reports", name="reports")}
    text = f"{date_col} 和 {object_col} 对应业务日和对象。"
    needs = list(anchors(Sources(dict(materials=text, tables=tables))))
    assert not any(n.kind == "day" and n.value != date_col for n in needs)
    direct = f"业务日 {date_col}、业务键 {object_col}。"
    declared = [(n.kind, n.value) for n in anchors(Sources(dict(materials=direct, tables=tables)))]
    assert ("day", date_col) in declared and ("key", object_col) in declared


@pytest.mark.parametrize("day,key,metric", [("班日", "车次", "里程"), ("演出日", "票号", "票价")])
def test_filter_operand_is_not_independent_sum_evidence(day, key, metric):
    kw = dict(day=day, keys=(key,), total=metric, axes=(), where=dict(field=metric, op="ge", values=[30]))
    assert review(*study(f"第一项合计{metric}>=30的记录。", **kw))
    assert not review(*study(f"第一项{metric}>=30合计{metric}。", **kw))
