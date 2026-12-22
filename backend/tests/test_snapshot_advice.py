import json
from pathlib import Path

from app.monitoring import runtime_snapshot as snapshot
from app.monitoring.snapshot_advice import RULES
from tests.test_snapshot_sampling import samples, watch, observation  # noqa: F401


def test_display_dictionary_covers_every_rule():
    path = Path(__file__).resolve().parents[2] / "frontend/src/pages/monitoring/snapshotAdvice.json"
    assert json.loads(path.read_text()) == {k: list(v[2:]) for k, v in RULES.items()}


async def test_paused_empty_and_mixed_triggers(samples):
    async def codes():
        result = await snapshot.runtime_snapshot(samples, 7)
        return {item["reason"] for item in result["diagnostics"]["findings"]}
    assert {"no_tracking", "scheduler_off", "no_reports", "no_samples"} <= await codes()
    w = watch("draft")
    samples.add(w)
    await samples.flush()
    for state in ("draft", "paused"):
        w.state = state
        await samples.flush()
        assert "no_tracking" in await codes()
    w.state = "shadow"
    samples.add(observation(0, trigger_kind="manual", attempts=2, gate_status="missing_data"))
    await samples.flush()
    assert {"tracking", "no_scheduled", "manual", "retried", "missing_data"} <= await codes()
    for i, (trigger, gate) in enumerate(zip(
        ["data_event", "gap_backfill", "cascade_reeval", "scheduled"],
        ["permission_revoked", "delayed_data", "data_quality_blocked", "source_unavailable"],
    ), 1):
        samples.add(observation(i, trigger_kind=trigger, gate_status=gate))
    await samples.flush()
    result = await codes()
    assert {"conflicts", "data_event", "gap_backfill", "cascade_reeval", "scheduled", "permission_revoked",
            "delayed_data", "data_quality_blocked", "source_unavailable"} <= result
    assert "no_scheduled" not in result


async def test_linked_success_requires_matching_identity(samples):
    samples.add(watch())
    await samples.flush()
    samples.add_all([
        observation(0, gate_status="source_unavailable", is_superseded=True),
        observation(1, gate_status="permission_revoked", is_superseded=True),
        observation(2, gate_status="normal", metric_value=0, supersedes_id="o000000"),
    ])
    different = observation(3, gate_status="normal", metric_value=3, supersedes_id="o000001")
    different.scope_hash = "different"
    samples.add(different)
    await samples.flush()
    result = await snapshot.runtime_snapshot(samples, 7)
    assert result["diagnostics"]["history"] == {"prior_blocks": 2, "linked_success": 1, "conflicts": 0}
    assert result["observations"]["gate"] == {"normal": 2}
