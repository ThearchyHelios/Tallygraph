"""Fresh synthetic material only. Use the same wire normalization as the host."""
from copy import deepcopy
import pytest
from pydantic import ValidationError

from app.tally.contracts import digest
from app.tally.host import active_learning, agent, learn_coverage, learn_inventory, learn_registration as registry
from app.tally.host.learning import validate_proposal
from tests.tally_logic_samples import both, cite, compare, distinguish, either, inverse, tree, unsigned
from tests.test_tally_r6_sources import blocked, supported


def study(text, columns, *variants, axes=None):
    schema = {"流水": "TEXT", "归档日": "DATE", **columns}
    tables = {"T1": dict(columns=schema, table="合成明细", name="合成来源",
                        column_order=list(schema), source_id="fixture", snapshot_id=None)}
    obj = dict(name="合成指标", unit="", fact=dict(table="T1", keys=["流水"], day="归档日"),
               axes=axes or {}, variants=list(variants), question="采用哪项？" if len(variants) > 1 else "")
    return dict(object="study", zone="UTC", materials=text, tables=tables), validate_proposal(obj, tables, text)["proposal"]


def variant(quote, where=None, **changes):
    return dict(dict(meaning=quote, quote=quote, left=dict(op="count", where=where)), **changes)


def atom(field, value, op="eq"):
    return dict(field=field, op=op, values=[value])


def condition(test, quote, role="left", **changes):
    return dict(dict(slot=role + "." + test["field"], kind="condition", quote=quote,
                     op=test["op"], values=test["values"]), **changes)


def candidate(source, prop, claims, *, basis=None, pending=()):
    """Check literal and execution bindings, then freeze an open, unsigned offer."""
    raw = deepcopy(prop)
    for item in raw["variants"]:
        item["population"] = tree(item["population"])
        for slot in ("left", "right"):
            if item[slot]:
                item[slot]["where"] = tree(item[slot]["where"])
    raw.update(grounding=dict(version=1, claims=claims), basis=basis or {}, unresolved=list(pending))
    data = deepcopy(source)
    data.update(active_learning.candidate(data, raw))
    assert data["proposal"] == dict(prop, unresolved=list(pending))
    assert data["suggestions"]["basis"] == (basis or {})
    text = data["materials"]
    for supplied, row in zip(claims, data["grounding"]["claims"], strict=True):
        assert all(row[k] == v for k, v in supplied.items())
        offset = row["start"] if row["start"] is not None else text.index(row["quote"])
        assert text[offset:offset + len(row["quote"])] == row["quote"]
        if "\n" not in row["quote"]:
            assert cite(text, [(offset, row["quote"])]) == [row["quote"]]
    learn_inventory.pin("study", data)
    registry.propose(data, "study", 1, "local")
    assert data["mandate"]["status"] == "open" and data["mandate"]["positions"] == data["locations"]
    assert data["mandate"]["original"] == data["proposal"]
    unsigned(data)
    return data


def reject(source, prop, claims):
    with pytest.raises(agent.Repair):
        candidate(source, prop, claims)


def contrast(source, reference, *plans):
    schema = source["tables"]["T1"]["columns"]
    columns = {key: {"INT": "INTEGER", "BOOL": "BOOLEAN"}.get(kind, kind) for key, kind in schema.items()}
    return compare(columns, reference, *plans)


def where(prop, index=0):
    return prop["variants"][index]["left"]["where"]


def changed_ref(source, prop, original, alternate):
    first = candidate(source, prop, original)
    second = candidate(source, prop, alternate)
    assert first["mandate"]["version"] != second["mandate"]["version"]
    distinguish(first, second, path="grounding.claims")


def test_archive_count_preserves_locations_literals_and_wire():
    phrase = "介质为“ A-7，B ”"
    text = f"🗂旧版第一项{phrase}。现行第一项{phrase}才计数。"
    test = atom("介质", " A-7，B ")
    source, prop = study(text, {"介质": "TEXT"}, variant("现行第一项", test))
    start = text.rindex(phrase)
    ref = condition(test, phrase, start=start)
    before = deepcopy((ref, prop))
    valid = candidate(source, prop, [ref])
    actual, = valid["grounding"]["claims"]
    assert (actual["slot"], actual["start"], actual["values"]) == ("left.介质", start, [" A-7，B "])
    supported(text, phrase, source_at=start, role="left", required=test)
    assert (ref, prop) == before
    for invalid in (dict(ref, start=start + 1), dict(ref, quote=phrase.replace(" ", "  ")),
                    dict(ref, values=["A-7，B"]), dict(ref, op="ne"), dict(ref, slot="population.介质"),
                    dict(ref, variant=2), dict(ref, branch=2)):
        reject(source, prop, [invalid])
    for stale in (condition(test, phrase), dict(ref, start=text.index(phrase))):
        changed_ref(source, prop, [ref], [stale])
    blocked(text, phrase, "inactive", active=False, source_at=text.index(phrase))
    changed_ref(source, prop, [ref], [dict(ref, quote=phrase[:-1])])
    blocked(text, phrase, "unbound_control", source_at=start, quoted=phrase[:-1], at=start,
            required=phrase, used=phrase[:-1])
    with pytest.raises(ValidationError):
        candidate(source, prop, [])


