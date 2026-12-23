"""Author, publish and reopen cross-industry measures via public API, with independent totals."""
from io import BytesIO

from openpyxl import Workbook
import pytest

from tests.test_modeling_onboarding import XLSX_MIME, iso_env  # noqa: F401

# Multiple days, distinct customers with repeat visits and same branch code under two parents.
ROWS = [
    ("2026-04-01", "A", "X", "m1", 10, 3),
    ("2026-04-02", "A", "X", "m1", 14, 1),
    ("2026-04-03", "B", "X", "m2", 24, 8),
    ("2026-05-01", "A", "X", "m1", 7, 8),
    ("2026-05-03", "A", "X", "m2", 17, 8),
    ("2026-05-01", "B", "X", "m3", 12, 12),
    ("2026-05-31", "B", "X", "m1", 4, 22),
]


async def api(client, method, path, **kwargs):
    response = await client.request(method, path, **kwargs)
    assert response.is_success, response.text[:1200]
    return response.json()


async def workspace(client, label, rows=ROWS):
    book = Workbook()
    sheet = book.active
    sheet.title = "rows_table"
    sheet.append(["biz_date", "region", "branch", "visitor", "amount", "weight_qty"])
    for row in rows:
        sheet.append(row)
    data = BytesIO()
    book.save(data)
    source = await api(client, "POST", "/api/datasources/upload", data={"name": "branch_data"},
                       files={"file": ("branch.xlsx", data.getvalue(), XLSX_MIME)})
    ws = await api(client, "POST", "/api/modeling/workspaces", json={"name": label})
    base = "/api/modeling/workspaces/" + ws["id"]
    await api(client, "PATCH", base, json={"source_ids": [source["source"]["id"]],
                                            "business_settings": {"domain_pack": "generic"}})
    await api(client, "POST", base + "/documents", json={"title": label, "raw_text": label + "按业务日统计。"})
    return base


def fields(kind, unit):
    roles = dict(fact_table_name="rows_table", date_column="biz_date", parent_object_column="region",
                 object_column="branch", numerator_column="visitor" if "count" in kind else "amount",
                 metric_kind=kind, metric_grain="month", metric_unit=unit)
    if kind in ("weighted_average", "growth"):
        roles["denominator_column"] = "weight_qty"
    return roles


@pytest.mark.parametrize("label,kind,unit,expected", [
    ("门店营业额", "sum", "元", [48, 40]),
    ("服务记录数", "count", "次", [3, 4]),
    ("月活用户", "distinct_count", "人", [2, 3]),
    ("配送用时", "average", "分钟", [16, 10]),
    ("成交均价", "weighted_average", "元", [236 / 12, 424 / 50]),
    ("期末库存", "last", "件", [38, 21]),
    ("营收同比增长率", "growth", "%", [300, -20]),
])
async def test_measure_journey(iso_env, label, kind, unit, expected):
    _, client, _ = iso_env
    # 月报归档时源表里已有后五个月。它们不能成为五月的历史样本。
    later = [(f"2026-{m:02}-01", "A", "X", "m1", 70, 1) for m in range(6, 11)]
    base = await workspace(client, label, [*ROWS, *later] if kind == "sum" else ROWS)
    refs = [{"period": p, "expected_value": val} for p, val in zip(("2026-04", "2026-05"), expected)]
    await api(client, "POST", base + "/documents", json={
        "title": "独立月报", "doc_role": "reference_answer", "raw_text": "台账核对",
        "structured_tables": [{"sheet": "月报", "columns": list(refs[0]), "rows": refs}],
    })
    detail = await api(client, "PUT", base + "/field-mappings", json=fields(kind, unit))
    assert not [q["title"] for q in detail["questions"] if q["status"] == "open"]
    await api(client, "POST", base + "/verify", json={})
    detail = await api(client, "GET", base)
    metric, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    assert metric["verification_status"] == "verified", str(metric["verification_report"])[:1450]
    key = metric["candidate_key"]
    await api(client, "POST", base + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [key],
        "request_id": "measure-" + kind,
    })
    report = await api(client, "POST", "/api/monitoring/checks?background=false", json={
        "metric_key": key, "mode": "diagnose", "scope": {},
        "base_period": "2026-04", "target_period": "2026-05", "investigation_mode": "deterministic",
    })
    assert report["status"] == "completed", report["summary_markdown"][:1300]
    assert report["trust_level"] == "verified_trusted", report["summary_markdown"][:1300]
    assert [report["base_value"], report["target_value"]] == pytest.approx(expected, abs=0.005)
    assert report["l0_baseline_status"] == "insufficient_history"
    assert report["comparison_kind"] == "designated_comparison"
    opened = await api(client, "GET", "/api/monitoring/checks/" + report["diagnosis_run_id"])
    assert opened["target_value"] == report["target_value"]
    assert opened["check_sheet"]["unit"] == unit
    assert opened["check_sheet"]["delta_unit"] == ("个百分点" if unit == "%" else unit)
    from json import dumps
    for result in (report, opened):
        presentation = dumps([result["summary_markdown"], result["conclusions"], result["fact_card"],
                              result["check_sheet"], result["dimension_breakdowns"]], ensure_ascii=False)
        for term in ("分子", "分母", "停机", "产能", "未报工", "承运商", "4–8 周"):
            assert term not in presentation
        if unit != "%":
            assert "个百分点" not in presentation
    qa = await api(client, "POST", f"/api/monitoring/checks/{report['diagnosis_run_id']}/ask", json={
        "question": "检查单、复算结果和各维度贡献分别是多少？",
    })
    if unit != "%":
        assert "个百分点" not in qa["answer_markdown"] and unit in qa["answer_markdown"]
    if kind in ("count","sum"):
        assert any(p["kind"] == "dimension_slice" and p["contribution"].endswith(unit)
                   for p in qa["frozen_evidence"])


