"""问数据的一轮：发起、看、停。

- POST /api/chat/turns：发起一轮，202 {turn_id, turn}。新问带 conversation_id、question（可选 datasource_ids 限定数据源）；对已有
  的一轮重试、重新运行、放宽步数、跑一下、继续运行、接着收尾带 retry_of 和 mode（MODES），重试时 datasource_ids 给了就换范围
  （空数组是不限），不给沿用这一轮的。同一段对话里有一轮正在跑（停在审批上的不算）时 409 chat_turn_busy；继续运行被拒照
  POST /api/runs/{id}/continue 的说法（409，带那边的机器码）。
- GET /api/chat/turns/{id}：这一轮的任务现在怎样（status、stage、run_id、last_seq、attempt_seq……），连同那一行（turn）。老轮次
  没有任务时 job 为 null。
- GET /api/chat/turns/{id}/stream?after=<seq>：SSE。先回放 seq > after 的，再推实时；隔一拍没有新事件发一行注释心跳；这一轮不在
  进行中、也没有新的了，补一条 stream.end 再关（chat/log.py）。断了按收到的最后一个 seq 重连，补齐、不重复。
- POST /api/chat/turns/{id}/cancel：停止（取消生成、取消运行，照现有的取消规则）。已经结束的 409 chat_turn_finished。

权限照问数据的规矩：路由挂 chat_scope（使用者要管理员开了问数据），每个接口再按这一轮所属的对话核对归属（对话按人隔离，
conversations.turn_access / ensure_conversation_access）；访问密钥调不了（不在 auth/keys.KEY_ROUTES 里）。
"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.coded import CodedHTTPException
from app.chat import definition_maintenance, definition_requests, task_suggestions
from app.api.deps import actor_of, ensure_role
from app.db.base import get_session

router = APIRouter(tags=["chat"])


class TurnStartIn(BaseModel):
    conversation_id: str = Field(min_length=1)
    choice_turn: str | None = Field(default=None, min_length=1, max_length=64)
    definition_ref: str | None = Field(default=None, min_length=1, max_length=128)
    question: str = ""
    #: 仅为当前页面提供的参考文本，不能确定取数口径、范围或权限。
    dashboard_context: str | None = Field(default=None, max_length=1024)
    #: 这一问只查这几个数据源（id 或名字）。不给：新问不限，重试沿用这一轮的；空数组：不限
    datasource_ids: list[str] | None = None
    #: 对已有的哪一轮（重试、重新运行、继续运行……）
    retry_of: str | None = None
    #: ask | retry | rerun | max_steps | run | continue | resume（app/chat/job.MODES）。不给：新问是 ask，带 retry_of 是 retry
    mode: str | None = None
    #: 放宽到几步（mode=max_steps）
    max_steps: int | None = Field(default=None, ge=1, le=10_000)
    #: 问数模式：fast 快速直查 | deep 深度分析 | auto 自适应意图路由
    depth: Literal["fast", "deep", "auto"] | None = None
    #: 是否启用确定性复杂意图自动升级路由（显式传 true 时可将复杂归因/拆解/预测/跨源对账自动从 fast 升级至 deep）
    auto_route: bool = False


class TurnFeedbackIn(BaseModel):
    rating: Literal["up", "down"]
    reason: Literal["wrong_table", "wrong_caliber", "missing_filter", "data_issue", "good"] | None = None
    note: str = ""


class TurnDistillIn(BaseModel):
    note: str | None = None
    save_to_suite_id: str | None = Field(default=None, min_length=1)
    expected_submitted_at: str | None = Field(default=None, min_length=1)


class TurnAttributeIn(BaseModel):
    metric_key: str | None = None
    target_period: str | None = None
    base_period: str | None = None
    max_object_hops: int = Field(default=2, ge=0, le=3)
    allow_proposed: bool = False
    force_drill: bool = False
    filters: dict[str, Any] | None = None
    use_turn_scope: bool = True


class TurnAuditIn(BaseModel):
    kind: Literal["blind_recompute", "adversary"]


class TurnSolidifyIn(BaseModel):
    name: str | None = None
    description: str = ""


def _refused(e: Any) -> HTTPException:
    if e.code:
        return CodedHTTPException(e.status_code, e.message, e.code)
    return HTTPException(e.status_code, e.message)


# FastAPI 为路径中的斜杠和连字符生成相同的下划线。保留 /chat/turns 的原标识，
# 给另一组路径指定独立标识，避免生成客户端时同名操作相互覆盖。
@router.get("/api/chat-turns/feedback-queue", operation_id="list_chat_turn_feedback_queue")
@router.get("/api/chat/turns/feedback-queue")
async def get_feedback_queue(
    reason: str | None = Query(default=None),
    unhandled_only: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    from app.chat.feedback import list_feedback_queue

    ensure_role("builder")
    return await list_feedback_queue(session, reason=reason, unhandled_only=unhandled_only, limit=limit, offset=offset)


@router.post("/api/chat/task-suggestions")
async def suggest_tasks(payload: task_suggestions.Request, session: AsyncSession = Depends(get_session)):
    try:
        return await task_suggestions.suggest(session, payload.message)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None


class DefinitionReadIn(BaseModel):
    datasource_ids: list[str] = Field(default_factory=list)
    refs: list[str] = Field(default_factory=list, max_length=8)


@router.post("/api/chat/definitions")
async def read_definitions(payload: DefinitionReadIn, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Only the current reader's business descriptions, never editable metric payloads."""
    from app.chat.definitions import read

    return {"items": await read(session, payload.datasource_ids, payload.refs)}