@pytest.mark.parametrize("status", ["假设", "旧版", "样本", "历史规则", "样本待确认"])
def test_non_rules_cannot_borrow_authority(status):
    text = f"{status}第一项介质=A，现行第一项介质=A。"
    test = atom("介质", "A")
    source, prop = study(text, {"介质": "TEXT"}, variant("现行第一项", test))
    active = condition(test, "现行第一项介质=A")
    assert candidate(source, prop, [active])["proposal"] == prop
    supported(text, active["quote"], role="left", required=test)
    blocked(text, "介质=A", "inactive", active=False, source_at=text.index("介质"))
    blocked(text, active["quote"], "unresolved_quote", quoted=text)
    for invalid in (condition(test, "介质=A", start=text.index("介质")), condition(test, text)):
        changed_ref(source, prop, [active], [active, invalid])


def test_irrigation_ratio_uses_both_inputs_and_real_branches():
    text = "分子只计水压≥12或水压<3。分母只计水压≥12。"
    high, low = atom("水压", 12, "ge"), atom("水压", 3, "lt")
    rule = variant(text, {"any": [high, low]}, right=dict(op="count", where=high))
    source, prop = study(text, {"水压": "INT"}, rule)
    claims = [condition(high, "分子只计水压≥12", branch=1), condition(low, "水压<3", branch=2),
              condition(high, "分母只计水压≥12", role="right")]
    data = candidate(source, prop, claims)
    assert [r["quote"] for r in data["grounding"]["claims"]] == [c["quote"] for c in claims]
    assert contrast(source, either(high, low), where(prop), prop["variants"][0]["right"]["where"]) == [
        "equal", "narrower"]
    for incomplete in (claims[:-1], claims[1:]):
        changed_ref(source, prop, claims, incomplete)
    for extra in (dict(claims[0], branch=2), dict(claims[1], values=["3"])):
        reject(source, prop, [*claims, extra])
    changed_ref(source, prop, claims, [*claims, dict(claims[0], slot="right.水压")])
    blocked(text, claims[0]["quote"], "role_mismatch", role="left", demanded="right")


@pytest.mark.parametrize("kind,slot", [("identity", "identity"), ("source", "fact"), ("requirement", "goal")])
def test_all_source_claims_are_exact_and_sealed(kind, slot):
    text = "档案明细。\n按流水  记录。"
    source, prop = study(text, {}, variant("档案明细"))
    ref = dict(kind=kind, slot=slot, quote=text, start=0)
    if kind in ("identity", "source"):
        reject(source, prop, [ref])
        ref.update(table="T1")
    if kind == "identity":
        ref.update(field="流水")
    valid = candidate(source, prop, [ref])
    assert valid["grounding"]["claims"][0]["quote"] == text
    assert cite(text, [(0, "档案明细。"), (6, "按流水  记录。")]) == ["档案明细。", "按流水  记录。"]
    changed_ref(source, prop, [ref], [dict(ref, quote="档案明细。")])
    reject(source, prop, [dict(ref, quote="档案明细。 按流水 记录。")])


@pytest.mark.parametrize("field,limit", [("水压", 18), ("存期", 5)])
def test_full_sentence_can_locate_a_measure_and_distinct_pending_predicates(field, limit):
    text = f"第一输入按记录计数，第一输入按 {field}>={limit} 还是 {field}>{limit} 待定。"
    tests = [atom(field, limit, op) for op in ("ge", "gt")]
    source, prop = study(text, {field: "INT"}, *(variant(text, t) for t in tests))
    claims = [condition(t, text, variant=i) for i, t in enumerate(tests, 1)]
    claims.append(dict(kind="measure", slot="left", op="count", quote=text))
    current = candidate(source, prop, claims)
    assert current["question"] and [r["quote"] for r in current["grounding"]["claims"]] == [text] * 3
    assert contrast(source, tests[0], where(prop), where(prop, 1)) == ["equal", "narrower"]
    for other in (dict(claims[0], variant=2), dict(claims[1], slot="right." + field)):
        reject(source, prop, [*claims, other])
    for wrong, role, demanded in ((dict(claims[0], quote="第一输入按记录计数"), "measure", "condition"),
                                  (dict(claims[2], quote=f"{field}>{limit}"), "condition", "measure")):
        changed_ref(source, prop, claims, [*claims, wrong])
        blocked(text, wrong["quote"], "role_mismatch", role=role, demanded=demanded)


