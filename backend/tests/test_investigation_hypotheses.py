from datetime import datetime, timedelta, timezone

import pytest
from tests.test_watch_context import watch_source  # noqa: F401

from app.monitoring.investigation_hypotheses import Material, countercheck, hypotheses, planner_order

NOW = datetime(2026, 12, 1, 5, tzinfo=timezone.utc)


def period(start, end):
    return {"start": NOW - timedelta(hours=24-start), "end": NOW - timedelta(hours=24-end)}


@pytest.mark.parametrize("kind", ["equipment", "transit"])
@pytest.mark.parametrize("variant", ["overlap", "outside", "missing", "late", "background"])
def test_refutation_and_unavailable_are_not_merged(kind, variant):
    item = Material(kind=kind, recorded_at=NOW + timedelta(minutes=int(variant == "late")),
                    activity=[period(3, 12), period(5, 7)], disruptions=[period(1, 2)] if variant == "outside"
                    else [] if variant == "missing" else [period(1, 6), period(4, 8)])
    result = countercheck(item, NOW, period(0, 12), background=variant == "background")
    if variant == "overlap":
        assert result["overlap_minutes"] == 300
        assert result["support"] and not result["opposition"]
    elif variant in ("outside", "background"):
        assert result["opposition"]
    else:
        assert result["gaps"] and not result["support"]
    assert "loss_upper_bound" not in result and result["confirmed"] is False


def test_untrusted_planner_cannot_set_scope_tools_or_causality():
    plan = planner_order([
        {"category": "event", "tool": "inspect_events"},
        {"category": "event", "tool": "inspect_events"},
        {"category": "event", "tool": "inspect_events", "scope": "all"},
        {"category": "data", "tool": "verify_metric"},
        {"category": "structure", "tool": "drill_dimension"},
        {"category": "structure", "tool": "execute"},
    ])
    assert plan == ["verify_metric", "inspect_events", "drill_dimension"]
    competing = hypotheses({"parent": "p", "unit": "x"}, {"inspect_counter_examples": {
        "opposition": ["同类日也发生相同事件"], "support": [], "gaps": []}})
    assert len(competing) >= 3
    assert all(row["confirmed"] is False and row["falsifier"] and row["prediction"] for row in competing)
    assert next(row for row in competing if row["category"] == "event")["opposition"]


@pytest.mark.asyncio
async def test_counter_evidence_uses_real_sealed_check_and_source(watch_source):
    from app.api import deps
    from app.monitoring.projection import resolve_report
    from app.monitoring.investigation_hypotheses import counter_evidence, reread, sealed_findings
    from tests.test_monitoring_facts import diagnosis

    db, client, _, key = watch_source
    check = await diagnosis(client, key)
    report, bundle = await resolve_report(db, run_id=check["diagnosis_run_id"], principal=deps.current_principal(), current=True)
    ctx, facts = bundle["context"], bundle["facts"]
    reread_result = await reread(report, ctx)
    assert list(map(float, reread_result["checked_values"])) == pytest.approx([13000 / 180, 11200 / 180])
    assert not reread_result.get("stop")
    slices = sealed_findings("drill_dimension", facts)
    assert any(item["subject"] == "NIGHT" and abs(float(item["value"])+8.89) < 0.02 for item in slices["components"])
    assert not counter_evidence(report, facts, ctx)["confirmed"]
    control = await reread(report, ctx, controls=True)
    assert ctx["base_period"] not in control["matched_periods"]
    assert all(d < ctx["target_period"] for d in control["matched_periods"])


async def delivery_report(db, client, tmp_path):
    from app.data.introspect import introspect
    from app.data.semantic_metrics import create_metric
    from app.db.models import DataSource
    from tests.test_monitoring_continuous_lifecycle import _create_renamed_logistics_db

    path = tmp_path / "logistics.sqlite"
    _create_renamed_logistics_db(path)
    ds = DataSource(name="carrier", kind="sqlite", database=str(path), readonly=True, enabled=True)
    db.add(ds)
    await db.flush()
    ds.schema_cache = await introspect(ds)
    dims = ["hub_zone", "depot_id", "vendor_id"]
    await create_metric(db, {
        "key": "delivery", "name": "准时履约率", "source_id": ds.id, "unit": "%",
        "calc_mode": "expression", "table_name": "ops_daily_fact", "date_column": "biz_dt",
        "default_time_grain": "day", "status": "enabled",
        "sql_expression": "ROUND(SUM(pkg_delivered_ok) * 100.0 / NULLIF(SUM(pkg_total), 0), 4)",
        "dimensions": [{"key": k, "label": k, "column": k} for k in dims],
    })
    await db.commit()
    response = await client.post("checks?background=false", json={
        "metric_key": "delivery", "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
        "base_period": "2026-12-04", "target_period": "2026-12-11", "mode": "diagnose", "force_drill": True,
        "reconcile_spec": {
            "fact_table": "ops_daily_fact", "period_column": "biz_dt",
            "numerator_sql": "SUM(f.pkg_delivered_ok)", "denominator_sql": "SUM(f.pkg_total)", "scale_factor": 100,
            "scope_columns": {k: k for k in dims}, "sub_grain_column": "vendor_id",
            "expected_sub_grains": ["JD", "SF"],
        },
    })
    assert response.is_success and response.json()["evidence_status"] == "verified", response.text[:240]
    return response.json()


@pytest.mark.asyncio
async def test_same_protocol_for_renamed_logistics(watch_source, tmp_path):
    from app.api import deps
    from app.monitoring.projection import resolve_report
    from app.monitoring.investigation_hypotheses import counter_evidence, reread

    db, client, _, _ = watch_source
    check = await delivery_report(db, client, tmp_path)
    report, bundle = await resolve_report(db, run_id=check["diagnosis_run_id"], principal=deps.current_principal(), current=True)
    actual = await reread(report, bundle["context"])
    assert list(map(float, actual["checked_values"])) == [90, 80]
    assert counter_evidence(report, bundle["facts"], bundle["context"])["gaps"]


@pytest.mark.parametrize("coverage, expected", [
    ("events_restricted", "无权"), ("events_not_run", "未执行"),
    ("events_incomplete", "不完整"), ("events_no_hits", "未发现"), ("events_unknown", "无法确认"),
])
def test_only_complete_negative_search_counts_as_opposition(coverage, expected):
    from app.monitoring.investigation_hypotheses import sealed_findings
    result = sealed_findings("inspect_events", {"coverage": {"kind": "coverage", "value": coverage}})
    assert bool(result["opposition"]) == (coverage == "events_no_hits")
    assert expected in str(result["opposition"] + result["gaps"])
