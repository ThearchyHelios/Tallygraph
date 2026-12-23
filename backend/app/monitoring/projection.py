"""Read-time permission, provenance and validity checks shared by all monitoring views."""
from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import select

from app.api import deps
from app.core.artifact_store import canonical_json, content_hash, load_bounded_local
from app.core.coded import CodedHTTPException
from app.data.engine import masked_columns
from app.data.entities import list_entities
from app.data.rls import rls_cache_tag
from app.data.semantic_metrics import MetricNotFound, authorized_metric_source_ids, get_metric
from app.db.models import Artifact, DataSource, Run
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent, MetricObservation, MetricWatch
from app.monitoring.check_sheet import sanitize_report_for_restricted
from app.monitoring.claim_policy import catalog, rejection
from app.monitoring.fact_bundle import EvidenceUnavailable, MAX_BYTES, resolve_facts
from app.monitoring.incident_timing import incident_timing
from app.monitoring.quality import snapshot_metric_definition
from app.monitoring.watch_access import visible_watch as visible_watch


def _denied():
    return CodedHTTPException(403, "当前没有权限查看该检查或其依据。", "run_forbidden")


def _missing():
    return CodedHTTPException(503, "检查依据不完整，请恢复原始工件或重新检查。", "evidence_unavailable")


def restricted(principal):
    return principal.mode != "off" and not principal.at_least("builder")


async def visible_metric_keys(session, principal):
    if not restricted(principal):
        return None
    allowed = await authorized_metric_source_ids(session, principal)
    return list(await session.scalars(select(SemanticMetric.key).join(
        DataSource, DataSource.id == SemanticMetric.source_id
    ).where(SemanticMetric.source_id.in_(allowed), DataSource.enabled.is_(True))))


async def _latest(session, run_id):
    return await session.scalar(select(Artifact.id).where(
        Artifact.run_id == run_id, Artifact.kind == "diagnosis_report"
    ).order_by(Artifact.created_at.desc(), Artifact.id.desc()).limit(1))


async def _load(key):
    try:
        doc = await asyncio.to_thread(load_bounded_local, key, max_bytes=MAX_BYTES)
        if isinstance(doc, dict):
            return doc
    except (OSError, ValueError, RecursionError):
        pass
    raise _missing()


async def _authorize_sources(session, principal, report, context):
    from app.monitoring.source_identity import source_revision, watch_actor_allowed

    try:
        metric = await get_metric(session, report["metric_key"])
    except (MetricNotFound, KeyError):
        raise _denied() from None
    primary = (report.get("verification_context") or {}).get("source_id", metric.source_id)
    if primary != metric.source_id or context.get("source_id", primary) != primary:
        raise _denied()
    if context and context.get("workspace_id") != (metric.owner_workspace_id or None):
        raise _denied()
    ids = set(context.get("source_ids") or [primary])
    if primary not in ids or (restricted(principal) and not ids <= await authorized_metric_source_ids(session, principal)):
        raise _denied()
    sources = list(await session.scalars(select(DataSource).where(DataSource.id.in_(ids))
                                       .execution_options(populate_existing=True)))
    if len(sources) != len(ids):
        raise _denied()
    for source in sources:
        saved = (context.get("source_policies") or {}).get(source.id, {})
        if (not source.enabled or (context and source_revision(source) != saved.get("connection_revision"))
                or rls_cache_tag(source, principal) != saved.get("rls", "")
                or sorted(masked_columns(source.options)) != saved.get("masked", [])):
            raise _denied()
    if not await watch_actor_allowed(session, context, sources):
        raise _denied()
    return metric


async def run_sources_readable(session, run_id, principal):
    """Generic Run and artifact endpoints must not bypass the monitoring source check."""
    key = await _latest(session, run_id)
    if key is None:
        return True
    try:
        report = await _load(key)
        bundle = await resolve_facts(session, report, run_id=run_id)
        await _authorize_sources(session, principal, report, bundle["context"] if bundle else {})
        return True
    except (EvidenceUnavailable, CodedHTTPException, KeyError):
        return False