@pytest.mark.parametrize("other", ["旧版第一输入", "样本第一输入", "假设第一输入", "第二输入"])
def test_valid_neighbor_does_not_supply_the_force_or_role_of_a_predicate(other):
    text = f"第一输入按记录计数，{other}水压>=18。"
    test = atom("水压", 18, "ge")
    source, prop = study(text, {"水压": "INT"}, variant(text, test))
    measure = dict(kind="measure", slot="left", op="count", quote="第一输入按记录计数")
    data = candidate(source, prop, [measure], pending=[other + "水压>=18"])
    assert data["proposal"]["unresolved"] == [other + "水压>=18"]
    supported(text, measure["quote"], role="measure")
    blocked(text, measure["quote"], "unresolved_quote", quoted=text, role="condition")
    blocked(text, other + "水压>=18", "role_mismatch", role="other", demanded="left")
    changed_ref(source, prop, [measure], [condition(test, text)])


@pytest.mark.parametrize("text,quotes", [
    ("第一项介质=A还是介质=B？", ("介质=A", "介质=B")),
    ("待确认第一项介质=A。待确认第一项介质=B。", ("待确认第一项介质=A", "待确认第一项介质=B")),
    ("方案甲：第一项介质=A。方案乙：第一项介质=B。", ("方案甲：第一项介质=A", "方案乙：第一项介质=B")),
])
def test_alternatives_and_single_revision_keep_the_original_option_refs(text, quotes):
    tests = [atom("介质", value) for value in ("A", "B")]
    variants = [variant(q, t) for q, t in zip(quotes, tests, strict=True)]
    source, prop = study(text, {"介质": "TEXT"}, *variants)
    claims = [condition(t, q, variant=i) for i, (q, t) in enumerate(zip(quotes, tests), 1)]
    result = candidate(source, prop, claims)
    assert [text[start:end] for start, end in result["locations"]] == list(quotes)
    changed_ref(source, prop, claims, [dict(claims[0], quote=quotes[1]), claims[1]])
    reject(source, prop, [condition(t, q) for q, t in zip(quotes, tests)])
    for i in range(2):
        _, revision = study(text, {"介质": "TEXT"}, variants[i])
        ref = condition(tests[i], quotes[i])
        single = candidate(source, revision, [ref])
        assert single["locations"] == [result["locations"][i]]
        assert single["grounding"]["claims"][0] == dict(result["grounding"]["claims"][i], variant=None)
        changed_ref(source, revision, [ref], [dict(ref, quote=quotes[1-i])])
        blocked(text, quotes[i], "unresolved_quote", quoted=quotes[1-i])


@pytest.mark.parametrize("value,prefix", [
    ("纸A-7", "纸"), ("ZX+9", "ZX"), ("Q:2", "Q"), ("甲的乙", "甲"),
    ("蓝" * 60, "蓝" * 48), ("X#甲", "X"), ("ABΩ", "AB"),
])
def test_bare_codes_are_complete_in_grounding_and_legacy_review(value, prefix):
    text = f"第一项介质={value}。"
    full, truncated = atom("介质", value), atom("介质", prefix)
    source, prop = study(text, {"介质": "TEXT"}, variant(text, full))
    _, wrong = study(text, {"介质": "TEXT"}, variant(text, truncated))
    valid = candidate(source, prop, [condition(full, text)])
    altered = candidate(source, wrong, [condition(truncated, text)])
    distinguish(valid, altered)
    assert contrast(source, full, where(prop), where(wrong)) == ["equal", "different"]
    reject(source, wrong, [condition(full, text)])
    changed_ref(source, prop, [condition(full, text)], [condition(full, f"介质={prefix}")])
    blocked(text, f"介质={value}", "unbound_control", quoted=f"介质={prefix}", required=value, used=prefix)


