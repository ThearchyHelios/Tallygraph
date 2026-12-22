"""Counterexamples reuse only genuine numbers. Ground truth never enters model input."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.core.artifact_store import load
from app.db.base import SessionLocal
from app.db.models import Artifact
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from tests.appdb import isolated_sqlite_app_db
from tests.test_monitoring_check_sheet import (
    MFG_RECONCILE_SPEC, _build_mfg_edge_sqlite, _register_mfg_metric_and_factors,
)
from tests.test_monitoring_three_mode_eval import GroundedControlledDouble


class Proposal(GroundedControlledDouble):
    def __init__(self, text):
        super().__init__()
        self.text = text

    async def ainvoke(self, messages):
        generated = await super().ainvoke(messages)
        if self.text:
            generated.content = json.dumps({"executive_summary": self.text})
        return generated


@pytest.mark.asyncio
async def test_relation_errors_are_not_published_or_returned_as_structured_markdown(tmp_path):
    pairs = []
    async with isolated_sqlite_app_db(tmp_path) as session:
        path = tmp_path / "assertions.db"
        _build_mfg_edge_sqlite(path)
        _, key = await _register_mfg_metric_and_factors(session, path)
        for proposal in [
            None,
            "本次主要下降集中于 DAY 班次，NIGHT 班次贡献较小。",
            "本期 DAY 贡献 -8.89 个百分点，NIGHT 贡献 -1.11 个百分点。",
            "指标由 62.22% 变化至 72.22%。",
            "目标期为 72.22%，基期为 62.22%。",
            "本期 NIGHT 贡献 -8.89%。",
            "NIGHT 贡献 -8.89 个百分点，DAY 贡献 -1.11 个百分点。",
        ]:
            resp = await execute_metric_diagnosis(session, DiagnosisRequest(
                metric_key=key, scope={"factory_code": "F01", "line_code": "L01"},
                base_period="2026-11-23", target_period="2026-11-30", mode="diagnose", force_drill=True,
                reconcile_spec=MFG_RECONCILE_SPEC, investigation_config={
                    "enabled": True, "mode": "ai_assisted", "injected_model": Proposal(proposal),
                    "budget": {"max_queries": 12, "max_llm_calls": 1},
                },
            ))
            pairs.append((resp["diagnosis_run_id"], proposal))
        async with SessionLocal() as verify:
            for i, (rid, proposal) in enumerate(pairs):
                artifact = (await verify.scalars(select(Artifact).where(
                    Artifact.run_id == rid, Artifact.kind == "diagnosis_report",
                ))).one()
                report = load(artifact.id)
                if i in (0, 6):
                    assert report["narrative_mode"] == "ai_validated_narrative", report["narrative_guard_violations"]
                else:
                    assert report["narrative_mode"] == "fact_card_fallback"
                    assert report["narrative_guard_violations"]
                    for field in ("summary_markdown", "governed_markdown", "ai_narrative_structured",
                                  "narrative_guard_violations"):
                        assert proposal not in str(report.get(field))
                assert report["summary_markdown"].strip()
                assert report["investigation"]["llm_calls_used"] == 1


@pytest.mark.asyncio
async def test_carrier_swap_and_reference_only_output(tmp_path):
    from app.data.introspect import introspect
    from app.data.semantic_metrics import create_metric
    from app.db.models import DataSource
    from tests.test_monitoring_continuous_lifecycle import _create_renamed_logistics_db

    class Selection(Proposal):
        async def ainvoke(self, messages):
            generated = await super().ainvoke(messages)
            if isinstance(self.text, list):
                generated.content = json.dumps({"selected_refs": self.text})
            return generated

    async with isolated_sqlite_app_db(tmp_path) as session:
        path = tmp_path / "carrier.sqlite"
        _create_renamed_logistics_db(path)
        ds = DataSource(name="log", kind="sqlite", database=str(path), readonly=True, enabled=True)
        session.add(ds)
        await session.flush()
        ds.schema_cache = await introspect(ds)
        dims = ["hub_zone", "depot_id", "vendor_id"]
        await create_metric(session, {
            "key": "delivery", "name": "订单准时履约率", "source_id": ds.id, "unit": "%",
            "calc_mode": "expression", "table_name": "ops_daily_fact", "date_column": "biz_dt",
            "default_time_grain": "day",
            "sql_expression": "ROUND(SUM(pkg_delivered_ok) * 100.0 / NULLIF(SUM(pkg_total), 0), 4)",
            "dimensions": [{"key": k, "label": k, "column": k} for k in dims], "status": "enabled",
        })
        await session.commit()
        proposals = [
            "本次主要下降集中于 SF，JD 贡献较小。", "SF 贡献 -10.00 个百分点，JD 贡献 0 个百分点。",
            ["contribution.999"], ["observation.0", "contribution.0"],
            "本次主要下降集中于 JD，SF 贡献较小。",
        ]
        refs = []
        for text in proposals:
            result = await execute_metric_diagnosis(session, DiagnosisRequest(
                metric_key="delivery", scope={"hub_zone": "EAST", "depot_id": "WH01"},
                base_period="2026-12-04", target_period="2026-12-11", mode="diagnose", force_drill=True,
                reconcile_spec={
                    "fact_table": "ops_daily_fact", "period_column": "biz_dt",
                    "numerator_sql": "SUM(f.pkg_delivered_ok)", "denominator_sql": "SUM(f.pkg_total)",
                    "scope_columns": {k: k for k in dims}, "sub_grain_column": "vendor_id",
                    "expected_sub_grains": ["JD", "SF"],
                },
                investigation_config={"enabled": True, "mode": "ai_assisted", "injected_model": Selection(text)},
            ))
            refs.append((result["report_artifact"], result["diagnosis_run_id"]))
        async with SessionLocal() as verify:
            for index, (ref, run_id) in enumerate(refs):
                assert await verify.get(Artifact, (ref, run_id))
                body = load(ref)
                if index < 3:
                    assert body["narrative_mode"] == "fact_card_fallback"
                    assert body["ai_narrative_structured"] is None
                    assert any(v["code"] in ("rank_mismatch", "subject_value_mismatch", "unknown_ref")
                               for v in body["narrative_guard_violations"])
                else:
                    assert body["narrative_mode"] == "ai_validated_narrative", body["narrative_guard_violations"]
                    assert "JD" in body["summary_markdown"] and "-10.00" in body["summary_markdown"]
