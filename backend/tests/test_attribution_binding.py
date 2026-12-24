"""A diagnosis must not rediscover a different metric after the first reconciliation."""
import pytest
from sqlalchemy import select

from app.db.models_metrics import SemanticMetric
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from tests.test_calendar_comparability import register
from tests.test_chat_metric_set import setup_metrics
from tests.test_definition_guide import CASES
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
@pytest.mark.parametrize("change", ["source_access", "revision", "calendar"])
async def test_analysis_rechecks_live_root_and_children_before_loading_values(iso_env, scene, change, monkeypatch):
    from agentlab_harness import attribution

    session, _, _ = iso_env
    sid, _, _ = await setup_metrics(iso_env, scene)
    if change == "calendar":
        row = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
        row.links = [dict(kind="factor", target_metric_key="other_total", status="confirmed", role="multiplier")]
        await register(session, "other_total", {"business_day_cutoff_hour": 6})
        await session.commit()
    if change == "source_access":
        ontology = await attribution.build_attribution_ontology(session, allowed_source_ids=set())
        assert sid not in ontology.sources_by_id
        assert not ontology.metrics_by_key
        return

    read = attribution.build_attribution_ontology

    async def after_reconciliation(*args, **kwargs):
        ontology = await read(*args, **kwargs)
        if change == "revision":
            ontology.metrics_by_key["eligible_total"].version += 1
        return ontology

    async def must_not_query(*args, **kwargs):
        pytest.fail("A revised metric or incompatible factor entered the data query path")

    monkeypatch.setattr(attribution, "build_attribution_ontology", after_reconciliation)
    monkeypatch.setattr(attribution, "_build_analysis_callers", must_not_query)
    with pytest.raises(ValueError, match="口径|日历|版本"):
        await execute_metric_diagnosis(session, DiagnosisRequest(
            metric_key="eligible_total", base_period="2026-12-20", target_period="2026-12-21",
            as_of_date="2026-12-23", force_drill=True))