def test_legacy_field_basis_must_cover_its_own_active_operand():
    text = "现行第一项介质=Q3。旧版第一项介质=B。"
    term = atom("介质", "Q3")
    source, prop = study(text, {"介质": "TEXT"}, variant("现行第一项介质=Q3", term))
    ref = condition(term, "介质=Q3")
    current = candidate(source, prop, [ref], basis={"left.介质": ref["quote"]})
    supported(text, "介质=Q3", required="Q3")
    for quote in ("介质=Q", text):
        alternate = candidate(source, prop, [dict(ref, quote=quote)], basis={"left.介质": quote})
        distinguish(current, alternate, path="grounding.claims")
    blocked(text, "介质=Q3", "unbound_control", quoted="介质=Q", required="Q3", used="Q")
    blocked(text, "介质=Q3", "unresolved_quote", quoted=text)


@pytest.mark.parametrize("connector", ["和", "与", "并且", "且", "同时", "以及", "&&", "∧"])
def test_token_boundary_stops_at_a_real_connector(connector):
    text = f"第一项水压>=12{connector}渠型=和田A号。"
    high, shape = atom("水压", 12, "ge"), atom("渠型", "和田A号")
    source, prop = study(text, {"水压": "INT", "渠型": "TEXT"}, variant(text, {"all": [high, shape]}))
    current = candidate(source, prop, [condition(high, text), condition(shape, text)])
    assert current["grounding"]["claims"][1]["values"] == ["和田A号"]
    assert cite(text, [(text.index("水压"), "水压>=12"), (text.index("渠型"), "渠型=和田A号")]) == [
        "水压>=12", "渠型=和田A号"]
    assert contrast(source, both(high, shape), where(prop), high, shape) == ["equal", "wider", "wider"]
    reject(source, prop, [condition(atom("渠型", "田A号"), text)])


@pytest.mark.parametrize("raw", ["ZX+9、蓝Ω-7或Q:2", "[ZX+9,蓝Ω-7,Q:2]", "“ZX+9”、“蓝Ω-7”或“Q:2”"])
def test_every_list_member_is_bound_as_one_operand(raw):
    text = f"第一项排除介质为{raw}。"
    values = ["ZX+9", "蓝Ω-7", "Q:2"]
    excluded = dict(field="介质", op="not_in", values=values)
    ref = condition(excluded, text, kind="exception")
    source, prop = study(text, {"介质": "TEXT"}, variant(text, excluded))
    current = candidate(source, prop, [ref])
    assert cite(text, [(text.index(v), v) for v in values]) == values
    for changed in [values[:-1], ["ZX+9", "蓝", "Q:2"], ["ZX+9", "蓝Ω-7", "Q"]]:
        _, other = study(text, {"介质": "TEXT"}, variant(text, dict(excluded, values=changed)))
        reject(source, other, [ref])
        mutated = candidate(source, other, [dict(ref, values=changed)])
        distinguish(current, mutated)
        assert contrast(source, excluded, where(other))[0] != "equal"


@pytest.mark.parametrize("expression", ["排除介质=准时", "介质=准时除外", "介质=准时的记录不计", "介质不为准时"])
def test_reverse_expression_keeps_the_entire_value(expression):
    text = f"第一项{expression}。"
    test = atom("介质", "准时", "ne")
    source, prop = study(text, {"介质": "TEXT"}, variant(text, test))
    result = candidate(source, prop, [condition(test, text, kind="exception")])
    assert result["grounding"]["claims"][0]["values"] == ["准时"]
    assert contrast(source, inverse(atom("介质", "准时")), where(prop), atom("介质", "准", "ne")) == [
        "equal", "different"]
    reject(source, prop, [condition(atom("介质", "准", "ne"), text, kind="exception")])


def test_legacy_basis_can_include_a_reduction_before_a_pending_predicate():
    text = "第一输入计数，第一输入水压>=18还是水压>18待定。"
    checks = [atom("水压", 18, op) for op in ("ge", "gt")]
    source, prop = study(text, {"水压": "INT"}, *(variant(text, t) for t in checks))
    claims = [condition(t, text, variant=i) for i, t in enumerate(checks, 1)]
    data = candidate(source, prop, claims, basis={"left.水压": text})
    assert data["question"] and len(list(registry.options(data["mandate"]))) == 2
    assert contrast(source, checks[0], where(prop), where(prop, 1)) == ["equal", "narrower"]
    reject(source, prop, [dict(claims[0], variant=2)])


