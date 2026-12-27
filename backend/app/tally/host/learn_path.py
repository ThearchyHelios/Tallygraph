"""Evidence used in a Host decision. A trace is descriptive, never an approval or a new claim."""
from __future__ import annotations

from ..contracts import digest


def read_links(turn, start=0):
    """References into the same action receipt. Do not copy rows, user text or model replies."""
    reads = getattr(turn, "usage", {}).get("reads", ())
    return [dict(index=i, kind=row["kind"], key=row["key"], status=row["status"],
                 digest=row.get("digest")) for i, row in enumerate(reads) if i >= start]


def findings(work, revision, purpose, finding, *, refs=(), issue="", probe=None, **data):
    """Bind a finding to the precise local observation used, including a prior model probe."""
    item = dict(revision=revision, purpose=purpose, finding=finding, refs=list(refs), **data)
    if issue:
        item["issue"] = issue
    if probe is not None:
        item["observation"] = digest(probe)
    work.setdefault("_findings", []).append(item)


def profile_version(entry, table, asset):
    """A column statistic must account for the full authorized projection."""
    from .learn_eligibility import receipts_match

    sid = asset.get("source_id")
    if not sid or not asset.get("snapshot_id"):
        return
    args = entry.get("args") or {}
    vector = entry.get("vector") or {}
    pin = vector.get(sid) or {}
    if (set(args) != {"table", "columns"} or args["table"] != table
            or set(args["columns"]) != entry["summary"].keys()
            or set(vector) != {sid} or set(pin.get("schemas", {})) != {table} or not pin.get("sha")
            or pin.get("snapshot") != asset["snapshot_id"]
            or any(not pin.get(k) or pin[k] != asset.get(k) for k in ("source", "domain"))
            or not receipts_match(entry) or len(entry["receipts"]) != 1):
        return
    received = entry["receipts"][0]["row_count"]
    for stats in entry["summary"].values():
        buckets = stats.get("common", ())
        counts = [n for _, n in buckets]
        distinct = stats.get("distinct")
        if (type(distinct) is not int or not len(counts) <= distinct <= received
                or any(type(n) is not int or n < 1 for n in counts)
                or sum(counts) + distinct - len(counts) > received
                or distinct == len(counts) and sum(counts) != received):
            return
    return pin["sha"], received


def profiles(work, fields, tables):
    """Use one visibility rule for planning, reuse and the mapping check."""
    for entry in work["probes"]:
        tag = entry.get("table")
        if (entry.get("status") != "observed" or entry.get("tool") != "profile"
                or tag not in tables or not fields <= (entry.get("summary") or {}).keys()):
            continue
        asset = work.get("tables", {}).get(tag, {})
        if asset.get("source_id") or "receipts" in entry or "vector" in entry:
            if profile_version(entry, tag, asset) is None:
                continue
        yield entry


def combine_profiles(probes, names, table, asset):
    """Combine only marginal counts for the same complete, pinned population.

    These profiles have no filters. Their projected schemas differ by design.
    They cannot establish row co-occurrence, a key, or a relationship.
    """
    values, contributing = {}, []
    version = None
    for entry in probes:
        if (entry.get("table") != table or entry.get("tool") != "profile"
                or entry.get("status") != "observed" or not names.intersection(entry.get("summary", {}))):
            continue
        current = profile_version(entry, table, asset)
        if current is None:
            return
        if version is not None and current != version:
            return
        version = current
        selected = {k: v for k, v in entry["summary"].items() if k in names}
        if any(k in values and values[k] != v for k, v in selected.items()):
            return
        if selected.keys() - values.keys():
            contributing.append(digest(entry))
            values.update(selected)
    if values.keys() == names and len(contributing) > 1:
        return values, contributing


def distribution_support(summary, targets):
    """Check a finite, explicit set, not an entire column inferred from a top-k sample.

    The caller has requested one column with WHERE column IN targets. Counts
    include all matched records. A hidden bucket or unknown value isn't negative
    evidence. Reject incompatible shapes even if the counts appear to agree.
    """
    common = summary.get("common", [])
    if not (targets and len(set(targets)) == len(targets) and len(common) == summary.get("distinct")
            and summary.get("unknown") == 0):
        return
    found = set()
    total = 0
    for bucket, count in common:
        if (not isinstance(bucket, list) or len(bucket) != 1 or not isinstance(bucket[0], str)
                or bucket[0] not in targets or bucket[0] in found or type(count) is not int or count <= 0):
            return
        found.add(bucket[0])
        total += count
    if total == summary.get("matched") and type(summary.get("excluded")) is int and summary["excluded"] >= 0:
        return found


def coverage_feedback(trial):
    """Report the limited consequence of this particular trial, never a policy conclusion."""
    feedback = trial.get("feedback") or {}
    errors = [(r.get("issue") or {}).get("code") for r in feedback.get("results", ())]
    proofs = [r.get("proof") or (r.get("issue") or {}).get("proof", {}) for r in feedback.get("results", ())]
    external = [d.get("external") for d in proofs]
    checks = [digest(d["checks"]) for d in proofs if d.get("checks")]
    return dict(**({"checks": checks} if checks else {}), binding=trial.get("binding"), period=feedback.get("period"),
                issues=[e for e in errors if e], external=[digest(e) for e in external if e],
                comparisons=[c["status"] for c in feedback.get("comparisons", ()) if "status" in c])
