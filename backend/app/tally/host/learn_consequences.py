"""Single-coordinate comparisons over the Host's actual, same-read TSE witnesses.

effects runs while the witnesses still exist, before the read meter seals the
feedback. It retains no individual key or value. The other functions consume
only the registered execution shape and a validated observation, never prose.
"""
from __future__ import annotations

from itertools import combinations

from ..contracts import Period, Refusal, digest, number


def _ensure(ok):
    if not ok:
        raise ValueError("inconsistent comparison evidence")


def _int(n):
    return type(n) is int and n >= 0


def _proof(result):
    proof = result["proof"]
    _ensure("issue" not in result and result["value"] is not None and proof["complete"] is True)
    _ensure(_int(proof["expected"]) and proof["expected"] > 0 and proof["observed"] == proof["expected"])
    _ensure(set(proof["differences"]) == {
        "uncovered_days", "missing", "extra", "duplicates", "duplicate_obligations"})
    _ensure(all(_int(n) and n == 0 for n in proof["differences"].values()))
    if "external" in proof:
        _ensure(proof["external"]["complete"] is True and proof["external"]["keys"] == proof["keys"])
    _ensure(set(result["inputs"]) in ({"left"}, {"left", "right"}))
    _ensure(result["inputs"].keys() == proof["qualified"].keys() == proof["contexts"].keys())
    return proof


def _verify(result, members, period):
    proof = _proof(result)
    _ensure(members and len(members) == proof["expected"] and digest(sorted(members)) == proof["keys"])
    _ensure(digest(list(members.items())) == proof["membership"])
    days = set()
    for key, row in members.items():
        _ensure(period["start"] <= key[0] < period["end"])
        days.add(key[0])
        _ensure(type(row["population"]) is bool and type(row["scope"]) is bool)
        if row["scope"]:
            _ensure(row["population"] and row["values"].keys() <= result["inputs"].keys())
            _ensure(all(row[name] is (name in row["values"]) for name in result["inputs"]))
        else:
            _ensure(not row.get("values") and not any(row.get(k) for k in result["inputs"]))
    _ensure(len(days) == Period.model_validate(period).days)
    _ensure(proof["population"] == sum(row["population"] for row in members.values()))
    _ensure(proof["in_scope"] == sum(row["scope"] for row in members.values()))
    _ensure(proof["participants"] == sum(bool(row.get("values")) for row in members.values()))
    for name, data in result["inputs"].items():
        ids = []
        zeros = 0
        for key, row in members.items():
            if name in row.get("values", {}):
                ids.append(digest(key))
                zeros += row["values"][name] == "0"
        _ensure(data["members"] == digest(sorted(ids)))
        _ensure(data["support"] == len(ids) == proof["qualified"][name])
        _ensure(data["observed_zeros"] == zeros == proof["zeros"][name])
        _ensure(data["precision"] == "exact" and data["skipped"] == 0 and data["value"] is not None)


def _compare(a, b, results, witnesses):
    first, second = results[a], results[b]
    x, y = witnesses[a], witnesses[b]
    if (x.keys() != y.keys() or first["inputs"].keys() != second["inputs"].keys()
            or any(second["types"][k] != first["types"][k] for k in first["types"].keys() & second["types"].keys())):
        return dict(status="incomparable")
    inputs = {k: dict(added=0, removed=0, changed=0,
                      total=number(first["inputs"][k]["value"]) != number(second["inputs"][k]["value"]))
              for k in first["inputs"]}
    counts = dict(members=0, population=0, scope=0, added=0, removed=0, eligibility=0, values=0)
    for key, left in x.items():
        right = y[key]
        if left == right:
            continue
        counts["members"] += 1
        counts["population"] += left["population"] != right["population"]
        counts["scope"] += left["scope"] != right["scope"]
        lval, rval = left.get("values", {}), right.get("values", {})
        counts["added"] += bool(rval) and not lval
        counts["removed"] += bool(lval) and not rval
        counts["eligibility"] += lval.keys() != rval.keys()
        changed = False
        for name, component in inputs.items():
            if name in lval and name in rval:
                if lval[name] != rval[name]:
                    component["changed"] += 1
                    changed = True
            elif name in lval:
                component["removed"] += 1
            elif name in rval:
                component["added"] += 1
        counts["values"] += changed
    value = number(first["value"]) != number(second["value"])
    delta = bool(counts["members"] or value or any(d["total"] for d in inputs.values()))
    return dict(status="different" if delta else "same_observed", changes=counts, inputs=inputs, value=value)


