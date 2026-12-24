"""Keep diagnosis tied to the question's actual query records and current grants."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.conversations import turn_run_id
from app.chat.meaning import OPTION, bound
from app.db.models import Run
from app.db.models_chat import ChatTurnJob
from app.engine.evidence_reader import read_sealed
from app.semantics.execution import BINDINGS, RECEIPT, MetricBinding, bind_scope, execution_access

UNAVAILABLE = "原口径、授权或查询证据已变化，请重新问数后再分析。"


@dataclass(frozen=True)
class Comparison:
    metrics: tuple[dict, ...] = ()
    grain: str = ""
    base: str = ""
    target: str = ""
    reason: str = ""
    bindings: dict[str, MetricBinding] = field(default_factory=dict, repr=False, compare=False)
    local_filters: dict[str, dict] = field(default_factory=dict, repr=False, compare=False)
    snapshots: tuple[dict, ...] = field(default=(), repr=False, compare=False)

    def choose(self, key: str | None) -> dict | None:
        if self.reason:
            return None
        matches = [m for m in self.metrics if not key or m["metric_key"] == key]
        return matches[0] if len(matches) == 1 else None

    def public(self) -> dict:
        return dict(base_period=self.base, target_period=self.target, grain=self.grain, reason=self.reason)


def periods(scope: dict) -> Comparison:
    if scope.get("metric_exclusions"):
        return Comparison(reason="不能将排除条件当作选中对象归因，请先指定要分析的对象。")
    if scope.get("comparison_kind"):
        return Comparison(reason="这两期不相邻，不能用相邻期间的变化解释差额。请先查询相邻的两期再分析。")
    try:
        result = _periods(scope)
    except (TypeError, ValueError, OverflowError):
        return Comparison(reason=UNAVAILABLE)
    if pair := scope.get("comparison"):
        if result.reason or not isinstance(pair, dict):
            return Comparison(reason=UNAVAILABLE)
        if pair == {"base": result.target, "target": result.base}:
            return replace(result, base=result.target, target=result.base)
        if pair != {"base": result.base, "target": result.target}:
            return Comparison(reason=UNAVAILABLE)
    return result


def _periods(scope: dict) -> Comparison:
    grain = scope.get("grain")
    members = tuple(scope.get("metrics") or (scope,))
    if scope.get("start") and scope.get("end"):
        start, end = (date.fromisoformat(scope[k]) for k in ("start", "end"))
        if grain == "day" or (grain == "total" and start == end):
            return Comparison(members, "day", (end - timedelta(days=1)).isoformat(), end.isoformat())
        if (grain in {"week", "total"} and end.weekday() == 6 and end - timedelta(days=6) >= start
                and (grain == "week" or (end - start).days == 6)):
            return Comparison(members, "week", (end - timedelta(days=13)).isoformat(),
                              (end - timedelta(days=6)).isoformat())
        if (grain in {"month", "total"} and (end + timedelta(days=1)).day == 1 and start <= end.replace(day=1)
                and (grain == "month" or start == end.replace(day=1))):
            previous = end.replace(day=1) - timedelta(days=1)
            return Comparison(members, "month", previous.isoformat()[:7], end.isoformat()[:7])
    return Comparison(reason="这个区间没有可直接比较的完整周期，请按日、完整周或完整月重新提问。")


async def comparison(session: AsyncSession, turn: Any) -> Comparison | None:
    from app.chat.answer_scope import local_filters
    from app.core.artifact_store import load
    from app.data.entities import list_entities

    if not getattr(turn, "id", None):
        return None
    job = await session.get(ChatTurnJob, turn.id)
    if job is None:
        return None
    request = job.request or {}
    if (request.get("definition") or {}).get("kind") == "published":
        return Comparison(reason="工作流口径请从原应用查看明细，不能改用同名指标归因。")
    run_id = turn_run_id(turn)
    if not run_id or run_id != job.run_id or not await deps.can_read_run(deps.current_principal(), run_id):
        return Comparison(reason=UNAVAILABLE)
    run = await session.get(Run, run_id)
    if not run:
        return Comparison(reason=UNAVAILABLE)
    scope = (run.options or {}).get(OPTION) or {}
    if not bound(scope):
        # A fixed workflow can be routed automatically, without a directory selection.
        if (request.get("business") or {}).get("members") or (request.get("business") or {}).get("selected"):
            return Comparison(reason=UNAVAILABLE)
        if any("caliber_query" in (((n.get("data") or {}).get("config") or {}).get("tools") or [])
               for n in (run.graph or {}).get("nodes", [])):
            return Comparison(reason="请从原应用核对工作流口径。")
        return None

    record = await read_sealed(run_id)
    if not record.trusted:
        return Comparison(reason=UNAVAILABLE)
    try:
        _, _, allowed = await execution_access(session, deps.current_principal(), require_explicit=True)
        expected_receipts = (run.options or {}).get(BINDINGS)
        bindings = await bind_scope(session, scope, permitted_source_ids=allowed, expected=expected_receipts)
    except (ValueError, PermissionError):
        return Comparison(reason=UNAVAILABLE)
    expected = {item["metric_key"]: item for item in scope.get("metrics") or (scope,)}
    seen = set()
    snapshots = []
    filters = {}
    entities = None
    for query in record.query_records:
        snapshot = load(query["artifact"])
        actual = snapshot.get(OPTION) or {}
        key = actual.get("metric_key")
        if key not in expected or actual != {**scope, **expected[key]} or snapshot.get("truncated"):
            return Comparison(reason=UNAVAILABLE)
        if expected_receipts is not None and snapshot.get(RECEIPT) != expected_receipts[key]:
            return Comparison(reason=UNAVAILABLE)
        if actual.get("metric_filters") or actual.get("metric_group"):
            if entities is None:
                entities = await list_entities(session)
            try:
                filters[key] = local_filters(bindings[key], actual, snapshot, entities)
            except (ValueError, TypeError, KeyError, IndexError, OSError):
                return Comparison(reason=UNAVAILABLE)
        seen.add(key)
        snapshots.append(snapshot)
    if seen != set(expected):
        return Comparison(reason=UNAVAILABLE)
    return replace(periods(scope), bindings=bindings, snapshots=tuple(snapshots), local_filters=filters)
