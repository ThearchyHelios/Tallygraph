"""Conditional, approved mechanism candidates. Matching never supplies evidence."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from ..v2_contracts import MechanismTemplate

# Approval and investigation provenance belong to the envelope. Reusable acquisition
# instructions may name a role or binding, but must not pin an individual member.
_ENTITY = r"(?:client|customer|tenant|entity|subject|member|account|record|user|object|instance)"
_ID = r"(?:id|key|name|value|number|code|uuid|guid)s?"
_SELECTOR = re.compile(rf"{_ENTITY}(?:{_ID})?$")
_EMBEDDED = re.compile(
    rf"(?<![a-z]){_ENTITY}(?:[ _-]?{_ID})?\s*(?:[=:：#]|[_-]?(?=\w*\d))"
    rf"|(?<![a-z]){_ENTITY}[ _-]?{_ID}\s+['\"]?[\w.-]+"
    r"|(?:客户|实体|租户|主体|成员|用户)(?:标识|编号|编码|id|id号)\s*[=:：#]?"
    r"|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b",
    re.IGNORECASE,
)


def _check_content(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = unicodedata.normalize("NFKC", key).casefold()
            compact = re.sub(r"[\W_]+", "", normalized)
            if compact in {"field", "column", "attribute", "dimension", "key"} and isinstance(item, str):
                compact = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", item).casefold())
            if _SELECTOR.search(compact) or compact in {"客户", "主体", "实体", "租户", "成员", "用户"}:
                raise ValueError("A mechanism template cannot include client entity selectors.")
            if compact in {"defaultconclusion", "neverdefaultconclusion", "sanitizednoclientfacts"}:
                raise ValueError("Acquisition instructions cannot set default conclusions or override approvals.")
            _check_content(key)
            _check_content(item)
    elif isinstance(value, list):
        for item in value:
            _check_content(item)
    elif isinstance(value, str) and _EMBEDDED.search(unicodedata.normalize("NFKC", value)):
        raise ValueError("A mechanism template cannot embed client entity IDs.")


class MechanismTemplateRegistry:
    """Keep approved templates by value, including when returning candidates to a caller."""

    def __init__(self, templates: Iterable[MechanismTemplate] = ()) -> None:
        self._templates: dict[str, MechanismTemplate] = {}
        for template in templates:
            self.register(template)

    def register(self, template: MechanismTemplate) -> MechanismTemplate:
        # Revalidate mutable models and model_copy(update=...) just like incoming wire data.
        checked = MechanismTemplate.model_validate(template.model_dump())
        for content in (
            checked.template_id, checked.name, checked.applicable_metric_kinds,
            checked.preconditions, checked.discriminating_predictions, checked.evidence_acquisition_spec,
            checked.failure_conditions, checked.counterexample_patterns,
        ):
            _check_content(content)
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
