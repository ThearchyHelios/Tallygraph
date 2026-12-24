"""Two real calculations can share a metric while a same-name workflow stays independent."""
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.db.models import AuditEvent, Run, WorkflowVersion
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


LABELS = {
    "retail": ("人均实收金额", "每百元实收订单量", "退款笔数"),
    "support": ("人均解决工单量", "每百件已解决工单服务人数", "新增工单量"),
    "subscriptions": ("活跃会员占比", "会员人均付费额", "注册人数"),
}


async def _seed(iso_env, scene):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    industry, _, unit, expression, *_ = scene
    first, second, separate = LABELS[industry]
    labels = dict(first_parent=first, second_parent=second, separate=separate, retired_metric="历史统计")

    async def create(key, sql, *, enabled=True, eligible=True, links=()):
        result = await client.post("/api/semantic-metrics", json=dict(
            key=key, name=labels[key], source_id=sid, table_name="facts", date_column="biz_day",
            filter_sql="eligible = 1" if eligible else "", sql_expression=sql,
            status="enabled" if enabled else "disabled", links=links,
        ))
        assert result.status_code == 201, result.text

    people = "COUNT(DISTINCT visitor)"
    first_sql = f"SUM(amount) * 1.0 / NULLIF({people}, 0)"
    second_sql = f"{'COUNT(*)' if industry == 'retail' else people} * 100.0 / NULLIF(SUM(amount), 0)"
    if industry == "subscriptions":
        first_sql = f"COUNT(DISTINCT CASE WHEN eligible = 1 THEN visitor END) * 100.0 / NULLIF({people}, 0)"
        second_sql = f"SUM(amount) * 1.0 / NULLIF({people}, 0)"
    await create("separate", {"retail": "SUM(CASE WHEN eligible = 0 THEN 1 ELSE 0 END)",
                              "support": "SUM(amount)", "subscriptions": people}[industry], eligible=False)
    await create("retired_metric", expression, enabled=False)
    await create("first_parent", first_sql, eligible=industry != "subscriptions", links=[
        dict(kind="factor", target_metric_key="eligible_total", status="confirmed", role="numerator"),
        dict(kind="factor", target_metric_key="separate", status="proposed", role="component"),
    ])
    await create("second_parent", second_sql, links=[
        dict(kind="factor", target_metric_key="eligible_total", status="verified", role="denominator"),
    ])
    shared = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    assert shared.unit == unit and shared.version == 1
    result = await client.put("/api/semantic-metrics/" + shared.id, json=dict(expected_version=1, links=[
        dict(kind="upstream_driver", target_metric_key="first_parent", status="confirmed", lag_periods=1),
    ]))
    assert result.status_code == 200 and result.json()["metric"]["version"] == 2, result.text
    return labels


async def _assets(session):
    # Read the stored rows afresh, including revisions, identities and relation approvals.
    rows = {}
    for model in (SemanticMetric, WorkflowVersion, MetricWatch, Run):
        rows[model] = (await session.execute(select(model.__table__).order_by(model.id))).all()
    rows[AuditEvent] = (await session.scalars(select(AuditEvent.id).filter_by(
        subject_kind="business_definition").order_by(AuditEvent.id))).all()
    await session.rollback()
    return rows


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_shared_factor_and_workflow_stay_distinct_in_both_trees(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    labels = await _seed(iso_env, scene)
    industry, name, *_ = scene
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "tree" / industry
    out.mkdir(parents=True, exist_ok=True)
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=password)
    try:
        await auth_env.make_user("reader", "user", password=password)
        result = await admin.put("/api/auth/settings", json={"user_can_chat": True})
        assert result.is_success and result.json()["user_can_chat"]
        monkeypatch.setenv("AGENTLAB_DIRECTORY_LOGIN", password)
        monkeypatch.setenv("AGENTLAB_TREE_LABELS", json.dumps(labels, ensure_ascii=False))
        before = await _assets(session)
        assert len(before[SemanticMetric]) == 6 and before[WorkflowVersion]
        await _run_browser(out, industry, name, script="check-metric-tree.mjs")
        assert await _assets(session) == before
    finally:
        await admin.aclose()
        remember_settings({})
