"""Study-only proposal references. The compiled rule and the event ledger stay authoritative."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import ConfigDict, Field, StrictInt, StrictStr, ValidationError, model_validator

from ..contracts import Contract, digest
from ..tsm.knowledge import Test
from . import agent

if TYPE_CHECKING:
    from .learn_sources import Sources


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


def prepare(book, prop, raw, *, needs=None, usable=None, exclusions=(), relation=None):
    try:
        claims = Grounding.model_validate(raw).model_dump(exclude_none=True)["claims"]
    except ValidationError as exc:
        # Do not echo rejected data into a subsequent model request.
        at = ".".join(map(str, exc.errors(include_input=False)[0]["loc"]))
        raise agent.Repair(f"grounding 的 {at} 结构错误，请核对版本、类型、原列、原值和连续原文。") from None
    from . import learn_grounding, learn_obligations
    from .learn_review import anchors
    bound = learn_grounding.locate(book, claims)
    occurrences = tuple(anchors(book) if needs is None else needs)
    duties = learn_obligations.verify(book, prop, bound, needs=occurrences, usable=usable,
                                      exclusions=exclusions, relation=relation)
    return bound, duties, occurrences


def validate(book, answer, raw):
    return finish(book, answer, prepare(book, answer["proposal"], raw))


def finish(book, answer, prepared, *, review=None):
    """Only literals may be normalized by evidence between source and rule checks."""
    from . import learn_grounding
    prop = answer["proposal"]
    located, duties, occurrences = prepared
    bound = learn_grounding.check(book, prop, located, occurrences, review)
    learn_grounding.align(book, answer, bound)
    return dict(version=1, rule=digest(prop), material=digest(book.text), claims=bound, duties=duties)


def latest(ledger):
    return next((e for e in reversed(ledger.get("events", ())) if e["kind"] == "grounding"), None)


def record(ledger, binding):
    # Failed revisions keep the protocol obligation, never a stale candidate or a failed model draft.
    from .learn_claims import append_event
    append_event(ledger, "grounding", binding or {"version": 1, "pending": True})


def applicable(state):
    """Manual trials may change the window, never the interpretation or the original authority."""
    ledger = state.get("knowledge") or {}
    entry = latest(ledger)
    if not entry:
        return True  # Existing proposals still pass the original independent coverage/receipt checks.
    value = entry["value"]
    return (entry["id"] == digest({k: v for k, v in entry.items() if k != "id"})
            and entry["scope"] == ledger["scope"] and entry["source"] == digest([state["tables"], state.get("zone")])
            and entry["revision"] == ledger["revision"] and value.get("version") == 1
            and bool(value.get("claims")) and value.get("rule") == digest(state.get("proposal"))
            and value.get("material") == digest(state["materials"]))


def references(ledger, book: Sources):
    """Recreate the proposed spans when the Host itself resubmits unchanged alternatives."""
    entry = latest(ledger)
    if entry and (claims := entry["value"].get("claims")):
        return {"version": 1, "claims": [
            {**{k: v for k, v in claim.items() if k != "ref"},
             "start": claim["ref"][0], "quote": book.read(claim["ref"])} for claim in claims
        ]}