def effects(results, witnesses, period):
    """Attach this result to trials._feedback before Turn.evidence persists it."""
    window = period.wire() if period else None
    valid = []
    for i, result in enumerate(results):
        try:
            _verify(result, witnesses[i], window)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, Refusal):
            valid.append(False)
        else:
            valid.append(True)
    pairs = []
    for i, j in combinations(range(len(results)), 2):
        row = dict(status="missing_evidence")
        if valid[i] and valid[j]:
            try:
                row = _compare(i, j, results, witnesses)
            except (ValueError, TypeError, KeyError, Refusal):
                pass
        pairs.append(dict(a=i, b=j, **row))
    return dict(version=1, period=window, result=digest(results), complete=valid, pairs=pairs)


def _layout(expr):
    # Permutations inside a conjunction or among disjuncts preserve the
    # existing three-valued TSM operations. Keep duplicate occurrences.
    return sorted(sorted(digest(atom) for atom in branch) for branch in expr)


def _coordinates(variants):
    """A coordinate is a typed execution position, never a column or a quote."""
    rows = [{} for _ in variants]
    for slot in ("population", "left", "right"):
        expressions = []
        for row, variant in zip(rows, variants):
            part = variant[slot]
            if slot == "population":
                expressions.append(part)
            else:
                row[slot + ".input"] = [part["op"], part["field"]] if part else None
                expressions.append(part["where"] if part else [])
        # Recognize an isolated permutation, not a semantic decision about prose.
        if len({digest(_layout(e)) for e in expressions}) == 1:
            for row, expr in zip(rows, expressions):
                row[slot + ".order"] = expr
        elif len({digest([t for g in e for t in g]) for e in expressions}) == 1:
            for row, expr in zip(rows, expressions):
                row[slot + ".terms"] = [term for group in expr for term in group]
                boundary = 0
                for group in expr[:-1]:
                    boundary += len(group)
                    row[f"{slot}.split[{boundary}]"] = True
        else:
            for row, expr in zip(rows, expressions):
                for i, group in enumerate(expr):
                    for j, atom in enumerate(group):
                        row[f"{slot}.any[{i}].all[{j}]"] = atom
    positions = sorted(set().union(*(r.keys() for r in rows)))
    return {key: [digest(r.get(key)) for r in rows] for key in positions}


def _contexts(coordinates, size):
    # Include *constant* positions in the condition. Re-hashing every full
    # complement independently would be quadratic in a large DNF.
    result = {}
    for i in range(size):
        suffix, end = {}, ""
        for path in reversed(coordinates):
            if len(set(coordinates[path])) > 1:
                suffix[path] = end
            end = digest([path, coordinates[path][i], end])
        start = ""
        for path, values in coordinates.items():
            if path in suffix:
                result.setdefault(path, []).append(digest([start, suffix[path]]))
            start = digest([start, path, values[i]])
    return result


