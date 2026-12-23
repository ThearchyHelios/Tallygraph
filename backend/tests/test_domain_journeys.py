"""Business-facing acceptance. Synthetic files, real workspace and diagnosis APIs."""
from datetime import date, timedelta
from io import BytesIO

from openpyxl import Workbook
import pytest

from tests.test_modeling_onboarding import XLSX_MIME, iso_env  # noqa: F401


async def retail(client, amount, **options):
    async def call(method, path, **params):
        result = await client.request(method, path, **params)
        assert result.is_success, result.text[:500]
        return result.json()

    book = Workbook()
    sheet = book.active
    sheet.title = "retail_goals"
    sheet.append(["biz_date", "area_code", "shop_code", "sales", "target_qty"])
    refs = []
    for j in range(20):
        day = str(date(2026, 4, 1) + timedelta(days=j))
        sheet.append([day, "A1", "S1", amount if j == 14 else 70 + j, 100])
        if j in (7, 14):
            refs.append(dict(period=day, area_code="A1", shop_code="S1", expected_value=77 if j == 7 else amount))
    stream = BytesIO()
    book.save(stream)
    upload = await call("POST", "/api/datasources/upload", data={"name": "retail"},
                        files={"file": ("sales.xlsx", stream.getvalue(), XLSX_MIME)})
    workspace = await call("POST", "/api/modeling/workspaces", json={"name": "零售门店"})
    base = "/api/modeling/workspaces/" + workspace["id"]
    await call("PATCH", base, json={"source_ids": [upload["source"]["id"]],
                                    "business_settings": {"domain_pack": "generic"}})
    await call("POST", base + "/documents", json={
        "title": "销售指标", "raw_text": "销售目标达成率按业务日统计，实际销售金额除以销售目标金额，允许超过100%。",
    })
    await call("POST", base + "/documents", json={
        "title": "门店日报", "doc_role": "reference_answer", "raw_text": "独立核对",
        "structured_tables": [{"sheet": "台账", "columns": list(refs[0]), "rows": refs}],
    })
    mapping = dict(fact_table_name="retail_goals", date_column="biz_date", parent_object_column="area_code",
                   object_column="shop_code", numerator_column="sales", denominator_column="target_qty",
                   denominator_is_capacity_ceiling=False, **options)
    detail = await call("PUT", base + "/field-mappings", json=mapping)
    assert detail["last_analysis_summary"]["selected_pack"]["id"] == "generic"
    for q in detail["questions"]:
        if q["status"] == "open":
            await call("POST", base + f"/questions/{q['id']}/resolve", json={
                "expected_revision": q["revision"], "action": "answer", "selected_option": q["recommended_option"],
            })
    await call("POST", base + "/verify", json={})
    detail = await call("GET", base)
    metric = next(m for m in detail["candidates"] if m["kind"] == "metric")
    published = await client.post(base + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [metric["candidate_key"]],
        "request_id": "retail-1",
    })

    async def check(**kwargs):
        assert published.is_success, published.text[:500]
        fresh = await call("GET", base)
        key = next(m["target_ref"] for m in fresh["candidates"] if m["kind"] == "metric")
        return await call("POST", "/api/monitoring/checks?background=false", json={
            "metric_key": key, "scope": {"area_code": "A1", "shop_code": "S1"}, "mode": "diagnose",
            "base_period": refs[0]["period"], "target_period": refs[1]["period"],
            "expected_values": {r["period"]: r["expected_value"] for r in refs}, "expected_source": "门店日报",
            "force_drill": True, "investigation_mode": "deterministic", **kwargs,
        })
    return detail, metric, published, check


@pytest.mark.parametrize("amount", [84, pytest.param(120, marks=pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="M10.4.1 发布后达成率错误地受占比边界限制"))])
async def test_retail_ratio(iso_env, amount):
    _, metric, _, check = await retail(iso_env[1], amount)
    assert metric["verification_status"] == "verified"
    report = await check()
    assert report["target_value"] == amount
    assert report["status"] == "completed" and report["trust_level"] == "verified_trusted"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="M10.4.1 正常营业标签不应制造期间差异")
async def test_calendar_labels(iso_env):
    _, _, _, check = await retail(iso_env[1], 84)
    for tag in ("正常生产", "正常营业", "正常发货"):
        report = await check(calendar_tags={"2026-04-08": tag})
        assert report["status"] == "completed", tag
    holiday = await check(calendar_tags={"2026-04-08": "holiday"})
    assert holiday["status"] == "blocked_by_data_quality"
