"""Check an edit against executable occurrences, including their DNF contexts."""
from __future__ import annotations

from . import learn_review
from .learn_review import INPUTS, atom_key, candidates, covers, differing, effects, projection, terms
from .learn_sources import root


def family(op):
    return {"gt": "lower", "ge": "lower", "lt": "upper", "le": "upper", "eq": "member",
            "ne": "member", "in": "member", "not_in": "member", "is_null": "null",
            "present": "null"}.get(op, op)


def atoms(rule, path):
    return {atom_key(t): t for p, t in candidates(rule) if p == path}


def contrast(proposal, paths, index):
    """Only the differing predicates belong to this decision.

    A second bound on the same measure can have its own authority. The
    surrounding branch relation is checked separately against the prior draft.
    """
    out = {}
    for path in paths:
        if "." not in path or root(path) not in INPUTS or path.endswith(".$logic"):
            continue
        groups = [set(atoms(v, path)) for v in proposal["variants"]]
        delta = set.union(*groups) - set.intersection(*groups)
        if delta:
            out[path] = {"atoms": sorted(delta), "required": sorted(delta & groups[index])}
    return out


def _same_application(original, rule, path, required):
    """Compare each voted occurrence in its original branches.

    In a mandatory conjunction an independent bound can change. In a
    conditional branch retain its association with every unchanged guard.
    Empty projections matter: they can bypass a once-mandatory predicate.
    """
    def branches(variant):
        expr = dict(terms(variant))[root(path)]
        return [frozenset(map(atom_key, branch)) for branch in expr or [[]]]

    before, after = branches(original), branches(rule)
    common = frozenset.union(*before) & frozenset.union(*after)
    for key in required:
        if all(key in branch for branch in before):
            if not all(key in branch for branch in after):
                return False
        elif ({branch & common if key in branch else None for branch in before}
              != {branch & common if key in branch else None for branch in after}):
            return False
    return True


def satisfies(row, plan, rule, original=None):
    for path, expected in row.get("selected", {}).items():
        change = row.get("contrast", {}).get(path)
        if plan.get(path) != expected and (
                not change or set(atoms(rule, path)).intersection(change["atoms"]) != set(change["required"])):
            return False
        if original and change and not _same_application(original, rule, path, change["required"]):
            return False
    return True


def exact_atom(test, need):
    if test["field"] != need.field or not covers(test, need):
        return False
    if test["op"] in ("is_null", "present"):
        return not test["values"]
    if need.alternatives:
        return {str(x) for x in test["values"]} == {need.value, *need.alternatives}
    return len(test["values"]) == 1


def required_endpoint(need, proposal, rule):
    """A varying endpoint can be explained without repeating the fixed one.

    Factor only the same mandatory opposite bound out of every branch of
    every option. An extra condition in just one variant is not common.
    """
    side = root(need.slot)
    if (need.kind != "test" or not need.field or side not in INPUTS
            or family(need.op) not in ("lower", "upper") or need.alternatives):
        return False
    fixed = None
    matched = False
    for variant in proposal["variants"]:
        expr = dict(terms(variant))[side]
        if not expr:
            return False
        for branch in expr:
            own = [t for t in branch if t["field"] == need.field]
            if len(own) != 2 or {family(t["op"]) for t in own} != {"lower", "upper"}:
                return False
            varying, common = sorted(own, key=lambda t: family(t["op"]) != family(need.op))
            if fixed is not None and atom_key(common) != fixed:
                return False
            fixed = atom_key(common)
            if variant is rule:
                if not exact_atom(varying, need):
                    return False
                matched = True
    return matched


def edit_for(prior, path, need, *, bound=()):
    """Resolve a correction to one existing predicate or to a new predicate."""
    old = {}
    for rule in prior["variants"] if prior else ():
        old.update(atoms(rule, path))
    targets = {key: test for key, test in old.items()
               if (not bound or key in bound) and family(test["op"]) == family(need.op)}
    if any(exact_atom(test, need) for test in targets.values()):
        return {"path": path, "unchanged": True}
    if len(targets) > 1:
        return None
    return {"path": path, "replace": list(targets), "prior": list(targets.values())}


def equivalent(left, right):
    if projection(left, set()) == projection(right, set()):
        return True
    return learn_review.equivalent(left, right)


def substitute(expr, change, replacement):
    """Apply only the designated replacement and keep its original branch."""
    keys = change["replace"]
    if not keys:
        return [branch + replacement for branch in (expr or [[]])]
    result = []
    for branch in expr:
        updated = [t for t in branch if atom_key(t) not in keys]
        if len(updated) != len(branch):
            updated.extend(replacement)
        if updated:
            result.append(updated)
        elif len(expr) > 1:
            return None  # Removing a whole branch can invert the role's effect.
    return result


def local_match(side, old, new, changes, restore):
    """An edit grants no permission to move predicates between disjuncts."""
    expected = old
    for edit, need in changes:
        if root(edit["path"]) != side:
            continue
        replacements = {atom_key(t): t for branch in new for t in branch if exact_atom(t, need)}
        if edit.get("optional") and replacements:
            # Retaining a withdrawn term for comparison needs no substitution.
            # The final equivalence check still forbids moving or changing it.
            continue
        if len(replacements) != (0 if edit.get("remove") else 1):
            return False
        expected = substitute(expected, edit, list(replacements.values()))
        if expected is None:
            return False
    if equivalent(expected, new):
        return True
    for path, change in restore.items():
        if root(path) != side:
            continue
        # A withdrawal can re-present the original alternatives. It never
        # licenses a novel option or a different predicate on the same field.
        delta = set(change["atoms"])
        present = {atom_key(t) for branch in expected for t in branch} & delta
        replacements = {atom_key(t): t for branch in new for t in branch if atom_key(t) in delta}
        if present == set(replacements):
            continue
        if sorted(replacements) not in change["allowed"]:
            return False
        expected = substitute(expected, {"replace": present}, list(replacements.values()))
        if expected is None:
            return False
    return equivalent(expected, new)


def protected(prior, proposal, allowed, changes, restore):
    errors = []
    old_plans = effects(prior)
    if prior["fact"]["table"] != proposal["fact"]["table"]:
        errors.append("identity")
    control = prior.get("roster")
    if control:
        current = proposal.get("roster")
        if (not current or control["table"] != current["table"]
                or "time" not in allowed and control["day"] != current["day"]
                or "identity" not in allowed and control["keys"] != current["keys"]):
            errors.append("roster")
    for rule, plan in zip(proposal["variants"], effects(proposal)):
        alternatives = []
        for old_rule, before in zip(prior["variants"], old_plans):
            diff = [path for path in differing([before, plan])
                    if not (root(path) in INPUTS and "." in path)
                    and path not in allowed and not (root(path) in ("types", "axes") and root(path) in allowed)]
            for (side, old), (_, new) in zip(terms(old_rule), terms(rule)):
                if not local_match(side, old, new, changes, restore):
                    diff.append(side)
            alternatives.append(diff)
        errors.extend(min(alternatives, key=len))
    return errors