async def _current_status(session, run_id, metric, ctx):
    if not ctx:
        return "legacy"
    # An upload may publish a new data snapshot without changing its connection.
    # The sealed report remains historical, but may no longer drive new actions.
    for sid, policy in ctx["source_policies"].items():
        current = await session.get(DataSource, sid, populate_existing=True)
        if not current or current.current_snapshot_id != policy.get("snapshot_revision"):
            return "source_snapshot_changed"
    live = snapshot_metric_definition(metric, entities=await list_entities(session), timezone_name=ctx["timezone"])
    if (live.definition_hash != ctx["definition_hash"] or live.metric_version != ctx["metric_version"]
            or metric.status != "enabled"):
        return "definition_changed"
    for key, saved in ctx.get("factors", {}).items():
        try:
            child = await get_metric(session, key)
        except MetricNotFound:
            return "factor_changed"
        if child.source_id != saved["source_id"] or child.version != saved["version"] or child.status != "enabled":
            return "factor_changed"
    if oid := ctx.get("observation_id"):
        obs = await session.get(MetricObservation, oid, populate_existing=True)
        watch = await session.get(MetricWatch, ctx["watch_id"], populate_existing=True)
        if (not obs or not watch or obs.is_superseded or obs.is_replay or obs.diagnosis_run_id != run_id
                or obs.watch_id != watch.id or obs.version != ctx["watch_version"]
                or watch.active_version != obs.version or watch.state == "archived"):
            return "observation_replaced"
    return "current"


async def _review(session, run_id, ctx):
    if not ctx.get("observation_id"):
        return None
    inc = await session.scalar(select(MetricIncident).where(
        MetricIncident.latest_diagnosis_run_id == run_id,
        MetricIncident.watch_id == ctx["watch_id"], MetricIncident.watch_version == ctx["watch_version"],
        MetricIncident.state != "retracted",
    ))
    if not inc:
        return None
    result = {"incident_id": inc.id, "resolution": inc.resolution_state, "metric_recovered": inc.metric_recovered}
    event = await session.scalar(select(MetricIncidentEvent).where(
        MetricIncidentEvent.incident_id == inc.id,
        MetricIncidentEvent.action.in_(("confirm", "reject", "reopen")),
    ).order_by(MetricIncidentEvent.created_at.desc(), MetricIncidentEvent.id.desc()).limit(1))
    if (event and event.action == "confirm" and event.actor and event.evidence_refs and event.diagnosis_run_id == run_id
            and event.observation_id == ctx["observation_id"] and inc.resolution_state == "confirmed"
            and event.meta.get("root_cause_note")):
        result["confirmed_reason"] = {
            "kind": "confirmed_reason", "actor": event.actor, "recorded_at": event.created_at.isoformat(),
            "reason": event.meta["root_cause_note"], "scope": ctx["scope"], "event_id": event.id,
            "evidence_refs": event.evidence_refs, "run_id": run_id, "revision": ctx["report_revision"],
        }
    return result


async def resolve_report(session, *, run_id: str, principal, current=False, revision=None):
    run = await session.get(Run, run_id)
    if not run:
        raise CodedHTTPException(404, "找不到对应运行。", "run_not_found")
    if principal.mode != "off" and not await deps.can_read_run(principal, run):
        raise _denied()
    key = await _latest(session, run_id)
    if key is None:
        raise CodedHTTPException(404, "未找到已完成的报告。", "artifact_not_found")
    report = await _load(key)
    if report.get("diagnosis_run_id") != run_id:
        raise _missing()
    if revision is not None and revision != report.get("report_revision", 1):
        raise CodedHTTPException(409, "该报告修订不存在，请重新选择。", "revision_conflict")
    try:
        bundle = await resolve_facts(session, report, run_id=run_id)
    except EvidenceUnavailable:
        raise _missing() from None
    ctx = bundle["context"] if bundle else {}
    metric = await _authorize_sources(session, principal, report, ctx)
    reason = await _current_status(session, run_id, metric, ctx)
    if current and reason != "current":
        raise CodedHTTPException(409, "来源已变更或缺少逐项证据，请重新检查。", "source_superseded")
    report["supersession"] = {"current": reason == "current", "reason": reason}
    report["report_artifact"] = key
    if bundle:
        expected = catalog(report, bundle)
        claims = report.get("verified_claims") or []
        if (sorted(c["claim_id"] for c in expected) != sorted(c.get("claim_id", "") for c in claims)
                or any(rejection(c, expected) for c in claims)
                or report.get("presentation_hash") != content_hash(canonical_json([claims, report["summary_markdown"]]))):
            raise _missing()
        report["limitations"] = [p["claim"] for p in report["conclusions"]["pending_verification"] if p.get("claim")]
        if reason == "current":
            report["field_review"] = await _review(session, run_id, ctx)
    else:
        # Keep the original artifact for authorized re-evaluation. In historical
        # views no duplicated prose, observations or cards can certify themselves.
        report = {k: report.get(k) for k in (
            "diagnosis_run_id", "metric_key", "metric_name", "metric_version", "scope", "scope_label",
            "unit", "timezone", "time_grain", "base_period", "target_period", "supersession",
        )}
        note = "历史报告未逐条核验。请重新检查后使用量化结论。"
        report.update(
            ok=True, status="historical", verdict="unverified", evidence_status="legacy",
            summary_markdown=note, limitations=[note], verified_claims=[], independently_verified=False,
            trust_level="unverified_observational", base_value=None, target_value=None, delta=None,
            manifest_hash="", definition_hash="", evidence_refs=[], fact_card={},
            narrative_guard_violations=[], historical_review_references=[], investigation=None,
            conclusions={"verified_facts": [], "quantified_contributions": [], "evidenced_associations": [],
                         "pending_verification": [{"claim": note, "action": "重新检查"}]},
        )
    if report.get("evidence_status") in ("legacy", "observation_only", "no_baseline"):
        report["dimension_breakdowns"] = []
        report["factor_decomposition"] = {"performed": False, "status": "not_verified", "factors": []}
        # Retain the observed baseline for chat consumers without exposing
        # unverified decomposition, raw query tables or nested narratives.
        tree = report.get("attribution_tree")
        if isinstance(tree, dict) and report.get("evidence_status") == "observation_only":
            report["attribution_tree"] = {
                **{k: tree.get(k) for k in ("metric_key", "alias", "used_unconfirmed_topology", "scope_filters",
                                           "attribution_run_id", "verdict", "summary_markdown")},
                **{k: report.get(k) for k in ("metric_name", "unit", "base_period", "target_period",
                                             "time_grain", "evidence_status")},
                "stages": {"l0_gate": (tree.get("stages") or {}).get("l0_gate", {})},
                "factor_decomposition": report["factor_decomposition"], "dimension_breakdowns": [],
            }
        else:
            report["attribution_tree"] = None
        if isinstance(report.get("conclusions"), dict):
            report["conclusions"]["quantified_contributions"] = []
    if restricted(principal):
        report = sanitize_report_for_restricted(report)
    return report, bundle


