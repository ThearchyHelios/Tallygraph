"""Study one. The caller supplies an independently authorized, time-sliced view.

There is no state or fallback channel. Control compilation, occurrence binding
and citation resolution run in that order. Only the last stage sees quotes.
"""

__all__ = ("plan", "check")

_BINDING = ("target", "purpose", "scope", "period", "grain", "atom")
_USE = ("id", *_BINDING)
_RECORD = ("id", "control", "need", "role", "origin", "source")
_QUOTE = ("use", "source", "start", "end")


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _fields(row, names):
    return type(row) is dict and row.keys() == set(names)


def _ids(row, names):
    return all(type(row[key]) is str and row[key] for key in names)


def _span(row):
    a, b = row["start"], row["end"]
    return type(a) is int and type(b) is int and 0 <= a < b


def _index(items, fields, identity, taken):
    _require(type(items) is list, "expected an array")
    result = {}
    for item in items:
        _require(_fields(item, fields) and _ids(item, identity), "invalid record")
        key = item["id"]
        _require(key not in taken, "duplicate record identity")
        taken.add(key)
        result[key] = item
    return result


def _tree(node, roles, stack):
    """Validate and copy EVERY occurrence. Shared leaves need not be distinct."""
    if _fields(node, ("need", "role")):
        _require(_ids(node, ("need", "role")), "invalid leaf identity")
        role = roles.setdefault(node["need"], node["role"])
        _require(role == node["role"], "inconsistent role within a control")
        return dict(need=node["need"], role=role)
    _require(_fields(node, ("op", "children", "independent")), "invalid group")
    op, children, apart = node["op"], node["children"], node["independent"]
    _require(type(op) is str and op in ("ALL", "ANY"), "invalid operator")
    _require(type(apart) is bool and not (apart and op == "ANY"), "invalid independence")
    _require(type(children) is list and children, "empty or malformed group")
    _require(id(node) not in stack, "cyclic expression")
    stack.add(id(node))
    items = [_tree(child, roles, stack) for child in children]
    stack.remove(id(node))
    return dict(op=op, children=items, independent=apart)


def _compile(snapshot):
    _require(_fields(snapshot, ("version", "coverage", "controls", "evidence")),
             "invalid snapshot fields")
    _require(_ids(snapshot, ("version", "coverage")), "invalid snapshot identity")
    _require(snapshot["coverage"] in ("closed", "unknown"), "invalid coverage")
    controls = _index(snapshot["controls"], (*_USE, "expr"), _USE, set())
    roles = {}
    for key, control in controls.items():
        roles[key] = {}
        tree = _tree(control["expr"], roles[key], set())
        controls[key] = dict(control, expr=tree)
    return controls, roles


def _binding(row):
    return tuple(row[name] for name in _BINDING)


def _bind(snapshot, controls, uses):
    positions = _index(uses, _USE, _USE, set(controls))
    by_key = {}
    for key in sorted(positions):
        by_key.setdefault(_binding(positions[key]), []).append(key)

    instances, missing, extra = [], [], set(positions)
    for key in sorted(controls):
        item = controls[key]
        matches = by_key.get(_binding(item), ())
        if not matches:
            missing.append(key)
        extra.difference_update(matches)
        for use in matches or (None,):
            instances.append(dict(control=key, use=use, expr=item["expr"]))
    return dict(version=snapshot["version"], coverage=snapshot["coverage"],
                instances=instances, unbound=missing, extra=sorted(extra))


def plan(snapshot, uses):
    """Return the complete ordered control forest at all execution positions.

    Only the snapshot envelope and the declarations matter at this stage.
    The evidence array is deliberately neither inspected nor filtered here.
    Malformed declarations or uses raise ValueError.
    """
    controls, _ = _compile(snapshot)
    return _bind(snapshot, controls, uses)


