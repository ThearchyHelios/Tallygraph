"""The shared wire contracts. A client may request operations, never attest evidence."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

FORMAT = "tallygraph/1"
Key = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z_0-9.-]{0,95}$")]
Label = Annotated[str, Field(min_length=1, max_length=180)]
Member = Annotated[str, Field(min_length=1, max_length=256)]
ReferenceKind = Literal["actual", "target", "statistical", "forecast", "scenario"]
Purpose = Literal["explore", "workflow", "monitor", "report", "investigation", "restate"]
Operation = Literal["C01", "C02", "C03", "C04", "C05", "C06", "C07", "C08", "C09", "C10"]
Json = dict[str, Any]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    def wire(self) -> Json:
        return self.model_dump(mode="json")


class Refusal(Exception):
    """Safe to disclose. Never include SQL, driver errors, or values of unauthorized rows."""

    def __init__(self, code: str, message: str, *, status: int = 422, **details: Any):
        self.code, self.message, self.status, self.details = code, message, status, details
        super().__init__(message)

    def wire(self) -> Json:
        return {"code": self.code, "message": self.message, **self.details}


def require(ok: Any, code: str, message: str, *, status: int = 422, **details: Any) -> None:
    if not ok:
        raise Refusal(code, message, status=status, **details)


def digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def number(value: Any) -> Fraction:
    """Parse driver decimal text, integers, or our own exact fractions. Never round an input."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool) or value is None:
        raise Refusal("not_numeric", "计入值缺失或不是有效数字。")
    if isinstance(value, float) and not math.isfinite(value):
        raise Refusal("not_numeric", "数值超出了计算范围。")
    try:
        text = str(value).strip()
        if len(text) <= 1024 and re.fullmatch(r"[-+]?\d+/\d+", text):
            return Fraction(text)
        if len(text) <= 128 and re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?", text):
            dec = Decimal(text)
            if dec.is_finite() and abs(dec.as_tuple().exponent) <= 120:
                return Fraction(dec)
    except (InvalidOperation, ZeroDivisionError, ValueError):
        pass
    raise Refusal("not_numeric", "计入值须为有限、精度在许可范围内的数值。")


def exact(value: Fraction | int) -> str:
    q = Fraction(value)
    require(max(q.numerator.bit_length(), q.denominator.bit_length()) <= 1650,
            "numeric_range", "计算超出封存精度范围。请缩小求值范围。")
    return str(q)


def display(value: Fraction, digits: int = 8) -> str:
    with localcontext() as ctx:
        ctx.prec = 520
        text = f"{Decimal(value.numerator) / Decimal(value.denominator):.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


class Period(Contract):
    """Business dates. The end is always exclusive, including on DST boundaries."""
    start: date
    end: date

    @model_validator(mode="after")
    def valid(self) -> Self:
        if not 1 <= self.days <= 3660 or self.start.year < 1900 or self.end.year >= 9999:
            raise ValueError("业务日期采用左闭右开区间，跨度须在 1 至 3660 天。")
        return self

    @property
    def days(self) -> int:
        return (self.end - self.start).days

    def previous(self) -> Period:
        return Period(start=self.start - timedelta(days=self.days), end=self.start)


# Identifiers in the API are trimmed. Data values retain source-significant whitespace.
MemberValue = Annotated[str, StringConstraints(strip_whitespace=False, min_length=1, max_length=256)]


class Constraint(Contract):
    dimension: Key
    op: Literal["in", "exclude"] = "in"
    members: list[MemberValue] = Field(min_length=1, max_length=500)
    wording: str = Field(default="", max_length=300)


class Reference(Contract):
    kind: ReferenceKind
    period: Period | None = None
    approved_id: Key | None = None
    previous: bool = False

    @model_validator(mode="after")
    def typed(self) -> Self:
        if self.kind == "actual":
            if bool(self.period) == self.previous or self.approved_id:
                raise ValueError("实际参照应指定一个期间，或选择前一个等长业务期间。")
        elif not self.approved_id or self.previous or self.period:
            raise ValueError("目标、统计基线、预测与情景须指定批准的参照，不能附带实际期间。")
        return self


class Search(Contract):
    depth: int = Field(default=2, ge=1, le=5)
    support: int = Field(default=1, ge=1, le=100000)
    direction: Literal["down", "up", "both"] = "both"
    limit: int = Field(default=12, ge=1, le=100)
    max_candidates: int = Field(default=2000, ge=1, le=20000)


if TYPE_CHECKING:
    from .v2_contracts.tsm_ir import DisplaySpec as _DisplaySpec
else:
    class _DisplaySpec:
        """Resolve the frozen schema lazily. It imports Constraint and the binding models."""

        @classmethod
        def __get_pydantic_core_schema__(cls, source, handler):
            from .v2_contracts.tsm_ir import DisplaySpec
            return handler.generate_schema(DisplaySpec)


class AnalysisOptions(Contract):
    model_config = ConfigDict(defer_build=True)
    # Absent for historical requests, including in signed wire material.
    display: _DisplaySpec | None = Field(default=None, exclude_if=lambda v: v is None)
    operations: list[Operation] = Field(default_factory=list, max_length=10)
    preferred: list[Operation] = Field(default_factory=list, max_length=10)
    groups: list[Key] = Field(default_factory=list, max_length=8)
    players: Literal["direct", "underlying"] = "direct"
    method: Literal["auto", "shapley", "integral", "lmdi"] = "auto"
    search: Search = Field(default_factory=Search)

    @model_validator(mode="after")
    def unique(self) -> Self:
        ops = self.operations + self.preferred
        if len(set(ops)) != len(ops) or len(set(self.groups)) != len(self.groups):
            raise ValueError("操作和维度不能重复。")
        return self


class Request(AnalysisOptions):
    release_id: Member
    source_ids: list[Member] = Field(default_factory=list, max_length=80)
    period: Period
    reference: Reference | None = None
    filters: list[Constraint] = Field(default_factory=list, max_length=32)
    as_of: AwareDatetime | None = None
    implementation: Key | None = None
    question: str = Field(default="", max_length=1000)
    row_budget: int = Field(default=50000, ge=1, le=250000)
    query_budget: int = Field(default=8, ge=1, le=40)
    timeout_s: int = Field(default=45, ge=1, le=300)


class Condition(Contract):
    code: str
    stage: Literal["bind", "plan", "execute", "verify", "disclose"]
    operation: Operation
    state: Literal["satisfied", "unknown", "violated"]
    message: str
    subject: str = ""
    claim_limit: str = ""


def condition(op: str, code: str, state: str, message: str, *, stage: str = "plan",
              subject: str = "", limit: str = "") -> Json:
    return Condition(operation=op, code=code, stage=stage, state=state, message=message,
                     subject=subject, claim_limit=limit).wire()
