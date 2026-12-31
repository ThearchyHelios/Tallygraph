"""Synthetic logic fixtures. Typed expectations are supplied separately from the original prose.

These tests exercise structural and execution checks. No model output, attestation, read receipt
or authorization is constructed. A literal match has no authority over its business meaning.
"""
from collections import defaultdict
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from itertools import product
import json
import operator
from types import SimpleNamespace

import pytest

from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning, learn_coverage, learn_eligibility, learn_inventory
from app.tally.host import learn_reextract, learn_registration, learning_events, learning_turn
from app.tally.tse import qualified
from app.tally.tsm import predicates
from app.tally.tsm.knowledge import Test as Predicate


class Example(str):
    """Keep the public parameter ID while pairing it with a separately written expression."""
    def __new__(cls, text, expression):
        value = super().__new__(cls, text)
        value.expression = expression
        return value


def atom(field, op, *values):
    return dict(field=field, op=op, values=list(values))


def both(*terms):
    return {"all": list(terms)}


def either(*terms):
    return {"any": list(terms)}


def inverse(term):
    return {"not": term}


def tree(expr):
    if not expr:
        return None
    if type(expr) is dict:
        return expr
    return either(*(both(*branch) for branch in expr))


def _leaves(node):
    if not node:
        return
    if "field" in node:
        yield node
    elif "not" in node:
        yield from _leaves(node["not"])
    else:
        for child in next(iter(node.values())):
            yield from _leaves(child)


def _literal(value, physical):
    if physical in ("INTEGER", "DECIMAL"):
        return Decimal(str(value))
    if physical == "DATE":
        return date.fromisoformat(value)
    return value


def _representatives(values, physical):
    """Every boundary, every nonempty interval, a remainder class and SQL NULL."""
    yield None
    if physical == "TEXT":
        yield from sorted(values)
        different = ""
        while different in values:
            different += "."
        yield different
    elif physical == "BOOLEAN":
        yield from (False, True)
    else:
        step = timedelta(days=1) if physical == "DATE" else 1
        ordered = sorted({_literal(v, physical) for v in values})
        if not ordered:
            ordered = [date(2024, 1, 1) if physical == "DATE" else 0]
        yield ordered[0] - step
        for i, value in enumerate(ordered):
            if i and physical == "DECIMAL":
                yield (ordered[i-1] + value) / 2
            elif i and ordered[i-1] + step < value:
                yield value - step
            yield value
        yield ordered[-1] + step


def _rows(columns, nodes):
    literals = defaultdict(set)
    for node in nodes:
        for term in _leaves(node):
            literals[term["field"]].update(term["values"])
    cells = [_representatives(values, columns[key]) for key, values in literals.items()]
    return [dict(zip(literals, row, strict=True)) for row in product(*cells)]


def _rank(node, row, columns):
    """Independent lattice oracle. False < Unknown < True."""
    if node is None:
        return 2
    if "not" in node:
        return 2 - _rank(node["not"], row, columns)
    for name, operation in (("all", min), ("any", max)):
        if name in node:
            return operation(_rank(x, row, columns) for x in node[name])
    name, op = node["field"], node["op"]
    value = row[name]
    if op in ("present", "is_null"):
        return 2 * ((value is None) == (op == "is_null"))
    if value is None:
        return 1
    values = tuple(_literal(v, columns[name]) for v in node["values"])
    if op in ("in", "not_in"):
        return 2 * ((value in values) == (op == "in"))
    return 2 * getattr(operator, op)(value, values[0])


def _execute(node, columns, rows):
    dnf = predicates.normalize(node) if node else []
    expr = [[Predicate.model_validate(t) for t in branch] for branch in dnf]
    domains = {k: predicates.domain(schema) for k, schema in columns.items()}
    compiled = predicates.condition(expr, domains)
    ranks = []
    for row in rows:
        expected = _rank(node, row, columns)
        assert compiled.truth(row) is (False, None, True)[expected], (node, row)
        if expected == 1:
            with pytest.raises(Refusal) as error:
                qualified.matches(expr, row, domains)
            assert error.value.code == "unknown_membership"
        else:
            assert qualified.matches(expr, row, domains) is (expected == 2)
        ranks.append(expected)
    return ranks


