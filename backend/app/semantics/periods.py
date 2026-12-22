"""A period assignment plans a grouping operation, never arbitrary SQL."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
import re
from typing import Any


def blocking_issue(code: str, rule: str, *missing: str) -> dict[str, Any]:
    return {"code": code, "rule": rule, "severity": "blocking", "missing_bindings": list(missing),
            "available_actions": ["configure_mapping", "change_strategy"]}


def _ident(col: str) -> None:
    if not isinstance(col, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col):
        raise ValueError("Invalid period binding")


@dataclass(frozen=True)
class CalendarBinding:
    table: str
    source_day: str
    period: str
    scope: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        for name in (self.table, self.source_day, self.period):
            _ident(name)
        for fact, target in self.scope:
            _ident(fact)
            _ident(target)
        if self.period == self.source_day or len({v for _, v in self.scope}) != len(self.scope):
            raise ValueError("Ambiguous calendar role")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "CalendarBinding":
        if not isinstance(raw, Mapping) or not isinstance(raw.get("scope", {}), Mapping):
            raise ValueError("Invalid calendar binding")
        return cls(raw.get("table"), raw.get("source_day"), raw.get("period"), tuple(raw.get("scope", {}).items()))

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "scope": dict(self.scope)}


@dataclass(frozen=True)
class PeriodAssignment:
    strategy: str
    column: str
    identity: tuple[str, ...] = ()
    calendar: CalendarBinding | None = None

    def __post_init__(self) -> None:
        if self.strategy not in ("business_date", "interval_start", "interval_end", "calendar_lookup"):
            raise ValueError("Unsupported period assignment")
        if self.strategy != "business_date" and not self.identity:
            raise ValueError("Interval identity required")
        if (self.strategy == "calendar_lookup") != bool(self.calendar):
            raise ValueError("Calendar binding does not match assignment")
        if self.calendar and (self.column != self.identity[0] or
                              any(f not in self.identity[1:] for f, _ in self.calendar.scope)):
            raise ValueError("Invalid calendar key")
        for col in (self.column, *self.identity):
            _ident(col)

    def to_dict(self) -> dict[str, Any]:
        obj = {"strategy": self.strategy, "column": self.column, "identity": list(self.identity)}
        if self.calendar:
            obj["calendar"] = self.calendar.to_dict()
        return obj

    @classmethod
    def from_dict(cls, obj: Mapping[str, Any]) -> "PeriodAssignment":
        if not isinstance(obj, Mapping) or not isinstance(obj.get("identity", []), (list, tuple)):
            raise ValueError("Invalid period assignment")
        return cls(str(obj.get("strategy", "")), str(obj.get("column", "")), tuple(obj.get("identity", [])),
                   CalendarBinding.from_dict(obj["calendar"]) if "calendar" in obj else None)

    def grouped_expression(self) -> str:
        """Project a date *after* grouping all segments of a logical interval."""
        if self.strategy == "business_date":
            return f"f.{self.column}"
        if self.calendar:
            c = self.calendar
            clauses = [f"cal.{c.source_day} = f.{self.column}", *(f"cal.{k} = f.{v}" for v, k in c.scope)]
            return (f"(SELECT CASE WHEN COUNT(*) = 1 THEN MAX(cal.{c.period}) END "
                    f"FROM {c.table} cal WHERE {' AND '.join(clauses)})")
        op = "MIN" if self.strategy == "interval_start" else "MAX"
        return f"SUBSTR(CAST({op}(f.{self.column}) AS TEXT), 1, 10)"
