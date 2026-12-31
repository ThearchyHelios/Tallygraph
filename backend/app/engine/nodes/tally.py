"""Semantic tasks expose an access-checked link. The original stays in the observation store."""
from __future__ import annotations

from typing import Any

from app.core.events import EventType
from app.db.base import SessionLocal
from app.engine.context import NodeContext, NodeError
from app.engine.state import GraphState


async def run_tally(state: GraphState, ctx: NodeContext) -> dict[str, Any]:
    from app.engine.runner import RUN_OPTIONS_KEY
    from app.tally.contracts import Refusal
    from app.tally.host import canvas
    from app.tally.workflow import Task

    context = (ctx.run.extra.get(RUN_OPTIONS_KEY) or {}).get("tally") or {}
    try:
        async with SessionLocal() as s:
            output, receipt = await canvas.run(s, Task.model_validate(ctx.config["task"]), context=context,
                                               state=state, run_id=ctx.run.run_id, node=ctx.run.global_id(ctx.node.id))
    except Refusal as exc:
        message = f"[{exc.code}] {exc.message}" if exc.details.get("fallback_blocked") else exc.message
        raise NodeError(ctx.node.id, message) from None
    ctx.emit(EventType.TALLY_COMMITTED, **receipt)
    return {"nodes": {ctx.node.id: output}}
