"""Fresh synthetic material only. Use the same wire normalization as the host."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.host import agent, learn_evidence
from app.tally.host.learn_grounding import align, bind
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, anchors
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


@pytest.mark.parametrize("reverse", [False, True])
def test_occurrence_is_paired_with_its_peers_even_after_branch_reordering(reverse):
    clauses = ["渠型=A且水压>=12", "渠型=A且水压<3"]
    text = "第一项（" + "）或（".join(clauses) + "）。"
    shape = atom("渠型", "A")
    bounds = [atom("水压", 12, "ge"), atom("水压", 3, "lt")]
    order = [1, 0] if reverse else [0, 1]
    expr = {"any": [{"all": [shape, bounds[j]]} for j in order]}
    book, prop = study(text, {"水压": "INT", "渠型": "TEXT"}, variant(text, expr))
    claims = [condition(test, clauses[j], branch=i) for i, j in enumerate(order, 1)
              for test in (shape, bounds[j])]
    assert not review_gaps(book, prop)
    assert bind(book, prop, claims)
    with pytest.raises(agent.Repair):
        bind(book, prop, [dict(claims[0], quote=claims[2]["quote"]), *claims[1:]])
    with pytest.raises(agent.Repair):
        bind(book, prop, [condition(shape, clauses[0]), claims[1], claims[3]])


def test_distributed_operand_and_reversed_bound():
    text = "第一项渠型=A且（12<=水压或水压<3）。"
    shape = atom("渠型", "A")
    high, low = atom("水压", 12, "ge"), atom("水压", 3, "lt")
    expr = {"all": [shape, {"any": [low, high]}]}
    book, prop = study(text, {"水压": "INT", "渠型": "TEXT"}, variant(text, expr))
    claims = [condition(shape, "渠型=A"), condition(high, "12<=水压"), condition(low, "水压<3")]
    assert bind(book, prop, claims)
    assert not review_gaps(book, prop)
    with pytest.raises(agent.Repair):
        bind(book, prop, [dict(claims[0], branch=1), *claims[1:]])
    _, wrong = study(text, {"水压": "INT", "渠型": "TEXT"}, variant(text, {"all": [shape, low, high]}))
    assert review_gaps(book, wrong)
    with pytest.raises(agent.Repair):
        bind(book, wrong, claims)


def test_equivalent_set_and_disjunction_preserve_all_members():
    options = [atom("介质", "P"), atom("介质", "Q")]
    both = dict(field="介质", op="in", values=["Q", "P"])
    text = "第一项介质为[P,Q]。"
    book, prop = study(text, {"介质": "TEXT"}, variant(text, {"any": options}))
    assert not review_gaps(book, prop)
    assert bind(book, prop, [condition(test, text) for test in options])
    text = "第一项介质=P或介质=Q。"
    book, prop = study(text, {"介质": "TEXT"}, variant(text, both))
    assert not review_gaps(book, prop)
    assert bind(book, prop, [condition(both, text)])
    with pytest.raises(agent.Repair):
        bind(book, prop, [condition(both, "介质=P")])


def test_sum_count_axis_require_their_own_active_quoted_operations_and_fields():
    text = "分子合计水量。分母计数。按渠型分组。旧版分子合计水量。样本按渠型分组。"
    book, prop = study(text, {"水量": "INT", "渠型": "TEXT"},
                       variant("分子合计水量", left=dict(op="sum", field="水量"), right=dict(op="count")),
                       axes={"渠型": "类型"})
    total = dict(slot="left", kind="measure", field="水量", quote="分子合计水量", start=0)
    count = dict(slot="right", kind="measure", quote="分母计数")
    axis = dict(slot="axes.渠型", kind="axis", quote="按渠型分组", start=text.index("按渠型分组"))
    assert bind(book, prop, [axis, total, count])
    for invalid in (dict(axis, slot="axes.水量"), dict(axis, start=text.rindex("按渠型分组")),
                    dict(axis, quote="按渠型"), dict(axis, field="水量"), dict(count, slot="left"),
                    dict(total, quote="分子合计"), dict(total, field="渠型"),
                    dict(total, start=text.rindex("分子合计水量")), dict(total, table="T2")):
        with pytest.raises(agent.Repair):
            bind(book, prop, [invalid])


@pytest.mark.parametrize("declared", [True, False])
def test_day_and_key_follow_explicit_source_ownership_with_legacy_fallback(monkeypatch, declared):
    text = "明细的卷号是业务键。明细的入馆日是业务日。核对表的册号是业务键。核对表的校验日是业务日。"
    tables = {"T1": dict(columns={"卷号": "TEXT", "入馆日": "DATE"}, name="档案", table="明细"),
              "T2": dict(columns={"册号": "TEXT", "校验日": "DATE"}, name="档案", table="核对表")}
    book = Sources(dict(materials=text, tables=tables))
    if declared:
        def side(source, start, end):
            assert source is book
            clause = source.text[start:end]
            return "roster" if clause.startswith("核对表") else "fact" if clause.startswith("明细") else None

        monkeypatch.setattr(learn_evidence, "declared_side", side, raising=False)
    else:
        monkeypatch.delattr(learn_evidence, "declared_side", raising=False)
    actual = [(n.slot, n.value) for n in anchors(book) if n.kind in ("key", "day")]
    assert actual == [("identity", "卷号"), ("time", "入馆日"),
                      ("roster" if declared else "identity", "册号"),
                      ("roster" if declared else "time", "校验日")]
    if declared:
        obj = dict(name="档案", unit="", fact=dict(table="T1", keys=["卷号"], day="入馆日"),
                   roster=dict(table="T2", keys=["册号"], day="校验日"), axes={},
                   variants=[variant("明细的卷号是业务键")])
        assert not review_gaps(book, validate_proposal(obj, tables, text)["proposal"])


def test_position_can_recover_a_repeated_reference_but_cannot_waive_an_omission():
    phrase = "介质=Q3"
    text = f"旧版第一项{phrase}。现行第一项{phrase}。"
    test = atom("介质", "Q3")
    rule = variant("现行第一项", test)
    book, prop = study(text, {"介质": "TEXT"}, rule)
    assert review_gaps(book, prop, {"left.介质": book.cite(phrase)})
    claim = condition(test, phrase, start=text.rindex(phrase))
    exact, = bind(book, prop, [claim])
    assert not review_gaps(book, prop, {exact["slot"]: exact["ref"]})
    extra, prop = study(text + "第一项存期>=5。", {"介质": "TEXT", "存期": "INT"}, rule)
    assert bind(extra, prop, [claim]) == [exact]
    assert any(gap["slot"] == "left.存期" for gap in review_gaps(extra, prop, {exact["slot"]: exact["ref"]}))


def test_nullary_predicate_and_typed_claim_values():
    text = "第一项装订=true且介质非空。"
    flag = atom("装订", True)
    present = dict(field="介质", op="present", values=[])
    book, prop = study(text, {"装订": "BOOL", "介质": "TEXT"}, variant(text, {"all": [flag, present]}))
    claims = [condition(t, text) for t in (flag, present)]
    assert bind(book, prop, claims)
    for invalid in (dict(claims[0], values=[1]), dict(claims[1], op="is_null"),
                    {k: v for k, v in claims[1].items() if k != "values"}):
        with pytest.raises(agent.Repair):
            bind(book, prop, [*claims, invalid])


def test_a_single_unqualified_exception_cannot_identify_two_distinct_tests():
    text = "第一项排除（介质=F或介质=G）。"
    tests = [atom("介质", v, "ne") for v in ("F", "G")]
    book, prop = study(text, {"介质": "TEXT"}, variant(text, {"all": tests}))
    claim = dict(kind="exception", slot="left.介质", quote=text)
    assert bind(book, prop, [dict(claim, quote="介质=F"), dict(claim, quote="介质=G")])
    with pytest.raises(agent.Repair):
        bind(book, prop, [claim])


def test_a_source_index_window_must_not_silently_end_a_value():
    text = "第一项介质=" + "Z" * 600 + "。"
    columns = {"介质": "TEXT"}
    book = Sources(dict(materials=text, tables={"T1": dict(columns=columns)}))
    prefix = book.parts[0].body
    truncated = atom("介质", prefix.split("=")[1])
    book, prop = study(text, columns, variant("第一项介质", truncated))
    assert review_gaps(book, prop)
    with pytest.raises(agent.Repair):
        bind(book, prop, [condition(truncated, prefix)])


def _review_at(book, answer):
    turn = SimpleNamespace(uid="synthetic", actor="synthetic", revision=1, incoming=None)
    memory = Knowledge(dict(object="synthetic", tables=book.tables), turn, book)
    result = Review(book, memory)
    result.discover([])
    result.check(answer, {})
    return result


def _proposed(text, columns, *variants):
    from app.tally.host.learn_knowledge import proposal_input

    book, prop = study(text, columns, *variants)
    return book, validate_proposal(proposal_input(prop), book.tables, text)


@pytest.mark.parametrize("field,kind,test,operand", [
    ("介质", "TEXT", atom("介质", "纸+6"), "介质=纸+6"),
    ("水压", "INT", atom("水压", 18, "ge"), "水压>=18"),
])
def test_review_keeps_the_supplied_whole_quote_occurrence(field, kind, test, operand):
    quote = f"第一项{operand}。"
    text = f"📄旧版{quote}现行{quote}"
    book, answer = _proposed(text, {field: kind}, variant(quote, test))
    assert _review_at(book, answer).gaps
    start = text.rindex(quote)
    answer["locations"] = [[start, start + len(quote)]]
    checked = _review_at(book, answer)
    assert not checked.gaps
    assert checked.claims[0]["quote"] == ref(text, *answer["locations"][0])


@pytest.mark.parametrize("history_first", [False, True])
@pytest.mark.parametrize("broader", [False, True])
def test_align_uses_bound_context_or_operand_and_changes_only_locations(history_first, broader):
    quote = "第一项介质=纸+6。"
    current, previous = "现行" + quote, "旧版" + quote
    text = "🗂" + (previous + current if history_first else current + previous)
    test = atom("介质", "纸+6")
    book, answer = _proposed(text, {"介质": "TEXT"}, variant(quote, test))
    start = text.index(current) + 2
    claim = condition(test, current) if broader else condition(test, "介质=纸+6", start=text.index("介质", start))
    bound = bind(book, answer["proposal"], [claim])
    original, saved = deepcopy(answer), deepcopy(bound)
    align(book, answer, bound)
    assert answer == dict(original, locations=[[start, start + len(quote)]])
    assert bound == saved
    checked = _review_at(book, answer)
    assert not checked.gaps
    assert checked.claims[0]["quote"] == ref(text, start, start + len(quote))


def test_align_keeps_variant_specific_occurrences_and_is_atomic_on_ambiguity():
    quote = "第一项水压>=18还是水压>18？"
    text = quote + "📝" + quote
    tests = [atom("水压", 18, op) for op in ("ge", "gt")]
    book, answer = _proposed(text, {"水压": "INT"}, *(variant(quote, t) for t in tests))
    positions = [text.rindex(quote), 0]
    claims = [condition(t, quote, variant=i, start=positions[i-1]) for i, t in enumerate(tests, 1)]
    before = deepcopy(answer)
    extra = dict(claims[1], start=positions[0])
    with pytest.raises(agent.Repair):
        align(book, answer, bind(book, answer["proposal"], [*claims, extra]))
    assert answer == before
    align(book, answer, bind(book, answer["proposal"], claims))
    assert answer["locations"] == [[start, start+len(quote)] for start in positions]


def test_shared_claim_aligns_all_variants_in_a_mixed_measure_and_open_question():
    quote = "第一项计数，第一项水压>=18还是水压>18？"
    text = quote + quote
    tests = [atom("水压", 18, op) for op in ("ge", "gt")]
    book, answer = _proposed(text, {"水压": "INT"}, *(variant(quote, t) for t in tests))
    claims = [dict(slot="left", kind="measure", quote="第一项计数", start=len(quote))]
    claims.extend(condition(t, quote, variant=i, start=len(quote)) for i, t in enumerate(tests, 1))
    align(book, answer, bind(book, answer["proposal"], claims))
    assert answer["locations"] == [[len(quote), len(text)]] * 2


@pytest.mark.parametrize("force", ["旧版", "假设", "样本", "样本待确认"])
def test_align_does_not_borrow_force_from_another_measure(force):
    quote = "第一项计数。"
    text = force + quote + "现行" + quote
    for proposed in (force + quote, text):
        book, answer = _proposed(text, {}, variant(proposed))
        claim = dict(kind="measure", slot="left", quote=quote, start=text.rindex(quote))
        with pytest.raises(agent.Repair):
            align(book, answer, bind(book, answer["proposal"], [claim]))
    book, answer = _proposed(text, {}, variant(quote))
    inactive = dict(kind="requirement", slot="goal", quote=quote, start=text.index(quote))
    with pytest.raises(agent.Repair):
        align(book, answer, bind(book, answer["proposal"], [inactive]))


def test_align_rejects_unrelated_partial_or_damaged_hints_for_repetitions():
    quote = "第一项介质"
    text = "第一项介质=Q3。第一项介质=Q3。"
    test = atom("介质", "Q3")
    book, answer = _proposed(text, {"介质": "TEXT"}, variant(quote, test))
    bound = bind(book, answer["proposal"], [condition(test, "介质=Q3", start=text.rindex("介质"))])
    for hints in ([], bound, [dict(bound[0], ref=[0, len(quote), "expired"])]):
        with pytest.raises(agent.Repair):
            align(book, answer, hints)


def test_shared_measure_is_the_only_hint_for_two_variants():
    quote = "第一项计数。"
    question = "第一项水压>=18还是水压>18？"
    text = quote + question + quote
    tests = [atom("水压", 18, op) for op in ("ge", "gt")]
    book, answer = _proposed(text, {"水压": "INT"}, *(variant(quote, t) for t in tests))
    claims = [condition(t, question, variant=i) for i, t in enumerate(tests, 1)]
    shared = dict(kind="measure", slot="left", quote=quote, start=text.rindex(quote))
    with pytest.raises(agent.Repair, match="候选 2"):
        align(book, answer, bind(book, answer["proposal"], [*claims, dict(shared, variant=1)]))
    align(book, answer, bind(book, answer["proposal"], [*claims, shared]))
    assert answer["locations"] == [[text.rindex(quote), len(text)]] * 2


def test_review_preserves_only_the_legacy_whitespace_location():
    text = "第一项  计数。第一项\t计数。"
    book, answer = _proposed(text, {}, variant("第一项 计数。"))
    assert not _review_at(book, answer).gaps
    assert not _review_at(book, {"proposal": answer["proposal"]}).gaps
    with pytest.raises(agent.Repair):
        align(book, answer, [])
    for wrong in ([text.rindex("第一项"), len(text)], [0, 3]):
        assert _review_at(book, dict(answer, locations=[wrong])).gaps
    for invalid in ([-1, 3], [0, len(text)+1], [False, 7], [4, 4]):
        with pytest.raises(agent.Repair):
            _review_at(book, dict(answer, locations=[invalid]))