@pytest.mark.parametrize("reverse", [False, True])
def test_occurrence_is_paired_with_its_peers_even_after_branch_reordering(reverse):
    clauses = ["渠型=A且水压>=12", "渠型=A且水压<3"]
    text = "第一项（" + "）或（".join(clauses) + "）。"
    shape = atom("渠型", "A")
    bounds = [atom("水压", 12, "ge"), atom("水压", 3, "lt")]
    order = [1, 0] if reverse else [0, 1]
    expr = {"any": [{"all": [shape, bounds[j]]} for j in order]}
    source, prop = study(text, {"水压": "INT", "渠型": "TEXT"}, variant(text, expr))
    claims = [condition(test, clauses[j], branch=i) for i, j in enumerate(order, 1)
              for test in (shape, bounds[j])]
    valid = candidate(source, prop, claims)
    assert where(valid["proposal"]) == [[shape, bounds[j]] for j in order]
    assert contrast(source, both(shape, either(*bounds)), where(prop)) == ["equal"]
    changed_ref(source, prop, claims, [dict(claims[0], quote=claims[2]["quote"]), *claims[1:]])
    changed_ref(source, prop, claims, [condition(shape, clauses[0]), claims[1], claims[3]])
    blocked(text, clauses[order[0]], "unresolved_quote", quoted=clauses[order[1]])
    reject(source, prop, [dict(claims[1], branch=2)])


def test_distributed_operand_and_reversed_bound():
    text = "第一项渠型=A且（12<=水压或水压<3）。"
    shape = atom("渠型", "A")
    high, low = atom("水压", 12, "ge"), atom("水压", 3, "lt")
    expr = {"all": [shape, {"any": [low, high]}]}
    source, prop = study(text, {"水压": "INT", "渠型": "TEXT"}, variant(text, expr))
    claims = [condition(shape, "渠型=A"), condition(high, "12<=水压"), condition(low, "水压<3")]
    valid = candidate(source, prop, claims)
    assert where(prop) == [[shape, low], [shape, high]]
    changed_ref(source, prop, claims, [dict(claims[0], branch=1), *claims[1:]])
    _, wrong = study(text, {"水压": "INT", "渠型": "TEXT"}, variant(text, {"all": [shape, low, high]}))
    bad = candidate(source, wrong, claims)
    distinguish(valid, bad)
    assert contrast(source, both(shape, either(high, low)), where(prop), where(wrong)) == ["equal", "narrower"]
    reject(source, wrong, [dict(claims[1], branch=2)])


def test_equivalent_set_and_disjunction_preserve_all_members():
    options = [atom("介质", "P"), atom("介质", "Q")]
    values = dict(field="介质", op="in", values=["Q", "P"])
    text = "第一项介质为[P,Q]。"
    source, prop = study(text, {"介质": "TEXT"}, variant(text, {"any": options}))
    first = candidate(source, prop, [condition(test, text) for test in options])
    text = "第一项介质=P或介质=Q。"
    source, prop = study(text, {"介质": "TEXT"}, variant(text, values))
    second = candidate(source, prop, [condition(values, text)])
    assert contrast(source, either(*options), where(first["proposal"]), where(second["proposal"]), options[0]) == [
        "equal", "equal", "narrower"]
    changed_ref(source, prop, [condition(values, text)], [condition(values, "介质=P")])
    blocked(text, text, "unbound_control", quoted="介质=P", required=["P", "Q"], used=["P"])


def test_sum_count_axis_require_their_own_active_quoted_operations_and_fields():
    text = "分子合计水量。分母计数。按渠型分组。旧版分子合计水量。样本按渠型分组。"
    source, prop = study(text, {"水量": "INT", "渠型": "TEXT"},
                         variant("分子合计水量", left=dict(op="sum", field="水量"), right=dict(op="count")),
                         axes={"渠型": "类型"})
    total = dict(slot="left", kind="measure", op="sum", field="水量", quote="分子合计水量", start=0)
    count = dict(slot="right", kind="measure", op="count", quote="分母计数")
    axis = dict(slot="axes.渠型", kind="axis", quote="按渠型分组", start=text.index("按渠型分组"))
    refs = [axis, total, count]
    data = candidate(source, prop, refs)
    assert data["locations"] == [[0, len(total["quote"])]]
    for invalid in (dict(axis, slot="axes.水量"), dict(axis, field="水量"), dict(count, slot="left"),
                    dict(total, field="渠型"), dict(total, table="T2"),
                    dict(total, start=text.rindex("分子合计水量"))):
        reject(source, prop, [*refs, invalid])
    for invalid in (dict(axis, start=text.rindex("按渠型分组")), dict(axis, quote="按渠型"),
                    dict(total, quote="分子合计")):
        changed_ref(source, prop, refs, [*refs, invalid])
    for ref in (axis, total):
        blocked(text, ref["quote"], "inactive", source_at=text.rindex(ref["quote"]), active=False)
    blocked(text, "按渠型分组", "unbound_control", quoted="按渠型", required="按渠型分组", used="按渠型")
    blocked(text, "分子合计水量", "unbound_control", quoted="分子合计", required="水量", used="")


