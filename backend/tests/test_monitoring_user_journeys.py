"""A supervisor's journey across the scheduler, reviews, briefing and exported reports."""
from datetime import timedelta
from io import BytesIO
import sqlite3

from docx import Document
from httpx import ASGITransport, AsyncClient
import pytest

from app.db.base import SessionLocal, utcnow
from app.db.models_monitoring import MetricIncident, MetricObservation
from app.main import app
from tests.test_monitoring_cases import review_body
from tests.test_observation_revisions import B, C, watch_case  # noqa: F401


@pytest.fixture
async def supervisor(watch_case):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/") as client:
        yield client


async def read(client, path):
    res = await client.get(path)
    assert res.is_success, res.text
    return res.json()


def another_low_day(case):
    # Only the upstream workbook changes. No edits to the application's observations.
    with sqlite3.connect(case.path) as source:
        source.executemany("INSERT INTO mfg_shift_prod VALUES (?,?,?,?,?,?,?,?,?,?)", [
            ("pa", C, "F01", "L01", "DAY", C + " 08:00:00+08:00", C + " 20:00:00+08:00", 66, 150, 180),
            ("pb", C, "F01", "L01", "NIGHT", C + " 20:00:00+08:00", "2026-12-02 07:30:00+08:00", 50, 150, 180),
        ])
        source.executemany("INSERT INTO mfg_scrap_log VALUES (?,?,?,?,?,?,?)", [
            ("sa", C, C, "F01", "L01", "DAY", 2), ("sb", C, C, "F01", "L01", "NIGHT", 2),
        ])


@pytest.mark.parametrize("outage", [False, True])
async def test_resume_preserves_streak(supervisor, watch_case, outage):
    another_low_day(watch_case)
    if not outage:
        await watch_case.tick(C)
    await watch_case.tick("2026-12-02")
    await watch_case.tick("2026-12-02", 9)
    health = await read(supervisor, f"watches/{watch_case.watch}/health")
    assert health["open_incident_count"] == 1, health
    for period, streak in [(B, 2), (C, 3)]:
        row, = await watch_case.rows(period)
        assert row.breached and row.consecutive_breach_count == streak
    inc = await watch_case.incident()
    assert (inc.first_period, inc.latest_period) == (B, C)


@pytest.mark.parametrize("reject", [False, True])
async def test_review_does_not_split_continuous_breach(supervisor, watch_case, monkeypatch, reject):
    monkeypatch.setenv("AGENTLAB_MONITORING_CASES", "1")
    await watch_case.tick(C)
    inc = await watch_case.incident()
    if reject:
        source, = (await read(supervisor, "cases"))["sources"]
        payload = dict(review_body(source), verdict="rejected", reason_codes=["mix"], basis="现场记录不支持组成变化")
        response = await supervisor.post(f"incidents/{inc.id}/cases", json=payload,
                                         headers={"Idempotency-Key": "reject-cause"})
        assert response.status_code == 200 and response.json()["case_type"] == "counterexample"
    for day in (B, C):
        if day == C:
            another_low_day(watch_case)
            await watch_case.tick("2026-12-02")
        current = await watch_case.incident()
        assert current.id == inc.id and not current.metric_recovered and current.latest_period == day
        assert (await read(supervisor, f"watches/{watch_case.watch}/health"))["open_incident_count"] == 1
        assert [r["id"] for r in (await read(supervisor, "briefing"))["top_incidents"]] == [inc.id]
        weekly = await read(supervisor, "reports/weekly")
        assert [i["incident_id"] for i in weekly["unresolved_items"]] == [inc.id]
        assert not weekly["recurring_issues"]


async def fill_weekly_history(first, closed, missing):
    now = utcnow()
    # Seed the high-volume history only. Use the authorized endpoints for every read.
    async with SessionLocal() as session:
        for i in range(closed):
            session.add(MetricIncident(
                id=f"closed{i}", episode_key=f"episode{i}", watch_id=first.watch_id, watch_version=1,
                metric_key=first.metric_key, scope_hash=f"sc{i}", scope_label=f"line{i}",
                state="closed", resolution_state="confirmed", metric_recovered=True,
                summary_title=f"已结束{i}", first_period=B, latest_period=B,
                last_seen_at=now + timedelta(seconds=i + 1),
            ))
        for i in range(missing):
            session.add(MetricObservation(
                watch_id=first.watch_id, version=1, scope_hash=f"missing{i}", scope_payload={"line": str(i)},
                period_start=B, period_end=B, input_digest=f"input{i}", gate_status="missing_data",
            ))
        await session.commit()


@pytest.mark.parametrize("closed,missing", [(198, 19), (199, 20), (200, 21)])
async def test_supervisor_export_counts_every_item(supervisor, watch_case, closed, missing):
    await watch_case.tick(C)
    first = await watch_case.incident()
    confirm = await supervisor.post(f"incidents/{first.id}/actions", json={
        "expected_revision": first.revision, "action": "confirm", "reason": "现场已核对，指标尚未恢复",
        "evidence_refs": ["工单-213"],
    })
    assert confirm.is_success and confirm.json()["resolution_state"] == "confirmed"
    await fill_weekly_history(first, closed, missing)
    brief = await read(supervisor, "briefing")
    assert brief["summary_counts"]["quality_issue_count"] == missing
    assert brief["summary_counts"]["recovered_count"] == closed
    assert (await read(supervisor, f"watches/{first.watch_id}/health"))["open_incident_count"] == 1
    weekly = await read(supervisor, "reports/weekly")
    assert len(weekly["core_anomalies"]) == closed + 1
    assert not weekly["recurring_issues"]  # independent objects do not constitute recurrences
    assert weekly["summary_counts"] == {"open_incident_count": 1, "pending_review_count": 0, "followup_count": 1}
    assert len(weekly["data_quality_issues"]) == missing
    assert {row["scope_label"] for row in weekly["data_quality_issues"]} == {f"line={i}" for i in range(missing)}
    assert all(row["reason"] and row["scope_label"] for row in brief["quality_alerts"])
    assert weekly["overall_changes"][0]["quality_blocked_count"] == missing
    assert [item["incident_id"] for item in weekly["unresolved_items"]] == [first.id]
    export = await supervisor.get("reports/weekly?format=markdown")
    assert export.is_success
    for text in [weekly["markdown"], export.text]:
        assert "None" not in text
        for i in range(missing):
            assert f"（line={i}）" in text
        assert f"**本周期异常事件**：{closed + 1} 条" in text
        assert f"**已恢复**：{closed} 条" in text
        assert "**待闭环/未复核**：1 条" in text
        assert f"**数据质量问题**：{missing} 条" in text


async def test_downloaded_operator_guide_uses_net_factor(supervisor):
    res = await supervisor.get("http://test/api/modeling/samples/mfg_teep_pack/download/spec_docx")
    res.raise_for_status()
    formula = next(p.text for p in Document(BytesIO(res.content)).paragraphs if "构成因子关系" in p.text)
    assert "scrap_racks" in formula or "净良品" in formula, formula