@pytest.mark.parametrize("kind,unit,rows", [
    ("weighted_average", "元", [*ROWS, ("2026-04-05", "A", "X", "m4", 3, -1)]),
    ("last", "件", [*ROWS, ("2026-05-31", "B", "X", "m3", 3, 1)]),
    ("growth", "%", [(*row[:-1], 0 if row[0].startswith("2026-05") else row[-1]) for row in ROWS]),
])
async def test_invalid_inputs_do_not_publish(iso_env, kind, unit, rows):
    _, client, _ = iso_env
    base = await workspace(client, kind, rows)
    await api(client, "PUT", base + "/field-mappings", json=fields(kind, unit))
    await api(client, "POST", base + "/verify", json={"sample_periods": ["2026-04", "2026-05"]})
    detail = await api(client, "GET", base)
    metric, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    assert metric["verification_status"] != "verified"
    response = await client.post(base + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [metric["candidate_key"]],
        "request_id": "invalid-" + kind,
    })
    assert response.status_code == 422 and response.json()["code"] == "publish_blocked"


async def test_role_changes_and_business_rules(iso_env):
    _, client, _ = iso_env
    base = await workspace(client, "市场订单量")
    params = fields("count", "笔")
    for rejected in ({"metric_kind": "custom"}, {"metric_kind": "weighted_average"},
                     {"denominator_day_column": "weight_qty"}, {"numerator_column": "biz_date"}):
        response = await client.put(base + "/field-mappings", json={**params, **rejected})
        assert response.status_code == 422
    await api(client, "PUT", base + "/field-mappings", json=params)
    await api(client, "POST", base + "/verify", json={})
    detail = await api(client, "GET", base)
    first, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    assert first["verification_status"] == "verified", first["verification_report"]
    detail = await api(client, "PUT", base + "/field-mappings", json=fields("distinct_count", "人"))
    new, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    assert new["id"] != first["id"]
    assert new["verification_status"] == "verified", new["verification_report"]
    preview = await api(client, "POST", base + "/impact-preview", json={
        "selected_candidate_keys": [first["candidate_key"]],
    })
    assert not preview["can_publish"]


@pytest.mark.parametrize("kind,unit,expected", [
    ("sum", "元", [48, 40]),
    ("count", "次", [3, 4]),
    ("distinct_count", "人", [2, 3]),
    ("average", "分钟", [16, 10]),
    ("weighted_average", "元", [236 / 12, 424 / 50]),
    ("last", "件", [38, 21]),
    ("growth", "%", [300, -20]),
])
async def test_recompute_without_reference(iso_env, kind, unit, expected):
    _, client, _ = iso_env
    path = await workspace(client, "月报")
    detail = await api(client, "PUT", path + "/field-mappings", json=fields(kind, unit))
    metric, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    report = metric["verification_report"]
    assert metric["verification_status"] == "verified", report
    assert [item["reference_value"] for item in report["comparisons"]] == pytest.approx(expected, abs=0.005)


async def test_weekly_activity_and_rebind_published_measure(iso_env):
    _, client, _ = iso_env
    path = await workspace(client, "周活跃用户")
    params = {**fields("distinct_count", "人"), "metric_grain": "week"}
    info = await api(client, "PUT", path + "/field-mappings", json=params)
    metric, = [c for c in info["candidates"] if c["kind"] == "metric"]
    key = metric["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": info["revision"], "selected_candidate_keys": [key], "request_id": "week-active",
    })
    request = {
        "metric_key": key, "mode": "diagnose", "scope": {},
        "base_period": "2026-03-30", "target_period": "2026-04-27", "investigation_mode": "deterministic",
    }
    detail = await api(client, "PUT", path + "/field-mappings", json=fields("sum", "元"))
    changed, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    assert changed["candidate_key"] != key
    # The retired draft must not alter the published definition or force an
    # aggregate of per-branch distinct counts (m1 occurs in both branches).
    report = await api(client, "POST", "/api/monitoring/checks?background=false", json=request)
    assert report["trust_level"] == "verified_trusted", report["summary_markdown"]
    assert [report["base_value"], report["target_value"]] == [2, 3]
    ratio = {**fields("growth", "%"), "metric_kind": "ratio"}
    updated = await api(client, "PUT", path + "/field-mappings", json=ratio)
    replacement, = [c for c in updated["candidates"] if c["kind"] == "metric"]
    assert "measure" not in replacement["payload"]["technical"]["reconcile_spec"]
