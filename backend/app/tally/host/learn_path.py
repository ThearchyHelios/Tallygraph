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
    external = [r.get("proof", {}).get("external") or (r.get("issue") or {}).get("proof", {}).get("external")
                for r in feedback.get("results", ())]
    return dict(binding=trial.get("binding"), period=feedback.get("period"),
                issues=[e for e in errors if e], external=[digest(e) for e in external if e],
                comparisons=[c["status"] for c in feedback.get("comparisons", ()) if "status" in c])
