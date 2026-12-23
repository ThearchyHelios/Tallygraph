"""A matching spreadsheet cannot overrule inconsistent observations."""
import pytest

from tests.test_measure_journeys import ROWS, api, fields, workspace
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def _trial(client, label, rows, roles, refs):
    base = await workspace(client, label, rows)
    await api(client, "POST", base + "/documents", json={
        "title": "核算台账", "doc_role": "reference_answer", "raw_text": "独立核算",
        "structured_tables": [{"sheet": "核算", "columns": list(refs[0]), "rows": refs}],
    })
    detail = await api(client, "PUT", base + "/field-mappings", json=roles)
    return base, detail, _metric(detail)


def _metric(detail):
    metric, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    return metric


async def _assert_blocked(client, base, detail, metric):
    assert metric["verification_status"] == "failed", metric["verification_report"]
    response = await client.post(base + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [metric["candidate_key"]],
        "request_id": "fail-" + detail["id"],
    })
    assert response.status_code == 422 and response.json()["code"] == "publish_blocked", response.text


@pytest.mark.parametrize("kind,unit,extra_row,expected,blocker", [
    ("last", "件", ROWS[0], 38, "snapshot_tie"),
    ("weighted_average", "元", ("2026-04-05", "A", "X", "m4", 5, -1), 21, "negative_weight"),
])
async def test_single_reference_requires_valid_raw_data(iso_env, kind, unit, extra_row, expected, blocker):
    _, client, _ = iso_env
    base, detail, metric = await _trial(client, "存货" if kind == "last" else "成交均价",
                                        [*ROWS, extra_row], fields(kind, unit),
                                        [{"period": "2026-04", "expected_value": expected}])
    report = metric["verification_report"]
    row, = report["comparisons"]
    assert blocker in row["blocking_codes"], row
    if kind == "last":
        # The duplicate is on April 1, well before the final snapshot. The balance still matches.
        assert row["candidate_value"] == row["reference_value"] == 38
    await _assert_blocked(client, base, detail, metric)


@pytest.mark.parametrize("first_value", [90, 100])
async def test_booking_rate_repeated_denominator(iso_env, first_value):
    _, client, _ = iso_env
    rows = [
        ("2026-04-01", "A", "X", "m1", 10, first_value),
        ("2026-04-01", "A", "X", "m2", 20, 100),
        ("2026-04-02", "A", "X", "m3", 25, 120),
    ]
    roles = dict(fields("ratio", "%"), metric_grain="day", denominator_column="weight_qty",
                 denominator_is_capacity_ceiling=True, ratio_policy="share")
    base, detail, metric = await _trial(client, "预约占比", rows, roles,
                                        [{"period": "2026-04-01", "expected_value": "30%"}])
    report = metric["verification_report"]
    row, = report["comparisons"]
    assert row["candidate_value"] == row["reference_value"] == 30, row
    assert not {"parameter_shift", "cross_period_deduction"} & {c["code"] for c in report["edge_checks"]}
    if first_value == 90:
        assert "conflicting_grain_capacity" in row["blocking_codes"], row
        await _assert_blocked(client, base, detail, metric)
    else:
        assert row["independent_value"] == 30
        assert metric["verification_status"] == "verified", report


@pytest.mark.parametrize("bad_day", [None, "2026-02-30"])
async def test_missing_or_invalid_business_date_cannot_silently_drop_sales(iso_env, bad_day):
    _, client, _ = iso_env
    base, detail, metric = await _trial(client, "门店销售额", [*ROWS, (bad_day, "A", "X", "m3", 5, 1)],
                                        fields("sum", "元"), [{"period": "2026-04", "expected_value": 48}])
    report = metric["verification_report"]
    row, = report["comparisons"]
    assert row["candidate_value"] == row["reference_value"] == 48
    assert row["independent_value"] is None and "invalid_business_date" in row["blocking_codes"]
    failed = [c for c in report["edge_checks"] if c["status"] == "failed"]
    assert any(c["code"] == "business_date" and c["conflicts"] == 1 for c in failed), report
    await _assert_blocked(client, base, detail, metric)


async def test_rechecking_one_region_preserves_other_regions_failed_detail(iso_env):
    _, client, _ = iso_env
    refs = [{"period": "2026-04", "region": k, "expected_value": v} for k, v in (("A", 14), ("B", 24))]
    base, _, metric = await _trial(client, "门店月末余额", [*ROWS, ROWS[0]], fields("last", "元"), refs)
    assert metric["verification_status"] == "failed", metric
    await api(client, "POST", base + "/verify", json={"scope": {"region": "B"}})
    detail = await api(client, "GET", base)
    metric = _metric(detail)
    rows = {r["scope"]["region"]: r for r in metric["verification_report"]["comparisons"]}
    assert rows["A"]["blocking_codes"] == ["snapshot_tie"]
    assert rows["B"]["status"] == "verified" and rows["B"]["independent_value"] == 24
    await _assert_blocked(client, base, detail, metric)


async def test_unrelated_checks_hidden_for_unweighted_total(iso_env):
    _, client, _ = iso_env
    _, _, metric = await _trial(client, "捐款", ROWS, fields("sum", "元"),
                                 [{"period": "2026-04", "expected_value": 48}])
    assert metric["verification_status"] == "verified"
    checks = metric["verification_report"]["edge_checks"]
    assert not {"zero_denominator", "parameter_shift", "cross_period_deduction", "cross_day_boundary",
                "duplicate_production_rows", "missing_sub_grain"} & {c["code"] for c in checks}


