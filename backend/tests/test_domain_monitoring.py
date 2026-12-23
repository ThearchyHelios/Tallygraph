"""Independent CRM and retail checks using non-ratio measures and composite objects."""

import json
import sqlite3

import pytest

from app.data.semantic_metrics import create_metric
from app.monitoring.claims import validate_narrative_claims
from app.monitoring.subjects import parent_dims_for_metric, resolve_canonical_object_scope
from tests.fixtures.sources import sqlite_source
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,unit,expression,base,target,delta",
    (
        # SLA and 设备 used to silently switch on logistics or factory guidance.
        ("SLA 客户跟进量", "次", "COUNT(*)", 4, 3, -1),
        ("自助设备销售额", "元", "SUM(amount)", 125, 105, -20),
    ),
)
async def test_business_user_check_and_ask_with_composite_scope(iso_env, name, unit, expression, base, target, delta):
    session, client, tmp_path = iso_env
    db = tmp_path / "records.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE records (biz_dt TEXT, grade_code TEXT, desk_code TEXT, amount INTEGER)")
        conn.executemany(
            "INSERT INTO records VALUES (?, ?, ?, ?)",
            [(f"2026-04-{day:02d}", grade, desk, amount)
             for day in range(1, 16)
             for grade, desk, amount in (("East", "01", 10), ("West", "01", 20),
                                         ("East", "02", 15), ("West", "02", 80))
             if not (day == 15 and grade == "West" and desk == "01")],
        )
    sid = await sqlite_source("business", db, schema=True)
    metric, source = await create_metric(session, {
        "key": "regional_total", "name": name, "unit": unit, "source_id": sid,
        "calc_mode": "expression", "table_name": "records", "sql_expression": expression,
        "date_column": "biz_dt", "default_time_grain": "day", "status": "enabled",
        "dimensions": [
            {"key": "grade_code", "label": "门店等级", "column": "grade_code"},
            {"key": "desk_code", "label": "服务台", "column": "desk_code"},
        ],
    })
    await session.commit()
    # Missing "West / 01" on the target date cannot turn "01" into a unique desk.
    assert parent_dims_for_metric(metric, "desk_code") == ["grade_code"]
    _, ambiguous = await resolve_canonical_object_scope(
        metric=metric, source=source, scope={"desk_code": "01"},
    )
    assert set(ambiguous["grade_code"]) == {"East", "West"}

    result = await client.post("/api/monitoring/checks?background=false", json={
        "metric_key": "regional_total", "scope": {}, "mode": "diagnose", "force_drill": True,
        "base_period": "2026-04-08", "target_period": "2026-04-15",
        "expected_values": {"2026-04-08": base, "2026-04-15": target}, "expected_source": "业务日报",
    })
    assert result.status_code == 200, result.text
    report = result.json()
    sheet = report["check_sheet"]
    assert sheet["status"] == "verified"
    assert sheet["delta_unit"] == unit
    assert sheet["period_delta"]["delta"] == delta
    assert report["fact_card"]["domain_family"] == "general"
    prose = json.dumps([sheet, report["summary_markdown"], report["conclusions"], report["fact_card"]], ensure_ascii=False)
    for unrelated in ("排产", "维修工单", "承运商", "发运", "停机", "产能", "分子", "分母", "个百分点"):
        assert unrelated not in prose
    run = report["diagnosis_run_id"]
    response = await client.post(f"/api/monitoring/checks/{run}/ask", json={"question": "服务台呢？"})
    assert response.status_code == 200, response.text
    answer = response.json()
    slices = [p for p in answer["frozen_evidence"] if p["kind"] == "dimension_slice" and p["dimension"] == "服务台"]
    assert any(p["contribution"] == f"{delta:+.2f} {unit}" for p in slices)
    assert "个百分点" not in answer["answer_markdown"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "grain,unit,request_text,cron,expected_threshold",
    (
        ("week", "次", "检查客户回访下降12次", "0 8 * * 1", 12),
        ("month", "元", "检查门店销售额下降25.5元", "0 8 1 * *", 25.5),
        ("week", "次", "每周三下午2:30检查客户回访下降十六次", "30 14 * * 3", 16),
        ("month", "元", "每月2号9点检查门店销售额下降20元", "0 9 2 * *", 20),
    ),
)
async def test_natural_language_watch_keeps_declared_grain_and_absolute_unit(
    iso_env, grain, unit, request_text, cron, expected_threshold,
):
    session, client, tmp_path = iso_env
    db = tmp_path / "business.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE changes (biz_dt TEXT, amount INTEGER)")
        conn.executemany("INSERT INTO changes VALUES (?, ?)", [("2026-04-01", 300), ("2026-05-01", 200)])
    sid = await sqlite_source("business", db, schema=True)
    await create_metric(session, {
        "key": "business_total", "name": "客户回访" if unit == "次" else "门店销售额",
        "unit": unit, "source_id": sid, "status": "enabled", "calc_mode": "expression",
        "table_name": "changes", "sql_expression": "SUM(amount)", "date_column": "biz_dt",
        "default_time_grain": grain,
    })
    await session.commit()
    result = await client.post("/api/monitoring/watches/parse-nl", json={"prompt": request_text})
    assert result.status_code == 200, result.text
    draft = result.json()
    assert draft["scope_valid"] and not draft["auto_activated"]
    cfg = draft["draft_config"]
    assert cfg["metric_key"] == "business_total"
    assert cfg["grain"] == grain and cfg["schedule"]["cron"] == cron
    assert cfg["baseline"]["kind"] == "previous_period"
    assert cfg["rule"]["change_unit"] == "abs" and cfg["rule"]["threshold_delta"] == expected_threshold
    assert "recover_abs" in cfg["rule"] and "recover_pp" not in str(draft["ambiguities"])
    if request_text.startswith("检查"):
        assert any(a.get("default_applied") == cron for a in draft["ambiguities"])
    preview = await client.post("/api/monitoring/watches/preview-draft", json={"config": cfg})
    assert preview.status_code == 200 and preview.json()["valid"], preview.text
    assert preview.json()["next_check_at_preview"]
    fixed = await client.post("/api/monitoring/watches/parse-nl", json={
        "prompt": f"低于15{unit}告警", "preferred_metric_key": "business_total",
    })
    cfg = fixed.json()["draft_config"]
    assert cfg["baseline"]["kind"] == "fixed_threshold" and cfg["rule"]["threshold"] == 15
    wrong = await client.post("/api/monitoring/watches/parse-nl", json={
        "prompt": "下降5个百分点告警", "preferred_metric_key": "business_total",
    })
    warnings = wrong.json()["ambiguities"]
    assert any(row.get("blocking") and row["field"] == "rule.change_unit" for row in warnings)


