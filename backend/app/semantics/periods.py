"""A period assignment plans a grouping operation, never arbitrary SQL."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
import re
from typing import Any


def blocking_issue(code: str, rule: str, *missing: str) -> dict[str, Any]:
    return {"code": code, "rule": rule, "severity": "blocking", "missing_bindings": list(missing),
            "available_actions": ["configure_mapping", "change_strategy"]}


@dataclass(frozen=True)
class PeriodAssignment:
    strategy: str
    column: str
    identity: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.strategy not in ("business_date", "interval_start", "interval_end"):
            raise ValueError("Unsupported period assignment")
        if self.strategy != "business_date" and not self.identity:
            raise ValueError("Interval identity required")
        for col in (self.column, *self.identity):
            if not isinstance(col, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col):
                raise ValueError("Invalid period binding")

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "identity": list(self.identity)}

    @classmethod
    def from_dict(cls, obj: Mapping[str, Any]) -> "PeriodAssignment":
        if not isinstance(obj, Mapping) or not isinstance(obj.get("identity", []), (list, tuple)):
            raise ValueError("Invalid period assignment")
        return cls(str(obj.get("strategy", "")), str(obj.get("column", "")), tuple(obj.get("identity", [])))

    def grouped_expression(self) -> str:
        """Project a date *after* grouping all segments of a logical interval."""
        if self.strategy == "business_date":
            return f"f.{self.column}"
        op = "MIN" if self.strategy == "interval_start" else "MAX"
        return f"SUBSTR(CAST({op}(f.{self.column}) AS TEXT), 1, 10)"