@router.post("/api/chat/definitions/maintenance")
async def maintain_definition(payload: definition_maintenance.Request, session: AsyncSession = Depends(get_session),
                              x_actor: str | None = Header(default=None)) -> dict[str, Any]:
    return await definition_maintenance.handle(session, payload, actor_of(x_actor))


@router.post("/api/chat/definitions/requests")
async def definition_request(payload: definition_requests.Request, session: AsyncSession = Depends(get_session),
                             x_actor: str | None = Header(default=None)) -> dict[str, Any]:
    return await definition_requests.handle(session, payload, actor_of(x_actor))


@router.get("/api/chat/turns/{turn_id}/definitions")
async def compare_choices(turn_id: str, session: AsyncSession = Depends(get_session),
                          x_actor: str | None = Header(default=None)) -> JSONResponse:
    from app.chat.definitions import pending

    items = await pending(session, turn_id, actor_of(x_actor))
    return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})


@router.get("/api/chat/turns/{turn_id}/answer-definitions")
async def answer_definitions(turn_id: str = Path(max_length=32), run_id: str = Query(min_length=1, max_length=32),
                             session: AsyncSession = Depends(get_session)) -> JSONResponse:
    from app.chat.answer_definitions import Answer, read

    items = await read(session, Answer(turn_id=turn_id, run_id=run_id))
    return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})


@router.post("/api/chat/turns", status_code=202)
async def start_turn(payload: TurnStartIn, session: AsyncSession = Depends(get_session),
                     x_actor: str | None = Header(default=None)) -> dict[str, Any]:
    from app.api.conversations import _get, turn_access, turn_out
    from app.chat import job as chat_job

    if payload.choice_turn and payload.definition_ref:
        raise HTTPException(422, "请只选择一份口径。")
    retry_of = None
    if payload.retry_of:
        if payload.choice_turn or payload.definition_ref:
            raise HTTPException(422, "重试时不能更换口径。")
        if payload.dashboard_context is not None:
            raise HTTPException(422, "重试时不能更换看板背景。")
        conversation, retry_of = await turn_access(session, payload.retry_of)
        if conversation.id != payload.conversation_id:
            raise HTTPException(404, "该轮对话不属于这段对话")
    else:
        conversation = await _get(session, payload.conversation_id)
    try:
        turn_id = await chat_job.start(
            session,
            conversation=conversation,
            question=payload.question,
            datasource_ids=payload.datasource_ids,
            actor=actor_of(x_actor),
            mode=payload.mode,
            retry_of=retry_of,
            max_steps=payload.max_steps,
            depth=payload.depth,
            auto_route=payload.auto_route,
            choice_turn=payload.choice_turn,
            definition_ref=payload.definition_ref,
            **({"dashboard_context": payload.dashboard_context} if payload.dashboard_context else {}),
        )
    except chat_job.TurnRefused as e:
        raise _refused(e) from e
    from app.db.base import SessionLocal
    from app.db.models import ConversationTurn

    async with SessionLocal() as fresh:
        row = await fresh.get(ConversationTurn, turn_id)
        turn = (await turn_out(fresh, row)).model_dump(mode="json") if row is not None else None
    return {"turn_id": turn_id, "turn": turn}


