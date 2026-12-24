"""Resolve authorized check, publication and draft rules on the server."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Keep existing integrations using the watch helpers on the same published rules.
from app.semantics.publication import calendar_defaults as calendar_defaults
from app.semantics.publication import published_context as published_watch_context


_THRESHOLD_FIELDS = {
    "op", "threshold", "value", "lower", "upper", "recover_value",
    "z_threshold", "require_both_delta_and_z",
    "drop_pct", "rise_pct", "recover_pct", "drop_pp", "rise_pp", "recover_pp",
    "threshold_delta", "recover_abs",
}


def _merge_rule(defaults: Mapping[str, Any], edits: Mapping[str, Any]) -> dict[str, Any]:
    # A form replaces the comparison as a unit. Partial API updates to unrelated
    # settings must not reset thresholds, event bindings or the calendar.
    whole_form = {"direction", "change_unit", "consecutive", "recover_periods"} <= edits.keys()
    changed_unit = "change_unit" in edits and edits["change_unit"] != defaults.get("change_unit")
    result = dict(defaults)
    if whole_form or changed_unit or ("op" in edits and edits.get("op") != defaults.get("op")):
        for key in _THRESHOLD_FIELDS:
            result.pop(key, None)
    if whole_form:
        result.pop("event_window_lag_periods", None)
    result.update(edits)
    if result.get("event_window_lag_periods") in (None, ""):
        result.pop("event_window_lag_periods", None)
    return result


def merge_watch_config(defaults: Mapping[str, Any], edits: Mapping[str, Any]) -> dict[str, Any]:
    """The form edits thresholds independently from date policy. Keep both."""
    if (defaults.get("metric_key") and edits.get("metric_key")
            and edits["metric_key"] != defaults["metric_key"]):
        # A different metric starts its own source, scope and calendar policy.
        defaults = {k: v for k, v in defaults.items() if k in {"schedule", "budget", "notifications"}}
    merged = {**defaults, **edits}
    # A local edit to a time or a limit must not silently restore the other
    # fields to system defaults. Scope and recipients are replaced as a unit.
    # Older drafts stored an empty placeholder even when the saved version
    # had an approved roster. Only an explicit edit can request a replacement.
    saved_target = defaults.get("monitoring_target")
    if ("monitoring_target" not in edits and isinstance(saved_target, Mapping)
            and saved_target.get("object_snapshot") == []
            and saved_target.get("new_object_policy") == "require_approval"):
        merged["monitoring_target"] = {k: v for k, v in saved_target.items() if k != "object_snapshot"}
    for name in ("baseline", "budget", "schedule"):
        patch, current = edits.get(name), defaults.get(name)
        if not patch or not isinstance(patch, Mapping) or not isinstance(current, Mapping):
            continue
        if name == "baseline" and "kind" in patch and patch["kind"] != current.get("kind"):
            continue
        merged[name] = {**current, **patch}
    if defaults.get("rule") or edits.get("rule"):
        merged["rule"] = _merge_rule(defaults.get("rule") or {}, edits.get("rule") or {})
    if defaults.get("calendar_tags"):
        merged["calendar_tags"] = {**defaults["calendar_tags"], **(edits.get("calendar_tags") or {})}
    if defaults.get("reconcile_spec") and not edits.get("reconcile_spec"):
        merged["reconcile_spec"] = dict(defaults["reconcile_spec"])
    return merged


def from_check(report: Mapping[str, Any], edits: Mapping[str, Any]) -> dict[str, Any]:
    context = report.get("verification_context") or {}
    defaults = {
        "metric_key": report["metric_key"], "scope": report.get("scope") or {},
        "grain": report.get("time_grain") or "day",
        "timezone": context.get("timezone") or report.get("timezone") or "Asia/Shanghai",
        "calendar_ref": context.get("calendar_ref") or "",
        "calendar_tags": context.get("calendar_tags") or {},
        "rule": context.get("calendar_rule") or {},
        "require_verified_trust": bool(context.get("require_verified_trust")),
    }
    merged = merge_watch_config(defaults, edits)
    # Never let a client-supplied spec override the run's verification policy.
    merged.pop("reconcile_spec", None)
    if (context.get("reconcile_spec") or {}).get("fact_table"):
        merged["reconcile_spec"] = dict(context["reconcile_spec"])
    return merged
