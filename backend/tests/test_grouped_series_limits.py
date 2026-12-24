"""A valid but incomplete list of objects can silently hide a real breach."""
from contextlib import closing
import sqlite3

import pytest
from sqlalchemy import select

from app.data.semantic_metrics import compile_metric_sql
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.monitoring.subjects import canonical_scope_hash, fetch_grouped_metric_series
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_grouped_checks_keep_the_last_object_or_reject_incomplete_results(iso_env, scene):
    session, _, tmp = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    metric.dimensions = [{"key": "account", "label": "服务对象", "column": "visitor"}]
    source = await session.get(DataSource, sid)
    sql, _ = compile_metric_sql(metric, source=source, group_by_date=True, group_by=["account"], limit=10001)
    assert "LIMIT 1000" in sql.upper() and "LIMIT 10001" not in sql.upper()
    query = dict(source=source, metric=metric, base_scope={}, split_dims=["account"], entities=[],
                 date_from="2026-12-22", date_to="2026-12-22", grain="day")
    with closing(sqlite3.connect(tmp / "records.db")) as db, db:
        db.executemany("INSERT INTO facts VALUES ('2026-12-22', 7, ?, 1)", ((f"u{i:05d}",) for i in range(10000)))
    series = await fetch_grouped_metric_series(**query)
    assert len(series) == 10000
    assert series[canonical_scope_hash({"account": "u09999"})][0].value == (1 if scene[0] == "subscriptions" else 7)
    with closing(sqlite3.connect(tmp / "records.db")) as db, db:
        db.execute("INSERT INTO facts VALUES ('2026-12-22', 3, 'zzz', 1)")
    with pytest.raises(ValueError, match="上限"):
        await fetch_grouped_metric_series(**query)
