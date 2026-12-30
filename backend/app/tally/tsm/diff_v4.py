"""Pure three-way amendment preview. No publication or mutation of release snapshots."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..contracts import Json
from ..v2_contracts import (
    KnowledgeDiffChange,
    KnowledgeDiffPreview,
    ModelingAmendmentProposal,
    compute_knowledge_diff_digest,
)
from ..v2_contracts.phase4_investigation import _json_equal, _validate_json_value

_MISSING = object()


def _apply_patch(base: Any, patch: Any) -> Any:
    """JSON merge patch. Missing keys inherit, null deletes, arrays replace atomically."""
    if not isinstance(patch, dict):
        return patch
    proposed = dict(base) if isinstance(base, dict) else {}
    for key, value in patch.items():
        if value is None:
            proposed.pop(key, None)
        else:
            proposed[key] = _apply_patch(proposed.get(key, _MISSING), value)
    return proposed


def _segment(key: str) -> str:
    # Dots can occur inside definition IDs. Keep paths distinct after wire trimming.
    if not key or key != key.strip():
        raise ValueError("Definition keys must be nonempty and trimmed.")
    if key == "$":
        return r"\$"  # $ denotes the root object for changes involving null.
    return key.replace("\\", "\\\\").replace(".", "\\.")


def compute_three_way_diff(
    base_definition: Json, local_definition: Json, proposed_patch: Json,
) -> tuple[list[KnowledgeDiffChange], list[str]]:
    """Compare the proposed revision to its base, retaining unrelated local overrides.

    Descend only through corresponding objects. Replacing/removing an entire object
    conflicts with local edits inside it. The wire contract uses None for absence.
    """
    for name, obj in (("base", base_definition), ("local", local_definition), ("patch", proposed_patch)):
        if not isinstance(obj, dict):
            raise ValueError(f"{name} must be a JSON object.")
        _validate_json_value(obj, name)
    proposed_definition = _apply_patch(base_definition, proposed_patch)
    changes: list[KnowledgeDiffChange] = []
    preserved: list[str] = []

    def emit(path: str, base: Any, local: Any, proposed: Any) -> None:
        local_changed = not _json_equal(local, base)
        if _json_equal(proposed, base):
            if local_changed:
                preserved.append(path)
            return
        reason = None
        if local_changed and not _json_equal(local, proposed):
            kind = "conflict"
            reason = "本地例外和提案对同一路径作出不同修改，须由建模负责人裁决。"
        elif base is _MISSING:
            kind = "added"
        elif proposed is _MISSING:
            kind = "removed"
        else:
            kind = "modified"
        b, l, p = (None if v is _MISSING else deepcopy(v) for v in (base, local, proposed))
        changes.append(KnowledgeDiffChange(path=path, change_kind=kind, base_value=b, local_value=l,
                                           proposed_value=p, conflict_reason=reason))

    def visit(path: str, base: Json, local: Json, proposed: Json) -> None:
        null_keys = []
        for key in sorted(base.keys() | local.keys() | proposed.keys()):
            child = f"{path}.{_segment(key)}" if path else _segment(key)
            b, l, p = (obj.get(key, _MISSING) for obj in (base, local, proposed))
            if isinstance(b, dict) and isinstance(l, dict) and isinstance(p, dict):
                visit(child, b, l, p)
            elif any(v is None for v in (b, l, p)) and not _json_equal(b, p):
                null_keys.append(key)
            else:
                emit(child, b, l, p)
        if null_keys:
            # None at a wire leaf means "missing". Project the ambiguous keys
            # onto their enclosing object so {"x": null} remains distinct from
            # {}, without dragging unrelated local edits into the comparison.
            # A sibling already at its proposed value must not make another
            # outstanding deletion look like a competing local edit.
            outstanding = [k for k in null_keys
                           if not _json_equal(local.get(k, _MISSING), proposed.get(k, _MISSING))]
            projected = outstanding or null_keys
            parts = [{key: obj[key] for key in projected if key in obj} for obj in (base, local, proposed)]
            emit(path or "$", *parts)

    visit("", base_definition, local_definition, proposed_definition)
    return sorted(changes, key=lambda c: c.path), sorted(preserved)


def preview_amendment_impact(
    *,
    preview_id: str,
    base_release_id: str,
    local_release_id: str,
    base_definition: Json,
    local_definition: Json,
    proposal: ModelingAmendmentProposal,
    dependent_release_ids: list[str],
    dependent_record_ids: list[str],
    unaffected_record_ids: list[str],
) -> KnowledgeDiffPreview:
    """Preview only supplied dependencies. A known dependency takes precedence over preservation."""
    proposal = ModelingAmendmentProposal.model_validate(proposal.model_dump())
    changes, preserved = compute_three_way_diff(base_definition, local_definition, proposal.proposed_patch)
    impacted = any(not _json_equal(c.local_value, c.proposed_value) for c in changes)
    invalidated = set(dependent_record_ids) if impacted else set()
    fields = dict(
        preview_id=preview_id,
        base_release_id=base_release_id,
        local_release_id=local_release_id,
        proposal_id=proposal.proposal_id,
        changes=changes,
        invalidated_release_ids=sorted(set(dependent_release_ids)) if impacted else [],
        invalidated_record_ids=sorted(invalidated),
        preserved_record_ids=sorted((set(unaffected_record_ids) | set(dependent_record_ids)) - invalidated),
        local_exceptions_preserved=preserved,
    )
    return KnowledgeDiffPreview(
        **fields,
        has_conflicts=any(c.change_kind == "conflict" for c in changes),
        diff_digest=compute_knowledge_diff_digest(**fields),
    )
