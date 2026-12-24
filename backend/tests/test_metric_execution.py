"""Formal reads must execute the exact published selection with live access."""
import json

import pytest
from sqlalchemy import select

from app.chat import meaning, metric_choice
from app.db.models_metrics import SemanticMetric
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.tools.metrics import run_metric_query
from app.tools.registry import ToolContext
from tests.test_calendar_comparability import register
from tests.test_chat_metric_set import setup_metrics
from tests.test_definition_guide import CASES
from tests.test_ledger_nlchange import _acting
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def query_scope(metric):
    return metric_choice.bind(dict(start="2026-12-20", end="2026-12-20", grain="total"), metric)


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_bound_tool_rejects_alternate_metric_and_stale_siblings(iso_env, scene):
    session, _, _ = iso_env
    await setup_metrics(iso_env, scene)
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    other = await session.scalar(select(SemanticMetric).filter_by(key="other_total"))
    scope = query_scope(metric)
    ctx = ToolContext(run_options={meaning.OPTION: scope})
    with _acting("reader"):
        raw = await run_metric_query(ctx, metric.key)
        assert json.loads(raw)["rows"] == [[1 if scene[0] == "subscriptions" else 53]]
        assert "查询失败" in await run_metric_query(ctx, other.key)
        bad_key = ToolContext(run_options={meaning.OPTION: {**scope, "metric_key": other.key}})
        assert "查询失败" in await run_metric_query(bad_key, other.key)
        group = dict(start=scope["start"], end=scope["end"], grain=scope["grain"],
                     metrics=[metric_choice.bind({}, m) for m in (metric, other)])
        together = ToolContext(run_options={meaning.OPTION: group})
        assert json.loads(await run_metric_query(together, metric.key))["rows"]
        other.version += 1
        await session.commit()
        assert "查询失败" in await run_metric_query(together, metric.key)
    with _acting("other"):
        assert "没有权限" in await run_metric_query(ctx, metric.key)


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_diagnosis_rejects_stale_unpublished_or_incomparable_reference_before_data_reads(
    iso_env, scene, monkeypatch,
):
    from app.api import deps
    from app.monitoring import diagnose

    session, _, _ = iso_env
    await setup_metrics(iso_env, scene)
    request = dict(base_period="2026-12-20", target_period="2026-12-21", mode="check",
                   principal=deps.current_principal())

    async def must_not_read(*args, **kwargs):
        pytest.fail("An invalid choice cannot enter reconciliation")

    monkeypatch.setattr(diagnose, "reconcile_metric_periods", must_not_read)
    for key, ref in (("unconfirmed", None), ("eligible_total", "unconfirmed"), (scene[1], None)):
        with pytest.raises(ValueError):
            await execute_metric_diagnosis(session, DiagnosisRequest(metric_key=key, reference_metric_key=ref, **request))
    await register(session, "other_total", {"timezone": "America/Los_Angeles"})
    with pytest.raises(ValueError, match="日历|时区"):
        await execute_metric_diagnosis(session, DiagnosisRequest(
            metric_key="eligible_total", reference_metric_key="other_total", **request))
