"""Reproduce a formula from the sample documents and verify what operators actually see."""

from io import BytesIO

from docx import Document
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
import pytest

from app.db.models_modeling import ModelingCandidate
from app.main import app
from tests.appdb import isolated_sqlite_app_db

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@pytest.fixture
async def iso_env(tmp_path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield session, client


async def request(client, method, path, **kwargs):
    response = await client.request(method, path, **kwargs)
    assert response.is_success, response.text[:700]
    return response.json()


async def workspace(client, *, extra_scrap=False, logistics=False):
    pack = "logistics_sla_renamed_pack" if logistics else "mfg_teep_pack"
    sample = f"/api/modeling/samples/{pack}/download/"
    raw = (await client.get(sample + "data_xlsx")).content
    reference = (await client.get(sample + "reference_xlsx")).content
    if extra_scrap:
        # Change one day only. Equal adjustments in both periods can hide a wrong formula.
        data = load_workbook(BytesIO(raw))
        for row in data["mfg_scrap_log"].iter_rows(min_row=2):
            if [row[i].value for i in (0, 2, 3)] == ["2026-11-30", "F01", "L01"]:
                row[4].value = 8
        ref = load_workbook(BytesIO(reference))
        for row in ref.active.iter_rows(min_row=2):
            if [row[i].value for i in (1, 2, 3)] == ["2026-11-30", "F01", "L01"]:
                row[4].value = 60.0
        a, b = BytesIO(), BytesIO()
        data.save(a)
        ref.save(b)
        raw, reference = a.getvalue(), b.getvalue()
    uploaded = await request(
        client,
        "POST",
        "/api/datasources/upload",
        data={"name": pack},
        files={"file": ("data.xlsx", raw, XLSX_MIME)},
    )
    work = await request(
        client,
        "POST",
        "/api/modeling/workspaces",
        json={
            "name": pack,
            "source_ids": [uploaded["source"]["id"]],
        },
    )
    path = "/api/modeling/workspaces/" + work["id"]
    spec = (await client.get(sample + "spec_docx")).content
    if not logistics:
        memo = (await client.get(sample + "conflict_md")).content
        await request(
            client,
            "POST",
            path + "/documents/upload",
            files={"file": ("memo.md", memo, "text/markdown")},
            data={"title": "旧口径备忘", "doc_role": "supplement", "version_label": "v1"},
        )
    for name, role, body, mime in [
        ("spec.docx", "business_spec", spec, DOCX_MIME),
        ("reference.xlsx", "reference_answer", reference, XLSX_MIME),
    ]:
        await request(
            client,
            "POST",
            path + "/documents/upload",
            files={"file": (name, body, mime)},
            data={"title": name, "doc_role": role, "version_label": "v1"},
        )
    if logistics:
        await request(
            client,
            "PUT",
            path + "/field-mappings",
            json={
                "fact_table_name": "ops_daily_fact",
                "date_column": "biz_dt",
                "numerator_column": "pkg_delivered_ok",
                "denominator_column": "pkg_total",
                "intermediate_column": "pkg_shipped_ok",
                "parent_object_column": "hub_zone",
                "object_column": "depot_id",
                "subgrain_column": "vendor_id",
                "denominator_is_capacity_ceiling": False,
            },
        )
    await request(client, "POST", path + "/analyze")
    await request(
        client,
        "PATCH",
        path,
        json={
            "business_settings": {
                "timezone": "Asia/Shanghai",
                "calendar_ref": "logistics_7d" if logistics else "factory_2shift",
                "shift_mode": "continuous_24h" if logistics else "two_shift",
                "business_day_cutoff_hour": 0 if logistics else 8,
                "event_window_lag_periods": 0,
            }
        },
    )
    return path, spec


async def answer(client, path, q, option=None, *, undo=False):
    payload = {"expected_revision": q["revision"], "action": "withdraw" if undo else "answer"}
    if not undo:
        payload["selected_option"] = option or q["recommended_option"]
    await request(client, "POST", path + f"/questions/{q['id']}/resolve", json=payload)


def candidates(detail):
    return {c["candidate_key"]: c for c in detail["candidates"]}


KEY = "cand_mfg_shift_prod_rate"


@pytest.mark.parametrize("extra_scrap", [False, True])
async def test_published_effective_formula_matches_workbook_check_and_weekly(iso_env, extra_scrap):
    _, client = iso_env
    path, spec = await workspace(client, extra_scrap=extra_scrap)
    detail = await request(client, "GET", path)
    for q in detail["questions"]:
        if q["status"] == "open":
            await answer(client, path, q)
    await request(client, "POST", path + "/verify", json={})
    detail = await request(client, "GET", path)
    items = candidates(detail)
    selection = [
        key for key, c in items.items() if c["status"] != "rejected" and not c["blocks_formal_alert"]
    ]
    assert {KEY, KEY + "_f1", KEY + "_f2", "factors:" + KEY} <= set(selection)
    await request(
        client,
        "POST",
        path + "/publish",
        json={
            "expected_revision": detail["revision"],
            "request_id": "formula",
            "selected_candidate_keys": selection,
        },
    )
    report = await request(
        client,
        "POST",
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": KEY,
            "mode": "diagnose",
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-30",
            "force_drill": True,
            "expected_values": {"2026-11-23": 72.22, "2026-11-30": 60 if extra_scrap else 62.22},
            "expected_source": "独立手工核算日报",
        },
    )
    assert report["check_sheet"]["status"] == "verified"
    factors = {f["metric_key"]: f for f in report["factor_decomposition"]["factors"]}
    first, second = factors[KEY + "_f1"], factors[KEY + "_f2"]
    assert first["target_value"] == pytest.approx(100 * 144 / 180, abs=0.01)
    assert second["target_value"] == pytest.approx(100 * (116 - (8 if extra_scrap else 4)) / 144, abs=0.01)
    assert second["base_value"] == pytest.approx(100 * (134 - 4) / 152, abs=0.01)
    assert first["metric_name"].startswith("中间量与分母之比")
    assert second["metric_name"].startswith("分子与中间量之比")
    assert second["metric_name"] == items[KEY + "_f2"]["label"]
    assert "scrap_racks" in second["metric_name"]
    assert (
        second["metric_name"].index("good_racks")
        < second["metric_name"].index("−")
        < second["metric_name"].index("scrap_racks")
    )
    assert "去重" in first["metric_name"]
    assert "每组取最大值" in items[KEY + "_f1"]["payload"]["business_summary"]
    assert "shift_code" in items[KEY + "_f1"]["payload"]["business_summary"]
    assert "prod_date" in items[KEY + "_f2"]["payload"]["business_summary"]
    assert "scrap_racks" in items[KEY + "_f2"]["provenance"][0]["excerpt"]
    assert report["check_sheet"]["period_delta"]["delta"] == pytest.approx(-12.22 if extra_scrap else -10)
    assert "scrap_racks" in report["summary_markdown"]
    assert "scrap_racks" in items[KEY]["payload"]["business_summary"]
    assert "scrap_racks" in items["factors:" + KEY]["payload"]["business_summary"]
    assert "scrap_racks" in next(
        p.text for p in Document(BytesIO(spec)).paragraphs if p.text.startswith("5.")
    )
    weekly = await request(client, "GET", "/api/monitoring/reports/weekly")
    assert second["metric_name"] in weekly["markdown"]


