"""A fact dimension and a same-named loss column do not establish an approved allocation."""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from app.core.artifact_store import load
from app.data.semantic_metrics import get_metric
from tests import test_watch_context
from tests.test_monitoring_facts import diagnosis

watch_source = test_watch_context.watch_source


@pytest.mark.parametrize("mapping", ["daily", "daily_equal", "physical", "renamed", "alias", "legacy"])
async def test_diagnosis_honors_deduction_grain_before_named_columns(watch_source, tmp_path, mapping):
    session, client, _, key = watch_source
    spec = deepcopy(test_watch_context.MFG_RECONCILE_SPEC)
    # Same 134 -> 116 gross and 180 capacity throughout. On the target date a
    # second classification records losses on the opposite shift. Only a
    # declared mapping can tell an attribution which classification to use.
    with closing(sqlite3.connect(tmp_path / "sealed-source.db")) as db, db:
        if mapping != "daily_equal":
            db.execute("""UPDATE mfg_scrap_log SET scrap_qty=6 WHERE prod_date='2026-11-30'
                          AND factory_code='F01' AND line_code='L01' AND shift_code='NIGHT'""")
        db.execute("ALTER TABLE mfg_scrap_log ADD COLUMN accounting_shift TEXT")
        db.execute("""UPDATE mfg_scrap_log SET accounting_shift =
                      CASE shift_code WHEN 'NIGHT' THEN 'DAY' ELSE 'NIGHT' END""")
    if mapping.startswith("daily"):
        spec["deduction_scope_columns"].pop("shift_code")
    elif mapping in ("renamed", "alias"):
        spec["deduction_scope_columns"]["shift_code"] = "accounting_shift"
        if mapping == "alias":
            metric = await get_metric(session, key)
            metric.dimensions = [
                {**d, "key": "shift"} if d["key"] == "shift_code" else d for d in metric.dimensions
            ]
            await session.commit()
    elif mapping == "legacy":
        spec.pop("deduction_scope_columns")

    original = await diagnosis(client, key, reconcile_spec=spec)
    report = (await client.get("checks/" + original["diagnosis_run_id"])).json()
    assert report["check_sheet"]["status"] == "verified"
    assert report["target_value"] == pytest.approx(62.22 if mapping == "daily_equal" else 60, abs=0.01)
    dim_key = "shift" if mapping == "alias" else "shift_code"
    axis = next(b for b in report["dimension_breakdowns"] if b["dimension_key"] == dim_key)
    assert axis["closure_verified"]
    rows = {row["slice"]: row for row in axis["top_items"]}
    numerators = (rows["DAY"]["target_numerator"], rows["NIGHT"]["target_numerator"])
    facts = load(original["fact_bundle"])["facts"]
    group = next(f["group"] for f in facts.values() if f["kind"] == "slice" and f["subject"] == "NIGHT")
    rankings = [c for c in report["verified_claims"] if c["kind"] == "ranking" and c["group"] == group]

    if mapping.startswith("daily"):
        assert numerators == (66, 50)
        assert all(r["basis"] == "gross_output_before_unallocated_deduction" for r in rows.values())
        assert sum(r["contribution"] for r in rows.values()) == pytest.approx(-10)
        adjustment = axis["unallocated_deduction"]
        assert adjustment["base_deduction"] == 4
        assert adjustment["target_deduction"] == (4 if mapping == "daily_equal" else 8)
        assert adjustment["contribution_display"] == (0 if mapping == "daily_equal" else -2.22)
        assert any(f["kind"] == "unallocated_deduction" for f in facts.values())
        assert not rankings
    else:
        assert numerators == ((60, 48) if mapping in ("renamed", "alias") else (64, 44))
        assert all(r["basis"] == "net_ratio" for r in rows.values())
        assert axis["unallocated_deduction"] is None
        assert rankings
