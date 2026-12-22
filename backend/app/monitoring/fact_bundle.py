"""Immutable inputs for monitoring decisions. A local query alias is never a locator.

Publish the diagnosis report last. An interrupted seal can leave unreferenced
inputs, but readers only follow references from a finished diagnosis report.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.artifact_store import canonical_json, content_hash, load_bounded_local, put_json
from app.data.engine import masked_columns
from app.data.rls import rls_cache_tag
from app.data.semantic_metrics import get_metric
from app.db.models import Artifact, DataSource
from app.monitoring.snapshot_signals import event_stage, report_signals
from app.monitoring.source_identity import source_revision

SCHEMA = "monitoring.evidence.v1"
MAX_BYTES = 16 * 1024 * 1024
DIMENSIONS = ("metric_key", "metric_version", "definition_hash", "scope",
              "base_period", "target_period", "time_grain", "timezone", "unit")
UNITS = {"%": "percent", "百分比": "percent", "个百分点": "pp", "百分点": "pp"}
TOLERANCE = Decimal("0.01")


class EvidenceUnavailable(ValueError):
    def __init__(self):
        super().__init__("本次检查的证据不完整，无法逐条核验。")


def _digest(value):
    return content_hash(canonical_json(value))


def _verification(report):
    sheet = report["check_sheet"]
    if not sheet.get("attribution_allowed") or report["status"] == "blocked_by_data_quality":
        return "blocked"
    if (not report.get("base_period") or report["base_period"] == report.get("target_period")
            or report.get("base_value") is None or report.get("target_value") is None):
        return "no_baseline"
    if sheet["status"] != "verified" or not report.get("independently_verified"):
        return "observation_only"
    return "verified"


def _coverage(report):
    events = [e for e in report["conclusions"]["evidenced_associations"] if e.get("kind") == "enriched_event"]
    if any(row.get("kind") == "unauthorized_upstream" for row in report["conclusions"]["pending_verification"]):
        return "events_restricted"
    summary = {"event_count": len(events), "incomplete_trace_count": sum(
        bool(e.get("trace_degraded")) or not all(e.get(k) for k in ("rule_version", "event_window", "full_object_label"))
        for e in events
    )}
    return next(flag for flag in report_signals(report, summary) if flag.startswith("events_"))


def _inputs(report):
    return {
        "periods": report["check_sheet"]["periods"],
        "reconciliation": report.get("reconciliation"),
        "quality": report["check_sheet"]["status"],
        "verification": _verification(report),
        "readings": {k: report.get(k) for k in ("base_value", "target_value", "delta")},
        "factors": report["factor_decomposition"],
        "dimensions": report["dimension_breakdowns"],
        "events": report["conclusions"]["evidenced_associations"],
        "coverage": _coverage(report),
        "windows": event_stage(report).get("event_evidence_completeness") or [],
    }


def _decimal(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise EvidenceUnavailable
    return result


def build_facts(inputs: dict, ctx: dict, evidence_id: str, queries: dict) -> dict:
    """Project only closed, traceable decompositions. No cross-axis addition."""
    facts: dict[str, dict] = {}
    state = inputs["verification"]
    unit = ctx["unit"] or "number"
    delta_unit = "pp" if UNITS.get(unit, unit) == "percent" else unit

    def ref(*path, artifact=evidence_id, kind="monitoring_evidence"):
        return {"run_id": ctx["source_run_id"], "revision": ctx["report_revision"],
                "artifact": artifact, "kind": kind, "path": list(path)}

    def add(fid, kind, value, measure, op, paths, *, subject=None, axis=None, aliases=(), **details):
        if value is None or any(a not in queries for a in aliases):
            return
        links = [ref("inputs", *p) for p in paths]
        links.extend(ref("rows", artifact=queries[a], kind="query_snapshot") for a in aliases)
        qty = measure not in ("status", "event")
        facts[fid] = {
            "fact_id": fid, "kind": kind, "subject": subject or ctx["metric_key"],
            "object_path": {"scope": ctx["scope"], "axis": axis, "member": subject},
            "value": str(_decimal(value)) if qty else value,
            "unit": UNITS.get(measure, measure), "operator": op,
            "precision": "stored_4dp" if qty else None, "verification": state,
            "evidence_refs": links, **details,
        }

    add("quality", "quality", inputs["quality"], "status", "quality.v1", [["quality"]])
    windows = inputs["windows"]
    aliases = list(dict.fromkeys(alias for w in windows for alias in w.get("query_refs", [])))
    coverage = inputs["coverage"]
    if coverage in ("events_no_hits", "events_observed") and (
        not aliases or any(a not in queries for a in aliases)
    ):
        coverage = "events_unknown"
    add("coverage", "coverage", coverage, "status", "windows.v1", [["coverage"], ["windows"]],
        aliases=[a for a in aliases if a in queries])
    if state == "blocked":
        return facts
    periods = inputs["periods"]
    for i, role in enumerate(("base", "target")):
        key = role + "_value"
        value = inputs["readings"][key]
        if (i >= len(periods) or periods[i].get("period") != ctx[role + "_period"]
                or periods[i].get("primary_value_raw") is None or value is None
                or abs(_decimal(periods[i]["primary_value_raw"]) - _decimal(value)) > Decimal("0.0001")):
            continue
        paths = [["readings", key], ["periods", i]]
        if (inputs["reconciliation"] or {}).get(role):
            paths.append(["reconciliation", role])
        add(role, "observation", value, unit, "period.v1", paths, period=ctx[role + "_period"])
    if not {"base", "target"} <= facts.keys() or state == "no_baseline":
        return facts
    change = _decimal(facts["target"]["value"]) - _decimal(facts["base"]["value"])
    delta = inputs["readings"]["delta"]
    if delta is None or abs(change - _decimal(delta)) > Decimal("0.0001"):
        return facts
    add("delta", "delta", delta, delta_unit, "difference.v1", [["readings", "delta"], ["periods"]])
    if state != "verified":
        return facts

    def group(data, prefix, root, axis, label, op, entries):
        if not data.get("closure_verified") or data.get("unauthorized_skipped") or not entries:
            return
        if any(row.get("contribution") is None for _, _, _, row in entries):
            return
        gap = _decimal(delta) - sum(_decimal(row["contribution"]) for _, _, _, row in entries)
        if abs(gap) > TOLERANCE:
            return
        complete = not (data.get("truncated") or data.get("others") or data.get("unallocated_deduction"))
        for i, (path, kind, subject, row) in enumerate(entries):
            amount = _decimal(row["contribution"])
            add(f"{prefix}.{i}", kind, amount, delta_unit, op, [root + path, ["periods"]],
                subject=subject, axis=axis, group=prefix, label=label,
                display_name=row.get("metric_name") or subject, complete=complete, offset=amount * change < 0,
                basis=row.get("basis"), direction="down" if amount < 0 else "up" if amount > 0 else "flat")
        add(prefix + ".residual", "residual", gap, delta_unit, "closure.v1", [root, ["readings", "delta"]],
            axis=axis, group=prefix, tolerance=str(TOLERANCE))

    factors = inputs["factors"]
    group(factors, "factor", ["factors"], "metric", "构成因子",
          str(factors.get("formula_mode")) + ".v1",
          [(["factors", i], "factor", row["metric_key"], row) for i, row in enumerate(factors.get("factors") or [])])
    for n, dim in enumerate(inputs["dimensions"]):
        entries = [(["top_items", i], "slice", row["slice"], row) for i, row in enumerate(dim.get("top_items") or [])]
        for key, name in (("others", "其余合计"), ("unallocated_deduction", "未分配扣减")):
            if dim.get(key):
                entries.append(([key], key, name, dim[key]))
        group(dim, f"dimension.{n}", ["dimensions", n], dim["dimension_key"], dim["dimension_label"],
              "symmetric_ratio.v1" if any(row.get("basis") for _, _, _, row in entries) else "additive.v1",
              entries)

    for i, row in enumerate(inputs["events"]):
        if (row.get("kind") != "enriched_event" or row.get("trace_degraded") or not row.get("rule_version")
                or not row.get("event_window") or not row.get("full_object_scope")):
            continue
        refs = [a for a in row.get("evidence_refs", []) if a.startswith("Q")]
        if refs:
            add(f"event.{i}", "event", row["event_type"], "event", "window.v1", [["events", i]],
                aliases=refs, subject=row["event_type"], axis="event", period=row["business_period"],
                event_scope=row["full_object_scope"], window=row["event_window"], rule_version=row["rule_version"])
    return facts


async def seal_facts(session, report, *, tool_context, gate, actor, as_of_utc, budget, principal, reference_source=None):
    vc = report["verification_context"]
    run_id = report["diagnosis_run_id"]
    sources = {vc["source_id"], *tool_context.query_source_ids.values()}
    if reference_source:
        sources.add(reference_source.id)
    children = {}
    for row in report["factor_decomposition"].get("factors") or []:
        metric = await get_metric(session, row["metric_key"])
        children[metric.key] = {"source_id": metric.source_id, "version": metric.version}
        sources.add(metric.source_id)
    policies = {}
    for sid in sources:
        source = await session.get(DataSource, sid)
        if source is None:
            raise EvidenceUnavailable
        policies[sid] = {
            "rls": rls_cache_tag(source, principal), "masked": sorted(masked_columns(source.options)),
            "connection_revision": source_revision(source), "snapshot_revision": source.current_snapshot_id,
        }
    inputs = _inputs(report)
    context = {
        **{key: report.get(key) for key in DIMENSIONS},
        "source_run_id": run_id, "report_revision": 1, "verification": inputs["verification"],
        "source_id": vc["source_id"], "source_ids": sorted(sources), "factors": children,
        "source_policies": policies,
        "workspace_id": vc["published_workspace_id"],
        "boundary_id": _digest([vc["published_workspace_id"], vc["source_id"]]),
        "watch_id": gate.get("watch_id"), "observation_id": gate.get("observation_id"),
        "watch_version": gate.get("watch_version"), "actor_ref": actor,
        "watch_actor_id": getattr(principal, "user_id", None) if gate.get("watch_id") else None,
        "permission_basis": "restricted" if report["restricted"] else "builder",
        "calendar_revision": _digest([vc.get(k) for k in ("calendar_ref", "calendar_rule", "calendar_tags")]),
        "as_of_utc": as_of_utc, "as_of_date": vc["as_of_date"], "data_revision": None,
        "budget": budget, "policy_version": SCHEMA, "verification_basis": report["check_sheet"]["verification_basis"],
    }
    queries = {alias: e["artifact"] for alias, e in tool_context.evidence_catalog.items()
               if e.get("kind") == "query" and e.get("artifact")}
    evidence = {"run_id": run_id, "revision": 1, "inputs": inputs, "queries": queries}
    evidence_id = await put_json(evidence, kind="monitoring_evidence", run_id=run_id, node_id="agent1")
    facts = build_facts(inputs, context, evidence_id, queries)
    bundle = {"context": context, "facts": facts, "evidence_id": evidence_id}
    artifact = await put_json(bundle, kind="monitoring_facts", run_id=run_id, node_id="agent1")
    report.update(report_revision=1, evidence_version=SCHEMA, evidence_status=inputs["verification"],
                  fact_bundle=artifact, report_complete=True)
    return bundle


async def _read(session, run_id, key, kind):
    if not isinstance(key, str) or len(key) != 64:
        raise EvidenceUnavailable
    owner = await session.get(Artifact, (key, run_id))
    if owner is None or owner.kind != kind:
        raise EvidenceUnavailable
    data = await asyncio.to_thread(load_bounded_local, key, max_bytes=MAX_BYTES)
    if not isinstance(data, dict):
        raise EvidenceUnavailable
    return data


async def resolve_facts(session: AsyncSession, report: dict, *, run_id: str) -> dict | None:
    """Caller checks authorization separately. Never query live data to repair old reports."""
    if not any(k in report for k in ("fact_bundle", "evidence_version", "report_revision")):
        return None
    try:
        if (report["evidence_version"] != SCHEMA or report.get("report_complete") is not True
                or run_id != report["diagnosis_run_id"] or report["report_revision"] != 1):
            raise EvidenceUnavailable
        bundle = await _read(session, run_id, report["fact_bundle"], "monitoring_facts")
        ctx = bundle["context"]
        if (ctx["source_run_id"] != run_id or ctx["report_revision"] != report["report_revision"]
                or any(report.get(k) != ctx[k] for k in DIMENSIONS)):
            raise EvidenceUnavailable
        raw = await _read(session, run_id, bundle["evidence_id"], "monitoring_evidence")
        if (raw["run_id"] != run_id or raw["revision"] != ctx["report_revision"]
                or _digest(raw["inputs"]) != _digest(_inputs(report))):
            raise EvidenceUnavailable
        queries = raw["queries"]
        expected = build_facts(raw["inputs"], ctx, bundle["evidence_id"], queries)
        if _digest(expected) != _digest(bundle["facts"]):
            raise EvidenceUnavailable
        for alias, key in queries.items():
            snap = await _read(session, run_id, key, "query_snapshot")
            if snap["alias"] != alias or not isinstance(snap["rows"], list):
                raise EvidenceUnavailable
        return bundle
    except (KeyError, IndexError, ValueError, TypeError, AttributeError, ArithmeticError, OSError, RecursionError):
        raise EvidenceUnavailable from None