async def test_correcting_effective_rules_rebuilds_only_the_relevant_factors(iso_env):
    _, client = iso_env
    path, _ = await workspace(client)

    async def change(name, value=None):
        detail = await request(client, "GET", path)
        q = next(item for item in detail["questions"] if item["question_key"] == name)
        await answer(client, path, q, value, undo=value is None)
        return candidates(await request(client, "GET", path))

    await change("deduction_date_attribution", "registration_date")
    revised = await change("multi_row_capacity_dedup", "distinct_day_capacity")
    a, b = revised[KEY + "_f1"], revised[KEY + "_f2"]
    assert "full_day_theory_racks" in a["label"] and "scrap_racks" not in a["label"]
    assert "reg_date" in b["payload"]["business_summary"]
    assert b["payload"]["technical"]["reconcile_spec"]["deduction_period_column"] == "reg_date"
    assert "denominator_dedup_column" not in b["payload"]["technical"]["reconcile_spec"]
    assert "full_day_theory_racks" in revised["factors:" + KEY]["payload"]["business_summary"]
    await request(client, "POST", path + "/analyze")
    reanalyzed = candidates(await request(client, "GET", path))
    assert "full_day_theory_racks" in reanalyzed[KEY + "_f1"]["label"]
    assert "reg_date" in reanalyzed[KEY + "_f2"]["payload"]["business_summary"]
    await change("deduction_date_attribution")
    initial = await change("multi_row_capacity_dedup")
    assert "theory_racks_shift" in initial[KEY + "_f1"]["label"]
    assert "prod_date" in initial[KEY + "_f2"]["payload"]["business_summary"]
    assert "reg_date" not in initial[KEY + "_f2"]["payload"]["business_summary"]