@pytest.mark.parametrize("declared", [True, False])
def test_day_and_key_follow_explicit_source_ownership_with_legacy_fallback(monkeypatch, declared):
    text = "明细的卷号是业务键。明细的入馆日是业务日。核对表的册号是业务键。核对表的校验日是业务日。"
    tables = {"T1": dict(columns={"卷号": "TEXT", "入馆日": "DATE"}, name="档案", table="明细"),
              "T2": dict(columns={"册号": "TEXT", "校验日": "DATE"}, name="档案", table="核对表")}
    for tag, table in tables.items():
        table.update(column_order=list(table["columns"]), source_id=tag, snapshot_id=None)
    source = dict(materials=text, tables=tables, object="study", zone="UTC")
    raw = dict(name="档案", unit="", fact=dict(table="T1", keys=["卷号"], day="入馆日"),
               roster=dict(table="T2", keys=["册号"], day="校验日"), axes={},
               variants=[variant("明细的卷号是业务键")])
    prop = validate_proposal(raw, tables, text)["proposal"]
    refs = [dict(kind="identity", slot=slot, field=field, quote=field, start=text.index(field), table=tag)
            for slot, field, tag in (("identity", "卷号", "T1"), ("time", "入馆日", "T1"),
                                     ("identity", "册号", "T2"), ("time", "校验日", "T2"))]
    if not declared:
        # A bare identity or time reference spanning unlike tables is insufficient on today's wire.
        for item in refs:
            reject(source, prop, [dict(item, table=None)])
    current = candidate(source, prop, refs)
    actual = current["grounding"]["claims"]
    assert [(c["slot"], c["field"], c["table"]) for c in actual] == [
        ("identity", "卷号", "T1"), ("time", "入馆日", "T1"), ("identity", "册号", "T2"), ("time", "校验日", "T2")]
    for item in refs:
        reject(source, prop, [dict(item, table="T1" if item["table"] == "T2" else "T2")])


def test_position_can_recover_a_repeated_reference_but_cannot_waive_an_omission():
    phrase = "介质=Q3"
    text = f"旧版第一项{phrase}。现行第一项{phrase}。"
    test = atom("介质", "Q3")
    rule = variant("现行第一项", test)
    source, prop = study(text, {"介质": "TEXT"}, rule)
    ref = condition(test, phrase, start=text.rindex(phrase))
    valid = candidate(source, prop, [ref])
    changed_ref(source, prop, [ref], [condition(test, phrase)])
    blocked(text, phrase, "inactive", active=False, source_at=text.index(phrase))
    more = text + "第一项存期>=5。"
    columns = {"介质": "TEXT", "存期": "INT"}
    extended, partial = study(more, columns, rule)
    extra = atom("存期", 5, "ge")
    missing = candidate(extended, partial, [ref])
    assert missing["grounding"]["claims"] == valid["grounding"]["claims"]
    reject(extended, partial, [ref, condition(extra, "存期>=5")])
    _, complete = study(more, columns, variant("现行第一项", both(test, extra)))
    corrected = candidate(extended, complete, [ref, condition(extra, "存期>=5")])
    distinguish(missing, corrected)
    assert contrast(extended, both(test, extra), where(partial)) == ["wider"]


def test_nullary_predicate_and_typed_claim_values():
    text = "第一项装订=true且介质非空。"
    flag = atom("装订", True)
    present = dict(field="介质", op="present", values=[])
    source, prop = study(text, {"装订": "BOOL", "介质": "TEXT"}, variant(text, {"all": [flag, present]}))
    claims = [condition(t, text) for t in (flag, present)]
    assert candidate(source, prop, claims)["proposal"] == prop
    assert contrast(source, both(flag, present), where(prop), flag) == ["equal", "wider"]
    for invalid in (dict(claims[0], values=[1]), dict(claims[1], op="is_null")):
        reject(source, prop, [*claims, invalid])
    with pytest.raises(ValidationError):
        candidate(source, prop, [*claims, {k: v for k, v in claims[1].items() if k != "values"}])