def _pair(feedback, i, j):
    """Reconcile the witness summary with the original TSE comparison and its pins."""
    detail = feedback["effects"]
    row, = [r for r in detail["pairs"] if (r["a"], r["b"]) == (i, j)]
    old, = [r for r in feedback["comparisons"] if (r["a"], r["b"]) == (i, j)]
    if row["status"] == "incomparable" or old["status"] == "incomparable":
        return dict(status="incomparable", a=i, b=j)
    _ensure(row["status"] in ("same_observed", "different") and old["status"] == row["status"])
    a, b = (feedback["results"][idx] for idx in (i, j))
    pa, pb = _proof(a), _proof(b)
    _ensure(pa["keys"] == pb["keys"] and pa["expected"] == pb["expected"])
    _ensure(detail["complete"][i] is True and detail["complete"][j] is True)
    counts = row["changes"]
    _ensure(all(_int(n) and n <= pa["expected"] for n in counts.values()))
    _ensure(old["different"] == counts["members"] and old["eligibility_changed"] == counts["eligibility"]
            and old["added"] == counts["added"] and old["removed"] == counts["removed"]
            and old["population_changed"] == counts["population"] and old["values_changed"] == counts["values"])
    _ensure((pa["membership"] != pb["membership"]) == bool(counts["members"]))
    _ensure(row["value"] is (number(a["value"]) != number(b["value"])))
    _ensure(old["value"] == ("different" if row["value"] else "same"))
    _ensure((row["status"] == "different") is bool(counts["members"] or row["value"]
                                                or any(c["total"] for c in row["inputs"].values())))
    _ensure(set(a["inputs"]) == set(b["inputs"]) == set(row["inputs"]))
    for name, delta in row["inputs"].items():
        left, right = a["inputs"][name], b["inputs"][name]
        _ensure(all(_int(delta[k]) for k in ("added", "removed", "changed")))
        _ensure((left["members"] != right["members"]) == bool(delta["added"] or delta["removed"]))
        _ensure(right["support"] - left["support"] == delta["added"] - delta["removed"])
        _ensure(delta["total"] is (number(left["value"]) != number(right["value"])))
    return {**row, "complete": True, "keys": pa["keys"],
            "coverage": [dict(expected=p["expected"], observed=p["observed"], in_scope=p["in_scope"],
                              participants=p["participants"], qualified=p["qualified"],
                              membership=p["membership"]) for p in (pa, pb)]}


def _contrasts(feedback, size):
    pairs = {}
    if not feedback:
        return pairs
    try:
        detail = feedback["effects"]
        _ensure(detail["version"] == 1 and detail["period"] == feedback["period"]
                and len(feedback["results"]) == size and detail["result"] == digest(feedback["results"]))
    except (KeyError, ValueError, TypeError):
        return pairs
    for i, j in combinations(range(size), 2):
        try:
            pairs[i, j] = _pair(feedback, i, j)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, Refusal):
            pairs[i, j] = dict(a=i, b=j, status="missing_evidence")
    return pairs


def compare(variants, *, scope, fingerprint, feedback):
    """All observed contexts must be crossed before a question may be deferred.

    A single genuine contrast can demonstrate a change in its own context.
    Missing cross-cells still remain explicit. Never synthesize a candidate.
    """
    coordinates = _coordinates(variants)
    contexts = _contexts(coordinates, len(variants))
    pairs = _contrasts(feedback, len(variants))
    decisions = []
    for path, conditions in contexts.items():
        values = coordinates[path]
        levels = sorted(set(values))
        cells = {}
        for i, value in enumerate(values):
            cells.setdefault(conditions[i], {})[value] = i
        rows, missing = [], []
        for context, cell in cells.items():
            if len(cell) < len(levels):
                missing.append(dict(condition=context, absent=sorted(set(levels) - cell.keys())))
            for low, high in combinations(sorted(cell), 2):
                i, j = sorted([cell[low], cell[high]])
                comparison = pairs.get((i, j), dict(a=i, b=j, status="missing_evidence"))
                rows.append(dict(comparison, condition=context))
        different = any(row["status"] == "different" for row in rows)
        complete = all(r["status"] in ("same_observed", "different") for r in rows)
        if different:
            status, reason = "necessary", "verified_delta"
        elif not rows or missing:
            status, reason = "unknown", "missing_contrast"
        elif not complete:
            status, reason = "unknown", "incomparable_or_incomplete"
        elif path.endswith(".order"):
            status, reason = "eliminated", "tsm_permutation"
        else:
            status, reason = "deferrable", "same_observed_only"
        decision_id = digest([scope, path, levels])
        item = dict(id=decision_id, position=path, status=status, reason=reason,
                    comparisons=rows, missing=missing, fingerprint=fingerprint, window=None,
                    alternatives=[dict(index=i, value=v) for i, v in enumerate(values)],
                    invalidates=["task", "material", "premises", "period", "zone", "scope", "grant",
                                 "snapshots", "method", "alternatives", "receipts", "registration"])
        if status == "deferrable":
            item["window"] = dict(period=feedback["period"], basis="observed_only",
                                  fingerprint=fingerprint, conditions=sorted(cells),
                                  requires="same_bindings_and_complete_equal_witnesses")
        decisions.append(item)
    return decisions
