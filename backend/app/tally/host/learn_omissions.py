"""Local omission signals over one authorized, unfiltered trial. No grant or model input."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from fractions import Fraction

from pydantic import Field, model_validator

from ..contracts import Contract, Member, Period, Refusal, digest, exact, number, require
from ..tse import calendar, qualified

_MAX_BUCKETS = 4096


class Reference(Contract):
    # A reported number is an alarm threshold, never proof or a trial input.
    source: Member
    version: Member
    position: Member
    period: Period
    unit: str = Field(max_length=40)
    value: str = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def address(self):
        if not all(s.strip() for s in (self.source, self.version, self.position)):
            raise ValueError("请填写对账来源、版本和位置。")
        try:
            number(self.value)
        except Refusal as exc:
            raise ValueError("请输入未缩放、未舍入的精确报表值。") from exc
        return self


def discrepancy(reference, trial, unit):
    """Compare raw values only, without rounding, display scaling or control substitution."""
    if not reference:
        return None
    ref = Reference.model_validate(reference)
    feedback = trial["feedback"]
    pin = digest([ref.wire(), trial["binding"]])
    if ref.period.wire() != feedback["period"] or ref.unit != unit:
        return dict(status="incomparable", basis=pin, investigations=[])
    reported = number(ref.value)
    issues, missing = [], []
    results = feedback["results"]
    for index, result in enumerate(results):
        if "issue" in result or result.get("value") is None:
            missing.append(index)
            continue
        difference = number(result["value"]) - reported
        if difference:
            issues.append(dict(id=digest([pin, index]), kind="reported_difference",
                               candidate=index, difference=exact(difference), status="open"))
    status = "different" if issues else ("unknown" if missing or not results else "matched")
    return dict(status=status, basis=pin, investigations=issues, unmeasured=missing)


def fields(state, supplied=None):
    """Business tags are explicit catalog metadata or an operator's selected columns."""
    proposal = state["proposal"]
    asset = state["tables"][proposal["fact"]["table"]]
    optional = state.get("additional_status", []) if supplied is None else supplied
    declared = set(asset.get("status_fields", [])) | set(optional)
    require(len(optional) == len(set(optional)) and declared <= asset["columns"].keys(),
            "status_scope", "状态列必须来自本次可见事实表，不能重复。")
    return sorted(declared)


def categories(program):
    rule = program.rule
    needed = set(program.roles.values())
    for expr in [rule.population, *(i.where for i in rule.inputs().values())]:
        needed.update(atom.field for terms in expr for atom in terms)
    needed.update(name for name, domain in program.domains.items() if domain.kind in ("code", "boolean"))
    return needed


def _literal(value):
    if type(value) in (str, int, bool) or value is None:
        # Preserve numeric identifiers exceeding browser precision.
        label = str(value) if type(value) is int else value
    elif isinstance(value, (Fraction, Decimal)):
        label = exact(number(value))
    elif isinstance(value, date):
        label = value.isoformat()
    else:
        raise ValueError("unrepresented value")
    if len(str(label)) > 512:
        raise ValueError("value too long")
    return [type(value).__name__, label]


def census(d, base, period, members, declared):
    """Retain counts by exact typed value, side and observed treatment, never row IDs.

    A value may contribute on one side and be excluded on another or within the
    same side. A group-only field has no effect on inclusion. No extrapolation.
    """
    pg = d.program
    required = categories(pg) | set(declared)
    cols = sorted(required)
    slots = pg.rule.inputs()
    grain = dict(period=period.wire(), fields=cols, rows=len(members))
    if not cols:
        return dict(**grain, complete=True, groups=[])
    actual, duplicates = qualified.index_rows(base, pg.fact, calendar.resolve(period, d.binding.calendar),
                                             d.binding.calendar, pg.domains)
    if duplicates or actual.keys() != members.keys() or not actual:
        return dict(**grain, complete=False, reason="identity_gap")
    counts = {}
    try:
        common = {a.field for branch in pg.rule.population for a in branch}
        tests = {s: common | {a.field for b in term.where for a in b} for s, term in slots.items()}
        for key, item in actual.items():
            for col in cols:
                value = _literal(item["row"][col])
                for side, names in tests.items():
                    label = ("irrelevant" if col not in names else
                             "included" if members[key].get(side) is True else "excluded")
                    identity = (col, *value, side, label)
                    if identity not in counts and len(counts) >= _MAX_BUCKETS:
                        return dict(**grain, complete=False, reason="domain_limit")
                    counts[identity] = counts.get(identity, 0) + 1
    except (ValueError, KeyError, TypeError, Refusal):
        return dict(**grain, complete=False, reason="unresolved_column")
    groups = [dict(field=col, kind=kind, value=label, side=side, disposition=status, count=count)
              for (col, kind, label, side, status), count in counts.items()]
    return dict(**grain, complete=True, groups=sorted(groups, key=digest))
