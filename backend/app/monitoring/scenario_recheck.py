"""Check the original metric and independent counts at approval time, with no snapshot writes."""
from app.core.coded import CodedHTTPException
from app.data.entities import list_entities
from app.data.semantic_metrics import get_metric
from app.db.models import DataSource
from app.monitoring.budget import DiagnosisLedger, InvestigationBudget
from app.monitoring.projection import resolve_report
from app.monitoring.quality import snapshot_metric_definition
from app.monitoring.reconcile import reconcile_metric_periods
from app.monitoring.source_identity import is_dispatch_source
from app.monitoring.scenario_basis import fingerprint


async def reread_counts(session, baseline, principal):
    report, bundle = await resolve_report(session, run_id=baseline["run_id"], principal=principal, current=True)
    context = bundle["context"]
    verification = report["verification_context"]
    if (not verification.get("reconcile_spec")
            or fingerprint(verification) != baseline["verification_hash"]):
        return None
    metric = await get_metric(session, context["metric_key"])
    source = await session.get(DataSource, context["source_id"], populate_existing=True)
    entities = await list_entities(session)
    definition = snapshot_metric_definition(metric, entities=entities, timezone_name=context["timezone"])
    if (not is_dispatch_source(source, context, principal) or metric.source_id != context["source_id"]
            or metric.status != "enabled" or metric.version != context["metric_version"]
            or definition.definition_hash != context["definition_hash"]):
        raise CodedHTTPException(403, "来源已变更，请重新检查。", "run_forbidden")
    # Release the Run and task locks for the duration of the source read. The caller
    # must recheck the entire authorization, seal and assignment after reacquiring them.
    session.expunge_all()
    await session.commit()
    ledger = DiagnosisLedger(InvestigationBudget(max_source_requests=32, max_llm_calls=0, max_seconds=30))
    try:
        result = await ledger.run(
            "reconciliation", reconcile_metric_periods, session,
            metric=metric, source=source, entities=entities, base_period=context["base_period"],
            target_period=context["target_period"], time_grain=context["time_grain"],
            timezone_name=context["timezone"], scope=context["scope"], as_of_date=context["as_of_date"],
            **{k: verification[k] for k in (
                "reconcile_spec", "expected_source", "expected_values", "calendar_tags",
                "base_definition_hash", "tolerance_pp",
            )},
        )
    except Exception:
        # Do not include source queries or driver messages in this API response.
        raise CodedHTTPException(503, "暂时无法复核来源，请稍后再试。", "source_unavailable") from None
    if (result.blocks_attribution or not result.independently_verified
            or result.definition_snapshot.definition_hash != context["definition_hash"]):
        return None
    # Equal percentages alone cannot prove that the projected increments are valid.
    keys = ("period", "value", "gross_numerator", "numerator", "denominator", "deduction",
            "independent_value", "unit", "row_count", "unique_grain_count", "observed_sub_grains")
    for period in ("base", "target"):
        actual = getattr(result, period).to_dict()
        prior = report["reconciliation"][period]
        if any(actual[k] != prior.get(k) for k in keys):
            return None
    return {"checked_at": result.checked_at, "source_requests": ledger.total_source_requests}