@pytest.mark.parametrize("numerator", [30, 130])
async def test_published_ratio_recompiles_policy_before_republish(iso_env, numerator):
    _, client, _ = iso_env
    rows = [
        ("2026-04-01", "A", "X", "m1", numerator, 100),
        ("2026-04-02", "A", "X", "m3", 25, 120),
    ]
    roles = dict(fields("ratio", "%"), metric_grain="day", denominator_column="weight_qty",
                 denominator_is_capacity_ceiling=False, ratio_policy="unbounded")
    base, detail, first = await _trial(client, "业务比率", rows, roles,
                                       [{"period": "2026-04-01", "expected_value": numerator}])
    assert first["verification_status"] == "verified", first["verification_report"]
    selected = [first["candidate_key"]]
    await api(client, "POST", base + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": selected, "request_id": "unbounded",
    })
    endpoint = "/api/monitoring/checks"
    params = dict(metric_key=selected[0], mode="diagnose", scope={}, investigation_mode="deterministic",
                  base_period="2026-04-01", target_period="2026-04-02")
    old = await api(client, "POST", endpoint + "?background=false", json=params)
    assert old["base_value"] == numerator and old["status"] == "completed"
    detail = await api(client, "PUT", base + "/field-mappings", json={**roles, "ratio_policy": "share"})
    changed = _metric(detail)
    assert changed["id"] == first["id"]
    tech = changed["payload"]["technical"]
    assert tech.get("reconcile_spec", {}).get("physical_bounds") == [0, 100], tech
    if numerator > 100:
        await _assert_blocked(client, base, detail, changed)
    else:
        assert changed["verification_status"] == "verified"
        await api(client, "POST", base + "/publish", json={
            "expected_revision": detail["revision"], "selected_candidate_keys": selected, "request_id": "share",
        })
        reopened = _metric(await api(client, "GET", base))
        assert reopened["payload"]["technical"]["reconcile_spec"]["physical_bounds"] == [0, 100]

    saved = await api(client, "GET", endpoint + "/" + old["diagnosis_run_id"])
    assert saved["base_value"] == numerator and saved["summary_markdown"] == old["summary_markdown"]
    latest = await api(client, "POST", endpoint + "?background=false", json=params)
    assert latest["base_value"] == numerator and latest["status"] == "completed"


@pytest.mark.parametrize("erase_spec", [False, True])
async def test_builder_change_matching_workbook_still_requires_raw_evidence(iso_env, erase_spec):
    _, client, _ = iso_env
    base, _, metric = await _trial(client, "应收金额", ROWS, fields("sum", "元"),
                                   [{"period": "2026-04", "expected_value": 49}])
    sql = metric["payload"]["technical"]["sql_template"]
    edited = sql.replace("SUM(amount)", "SUM(amount) + 1")
    assert sql != edited
    technical = {"sql_template": edited}
    if erase_spec:
        technical["reconcile_spec"] = {}
    await api(client, "PATCH", base + "/candidates/" + metric["id"], json={
        "expected_revision": metric["revision"], "technical": technical,
    })
    await api(client, "POST", base + "/verify", json={})
    detail = await api(client, "GET", base)
    metric = _metric(detail)
    row, = metric["verification_report"]["comparisons"]
    assert row["candidate_value"] == row["reference_value"] == 49
    if not erase_spec:
        assert row["independent_value"] == 48 and "明细复算" in row["message"]
    await _assert_blocked(client, base, detail, metric)


async def test_runtime_unassignable_row_blocks_only_the_affected_scope(scratch_source, tmp_path):
    import sqlite3
    from app.data.semantic_metrics import create_metric
    from app.db.base import SessionLocal
    from app.db.models import DataSource
    from app.monitoring.reconcile import reconcile_metric_periods

    path = tmp_path / "donation.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE gifts(biz_date TEXT, branch TEXT, amount REAL)")
        db.executemany("INSERT INTO gifts VALUES (?, ?, ?)", [
            (day, k, 125) for k in ("A", "B") for day in ("2026-04-01", "2026-04-02")
        ] + [("2026-02-30", "B", 7)])
    sid = await scratch_source("donation", path, schema=True)
    async with SessionLocal() as session:
        source = await session.get(DataSource, sid)
        metric, _ = await create_metric(session, {
            "key": "gift_total", "name": "善款合计", "source_id": sid, "unit": "元",
            "table_name": "gifts", "date_column": "biz_date", "calc_mode": "sql_template",
            "sql_template": "SELECT {{select_dims}} SUM(amount) AS value FROM gifts "
                            "WHERE 1=1 {{and_where}} {{group_by}} {{order_by}}",
            "dimensions": [{"key": "branch", "label": "分部", "column": "branch"}],
        })
        for branch in ("A", "B"):
            report = await reconcile_metric_periods(
                session, metric=metric, source=source, scope={"branch": branch},
                base_period="2026-04-01", target_period="2026-04-02",
                reconcile_spec={
                    "fact_table": "gifts", "period_column": "biz_date", "scope_columns": {"branch": "branch"},
                    "grain_columns": ["branch", "biz_date"], "scale": "raw", "physical_bounds": None,
                    "period_assignment": {"strategy": "business_date", "column": "biz_date"},
                    "measure": {"kind": "sum", "column": "amount"},
                })
            assert (report.trust_level == "verified_trusted") == (branch == "A")
            assert any(c.code == "invalid_business_date" and c.blocking for c in report.checks) == (branch == "B")
