"""Count confirmed model dispatches, distinct from reservations, queries and cached evidence."""
from __future__ import annotations

VERSION = 1


def decision(item, action, event):
    # Only a host-side proposal validator may refine a successful wire
    # diagnostic. Model arguments never count as evidence of a dispatch.
    kind = event.get("repair_kind")
    if kind in ("json_syntax", "source_binding", "proposal_schema", "protocol", "candidate", "tool"):
        item["repair_kind"] = kind
    if kind == "proposal_schema" and "diagnostic" in event:
        item["diagnostic"] = event["diagnostic"]
    item.update(decision=action, adopted=action in ("submit", "tool") and not item.get("denied"))
    if event.get("repeated") is True:
        item["repeated"] = True


def _classify(item):
    if item.get("metrics") != VERSION or item["status"] in ("unknown", "reserved"):
        return None
    if item.get("code") == "model_json_invalid":
        return "json_syntax"
    if item.get("code") == "model_protocol_invalid":
        return "protocol"
    if kind := item.get("repair_kind"):
        return "protocol" if kind == "proposal_schema" else kind
    if item["status"] == "refused" or item.get("denied") or item.get("decision") == "refused":
        return "refused"
    if item.get("decision") in ("submit", "tool"):
        return "accepted"
    return None


def summarize(history):
    """Shares overlap. A correction is an actual subsequent dispatch, not a rejected response."""
    numerator = dict(json_syntax=0, protocol=0, source_binding=0, repair=0, correction=0,
                     evidence=0, automatic_trial=0, reused=0, refused=0)
    sent = unsent = uncertain = missing = 0
    for usage in history:
        reads = {}
        for read in usage["reads"]:
            if type(read.get("model_step")) is int:
                reads.setdefault(read["model_step"], []).append(read)
        for step, item in enumerate(usage["models"], 1):
            if item.get("dispatched") is False:
                unsent += 1
                continue
            if item.get("dispatched") is not True:
                uncertain += 1
                continue
            sent += 1
            kind = _classify(item)
            if kind is None:
                missing += 1
            if kind in ("json_syntax", "protocol", "source_binding"):
                numerator[kind] += 1
            numerator["correction"] += item.get("correction") is True
            numerator["repair"] += item.get("decision") == "repair"
            numerator["refused"] += bool(item["status"] == "refused" or item.get("denied")
                                          or item.get("decision") == "refused")
            adopted = [r for r in reads.get(step, ()) if r.get("adopted") and r.get("complete")]
            numerator["reused"] += any(r["status"] == "reused" for r in adopted)
            # A local callback, catalogue search, a denial or a cache hit is not a physical observation.
            fresh = [r for r in adopted if r["status"] == "received" and r.get("queries")
                     and all(q["status"] == "received" and q.get("complete") for q in r["queries"])]
            numerator["evidence"] += any(r["origin"] == "requested" for r in fresh)
            numerator["automatic_trial"] += any(r["origin"] == "automatic" for r in fresh)
    return dict(version=VERSION, denominator=sent, not_sent=unsent, dispatch_unknown=uncertain,
                unclassified=missing, counts=numerator,
                shares={k: n / sent if sent and not (uncertain or missing) else None for k, n in numerator.items()})
