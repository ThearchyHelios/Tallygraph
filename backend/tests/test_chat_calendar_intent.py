"""Check the reader's spoken period against the rows the question really used."""
import os

import pytest
from sqlalchemy import select

from app.chat import meaning
from app.core.artifact_store import load
from app.db.models import Artifact, RunEvent
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
@pytest.mark.parametrize("kind", ["trend", "lookup"])
async def test_reader_uses_a_cutoff_or_a_complete_week(iso_env, daily_objects, kind):
    session, _, _ = iso_env
    ask, label, metric, value = daily_objects
    if kind == "trend":
        turn = await ask(f"1050{label}截至昨天的最近三天的{metric}，一天一天看")
        # The clock reads Dec 24. Do not include today, omit the first day, or merge the three rows.
        end, exclusive, grain = "2026-12-23", "2026-12-24", "day"
        values = [1, 2, 1] if value == 2 else [92, value, 83]
        expected = [[f"2026-12-{day}", count] for day, count in enumerate(values, 21)]
    else:
        turn = await ask(f"1050{label}上个礼拜的{metric}合起来是多少？", as_of="2026-12-30")
        # The previous Monday through Sunday, including empty days. Recompute ratios over all facts.
        end, exclusive, grain = "2026-12-27", "2026-12-28", "total"
        expected = [[{"工厂": 81.75, "门店": 327, "网点": 4}[label]]]

    meta = turn["meta"]
    assert turn["run_id"] and meta.get("queries") == 1 and meta.get("evidence"), turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert meta["intent"]["kind"] == kind, meta.get("intent")
        assert meta["usage"]["copilot"]["output_tokens"] > 0
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in call.get("model", "") and call.get("output_tokens", 0) > 0 for call in calls)
    scope = meta["questionScope"]
    assert (scope["start"], scope["end"], scope["grain"]) == ("2026-12-21", end, grain)
    assert scope["metric_name"].casefold() == metric and "1050" in turn["answer"]
    key = (await session.scalars(select(Artifact.id).filter_by(run_id=turn["run_id"], kind="query_snapshot"))).one()
    snapshot = load(key)
    assert snapshot["rows"] == expected
    assert list(snapshot[meaning.OPTION]["metric_filters"]) == ["site"]
    assert "2026-12-21" in snapshot["sql"] and exclusive in snapshot["sql"]
    assert "L_A" in snapshot["sql"] and "L_B" not in snapshot["sql"]
