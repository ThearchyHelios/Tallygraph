"""Admission for business work that can run without an engine Run.

Both layers use the same cluster arbitration and cleanup. They have separate
budgets: a task can launch an engine run and must never hold the last slot
that its own child needs. An inline sub-operation reuses its caller's place.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from typing import Any

from app.db.base import new_id, utcnow

LABELS = {"question": "问数据", "check": "监控检查", "diagnosis": "异常调查", "model": "建模与导入",
          "replay": "历史回放", "evaluation": "批量评测"}
PREFIX = "work."
KINDS = {
    "chat_turn": "question", "monitoring_check": "diagnosis", "monitoring_watch_check": "check",
    "monitoring_watch_replay": "replay", "turn_attribute": "diagnosis", "turn_audit": "diagnosis",
    "harness_attribute": "diagnosis", "caliber_import": "model", "caliber_draft": "model",
    "introspect": "model", "profile": "model", "draft": "model", "table_draft_ai": "model",
    "datasource_sync_api": "model", "datasource_introspect": "model", "ontology_topology": "model",
    "eval_shadow_draft": "evaluation",
}


def limits(policy: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Respect administrator limits and priorities from the existing concurrency settings."""
    total = policy["max_total"]
    background = total - policy["interactive_reserve"]
    heavy = max(1, background - 1)
    sizes = {"question": total, "check": background, "diagnosis": max(1, heavy // 2),
             "model": max(1, heavy // 2), "replay": max(1, heavy // 3), "evaluation": max(1, heavy // 3)}
    result = {}
    for name, size in sizes.items():
        group = {"question": "interactive", "check": "schedule"}.get(name, "system")
        config = policy["classes"][group]
        result[name] = dict(limit=min(size, config["limit"]), priority=config["priority"])
    return result


def heavy_limit(policy):
    background = policy["max_total"] - policy["interactive_reserve"]
    return min(max(1, background - 1), policy["classes"]["system"]["limit"])


def _age(row, now) -> int:
    return max(0, int((now - row.requested_at).total_seconds()))


def pick(rows, policy) -> list[str]:
    if not rows:
        return []
    config = limits(policy)
    used = Counter(r.klass.removeprefix(PREFIX) for r in rows if r.granted)
    total = sum(used.values())
    background = total - used["question"]
    heavy = background - used["check"]
    bg_limit = policy["max_total"] - policy["interactive_reserve"]
    bulk_cap = heavy_limit(policy)
    now = utcnow()
    # Waiting work gains priority even under a constant stream of requests.
    # Never borrow interactive or monitoring reserves, even after a long wait.
    def order(row):
        return -int(row.priority) - _age(row, now) // 5, row.requested_at, row.run_id

    granted = []
    for row in sorted((r for r in rows if not r.granted), key=order):
        name = row.klass.removeprefix(PREFIX)
        if total >= policy["max_total"]:
            break
        if name not in config or used[name] >= config[name]["limit"]:
            continue
        if name != "question" and background >= bg_limit:
            continue
        if name not in {"question", "check"} and heavy >= bulk_cap:
            continue
        used[name] += 1
        total += 1
        background += name != "question"
        heavy += name not in {"question", "check"}
        granted.append(row.run_id)
    return granted


def summary(rows, policy):
    now = utcnow()
    out = {name: dict(**settings, title=LABELS[name], running=0, waiting=0, oldest_seconds=0)
           for name, settings in limits(policy).items()}
    for row in rows:
        data = out.get(row.klass.removeprefix(PREFIX))
        if data is not None:
            data["running" if row.granted else "waiting"] += 1
            if not row.granted:
                data["oldest_seconds"] = max(data["oldest_seconds"], _age(row, now))
    return dict(max_total=policy["max_total"], interactive_reserve=policy["interactive_reserve"],
                bulk_limit=heavy_limit(policy), classes=out)


class _Admission:
    def __init__(self, name: str):
        self.name = name
        self.owner = asyncio.current_task()
        self.stack = AsyncExitStack()

    async def enter(self, *, wait=True):
        from app.cluster import slots

        cfg = limits(await slots.policy())[self.name]
        granted = await self.stack.enter_async_context(
            slots.hold_class(new_id(), PREFIX + self.name, cfg["priority"], wait=wait))
        return granted is not None


_current: ContextVar[_Admission | None] = ContextVar("admission", default=None)


@asynccontextmanager
async def admit(name: str | None, *, wait: bool = True) -> AsyncIterator[bool]:
    """Scheduled work can decline to wait, leaving the durable item due for the next tick."""
    current = _current.get()
    if name is None or (current and current.owner is asyncio.current_task()):
        yield True
        return
    admission = _Admission(name)
    async with admission.stack:
        if not await admission.enter(wait=wait):
            yield False
            return
        token = _current.set(admission)
        try:
            yield True
        finally:
            _current.reset(token)


@asynccontextmanager
async def waiting_for_person() -> AsyncIterator[None]:
    """Human approval can take hours. Return capacity and queue again on resume."""
    current = _current.get()
    if not current or current.owner is not asyncio.current_task():
        yield
        return
    await current.stack.aclose()
    yield
    await current.enter()