def _records(items, roles, uses, gaps):
    taken = set(roles).union(row["id"] for row in uses)
    rows = _index(items, (*_RECORD, "start", "end", "active"), _RECORD, taken)
    records = {}
    for key in sorted(rows):
        row = rows[key]
        _require(_span(row) and type(row["active"]) is bool, "invalid evidence span or activity")
        c, n = row["control"], row["need"]
        if c not in roles or n not in roles[c]:
            # A superseded declaration may have history outside the live plan.
            if row["active"]:
                gaps.append(dict(reason="unknown_control" if c not in roles else "unknown_need",
                                 control=c, need=n, evidence=key))
            continue
        records.setdefault(c, {}).setdefault(n, []).append(row)
    return records


def _citations(quotes, gaps):
    """Never project an authority field out of an otherwise invalid citation."""
    if type(quotes) is not list:
        gaps.append(dict(reason="invalid_quotes"))
        return ()
    bad = {}
    keys = set()
    for item in quotes:
        if not _fields(item, _QUOTE) or not _ids(item, ("use", "source")):
            error = "invalid_quote"
        elif not _span(item):
            error = "invalid_interval"
        else:
            keys.add(tuple(item[field] for field in _QUOTE))
            continue
        bad[error] = bad.get(error, 0) + 1
    for reason in sorted(bad):
        gaps.append(dict(reason=reason, count=bad[reason]))
    return sorted(keys)


def _collect(instances, roles, records, quotes, gaps):
    """One occurrence may locate several independently authorized statements."""
    index = {}
    for item in instances:
        c, u = item["control"], item["use"]
        if u is None:
            continue
        for need, rows in records.get(c, {}).items():
            for row in rows:
                if row["role"] == roles[c][need]:
                    index.setdefault((u, row["source"]), []).append(row)

    hits, audit = {}, []
    for u, source, start, end in _citations(quotes, gaps):
        active, historical = [], []
        for row in index.get((u, source), ()):
            if row["start"] <= start and end <= row["end"]:
                key = row["id"]
                if row["active"]:
                    active.append(key)
                    hits.setdefault((u, key), []).append([start, end])
                else:
                    historical.append(key)
        audit.append(dict(use=u, source=source, start=start, end=end,
                          evidence=sorted(active), inactive=sorted(historical)))
        if not active and not historical:
            gaps.append(dict(reason="unresolved_quote", use=u, source=source, start=start, end=end))
    return hits, audit


def _classify(use, roles, records, hits):
    """Keep all positive receipts, even for unused paths or a failed root."""
    options, missing, supports = {}, {}, []
    for need, role in roles.items():
        options[need] = []
        issues = {}
        for row in records.get(need, ()):
            key = row["id"]
            if row["role"] != role:
                reason = "role_mismatch"
            elif not row["active"]:
                reason = "inactive"
            elif (use, key) not in hits:
                reason = "uncited"
            else:
                options[need].append((row["origin"], key))
                supports.append(dict(row, quotes=hits[use, key]))
                continue
            issues.setdefault(reason, []).append(key)
        if not options[need]:
            reason = next(iter(issues)) if len(issues) == 1 else "missing_evidence"
            missing[need] = dict(need=need, role=role, reason=reason, rejected=issues)
    return options, missing, supports

def _origins(node, options):
    if "need" in node:
        return {origin for origin, _ in options[node["need"]]}
    result = set()
    for child in node["children"]:
        result.update(_origins(child, options))
    return result


def _joint(children, independent, visible):
    """Keep one route for each distinguishable set of source ancestors.

    Only families shared with a sibling can cause a collision. Once the last
    sibling using a family has been considered, that family can be forgotten
    unless an enclosing ALL still needs it. The witness itself remains intact.
    """
    future = {}
    if independent:
        for index, choices in enumerate(children):
            for footprint in choices:
                for origin in footprint:
                    future[origin] = index
    routes = {frozenset(): ()}
    for i, choices in enumerate(children):
        combined = {}
        for prior, steps in routes.items():
            for current, suffix in choices.items():
                if independent and not prior.isdisjoint(current):
                    continue
                remaining = frozenset(o for o in prior | current
                                      if o in visible or future.get(o, -1) > i)
                combined.setdefault(remaining, steps + suffix)
        routes = combined
        if not routes:
            break
    return routes


