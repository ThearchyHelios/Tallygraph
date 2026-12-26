"""Versioned support for a business assertion and for an observation.

A source reference can support several different tests. Its use for one of
them must survive an unrelated edit, but cannot transfer to a different test.
"""
from __future__ import annotations

from ..contracts import digest
from .learn_claims import append_event, overlaps, signature
from .learn_review import effects, matches, slot_match


def dependencies(tables, zone):
    return {key: digest([zone, {k: v for k, v in table.items() if k != "name"}])
            for key, table in tables.items()}


def stale(pins, current):
    return not pins or any(current.get(k) != value for k, value in pins.items())


def pin_evidence(memory, work):
    """Bind physical counterexamples to the tables actually used by the trial."""
    ledger = memory.ledger
    for proof in ledger["excluded"]:
        if proof["kind"] == "counterexample" and proof["revision"] == memory.rev:
            observed = proof.get("pair") or work.get("proposal")
            tables = {observed[k]["table"] for k in ("fact", "roster") if observed and observed.get(k)}
            proof.setdefault("pins", {key: value for key, value in memory.pins.items() if key in tables})
    for trial in ledger["trials"]:
        if trial["revision"] == memory.rev:
            # A failed trial and a subsequent repair retain separate traces.
            append_event(ledger, "trial", trial, dependencies=trial.get("effects", ()))
    probes = work.get("probes")
    if probes:
        used = {table for p in probes for table in (p.get("table"), p.get("args", {}).get("other_table"))}
        record = {"revision": memory.rev, "source": memory.source, "receipt": digest(probes),
                  "pins": {key: v for key, v in memory.pins.items() if key in used}}
        ledger.setdefault("probe_refs", []).append(record)
        append_event(ledger, "probe", record)


def bound(memory, need, ref):
    """Bind the actual assertion, including its authority and local validity."""
    answers = []
    uses = []
    assertion = signature(need)
    for row in memory.issues:
        if row["state"] not in ("decided", "evidenced"):
            continue
        supported = any(memory.locate(p) == need for p in row.get("support", ()))
        document = row.get("document", {})
        if supported or document.get("statement") == ref:
            answers.append(row["answer"])
            uses.append(row["id"])
    for answer in memory.answer_parts():
        if (answer["state"] in ("correction", "decision", "fact")
                and answer.get("assertion", assertion) == assertion
                and overlaps(answer.get("basis", answer["ref"]), ref)
                and any(slot_match(p, need.slot) for p in answer["applies"])):
            answers.append(answer["revision"])
            if answer.get("assertion") and answer.get("issue_id"):
                uses.append(answer["issue_id"])
    binding = dict(slot=need.slot, kind=need.kind, assertion=assertion, ref=ref,
                   answers=sorted(set(answers)), issues=sorted(set(uses)), period=need.period,
                   use="alternative" if need.choice and not answers else "draft")
    binding["id"] = digest([memory.ledger["scope"], binding])
    return binding


def bind_claims(memory, proposal, review):
    """Retain checked source occurrences independently from variant labels and totals."""
    ledger = memory.ledger
    old = ledger.get("bindings", {})
    current = {}
    claims = []
    for index, (claim, rule, plan) in enumerate(zip(review.claims, proposal["variants"], effects(proposal))):
        if claim["effect"] != digest(plan) or not memory.book.read(claim["quote"]):
            review.gap(index, "goal", "主张版本或原文依据与当前候选不一致", claim["quote"])
            continue
        linked = set()
        # The complete role proof records operands even when several independent
        # statements constrain the same column. Never re-judge a single bound
        # as if it had to be equivalent to the whole interval.
        occurrences = {digest(item) for item in claim.get("conditions", ())}
        occurrences.update(digest(change["source"]) for change in claim.get("corrections", ()))
        for slot, refs in claim["support"].items():
            for ref in refs:
                if not memory.book.read(ref) or memory.unusable(ref):
                    review.gap(index, slot, "主张所引用的补充或依据已失效", ref)
                    continue
                for need in memory.subjects.at(ref):
                    if (need.background or not slot_match(slot, need.slot) or need.kind not in
                            ("test", "unit", "input", "axis", "day", "key", "connective")):
                        continue
                    if need in review.exempt and not memory.selected(slot, rule):
                        continue
                    if need.kind == "test":
                        if digest(need.occurrence(memory.book, slot)) not in occurrences:
                            continue
                    elif not matches(need, proposal, rule, memory.book, {}):
                        continue
                    item = bound(memory, need, ref)
                    uid = item["id"]
                    current[uid] = old.get(uid) or dict(item, since=memory.rev)
                    linked.add(uid)
        claims.append(dict(claim, revision=memory.rev, source=memory.source, bindings=sorted(linked)))
    ledger["claims"] = claims
    ledger["bindings"] = current


def project_evidence(memory, work, review):
    ledger = memory.ledger
    old = ledger.get("bindings", {})
    prior_limits = ledger.get("restricted", [])
    if work.get("proposal"):
        relation = ledger.get("relation") or {}
        if relation.get("pending"):
            review.gap(0, "roster", relation["pending"], relation["references"][0], "relation")
        supplement = relation.get("supplement") or {}
        period = (work.get("trial") or {}).get("feedback", {}).get("period")
        if supplement.get("period") and supplement["period"] != period:
            review.gap(0, "identity", "补键所依赖的反例与本次试算期间不一致。", supplement["option"], "relation")
        bind_claims(memory, work["proposal"], review)
    else:
        # A failed attempt has no live draft. Its still-valid premises survive.
        ledger["claims"] = []
        retired = [(a["revision"], a.get("issue_id") if a.get("assertion") else None)
                   for a in memory.answer_parts() if a["state"] in ("withdrawn", "conflict", "superseded")]

        def valid(binding):
            # A revision identifies the envelope. A revoked claim only
            # invalidates its own support. Unattributed old support is unknown.
            if any(rev in binding["answers"] and (not uid or not binding["issues"] or uid in binding["issues"])
                   for rev, uid in retired):
                return False
            return not any(signature(n) == binding["assertion"] and memory.superseded(n)
                           for n in memory.subjects.at(binding["ref"]))

        ledger["bindings"] = {k: b for k, b in old.items() if valid(b)}
    current = ledger["bindings"]
    removed = sorted(old.keys() - current.keys())
    added = [current[k] for k in sorted(current.keys() - old.keys())]
    if removed or added:
        append_event(ledger, "bindings", {"removed": removed, "added": added})
    ledger["restricted"] = review.restricted
    if prior_limits != review.restricted:
        append_event(ledger, "restricted", review.restricted)
    if ledger["claims"]:
        append_event(ledger, "claims", ledger["claims"], dependencies=sorted(current))
    pin_evidence(memory, work)
