"""Opt-in model acceptance from a business workbook through a real historical trial.

Run from backend with AGENTLAB_PLAN_LIVE_MODEL and AGENTLAB_PLAN_LIVE_PORT
set for a local, OpenAI-compatible model. All observations are synthetic.
"""
from io import BytesIO

import pytest
from openpyxl import Workbook

from tests.live_plan_api import add_model, ask
from tests.test_attribution_plans import PATH, api
from tests.test_modeling_onboarding import XLSX_MIME, iso_env  # noqa: F401


async def onboard(client, metric, group, measure, kind, unit, rows, totals):
    book = Workbook()
    sheet = book.active
    # A survey workbook may use the same name as an internal query alias.
    sheet.title = "observations" if group == "habitat" else group + "_logs"
    sheet.append(["recorded_on", group, measure])
    for month, values in zip(("04", "05"), rows):
        for day, (member, value) in enumerate(values, 1):
            sheet.append([f"2026-{month}-{day:02}", member, value])
    data = BytesIO()
    book.save(data)
    uploaded = await api(client, "POST", "/api/datasources/upload", data={"name": measure},
                         files={"file": (metric + ".xlsx", data.getvalue(), XLSX_MIME)})
    ws = await api(client, "POST", "/api/modeling/workspaces", json={"name": metric})
    path = "/api/modeling/workspaces/" + ws["id"]
    await api(client, "PATCH", path, json={"source_ids": [uploaded["source"]["id"]],
                                          "business_settings": {"domain_pack": "generic"}})
    await api(client, "POST", path + "/documents", json={"title": metric, "raw_text": f"按月核对{metric}。"})
    refs = [{"period": p, "expected_value": v} for p, v in zip(("2026-04", "2026-05"), totals)]
    await api(client, "POST", path + "/documents", json={
        "title": "独立月报", "doc_role": "reference_answer", "raw_text": "台账核对",
        "structured_tables": [{"sheet": "月报", "columns": list(refs[0]), "rows": refs}],
    })
    await api(client, "PUT", path + "/field-mappings", json={
        "fact_table_name": sheet.title, "date_column": "recorded_on", "object_column": group,
        "numerator_column": measure, "metric_kind": kind, "metric_grain": "month", "metric_unit": unit,
    })
    await api(client, "POST", path + "/verify", json={})
    mapped = await api(client, "GET", path)
    candidate, = [m for m in mapped["candidates"] if m["kind"] == "metric"]

    assert candidate["verification_status"] == "verified", str(candidate["verification_report"])[:1600]
    key = candidate["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": mapped["revision"], "selected_candidate_keys": [key], "request_id": metric,
    })
    catalog = await api(client, "GET", PATH + "/catalog")
    selected = next(m for m in catalog["metrics"] if m["key"] == key)
    assert selected["unit"] == unit and selected["grain"] == "month"
    assert group in {d["key"] for d in selected["dimensions"]}
    return key


@pytest.mark.parametrize("metric,group,measure,kind,unit,rows,totals,question,reason", [
    pytest.param(
        "平均配送用时", "route", "delivery_minutes", "average", "分钟",
        [[("沿江线", 21), ("北环线", 19)], [("沿江线", 31), ("北环线", 21)]], (20, 26),
        "五月平均配送用时变长了。先按线路对比，再把道路绕行列为需要人工核实的假设，给出反例检查。",
        "绕行", id="delivery",
    ),
    pytest.param(
        "返工件数", "workshop", "rework_units", "sum", "件",
        [[("装配", 12), ("成型", 8)], [("装配", 11), ("成型", 18)]], (20, 29),
        "帮我排查五月返工件数上升。先按车间看，再提出一个原料批次变更的假设，人工如何核实反例？",
        "批次", id="manufacturing",
    ),
    pytest.param(
        "观测鸟种数", "habitat", "species", "distinct_count", "种",
        [[("湿地", "白鹭"), ("滩涂", "白鹭"), ("湿地", "野鸭"), ("滩涂", "黑鹳")],
         [("湿地", "白鹭"), ("滩涂", "白鹭"), ("湿地", "野鸭")]], (3, 2),
        "本月观测鸟种数下降了。先按栖息地比较，提出一个观测频次降低的假设，请写清怎么人工核实反例。",
        "频次", id="bird-survey",
    ),
])
async def test_sector_journey(iso_env, metric, group, measure, kind, unit, rows, totals, question, reason):
    session, client, _ = iso_env
    key = await onboard(client, metric, group, measure, kind, unit, rows, totals)
    await add_model(session)
    answer = await ask(client, mode="create", metric_key=key, draft={"title": metric}, message=question)
    usage = answer["audit"]["usage"]
    assert usage["calls"] == 1 and usage["output_tokens"] > 0
    assert answer["references"] == [question] and not (await api(client, "GET", PATH))["plans"]
    proposal = answer["proposal"]
    assert metric in proposal["title"]
    assert "责任" not in proposal["objective"]
    assert group not in answer["reply"] and key not in answer["reply"]
    assert all(node["source"] == question for node in proposal["nodes"])
    by_group, = [n for n in proposal["nodes"] if n["kind"] == "dimension" and n["dimension"] == group]
    hypothesis, = [n for n in proposal["nodes"] if n["kind"] == "hypothesis"]
    assert reason in hypothesis["label"] + hypothesis["description"]
    assert hypothesis["countercheck"] and not hypothesis["evidence_key"]
    saved = await api(client, "POST", PATH, json={"metric_key": key, "draft": proposal})
    assert not saved["issues"] and not saved["active_version"]
    trial = await api(client, "POST", PATH + "/" + saved["id"] + "/trial", json={
        "expected_revision": saved["revision"], "pairs": [{"base_period": "2026-04", "target_period": "2026-05"}],
    })
    run, = trial["runs"]
    assert run["status"] == "passed" and run["draft"] == proposal and not trial["active_version"]
    pair, = run["pairs"]
    assert (pair["base_value"], pair["target_value"]) == pytest.approx(totals)
    results = {r["id"]: r for r in pair["results"]}
    assert results[by_group["id"]]["status"] == "verified"
    assert results[hypothesis["id"]]["status"] == "pending"
