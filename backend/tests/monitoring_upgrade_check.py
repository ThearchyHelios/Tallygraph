"""Check upgrades from legacy monitoring and, optionally, reports with sealed claims."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import subprocess
import sys

from tests.appdb import fresh_postgres_database, is_postgres


def test_legacy_reports_survive_upgrade_and_repeat_startup(tmp_path):
    tree = os.getenv("MONITORING_LEGACY_TREE")
    if not tree:
        raise RuntimeError("Set MONITORING_LEGACY_TREE to the legacy checkout")
    previous = Path(tree).resolve()
    assert not (previous / "backend/app/monitoring/fact_bundle.py").exists()
    _exercise_upgrade(tmp_path, previous, sealed=False)


if "MONITORING_V2_TREE" in os.environ:
    def test_v1_sealed_claims_survive_upgrade_and_restart(tmp_path):
        previous = Path(os.environ["MONITORING_V2_TREE"]).resolve()
        assert (previous / "backend/app/monitoring/fact_bundle.py").is_file()
        _exercise_upgrade(tmp_path, previous, sealed=True)


def _exercise_upgrade(tmp_path, previous, *, sealed):
    current = Path(__file__).resolve().parents[2]
    assert (previous / "backend/tests/test_monitoring_check_sheet.py").is_file()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENTLAB_", "ANTHROPIC_", "OPENAI_"))}
    env.update(AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_AUTH_MODE="off", AGENTLAB_SCHEDULER="0",
               AGENTLAB_DATA_DIR=str(tmp_path), PYTHONDONTWRITEBYTECODE="1")

    def run(root, step):
        paths = (root / "backend", root / "packages/harness/src", root / "packages/sdk-py/src")
        subprocess.run([sys.executable, "-c", _DRILL, step, str(int(sealed))], check=True, cwd=paths[0],
                       env={**env, "PYTHONPATH": os.pathsep.join(map(str, paths))}, timeout=90)

    target = fresh_postgres_database("old") if is_postgres() else contextlib.nullcontext("")
    with target as url:
        env["AGENTLAB_DATABASE_URL"] = url
        run(previous, "legacy")
        run(current, "upgrade")
        run(current, "restart")


_DRILL = """
import asyncio
import json
from pathlib import Path
import sys

from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect, select
from app.core.artifact_store import load
from app.core.config import settings
from app.db.base import create_schema, engine, SessionLocal
from app.db.models import Artifact
from app.main import app
from tests.test_monitoring_check_sheet import (
    MFG_RECONCILE_SPEC, _build_mfg_edge_sqlite, _register_mfg_metric_and_factors,
)

async def check(step):
    settings.ensure_dirs()
    sealed = bool(int(sys.argv[2]))
    record = Path(settings.data_dir) / "upgrade-register.json"
    new_tables = {"monitoring_case_revisions", "monitoring_scenario_revisions",
                  "monitoring_investigations", "monitoring_budget_reservations",
                  "monitoring_investigation_steps", "monitoring_investigation_slots",
                  "monitoring_case_feedback", "monitoring_scenario_decisions"}
    schedule = {"metric_schedule_progress", "metric_schedule_periods"}
    await create_schema(engine)
    async with engine.connect() as conn:
        tables = set(await conn.run_sync(lambda raw: inspect(raw).get_table_names()))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/",
                           headers={"x-agentlab-request": "1"}) as client:
        if step == "legacy":
            assert schedule.isdisjoint(tables)
            assert (new_tables <= tables) if sealed else new_tables.isdisjoint(tables)
            path = Path(settings.data_dir) / "old-synthetic.db"
            _build_mfg_edge_sqlite(path)
            async with SessionLocal() as db:
                _, key = await _register_mfg_metric_and_factors(db, path)
                await db.commit()
            response = await client.post("checks?background=false", json={
                "metric_key": key, "scope": {"factory_code": "F01", "line_code": "L01"},
                "base_period": "2026-11-23", "target_period": "2026-11-30", "mode": "diagnose",
                "force_drill": True, "reconcile_spec": MFG_RECONCILE_SPEC,
            })
            assert response.is_success, response.text
            old = response.json()
            assert old["delta"] == -10
            if sealed:
                assert old["claim_policy"] == "monitoring.claims.v1" and old["verified_claims"]
            else:
                assert "fact_bundle" not in old
            record.write_text(json.dumps({"run": old["diagnosis_run_id"], "artifact": old["report_artifact"],
                                          "body": old["summary_markdown"]}))
        else:
            assert (new_tables | schedule) <= tables
            saved = json.loads(record.read_text())
            original = "checks/" + saved["run"]
            old = await client.get(original)
            assert old.is_success, old.text
            if sealed:
                assert old.json()["claim_policy"] == "monitoring.claims.v1"
                assert old.json()["verified_claims"] == load(saved["artifact"])["verified_claims"]
                assert old.json()["summary_markdown"] == saved["body"]
            else:
                assert old.json()["evidence_status"] == "legacy" and not old.json()["verified_claims"]
                assert "未逐条核验" in old.json()["summary_markdown"]
            if step == "upgrade":
                response = await client.post(original + "/reevaluate", json={"reason": "升级兼容性演练"})
                assert response.is_success, response.text
                saved["new"] = response.json()["diagnosis_run_id"]
                record.write_text(json.dumps(saved))
            assert saved["new"] != saved["run"]
            updated = (await client.get("checks/" + saved["new"])).json()
            assert updated["reevaluation_audit"]["original_run_id"] == saved["run"]
            assert updated["verified_claims"] and updated["delta"] == -10
            assert updated["claim_policy"] == "monitoring.claims.v2"
            async with SessionLocal() as db:
                ids = list(await db.scalars(select(Artifact.id).where(Artifact.kind == "diagnosis_report")))
                assert len(ids) == 2 and saved["artifact"] in ids
            assert load(saved["artifact"])["summary_markdown"] == saved["body"]
        print(engine.dialect.name, step, "registered tables", len(tables), flush=True)
    await engine.dispose()

asyncio.run(check(sys.argv[1]))
"""
