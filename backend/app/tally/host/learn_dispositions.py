"""Bind the owner's treatment of every material unit, discrepancy and observed domain."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from ..contracts import Contract, Member, digest, require
from . import learn_coverage, learn_inventory


class Disposition(Contract):
    id: Member
    action: Literal["used", "outside", "not_applicable"]
    basis: str = Field(min_length=1, max_length=500)


class Review(Contract):
    version: Member
    paragraphs: list[Disposition] = Field(max_length=4096)
    differences: list[Member] = Field(max_length=4096)
    domain: Member


def paragraphs(task, state):
    args = learn_inventory._inputs(task, state)
    plan = learn_coverage.inventory(**args)
    require(state.get("inventory") == dict(version=plan["version"], units=len(plan["units"])),
            "inventory_changed", "原件或位置发生变化，请重新核对。")
    texts = {s["source_id"]: s["text"] for s in args["sources"] if s["kind"] == "text"}
    order = {name: n for n, name in enumerate(texts)}
    sections = [dict(id=u["id"], source=u["source_id"], position=u["position"],
                 text=texts[u["source_id"]][u["position"]["start"]:u["position"]["end"]])
            for u in plan["units"] if u["kind"] == "text"]
    return sorted(sections, key=lambda s: (order[s["source"]], s["position"]["start"]))


def snapshot(state):
    """Preserve just the domain comparisons of the initial multi-option trial.

    This is a prompt for changing a choice. It cannot replace a retrial or be
    used to verify the currently selected rule.
    """
    m = state["mandate"]
    trial = state.get("trial") or {}
    feedback = trial.get("feedback") or {}
    if (not m.get("signed") and len(m["original"]["variants"]) > 1
            and state["proposal"] == m["original"]
            and trial.get("binding") and trial.get("rule") == digest(m["original"])):
        m["domains"] = dict(period=feedback.get("period"), trial=trial["binding"],
                            by_index=[r.get("census") if "issue" not in r else None
                                      for r in feedback.get("results", [])])


def checklist(state, option, *, for_choice=False):
    """No user-controlled positions or quotes participate in the required set."""
    from . import learn_reextract
    m = state["mandate"]
    sections = paragraphs(m["task_id"], state)
    independent = learn_reextract.review(state)
    trial = state.get("trial") or {}
    feedback = trial.get("feedback") or {}
    results = feedback.get("results") or []
    period = feedback.get("period")
    index = option["index"]
    verified = bool(trial.get("binding") and trial.get("rule") == digest(state["proposal"]))
    if previous := m.get("signed"):
        if previous["option_id"] == option["id"]:
            index = 0
        elif for_choice and m.get("domains"):
            original = m["domains"]
            results = [dict(census=group) for group in original["by_index"]]
            period = original["period"]
            verified = bool(original["trial"])
        else:
            verified = False
    result = results[index] if index < len(results) else {}
    census = result.get("census") or {}
    domain = digest([option["id"], period, census, state.get("additional_status", [])])
    version = digest([m["version"], option["id"], [p["id"] for p in sections], independent["version"], domain])
    missing = []
    if independent["status"] != "compared":
        missing.append("extraction")
    if (not verified or not period or "issue" in result or census.get("complete") is not True
            or census.get("period") != period):
        missing.append("census")
    return dict(version=version, domain=domain, period=period, missing=missing, paragraphs=sections,
                differences=independent["pending"], fields=census.get("fields", []),
                groups=census.get("groups", []), independent=independent["status"])


def validate(check, review, period):
    """A record of disposition cannot satisfy the underlying business obligation."""
    require(not check["missing"] and review and review.version == check["version"]
            and period == check["period"] and review.domain == check["domain"],
            "omission_review", "需核对同一版本和期间的独立复查及全部取值。")
    require([a.id for a in review.paragraphs] == [s["id"] for s in check["paragraphs"]]
            and all(a.basis.strip() for a in review.paragraphs),
            "paragraph_pending", "每段原件及补充都需按原位置说明处理结果和理由。")
    require(review.differences == [p["id"] for p in check["differences"]],
            "extraction_pending", "独立复查的每项分歧都需本人单独裁决。")


def reviewed(state, option, agreement, *, for_choice=False):
    record = Review.model_validate(agreement["review"]) if agreement.get("review") else None
    validate(checklist(state, option, for_choice=for_choice), record, agreement["period"])
    return [dict(unit_id=r.id, action="reviewed" if r.action == "used" else "not_applicable",
                 reason=r.basis) for r in record.paragraphs]
