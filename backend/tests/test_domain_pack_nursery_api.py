"""An unregistered nursery imports its own workbook and vocabulary over the public API."""
from datetime import date, timedelta
from io import BytesIO

from openpyxl import Workbook
import pytest

from tests.test_modeling_onboarding import XLSX_MIME, iso_env  # noqa: F401


PACK = {
    "id": "nursery", "title": "种苗", "version": 1,
    "period_terms": {"interval_end": ["出苗日"]},
    "period_prompt": "按哪一天归计？",
    "metric_names": {"萌芽率": "种苗萌芽率"},
    "roles": {"numerator": ["sprouts"], "denominator": ["seeds"]},
}


@pytest.mark.parametrize("broken_day", [False, True])
async def test_renamed_site_split_overnight_and_revision(iso_env, broken_day):
    _, client, _ = iso_env
    book = Workbook()
    sheet = book.active
    sheet.title = "nursery_log"
    sheet.append(["sown", "garden", "tray", "batchcode", "sprouts", "seeds", "began", "emerged"])
    refs = []
    for i in range(20):
        day = date(2028, 2, 14) + timedelta(days=i)
        # The same tray and batch exist in both gardens. Only one crosses midnight.
        for garden, offset in [("Hill", 1), ("Vale", 0)]:
            counted = day + timedelta(days=offset)
            amount = (89 if offset else 65) - i
            key = [str(day), garden, "Lot007", "B"]
            last = "2028-02-30" if broken_day and i == 10 and offset else str(counted)
            sheet.append([*key, 24, 40, f"{day} 18:00", f"{day} 21:00"])
            sheet.append([*key, amount - 24, 60, f"{day} 21:00", last + (" 01:00" if offset else " 23:00")])
            if i in (7, 14):
                refs.append(dict(period=str(counted), garden=garden, tray="Lot007", expected_value=amount))
    stream = BytesIO()
    book.save(stream)

    async def api(method, url, **kwargs):
        response = await client.request(method, url, **kwargs)
        assert response.is_success, response.text[:500]
        return response.json()

    upload = await api("POST", "/api/datasources/upload", data={"name": "nursery"},
                       files={"file": ("sprouts.xlsx", stream.getvalue(), XLSX_MIME)})
    workspace = await api("POST", "/api/modeling/workspaces", json={"name": "苗圃"})
    base = "/api/modeling/workspaces/" + workspace["id"]
    await api("PATCH", base, json={"source_ids": [upload["source"]["id"]], "business_settings": {"domain_pack": PACK}})
    await api("POST", base + "/documents", json={"title": "苗圃规范", "raw_text": "萌芽率按出苗日核算。发芽数除以播种总数。"})
    await api("POST", base + "/documents", json={
        "title": "园艺台账", "doc_role": "reference_answer", "raw_text": "独立复核",
        "structured_tables": [{"sheet": "登记", "columns": list(refs[0]), "rows": refs}],
    })
    mappings = {
        "fact_table_name": "nursery_log", "date_column": "sown", "parent_object_column": "garden",
        "object_column": "tray", "subgrain_column": "batchcode", "numerator_column": "sprouts",
        "denominator_column": "seeds", "denominator_is_capacity_ceiling": False,
        "start_ts_column": "began", "end_ts_column": "emerged",
    }
    detail = await api("PUT", base + "/field-mappings", json=mappings)
    assert detail["last_analysis_summary"]["selected_pack"]["id"] == "nursery"
    grouping = next(q for q in detail["questions"] if q["title"] == PACK["period_prompt"])
    assert grouping["recommended_option"] == "shift_end_date"
    for q in detail["questions"]:
        if q["status"] == "open":
            await api("POST", base + f"/questions/{q['id']}/resolve", json={
                "expected_revision": q["revision"], "action": "answer", "selected_option": q["recommended_option"],
            })
    await api("POST", base + "/verify", json={})
    detail = await api("GET", base)
    metric = next(c for c in detail["candidates"] if c["kind"] == "metric")
    assert metric["label"] == "种苗萌芽率"
    summary = metric["payload"]["business_summary"]
    assert "按完整区间结束日 emerged 归期" in summary
    assert "交班" not in summary and "开班" not in summary
    publish = {
        "expected_revision": detail["revision"], "selected_candidate_keys": [metric["candidate_key"]],
        "request_id": "nursery-v1",
    }
    report = metric["verification_report"]
    boundary = next(c for c in report["edge_checks"] if c["code"] == "cross_day_boundary")
    if broken_day:
        assert metric["verification_status"] == "failed" and boundary["conflicts"] == 1
        denied = await client.post(base + "/publish", json=publish)
        assert denied.status_code == 422 and denied.json()["code"] == "publish_blocked"
        return
    assert metric["verification_status"] == "verified", report
    assert boundary["split_date_count"] == 20
    assert {(r["scope"]["garden"], r["period"], r["candidate_value"]) for r in report["comparisons"]} == {
        ("Hill", "2028-02-22", 82), ("Hill", "2028-02-29", 75),
        ("Vale", "2028-02-21", 58), ("Vale", "2028-02-28", 51),
    }
    assert (await api("POST", base + "/publish", json=publish))["ok"]
    revised = await api("PATCH", base, json={"business_settings": {"domain_pack": {**PACK, "version": 2}}})
    changed = next(c for c in revised["candidates"] if c["kind"] == "metric")
    assert changed["verification_status"] == "unverified"
    assert not (await api("POST", base + "/impact-preview", json={
        "selected_candidate_keys": [metric["candidate_key"]],
    }))["can_publish"]
    rebuilt = await api("POST", base + "/analyze")
    assert rebuilt["last_analysis_summary"]["selected_pack"]["version"] == 2
    await api("POST", base + "/verify", json={})
    fresh = await api("GET", base)
    renewed = next(c for c in fresh["candidates"] if c["candidate_key"] == metric["candidate_key"])
    assert renewed["verification_status"] == "verified", renewed["verification_report"]
    republished = await api("POST", base + "/publish", json={
        **publish, "expected_revision": fresh["revision"], "request_id": "nursery-v2",
    })
    assert republished["ok"] and republished["snapshot_version"] == 2
