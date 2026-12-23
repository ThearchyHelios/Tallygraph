"""Read each surface as a supervisor from detection to genuine recurrence."""
from tests.test_monitoring_review_lifecycle import next_day
from tests.test_monitoring_user_journeys import read, supervisor  # noqa: F401
from tests.test_observation_revisions import C, watch_case  # noqa: F401


async def compare(supervisor, case, *, active, review, pending, recurring=0):
    summary = await read(supervisor, "briefing")
    health = await read(supervisor, f"watches/{case.watch}/health")
    weekly = await read(supervisor, "reports/weekly")
    for counts in (summary["summary_counts"], health, weekly["summary_counts"]):
        assert counts["open_incident_count"] == active
        assert counts["pending_review_count"] == review
        assert counts["followup_count"] == pending
    assert {row["id"] for row in summary["top_incidents"]} == {
        row["incident_id"] for row in weekly["unresolved_items"]
    }
    assert len(weekly["unresolved_items"]) == pending
    assert len(weekly["recurring_issues"]) == recurring
    if recurring:
        row, = weekly["recurring_issues"]
        assert row["incident_count"] == 2 and "L01" in row["scope_label"]
    export = await supervisor.get("reports/weekly?format=markdown")
    assert f"**待闭环/未复核**：{pending} 条" in export.text
    assert f"**其中待复核**：{review} 条" in export.text
    assert f"**尚在跟踪的异常**：{active} 条" in export.text
    return weekly


async def test_rejected_then_recovered_then_recurs(supervisor, watch_case):
    await watch_case.tick(C)
    inc = await watch_case.incident()
    result = await supervisor.post(f"incidents/{inc.id}/actions", json={
        "expected_revision": inc.revision, "action": "reject", "reason": "现场核对，排除停机解释",
    })
    result.raise_for_status()
    await compare(supervisor, watch_case, active=1, review=1, pending=1)
    await next_day(watch_case, 1, normal=False)
    await compare(supervisor, watch_case, active=1, review=1, pending=1)
    for day in (2, 3):
        await next_day(watch_case, day, normal=True)
    await compare(supervisor, watch_case, active=0, review=1, pending=1)
    for day in (4, 5):
        await next_day(watch_case, day, normal=False)
    weekly = await compare(supervisor, watch_case, active=1, review=2, pending=2, recurring=1)
    assert len(weekly["recovered_incidents"]) == 1


async def test_close_without_recovery_is_not_recurrence(supervisor, watch_case):
    await watch_case.tick(C)
    inc = await watch_case.incident()
    result = await supervisor.post(f"incidents/{inc.id}/actions", json={
        "expected_revision": inc.revision, "action": "close", "reason": "主动关闭，读数未恢复",
    })
    result.raise_for_status()
    await compare(supervisor, watch_case, active=0, review=0, pending=0)
    await next_day(watch_case, 1, normal=False)
    await compare(supervisor, watch_case, active=1, review=1, pending=1)


async def test_rolling_report_carries_previous_work_and_export_links_to_it(supervisor, watch_case):
    await watch_case.tick(C)
    inc = await watch_case.incident()
    for day in (1, 2, 3):
        await next_day(watch_case, day, normal=True)
    weekly = await read(supervisor, "reports/weekly?days=1")
    assert not weekly["core_anomalies"]
    row, = weekly["unresolved_items"]
    assert inc.id == row["incident_id"] and row["metric_recovered"]
    assert row["link"] in weekly["markdown"]
    explicit = await read(supervisor, "reports/weekly?start_period=2026-12-03&end_period=2026-12-03")
    assert not explicit["unresolved_items"] and inc.id not in explicit["markdown"]


async def test_three_triggered_days_are_still_one_episode(supervisor, watch_case):
    await watch_case.tick(C)
    for day in (1, 2):
        await next_day(watch_case, day, normal=False)
    assert (await watch_case.incident()).occurrence_count == 3
    await compare(supervisor, watch_case, active=1, review=1, pending=1)
