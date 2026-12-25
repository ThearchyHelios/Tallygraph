"""One interpreter for both distinguishing trials and sealed business observations."""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta

from ..contracts import Json, Refusal, digest, exact, number, require
from ..tsm.graph import Scoped
from ..tsm.knowledge import Expression, Test
from . import aggregate, facts
from .calendar import locate


def test(atom: Test, value):
    if atom.op == "is_null":
        return value is None
    if atom.op == "present":
        return value is not None
    if value is None:
        return None
    if atom.op in ("gt", "ge", "lt", "le"):
        a, b = number(value), number(atom.values[0])
        return {"gt": a > b, "ge": a >= b, "lt": a < b, "le": a <= b}[atom.op]
    same = any(str(value) == str(v) if isinstance(value, str) or isinstance(value, bool)
               else number(value) == number(v) for v in atom.values)
    return same == (atom.op in ("eq", "in"))


def matches(expr: Expression, row: Json):
    unknown = False
    for branch in expr:
        values = [test(t, row[t.field]) for t in branch]
        if all(values):
            return True
        if False not in values:
            unknown = True
    require(not unknown, "unknown_membership", "条件依赖的值缺失，不能按不符合处理。请补值或说明空值语义。")
    return not expr


def index_rows(items, relation, window, calendar):
    indexed, duplicates = {}, set()
    for item in items:
        row = item["row"]
        day, _ = locate(row[relation.day], "business_date", calendar)
        if not window["start"] <= day.isoformat() < window["end"]:
            continue
        parts = [row[k] for k in relation.keys]
        require(all(v is not None and str(v).strip() for v in parts), "null_identity", "业务键不完整。")
        key = (day.isoformat(), *map(str, parts))
        if key in indexed:
            duplicates.add(key)
        indexed[key] = item
    return indexed, sorted(duplicates)


def qualify(d: Scoped, raw, window, filters=()):
    """Obligations precede all filters. Never infer expected keys from observed keys."""
    pg, rule = d.program, d.program.rule
    require(pg.roster and "expected" in raw, "no_control", "没有独立应报清单，只能保留候选。")
    actual, duplicates = index_rows(raw["base"], pg.fact, window, d.binding.calendar)
    expected, conflicts = index_rows(raw["expected"], pg.roster, window, d.binding.calendar)
    start = date.fromisoformat(window["start"])
    days = {(start + timedelta(days=i)).isoformat() for i in range(window["days"])}
    gaps = sorted(days - {key[0] for key in expected})
    missing, extra = sorted(expected.keys() - actual.keys()), sorted(actual.keys() - expected.keys())
    errors = dict(uncovered_days=gaps, missing=missing, extra=extra, duplicates=duplicates,
                  duplicate_obligations=conflicts)
    proof = {"expected": len(expected), "observed": len(actual),
             "differences": {k: len(v) for k, v in errors.items()}, "keys": digest(sorted(expected)),
             "complete": not any(errors.values())}
    require(proof["complete"], "population_gap", "应报日、应报键与实收键未能逐一对应。未把缺报算作零。",
            proof=proof, examples={k: v[:6] for k, v in errors.items() if v})
    rows, membership = [], {}
    footprint = Counter()
    for key, item in sorted(actual.items()):
        row = item["row"]
        members = {k: str(row[col]) for k, col in pg.roles.items()
                   if row[col] is not None and str(row[col]).strip()}
        if not matches(rule.population, row):
            membership[key] = {"scope": False}
            continue
        require(all(f.dimension in members for f in filters), "unknown_scope", "查询限定所需的角色值缺失。")
        if not facts.match(filters, members):
            continue
        values, included = {}, {"scope": True}
        for name, term in (("left", rule.left), ("right", rule.right)):
            if not term:
                continue
            accept = matches(term.where, row)
            included[name] = accept
            footprint[name] += int(accept)
            value = (1 if term.op == "count" else row[term.field]) if accept else 0
            require(not isinstance(value, float), "precision", "请提供可精确求和的十进制文本或整数。")
            values[name] = exact(number(value))
        membership[key] = {**included, "values": values}
        rows.append({"id": digest(key), "at": key[0], "day": key[0], "members": members,
                     "labels": members, "values": values, "coordinate": [item["query_id"], item["index"]]})
    proof.update(in_scope=len(rows), qualified=dict(footprint), contexts={
        name: digest([window, rule.wire()["population"], [f.wire() for f in filters], term.wire()])
        for name, term in (("left", rule.left), ("right", rule.right)) if term
    })
    require(rows, "empty_population", "应报依据已核对，但没有符合共同总体的对象。", proof=proof)
    return rows, proof, membership


def reduce(d, window, rows, proof, groups):
    valid = all(k in r["members"] for r in rows for k in groups)
    point = aggregate.aggregate(d.model, {"base": rows}, window, groups if valid else [])
    if not valid:
        point["partition_issue"] = Refusal("missing_role", "分类角色不完整，仅保留已验证的总体。").wire()
    point["coverage"]["base"]["obligation"] = proof
    return point