@router.get("/api/chat/turns/{turn_id}")
async def get_turn(turn_id: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    from app.api.conversations import turn_access, turn_out
    from app.chat import job as chat_job

    _, row = await turn_access(session, turn_id)
    return {"id": row.id, "conversation_id": row.conversation_id, "job": await chat_job.state(session, row.id),
            "turn": (await turn_out(session, row)).model_dump(mode="json")}


@router.get("/api/chat/turns/{turn_id}/stream")
async def stream_turn(turn_id: str, after: int = Query(default=0, ge=0),
                      session: AsyncSession = Depends(get_session)) -> StreamingResponse:
    from app.api.conversations import turn_access
    from app.chat import job as chat_job
    from app.chat import log as turn_log

    await turn_access(session, turn_id)
    await session.close()   # 流可能开很久：核对完就把这次请求的会话还回去

    async def active() -> str | None:
        return await chat_job.stream_status(turn_id)

    return StreamingResponse(turn_log.stream(turn_id, after, active=active), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/api/chat/turns/{turn_id}/cancel")
async def cancel_turn(turn_id: str, session: AsyncSession = Depends(get_session),
                      x_actor: str | None = Header(default=None)) -> dict[str, Any]:
    from app.api.conversations import turn_access
    from app.chat import job as chat_job

    await turn_access(session, turn_id)
    await session.close()
    if not await chat_job.cancel(turn_id, actor_of(x_actor)):
        raise CodedHTTPException(409, "这一轮已经结束，无需停止", chat_job.TURN_FINISHED)
    return {"ok": True}


@router.post("/api/chat-turns/{turn_id}/feedback", operation_id="submit_chat_turn_feedback")
@router.post("/api/chat/turns/{turn_id}/feedback")
async def post_turn_feedback(
    turn_id: str,
    payload: TurnFeedbackIn,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    from app.api.conversations import turn_access
    from app.chat.feedback import save_turn_feedback

    await turn_access(session, turn_id)
    return await save_turn_feedback(
        session,
        turn_id=turn_id,
        rating=payload.rating,
        reason=payload.reason,
        note=payload.note,
        actor=actor_of(x_actor),
    )


@router.post("/api/chat-turns/{turn_id}/distill", operation_id="distill_chat_turn_feedback")
@router.post("/api/chat/turns/{turn_id}/distill")
async def post_turn_distill(
    turn_id: str,
    payload: TurnDistillIn | None = None,
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> dict[str, Any]:
    from app.api.conversations import turn_access
    from app.chat.feedback import distill_turn_feedback

    body = payload or TurnDistillIn()
    # 提炼结果含底表与表达式。使用者可以提交纠错，由搭建者审阅草稿及选择题集。
    ensure_role("builder")
    _, row = await turn_access(session, turn_id)
    return await distill_turn_feedback(
        session,
        turn=row,
        note=body.note,
        save_to_suite_id=body.save_to_suite_id,
        expected_submitted_at=body.expected_submitted_at,
        actor=actor_of(x_actor),
    )


@router.get("/api/chat/turns/{turn_id}/attribution-context")
async def get_turn_attribution_context(
    turn_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    from app.api.conversations import turn_access
    from app.chat.turn_attribution import inspect_turn_attribution_context

    _, row = await turn_access(session, turn_id)
    return await inspect_turn_attribution_context(session, turn=row)


@router.post("/api/chat/turns/{turn_id}/attribute", response_model=None)
async def post_turn_attribute(
    turn_id: str,
    payload: TurnAttributeIn | None = None,
    background: bool = Query(default=False, description="后台解耦执行并立即返回 202 任务单"),
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> Any:
    from app.api import deps
    from app.api.conversations import turn_access
    from app.chat.turn_attribution import execute_turn_attribution
    from app.db.models import ConversationTurn

    body = payload or TurnAttributeIn()
    conv, row = await turn_access(session, turn_id)
    actor = actor_of(x_actor)

    if background:
        from app.core.bg_jobs import PlatformJobContext, platform_jobs
        from app.db.base import SessionLocal

        owner = deps.current_principal().username or actor

        from app.core.artifact_store import canonical_json, content_hash
        from app.api.conversations import turn_run_id

        original_run = turn_run_id(row)
        selection = content_hash(canonical_json([owner, original_run, body.model_dump(mode="json")]))

        async def _run_attr(ctx: PlatformJobContext) -> dict[str, Any]:
            ctx.progress("正在检查变化幅度和指标构成…", progress_pct=25)
            async with SessionLocal() as bg_session:
                bg_row = await bg_session.get(ConversationTurn, turn_id)
                if bg_row is None:
                    raise ValueError("对话轮次不存在或已被删除")
                if turn_run_id(bg_row) != original_run:
                    raise ValueError("本次问数已经重新运行，请重新选择要分析的指标。")
                ctx.check_cancelled()
                ctx.progress("核对相关业务对象和事件…", progress_pct=60)
                res = await execute_turn_attribution(
                    bg_session,
                    turn=bg_row,
                    metric_key=body.metric_key,
                    target_period=body.target_period,
                    base_period=body.base_period,
                    max_object_hops=body.max_object_hops,
                    allow_proposed=body.allow_proposed,
                    force_drill=body.force_drill,
                    filters=body.filters,
                    use_turn_scope=body.use_turn_scope,
                    actor=actor,
                )
                ctx.check_cancelled()
                await bg_session.commit()
            attr_run_id = str((res or {}).get("attribution_run_id") or "") if isinstance(res, dict) else ""
            if attr_run_id:
                ctx.progress(
                    "已保存归因结果和证据",
                    progress_pct=98,
                    meta={"attribution_run_id": attr_run_id},
                )
            return {
                **(res if isinstance(res, dict) else {"result": res}),
                "_phase": "已保存归因结果和证据",
            }

        job = platform_jobs.submit(
            kind="turn_attribute",
            title=f"问数据四步异动归因 · {body.metric_key or '自动识别'}",
            worker=_run_attr,
            owner=owner,
            dedupe_key=f"turn_attribute:{turn_id}:{selection}",
            href=f"/chat/{conv.id}?turn={turn_id}&focus=attribution",
            initial_phase="已提交后台归因分析队列…",
            meta={"turn_id": turn_id, "conversation_id": conv.id, "metric_key": body.metric_key},
        )
        return JSONResponse(status_code=202, content=job)

    try:
        return await execute_turn_attribution(
            session,
            turn=row,
            metric_key=body.metric_key,
            target_period=body.target_period,
            base_period=body.base_period,
            max_object_hops=body.max_object_hops,
            allow_proposed=body.allow_proposed,
            force_drill=body.force_drill,
            filters=body.filters,
            use_turn_scope=body.use_turn_scope,
            actor=actor,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/api/chat/turns/{turn_id}/audit", response_model=None)
async def post_turn_audit(
    turn_id: str,
    payload: TurnAuditIn,
    background: bool = Query(default=False, description="后台解耦执行并立即返回 202 任务单"),
    session: AsyncSession = Depends(get_session),
    x_actor: str | None = Header(default=None),
) -> Any:
    from app.api import deps
    from app.api.conversations import turn_access
    from app.chat.turn_attribution import execute_turn_audit
    from app.db.models import ConversationTurn

    ensure_role("builder")
    conv, row = await turn_access(session, turn_id)
    actor = actor_of(x_actor)

    if background:
        from app.core.bg_jobs import PlatformJobContext, platform_jobs
        from app.db.base import SessionLocal

        owner = deps.current_principal().username or actor
        kind_label = "双盲独立复算" if payload.kind == "blind_recompute" else "反方对抗审稿"

        async def _run_audit(ctx: PlatformJobContext) -> dict[str, Any]:
            ctx.progress(f"正在启动「{kind_label}」子核查并重新取数…", progress_pct=30)
            async with SessionLocal() as bg_session:
                bg_row = await bg_session.get(ConversationTurn, turn_id)
                if bg_row is None:
                    raise ValueError("对话轮次不存在或已被删除")
                ctx.check_cancelled()
                res = await execute_turn_audit(
                    bg_session,
                    turn=bg_row,
                    kind=payload.kind,
                    actor=actor,
                )
                ctx.check_cancelled()
                await bg_session.commit()
            return {
                **(res if isinstance(res, dict) else {"result": res}),
                "_phase": f"「{kind_label}」核查已完成并写回证据留痕",
            }

        job = platform_jobs.submit(
            kind="turn_audit",
            title=f"问数据独立核查 · {kind_label}",
            worker=_run_audit,
            owner=owner,
            dedupe_key=f"turn_audit:{turn_id}:{payload.kind}",
            href=f"/chat/{conv.id}",
            initial_phase=f"已提交后台「{kind_label}」任务…",
            meta={"turn_id": turn_id, "conversation_id": conv.id, "audit_kind": payload.kind},
        )
        return JSONResponse(status_code=202, content=job)

    try:
        return await execute_turn_audit(
            session,
            turn=row,
            kind=payload.kind,
            actor=actor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/api/chat/turns/{turn_id}/solidify")
async def post_turn_solidify(
    turn_id: str,
    payload: TurnSolidifyIn | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    from app.api.conversations import turn_access
    from app.chat.turn_attribution import execute_turn_solidify

    ensure_role("builder")
    body = payload or TurnSolidifyIn()
    _, row = await turn_access(session, turn_id)
    try:
        return await execute_turn_solidify(
            session,
            turn=row,
            name=body.name,
            description=body.description,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
