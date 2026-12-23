"""Decision inputs retain the scope and provenance of the issued figure."""
from datetime import datetime, timedelta, timezone

import pytest

from agentlab_harness.decision.schema import utc_iso
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.core.artifact_store import put_json
from app.db.models import Run, Workflow, WorkflowVersion
from app.decision.adapters import PlatformFactSource
from tests import ledger_samples as S
from tests.publication_samples import add_record, add_version, confirm, launch_formal, publish, wait_run
from tests.test_ledger_nlchange import _auto_asset, cleanup_own_rows, client, engine_up  # noqa: F401
from tests.test_metric_promotion import sales_source  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_querycore_execute import WINDOW


@pytest.mark.parametrize("name,formula,expected", [
    ("零售实收金额", "SUM(amount)", (170, 70)),
    ("客服已解决工单数", "COUNT(*)", (3, 1)),
    ("订阅活跃区域数", "COUNT(DISTINCT region)", (2, 1)),
])
async def test_reuse_the_selected_statement_after_next_month_is_issued(client, engine_up, name, formula, expected):
    graph = S.chain(
        S.node("start", "input", fields=[{"name": k, "type": "string", "required": True}
                                         for k in ("start", "end")]),
        S.node("sales", "tool", tool=S.tool(), args={
            "sql": f"SELECT {formula} AS figure FROM orders WHERE status = 'paid' {WINDOW}"}),
        S.node("card", "metrics", caliber=name, caliber_version="v1", metrics=[
            {"id": "actual", "name": name, "expression": "cell(nodes.sales, 0, 'figure')"}]),
        S.node("out", "output", fields=[{"name": name, "value": "{{ nodes.card.text }}"}]))
    asset = await _auto_asset(graph=graph)
    await confirm(asset, await add_record(asset, metric_ids=("actual",)))
    await publish(client, asset)
    runs = []
    for month in (9, 10):
        scope = {"start": f"2026-{month:02d}-01", "end": f"2026-{month+1:02d}-01"}
        run = await wait_run((await launch_formal(asset, input_payload=scope)).id)
        assert run.status == "succeeded", run.error
        runs.append(run)
    source = PlatformFactSource()
    uri = f"caliber://{asset['workflow_id']}?metric=actual"
    for run, value in zip(runs, expected, strict=True):
        ref = uri + f"&start={run.input['start']}&end={run.input['end']}"
        facts = await source.resolve([], fact_bindings={"基准": ref})
        assert facts.facts == {"基准": value}, facts.unresolved_refs
        assert facts.fact_timestamps == {"基准": utc_iso(run.finished_at)}
        assert run.id in facts.evidence_refs[0]["formula_or_query"]
        assert facts.evidence_refs[0]["snapshot_time"] == utc_iso(run.finished_at)
        assert (await source.resolve([uri + f"&run_id={run.id}"])).facts == {"actual": value}
    for suffix in ("&metric=absent", "&card=wrong", "&version=2", "&end=2026-10-01&start=2026-08-01"):
        result = await source.resolve([uri + f"&run_id={runs[0].id}" + suffix])
        assert result.unresolved_refs and not result.facts
    assert not (await source.resolve([uri.replace("actual", "missing") + f"&run_id={runs[0].id}"])).facts
    assert not (await source.resolve([uri])).facts
    assert not (await source.resolve([uri + "&start=2026-09-01"])).facts

    later = await add_version(asset, graph, version=2)
    await confirm(later, await add_record(later, metric_ids=("actual",)))
    await publish(client, later)
    pinned = uri + f"&run_id={runs[0].id}"
    assert not (await source.resolve([pinned])).facts
    old = await source.resolve([pinned + "&version=1"])
    assert old.facts == {"actual": expected[0]}
    assert "v1" in old.evidence_refs[0]["formula_or_query"]


@pytest.mark.parametrize("case", ["version", "period", "exploratory", "unknown", "ambiguous", "quality",
                                  "expired", "future", "card", "unsealed", "changed", "duplicate", "retired"])
async def test_never_substitute_unrelated_or_unusable_values(iso_env, case):
    db, _, _ = iso_env
    at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    wf = Workflow(name="已确认月报", version=2, published_version=2, status="published")
    db.add(wf)
    await db.flush()
    for v in (1, 2):
        db.add(WorkflowVersion(workflow_id=wf.id, version=v, graph_hash=str(v), level="published",
                               retired_at=at if v == 1 and case == "retired" else None))
    args = {"month": "09", "area": "华东"}
    v = 1 if case in ("version", "retired") else 2
    row = Run(workflow_id=wf.id, status="succeeded", version=v, input=args, finished_at=at,
              version_hash="different" if case == "changed" else str(v),
              run_class="exploratory" if case == "exploratory" else "formal",
              manifest_hash=None if case == "unsealed" else "sealed")
    db.add(row)
    await db.commit()
    metrics = {"gross": 200, "net": {"value": 0, "incomplete": case == "quality"}}
    await put_json({"metrics": metrics}, kind="metric_set", run_id=row.id, node_id="card")
    uri = f"caliber://{wf.id}?month=09&area=华东"
    uri += {"unknown": "&metric=absent", "ambiguous": "", "duplicate": "&metric=gross&metric=net",
            "card": "&metric=net&card=other", "retired": "&metric=net&version=1",
            "expired": "&metric=net&run_id=missing"}.get(case, "&metric=net")
    if case == "period":
        uri = uri.replace("month=09", "month=10")
    result = await PlatformFactSource().resolve([uri], as_of_iso=utc_iso(at - timedelta(seconds=1)) if case == "future" else None)
    assert not result.facts and result.unresolved_refs and not result.evidence_refs


@pytest.mark.parametrize("key,name,expr,expected", [
    ("net_receipts", "实收金额", "SUM(paid)", 35),
    ("resolved_cases", "已解决工单数", "COUNT(*)", 2),
    ("active_members", "活跃会员数", "COUNT(DISTINCT party)", 1),
])
async def test_decision_and_preview_use_identical_business_parameters(sales_source, client, key, name, expr, expected):
    async with SessionLocal() as db:
        row, _ = await create_metric(db, dict(
            key=key, name=name, source_id=sales_source, table_name="activity", sql_expression=expr,
            date_column="at_time", filter_sql="valid = 1", status="enabled",
            dimensions=[dict(key="region", label="区域", column="area")]))
        await db.commit()
    dates = {"date_from": "2026-09-01", "date_to": "2026-09-30"}
    preview = await client.post("/api/semantic-metrics/preview", json={
        "metric_id": row.id, **dates, "filters": {"region": "华东"}})
    assert preview.json()["rows"] == [[expected]]
    uri = f"metric://{key}?date_from=2026-09-01&date_to=2026-09-30&region=华东"
    result = await PlatformFactSource().resolve([], fact_bindings={"实际值": uri})
    assert result.facts == {"实际值": expected}, result.unresolved_refs
    for suffix in ("&region=华西", "&version=99", "&unknown=1", "&date_from="):
        result = await PlatformFactSource().resolve([uri + suffix])
        assert result.unresolved_refs and not result.facts
