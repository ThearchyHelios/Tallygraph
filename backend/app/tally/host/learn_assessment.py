"""One disposable projection per check. Inputs are the existing events, study and receipts.

No model call, query or ledger update is permitted here. The service still
re-resolves actor access and the trial vector inside the review transaction.
"""
from __future__ import annotations

from ..contracts import Refusal, digest
from . import learn_evidence, learn_protocol
from .learn_claims import replay
from .learn_knowledge import NONBINDING, decision_gaps, live, unusable
from .learn_review import effects
from .learn_sources import Sources


def usable(book, answers, part):
    return (not part.choice and not part.background and not NONBINDING.search(part.body)
            and not unusable(answers, book.reference(part)))


def references(state, book, ledger, prop, task):
    """Pair an execution with this revision's operands, not just a rule hash."""
    material = state["materials"]
    if (ledger.get("material") != [len(material), digest(material)]
            or ledger.get("source") != digest([state["tables"], state.get("zone")])):
        yield dict(slot="goal", reason="原件版本、来源或业务日历已变更。")
    originals = {}
    for event in state.get("source_log", ()):
        if event.get("kind") == "release":
            continue
        left, right = event.get("start"), event.get("end")
        if (type(left) is not int or type(right) is not int or not 0 <= left < right <= len(material)
                or digest(material[left:right]) != event.get("digest")):
            yield dict(slot="goal", reason="原件和答复记录的区间无法复核。")
        revision = event["revision"]
        if (revision in originals or not event["actor"] or
                task is not None and ledger["scope"] != digest([
                    task.id, event["actor"], state["object"], state.get("previous")])):
            yield dict(slot="goal", reason="原件、答复人或所属任务与本版学习记录不一致。")
        originals[revision] = event
    if ledger["revision"] not in originals:
        yield dict(slot="goal", reason="缺少本版学习的输入记录。")
    for answer in ledger["answers"]:
        item = originals.get(answer["revision"])
        if (not item or item["actor"] != answer["actor"] or item["scope"] != answer["scope"]
                or item["kind"] != answer["kind"] or answer["ref"][:2] != [item["start"], item["end"]]
                or not book.read(answer["ref"])):
            yield dict(slot="goal", reason="答复与本版保存的原话、身份或范围不一致。")
    probes = state.get("probes") or []
    probe = next((e["value"] for e in reversed(ledger.get("events", ()))
                  if e["kind"] == "probe" and e["revision"] == ledger["revision"]), None)
    if ((probe or probes) and (not probe or probe.get("receipt") != digest(probes)
                             or probe.get("source") != ledger["source"])):
        yield dict(slot="source", reason="查证结果与本次授权版本下的原始回执不一致。")
    plans = effects(prop)
    claims = ledger.get("claims", ())
    recorded = next((e for e in reversed(ledger["events"]) if e["kind"] == "claims"), None)
    if (not recorded or recorded["revision"] != ledger["revision"]
            or recorded["value"] != claims or set(recorded["dependencies"]) != set(ledger["bindings"])):
        yield dict(slot="goal", reason="当前主张、支持位置或绑定与该修订的原记录不一致。")
    if not plans or len(plans) != len(claims):
        yield dict(slot="goal", reason="当前执行方案没有逐项对应的原文依据。")
    for claim, plan in zip(claims, plans):
        if (claim["effect"] != digest(plan) or not book.read(claim["quote"])
                or claim["revision"] != ledger["revision"] or claim["source"] != ledger["source"]
                or not set(claim["bindings"]) <= ledger["bindings"].keys()):
            yield dict(slot="goal", reason="执行内容、主张或引用不属于同一修订。")
        for slot, pointers in claim["support"].items():
            for pointer in pointers:
                if not book.read(pointer) or unusable(ledger["answers"], pointer):
                    yield dict(slot=slot, reason="主张所用的答复或原文已失效。", ref=pointer)
        for term in claim.get("conditions", ()):
            pointer = term["ref"]
            if not book.read(pointer) or book.disposition(*pointer[:2])["currency"] == "retired":
                yield dict(slot=term["slot"], reason="该执行条件依赖的原件已经撤销或被替代。", ref=pointer)
    entry = learn_protocol.latest(ledger)
    if entry:
        for key in ("duties", "claims"):
            for item in entry["value"].get(key, ()):
                if not book.read(item["ref"]):
                    yield dict(slot=item["slot"], reason="本版主张或独立义务缺少可复核原件。")


def source_gap(book, ledger, prop):
    """The same approved source can have two logical roles. Check each table."""
    relation = ledger.get("relation") or {}
    if not prop.get("roster") or not relation or relation.get("pending"):
        return relation.get("pending") or "尚未核实独立应报对象与事实的对应关系。"
    actual = learn_evidence.independence(book, prop, lambda part: usable(book, ledger["answers"], part))
    if not actual or actual != relation.get("independence"):
        return "独立性依据缺失或已变更，请重新核对清单的来源和生成关系。"
    if any(not book.read(p) for p in [*actual, *relation["references"]]):
        return "来源对应所用的原件区间已失效。"


def assess(state, *, task=None):
    """Expose supporting and opposing ranges without copying their literal values."""
    ledger = state.get("knowledge") or {}
    proposal = state.get("proposal")
    result = dict(revision=ledger.get("revision"), basis=ledger.get("material"),
                  support=[], gaps=[], decisions=[])
    gaps = result["gaps"]
    if ledger.get("version") != 1:
        if ledger and ("events" in ledger or "version" in ledger or "claims" in ledger
                       or any(e.get("action") for e in state.get("source_log", ()))):
            gaps.append(dict(slot="goal", reason="学习记录版本缺失或无法复核。"))
        # Unversioned historical material has its own read-only inspection
        # path. No current claims can be minted from it.
        return result
    try:
        view = dict(ledger)
        replay(view)
        if not view.get("head") or any(view.get(k) != ledger.get(k) for k in
                                       ("issues", "answers", "excluded", "bindings", "restricted")):
            gaps.append(dict(slot="goal", reason="当前知识与原事件不符，请恢复原件后重核。"))
        book = Sources(state)
        for issue in view["issues"]:
            if live(issue):
                gaps.append(dict(slot=issue["slot"], issue_id=issue["id"],
                                 reason=issue.get("reason") or issue.get("question") or "仍有未决事项。"))
            elif issue.get("state") == "decided":
                result["decisions"].append(dict(slot=issue["slot"], issue_id=issue["id"],
                                                revision=issue.get("answer")))
        for item in view.get("gaps", ()):
            gaps.append(dict(slot=item["slot"], reason=item["problem"]))
        if not proposal:
            return result
        gaps.extend(decision_gaps(state, book=book))
        gaps.extend(references(state, book, view, proposal, task))
        if reason := source_gap(book, view, proposal):
            gaps.append(dict(slot="roster", reason=reason))
        refs = {}
        for claim in view.get("claims", ()):
            for slot, pointers in claim["support"].items():
                for pointer in pointers:
                    refs[slot, tuple(pointer)] = pointer
        for pointer in (view.get("relation") or {}).get("references", ()):
            refs["roster", tuple(pointer)] = pointer
        for binding in view.get("bindings", {}).values():
            pointer = binding["ref"]
            refs[binding["slot"], tuple(pointer)] = pointer
        for (slot, _), pointer in refs.items():
            if book.read(pointer):
                result["support"].append(dict(slot=slot, **book.disposition(*pointer[:2])))
    except (Refusal, KeyError, TypeError, IndexError, ValueError):
        gaps.append(dict(slot="goal", reason="本次学习事件或其引用不完整，请从获准原件恢复。"))
    return result