def test_a_single_unqualified_exception_cannot_identify_two_distinct_tests():
    text = "第一项排除（介质=F或介质=G）。"
    tests = [atom("介质", v, "ne") for v in ("F", "G")]
    source, prop = study(text, {"介质": "TEXT"}, variant(text, {"all": tests}))
    claims = [condition(test, quote, kind="exception") for test, quote in zip(tests, ("介质=F", "介质=G"))]
    current = candidate(source, prop, claims)
    assert contrast(source, inverse(either(atom("介质", "F"), atom("介质", "G"))),
                    where(current["proposal"]), tests[0]) == ["equal", "wider"]
    with pytest.raises(ValidationError):
        candidate(source, prop, [dict(kind="exception", slot="left.介质", quote=text)])
    changed_ref(source, prop, claims, claims[:1])


def test_a_source_index_window_must_not_silently_end_a_value():
    value = "Z" * 600
    text = "第一项介质=" + value + "。"
    columns = {"介质": "TEXT"}
    full = atom("介质", value)
    source, prop = study(text, columns, variant("第一项介质", full))
    valid = candidate(source, prop, [condition(full, text)])
    assert where(valid["proposal"])[0][0]["values"] == [value]
    for length in (1, 256, 480, 512, 599):
        prefix, truncated = "第一项介质=" + value[:length], atom("介质", value[:length])
        _, short = study(text, columns, variant("第一项介质", truncated))
        reject(source, short, [condition(full, text)])
        changed = candidate(source, short, [condition(truncated, prefix)])
        distinguish(valid, changed)
        assert contrast(source, full, where(short)) == ["different"]
        blocked(text, text, "unbound_control", quoted=prefix, required=value, used=value[:length])


@pytest.mark.parametrize("field,kind,test,operand", [
    ("介质", "TEXT", atom("介质", "纸+6"), "介质=纸+6"),
    ("水压", "INT", atom("水压", 18, "ge"), "水压>=18"),
])
def test_review_keeps_the_supplied_whole_quote_occurrence(field, kind, test, operand):
    quote = f"第一项{operand}。"
    text = f"📄旧版{quote}现行{quote}"
    source, prop = study(text, {field: kind}, variant(quote, test))
    reject(source, prop, [condition(test, quote)])
    start = text.rindex(quote)
    data = candidate(source, prop, [condition(test, quote, start=start)])
    assert data["locations"] == [[start, start + len(quote)]]
    assert data["mandate"]["positions"] == data["locations"]
    blocked(text, quote, "inactive", source_at=text.index(quote), active=False)
    supported(text, quote, source_at=start, role="left")


@pytest.mark.parametrize("history_first", [False, True])
@pytest.mark.parametrize("broader", [False, True])
def test_align_uses_bound_context_or_operand_and_changes_only_locations(history_first, broader):
    quote = "第一项介质=纸+6。"
    current, previous = "现行" + quote, "旧版" + quote
    text = "🗂" + (previous + current if history_first else current + previous)
    test = atom("介质", "纸+6")
    source, prop = study(text, {"介质": "TEXT"}, variant(quote, test))
    start = text.index(current) + 2
    context = condition(test, current) if broader else condition(test, "介质=纸+6", start=text.index("介质", start))
    original, saved = deepcopy(prop), deepcopy(context)
    reject(source, prop, [context])
    # A repeated variant requires an explicit whole-quote coordinate on the new wire.
    direct = condition(test, quote, start=start)
    data = candidate(source, prop, [context, direct])
    assert context == saved and data["proposal"] == prop == original
    assert data["locations"] == [[start, start + len(quote)]]
    supported(text, current, quoted=context["quote"], at=context.get("start", text.index(current)))


def test_align_keeps_variant_specific_occurrences_and_is_atomic_on_ambiguity():
    quote = "第一项水压>=18还是水压>18？"
    text = quote + "📝" + quote
    tests = [atom("水压", 18, op) for op in ("ge", "gt")]
    source, prop = study(text, {"水压": "INT"}, *(variant(quote, t) for t in tests))
    positions = [text.rindex(quote), 0]
    claims = [condition(t, quote, variant=i, start=positions[i-1]) for i, t in enumerate(tests, 1)]
    before = deepcopy((source, prop, claims))
    reject(source, prop, [*claims, dict(claims[1], start=positions[0])])
    assert (source, prop, claims) == before
    result = candidate(source, prop, claims)
    assert result["locations"] == [[start, start + len(quote)] for start in positions]


