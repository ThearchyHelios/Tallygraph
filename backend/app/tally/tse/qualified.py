"""One interpreter for both distinguishing trials and sealed business observations."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfoNotFoundError

from ..contracts import Json, Period, Refusal, digest, exact, number, require
from ..tsm.graph import Scoped
from ..tsm.knowledge import Expression, Test
from ..tsm import predicates as pred
from ..tsm.evaluation import evaluate
from .request import tree
from . import aggregate
from .calendar import resolve


def test(atom: Test, value, spec=None):
    if spec is None:
        physical = "BOOLEAN" if type(value) is bool else "INTEGER" if type(value) is int else "TEXT"
        spec = pred.domain(physical)
    return pred.compare(atom, value, spec)


def matches(expr: Expression, row: Json, domains=None):
    root, atoms = pred.expression(expr)
    verdict = pred.evaluate(root, lambda i: test(atoms[i], row[atoms[i].field],
                                                domains[atoms[i].field] if domains else None))
    require(verdict is not None, "unknown_membership", "条件依赖的值缺失，不能按不符合处理。请补值或说明空值语义。")
    return verdict


def business_day(row, relation, calendar, domains):
    spec = domains[relation.day]
    require(spec.kind == "date" and spec.date_kind == relation.date_kind
            and (relation.date_kind == "business_date" or spec.calendar == calendar),
            "clock_drift", "日期域、时间戳转换与批准日历不一致。")
    day = spec.read(row[relation.day])
    require(day is not None, "invalid_date", "日期依据为空，无法判断归期。")
    return day.isoformat()


def index_rows(items, relation, window, calendar, domains):
    indexed, duplicates = {}, set()
    for item in items:
        row = item["row"]
        day = business_day(row, relation, calendar, domains)
        if not window["start"] <= day < window["end"]:
            continue
        parts = [domains[k].key(row[k]) for k in relation.keys]
        require(all(v is not None and str(v).strip() for v in parts), "null_identity", "业务键不完整。")
        key = (day, *parts)
        if key in indexed:
            duplicates.add(key)
        indexed[key] = item
    return indexed, sorted(duplicates)


def _checked_period(d: Scoped, window: Json) -> Period:
    """A date-only caller has no clock fields. A supplied clock must match in full."""
    message = "期间边界与已批准日历不一致。"
    require(isinstance(window, dict) and type(window.get("days")) is int
            and isinstance(window.get("start"), str) and isinstance(window.get("end"), str),
            "window_drift", message)
    try:
        period = Period(start=window["start"], end=window["end"])
        actual = resolve(period, d.binding.calendar)
    except (ValueError, ZoneInfoNotFoundError):
        raise Refusal("window_drift", message) from None

    if window.keys() == {"start", "end", "days"}:
        pg = d.program
        for rel, domains in ((pg.fact, pg.domains), (pg.roster, pg.control)):
            spec = domains.get(rel.day)
            require(spec and spec.kind == "date" and spec.date_kind == rel.date_kind == "business_date",
                    "window_drift", message)
            pred.check_clock(spec.physical, "business_date", None)
        actual = {k: actual[k] for k in ("start", "end", "days")}
    else:
        require(type(window.get("seconds")) is int and window.get("closed") is actual["closed"],
                "window_drift", message)
    require(window == actual, "window_drift", message)
    return period


def qualify(d: Scoped, raw, window, filters=(), logic=None):
    """Obligations precede all filters. Never infer expected keys from observed keys."""
    pg, rule = d.program, d.program.rule
    require(pg.roster and "expected" in raw, "no_control", "没有独立应报清单，只能保留候选。")
    require(pg.domains and pg.control, "untyped_release", "需为旧学习定义补充字段类型后重新试算。")
    period = _checked_period(d, window)
    actual, duplicates = index_rows(raw["base"], pg.fact, window, d.binding.calendar, pg.domains)
    expected, conflicts = index_rows(raw["expected"], pg.roster, window, d.binding.calendar, pg.control)
    days = {(period.start + timedelta(days=i)).isoformat() for i in range(period.days)}
    gaps = sorted(days - {key[0] for key in expected})
    missing, extra = sorted(expected.keys() - actual.keys()), sorted(actual.keys() - expected.keys())
    errors = dict(uncovered_days=gaps, missing=missing, extra=extra, duplicates=duplicates,
                  duplicate_obligations=conflicts)
    proof = {"expected": len(expected), "observed": len(actual),
             "differences": {k: len(v) for k, v in errors.items()}, "keys": digest(sorted(expected)),
             "complete": not any(errors.values())}
    require(proof["complete"], "population_gap", "应报日、应报键与实收键未能逐一对应。未把缺报算作零。",
            proof=proof, examples={k: v[:6] for k, v in errors.items() if v})
    return _members(d, actual, window, proof, filters, logic)


def _control_total(batch, records, members, window):
    """A control total covers only its dates and counts. It cannot establish member identity."""
    period = Period(start=window["start"], end=window["end"])
    dates = {(period.start + timedelta(days=i)).isoformat() for i in range(period.days)}
    observed = Counter(k[0] for k in members)
    counts = {}
    day, total = batch.date_column, batch.fields["total"]
    read_day = pred.domain(batch._physical[day], "date").read
    read_value = pred.domain(batch._physical[total], "number").read
    for record in records:
        row = record["row"]
        value = read_day(row[day])
        require(value is not None, "invalid_date", "控制记录缺少归属日期。")
        key = value.isoformat()
        if key not in dates:
            continue
        amount = read_value(row[total])
        require(amount is not None and amount >= 0 and amount == int(amount) and key not in counts,
                "invalid_control", "控制表每天应有唯一非负整数。")
        counts[key] = int(amount)
    return dict(snapshot=batch.snapshot_id, table=batch.table, day=day, count=total,
                days=len(dates), received=len(counts), control=digest(counts),
                matched=counts.keys() == dates and all(counts[k] == observed[k] for k in dates))


def observe(d: Scoped, raw, window, *, batch=None):
    """Measure an explicitly confirmed visible projection. Never manufacture expected keys."""
    pg = d.program
    require(pg.roster is None and set(raw) == ({"base", "batch"} if batch else {"base"}) and pg.domains, "unbound_observation",
            "仅允许在单一已绑定事实来源上探索。")
    require(window == resolve(Period(start=window["start"], end=window["end"]), d.binding.calendar),
            "window_drift", "期间与时区不一致。")
    actual, duplicates = index_rows(raw["base"], pg.fact, window, d.binding.calendar, pg.domains)
    require(not duplicates, "duplicate_fact", "实际记录出现重复的日键，不能按唯一事实计算。")
    require(actual, "empty_population", "期间没有可见记录，无法推断零值。")
    proof = dict(observed=len(actual), expected=None, complete=False, observed_keys=digest(sorted(actual)))
    if batch:
        proof["batch"] = _control_total(batch, raw["batch"], actual, window)
    rows, proof, members = _members(d, actual, window, proof, (), None)
    require(rows and all(proof["qualified"].values()), "empty_input", "缺少计入项，不能将缺报推断为零。")
    return cell(d, rows, True), proof, members


def _members(d, actual, window, proof, filters, logic):
    pg, rule = d.program, d.program.rule
    if logic is None:
        logic = pred.conjunction(list(range(len(filters))))
    pred.validate(logic, len(filters))
    atoms = [Test(field=pg.roles[f.dimension], op="in" if f.op == "in" else "not_in",
                  values=f.members) for f in filters]
    for atom in atoms:
        spec = pg.domains[atom.field]
        domain = {spec.read(i["row"][atom.field]) for i in actual.values()}
        require(set(pred.literals(atom, spec)) <= domain, "member_unconfirmed",
                "限定成员在该期没有依据，请核对编码或是否适用。")
    rows, membership = [], {}
    inputs = rule.inputs()
    footprint = Counter({key: 0 for key in inputs})
    zeros = Counter({key: 0 for key in inputs})
    population = selected = 0
    for key, item in sorted(actual.items()):
        row = item["row"]
        state = membership[key] = {"scope": False, "population": matches(rule.population, row, pg.domains)}
        if not state["population"]:
            continue
        population += 1
        hit = pred.evaluate(logic, lambda i: test(atoms[i], row[atoms[i].field], pg.domains[atoms[i].field]))
        require(hit is not None, "unknown_scope", "限定条件结果未知，缺少必要的角色值。")
        if not hit:
            continue
        selected += 1
        values = {}
        state.update(scope=True, values=values)
        for name, term in inputs.items():
            state[name] = matches(term.where, row, pg.domains)
            if not state[name]:
                continue
            value = 1 if term.op == "count" else pg.domains[term.field].read(row[term.field])
            require(value is not None, "null_value", "符合资格的记录缺少计入值。")
            footprint[name] += 1
            zeros[name] += int(value == 0)
            values[name] = exact(value)
        if not values:
            continue
        members, member_gaps = {}, {}
        for k, col in pg.roles.items():
            if row.get(col) is not None and str(row[col]).strip():
                try:
                    members[k] = pg.domains[col].key(row[col])
                except Refusal as exc:
                    # Optional projection. Required predicates have already been evaluated above.
                    member_gaps[k] = exc.wire()
        rows.append({"id": digest(key), "at": key[0], "day": key[0], "members": members,
                     "labels": members, "member_gaps": member_gaps, "values": values, "coordinate": [item["query_id"], item["index"]]})
    proof.update(population=population, in_scope=selected, participants=len(rows), ineligible=selected-len(rows),
                 qualified=dict(footprint), zeros=dict(zeros), membership=digest(list(membership.items())),
                 contexts={name: digest([window, rule.wire()["population"], logic,
                                         [f.wire() for f in filters], term.wire(),
                                         {k: v.wire() for k,v in pg.domains.items()}])
                           for name, term in inputs.items()})
    require(selected, "empty_population", "当前可见记录中没有符合统计总体和查询范围的对象。", proof=proof)
    return rows, proof, membership


def cell(d, rows, parent=False):
    # No placeholder records. The additive identity belongs only to a proved empty set.
    identities = sorted(r["id"] for r in rows)
    require(len(set(identities)) == len(rows), "duplicate_fact", "同一身份不可重复计入。")
    result = {"proofs": {"base": {"n": len(rows), "members": digest(identities), "missing": False}},
              "support": len(rows), "states": {}}
    values = {}
    for key, measure in d.model.measures.items():
        participants = [r for r in rows if key in r["values"]]
        state = aggregate.reduce_state(participants, key, measure, allow_float=False)
        state.update(members=digest(sorted(r["id"] for r in participants)),
                     empty=not participants, observed_zeros=sum(r["values"][key] == "0" for r in participants))
        result["states"][key] = state
        values[key] = number(state["value"])
    try:
        formula = evaluate(d.model, values)
    except Refusal as exc:
        if parent or exc.code != "denominator_domain":
            raise
        return {**result, "value": None, "formula": {}, "undefined": exc.code}
    return {**result, "formula": {k: exact(v) for k, v in formula.items()}, "value": exact(formula[d.model.output])}


def reduce(d, window, rows, proof, groups):
    require(proof["complete"] and len(rows) == proof["participants"], "population_gap", "计入集合和覆盖证明不一致。")
    parent = cell(d, rows, True)
    require(all(st["support"] == proof["qualified"][k] for k, st in parent["states"].items()),
            "input_coverage", "输入计入键数量与资格核验不同。")
    coverage = {"base": {"expected":window["days"], "seen":window["days"], "rule":"independent_day_keys",
                         "complete":True, "obligation":proof}}
    point = {"window": window, "coverage": coverage, "parent": parent, "groups": [], "cells": [],
             "partition": {}, "parent_origin": "independent_reduction"}
    if not groups:
        return point
    try:
        buckets = defaultdict(list)
        for r in rows:
            for role in groups:
                if gap := r.get("member_gaps", {}).get(role):
                    raise Refusal(gap["code"], gap["message"])
            require(all(k in r["members"] for k in groups), "missing_role", "计入对象缺少分组成员。")
            buckets[tuple(r["members"][k] for k in groups)].append(r)
        require(buckets and len(buckets) <= d.model.policy.max_groups, "partition_size", "没有可分组对象或分组过多。")
        parts = []
        for key, records in sorted(buckets.items()):
            require(len(records) >= d.model.policy.min_group_size, "small_group", "分组低于展示下限。")
            parts.append({"members": list(key), "labels": list(key), **cell(d, records)})
        for key, state in parent["states"].items():
            ids = sorted(r["id"] for records in buckets.values() for r in records if key in r["values"])
            require(state["members"] == digest(ids) and
                    sum(number(part["states"][key]["value"]) for part in parts) == number(state["value"]),
                    "partition_gap", "分节点成员或数值不能还原父级。")
        point.update(groups=groups, cells=parts, partition={"base": {**parent["proofs"]["base"],
                                                                  "exclusive": True, "complete": True}})
    except Refusal as exc:
        point["partition_issue"] = exc.wire()
    return point


def compute(bound, groups, raw):
    endpoints, materials, issue = {}, {}, None
    d, q = bound.definition, bound.request
    for side, clock in bound.windows.items():
        try:
            relevant = {}
            for name, rel in (("base", d.program.fact), ("expected", d.program.roster)):
                domains = d.program.domains if name == "base" else d.program.control
                relevant[name] = [r for r in raw[name] if clock["start"] <= business_day(
                    r["row"], rel, d.binding.calendar, domains) < clock["end"]]
            rows, proof, states = qualify(d, relevant, clock, q.filters, tree(q))
            endpoints[side] = reduce(d, clock, rows, proof, groups)
            materials[side] = {"raw": relevant, "raw_hash": digest(relevant),
                               "eligibility": [[list(k), v] for k, v in states.items()],
                               "facts": {"base": rows}, "clock": clock, "groups": groups}
        except Refusal as exc:
            if side != "reference":
                raise
            issue = exc.wire()
    return endpoints, materials, issue


def replay(d, q, original, clock, receipts):
    require(clock == original["clock"], "window_drift", "原始执行期间与绑定不同。")
    links = d.program.links()
    require(original["raw"].keys() == links.keys() and original.get("raw_hash") == digest(original["raw"]),
            "receipt_mismatch", "实收来源或行内容与原始回执不一致。")
    seen = set()
    for name, records in original["raw"].items():
        source = links[name]
        for item in records:
            receipt = receipts.get(item["query_id"])
            position = (item["query_id"], item["index"])
            require(receipt and receipt["source_id"] == source.source_id and not receipt["truncated"]
                    and type(item["index"]) is int and 0 <= item["index"] < receipt["row_count"]
                    and receipt["snapshot"] == source.snapshot_id and position not in seen,
                    "receipt_mismatch", "材料与授权回执不符。")
            seen.add(position)
        if source.date_kind != "business_date" or any(r.get("node") == "projection" for r in receipts.values()):
            matches = [r for r in receipts.values() if r["source_id"] == source.source_id]
            period = digest([clock["start"], clock["end"]])
            require(len(matches) == 1 and matches[0].get("windows", {}).get(name, {}).get(period)
                    == digest([[i["index"], i["row"]] for i in records]),
                    "receipt_mismatch", "窗口行、时间戳或查询坐标与实收回执不符。")
    rows, proof, states = qualify(d, original["raw"], clock, q.filters, tree(q))
    require(original["eligibility"] == [[list(k), v] for k, v in states.items()],
            "eligibility_drift", "总体、资格或实际计入证据与原件不一致。")
    require(rows == original["facts"]["base"], "scope_mismatch", "依据原始条件无法重建计入对象。")
    return reduce(d, clock, rows, proof, original["groups"])
