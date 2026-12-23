"""审批质询：审批人针对待审报告里的一句话提问，只读 agent 现查现答（规则和做法见 engine/inquiry.py）。

- POST /api/runs/{run_id}/inquiries：{report, unit, quote?, question, approval_id?} → {inquiry, recorded, note}
- GET  /api/runs/{run_id}/inquiries?report=&unit=：{items: [Inquiry]}，封存前后的都算，按先后
- GET  /api/runs/{run_id}/inquiries/artifacts/{artifact_id}：质询引用过的工件 {id, content, masked[, mask_note]}——
  查询快照（queries[].artifact）照回答时的办法遮好：遮罩列（含起了别名、套了函数的）整列遮，别的列里整格是遮罩值的
  格子也遮，masked 是有格子整格被遮掉的列名（界面把这几列整列画成「已遮罩」）；一格文字里夹着遮罩值的（备注里写着
  手机号），只把那一截换成「已遮罩」，这一列不记进 masked。content.sql 就是事件里记下的那条（遮罩值已换掉），两处
  一字不差；content.checks（SQL 检查结果）的字段照证据面板，片段 sql_excerpt、说明 message 里的遮罩值照整条 SQL
  的换法换掉（截断处半截的值去掉）。回答文档
  （answer.doc_artifact）组装时就遮好了，原样给；回答里引用的报告指标（doc.catalog 里 m: 条目的 artifact，口径卡）
  也从这里取，界面一律按 doc.catalog[alias].artifact 取。没写进运行记录的回答（recorded 为假）在本进程里留一小时，
  这段时间里它引用的工件照样能取；之后、或者服务重启过，回 404。别的工件一律 404

不受理：409 {detail, code}（inquiry_not_open / inquiry_busy / inquiry_disabled）；输入不合法 422 {detail, field}，
field 指明是哪一项（前后端约定的形状，不是 FastAPI 自己那种校验错误数组，所以请求体自己解析）。
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.api.coded import CodedHTTPException
from app.api.runs import actor_of
from app.engine import inquiry
from app.engine.inquiry import InquiryRefused

router = APIRouter(prefix="/api/runs", tags=["inquiry"])


def _refused(e: InquiryRefused) -> Any:
    """不受理 → HTTP 响应。422 照约定只回 {detail, field}；其余带机读码的回 {detail, code}。"""
    if e.status == 422:
        return JSONResponse(status_code=422, content={"detail": e.message, "field": e.field})
    if e.code:
        raise CodedHTTPException(e.status, e.message, e.code)
    raise HTTPException(e.status, e.message)


@router.post("/{run_id}/inquiries", response_model=None)
async def ask_inquiry(
    run_id: str,
    request: Request,
    background: bool = Query(default=False, description="后台解耦执行并立即返回 202 任务单"),
    x_actor: str | None = Header(default=None),
) -> Any:
    """问一个问题。传 background=true 时进入后台解耦执行并立即返回 202，断连不丢失回答。"""
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        body = None
    try:
        parsed = inquiry.parse_ask(body)
    except InquiryRefused as e:
        return _refused(e)

    actor = actor_of(x_actor)
    if background:
        from app.api import deps
        from app.core.artifact_store import canonical_json, content_hash
        from app.core.bg_jobs import PlatformJobContext, platform_jobs

        owner = deps.current_principal().username or actor
        q_short = (parsed.question or "").strip()[:30]
        dedupe_key = f"run_inquiry:{run_id}"
        # 仍按运行号恢复进度。只允许本人重试同一个问题，其他人或同步质询占用时不回传任务。
        request_hash = content_hash(canonical_json(asdict(parsed)))
        if inquiry.inquiry_busy(run_id) and platform_jobs.find_active_by_dedupe(dedupe_key, owner=owner) is None:
            raise CodedHTTPException(409, inquiry.BUSY, inquiry.INQUIRY_BUSY)

        async def _run_inquiry(ctx: PlatformJobContext) -> dict[str, Any]:
            ctx.progress("正在调度只读核查代理查询底表并组织证据回复…", progress_pct=30)
            try:
                res = await inquiry.ask(run_id, parsed, actor=actor)
            except InquiryRefused as exc:
                raise RuntimeError(exc.message) from exc
            return {
                **(res if isinstance(res, dict) else {"result": res}),
                "_phase": "审批质询只读查数与证据回复已完成",
            }

        job = platform_jobs.submit(
            kind="run_inquiry",
            title=f"审批质询核查 · {q_short or parsed.unit}",
            worker=_run_inquiry,
            owner=owner,
            visibility="private",
            dedupe_key=dedupe_key,
            href=f"/runs/{run_id}",
            initial_phase="已提交后台审批质询任务…",
            meta={"run_id": run_id, "report": parsed.report, "unit": parsed.unit, "request_hash": request_hash},
        )
        # submit 可能复用同一运行里尚未结束的另一条质询，按解析后的全部提问字段核对。
        if job["meta"].get("request_hash") != request_hash:
            raise CodedHTTPException(409, inquiry.BUSY, inquiry.INQUIRY_BUSY)
        return JSONResponse(status_code=202, content=job)

    try:
        return await inquiry.ask(run_id, parsed, actor=actor)
    except InquiryRefused as e:
        return _refused(e)


@router.get("/{run_id}/inquiries", response_model=None)
async def list_inquiries(run_id: str, report: str | None = None, unit: str | None = None) -> Any:
    try:
        return {"items": await inquiry.list_inquiries(run_id, report=report or None, unit=unit or None)}
    except InquiryRefused as e:
        return _refused(e)


@router.get("/{run_id}/inquiries/artifacts/{artifact_id}", response_model=None)
async def inquiry_artifact(run_id: str, artifact_id: str) -> Any:
    try:
        return await inquiry.inquiry_artifact(run_id, artifact_id)
    except InquiryRefused as e:
        return _refused(e)