def direction(reference, observed):
    """Membership deltas alone cannot detect a change between unknown and false."""
    before = {i for i, value in enumerate(reference) if value == 2}
    after = {i for i, value in enumerate(observed) if value == 2}
    if after - before:
        return "different" if before - after else "wider"
    if before - after:
        return "narrower"
    return "equal" if reference == observed else "unknown"


def compare(columns, reference, *plans):
    nodes = [tree(expr) for expr in (reference, *plans)]
    rows = _rows(columns, nodes)
    before, *after = [_execute(node, columns, rows) for node in nodes]
    return [direction(before, values) for values in after]


def members(columns, rows, population, component):
    return {str(i) for i, row in enumerate(rows)
            if _rank(tree(population), row, columns) == _rank(tree(component), row, columns) == 2}


COLUMNS = dict(zone="TEXT", mode="TEXT", mass="DECIMAL", when_at="DATE",
               site="TEXT", item="TEXT", verified="BOOLEAN")


def claim(text, term, quote, *, role="left", start=None, branch=None, negated=False):
    return dict(kind="exception" if negated else "condition", slot=role + "." + term["field"],
                quote=quote, start=text.index(quote) if start is None else start,
                op=term["op"], values=term["values"], branch=branch)


def unsigned(state):
    assert learn_registration.confirmed(state) is None
    result = learn_eligibility.assess(SimpleNamespace(state=state))
    assert result["ready"] is False and result["gaps"][0]["reason"] == "registration_missing"
    missing = learn_reextract.review(state)
    assert missing["status"] == "not_run" and missing["pending"][0]["kind"] == "unavailable"


def plan(text, left, *alternatives, case=None, right=None, pop=None, quote=None, claims=None,
         basis=None, roster=False):
    """Run the product parser on plain unsigned input. Never manufacture a completed second request."""
    text = str(text)
    table, key, day = ("facts", "serial", "stamp") if case else ("F", "item", "when_at")
    tables = deepcopy(case.tables) if case else {"F": dict(table="events", columns=COLUMNS, snapshot_id=None)}
    for asset in tables.values():
        asset.update(column_order=list(asset["columns"]), source_id="sample")
    if roster:
        tables["R"] = dict(table="expected", columns={key: "TEXT", day: "DATE"}, source_id="roster",
                           column_order=[key, day], snapshot_id=None)
    state = dict(object="sample", zone="UTC", materials=text, tables=tables)

    def count(expr):
        return dict(op="count", field=None, where=tree(expr))

    variants = [dict(quote=quote or text, meaning="计数" + str(i), population=tree(pop),
                     left=count(expr), right=count(right) if right is not None else None)
                for i, expr in enumerate([left, *alternatives])]
    raw = dict(name="记录数", unit="", fact=dict(table=table, keys=[key], day=day), axes={},
               roster=dict(table="R", keys=[key], day=day) if roster else None,
               variants=variants, question="采用哪一种解释？" if alternatives else "", basis=basis or {},
               grounding=dict(version=1, claims=claims or [dict(kind="requirement", slot="goal",
                                                                 quote=quote or text)]))
    state.update(active_learning.candidate(state, raw))
    assert state["suggestions"]["basis"] == (basis or {})
    unsigned(state)
    return state


def differences(first, second):
    """Only exercise the pure comparison of two typed proposals. No saved receipt or eligibility."""
    assert first["materials"] == second["materials"] and first["tables"] == second["tables"]
    return list(learn_reextract._compare(first, dict(second=second["proposal"], positions=second["locations"],
                                                     grounding=second["grounding"], notices=second["notices"],
                                                     withheld=[])))


