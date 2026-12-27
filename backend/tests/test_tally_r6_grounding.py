"""Fresh synthetic material only. Use the same wire normalization as the host."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.host import agent
from app.tally.host.learn_grounding import bind
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review
from app.tally.host.learn_sources import Sources, ref
from app.tally.host.learning import validate_proposal


def study(text, columns, *variants, axes=None):
    schema = {"流水": "TEXT", "归档日": "DATE", **columns}
    tables = {"T1": {"columns": schema, "table": "合成明细", "name": "合成来源"}}
    obj = dict(name="合成指标", unit="", fact=dict(table="T1", keys=["流水"], day="归档日"),
               axes=axes or {}, variants=list(variants), question="采用哪项？" if len(variants) > 1 else "")
    book = Sources(dict(materials=text, tables=tables))
    return book, validate_proposal(obj, tables, text)["proposal"]


def variant(quote, where=None, **changes):
    return dict(dict(meaning=quote, quote=quote, left=dict(op="count", where=where)), **changes)


def atom(field, value, op="eq"):
    return dict(field=field, op=op, values=[value])


def condition(test, quote, role="left", **changes):
    return dict(dict(slot=role + "." + test["field"], kind="condition", quote=quote,
                     op=test["op"], values=test["values"]), **changes)


def review_gaps(book, prop, basis=None):
    turn = SimpleNamespace(uid="synthetic", actor="synthetic", revision=1, incoming=None)
    memory = Knowledge(dict(object="synthetic", tables=book.tables), turn, book)
    review = Review(book, memory)
    review.discover([])
    locations = [book.cite(rule["quote"])[:2] for rule in prop["variants"]]
    return review.check(dict(proposal=prop, locations=locations), basis or {})


def test_archive_count_preserves_locations_literals_and_wire():
    phrase = "介质为“ A-7，B ”"
    text = f"🗂旧版第一项{phrase}。现行第一项{phrase}才计数。"
    test = atom("介质", " A-7，B ")
    book, prop = study(text, {"介质": "TEXT"}, variant("现行第一项", test))
    start = text.rindex(phrase)
    claim = condition(test, phrase, start=start)
    before = deepcopy((claim, prop))
    assert bind(book, prop, [claim]) == [
        dict(slot="left.介质", kind="condition", start=start, op="eq", values=test["values"],
             ref=ref(text, start, start + len(phrase)))]
    assert (claim, prop) == before
    for invalid in (condition(test, phrase), dict(claim, start=text.index(phrase)),
                    dict(claim, start=start + 1), dict(claim, quote=phrase[:-1]),
                    dict(claim, quote=phrase.replace(" ", "  ")), dict(claim, values=["A-7，B"]),
                    dict(claim, op="ne"), dict(claim, slot="population.介质"),
                    dict(claim, variant=2), dict(claim, branch=2)):
        with pytest.raises(agent.Repair):
            bind(book, prop, [invalid])
    with pytest.raises(agent.Repair):
        bind(book, prop, [])


@pytest.mark.parametrize("status", ["假设", "旧版", "样本", "历史规则", "样本待确认"])
def test_non_rules_cannot_borrow_authority(status):
    text = f"{status}第一项介质=A，现行第一项介质=A。"
    test = atom("介质", "A")
    book, prop = study(text, {"介质": "TEXT"}, variant("现行第一项", test))
    active = condition(test, "现行第一项介质=A")
    assert bind(book, prop, [active])
    for invalid in (condition(test, "介质=A", start=text.index("介质")), condition(test, text)):
        with pytest.raises(agent.Repair):
            bind(book, prop, [active, invalid])


def test_irrigation_ratio_uses_both_inputs_and_real_branches():
    text = "分子只计水压≥12或水压<3。分母只计水压≥12。"
    high = atom("水压", 12, "ge")
    low = atom("水压", 3, "lt")
    rule = variant(text, {"any": [high, low]}, right=dict(op="count", where=high))
    book, prop = study(text, {"水压": "INT"}, rule)
    claims = [condition(high, "分子只计水压≥12", branch=1), condition(low, "水压<3", branch=2),
              condition(high, "分母只计水压≥12", role="right")]
    assert [book.read(c["ref"]) for c in bind(book, prop, claims)] == [c["quote"] for c in claims]
    for invalid in (claims[:-1], claims[1:], [*claims, dict(claims[0], branch=2)],
                    [*claims, dict(claims[0], slot="right.水压")],
                    [*claims, dict(claims[1], values=["3"])]):
        with pytest.raises(agent.Repair):
            bind(book, prop, invalid)


@pytest.mark.parametrize("kind,slot", [("identity", "identity"), ("source", "fact"), ("requirement", "goal")])
def test_all_source_claims_are_exact_and_sealed(kind, slot):
    text = "档案明细。\n按流水  记录。"
    book, prop = study(text, {}, variant("档案明细"))
    claim = dict(kind=kind, slot=slot, quote=text)
    assert bind(book, prop, [claim]) == [dict(kind=kind, slot=slot, ref=ref(text, 0, len(text)))]
    with pytest.raises(agent.Repair):
        bind(book, prop, [dict(claim, quote="档案明细。 按流水 记录。")])


@pytest.mark.parametrize("field,limit", [("水压", 18), ("存期", 5)])
def test_full_sentence_can_locate_a_measure_and_distinct_pending_predicates(field, limit):
    text = f"第一输入按记录计数，第一输入按 {field}>={limit} 还是 {field}>{limit} 待定。"
    tests = [atom(field, limit, op) for op in ("ge", "gt")]
    book, prop = study(text, {field: "INT"}, *(variant(text, t) for t in tests))
    claims = [condition(t, text, variant=i) for i, t in enumerate(tests, 1)]
    claims.append(dict(kind="measure", slot="left", quote=text))
    assert book.authority(0, len(text))["kind"] == "unknown"
    assert [c["ref"] for c in bind(book, prop, claims)] == [ref(text, 0, len(text))] * 3
    for other in (dict(claims[0], variant=2), dict(claims[0], quote="第一输入按记录计数"),
                  dict(claims[1], slot="right." + field), dict(claims[2], quote=f"{field}>{limit}")):
        with pytest.raises(agent.Repair):
            bind(book, prop, [*claims, other])


@pytest.mark.parametrize("other", ["旧版第一输入", "样本第一输入", "假设第一输入", "第二输入"])
def test_valid_neighbor_does_not_supply_the_force_or_role_of_a_predicate(other):
    text = f"第一输入按记录计数，{other}水压>=18。"
    test = atom("水压", 18, "ge")
    book, prop = study(text, {"水压": "INT"}, variant(text, test))
    with pytest.raises(agent.Repair):
        bind(book, prop, [condition(test, text)])


@pytest.mark.parametrize("text,quotes", [
    ("第一项介质=A还是介质=B？", ("介质=A", "介质=B")),
    ("待确认第一项介质=A。待确认第一项介质=B。", ("待确认第一项介质=A", "待确认第一项介质=B")),
    ("方案甲：第一项介质=A。方案乙：第一项介质=B。", ("方案甲：第一项介质=A", "方案乙：第一项介质=B")),
])
def test_alternatives_and_single_revision_keep_the_original_option_refs(text, quotes):
    tests = [atom("介质", value) for value in ("A", "B")]
    variants = [variant(quote, test) for quote, test in zip(quotes, tests)]
    book, prop = study(text, {"介质": "TEXT"}, *variants)
    claims = [condition(t, q, variant=i) for i, (q, t) in enumerate(zip(quotes, tests), 1)]
    bound = bind(book, prop, claims)
    assert [book.read(c["ref"]) for c in bound] == list(quotes)
    with pytest.raises(agent.Repair):
        bind(book, prop, [dict(claims[0], quote=quotes[1]), claims[1]])
    with pytest.raises(agent.Repair):
        bind(book, prop, [condition(t, q) for q, t in zip(quotes, tests)])
    for i in range(2):
        _, revision = study(text, {"介质": "TEXT"}, variants[i])
        claim = condition(tests[i], quotes[i])
        result, = bind(book, revision, [claim])
        assert result == {k: v for k, v in bound[i].items() if k != "variant"}
        with pytest.raises(agent.Repair):
            bind(book, revision, [dict(claim, quote=quotes[1-i])])


@pytest.mark.parametrize("value,prefix", [
    ("纸A-7", "纸"), ("ZX+9", "ZX"), ("Q:2", "Q"), ("甲的乙", "甲"),
    ("蓝" * 60, "蓝" * 48), ("X#甲", "X"), ("ABΩ", "AB"),
])
def test_bare_codes_are_complete_in_grounding_and_legacy_review(value, prefix):
    text = f"第一项介质={value}。"
    full = atom("介质", value)
    truncated = atom("介质", prefix)
    book, prop = study(text, {"介质": "TEXT"}, variant(text, full))
    _, wrong = study(text, {"介质": "TEXT"}, variant(text, truncated))
    assert review_gaps(book, wrong)
    assert not review_gaps(book, prop)
    assert bind(book, prop, [condition(full, text)])
    with pytest.raises(agent.Repair):
        bind(book, wrong, [condition(truncated, text)])
    with pytest.raises(agent.Repair):
        bind(book, prop, [condition(full, f"介质={prefix}")])


def test_legacy_field_basis_must_cover_its_own_active_operand():
    text = "现行第一项介质=Q3。旧版第一项介质=B。"
    book, prop = study(text, {"介质": "TEXT"}, variant("现行第一项介质=Q3", atom("介质", "Q3")))
    assert not review_gaps(book, prop, {"left.介质": book.cite("介质=Q3")})
    assert review_gaps(book, prop, {"left.介质": book.cite("介质=Q")})
    assert review_gaps(book, prop, {"left.介质": book.cite(text)})


@pytest.mark.parametrize("connector", ["和", "与", "并且", "且", "同时", "以及", "&&", "∧"])
def test_token_boundary_stops_at_a_real_connector(connector):
    text = f"第一项水压>=12{connector}渠型=和田A号。"
    high, shape = atom("水压", 12, "ge"), atom("渠型", "和田A号")
    book, prop = study(text, {"水压": "INT", "渠型": "TEXT"}, variant(text, {"all": [high, shape]}))
    assert not review_gaps(book, prop)
    assert bind(book, prop, [condition(high, text), condition(shape, text)])


@pytest.mark.parametrize("raw", ["ZX+9、蓝Ω-7或Q:2", "[ZX+9,蓝Ω-7,Q:2]", "“ZX+9”、“蓝Ω-7”或“Q:2”"])
def test_every_list_member_is_bound_as_one_operand(raw):
    text = f"第一项排除介质为{raw}。"
    values = ["ZX+9", "蓝Ω-7", "Q:2"]
    excluded = dict(field="介质", op="not_in", values=values)
    claim = condition(excluded, text, kind="exception")
    book, prop = study(text, {"介质": "TEXT"}, variant(text, excluded))
    assert not review_gaps(book, prop)
    assert bind(book, prop, [claim])
    for changed in [values[:-1], ["ZX+9", "蓝", "Q:2"], ["ZX+9", "蓝Ω-7", "Q"]]:
        _, other = study(text, {"介质": "TEXT"}, variant(text, dict(excluded, values=changed)))
        assert review_gaps(book, other)
        with pytest.raises(agent.Repair):
            bind(book, other, [dict(claim, values=changed)])


@pytest.mark.parametrize("expression", ["排除介质=准时", "介质=准时除外", "介质=准时的记录不计", "介质不为准时"])
def test_reverse_expression_keeps_the_entire_value(expression):
    text = f"第一项{expression}。"
    test = atom("介质", "准时", "ne")
    book, prop = study(text, {"介质": "TEXT"}, variant(text, test))
    assert not review_gaps(book, prop)
    assert bind(book, prop, [condition(test, text, kind="exception")])


def test_legacy_basis_can_include_a_reduction_before_a_pending_predicate():
    text = "第一输入计数，第一输入水压>=18还是水压>18待定。"
    checks = [atom("水压", 18, op) for op in ("ge", "gt")]
    book, prop = study(text, {"水压": "INT"}, *(variant(text, t) for t in checks))
    assert not review_gaps(book, prop, {"left.水压": book.cite(text)})
