"""Bind server-derived exceptions and the exact reviewed inputs. Historic checklist is read-only."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from ..contracts import Contract, Member, digest, require
from ..v2_contracts.host_storage import ExceptionItem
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


def exceptions(state, option, census):
    """Only uncovered spans, extraction disagreements and concrete anomalies require input."""
    from . import learn_reextract
    m = state["mandate"]
    start, end = m["positions"][option["index"]]
    quote = m["original"]["variants"][option["index"]]["quote"]
    require(state["materials"][start:end] == quote, "quotation", "原文位置不一致。")
    result = []

    def add(kind, text, reason, source, suggestion="apply"):
        if not text.strip():
            return
        require(len(text) <= 1000 and len(result) < 32, "exception_limit", "待核对的原文过多，请拆分材料。")
        result.append(ExceptionItem(item_id=source if kind == "unmapped_constraint" else
                                    digest([m["version"], option["id"], kind, source, text]),
                                    kind=kind, source_span=text, summary=reason, default_suggestion=suggestion))

    # The proposal validator already checked each bound claim against the
    # corresponding executable atom. Only its exact occurrence can cover text.
    mapped = [(start, end)]
    if state.get("refresh") and m["revision"] == 1:
        mapped.append((0, start))  # server-rendered release header
    for i, claim in enumerate((state.get("grounding") or {}).get("claims", [])):
        if claim.get("variant") not in (None, option["index"] + 1):
            continue
        literal = claim["quote"]
        offset = claim.get("start")
        if offset is None:
            offset = state["materials"].find(literal)
            if state["materials"].find(literal, offset + 1) >= 0:
                continue  # ambiguous occurrences do not cover a paragraph
        require(offset >= 0 and state["materials"].startswith(literal, offset),
                "quotation", "原件中的引文位置已经变化。")
        mapped.append((offset, offset + len(literal)))
        if claim["kind"] in ("exception", "requirement"):
            add("conflict", literal, "请确认本次执行条件如何处理这项要求或例外。", ["claim", i])
    mapped.sort()
    for para in paragraphs(m["task_id"], state):
        a, b = para["position"]["start"], para["position"]["end"]
        text = para["text"]
        if para["source"] == "original":
            uncovered = []
            cursor = a
            for left, right in mapped:
                if left >= b:
                    break
                if right <= cursor:
                    continue
                if left > cursor:
                    uncovered.append((cursor, left))
                cursor = max(cursor, right)
            if cursor < b:
                uncovered.append((cursor, b))
            spans = [(x, y) for x, y in uncovered if state["materials"][x:y].strip()]
            if not spans:
                continue
            text = state["materials"][spans[0][0]:spans[-1][1]]
        add("unmapped_constraint", text, "原文中有内容未对应到所选规则，请确认适用范围。", para["id"])
    for i, item in enumerate(m["original"].get("unresolved", [])):
        add("conflict", item, "存在未解决的条件，请核对所选解释。", i)
    for i, note in enumerate(state.get("notices", [])):
        add("conflict", note.get("quote") or quote, "材料中存在待核实的约束。", ["notice", i])
    independent = learn_reextract.review(state)
    for diff in independent["pending"]:
        if diff["kind"] == "unavailable" and state.get("origin") == "revision":
            continue
        if diff["path"] == "question" and len(m["original"]["variants"]) > 1:
            continue  # addressed by choosing a variant
        reason = ("缺少同版独立抽取依据，请核对引文与执行范围。" if diff["kind"] == "unavailable"
                  else "独立抽取与候选有分歧，请核对字段、条件或引用位置。")
        add("reextract_diff", quote, reason, diff["id"])
    if not census.get("complete"):
        add("domain_anomaly", quote, "分类字段取值未能完全核对。", digest(census))
    reconciliation = state.get("reconciliation")
    if reconciliation and reconciliation["status"] != "matched":
        reason = "试算与对账数的期间、单位或数值无法核对。"
        if reconciliation["status"] == "different":
            supplied = state["reported"]["value"]
            observed = reconciliation["observed"]
            reason = f"对账数 {supplied} 与本期试算 {observed} 不符，请复核。"
            if len(reason) > 180:
                reason = "本期试算与对账数不符，请复核。"
        add("domain_anomaly", quote, reason, reconciliation["basis"])
    return result


def check_dispositions(exceptions, decisions):
    expected = {item.item_id for item in exceptions}
    require(len(decisions) == len(expected) and {d.item_id for d in decisions} == expected,
            "exception_coverage", "请逐一处置本次审核列出的异常，不能增加或漏掉项目。")
    require(not any(d.action == "defer" for d in decisions), "deferred", "存在暂缓事项，请先补充材料或暂缓登记。")


def reviewed(state, option, agreement, *, for_choice=False):
    """Resolve the exception decisions back to the immutable text inventory."""
    rows = paragraphs(state["mandate"]["task_id"], state)
    dispositions = {d["item_id"]: d for d in agreement["exception_dispositions"]}
    decisions = []
    for para in rows:
        disposition = dispositions.get(para["id"], {})
        excluded = disposition.get("action") == "exclude"
        decisions.append(dict(unit_id=para["id"], action="not_applicable" if excluded else "reviewed",
                              reason=disposition.get("note") or ("本人确认超出范围" if excluded else "本人确认适用范围")))
    return decisions
