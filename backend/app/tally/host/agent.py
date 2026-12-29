"""The authenticated host controls both the model destination and the complete tool menu."""
from __future__ import annotations

import asyncio

import app.harness_path  # noqa: F401
from agentlab_harness.dispatch import Dispatch, Repair
from pydantic import Field
from sqlalchemy import select

from app.db.models import Provider

from ..contracts import Contract, Member, Refusal, digest, require
from .access import validate_actor


class Consent(Contract):
    provider: Member
    approved: bool = False
    destination: str = Field(max_length=64)


def destination(row: Provider) -> str:
    from .learn_output import SETTING, VERSION
    identity = [row.id, row.kind, row.base_url, row.default_model, str(row.updated_at)]
    extra = getattr(row, "extra", None) or {}
    if SETTING in extra:
        identity.extend([VERSION, extra[SETTING]])
    if "reasoning_hint" in extra:
        identity.extend(["reasoning_hint", extra["reasoning_hint"]])
    return digest(identity)


async def choices(s) -> list[dict]:
    from urllib.parse import urlsplit
    from .learn_output import profile
    return [{"id": r.id, "name": r.name, "model": r.default_model,
             "host": urlsplit(r.base_url or "").hostname or r.kind, "destination": destination(r),
             "learning_output": profile(r)}
            for r in await s.scalars(select(Provider).where(Provider.enabled.is_(True)))
            if r.kind != "mock" and r.default_model]


def dispatch(turn=None) -> Dispatch:
    """Keep engine-specific key generation and timeout enforcement on the host side."""
    from app.engine.guards import call_key
    from app.engine.toolcalls import limit_of, run_bounded

    async def run_tool(tool, name, args, parsed):
        return await run_bounded(tool.ainvoke(parsed), limit_of(tool, name, args), name)

    ports = dict(call_key=lambda name, args: call_key(name, args, canonical=True), run_tool=run_tool)
    if turn is None:
        return Dispatch(**ports)
    return Dispatch(**ports, meter=turn.invoke, observe=turn.decision, diagnose=turn.binding.diagnose, named=True,
                    native=turn.binding.native is not None,
                    max_repair_attempts=turn.policy.max_repair_attempts,
                    max_feedback_chars=turn.policy.max_repair_feedback_chars)


async def ask(s, p, consent: Consent, prompt, context, validate, *, tools=(), steps=3, tokens=3200,
              turn=None, trace=None):
    await validate_actor(s, p)
    row = await s.get(Provider, consent.provider, populate_existing=True)
    require(consent.approved and row and row.enabled and row.kind != "mock" and row.default_model
            and destination(row) == consent.destination, "consent", "需确认资料使用范围和当前真实模型接入。")
    from agentlab_harness.agent import AgentProfile
    from agentlab_harness.agent.structured import run_structured
    audit = {"provider": row.id, "destination": destination(row), "model": row.default_model,
             "steps": trace if trace is not None else []}
    try:
        if turn is not None:
            require(turn.s is s and turn.p is p and turn.consent == consent and turn.binding and tokens == 3200,
                    "consent", "本次学习的授权或用量与接入不符。")
            model = await turn.binding.resolve()
        else:
            from app.providers.factory import ModelSpec, get_chat_model
            model, _ = await get_chat_model(s, ModelSpec(provider=row.id, model=row.default_model,
                                                         thinking="off", max_retries=0, temperature=0,
                                                         max_tokens=tokens, timeout=100))
        profile = AgentProfile("semantic", system_prompt=prompt, max_steps=steps)
        async with asyncio.timeout(220):
            result = await run_structured(profile, model, context, list(tools), validate, audit["steps"],
                                          dispatch=dispatch(turn))
    except Repair as exc:
        raise Refusal("agent_incomplete", str(exc), diagnostics=audit["steps"][-2:]) from exc
    except Refusal:
        raise
    except (TimeoutError, ConnectionError) as exc:
        raise Refusal("model_timeout", "模型或工具未在预算内响应，没有保存新定义。") from exc
    except Exception as exc:
        raise Refusal("model_error", "未能完成模型调用，请检查接入或上下文。", error=type(exc).__name__) from exc
    await validate_actor(s, p)
    return result, audit
