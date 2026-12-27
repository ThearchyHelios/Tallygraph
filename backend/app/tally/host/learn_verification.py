"""Local proof obligations beyond the day and identity already checked by TSE.

No raw values or new data requests leave the existing trial. A published
program is not rewritten. These checks apply to the learning revision only.
"""
from __future__ import annotations

from ..contracts import Refusal, digest, exact
from ..tse import calendar, qualified
from ..tsm import predicates
from .learn_authority_coverage import _witness_matches
from .learn_evidence import BOTH, _MAP, axis_links, named, source_roles
from .learn_sources import Sources, prose


def _common_axes(book, prop, sides):
    """Require a shared role, not a column that merely exists on both sides."""
    axes = set(prop.get("axes", ()))
    if not axes:
        return
    both = set(sides.values())
    # A catalog is a permission boundary. Its cardinality cannot change a
    # relation already identified by two independently located assertions.
    role_refs = []
    resolved = set(book.tables) == both
    if not resolved:
        facts, controls, role_refs, _ = source_roles(book, lambda section: True)
        resolved = facts == {sides["base"]} and controls == {sides["expected"]}
    links = axis_links(book, prop)
    mapped = {(section.start, section.end, field): target for field, target, section in links or ()}
    aliases = {field: target for field, target, _ in links or ()}
    for part in book.parts:
        if not axes.intersection(part.fields):
            continue
        # A relation subject can govern more than one clause. Its authority
        # ends at a new subject, a modality boundary or the sentence end.
        owners, premise = set(), None
        for section in book.statements(part):
            force = book.authority(section.start, section.end)
            if not force["active"] or section.choice:
                owners, premise = set(), None
                continue
            text = prose(section.body)
            explicit = named(text, book.tables)
            pair = BOTH.search(text)
            if explicit or pair:
                owners = explicit or (both if resolved else None)
                premise = book.reference(section)
            fields = axes.intersection(section.fields)
            # The axis is already typed by the proposal. A positively scoped
            # joint occurrence creates a duty to compare, never an inference
            # that the two columns agree. Do not parse the role a second time.
            for field in sorted(fields):
                target = mapped.get((section.start, section.end, field))
                if not target and owners == both and field not in book.tables[sides["expected"]]["columns"]:
                    target = aliases.get(field)
                if target and target != field:
                    yield dict(kind="same", field=field, peer=target, sides=list(sides),
                               ref=book.reference(section), subject=premise, roles=role_refs)
                    continue
                if links is None and _MAP.search(text) and not explicit - both:
                    yield dict(kind="unresolved", field=field, sides=[], ref=book.reference(section),
                               subject=premise, roles=role_refs)
                    continue
                if not target and owners not in (None, both):
                    continue
                yield dict(kind="same" if owners or target else "unresolved", field=field,
                           sides=list(sides) if owners or target else [], ref=book.reference(section),
                           subject=premise, roles=role_refs)


def _column(rule, side):
    return rule.get("peer", rule["field"]) if side == "expected" else rule["field"]


def obligations(state):
    prop = state.get("proposal") or {}
    if not prop.get("roster") or not state.get("materials"):
        return []
    book = Sources(state)
    sides = {side: prop[role]["table"] for side, role in (("base", "fact"), ("expected", "roster"))}
    checks = list(_common_axes(book, prop, sides))
    for constraint in book.domain_checks():
        # An unnamed column cannot be attributed by the choice of projection.
        owners = set(constraint["tables"])
        if owners and owners.isdisjoint(sides.values()):
            # An explicit assertion about a different relation has no
            # bearing on an identically named column of this pair.
            continue
        if not owners:
            candidates = [name for name, meta in book.tables.items()
                          if constraint["field"] in meta["columns"]]
            if candidates and set(candidates).isdisjoint(sides.values()):
                continue
            if len(candidates) == 1:
                owners.add(candidates[0])
        selected = [side for side, tag in sides.items() if tag in owners]
        if constraint["kind"] == "unresolved" or len(selected) != len(owners):
            selected = []
        checks.append(dict(constraint, sides=selected))
    for rule in checks:
        if not rule["sides"] or any(_column(rule, k) not in book.tables[sides[k]]["columns"] for k in rule["sides"]):
            rule.update(kind="unresolved", sides=[])
    return checks


def extend(links, checks):
    """Only authorized catalog columns for the previously selected relations."""
    for side, link in links.items():
        extra = {_column(c, side) for c in checks if side in c["sides"]}
        missing = extra - set(link.fields.values()) - {link.date_column, *link.key}
        if missing:
            fields = sorted(set(link.fields.values()) | missing)
            links[side] = link.model_copy(update={"fields": {f"v{i}": name for i, name in enumerate(fields)}})


