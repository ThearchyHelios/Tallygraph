"""The existing scheduler checks decision deadlines even during monitoring ticks."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.parametrize("now", [None, datetime(2026, 12, 20)])
async def test_due_scan_accepts_implicit_or_naive_utc(monkeypatch, now):
    from app.scheduler.loop import _decision_outcome_tick
    from agentlab_harness import decision
    records = AsyncMock(return_value=[])
    monkeypatch.setattr(decision, "get_active_decision_engine", lambda: SimpleNamespace(list_records=records))
    assert await _decision_outcome_tick(now=now) == []
    records.assert_awaited_once_with(limit=200)