def test_shared_claim_aligns_all_variants_in_a_mixed_measure_and_open_question():
    quote = "第一项计数，第一项水压>=18还是水压>18？"
    text = quote + quote
    tests = [atom("水压", 18, op) for op in ("ge", "gt")]
    source, prop = study(text, {"水压": "INT"}, *(variant(quote, t) for t in tests))
    claims = [dict(slot="left", kind="measure", op="count", quote="第一项计数", start=len(quote))]
    claims.extend(condition(t, quote, variant=i, start=len(quote)) for i, t in enumerate(tests, 1))
    result = candidate(source, prop, claims)
    assert result["locations"] == [[len(quote), len(text)]] * 2
    reject(source, prop, [*claims, dict(claims[1], start=0)])


@pytest.mark.parametrize("force", ["旧版", "假设", "样本", "样本待确认"])
def test_align_does_not_borrow_force_from_another_measure(force):
    quote = "第一项计数。"
    text = force + quote + "现行" + quote
    current = dict(kind="measure", slot="left", op="count", quote=quote, start=text.rindex(quote))
    for proposed in (force + quote, text):
        source, prop = study(text, {}, variant(proposed))
        result = candidate(source, prop, [current], pending=[proposed])
        assert result["proposal"]["unresolved"] == [proposed]
        blocked(text, quote, "unresolved_quote", source_at=text.rindex(quote), quoted=proposed)
    source, prop = study(text, {}, variant(quote))
    inactive = dict(kind="requirement", slot="goal", quote=quote, start=text.index(quote))
    blocked(text, quote, "inactive", source_at=text.index(quote), active=False)
    rejected_basis = candidate(source, prop, [inactive], pending=[force + quote])
    valid = candidate(source, prop, [current])
    assert valid["locations"] == [[text.rindex(quote), len(text)]]
    distinguish(valid, rejected_basis, path="variants[0].position")
    distinguish(valid, rejected_basis, path="grounding.claims")


def test_align_rejects_unrelated_partial_or_damaged_hints_for_repetitions():
    quote = "第一项介质"
    text = "第一项介质=Q3。第一项介质=Q3。"
    test = atom("介质", "Q3")
    source, prop = study(text, {"介质": "TEXT"}, variant(quote, test))
    bound = condition(test, "介质=Q3", start=text.rindex("介质"))
    with pytest.raises(ValidationError):
        candidate(source, prop, [])
    reject(source, prop, [bound])
    with pytest.raises(ValidationError):
        candidate(source, prop, [dict(bound, ref=[0, len(quote), "expired"])])
    start = text.rindex(quote)
    result = candidate(source, prop, [bound, condition(test, quote, start=start)])
    assert result["locations"] == [[start, start + len(quote)]]


def test_shared_measure_is_the_only_hint_for_two_variants():
    quote = "第一项计数。"
    question = "第一项水压>=18还是水压>18？"
    text = quote + question + quote
    tests = [atom("水压", 18, op) for op in ("ge", "gt")]
    source, prop = study(text, {"水压": "INT"}, *(variant(quote, t) for t in tests))
    claims = [condition(t, question, variant=i) for i, t in enumerate(tests, 1)]
    shared = dict(kind="measure", slot="left", op="count", quote=quote, start=text.rindex(quote))
    reject(source, prop, [*claims, dict(shared, variant=1)])
    result = candidate(source, prop, [*claims, shared])
    assert result["locations"] == [[text.rindex(quote), len(text)]] * 2


def test_review_preserves_only_the_legacy_whitespace_location():
    text = "第一项  计数。第一项\t计数。"
    normalized = "第一项 计数。"
    with pytest.raises(agent.Repair):
        study(text, {}, variant(normalized))
    exact = "第一项  计数。"
    source, prop = study(text, {}, variant(exact))
    data = candidate(source, prop, [dict(kind="measure", slot="left", op="count", quote=exact, start=0)])
    assert data["locations"] == [[0, len(exact)]]
    reject(source, prop, [dict(kind="measure", slot="left", quote=normalized)])
    original = dict(kind="text", source_id="sample", version=digest(text), complete=True,
                    shape=[len(text)], text=text)
    inputs = dict(task_id="study", scope="sample", sources=[original])
    unit, = learn_coverage.inventory(**inputs)["units"]
    for start, stop in ([text.rindex("第一项"), len(text)], [0, 3], [-1, 3],
                        [0, len(text) + 1], [False, 7], [4, 4]):
        ref = dict(item_id="measure", unit_id=unit["id"], source_id="sample", version=original["version"],
                   position=dict(start=start, end=stop), value=exact)
        report = learn_coverage.check(**inputs, citations=[ref])
        assert not report["matched"] and not report["partial"]
        assert report["rejected"][0]["reason"] in {"wrong_position", "wrong_value"}