def _constant(domain, raw):
    value = domain.read(raw, literal=True)
    if domain.kind == "number":
        return exact(value)
    if domain.kind == "boolean":
        return "true" if value else "false"
    return str(value)


def _validate(rule, values, domains):
    if rule["kind"] == "unresolved":
        return "unresolved"
    if rule["kind"] in {"required", "same"}:
        if any(v is None or not v.strip() for column in values for v in column):
            return "missing"
        if rule["kind"] == "same" and values[0] != values[1]:
            return "assignment"
        return None
    if rule["kind"] not in {"allowed", "contains"} or not rule.get("values"):
        return "unresolved"
    for spec, column in zip(domains, values, strict=True):
        # Apply the column's declared interpretation to both operands. In
        # particular '02' is distinct from '2' in an opaque code domain.
        expected = {_constant(spec, v) for v in rule["values"]}
        present = {v for v in column if v is not None and v.strip()}
        if rule["kind"] == "allowed" and present - expected:
            return "outside_domain"
        if rule["kind"] == "contains" and expected - present:
            return "unobserved"


def _receipt(state, proof, record):
    """Keep only digests of the observed columns, scoped to this pair and key domain."""
    prop = state["proposal"]
    pair = [prop[role] for role in ("fact", "roster")]
    pins = [state["tables"][link["table"]] for link in pair]
    return digest([state.get("zone"), pair, pins, prop.get("types"), proof.get("membership"),
                   proof.get("expected"), proof.get("observed"), record["basis"], record["period"],
                   record["keys"], record["refs"], record["checked"]])


def verify(state, checks, definition, raw, period, result, witness):
    if not checks or result.get("issue"):
        return result, witness
    pg = definition.program
    if not _witness_matches(result.get("proof", {}), witness, len(pg.fact.keys)):
        raise Refusal("trial_changed", "归属核验与实收成员凭据不一致。")
    clock = calendar.resolve(period, definition.binding.calendar)
    indices = {}
    for side, relation, domains in (("base", pg.fact, pg.domains), ("expected", pg.roster, pg.control)):
        indices[side], duplicates = qualified.index_rows(raw[side], relation, clock,
                                                          definition.binding.calendar, domains)
        if duplicates or indices[side].keys() != witness.keys():
            raise Refusal("trial_changed", "归属核验与完整身份凭据不一致。")
    keys = sorted(witness)
    refs, errors, checked = [], [], []
    for rule in checks:
        refs.append(rule["ref"])
        values, types = [], []
        try:
            for side in rule["sides"]:
                column = _column(rule, side)
                relation = pg.fact if side == "base" else pg.roster
                physical = state["tables"][relation.table]["columns"][column]
                domain = (pg.domains if side == "base" else pg.control).get(column)
                if not domain:
                    domain = predicates.domain(physical)
                types.append(domain)
                if any(column not in indices[side][k]["row"] for k in keys):
                    raise Refusal("missing", "试算缺少所声明的归属或核查列。")
                values.append([domain.key(indices[side][k]["row"][column]) for k in keys])
            error = _validate(rule, values, types)
        except Refusal as exc:
            error = exc.code
        if error:
            errors.append(dict(reason=error, ref=rule["ref"]))
        else:
            checked.append(digest([rule, values]))
    record = dict(basis=digest(checks), period=period.wire(), keys=result["proof"]["keys"],
                  refs=refs, checked=checked, complete=not errors)
    proof = dict(result["proof"], checks=record)
    if errors:
        record["errors"] = errors
        proof["complete"] = False
        return {"issue": Refusal("population_gap", "同版对象的归属或列约束未获逐项证实。", proof=proof).wire()}, None
    record["receipt"] = _receipt(state, proof, record)
    return {**result, "proof": proof}, witness


def supports(state, proof, period):
    checks = obligations(state)
    record = proof.get("checks")
    if not checks:
        return record is None
    return bool(isinstance(record, dict) and record.get("complete") is True and not record.get("errors")
                and proof.get("complete") is True and proof.get("membership")
                and record.get("period") == period and record.get("basis") == digest(checks)
                and record.get("keys") == proof.get("keys") and proof.get("keys")
                and record.get("refs") == [item["ref"] for item in checks]
                and isinstance(record.get("checked"), list) and len(record["checked"]) == len(checks)
                and record.get("receipt") == _receipt(state, proof, record))
