"""C03. Merge group states within one business window, then evaluate the original graph."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from fractions import Fraction

from ..contracts import Json, digest, exact, number, require
from ..tsm.evaluation import evaluate
from ..tsm.model import ModelRevision
from .facts import UNKNOWN_MEMBER, boolean_value

REDUCTION_VERSION = "tse.reductions/1"


def prove(model: ModelRevision, point: Json) -> Json:
    groups, cells, parent = point["groups"], point["cells"], point["parent"]
    require(groups and cells and set(point["partition"]) == set(model.facts),
            "no_rollup", "汇总需要已保存的分组状态与计入键分区。")
    require(all(model.dimensions[g].membership == "exclusive" for g in groups),
            "overlapping_roles", "该角色未获准按互斥分区汇总。")
    keys = {tuple(c["members"]) for c in cells}
    require(len(keys) == len(cells) and all(len(k) == len(groups) for k in keys),
            "ambiguous_cells", "分组粒度或成员身份不能唯一还原。")
    for fact, proof in point["partition"].items():
        total = parent["proofs"][fact]
        require(proof["complete"] and proof["exclusive"] and point["coverage"][fact]["complete"]
                and total["members"] == proof["members"]
                and total["n"] == proof["n"] == sum(c["proofs"][fact]["n"] for c in cells),
                "partition_gap", "无法证明各分区与总体使用同一批计入键。")
    states, inputs = {}, {}
    for key, measure in model.measures.items():
        parts = [c["states"][key] for c in cells]
        original, op = parent["states"][key], measure.state
        require(all(s["operation"] == op for s in [original, *parts])
                and all(sum(s[k] for s in parts) == original[k] for k in ("support", "skipped")),
                "state_coverage", "汇总的状态、支持量或缺失量与原值不同。")
        values = [number(s["value"]) for s in parts]
        detail = {}
        if op == "distinct":
            require(all("set" in s and len(s["set"]) == number(s["value"]) == len(set(s["set"]))
                        for s in [original, *parts]), "missing_set", "只有去重数，没有可复核的成员集合。")
            union = {item for s in parts for item in s["set"]}
            require(union == set(original["set"]), "different_members", "成员并集与总体原集合不同。")
            result = Fraction(len(union))
            detail["duplicates_removed"] = int(sum(values) - result)
        elif op in {"sum", "count"}:
            result = sum(values, Fraction())
        elif op in {"min", "max"}:
            result = (min if op == "min" else max)(values)
        else:
            # No implicit time-axis or last-write tie policy on cross-member states.
            require(False, "snapshot_axis", "时点状态未获跨成员合并授权。")
        require(result == number(original["value"]), "different_parent", "合并基础状态不能还原父值。")
        states[key] = {"method": op, "value": exact(result), **detail}
        inputs[key] = result
    values = {k: exact(v) for k, v in evaluate(model, inputs).items()}
    require(values == parent["formula"] and values[model.output] == parent["value"],
            "different_output", "按合并状态重算的公式与原报不一致。")
    return {"method": "group_state_merge/1", "output": values[model.output], "states": states,
            "groups": groups, "count": len(cells), "partition": digest(point["partition"]),
            "parent": digest(parent), "window": point["window"], "basis": "same_facts_independent_reduction"}


def _partition_keys(graph, facts):
    keys = {key for cells in facts.values() for key in cells if key is not None}
    require(len(keys) <= graph.policy.max_groups, "too_many_groups", "超过分组上限，无法证明全量分区。")
    return sorted(keys)


def reduction_states(graph, facts, reductions):
    """Serialize the independent reductions in the same member order as full_partitions."""
    if not reductions:
        return {}
    keys = _partition_keys(graph, facts)
    # A structural zero has no source cell. align_v2 checks that such gaps
    # are permitted and only additive states or distinct can have them.
    return {oid: {"parent": cells[None],
                  "groups": [cells.get(k, {"qualified": 0, "valid": 0}) for k in keys]}
            for oid, cells in reductions.items()}


def _filter_key(op, schedules):
    # Two operands can use the same effective predicates under different layer
    # IDs. Only the windows and active predicates affect row membership.
    schedule = schedules.get(op.fact_id, {}).get(op.operand_id, {})
    active = []
    for item in schedule.get("slices", ()):
        predicate = item["effective_predicate"]
        if predicate is None:
            continue
        span, signature = item["period"], digest(predicate)
        if active and active[-1][1:] == (span["start"], signature):
            active[-1] = (active[-1][0], span["end"], signature)
        else:
            active.append((span["start"], span["end"], signature))
    return op.fact_id, digest(op.where.wire()) if op.where else None, tuple(active)


def _day(raw, period):
    try:
        day = date.fromisoformat(raw) if type(raw) is str else None
    except ValueError:
        day = None
    require(day and day.isoformat() == raw and (period is None or period.start <= day < period.end),
            "partition_gap", "终态日期或分组业务日格式无效或超出请求期间。")
    return raw


def _state_counts(op, state, supports, grouped, period):
    oid = op.operand_id
    require(isinstance(state, dict) and state.keys() == {"parent", "groups"}
            and isinstance(state["groups"], list) and len(state["groups"]) == len(supports) - 1,
            "partition_gap", f"{oid} 的 reduction_states 与分区数量不符。")
    cells = [state["parent"], *state["groups"]]
    fields = {"qualified", "valid", "at"} if op.op == "latest" else {"qualified", "valid"}
    for cell, support in zip(cells, supports, strict=True):
        require(isinstance(cell, dict) and cell.keys() == fields,
                "partition_gap", f"{oid} 的 reduction_states 字段不符。")
        q, v = cell["qualified"], cell["valid"]
        require(type(q) is int and type(v) is int and 0 <= v <= q <= support
                and (op.missing != "reject" or q == v) and (op.missing != "skip" or not q or v),
                "partition_gap", f"{oid} 的 qualified、valid 与支持量或缺失策略不符。")
        if op.op == "latest":
            _day(cell["at"], period)
    if grouped:
        require(all(sum(g[k] for g in state["groups"]) == state["parent"][k] for k in ("qualified", "valid")),
                "partition_gap", f"{oid} 的分组计入数与父级不守恒。")
    return tuple(c["qualified"] for c in cells), tuple(c["valid"] for c in cells)


def _shared_counts(ops, values, supports, unfiltered, states, grouped, period):
    """Resolve count vectors (parent first) independently of operand order."""
    qualified = supports if unfiltered else None
    valid, reject = {}, set()
    for op in ops:
        oid, term = op.operand_id, op.measure_term
        q = v = None
        if states is not None and oid in states:
            q, v = _state_counts(op, states[oid], supports, grouped, period)
        elif op.op == "count":
            counts = values[oid]
            require(all(n.denominator == 1 and 0 <= n <= sup for n, sup in zip(counts, supports, strict=True)),
                    "partition_gap", f"{oid} 的 COUNT 与支持量不符。")
            counts = tuple(map(int, counts))
            if not term or op.missing != "skip":
                q = counts
            if term and op.missing != "zero":
                v = counts
        if q is not None:
            require(qualified is None or qualified == q, "partition_gap", f"{oid} 的 qualified 与同条件计数不符。")
            qualified = q
        if v is not None:
            require(valid.setdefault(term, v) == v, "partition_gap", f"{oid} 的 valid 与同度量计数不符。")
        if term and op.missing == "reject":
            reject.add(term)
    # A successful reject-mode reduction proves all qualified rows were valid.
    for term in reject:
        if term in valid:
            require(qualified is None or qualified == valid[term], "partition_gap", "reject 的 valid 与 qualified 不符。")
            qualified = valid[term]
    if qualified is not None:
        for term in reject:
            valid[term] = qualified
        for counts in valid.values():
            require(all(v <= q for v, q in zip(counts, qualified, strict=True)),
                    "partition_gap", "同过滤条件的 valid 超出 qualified。")
    return qualified, valid


def _check_implied_weights(averages, sums, limits):
    """Older receipts can imply an exact count even without a COUNT column."""
    ranges = []
    for avg, total, limit in zip(averages, sums, limits, strict=True):
        if not avg:
            require(not total and limit > 0, "partition_gap", "零均值与同条件 SUM 或支持量冲突。")
            ranges.append((1, limit))
        else:
            n = total / avg
            require(n.denominator == 1 and 1 <= n <= limit, "partition_gap", "SUM 与 AVG 无法还原有效计数。")
            ranges.append((int(n), int(n)))
    counts = [lo if lo == hi else None for lo, hi in ranges]
    if len(ranges) > 1:
        lo, hi = ranges[0]
        require(sum(a for a, _ in ranges[1:]) <= hi and sum(b for _, b in ranges[1:]) >= lo,
                "partition_gap", "分组 SUM 与 AVG 还原的计数与父级不守恒。")
        # A zero mean hides its denominator. Conservation still determines
        # the last unknown count, whether it belongs to a group or the parent.
        if counts.count(None) == 1:
            missing = counts.index(None)
            known = sum(n for n in counts[1:] if n is not None)
            counts[missing] = known if missing == 0 else counts[0] - known
    return tuple(counts)


def _check_measure_values(ops, values, supports, qualified, valid):
    sums, bounds, distinct = {}, {}, {}
    implied = []
    for op in ops:
        term, column = op.measure_term, values[op.operand_id]
        if op.op == "sum":
            require(sums.setdefault(term, column) == column, "partition_gap", "同过滤同度量 SUM 不一致。")
        elif op.op in {"min", "max"}:
            key = term, op.missing, op.op
            require(bounds.setdefault(key, column) == column, "partition_gap", "同过滤同度量极值不一致。")
        elif op.op == "distinct":
            policies = distinct.setdefault(term, {})
            require(policies.setdefault(op.missing, column) == column,
                    "partition_gap", "同过滤同度量同缺失策略的 DISTINCT 不一致。")
    for policies in distinct.values():
        if "skip" in policies and "zero" in policies:
            require(all(z - s in (0, 1) for z, s in zip(policies["zero"], policies["skip"], strict=True)),
                    "partition_gap", "同过滤同度量 DISTINCT(zero) 与 DISTINCT(skip) 的基数差必须为 0 或 1。")
    for op in ops:
        term, column = op.measure_term, values[op.operand_id]
        if op.op == "avg" and term in sums:
            weights = valid.get(term) if op.missing == "skip" else qualified
            if weights is not None:
                require(all(a * n == s for a, n, s in zip(column, weights, sums[term], strict=True)),
                        "partition_gap", "同条件 AVG 与有效计数的乘积不等于 SUM。")
            else:
                implied.append((op, _check_implied_weights(column, sums[term], qualified or supports)))
        if op.op in {"avg", "latest", "max"}:
            lower = bounds.get((term, op.missing, "min"))
            upper = bounds.get((term, op.missing, "max"))
            if lower is not None:
                require(all(lo <= x for lo, x in zip(lower, column, strict=True)),
                        "partition_gap", f"{op.operand_id} 低于同条件 MIN。")
            if upper is not None:
                require(all(x <= hi for x, hi in zip(column, upper, strict=True)),
                        "partition_gap", f"{op.operand_id} 超出同条件 MAX。")
    return implied, distinct


@dataclass(frozen=True)
class _LegacyCounts:
    """Parent first, then each partition for a single effective filter."""
    lower: tuple[int, ...]
    upper: tuple[int, ...]
    valid: dict[str, tuple[int | None, ...]]
    distinct: dict[str, dict[str, tuple[Fraction, ...]]]


def _merge_counts(left, right):
    if left is None:
        return right
    require(all(a is None or b is None or a == b for a, b in zip(left, right, strict=True)),
            "partition_gap", "同条件 SUM/AVG 还原的计数与其他操作数冲突。")
    return tuple(a if a is not None else b for a, b in zip(left, right, strict=True))


def _tighten_qualified(lower, upper):
    """Intersect each count with the parent minus all other partitions."""
    while True:
        group_min, group_max = sum(lower[1:]), sum(upper[1:])
        lower[0], upper[0] = max(lower[0], group_min), min(upper[0], group_max)
        require(lower[0] <= upper[0], "partition_gap", "父级计入数与分组计入数范围冲突。")
        changed = False
        for i in range(1, len(lower)):
            lo, hi = lower[i], upper[i]
            lower[i] = max(lo, lower[0] - (group_max - hi))
            upper[i] = min(hi, upper[0] - (group_min - lo))
            changed |= lo != lower[i] or hi != upper[i]
        if not changed:
            return


def _legacy_counts(ops, values, supports, qualified, valid, implied, distinct):
    """Retain partial denominators without treating an unknown count as zero."""
    valid = valid.copy()
    for avg, counts in implied:
        if avg.missing != "skip":
            qualified = _merge_counts(qualified, counts)
        if avg.missing != "zero":
            valid[avg.measure_term] = _merge_counts(valid.get(avg.measure_term), counts)

    # A reject-mode sibling proves equality even for partially known vectors.
    reject = {op.measure_term for op in ops if op.measure_term and op.missing == "reject"}
    for term in reject & valid.keys():
        qualified = _merge_counts(qualified, valid[term])
    if qualified is not None:
        for term in reject:
            valid[term] = qualified

    # A single input yields identical MIN, MAX, AVG and LATEST values.
    first = {}
    floor = [0] * len(supports)
    for op in ops:
        if op.op in {"min", "max", "avg", "latest"}:
            column = values[op.operand_id]
            baseline = first.setdefault((op.measure_term, op.missing), column)
            for i, (a, b) in enumerate(zip(baseline, column, strict=True)):
                floor[i] = max(floor[i], 1 if a == b else 2)
    bounds = [*valid.values(), *(column for policies in distinct.values() for column in policies.values())]
    lower, upper = [], []
    for i, support in enumerate(supports):
        # Keep each exact SUM/AVG denominator even if other means were zero.
        q = qualified[i] if qualified is not None else None
        lo = max((int(vec[i]) for vec in bounds if vec[i] is not None), default=0)
        lower.append(max(floor[i], lo, q or 0))
        upper.append(support if q is None else q)
        require(lower[-1] <= upper[-1] <= support, "partition_gap", "同条件操作数超出可计入行数。")
    _tighten_qualified(lower, upper)
    return _LegacyCounts(tuple(lower), tuple(upper), valid, distinct)


def _check_latest(graph, op, groups, rows, total, parts, state, period):
    require(total in parts, "partition_gap", "父操作数不属于任何分组终态。")
    day_term = graph.facts[op.fact_id].day_term
    days = None
    if day_term in groups:
        days = [_day(row["groups"][day_term], period) for row in rows]
        last = max(days)
        require(all(v == total for v, d in zip(parts, days, strict=True) if d == last),
                "partition_gap", "最新业务日的终态值与父级不一致。")
    if state is not None:
        dates = [cell["at"] for cell in state["groups"]]
        require(days is None or dates == days, "partition_gap", "终态日期与分组业务日不一致。")
        last = max(dates)
        require(state["parent"]["at"] == last
                and all(v == total for v, at in zip(parts, dates, strict=True) if at == last),
                "partition_gap", "最新时点或终态值与父级不一致。")


def _distinct_key(kind, raw):
    if kind == "number":
        return number(0 if raw is None else raw)
    if kind == "boolean":
        return False if raw is None else boolean_value(raw)
    # The missing sentinel for text is distinct from the literal string "0".
    return ("null_zero", 0) if raw is None else (type(raw).__name__, raw)


def _unknown_distinct_keys(parts, unknown, missing, state, joins):
    """Only unmatched rows can contribute non-null values under this display label."""
    literal_rows = 0
    keys = set()
    for i in unknown:
        cell = state["groups"][i]
        literal_rows += cell["valid"]
        literal = cell["valid"] > 0
        null_zero = cell["valid"] < cell["qualified"] and missing == "zero"
        require(parts[i] == int(literal) + int(null_zero), "partition_gap", "未知分组的去重基数与有效行数冲突。")
        if literal:
            keys.add(("str", UNKNOWN_MEMBER))
        if null_zero:
            keys.add(("null_zero", 0))
    qualified = state["parent"]["qualified"]
    for join in joins:
        matched = join.input_fact_rows - join.unmatched_rows
        lo, hi = max(0, qualified - matched), min(qualified, join.unmatched_rows)
        require(lo <= literal_rows <= hi, "partition_gap", f"未知分组非空计数超出关联证明可行区间 [{lo}, {hi}]。")
    return keys


def _unknown_memberships(columns, index, known=0):
    """If only skip is visible, matched NULLs are optional and add no key."""
    for literal in (False, True):
        nonnull = known + int(literal)
        if "skip" in columns and columns["skip"][index] != nonnull:
            continue
        if "reject" in columns:
            if columns["reject"][index] == nonnull and ("zero" not in columns or columns["zero"][index] == nonnull):
                yield literal, False
        elif "zero" in columns:
            delta = columns["zero"][index] - nonnull
            if delta in (0, 1):
                yield literal, bool(delta)
        else:
            yield literal, None


@dataclass(frozen=True, slots=True)
class _UnknownMode:
    """Joint bounds for unmatched literals, matched NULLs and their sum."""
    l_lo: int
    m_lo: int
    q_lo: int
    l_hi: int
    m_hi: int
    q_hi: int

    def __add__(self, other):
        return _UnknownMode(self.l_lo + other.l_lo, self.m_lo + other.m_lo, self.q_lo + other.q_lo,
                            self.l_hi + other.l_hi, self.m_hi + other.m_hi, self.q_hi + other.q_hi)


def _unknown_modes(columns, index, lo, hi, valid):
    for literal, null in _unknown_memberships(columns, index):
        if valid is not None and bool(valid) != literal:
            continue
        # All valid rows here are unmatched literals. With skip alone a NULL
        # may contribute to Q without changing the observed cardinality.
        l_lo = int(literal) if valid is None else valid
        l_hi = hi if literal and valid is None else l_lo
        m_lo, m_hi = int(null is True), 0 if null is False else hi
        q_lo, q_hi = max(lo, l_lo + m_lo), min(hi, l_hi + m_hi)
        if q_lo <= q_hi:
            yield _UnknownMode(max(l_lo, q_lo - m_hi), max(m_lo, q_lo - l_hi), q_lo,
                               min(l_hi, q_hi - m_lo), min(m_hi, q_hi - l_lo), q_hi)


def _reachable_pairs(pairs, a_lo, a_hi, b_lo, b_hi):
    """Choose the same literal groups for both the minimum and maximum row sums."""
    if a_lo > a_hi or b_lo > b_hi:
        return False
    if a_lo == b_lo == 0:
        return True
    if a_hi <= 50_000 and all(a == b for a, b in pairs):
        # Exact group sizes collapse the two coordinates into one bitset.
        low, high = max(a_lo, b_lo), min(a_hi, b_hi)
        if low > high:
            return False
        mask = (1 << (high + 1)) - 1
        bits = 1
        for weight, _ in pairs:
            if weight <= high:
                bits |= (bits << weight) & mask
        return bool(bits >> low)

    # Leaving a group on the matched side preserves a state. Assigning it to
    # unmatched rows increases both coordinates by the endpoints of its range.
    reachable = {(0, 0)}
    for (a, b), count in Counter(pairs).items():
        # Equal ranges are interchangeable. Binary batches still allow every
        # multiplicity from zero through count without scanning one group at a time.
        batch = 1
        while count:
            take = min(batch, count)
            dx, dy = take * a, take * b
            added = {(x + dx, y + dy) for x, y in reachable if x + dx <= a_hi and y + dy <= b_hi}
            if any(x >= a_lo and y >= b_lo for x, y in added):
                return True
            reachable.update(added)
            count -= take
            batch *= 2
    return False


def _fits_unknown_groups(target, groups, joins, known_min, known_max, parent_lo, parent_hi):
    fixed = _UnknownMode(0, 0, 0, 0, 0, 0)
    pairs = []
    for modes in groups:
        allowed = [m for m in modes if (target[0] or not m.l_lo) and (target[1] is not False or not m.m_lo)]
        if not allowed:
            return False
        if len(allowed) == 1:
            fixed += allowed[0]
        else:
            # The only remaining ambiguity is a zero-policy singleton key.
            # Its entire [a, b] range goes to either literals or matched NULLs.
            pairs.append((allowed[0].q_lo, allowed[0].q_hi))

    # A and B are the sums of the minima and maxima across the ambiguous groups.
    # If literal groups take (x, y), the matched groups take (A - x, B - y).
    total_lo = sum(a for a, _ in pairs)
    total_hi = sum(b for _, b in pairs)
    required = max(parent_lo, known_min + fixed.q_lo + total_lo)
    if required > min(parent_hi, known_max + fixed.q_hi + total_hi):
        return False

    # Ordinary keys always consume matched rows. Include them in both the
    # matched and total bounds so capacity is tested on one assignment.
    unmatched = min((j.unmatched_rows for j in joins), default=parent_hi)
    matched = min((j.input_fact_rows - j.unmatched_rows for j in joins), default=parent_hi)
    if required > unmatched + matched:
        return False

    # Minimum costs must fit each side and both requested keys need witnesses.
    x_lo = max(int(target[0] and not fixed.l_lo), known_min + fixed.m_lo + total_lo - matched)
    x_hi = min(total_lo - int(target[1] is True and not fixed.m_lo), unmatched - fixed.l_lo)
    # The sum of the two capped maxima must reach the required total.
    y_lo = max(0, required - matched - fixed.l_hi)
    y_hi = min(total_hi, unmatched + known_max + fixed.m_hi + total_hi - required)
    return _reachable_pairs(pairs, x_lo, x_hi, y_lo, y_hi)


def _legacy_unknown_union(known_keys, unknown, term, counts, joins):
    """Reconcile every DISTINCT policy with one choice of keys per display group."""
    columns = counts.distinct[term]
    valid = counts.valid.get(term)
    lower, upper = counts.lower, counts.upper
    # Count vectors start with the parent. Partition indexes are zero-based.
    indices = [i + 1 for i in unknown]
    groups = [tuple(_unknown_modes(columns, i, lower[i], upper[i], valid[i] if valid is not None else None))
              for i in indices]
    known_min = sum(lower[1:]) - sum(lower[i] for i in indices)
    known_max = sum(upper[1:]) - sum(upper[i] for i in indices)
    return any(_fits_unknown_groups(target, groups, joins, known_min, known_max, lower[0], upper[0])
               for target in _unknown_memberships(columns, 0, known_keys))


def _check_distinct(graph, op, groups, rows, column, supports, weights, state, *, legacy_counts, join_proofs=None):
    total, *parts = column
    limits = weights if weights is not None else supports
    require(all(v.denominator == 1 and 0 <= v <= n and (weights is None or bool(v) == bool(n))
                for v, n in zip(column, limits, strict=True)), "partition_gap", "去重基数与有效计入行数不符。")
    if not groups:
        return
    # The bounds coincide for a single nonempty group or an empty partition.
    require(max(parts, default=0) <= total <= sum(parts, Fraction()),
            "partition_gap", "父去重基数超出分组上下界。")
    if op.measure_term in groups:
        kind = graph.glossary.terms[op.measure_term].value_kind
        is_lookup_term = op.measure_term not in graph.binding.facts[op.fact_id].term_columns
        unknown_member_edges = {
            edge.edge_id for edge in graph.binding.relations.values()
            if edge.from_fact == op.fact_id and op.measure_term in edge.exposed_terms
            and edge.unmatched_policy == "unknown_member"
        } if is_lookup_term and kind in {"text", "identity", "code"} else set()
        unknown = []
        keys = set()
        for idx, (row, value) in enumerate(zip(rows, parts, strict=True)):
            raw = row["groups"][op.measure_term]
            if unknown_member_edges and raw == UNKNOWN_MEMBER:
                unknown.append(idx)
                continue
            # Undo the display label only for the lookup's missing operand.
            # Its zero can coincide with a real 0 or False in another group.
            if is_lookup_term and raw == UNKNOWN_MEMBER:
                raw = None
            if state is not None:
                cell = state["groups"][idx]
                if raw is None:
                    require(cell["valid"] == 0, "partition_gap", "缺失分组的 valid 计数必须为 0。")
                else:
                    require(cell["valid"] == cell["qualified"], "partition_gap", "非空分组的 valid 计数必须等于 qualified。")
            require(value in (0, 1) and not (value and raw is None and op.missing != "zero"),
                    "partition_gap", "按度量分组的去重基数与分组键不符。")
            # A filtered-out operand can still have a supported, visible group.
            key = _distinct_key(kind, raw) if value or row["support"][op.fact_id] > 0 else None
            if value:
                keys.add(key)
        if unknown_member_edges:
            joins = [jp for jp in join_proofs or () if jp.edge_id in unknown_member_edges]
            if state is None:
                feasible = _legacy_unknown_union(len(keys), unknown, op.measure_term, legacy_counts, joins)
            else:
                keys.update(_unknown_distinct_keys(parts, unknown, op.missing, state, joins))
                feasible = total == len(keys)
            require(feasible, "partition_gap", "父去重基数与可见分组及关联证明可行范围不一致。")
        else:
            require(total == len(keys), "partition_gap", "父去重基数与可见有效分组成员去重数不一致。")


def verify_reductions(graph, groups, parent, supports, rows, states, *, period=None, rule_schedules=None,
                      fact_proofs=None):
    """Cross-check independent parent and unmasked cells, including pre-state receipts."""
    required = {oid for oid, op in graph.operands.items() if op.op not in {"sum", "count"}}
    if states is not None:
        require(isinstance(states, dict) and states.keys() == required,
                "partition_gap", "reduction_states 操作数范围不符。")
    require(groups or not rows, "partition_gap", "未分组时不得有分区。")
    members = set()
    for row in rows:
        key = tuple((type(row["groups"][g]), row["groups"][g]) for g in groups)
        require(key not in members and key == tuple((type(v), v) for v in row["members"]),
                "partition_gap", "分区成员重复或 members 与 groups 类型或值不一致。")
        members.add(key)
        for term in groups:
            if row["groups"][term] == UNKNOWN_MEMBER:
                require(all(term not in binding.term_columns or row["support"].get(fid) == 0
                            for fid, binding in graph.binding.facts.items()),
                        "partition_gap", f"直连事实的分组键 {term} 存在保留缺失标记。")
    by_filter = {}
    for op in graph.operands.values():
        by_filter.setdefault(_filter_key(op, rule_schedules or {}), []).append(op)
    for (fid, where, windows), ops in by_filter.items():
        sizes = (supports[fid], *(row["support"][fid] for row in rows))
        require(all(type(n) is int and n >= 0 for n in sizes), "partition_gap", "支持量必须为非负整数。")
        values = {op.operand_id: (number(parent[op.operand_id]),
                                  *(number(row["operands"][op.operand_id]) for row in rows)) for op in ops}
        unfiltered = not where and not windows
        qualified, valid = _shared_counts(ops, values, sizes, unfiltered, states, groups, period)
        implied, distinct = _check_measure_values(ops, values, sizes, qualified, valid)
        legacy_counts = None
        if states is None and any(term in groups for term in distinct):
            legacy_counts = _legacy_counts(ops, values, sizes, qualified, valid, implied, distinct)
        for op in ops:
            oid = op.operand_id
            column = values[oid]
            weights = valid.get(op.measure_term) if op.missing == "skip" else qualified
            if op.op == "distinct":
                # An all-null skip reduction would have been refused. If valid
                # is unavailable, qualified still bounds the cardinality.
                proof = fact_proofs.get(fid) if fact_proofs else None
                _check_distinct(graph, op, groups, rows, column, sizes, weights or qualified,
                                states[oid] if states else None, legacy_counts=legacy_counts,
                                join_proofs=proof.join_proofs if proof else None)
                continue
            if op.op in {"min", "max", "avg", "latest"} and weights is not None:
                require(all(n > 0 for n in weights), "partition_gap", f"{oid} 缺少有效计入行。")
            if not groups:
                continue
            total, *parts = column
            if op.op in {"sum", "count"}:
                require(sum(parts, Fraction()) == total, "partition_gap", f"{oid} 的分组汇总与父操作数不守恒。")
            elif op.op in {"min", "max"}:
                extreme = min if op.op == "min" else max
                require(parts and extreme(parts) == total, "partition_gap", f"{oid} 的分组极值与父操作数不符。")
            elif op.op == "avg":
                require(parts and min(parts) <= total <= max(parts), "partition_gap", f"{oid} 的父均值超出分组值域。")
                if weights is not None:
                    weighted = sum((v * n for v, n in zip(parts, weights[1:], strict=True)), Fraction())
                    require(weighted == total * weights[0], "partition_gap", f"{oid} 的分组加权汇总与父操作数不守恒。")
            elif op.op == "latest":
                _check_latest(graph, op, groups, rows, total, parts, states[oid] if states else None, period)


def align_v2(graph, facts, groups, raw_counts, *, reduction_states=None, period=None, rule_schedules=None,
             fact_proofs=None):
    """Outer-align only aggregate states and prove the full partition before D."""
    from .aggregate import evaluate_v2

    require(facts.keys() == graph.facts.keys() == raw_counts.keys() and all(None in b for b in facts.values()),
            "partition_gap", "跨事实对齐缺少独立聚合分支或父量。")
    keys = _partition_keys(graph, facts)
    parent, supports = {}, {}
    for fid, cells in facts.items():
        n, operands = cells[None]
        required = {oid for oid, op in graph.operands.items() if op.fact_id == fid}
        require(operands.keys() == required and 0 <= n <= raw_counts[fid],
                "partition_gap", "事实父量与核验范围或操作数不一致。")
        require(n >= graph.policy.min_group_size or n == 0 and raw_counts[fid] == 0,
                "small_population", "总体缺失或低于最小样本量。")
        parent.update(operands)
        supports[fid] = n
        if groups:
            partitions = [v for k, v in cells.items() if k is not None]
            require(sum(size for size, _ in partitions) == n, "partition_gap", "分区无法还原父级计入数。")
    parent_values, total = evaluate_v2(graph, parent, parent=True)
    rows = []
    additive = graph.is_linear_additive(graph.output)
    for key in keys:
        operands, counts = {}, {}
        for fid, cells in facts.items():
            if key in cells:
                size, values = cells[key]
                require(size >= graph.policy.min_group_size, "small_group", "存在低于展示下限的分组。")
            else:
                require(graph.facts[fid].missing_group == "structural_zero" and
                        all(graph.operands[o].op in {"sum", "count", "distinct"} for o in cells[None][1]),
                        "missing_fact", "部分事实缺失，不能推定为零。")
                size, values = 0, dict.fromkeys(cells[None][1], Fraction())
            operands.update(values)
            counts[fid] = size
        values, value = evaluate_v2(graph, operands, parent=False)
        parts = {k: exact(v) for k, v in operands.items()}
        members = dict(zip(groups, key, strict=True))
        row = {**members, **parts, "groups": members, "members": list(key), "support": counts,
               "operands": parts, "value": exact(value) if value is not None else None}
        if graph.policy.ratio:
            numerator, denominator = graph.policy.ratio
            # Single-period share of the parent. Two-period C06 uses the unmasked states.
            if numerator in values:
                row["contribution"] = exact(values[numerator] / parent_values[denominator])
        elif additive:
            row["contribution"] = row["value"]
        rows.append(row)
    verify_reductions(graph, groups, parent, supports, rows, reduction_states,
                      period=period, rule_schedules=rule_schedules, fact_proofs=fact_proofs)
    return exact(total), {k: exact(v) for k, v in parent.items()}, rows, supports


def display_v2(graph, rows, display):
    if not display:
        return list(rows), None
    shown = [row for row in rows if all((row["groups"][f.dimension] in f.members) == (f.op == "in")
                                        for f in display.filters)]
    if display.order_by == "contribution_abs_desc":
        require(all("contribution" in row for row in shown), "no_contribution", "无法证明可加贡献。")
        shown.sort(key=lambda r: -abs(number(r["contribution"])))
    elif display.order_by in {"value_asc", "value_desc"}:
        sign = -1 if display.order_by == "value_desc" else 1
        shown.sort(key=lambda r: (r["value"] is None, sign * number(r["value"] or 0)))
    shown = shown[:display.limit]
    visible = {tuple(r["members"]) for r in shown}
    hidden = [r for r in rows if tuple(r["members"]) not in visible]
    if not display.include_hidden_summary or not hidden:
        return shown, None
    parts = {k: exact(sum(number(r["operands"][k]) for r in hidden))
             for k, op in graph.operands.items() if op.op in {"sum", "count"}}
    summary = {"masked_members": len(hidden), "operands": parts}
    if all("contribution" in r for r in hidden):
        net = sum(number(r["contribution"]) for r in hidden)
        summary.update(value=exact(net), contribution=exact(net))
        if graph.policy.compare == "percentage_points":
            summary["contribution_pp"] = exact(100 * net)
    return shown, summary


def composite_additive(graph, children):
    """Only linear combinations of independently additive leaves conserve a sum of cells."""
    additive = {}
    for nid in graph.topological_order():
        if nid in graph.operands:
            op = graph.operands[nid]
            additive[nid] = op.op in {"sum", "count"} and op.merge_axes == "all"
        else:
            node = graph.formulas[nid]
            if node.metric_ref:
                additive[nid] = children[node.metric_ref.release_id]
            else:
                additive[nid] = node.op in {"add", "subtract"} and all(additive[c] for c in node.inputs)
    return additive[graph.output]


def rollup_composite(composite) -> str:
    """C03 for a full, verified composite partition. Display rows are never an input."""
    additive = {}
    for rid in composite.dag.topological_releases:
        additive[rid] = composite_additive(composite.dag.resolved_releases[rid].definition, additive)
    graph, result = composite.dag.parent_release.definition, composite.parent_result
    require(composite_additive(graph, additive), "non_additive", "复合指标包含不可加状态，不能按分组值求和。")
    require(result.full_partitions, "no_rollup", "缺少独立父量或完整分区。")
    require(result.replay_material.get("partition_complete"), "partition_gap", "复合分区未完整覆盖所有依赖分区。")
    total = sum((number(row["value"]) for row in result.full_partitions), Fraction())
    require(exact(total) == result.parent_total, "partition_gap", "分区无法还原复合指标独立父量。")
    return exact(total)


def _composite_value(graph, operands, refs, *, parent=False):
    from .aggregate import evaluate_v2

    if any(v is None for v in refs.values()):
        return None
    # Domains are enforced on the local inputs. A filtered positive SUM can
    # legitimately be zero when no detail row qualifies for that operand.
    inputs = {key: number(value) for key, value in {**operands, **refs}.items()}
    _, value = evaluate_v2(graph, inputs, parent=parent)
    return exact(value) if value is not None else None


def align_composite(graph, groups, local, children, additive):
    """Evaluate on independent totals and on the intersection of *unmasked* member tuples."""
    edges = {nid: node.metric_ref.release_id for nid, node in graph.formulas.items() if node.metric_ref}
    operands = local.parent_operands if local else {}
    refs = {nid: children[rid].parent_total for nid, rid in edges.items()}
    total = _composite_value(graph, operands, refs, parent=True)
    if not groups:
        return total, refs, [], False

    def index(result):
        cells = {tuple(row["members"]): row for row in result.full_partitions}
        require(len(cells) == len(result.full_partitions) and all(
            len(key) == len(groups) and dict(zip(groups, key, strict=True)) == row["groups"]
            for key, row in cells.items()
        ), "partition_gap", "复合指标的分区成员身份不一致。")
        return cells

    own = index(local) if local else {}
    parts = {rid: index(child) for rid, child in children.items()}
    # Structural zeros are proven within a fact-backed release by align_v2.
    # Across releases, a missing member has no child cell and cannot be synthesized.
    sets = [set(cells) for cells in parts.values()]
    if local:
        sets.append(set(own))
    keys = set.intersection(*sets)
    complete = all(keys == members for members in sets) and all(
        child.replay_material.get("partition_complete", True) for child in children.values()
    )
    require(len(keys) <= graph.policy.max_groups, "too_many_groups", "复合指标超过分组上限。")
    rows = []
    for key in sorted(keys):
        values = own[key]["operands"] if local else {}
        support = own[key]["support"].copy() if local else {}
        child_values = {}
        for rid, cells in parts.items():
            row = cells[key]
            child_values[rid] = row["value"]
            for fid, size in row["support"].items():
                # A shared grandchild appears once, even in a diamond-shaped dependency graph.
                support[fid if ":" in fid else f"{rid}:{fid}"] = size
        require(all(not n or n >= graph.policy.min_group_size for n in support.values()),
                "small_group", "复合指标存在低于展示下限的分组。")
        members = dict(zip(groups, key, strict=True))
        group_refs = {nid: child_values[rid] for nid, rid in edges.items()}
        value = _composite_value(graph, values, group_refs)
        row = {**members, **values, "groups": members, "members": list(key), "support": support,
               "operands": values, "metric_ref_values": group_refs, "value": value}
        if additive and complete and value is not None:
            row["contribution"] = value
        rows.append(row)
    if additive and complete and all(row["value"] is not None for row in rows):
        require(sum((number(row["value"]) for row in rows), Fraction()) == number(total),
                "partition_gap", "分区无法还原可加复合指标的独立父量。")
    return total, refs, rows, complete
