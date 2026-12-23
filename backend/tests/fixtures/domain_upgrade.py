"""Worker for test_domain_upgrade. Each invocation imports just one application revision."""
import asyncio
from io import BytesIO
import json
from pathlib import Path
import sys

from httpx import ASGITransport, AsyncClient
from openpyxl import Workbook

import app
from app.core.config import settings
from app.db.base import create_schema, engine
from app.main import app as api

SCOPE = {"zone": "East", "depot": "W1"}
CHECKS = "/api/monitoring/checks"
WORKSPACES = "/api/modeling/workspaces"
WATCHES = "/api/monitoring/watches"
BASE, TARGET, INVALID = "2026-04-08", "2026-04-15", "2026-04-16"


async def request(client, method, path, **kwargs):
    res = await client.request(method, path, **kwargs)
    assert res.is_success, (path, res.status_code, res.text[:900])
    return res.json()


async def publish(client):
    book = Workbook()
    sheet = book.active
    sheet.title = "deliveries"
    sheet.append(["biz_date", "zone", "depot", "on_time", "orders"])
    for day in range(1, 18):
        when = f"2026-04-{day:02d}"
        sheet.append([when, "East", "W1", {TARGET: 75, INVALID: 125}.get(when, 95), 100])
    data = BytesIO()
    book.save(data)
    source = await request(client, "POST", "/api/datasources/upload", data={"name": "old_deliveries"}, files={
        "file": ("shipments.xlsx", data.getvalue(),
                 "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    })
    ws = await request(client, "POST", WORKSPACES, json={"name": "仓库准时配送", "domain_label": "物流"})
    path = WORKSPACES + "/" + ws["id"]
    await request(client, "PATCH", path, json={"source_ids": [source["source"]["id"]]})
    await request(client, "POST", path + "/documents", json={
        "title": "时效", "raw_text": "按业务日统计各仓库准时率，以准时订单数除以当日订单总数。"
    })
    refs = [dict(period=d, expected_value=v, **SCOPE) for d, v in ((BASE, 95), (TARGET, 75))]
    await request(client, "POST", path + "/documents", json={
        "title": "独立日结", "doc_role": "reference_answer", "raw_text": "配送日报",
        "structured_tables": [{"sheet": "对账", "columns": list(refs[0]), "rows": refs}],
    })
    detail = await request(client, "PUT", path + "/field-mappings", json={
        "fact_table_name": "deliveries", "date_column": "biz_date", "parent_object_column": "zone",
        "object_column": "depot", "numerator_column": "on_time", "denominator_column": "orders",
        "denominator_is_capacity_ceiling": False,
    })
    for q in detail["questions"]:
        if q["status"] == "open":
            await request(client, "POST", path + f"/questions/{q['id']}/resolve", json={
                "expected_revision": q["revision"], "action": "answer", "selected_option": q["recommended_option"],
            })
    await request(client, "POST", path + "/verify", json={})
    detail = await request(client, "GET", path)
    metric, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    assert metric["verification_status"] == "verified", metric["verification_report"]
    key = metric["candidate_key"]
    await request(client, "POST", path + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [key], "request_id": "old-deliveries",
    })
    watch = await request(client, "POST", path + "/watch-draft", json={
        "name": "东区仓库准时率", "candidate_key": key, "scope": SCOPE,
    })
    return {"path": path, "metric_key": key, "watch": WATCHES + "/" + watch["watch"]["id"]}


async def diagnose(client, state, target):
    return await request(client, "POST", CHECKS + "?background=false", json={
        "metric_key": state["metric_key"], "scope": SCOPE, "mode": "diagnose",
        "base_period": BASE, "target_period": target, "investigation_mode": "deterministic",
    })


async def persisted(client, state):
    detail = await request(client, "GET", state["path"])
    metric, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    tech = metric["payload"]["technical"]
    versions = await request(client, "GET", state["watch"] + "/versions")
    version, = versions["items"]
    assert version["version"] == 1
    assert version["reconcile_spec"]["physical_bounds"] == [0, 100]
    assert tech["reconcile_spec"]["physical_bounds"] == [0, 100]
    assert detail["active_snapshot_version"] == 1
    report = await request(client, "GET", CHECKS + "/" + state["run"])
    assert (report["base_value"], report["target_value"], report["delta"]) == (95, 75, -20)
    assert report["verified_claims"]
    return {"versions": versions, "snapshots": detail["snapshots"], "plan": tech["reconcile_spec"],
            "sql": tech["sql_template"], "body": report["summary_markdown"], "claims": report["verified_claims"],
            "metric_version": report["metric_version"], "definition_hash": report["definition_hash"],
            "manifest_hash": report["manifest_hash"]}


async def replay(client, state):
    result = await request(client, "POST", state["watch"] + "/replay", json={
        "version": 1, "start_period": TARGET, "end_period": INVALID, "run_reconciliation": True,
    })
    assert result["version"] == 1 and result["read_only"] and not result["notifications_sent"]
    assert result["reconciliation_executed"] and result["data_quality_blocked_count"] == 1
    valid, invalid = result["daily_details"]
    assert valid["period"] == TARGET and valid["value"] == 75 and valid["delta_vs_actual_base"] == -20
    assert valid["trust_level"] == "verified_trusted"
    assert invalid["period"] == INVALID and invalid["trust_level"] == "blocked_calc_error", invalid
    return [{k: row[k] for k in ("period", "value", "gate_status", "trust_level")} for row in (valid, invalid)]


async def run(step):
    assert Path(app.__file__).resolve().parent == Path.cwd() / "app"
    settings.ensure_dirs()
    record = Path(settings.data_dir) / "old-publication.json"
    await create_schema(engine)
    async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test",
                           headers={"x-agentlab-request": "1"}) as client:
        if step == "legacy":
            state = await publish(client)
            old = await diagnose(client, state, TARGET)
            assert old["status"] == "completed" and old["trust_level"] == "verified_trusted", old["summary_markdown"]
            state["run"] = old["diagnosis_run_id"]
            state["original"] = await persisted(client, state)
            state["replay"] = await replay(client, state)
            record.write_text(json.dumps(state))
        else:
            state = json.loads(record.read_text())
            assert await persisted(client, state) == state["original"]
            if step == "upgrade":
                renewed = await request(client, "POST", CHECKS + "/" + state["run"] + "/reevaluate",
                                        json={"reason": "核对升级前后口径"})
                state["new"] = renewed["diagnosis_run_id"]
                assert state["new"] != state["run"]
                record.write_text(json.dumps(state))
                blocked = await diagnose(client, state, INVALID)
                assert blocked["status"] == "blocked_by_data_quality"
                assert "physical_out_of_bounds" in blocked["reconciliation"]["blocker_codes"]
                assert await replay(client, state) == state["replay"]
            updated = await request(client, "GET", CHECKS + "/" + state["new"])
            assert updated["reevaluation_audit"]["original_run_id"] == state["run"]
            assert updated["delta"] == -20 and updated["trust_level"] == "verified_trusted"
            assert await persisted(client, state) == state["original"]
            if step == "restart":
                # Reviewing a legacy workspace without changing its mappings must
                # not silently convert a bounded share into an unbounded ratio.
                await request(client, "POST", state["path"] + "/analyze")
                after = await persisted(client, state)
                changed = [k for k, value in after.items() if value != state["original"][k]]
                assert not changed, f"Original publication or history changed on review: {changed}"
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1]))
