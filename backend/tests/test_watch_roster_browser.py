"""An authorized business user reviews, adds and removes named objects on an existing watch."""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_watch_roster_in_browser(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    await prepare_guide(iso_env, scene)
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    label = {"retail": "付款客户", "support": "服务客户", "subscriptions": "付费会员"}[scene[0]]
    metric.dimensions = [dict(key="account", label=label, column="visitor")]
    for key, name, options in (
        ("limited", "只核对一位", dict(object_snapshot=[dict(account="m1")], max_objects=1)),
        ("legacy", "未核定", dict(object_snapshot=[])),
    ):
        session.add(MetricWatch(
            id=key, owner="reader", name=name + label, metric_key=metric.key,
            draft_config=dict(
                metric_key=metric.key, explicit_all_scope=True, grain="day", scope={},
                monitoring_target=dict(mode="per_object", split_by=["account"], new_object_policy="require_approval",
                                       **options),
                baseline=dict(kind="previous_period"), rule=dict(threshold_delta=1, recover_abs=0),
            ),
        ))
    await session.commit()
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "watch-roster" / scene[0]
    out.mkdir(exist_ok=True, parents=True)
    admin = await auth_env.turn_on_local(admin="editor", password=uuid4().hex)
    try:
        password = uuid4().hex
        await auth_env.make_user("reader", "user", password=password)
        monkeypatch.setenv("AGENTLAB_WATCH_LOGIN", password)
        await _run_browser(out, scene[0], label, script="check-watch-roster.mjs")
    finally:
        await admin.aclose()
        remember_settings({})