def distinguish(first, second, *, path="variants[0].left"):
    for a, b in ((first, second), (second, first)):
        diff = differences(a, b)
        assert path in {row["path"] for row in diff}, diff


def exercise(text, source, good, bad, *, case=None):
    columns = case.tables["facts"]["columns"] if case else COLUMNS
    positive, negative = compare(columns, source, good, bad)
    assert positive == "equal" and negative != "equal", (text, positive, negative)
    valid = plan(text, good, case=case)
    mutant = plan(text, bad, case=case)
    distinguish(valid, mutant)
    return valid


def occurrences(state, role="left"):
    """Positions come from the production projection, before any logical simplification."""
    rule = learn_registration.execution(state["proposal"], 0)
    return [(path, value) for path, value in learn_registration.atoms(rule)
            if path.startswith(role + ".any[") and ".all[" in path]


def cite(text, spans):
    """Locate the supplied spans with the production source inventory, without any registry."""
    text = str(text)
    source = dict(kind="text", source_id="sample", version=digest(text), complete=True,
                  shape=[len(text)], text=text)
    args = dict(task_id="logic", scope="sample", sources=[source])
    units = learn_coverage.inventory(**args)["units"]
    citations = []
    for i, (offset, word) in enumerate(spans):
        stop = offset + len(word)
        unit, = [u for u in units if u["position"]["start"] <= offset < stop <= u["position"]["end"]]
        citations.append(dict(item_id=str(i), unit_id=unit["id"], source_id=unit["source_id"],
                              version=unit["version"], position=dict(start=offset, end=stop), value=str(word)))
    report = learn_coverage.check(**args, citations=citations)
    assert report["semantic_coverage"] == "unknown" and report["registry"] is None
    assert not report["rejected"] and len(report["matched"]) + len(report["partial"]) == len(spans)
    assert all("text_semantics_unknown" in r["reasons"] and "registry_unknown" in r["reasons"]
               for r in report["residual"])
    broken = [dict(c, value=c["value"] + "!") for c in citations]
    rejection = learn_coverage.check(**args, citations=broken)
    assert [item["reason"] for item in rejection["rejected"]] == ["wrong_value"] * len(spans)
    return [text[offset:offset + len(word)] for offset, word in spans]


def supplement(state, answer, scope):
    """Separate source coordinates across serialization. A correction remains unconfirmed."""
    previous = deepcopy(state)
    learn_inventory.pin("logic", previous)
    # A pure unsigned proposal event, never a registration or saved dispatch.
    chain = learning_events.append([], task_id="logic", revision=1, action_id="draft",
                                   actor_id="sample", kind="propose", payload=previous)
    prior = learning_events.project(json.loads(json.dumps(chain)))
    current = deepcopy(prior["current"])
    current["learning_events"] = chain
    pending = SimpleNamespace(kind="answer", body=SimpleNamespace(selection=None), revision=2,
                              actor="sample", uid="logic", action_id="supplement", usage={},
                              answers_hash=digest(current.get("answers", [])),
                              incoming=dict(response=answer, answer_kind="correction", scope=scope, issue_id=""))
    learning_turn.Turn.attach_answer(pending, current, prior)
    entry, = current["answers"]
    assert entry["kind"] == "supplement" and entry["prior_head"] == prior["head"]
    assert entry["answer_kind"] == "correction" and entry["scope"] == scope
    assert pending.usage["supplement"] == digest(entry)
    assert learning_events.project(chain)["current"] == previous
    with pytest.raises(Refusal) as caught:
        learning_turn.Turn.attach_answer(pending, deepcopy(previous), prior)
    assert caught.value.code == "stale_issue"
    learn_inventory.pin("logic", current)
    assert current["materials"] == previous["materials"] and current["proposal"] == previous["proposal"]
    assert current["inventory"]["version"] != previous["inventory"]["version"]
    assert learn_reextract._withheld(current) == [0]
    unsigned(current)
    return current