async def authorized_report(session, *, run_id: str, principal, current: bool = False, revision=None) -> dict[str, Any]:
    from app.monitoring import cases

    report, _ = await resolve_report(session, run_id=run_id, principal=principal, current=current, revision=revision)
    # Capabilities follow the current reader, never the stored report or the
    # identity of the worker that generated the inline diagnosis.
    report["cases_enabled"] = cases.enabled() and not restricted(principal)
    return report


async def claim_details(session, *, run_id, claim_id, principal, revision):
    report, bundle = await resolve_report(session, run_id=run_id, principal=principal, revision=revision)
    claim = next((c for c in report["verified_claims"] if c["claim_id"] == claim_id), None)
    if not claim or not bundle:
        raise CodedHTTPException(404, "没有可查看的对应声明。", "unknown_ref")
    facts = []
    for fid in claim["fact_refs"]:
        fact = bundle["facts"][fid].copy()
        if restricted(principal):
            fact.pop("window", None)
            fact["evidence_refs"] = [{"kind": ref["kind"], "revision": ref["revision"]} for ref in fact["evidence_refs"]]
        facts.append(fact)
    ctx = bundle["context"]
    return {
        "claim": claim, "facts": facts, "verification_basis": ctx["verification_basis"],
        "verification": ctx["verification"], "coverage": bundle["facts"]["coverage"]["value"],
        "as_of_utc": ctx["as_of_utc"], "timezone": ctx["timezone"], "data_revision": ctx["data_revision"],
        "calendar_revision": ctx["calendar_revision"], "supersession": report["supersession"],
    }


def excerpt(report):
    if not report:
        return {"verified_claims": [], "summary_markdown": "", "report_revision": None}
    return {k: report.get(k) for k in ("summary_markdown", "report_revision", "evidence_status", "supersession")} | {
        "verified_claims": (report.get("verified_claims") or [])[:3],
        "next_step": next((p.get("action") for p in (report.get("conclusions") or {}).get("pending_verification") or []
                           if p.get("action")), None),
    }


async def visible_report(session, run_id, principal):
    if not run_id:
        return None
    try:
        return await authorized_report(session, run_id=run_id, principal=principal or deps.current_principal())
    except CodedHTTPException:
        return None


async def project_incident(session, item, principal):
    rid = item.get("latest_diagnosis_run_id")
    report = await visible_report(session, rid, principal)
    item["incident_timing"] = None if rid and not report else await incident_timing(session, item, report)
    if rid and not report:
        item.update(summary_fact_card={}, investigation_summary={}, latest_diagnosis_run_id=None)
    if report:
        item["summary_fact_card"] = report.get("fact_card") or {}
    item.update(excerpt(report))
    return item