async def test_additive_no_adjustment_has_no_implicit_deduction_or_dedup(iso_env):
    _, client = iso_env
    path, _ = await workspace(client, logistics=True)
    items = candidates(await request(client, "GET", path))
    key = "cand_ops_daily_fact_rate"
    for suffix in ("", "_f1", "_f2"):
        item = items[key + suffix]
        for text in (item["label"], item["payload"]["business_summary"]):
            assert "扣减" not in text and "去重" not in text
            assert "计划达成" not in text and "执行效率" not in text
    assert "pkg_delivered_ok" in items[key + "_f2"]["label"]
    assert "pkg_shipped_ok" in items[key + "_f2"]["label"]


async def test_old_draft_must_be_verified_again_without_rewriting_sealed_check(iso_env):
    session, client = iso_env
    path, _ = await workspace(client)
    for q in (await request(client, "GET", path))["questions"]:
        if q["status"] == "open":
            await answer(client, path, q)
    item = candidates(await request(client, "GET", path))[KEY + "_f2"]
    custom = "按业务确认的净达成率"
    await request(
        client,
        "PATCH",
        path + "/candidates/" + item["id"],
        json={
            "expected_revision": item["revision"],
            "label": custom,
            "business_summary": "本地说明",
        },
    )
    await request(client, "POST", path + "/verify", json={})
    detail = await request(client, "GET", path)
    items = candidates(detail)
    assert items[KEY + "_f2"]["label"] == custom
    assert items[KEY + "_f2"]["payload"]["business_summary"] == "本地说明"
    selection = [
        key for key, c in items.items() if c["status"] != "rejected" and not c["blocks_formal_alert"]
    ]
    await request(
        client,
        "POST",
        path + "/publish",
        json={
            "expected_revision": detail["revision"],
            "request_id": "old",
            "selected_candidate_keys": selection,
        },
    )
    report = await request(
        client,
        "POST",
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": KEY,
            "mode": "diagnose",
            "scope": {"factory_code": "F01", "line_code": "L01"},
            "base_period": "2026-11-23",
            "target_period": "2026-11-30",
            "force_drill": True,
            "expected_values": {"2026-11-23": 72.22, "2026-11-30": 62.22},
            "expected_source": "独立核对",
        },
    )
    assert custom in report["summary_markdown"]

    # Simulate opening a pre-fix auto draft. No local edits, no generation tag and stale text.
    stale = await session.get(ModelingCandidate, item["id"])
    stale.local_override_fields = []
    stale.label = "执行/后端效率因子 (good_racks/planned_racks)"
    stale.provenance = [{k: v for k, v in stale.provenance[0].items() if k != "ratio_role"}]
    stale.payload = {**stale.payload, "business_summary": "good_racks/planned_racks"}
    await session.commit()
    preview = await request(
        client, "POST", path + "/impact-preview", json={"selected_candidate_keys": selection}
    )
    assert any(
        b["code"] == "verification_stale" and b["candidate_key"] == KEY + "_f2" for b in preview["blockers"]
    )
    await request(client, "POST", path + "/verify", json={"candidate_keys": [KEY]})
    after = await request(client, "GET", path)
    assert "scrap_racks" in candidates(after)[KEY + "_f2"]["label"]
    await request(
        client,
        "POST",
        path + "/publish",
        json={
            "expected_revision": after["revision"],
            "request_id": "new",
            "selected_candidate_keys": selection,
        },
    )
    sealed = await request(client, "GET", "/api/monitoring/checks/" + report["diagnosis_run_id"])
    assert sealed["factor_decomposition"] == report["factor_decomposition"]
    assert sealed["summary_markdown"] == report["summary_markdown"]