@pytest.mark.asyncio
async def test_cross_month_peer_and_history_use_full_prior_months_and_keep_parent(iso_env):
    session, client, tmp_path = iso_env
    db = tmp_path / "revenue.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sales (dt TEXT, market TEXT, desk TEXT, paid INTEGER)")
        conn.executemany("INSERT INTO sales VALUES (?, ?, ?, ?)", [
            ("2026-02-15", "West", "02", 93), ("2026-03-20", "West", "02", 99),
            ("2026-04-30", "West", "02", 100),
            ("2026-05-01", "West", "02", 5), ("2026-05-31", "West", "02", 85),
            ("2026-05-29", "West", "01", 30), ("2026-05-29", "East", "01", 700),
        ])
    sid = await sqlite_source("sales", db, schema=True)
    await create_metric(session, {
        "key": "monthly_sales", "name": "收银金额", "unit": "元", "source_id": sid,
        "calc_mode": "expression", "table_name": "sales", "sql_expression": "SUM(paid)",
        "date_column": "dt", "default_time_grain": "month", "status": "enabled",
        "dimensions": [
            {"key": "market", "label": "区域", "column": "market"},
            {"key": "desk", "label": "服务台", "column": "desk"},
        ],
    })
    await session.commit()
    result = await client.post("/api/monitoring/checks?background=false", json={
        "metric_key": "monthly_sales", "scope": {"market": "West", "desk": "02"},
        "mode": "diagnose", "force_drill": True, "base_period": "2026-04", "target_period": "2026-05",
        "expected_values": {"2026-04": 100, "2026-05": 90}, "expected_source": "月报",
    })
    assert result.status_code == 200, result.text
    report = result.json()
    assert report["target_value"] == 90 and report["check_sheet"]["status"] == "verified"
    endpoint = f"/api/monitoring/checks/{report['diagnosis_run_id']}/ask"
    question = "其他服务台如何？近三个月是否反复发生？"
    sealed = (await client.post(endpoint, json={"question": question})).json()
    assert sealed["live_exploration_offered"] and not sealed["live_exploration_executed"]
    live = await client.post(endpoint, json={"question": question, "allow_live_exploration": True})
    assert live.status_code == 200, live.text
    findings = {item["kind"]: item for item in live.json()["live_exploration"]}
    assert "peer_comparison" in findings, (report["scope_label"], findings)
    peers = findings["peer_comparison"]
    assert peers["scope_used"] == {"market": "West"}
    assert {row["object"]: row["value"] for row in peers["peers"]} == {"01": 30, "02": 90}
    history = findings["recurrence_90d_scan"]
    assert history["window"] == "2026-02-01 ~ 2026-04-30"
    assert history["total_periods_scanned"] == 3
    assert history["similar_anomaly_days"] == [{"period": "2026-02", "value": 93}]


def test_claim_guard_uses_business_labels_and_small_values_in_declared_units():
    rule = dict(metric_name="销售额", unit="元", delta=-1, allowed_numbers=[-1, 9, 10])
    for labels in [("服务台", "门店"), ("班次", "产线"), ("门店（北）", "服务组")]:
        text = f"{labels[0]}和{labels[1]}贡献相加"
        violations = validate_narrative_claims(text, dimension_labels=labels, **rule)
        assert "cross_dimension_additive_error" in {issue["code"] for issue in violations}
    violations = validate_narrative_claims("销售额下降2元", **rule)
    assert "ungrounded_number" in {issue["code"] for issue in violations}
