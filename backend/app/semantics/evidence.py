"""Evidence at a decision boundary. A successful calculation alone is never independent proof."""
from __future__ import annotations

from typing import Literal

Purpose = Literal["answer", "diagnosis", "replay", "alert", "trial", "publication"]

_LABELS = {
    "needs_confirmation": "待确认业务条件",
    "unavailable": "数据不足，无法判断",
    "blocked": "核验未通过",
    "observed": "仅供观察",
    "sourced": "已记录取数依据",
    "verified": "已独立核验",
}


def assess(purpose: Purpose, *, calculated: bool, traceable: bool = False, independent: bool = False,
           blocked: bool = False, uncertain: bool = False, complete: bool = True, simulated: bool = False) -> dict:
    """Report what the evidence supports, independently of account or delivery permission."""
    if blocked:
        status = "blocked"
    elif uncertain or (calculated and not complete):
        status = "needs_confirmation"
    elif not calculated:
        status = "unavailable"
    elif independent and traceable:
        status = "verified"
    elif traceable:
        status = "sourced"
    else:
        status = "observed"
    verified = status == "verified"
    usable = status in {"verified", "sourced", "observed"}
    return dict(purpose=purpose, status=status, label=_LABELS[status], calculated=calculated,
                traceable=traceable, independently_verified=verified, complete=complete, simulated=simulated,
                may_observe=usable, may_alert=verified and purpose == "alert" and not simulated,
                may_activate=usable and purpose == "replay" and not simulated,
                may_publish=verified and purpose in ("trial", "publication") and not simulated)


def alert_evidence(trust_level: str) -> dict:
    verified = trust_level == "verified_trusted"
    return assess("alert", calculated=verified or trust_level == "unverified_observational",
                  traceable=verified, independent=verified, blocked=trust_level.startswith("blocked"))


def answer_evidence(*, snapshots: int, report: bool, review, executed: bool, pending=False) -> dict:
    """A query snapshot or a report reference supports tracing, not a second computation."""
    severity = (review or {}).get("severity")
    decision = assess("answer", calculated=executed, traceable=bool(snapshots or report),
                      blocked=severity == "broken", uncertain=pending or severity == "degraded")
    decision.update(snapshots=snapshots, has_report_references=report)
    return decision
