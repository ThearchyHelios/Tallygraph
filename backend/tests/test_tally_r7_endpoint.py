"""Compare the two Host entry points on the same sealed synthetic occurrences."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.host import agent, learn_assessment, learn_evidence, learn_grounding, learn_protocol
from app.tally.host.learn_knowledge import Knowledge
from app.tally.host.learn_review import Review, anchors
from app.tally.host.learn_sources import Sources
from app.tally.host.learning import validate_proposal


FACT = "D4 是实际明细"
CONTROL = "H9 是独立应报清单"


def scenario(mode="split", extra=""):
    if mode == "joined":
        title, day, keys = "冷链交接", "handover", ["case_no", "leg"]
        text = f"{FACT}且{CONTROL}且双方采用业务日 {day} 和业务键 {keys[0]}、{keys[1]}。"
    else:
        title, day, keys = "排练场次", "show_day", ["stage_no", "session_no"]
        text = f"{FACT}。{CONTROL}。双方采用业务日 {day}。两表采用联合身份 {keys[0]}、{keys[1]}。"
    columns = {day: "DATE", **dict.fromkeys(keys, "TEXT")}
    tables = {"D4": dict(table="lines", columns=columns, source_id="one", snapshot_id="s1"),
              "H9": dict(table="plan", columns=columns, source_id="one", snapshot_id="s1")}
    if mode != "joined":
        tables["H9"].update(table="lines", source_id="two", snapshot_id="s2")
        tables["X6"] = dict(table="lines", columns=columns, source_id="three", snapshot_id="s3",
                            name="明细" if mode == "shadow" else "旁册")
    quote = title + "计数"
    materials = "旧版资料仅供参考。" + text + extra + quote + "。"
    draft = dict(name=title, unit="", axes={}, fact=dict(table="D4", day=day, keys=keys),
                 roster=dict(table="H9", day=day, keys=keys),
                 variants=[dict(meaning=quote, quote=quote, left=dict(op="count"))])
    prop = validate_proposal(draft, tables, materials)["proposal"]
    book = Sources(dict(materials=materials, tables=tables))
    memory = Knowledge(dict(object="synthetic", tables=tables),
                       SimpleNamespace(uid="unit", actor="synthetic", revision=1, incoming=None), book)
    review = Review(book, memory)
    review.discover([])
    claims = [dict(kind="source", slot="fact", table="D4", quote=FACT),
              dict(kind="source", slot="roster", table="H9", quote=CONTROL)]
    for table in ("D4", "H9"):
        for column in (day, *keys):
            claims.append(dict(kind="identity", slot="time" if column == day else "identity",
                               quote=column, start=materials.index(column), table=table, field=column))
    return book, prop, review.operative, claims


def evaluate(inputs, version):
    book, prop, needs, claims = inputs

    def usable(section):
        return learn_assessment.usable(book, [], section)

    if version == 1:
        located = learn_grounding.locate(book, claims)
        assert [book.read(item["ref"]) for item in located] == [c["quote"] for c in claims]
        relation = {}
        bound, _, _ = learn_protocol.prepare(book, prop, dict(version=1, claims=claims), needs=needs,
                                            usable=usable, relation=relation)
        assert bound == located
    else:
        gap, relation = learn_evidence.source_binding(book, prop, usable, needs=needs)
        if gap:
            raise agent.Repair(gap)
    assert not relation["pending"], [(n.kind, n.slot, n.span, n.text(book)) for n in needs
                                     if n.kind in ("day", "key")]
    assert relation["independence"] == learn_evidence.independence(book, prop, usable)
    assert relation["independence"] and all(book.read(p) for p in relation["references"])
    return relation


@pytest.mark.parametrize("mode", ["split", "joined", "shadow"])
@pytest.mark.parametrize("version", [0, 1])
def test_explicit_role_heads_and_shared_grain(mode, version):
    inputs = scenario(mode)
    relation = evaluate(inputs, version)
    assert relation["pair"] == learn_evidence.identity(inputs[1])
    assert {r["table"] for r in relation["roles"]} == {"D4", "H9"}
    if version:
        assert relation == evaluate(inputs, 0)


def test_broad_quote_tests_only_the_identified_active_endpoint():
    inputs = scenario()
    inputs[-1][0]["quote"] = "旧版资料仅供参考。" + FACT
    assert evaluate(inputs, 1) == evaluate(inputs, 0)
    for bad in ("旧版资料仅供参考", "D4", CONTROL):
        inputs[-1][0]["quote"] = bad
        with pytest.raises(agent.Repair):
            evaluate(inputs, 1)


@pytest.mark.parametrize("mode", ["split", "joined", "shadow"])
def test_anchored_endpoint_never_supplies_a_missing_or_opposed_role(mode):
    for extra in ("H9 是 D4 的副本。", "H9 不是独立应报清单。", "D4 是独立应报清单。"):
        inputs = scenario(mode, extra)
        for version in (0, 1):
            with pytest.raises(agent.Repair):
                evaluate(inputs, version)
    book, prop, needs, claims = scenario(mode)
    changed = deepcopy(prop)
    for link in ("fact", "roster"):
        changed[link]["keys"].reverse()
    for version in (0, 1):
        with pytest.raises(agent.Repair):
            evaluate((book, changed, needs, claims), version)
    swapped = dict(prop, fact=prop["roster"], roster=prop["fact"])
    with pytest.raises(agent.Repair):
        evaluate((book, swapped, needs, claims), 0)
    with pytest.raises(agent.Repair):
        evaluate((book, prop, needs, [dict(claims[0], table="H9")]), 1)
    tables = {**book.tables, "H9": dict(book.tables["H9"], snapshot_id=None)}
    unversioned = Sources(dict(materials=book.text, tables=tables))
    for version in (0, 1):
        with pytest.raises(agent.Repair):
            evaluate((unversioned, prop, tuple(anchors(unversioned)), claims), version)


def test_competing_explicit_registries_remain_ambiguous():
    book, prop, _, claims = scenario()
    tables = {**book.tables, "X6": dict(book.tables["X6"], name="D4")}
    ambiguous = Sources(dict(materials=book.text, tables=tables))
    for version in (0, 1):
        with pytest.raises(agent.Repair):
            evaluate(scenario("split", "X6 是独立应报清单。"), version)
        with pytest.raises(agent.Repair):
            evaluate((ambiguous, prop, tuple(anchors(ambiguous)), claims), version)


@pytest.mark.parametrize("mode", ["split", "joined", "shadow"])
def test_a_single_range_covers_distinct_subjects_without_granting_another_role(mode):
    book, prop, needs, claims = scenario(mode)
    start = book.text.index(FACT)
    end = book.text.index(prop["fact"]["keys"][-1]) + len(prop["fact"]["keys"][-1])
    joint = [dict(c, quote=book.text[start:end], start=start) for c in claims]
    expected = evaluate((book, prop, needs, joint), 1)
    assert expected == evaluate((book, prop, needs, claims), 0)
    assert len({tuple(r["ref"]) for r in expected["roles"]}) == 2
    for wrong in (dict(joint[0], table="H9"), dict(joint[1], table="D4"), dict(joint[2], slot="identity")):
        with pytest.raises(agent.Repair):
            evaluate((book, prop, needs, [wrong]), 1)


@pytest.mark.parametrize("mode", ["split", "joined", "shadow"])
def test_shared_range_cannot_invent_independence_or_override_a_denial(mode):
    book, prop, needs, claims = scenario(mode)
    for changed in (book.text.replace("独立", ""), book.text + "D4 不是实际明细。"):
        current = Sources(dict(materials=changed, tables=book.tables))
        joint = [dict(c, quote=changed, start=0) for c in claims]
        for version in (0, 1):
            with pytest.raises(agent.Repair):
                evaluate((current, prop, tuple(anchors(current)), joint), version)
