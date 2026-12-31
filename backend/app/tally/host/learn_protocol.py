"""Study-only proposal references. The compiled rule and the event ledger stay authoritative."""
from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict, Field, StrictInt, StrictStr, model_validator

from ..contracts import Contract
from ..tsm.knowledge import Test


class Claim(Contract):
    # Never normalize a literal, source position or quote on the way to the verifier.
    model_config = ConfigDict(str_strip_whitespace=False, strict=True)
    slot: StrictStr = Field(min_length=1, max_length=300)
    kind: Literal["condition", "exception", "measure", "source", "identity", "axis", "requirement"]
    quote: StrictStr = Field(min_length=1, max_length=26000)
    variant: StrictInt | None = Field(default=None, ge=1, le=5)
    start: StrictInt | None = Field(default=None, ge=0)
    branch: StrictInt | None = Field(default=None, ge=1)
    op: str | None = None
    values: list[str | int | bool] | None = Field(default=None, max_length=500)
    field: str | None = Field(default=None, min_length=1, max_length=256)
    table: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def structure(self):
        root, _, field = self.slot.partition(".")
        if self.kind in ("condition", "exception"):
            if root not in ("population", "left", "right") or not field:
                raise ValueError("条件须指向实际作用位置和原列")
            Test(field=field, op=self.op, values=self.values)
        elif self.kind == "axis":
            if root != "axes" or not field:
                raise ValueError("分组须指向 axes 的原列")
        elif self.slot not in {"fact", "roster", "identity", "time", "left", "right", "scope", "goal"}:
            raise ValueError("未识别的引用位置")
        return self


class Grounding(Contract):
    version: StrictInt = Field(ge=1, le=1)
    claims: list[Claim] = Field(min_length=1, max_length=96)
