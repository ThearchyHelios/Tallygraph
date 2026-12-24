"""Only verified history and the selected metric's business time can guide a watch."""
from contextlib import closing
from datetime import date, timedelta
import sqlite3

import pytest
from sqlalchemy import select

from app.db.models_metrics import SemanticMetric
from tests.test_calendar_comparability import register
from tests.test_chat_metric_set import setup_metrics
from tests.test_definition_guide import CASES
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_scope_history_distinguishes_unavailable_from_empty_and_pins_the_key(iso_env, scene, monkeypatch):
    from app.monitoring import subjects

    session, client, _ = iso_env
    await setup_metrics(iso_env, scene)
    await register(session, "eligible_total", {"timezone": "Europe/Paris"})
    await session.commit()
    path = "/api/monitoring/metrics/"
    key = "eligible_total/context"
    data = (await client.get(path + key)).json()
    assert data["history_status"] == "complete" and data["date_range"]["total_periods"] == 2
    assert data["published_timezone"] == "Europe/Paris"
    assert not (await client.get(path + scene[1] + "/context")).is_success
    assert not (await client.get(path + "unconfirmed/context")).is_success

    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    metric.filter_sql = "amount < 0"
    await session.commit()
    empty = (await client.get(path + key)).json()
    assert not empty["has_data"] and empty["history_status"] == "complete"

    async def offline(*args, **kwargs):
        raise OSError("cannot connect")

    monkeypatch.setattr(subjects, "run_query", offline)
    unavailable = (await client.get(path + key)).json()
    assert unavailable["history_status"] == "unavailable" and "暂时无法核对" in unavailable["empty_hint"]
    assert "cannot connect" not in str(unavailable)


@pytest.mark.parametrize("extra", [0, 1])
async def test_bounded_history_keeps_latest_period_and_proves_if_more_exist(iso_env, extra):
    _, client, tmp = iso_env
    await setup_metrics(iso_env, CASES[0])
    last = date(2026, 12, 21)
    with closing(sqlite3.connect(tmp / "records.db")) as db, db:
        db.executemany("INSERT INTO facts VALUES (?,1,'m1',1)",
                       [((last - timedelta(days=i)).isoformat(),) for i in range(2, 500 + extra)])
    data = (await client.get("/api/monitoring/metrics/eligible_total/context")).json()
    assert data["date_range"]["max_date"] == last.isoformat()
    assert data["date_range"]["min_date"] == (last - timedelta(days=499)).isoformat()
    assert data["date_range"]["total_periods"] == 500
    assert data["history_status"] == ("limited" if extra else "complete")

    session = iso_env[0]
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    metric.calc_mode = "sql_template"
    metric.sql_template = "SELECT {{select_dims}} SUM(amount) FROM facts {{where}} {{group_by}}"
    await session.commit()
    custom = (await client.get("/api/monitoring/metrics/eligible_total/context")).json()
    if extra:
        assert custom["history_status"] == "unavailable" and not custom["date_range"]["max_date"]
    else:
        assert custom["date_range"] == data["date_range"]
    metric.sql_template += " {{order_by}}"
    await session.commit()
    ordered = (await client.get("/api/monitoring/metrics/eligible_total/context")).json()
    assert ordered["date_range"] == data["date_range"]