def _solve(node, path, visible, options, missing, branch_gaps):
    """Return feasible witnesses indexed by footprint and actual blocking causes."""
    if "need" in node:
        need = node["need"]
        if not options[need]:
            return {}, [dict(missing[need], path=list(path))]
        choices = {}
        for origin, key in options[need]:
            footprint = frozenset((origin,)) if origin in visible else frozenset()
            choices.setdefault(footprint, ((path, key),))
        return choices, []

    children = node["children"]
    relevant = set(visible)
    if node["independent"]:
        seen = set()
        for child in children:
            group = _origins(child, options)
            relevant.update(seen & group)
            seen.update(group)

    branches, failures = [], []
    for i, child in enumerate(children):
        solutions, causes = _solve(child, path + (i,), relevant, options, missing, branch_gaps)
        branches.append(solutions)
        failures.extend(causes)

    if node["op"] == "ANY":
        choices = {}
        for branch in branches:
            for key, steps in branch.items():
                choices.setdefault(key, steps)
        if choices:
            branch_gaps.extend(failures)
            return choices, []
        return {}, [dict(path=list(path), reason="no_alternative", causes=failures)]

    # Even when one child lacks evidence, a collision among the other
    # children is a separate blocker. Never label absence itself a collision.
    viable = [choices for choices in branches if choices]
    if failures and (not node["independent"] or len(viable) < 2):
        return {}, failures
    routes = _joint(viable, node["independent"], visible)
    if not routes:
        failures.append(dict(path=list(path), reason="independence"))
    return ({}, failures) if failures else (routes, [])


def _prove(instance, roles, records, hits, gaps):
    c, u = instance["control"], instance["use"]
    result = dict(control=c, use=u, state="unknown", evidence=[], witness=[],
                  supports=[], branch_gaps=[])
    if u is None:
        gaps.append(dict(control=c, use=None, reason="unbound_control"))
        return result

    options, missing, result["supports"] = _classify(u, roles, records, hits)
    routes, failed = _solve(instance["expr"], (), set(), options, missing, result["branch_gaps"])
    if not routes:
        gaps.extend(dict(cause, control=c, use=u) for cause in failed)
        return result

    steps = next(iter(routes.values()))
    result["state"] = "proven"
    result["witness"] = [dict(path=list(path), evidence=key) for path, key in steps]
    result["evidence"] = sorted({key for _, key in steps})
    return result


def check(snapshot, uses, quotes):
    """Recompute proof and readiness, without consulting or modifying prior results.

    Invalid trusted structures raise ValueError. Invalid quotes block readiness
    while preserving both the complete plan and unrelated, valid proof paths.
    Only top-level gaps block. Each witness path is zero-based in its own expr.
    """
    controls, roles = _compile(snapshot)
    projection = _bind(snapshot, controls, uses)
    gaps = []
    if projection["coverage"] != "closed":
        gaps.append(dict(reason="coverage_unknown"))
    if not controls:
        gaps.append(dict(reason="no_controls"))
    if not uses:
        gaps.append(dict(reason="no_uses"))
    gaps.extend(dict(reason="unauthorized_use", use=u) for u in projection["extra"])

    records = _records(snapshot["evidence"], roles, uses, gaps)
    instances = projection["instances"]
    hits, audit = _collect(instances, roles, records, quotes, gaps)
    proofs = [_prove(row, roles[row["control"]], records.get(row["control"], {}), hits, gaps)
              for row in instances]
    return dict(plan=projection, ready=not gaps, proofs=proofs, gaps=gaps, citations=audit)
