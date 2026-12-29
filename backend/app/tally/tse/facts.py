"""Effective fact resolution before business scope. Preserve source coordinates separately."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from fractions import Fraction
from typing import Any, Iterable

from ..contracts import Constraint, Json, Refusal, digest, number, require
from ..tsm.binding import Calendar, FactBinding, Predicate, Role
from ..tsm.model import Fact, ModelRevision
from ..tsm import predicates as pred
from .calendar import instant, locate, shift


def accepts(value: Any, predicate: Predicate) -> bool:
    return pred.source_condition(predicate).truth({predicate.column: value}) is True


def match(filters: list[Constraint], members: dict[str, str]) -> bool:
    return pred.member_filter(filters).truth(members) is True


def role_value(role: Role, row: Json, day: date, at: datetime, cal: Calendar, *,
               allow_unknown: bool) -> tuple[str, str]:
    if role.fixed:
        return role.fixed, role.fixed
    if role.derive_shift:
        value = shift(day, at, cal)
        return value, value
    require(role.column in row, "missing_field", "缺少成员字段，不能代作未归属。")
    raw = row[role.column]
    if raw is None or not str(raw).strip():
        require(allow_unknown, "unknown_member", "有计入事实缺少成员身份，不能丢弃未知成员。")
        return "__unknown__", "未归属"
    member = str(raw)
    if not role.mapping:
        require(member != "__unknown__", "reserved_member", "来源编码与保留的未归属成员冲突。")
        return member, member
    require(not role.parent_column or role.parent_column in row, "missing_field", "缺少父级成员字段。")
    parent = str(row[role.parent_column]) if role.parent_column else None
    hits = [r for r in role.mapping if r.source_value == member and r.parent == parent
            and (not r.valid or r.valid.start <= day < r.valid.end)]
    if not hits and allow_unknown:
        return "__unknown__", "未归属"
    require(len(hits) == 1 and hits[0].member_id != "__unknown__", "ambiguous_member",
            "在事实时点不能唯一确定成员归属，请核对父级和映射有效期。")
    return hits[0].member_id, hits[0].label


def effective(records: list[Json], link: FactBinding, fact: Fact, calendar: Calendar,
              as_of: datetime | None) -> Iterable[tuple[str, Json]]:
    """A repeated copy of one identity is collapsed. Two equal independent facts survive."""
    chosen: dict[str, tuple[tuple[Fraction, ...], Json]] = {}
    seen: dict[tuple[str, tuple[Fraction, ...]], str] = {}
    for item in records:
        row = item["row"]
        for value in row.values():
            pred.reject_float(value)
        if link.known_at:
            known = instant(row[link.known_at], calendar, kind=link.known_at_kind)
            if as_of and known > as_of:
                continue
        if not link.key:
            yield digest([item["query_id"], item["index"]]), item
            continue
        identity = [row[k] for k in link.key]
        require(all(v is not None and str(v).strip() for v in identity), "missing_identity",
                "计入键含空值，无法唯一识别事实。")
        order = tuple(number(row[k]) for k in (link.revision, link.tie_breaker) if k)
        key = digest(identity)
        signature = digest(row)
        require(fact.revision != "unique" or (key, order) not in seen,
                "duplicate_fact", "声明唯一的计入键出现多次，请核实跨日重复或改用已批准的修订规则。")
        previous = seen.setdefault((key, order), signature)
        require(previous == signature, "revision_conflict", "存在同一事实、同一修订的冲突记录。")
        if fact.revision == "increments":
            key = digest([identity, [str(v) for v in order]])
        if key not in chosen or order > chosen[key][0]:
            chosen[key] = order, item
    for key, (_, item) in chosen.items():
        if link.cancelled:
            value = str(item["row"][link.cancelled]).lower()
            require(value in {"0", "1", "true", "false"}, "invalid_cancellation", "修订撤销标记含未知值。")
            if value in {"1", "true"}:
                continue
        yield key, item


def materialize(model: ModelRevision, fact_id: str, link: FactBinding, records: list[Json], calendar: Calendar,
                *, as_of: datetime | None, windows: Json, filters: list[Constraint], groups: list[str]) -> Json:
    fact = model.facts[fact_id]
    collected: dict[str, list[Json]] = {side: [] for side in windows}
    labels: dict[str, dict[str, str]] = defaultdict(dict)
    source = [pred.source_condition(p) for p in link.predicates]
    membership = pred.Membership(pred.fixed_population(fact.population), pred.member_filter(filters))
    relevant = sorted(set(groups) | {c.dimension for c in filters} | set(fact.population))
    for key, item in effective(records, link, fact, calendar, as_of):
        row = item["row"]
        # Each complete source restriction is a WHERE gate. Only TRUE retains
        # the effective revision, including for negated and mixed-type tests.
        if not all(condition.truth(row) is True for condition in source):
            continue
        day, at = locate(row[link.date_column], link.date_kind, calendar)
        date_text = day.isoformat()
        sides = [k for k, p in windows.items() if p["start"] <= date_text < p["end"]]
        if not sides:
            continue
        members = {}
        for dimension in relevant:
            member, label = role_value(link.roles[dimension], row, day, at, calendar,
                                       allow_unknown=model.dimensions[dimension].allow_unknown)
            members[dimension] = member
            prior = labels[dimension].setdefault(member, label)
            require(prior == label, "member_label_conflict", "同一成员在选定区间内有不同标签，请确认映射。")
        _, selected = membership.classify(members)
        if not selected:
            continue
        fields = {k: row[col] for k, col in link.fields.items()}
        clock = {}
        if link.date_kind != "business_date":
            value = row[link.date_column]
            clock["source_clock"] = {"kind": link.date_kind,
                                     "value": value.isoformat() if isinstance(value, datetime) else value}
        for side in sides:
            collected[side].append({**clock, "id": digest([fact_id, link.source_id, key]), "at": at.isoformat(),
                                    "day": date_text, "members": members, "values": fields, "labels": {
                                        g: labels[g][members[g]] for g in groups},
                                    "coordinate": [item["query_id"], item["index"]]})
    return collected


def boolean_value(value):
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise Refusal("boolean_type", "布尔字段只接受布尔值、整数 0/1 或 true/false 文本。")


def normalized_value(value, kind, numeric):
    """Reference ingest is deliberately independent of SQL comparisons and aggregation."""
    from .aggregate import ingest_numeric

    if value is None:
        return None
    if kind == "number":
        return ingest_numeric(value, numeric)
    pred.reject_float(value)
    if kind == "boolean":
        return boolean_value(value)
    if kind == "date":
        try:
            require(type(value) is date or type(value) is str and date.fromisoformat(value).isoformat() == value,
                    "bad_business_date", "业务日须使用日期。")
        except ValueError:
            raise Refusal("bad_business_date", "业务日须使用日期。") from None
    return str(value)


def group_key(values):
    require(all(v is not None and str(v).strip() for v in values), "missing_role", "分组成员缺失。")
    return tuple(str(v).lower() if type(v) is bool else str(v) for v in values)
