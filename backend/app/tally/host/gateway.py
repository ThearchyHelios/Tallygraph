"""Small public interface shared by HTTP, MCP and A2A. No service identity."""
from __future__ import annotations

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.models_tally import TallyHead, TallyRelease

from ..contracts import FORMAT, Contract, Json, Member, Refusal, require
from ..tse.request import Request
from . import questions, records, reports, service
from .access import Release, audience, definition, descriptor, validate_actor
from .cutover import enforce_release_cutover


class Execute(Contract):
    request: Request
    plan_id: Member
    key: Member
    allow_partial: bool = False


class Lookup(Contract):
    id: Member


class Catalog(Contract):
    history: bool = False


COMMANDS: dict[str, tuple[type[Contract], str]] = {
    "catalog": (Catalog, "列出当前主体有权使用的语义发布。"),
    "resolve": (questions.Question, "按授权和来源列出指标候选。原话须在问数页核对，当前操作不会绑定条件或取数。"),
    "plan": (Request, "按发布、期间和参照预览执行计划。请先核对条件与缺口。"),
    "execute": (Execute, "按确认后的完整 request 和 plan_id 取数。重试必须复用同一 key。"),
    "read": (Lookup, "按原件 id 读取有权查看的固定结果和更正。"),
    "verify": (Lookup, "按原始方法与已留存的材料复核原件，不重新取数。"),
}
# A2A persists artifacts outside the evidence store. Only return opaque handles.
A2A = ("plan", "execute")


def permitted(p: Principal, command: str) -> bool:
    if command not in COMMANDS:
        return False
    if p.via == "key":
        return (p.verified and p.app_ids is None and "tally.read" in p.scopes
                and (command != "execute" or "tally.run" in p.scopes))
    return p.mode == "off" or (p.via == "session" and p.verified)


async def catalog(s: AsyncSession, p: Principal, *, history: bool = False) -> Json:
    query = select(TallyRelease, TallyHead).join(TallyHead, TallyHead.family == TallyRelease.family)
    if not history:
        query = query.where(TallyHead.release_id == TallyRelease.id)
    result = []
    for row, head in await s.execute(query.order_by(TallyRelease.created_at.desc())):
        d = definition(row)
        if audience(p, d):
            if head.release_id != row.id and not audience(p, definition(await s.get(TallyRelease, head.release_id))):
                continue
            result.append(descriptor(Release(row, head, d), p))
    return {"format": FORMAT, "releases": result, "builder": p.at_least("builder"), "admin": p.at_least("admin")}


async def plan(s: AsyncSession, p: Principal, body: Request) -> Json:
    await enforce_release_cutover(s, p, body.release_id, surface="gateway_mcp_a2a", purpose="gateway")
    planned = await service.prepare(s, p, body)
    return records.public_plan(planned.plan, builder=p.at_least("builder"), definition=planned.release.d)


async def execute(s: AsyncSession, p: Principal, body: Execute) -> Json:
    await enforce_release_cutover(s, p, body.request.release_id, surface="gateway_mcp_a2a", purpose="gateway")
    uid = await service.execute(s, p, body.request, plan_id=body.plan_id, key=body.key, allow_partial=body.allow_partial)
    return await records.present(s, p, uid)


async def verify(s: AsyncSession, p: Principal, uid: str) -> Json:
    row = (await records.load(s, p, uid))[uid]
    if row.kind == "analysis_v2":
        return await service.verify_v2(s, p, uid)
    handler = {**reports.VERIFIERS, "report": reports.verify}.get(row.kind, service.verify)
    return await handler(s, p, uid)


async def invoke(s: AsyncSession, p: Principal, command: str, data: Json) -> Json:
    require(permitted(p, command), "gateway_denied", "未授权此语义操作。", status=403)
    await validate_actor(s, p)
    try:
        body = COMMANDS[command][0].model_validate(data)
    except ValidationError as exc:
        fields = [".".join(map(str, e["loc"])) for e in exc.errors()[:8]]
        raise Refusal("invalid_request", "请按工具声明核对必填字段和类型。", fields=fields) from None
    match body:
        case Catalog():
            return await catalog(s, p, history=body.history)
        case questions.Question():
            return await questions.resolve(s, p, body)
        case Request():
            return await plan(s, p, body)
        case Execute():
            return await execute(s, p, body)
        case Lookup() if command == "verify":
            return await verify(s, p, body.id)
        case Lookup():
            return await records.present(s, p, body.id)
    raise Refusal("unknown_command", "不支持此语义操作。")


def task_projection(command: str, result: Json) -> Json:
    if command == "plan":
        return {"plan_id": result["plan_id"], "status": result["status"],
                "preview": "/api/tally/plan", "review_required": True}
    require(command == "execute", "invalid_action", "A2A 不支持此操作。")
    return {"record_id": result["id"], "href": "/api/tally/records/" + result["id"],
            **({"trust_label": result["trust_label"]} if result.get("trust_label") else {})}
