"""Conditional, approved mechanism candidates. Matching never supplies evidence."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from ..v2_contracts import EvidencePrediction, HypothesisInstance, MechanismTemplate

# Acquisition is reusable metadata, never a literal predicate or source binding.
# New keys require an explicit instance-free vocabulary here.
_ACQUISITION = {
    "connector": {"log_probe", "metric_observation", "assurance_check", "control_reconcile", "definition_check"},
    "role": {"assigned", "support", "refute", "window", "response", "neutral"},
}
# Descriptive text cannot carry a second acquisition spec. Match an object
# opening even inside prose, a list, or an escaped string. A bare {slot} is
# still a placeholder, and prose such as "in a closed window" is not a list.
_OBJECT = re.compile(r"""\{(?:\s|\\[nrt])*(?:\}|\\*["'‘’“”]|[\w.-]+\s*:)""")
_FILTER = re.compile(
    r"""
    [\w"'`‘’“”»\])]\s*                 # end of a bare or delimited identifier
    (?:
        [!<>=~]?= | [<>]
        | \b(?:NOT\s+)?(?:
            IN\s*[\[("'‘’“”]
            | (?:I?LIKE|RLIKE|REGEXP)\s*["'‘’“”%]
            | BETWEEN\s+\S+\s+AND\b
        )
        | \bIS\s+(?:NOT\s+)?NULL\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)
_ENTITY = r"(?:client|customer|tenant|entity|subject|member|account|record|user|object|instance)"
_ID = r"(?:id|key|name|value|number|code|uuid|guid)s?"
# Quoting a key in JSON, SQL or prose does not make its value reusable.
_ASSIGNMENT = r"""(?:__\w+)?[\s"'`‘’“”«»\\\]]*[=:：#]"""
_EMBEDDED = re.compile(
    rf"(?<![a-z]){_ENTITY}(?:[ _-]?{_ID})?(?:{_ASSIGNMENT}|\s*[_-]?(?=\w*\d))"
    rf"|(?<![a-z]){_ENTITY}[ _-]?{_ID}\s+['\"]?[\w.-]+"
    r"|(?:客户|实体|租户|主体|成员|用户)(?:标识|编号|编码|id|id号)\s*[=:：#]?"
    r"|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b",
    re.IGNORECASE,
)


def _validated(template: MechanismTemplate) -> MechanismTemplate:
    # Revalidate mutable models and model_copy(update=...) just like incoming wire data.
    t = MechanismTemplate.model_validate(template.model_dump())
    for key, value in t.evidence_acquisition_spec.items():
        if key not in _ACQUISITION or not isinstance(value, str) or value not in _ACQUISITION[key]:
            raise ValueError("Unsupported acquisition metadata. Templates cannot contain instance selectors.")
    text = (t.template_id, t.name, *t.applicable_metric_kinds, *t.preconditions,
            *t.discriminating_predictions, *t.failure_conditions, *t.counterexample_patterns)
    for value in text:
        normalized = unicodedata.normalize("NFKC", value)
        if _OBJECT.search(normalized) or _FILTER.search(normalized) or _EMBEDDED.search(normalized):
            raise ValueError("Mechanism templates cannot embed objects, filter predicates or client entity IDs.")
    return t


class MechanismTemplateRegistry:
    """Keep approved templates by value, including when returning candidates to a caller."""

    def __init__(self, templates: Iterable[MechanismTemplate] = ()) -> None:
        self._templates: dict[str, MechanismTemplate] = {}
        for template in templates:
            self.register(template)

    def register(self, template: MechanismTemplate) -> MechanismTemplate:
        checked = _validated(template)
        if checked.template_id in self._templates:
            raise ValueError("Duplicate mechanism template ID.")
        self._templates[checked.template_id] = checked.model_copy(deep=True)
        return checked

    def list_templates(self) -> list[MechanismTemplate]:
        return [self._templates[k].model_copy(deep=True) for k in sorted(self._templates)]

    def match_templates(
        self, metric_kind: str, active_preconditions: Iterable[str],
    ) -> list[MechanismTemplate]:
        """Rank matching metadata by specificity, with a stable ID tie break."""
        if isinstance(active_preconditions, str):
            raise ValueError("Pass a collection of explicit preconditions.")
        active = set(active_preconditions)
        matches = [
            t for t in self._templates.values()
            if metric_kind in t.applicable_metric_kinds and set(t.preconditions) <= active
        ]
        matches.sort(key=lambda t: (-len(set(t.preconditions)), t.template_id))
        return [t.model_copy(deep=True) for t in matches]


def match_templates(
    metric_kind: str, active_preconditions: Iterable[str], *, templates: Iterable[MechanismTemplate],
) -> list[MechanismTemplate]:
    """Return candidate ranking metadata without instantiating or supporting a hypothesis."""
    return MechanismTemplateRegistry(templates).match_templates(metric_kind, active_preconditions)


def draft_hypothesis_from_template(
    template: MechanismTemplate, *, metric_kind: str, active_preconditions: Iterable[str],
    hypothesis_id: str, subject: str, metric_release_id: str, proposition: str,
    predictions: list[EvidencePrediction], label: str | None = None,
) -> HypothesisInstance:
    """Bind a matched template to caller-supplied, unobserved predictions for this case."""
    matches = match_templates(metric_kind, active_preconditions, templates=[template])
    if not matches:
        raise ValueError("The metric and every template precondition must match explicitly.")
    approved = matches[0]
    if any(p.direction != "unobserved" or p.support_refs or p.refute_refs or p.coverage_proof for p in predictions):
        raise ValueError("A new mechanism draft cannot inherit evidence or prior conclusions.")
    return HypothesisInstance(
        hypothesis_id=hypothesis_id, label=approved.name if label is None else label, proposition=proposition,
        subject=subject, metric_release_id=metric_release_id, required_prerequisites=approved.preconditions,
        origin="mechanism_template", mechanism_template_id=approved.template_id, status="active",
        predictions=[EvidencePrediction.model_validate(p.wire()) for p in predictions],
    )
