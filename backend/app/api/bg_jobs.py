"""全平台统一后台作业 REST + 可断连续传 SSE 端点（/api/jobs）。"""
from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.core.bg_jobs import TERMINAL_STATUSES, platform_jobs
from app.db.base import get_session

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


def _access_context() -> tuple[str | None, bool, bool, bool]:
    """返回 `(owner, is_admin, is_builder, is_key)`，严格按角色与密钥作用域隔离私有作业。"""
    p = deps.current_principal()
    owner = (p.username or getattr(p, "user_id", None) or "").strip() or None
    if p.mode == "off":
        return owner, True, True, False
    is_key = p.via == "key"
    is_admin = (not is_key) and p.at_least("admin")
    is_builder = (not is_key) and p.at_least("builder")
    return owner, is_admin, is_builder, is_key


def _can_access_job(job: dict[str, Any], *, owner: str | None, is_admin: bool, is_builder: bool, is_key: bool) -> bool:
    if is_admin:
        return True
    if is_key:
        # 访问密钥通过 harness.read/run 接入，仅允许操作本人发起的 harness_* 后台作业（fail-closed）
        if not owner or job.get("owner") != owner:
            return False
        return str(job.get("kind") or "").startswith(("harness_", "decision_"))
    # 普通 user 或 builder 始终可访问自己发起的作业；仅 builder 可查看组织级 shared 作业（如本体拓扑/知识库/同步）
    if owner and job.get("owner") == owner:
        return True
    if is_builder and job.get("visibility") == "shared":
        return True
    return False


def _is_attribution_job(job: dict[str, Any]) -> bool:
    kind = str(job.get("kind") or "")
    return kind == "turn_attribute" or kind.startswith("monitoring_")


async def _monitoring_view(job: dict[str, Any]) -> dict[str, Any] | None:
    """A job's stored result and metadata never grant permanent access."""
    if not _is_attribution_job(job):
        return job
    from app.api.conversations import turn_access
    from app.db.base import SessionLocal
    from app.db.models_monitoring import MetricWatch
    from app.monitoring.projection import authorized_report, visible_metric_keys, visible_watch

    principal = deps.current_principal()
    meta = job.get("meta") or {}
    result = job.get("result") or {}
    chat = job["kind"] == "turn_attribute"
    run_field = "attribution_run_id" if chat else "diagnosis_run_id"
    run_id = result.get(run_field) or meta.get(run_field)
    if run_id and meta.get(run_field, run_id) != run_id:
        return None
    async with SessionLocal() as session:
        if chat:
            if not meta.get("turn_id") or (deps.restricted() and not deps.user_can_chat()):
                return None
            try:
                conversation, _ = await turn_access(session, meta["turn_id"])
            except HTTPException:
                return None
            if conversation.id != meta.get("conversation_id"):
                return None
        if meta.get("watch_id"):
            watch = await session.get(MetricWatch, meta["watch_id"])
            if not await visible_watch(session, watch, principal):
                return None
            if result:
                from app.api.monitoring import _manual_check_view, _watch_view

                if result.get("watch_id") != watch.id:
                    return None
                if job["kind"] == "monitoring_watch_check":
                    try:
                        result = await _manual_check_view(session, result, principal)
                    except HTTPException:
                        return None
                else:
                    result = _watch_view(result)
                return {**job, "result": result}
        elif not run_id:
            # A completed check needs its seal, even in the metadata-only job list.
            if result or job.get("status") == "succeeded":
                return None
            keys = await visible_metric_keys(session, principal)
            if keys is not None and meta.get("metric_key") not in keys:
                return None
        if run_id:
            try:
                fresh = await authorized_report(session, run_id=run_id, principal=principal)
            except HTTPException:
                return None
            if not result:
                return job
            if chat:
                fresh = {
                    "ok": True, "attribution_run_id": run_id, "attribution_tree": fresh.get("attribution_tree"),
                    "summary_markdown": fresh["summary_markdown"], "tier": fresh.get("tier"),
                    "pending_topology": result.get("pending_topology"),
                }
            return {**job, "result": fresh}
    return job


async def _stream_view(request: Request | None, job_id: str) -> dict[str, Any] | None:
    """Refresh the same session on each snapshot. Never continue with the opening role."""
    from app.auth.middleware import resolve

    original = deps.current_principal()
    if deps.auth_mode() != original.mode:
        return None
    principal = original
    if original.mode != "off":
        if not request or original.via != "session":
            return None
        principal = await resolve(dict(request.headers), original.mode)
        if not principal.user_id or principal.user_id != original.user_id:
            return None
    token = deps.set_principal(principal)
    try:
        current = platform_jobs.get(job_id, include_result=True)
        _assert_job_access(current)
        return await _monitoring_view(current)
    except (KeyError, HTTPException):
        return None
    finally:
        deps.reset_principal(token)


async def _checked_view(job):
    view = await _monitoring_view(job)
    if view is None:
        raise HTTPException(403, "当前无权查看该检查的结果。")
    return view


def _assert_job_access(job: dict[str, Any]) -> None:
    owner, is_admin, is_builder, is_key = _access_context()
    if not _can_access_job(job, owner=owner, is_admin=is_admin, is_builder=is_builder, is_key=is_key):
        raise HTTPException(status_code=403, detail="没有权限访问其他用户的后台任务")


def _iso(dt: Any) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        return dt
    try:
        return dt.isoformat()
    except Exception:
        return str(dt)


def _norm_status(raw: str | None) -> str:
    s = str(raw or "").strip().lower()
    if s in ("queued", "pending"):
        return "queued"
    if s in ("running", "in_progress"):
        return "running"
    if s in ("succeeded", "done", "completed", "ready", "partial"):
        return "succeeded"
    if s in ("failed", "error"):
        return "failed"
    if s in ("cancelled", "canceled"):
        return "cancelled"
    if s in ("interrupted", "suspended"):
        return "interrupted"
    return "running"


def _is_active_status(s: str) -> bool:
    return s in ("queued", "running")


@router.get("/summary")
async def get_jobs_summary(
    active_only: bool = Query(default=False),
    limit: int = Query(default=40, ge=1, le=200),
    db: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """统一聚合全平台 12 类后台作业中心摘要（一次请求，严格按 RBAC 过滤）。"""
    owner, is_admin, is_builder, is_key = _access_context()
    items: list[dict[str, Any]] = []

    # 1. PlatformJobManager (/api/jobs，已统一承接企业决策评估与全平台后台作业)
    for r in platform_jobs.list_jobs(owner=None, active_only=active_only, limit=200, include_result=False):
        if not _can_access_job(r, owner=owner, is_admin=is_admin, is_builder=is_builder, is_key=is_key):
            continue
        r = await _monitoring_view(r)
        if r is None:
            continue
        st = _norm_status(r.get("status"))
        kind_s = str(r.get("kind") or "platform")
        cat = "decision" if kind_s.startswith("decision") else "platform"
        meta_d = r.get("meta") if isinstance(r.get("meta"), dict) else {}
        ws_meta_id = str(meta_d.get("worksheet_id") or "").strip()
        conv_meta_id = str(meta_d.get("conversation_id") or "").strip()
        turn_meta_id = str(meta_d.get("turn_id") or "").strip()
        raw_href = str(r.get("href") or "").strip()
        if ws_meta_id and raw_href in ("", "/", "/decisions"):
            eff_href = f"/decisions/worksheets/{ws_meta_id}"
        elif kind_s == "turn_attribute" and conv_meta_id and turn_meta_id and "focus=attribution" not in raw_href:
            eff_href = f"/chat/{conv_meta_id}?turn={turn_meta_id}&focus=attribution"
        else:
            eff_href = raw_href or ("/decisions" if cat == "decision" else "/")
        items.append({
            "id": str(r["job_id"]),
            "source": "platform",
            "category": cat,
            "kind": kind_s,
            "title": str(r.get("title") or "后台任务"),
            "status": st,
            "phase": str(r.get("phase") or ("后台执行中…" if _is_active_status(st) else "")),
            "progress_pct": max(0, min(100, int(r.get("progress_pct") or 0))),
            "done_items": int(r.get("done_items") or 0),
            "total_items": int(r.get("total_items") or 0),
            "created_at": str(r.get("created_at") or ""),
            "started_at": r.get("started_at"),
            "finished_at": r.get("finished_at"),
            "href": eff_href,
            "cancellable": _is_active_status(st),
            "cancel_endpoint": f"/jobs/{r['job_id']}/cancel" if _is_active_status(st) else None,
            "raw_platform_job": r,
        })

    if is_key:
        items.sort(key=lambda x: (0 if _is_active_status(x["status"]) else 1, ""), reverse=False)
        active_items = [x for x in items if _is_active_status(x["status"])]
        done_items_list = sorted(
            [x for x in items if not _is_active_status(x["status"])],
            key=lambda x: str(x.get("created_at") or ""),
            reverse=True,
        )
        active_items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        merged = (active_items if active_only else active_items + done_items_list)[:limit]
        return {"count": len(merged), "active_count": len(active_items), "items": merged}

    # 3. DB-backed job tables
    from app.db.models import CaliberDraftJob, CaliberImportRun, CatalogDraftJob, CatalogProfileJob, Run
    from app.db.models_chat import ChatTurnJob
    from app.db.models_eval import EvalRun
    from app.db.models_metrics import SemanticDecomposeJob
    from app.db.models_ontology import EntityDiscoveryJob
    from app.db.models_sources import IntrospectJob

    active_statuses = ("queued", "running")

    # 3a. Workflow Runs (all active + recent for builders; own for normal users; always exclude hidden private runs)
    from sqlalchemy import not_
    from app.auth.access import hidden_runs

    principal = deps.current_principal()
    run_q = select(Run).where(not_(hidden_runs(principal))).order_by(desc(Run.created_at)).limit(10)
    if active_only:
        run_q = run_q.where(Run.status.in_(active_statuses))
    elif not is_builder:
        run_q = run_q.where(Run.status.in_(active_statuses))
    if not is_builder:
        if owner:
            run_q = run_q.where(Run.started_by == owner)
        else:
            run_q = None
    if run_q is not None:
        for run in (await db.execute(run_q)).scalars().all():
            if run.status not in active_statuses and active_only:
                continue
            st = _norm_status(run.status)
            if run.status == "interrupted":
                # interrupted workflow runs are typically waiting on approval, don't flood active count
                st = "interrupted"
            items.append({
                "id": f"run_{run.id}",
                "source": "run",
                "category": "workflow",
                "kind": "workflow_run",
                "title": f"工作流运行 · {run.workflow_name or run.id[:8]}",
                "status": st,
                "phase": "排队等待执行" if st == "queued" else ("工作流执行中…" if st == "running" else (run.error or "已结束")),
                "progress_pct": 50 if st == "running" else (10 if st == "queued" else 100),
                "done_items": 0,
                "total_items": 0,
                "created_at": _iso(run.created_at) or "",
                "started_at": _iso(run.started_at),
                "finished_at": _iso(run.finished_at),
                "href": f"/runs/{run.id}",
                "cancellable": _is_active_status(st),
                "cancel_endpoint": f"/runs/{run.id}/cancel" if _is_active_status(st) else None,
            })

    # 3b. ChatTurnJobs (active turns only, scoped by owner for non-admin)
    chat_q = select(ChatTurnJob).where(ChatTurnJob.status.in_(active_statuses)).order_by(desc(ChatTurnJob.created_at)).limit(8)
    if not is_admin:
        if owner:
            chat_q = chat_q.where(ChatTurnJob.actor == owner)
        else:
            chat_q = None
    if chat_q is not None:
        for cj in (await db.execute(chat_q)).scalars().all():
            st = _norm_status(cj.status)
            items.append({
                "id": f"chat_{cj.id}",
                "source": "chat_turn",
                "category": "chat",
                "kind": "chat_turn",
                "title": "问数据后台问答",
                "status": st,
                "phase": f"阶段：{cj.stage or '处理中'}",
                "progress_pct": 45 if st == "running" else 10,
                "done_items": 0,
                "total_items": 0,
                "created_at": _iso(cj.created_at) or "",
                "started_at": _iso(cj.started_at),
                "finished_at": _iso(cj.finished_at),
                "href": f"/chat/{cj.conversation_id}",
                "cancellable": False,
                "cancel_endpoint": None,
            })

    if is_builder:
        # 3c. EntityDiscoveryJob
        ed_q = select(EntityDiscoveryJob).order_by(desc(EntityDiscoveryJob.created_at)).limit(6)
        if active_only:
            ed_q = ed_q.where(EntityDiscoveryJob.status.in_(active_statuses))
        for ed in (await db.execute(ed_q)).scalars().all():
            st = _norm_status(ed.status)
            pct = int((ed.summary or {}).get("progress_pct") or (100 if st == "succeeded" else 20))
            items.append({
                "id": f"ont_{ed.id}",
                "source": "ontology",
                "category": "ontology",
                "kind": "entity_discovery",
                "title": "业务本体候选实体扫描",
                "status": st,
                "phase": str(ed.phase or ("正在扫描数据源与文档…" if _is_active_status(st) else "扫描已完成")),
                "progress_pct": max(5, min(100, pct)),
                "done_items": 0,
                "total_items": 0,
                "created_at": _iso(ed.created_at) or "",
                "started_at": _iso(ed.started_at),
                "finished_at": _iso(ed.finished_at),
                "href": "/data/ontology",
                "cancellable": _is_active_status(st),
                "cancel_endpoint": f"/ontology/discovery-jobs/{ed.id}/cancel" if _is_active_status(st) else None,
            })

        # 3d. CatalogDraftJob
        cd_q = select(CatalogDraftJob).order_by(desc(CatalogDraftJob.created_at)).limit(6)
        if active_only:
            cd_q = cd_q.where(CatalogDraftJob.status.in_(active_statuses))
        for cd in (await db.execute(cd_q)).scalars().all():
            st = _norm_status(cd.status)
            items.append({
                "id": f"catdraft_{cd.id}",
                "source": "catalog_draft",
                "category": "data",
                "kind": "catalog_draft",
                "title": "数据目录后台起草",
                "status": st,
                "phase": "部分完成" if cd.status == "partial" else (cd.notice or cd.error or ("目录起草中…" if _is_active_status(st) else "已完成")),
                "progress_pct": 50 if st == "running" else (10 if st == "queued" else 100),
                "done_items": 0,
                "total_items": 0,
                "created_at": _iso(cd.created_at) or "",
                "started_at": _iso(cd.started_at),
                "finished_at": _iso(cd.finished_at),
                "href": f"/data/catalog/{cd.source_id}",
                "cancellable": _is_active_status(st),
                "cancel_endpoint": f"/datasources/{cd.source_id}/catalog/draft-jobs/{cd.id}/cancel" if _is_active_status(st) else None,
            })

        # 3e. CatalogProfileJob
        cp_q = select(CatalogProfileJob).order_by(desc(CatalogProfileJob.created_at)).limit(6)
        if active_only:
            cp_q = cp_q.where(CatalogProfileJob.status.in_(active_statuses))
        for cp in (await db.execute(cp_q)).scalars().all():
            st = _norm_status(cp.status)
            items.append({
                "id": f"catprof_{cp.id}",
                "source": "catalog_profile",
                "category": "data",
                "kind": "catalog_profile",
                "title": "数据目录表剖析",
                "status": st,
                "phase": "部分完成" if cp.status == "partial" else ("数据剖析中…" if _is_active_status(st) else "已完成"),
                "progress_pct": 50 if st == "running" else (10 if st == "queued" else 100),
                "done_items": 0,
                "total_items": 0,
                "created_at": _iso(cp.created_at) or "",
                "started_at": _iso(cp.started_at),
                "finished_at": _iso(cp.finished_at),
                "href": f"/data/catalog/{cp.source_id}",
                "cancellable": _is_active_status(st),
                "cancel_endpoint": f"/datasources/{cp.source_id}/catalog/profile-jobs/{cp.id}/cancel" if _is_active_status(st) else None,
            })

        # 3f. IntrospectJob
        in_q = select(IntrospectJob).order_by(desc(IntrospectJob.created_at)).limit(6)
        if active_only:
            in_q = in_q.where(IntrospectJob.status.in_(active_statuses))
        for ij in (await db.execute(in_q)).scalars().all():
            st = _norm_status(ij.status)
            items.append({
                "id": f"introspect_{ij.id}",
                "source": "introspect",
                "category": "data",
                "kind": "introspect",
                "title": "数据源表结构探查",
                "status": st,
                "phase": ij.error or ("正在反射表结构…" if _is_active_status(st) else "探查已完成"),
                "progress_pct": 50 if st == "running" else (10 if st == "queued" else 100),
                "done_items": 0,
                "total_items": 0,
                "created_at": _iso(ij.created_at) or "",
                "started_at": _iso(ij.started_at),
                "finished_at": _iso(ij.finished_at),
                "href": f"/data/catalog/{ij.source_id}",
                "cancellable": _is_active_status(st),
                "cancel_endpoint": f"/datasources/{ij.source_id}/introspect-jobs/{ij.id}/cancel" if _is_active_status(st) else None,
            })

        # 3g. SemanticDecomposeJob
        sd_q = select(SemanticDecomposeJob).order_by(desc(SemanticDecomposeJob.created_at)).limit(6)
        if active_only:
            sd_q = sd_q.where(SemanticDecomposeJob.status.in_(active_statuses))
        for sd in (await db.execute(sd_q)).scalars().all():
            st = _norm_status(sd.status)
            items.append({
                "id": f"semdec_{sd.id}",
                "source": "semantic_decompose",
                "category": "ledger",
                "kind": "semantic_decompose",
                "title": f"口径文档智能拆解 · {sd.doc_title or sd.source_name or sd.id[:6]}",
                "status": st,
                "phase": str(sd.phase_label or sd.error or ("正在拆解文档…" if _is_active_status(st) else "拆解已完成")),
                "progress_pct": max(0, min(100, int(sd.progress or (100 if st == "succeeded" else 15)))),
                "done_items": 0,
                "total_items": 0,
                "created_at": _iso(sd.created_at) or "",
                "started_at": _iso(sd.started_at),
                "finished_at": _iso(sd.finished_at),
                "href": "/ledger/calibers",
                "cancellable": _is_active_status(st),
                "cancel_endpoint": f"/semantic-metrics/decompose-jobs/{sd.id}/cancel" if _is_active_status(st) else None,
            })

        # 3h. CaliberDraftJob & CaliberImportRun
        cal_q = select(CaliberDraftJob).where(CaliberDraftJob.status.in_(active_statuses)).order_by(desc(CaliberDraftJob.created_at)).limit(6)
        for cj in (await db.execute(cal_q)).scalars().all():
            st = _norm_status(cj.status)
            items.append({
                "id": f"caldraft_{cj.id}",
                "source": "caliber_draft",
                "category": "ledger",
                "kind": "caliber_draft",
                "title": "口径草稿后台起草",
                "status": st,
                "phase": cj.error or "正在从文档生成口径草稿…",
                "progress_pct": 50 if st == "running" else 10,
                "done_items": 0,
                "total_items": 0,
                "created_at": _iso(cj.created_at) or "",
                "started_at": _iso(cj.started_at),
                "finished_at": _iso(cj.finished_at),
                "href": "/ledger/drafts",
                "cancellable": False,
                "cancel_endpoint": None,
            })

        imp_q = select(CaliberImportRun).where(CaliberImportRun.status.in_(active_statuses)).order_by(desc(CaliberImportRun.created_at)).limit(6)
        for imp in (await db.execute(imp_q)).scalars().all():
            st = _norm_status(imp.status)
            tot = int(imp.items_total or 0)
            done_n = int(imp.items_decided or 0)
            pct = int(done_n * 100 / tot) if tot > 0 else (45 if st == "running" else 10)
            items.append({
                "id": f"calimp_{imp.id}",
                "source": "caliber_import",
                "category": "ledger",
                "kind": "caliber_import",
                "title": "口径增量重导入",
                "status": st,
                "phase": imp.error or "正在抽取与比对候选口径…",
                "progress_pct": pct,
                "done_items": done_n,
                "total_items": tot,
                "created_at": _iso(imp.created_at) or "",
                "started_at": _iso(imp.started_at),
                "finished_at": _iso(imp.finished_at),
                "href": "/ledger/drafts",
                "cancellable": False,
                "cancel_endpoint": None,
            })

        # 3i. EvalRun
        ev_q = select(EvalRun).order_by(desc(EvalRun.created_at)).limit(6)
        if active_only:
            ev_q = ev_q.where(EvalRun.status.in_(active_statuses))
        for ev in (await db.execute(ev_q)).scalars().all():
            st = _norm_status(ev.status)
            counts = ev.counts or {}
            tot = int(counts.get("total") or 0)
            done_n = int(counts.get("done") or 0)
            pct = int(done_n * 100 / tot) if tot > 0 else (100 if st == "succeeded" else (30 if st == "running" else 10))
            items.append({
                "id": f"eval_{ev.id}",
                "source": "eval",
                "category": "eval",
                "kind": "eval_run",
                "title": f"题集评测 · {ev.id[:8]}",
                "status": st,
                "phase": ev.stop_reason or ev.error or (f"已完成 {done_n}/{tot} 题" if tot else ("评测运行中…" if _is_active_status(st) else "评测完成")),
                "progress_pct": max(0, min(100, pct)),
                "done_items": done_n,
                "total_items": tot,
                "created_at": _iso(ev.created_at) or "",
                "started_at": _iso(ev.started_at),
                "finished_at": _iso(ev.finished_at),
                "href": f"/evals/runs/{ev.id}",
                "cancellable": _is_active_status(st),
                "cancel_endpoint": f"/evals/evaluations/{ev.id}/stop" if _is_active_status(st) else None,
            })

    active_items = [x for x in items if _is_active_status(x["status"])]
    inactive_items = [x for x in items if not _is_active_status(x["status"])]
    active_items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    inactive_items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    merged = (active_items if active_only else active_items + inactive_items)[:limit]
    return {"count": len(merged), "active_count": len(active_items), "items": merged}


@router.get("")
async def list_platform_jobs(
    active_only: bool = Query(default=False),
    kind: str | None = Query(default=None),
    dedupe_key: str | None = Query(default=None),
    include_result: bool = Query(default=False),
    limit: int = Query(default=40, ge=1, le=200),
) -> dict[str, Any]:
    owner, is_admin, is_builder, is_key = _access_context()
    raw_rows = platform_jobs.list_jobs(
        owner=None,
        active_only=active_only,
        kind=kind,
        dedupe_key=dedupe_key,
        limit=200,
        include_result=include_result,
    )
    visible = [
        r for r in raw_rows
        if _can_access_job(r, owner=owner, is_admin=is_admin, is_builder=is_builder, is_key=is_key)
    ]
    active_all = [
        r for r in platform_jobs.list_jobs(owner=None, active_only=True, limit=200, include_result=False)
        if _can_access_job(r, owner=owner, is_admin=is_admin, is_builder=is_builder, is_key=is_key)
    ]
    visible = [view for job in visible if (view := await _monitoring_view(job)) is not None]
    active_all = [job for job in active_all if await _monitoring_view(job) is not None]
    rows = visible[:limit]
    return {"count": len(rows), "active_count": len(active_all), "jobs": rows}


@router.get("/{job_id}")
async def get_platform_job(job_id: str) -> dict[str, Any]:
    try:
        job = platform_jobs.get(job_id, include_result=True)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_job_access(job)
    return await _checked_view(job)


@router.post("/{job_id}/cancel")
async def cancel_platform_job(job_id: str) -> dict[str, Any]:
    try:
        existing = platform_jobs.get(job_id, include_result=False)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_job_access(existing)
    await _checked_view(existing)
    return await _checked_view(platform_jobs.cancel(job_id))


@router.get("/{job_id}/events")
async def stream_platform_job_events(
    job_id: str,
    after_seq: int = Query(default=0, ge=0),
    request: Request = None,
) -> StreamingResponse:
    """可断连续传的后台作业进度 SSE 流（仅订阅；客户端断开绝不中止后台任务）。"""
    try:
        initial = platform_jobs.get(job_id, include_result=True)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_job_access(initial)
    initial = await _checked_view(initial)

    async def _sse() -> AsyncIterator[str]:
        cursor = int(after_seq)
        yield f"event: job.snapshot\ndata: {json.dumps({'job': initial}, ensure_ascii=False, default=str)}\n\n"
        if initial.get("status") in TERMINAL_STATUSES:
            return
        # Never replay an old job.completed body after a role change.
        if _is_attribution_job(initial):
            while True:
                await asyncio.sleep(0.5)
                current = await _stream_view(request, job_id)
                if current is None:
                    return
                yield f"event: job.snapshot\ndata: {json.dumps({'job': current}, ensure_ascii=False, default=str)}\n\n"
                if current.get("status") in TERMINAL_STATUSES:
                    return
        try:
            with platform_jobs.open_subscription(job_id, after_seq=cursor, replay=True) as (backlog, queue):
                for item in backlog:
                    if item.seq > cursor:
                        cursor = item.seq
                        yield f"event: {item.type}\ndata: {json.dumps(item.to_dict(), ensure_ascii=False, default=str)}\n\n"
                idle_ticks = 0
                while True:
                    cur = platform_jobs.get(job_id, include_result=True)
                    if cur.get("status") in TERMINAL_STATUSES:
                        for ev in platform_jobs.history(job_id, after_seq=cursor):
                            cursor = max(cursor, ev.seq)
                            yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False, default=str)}\n\n"
                        yield f"event: job.snapshot\ndata: {json.dumps({'job': cur}, ensure_ascii=False, default=str)}\n\n"
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=0.5)
                        idle_ticks = 0
                        if ev.seq <= cursor:
                            continue
                        cursor = ev.seq
                        yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False, default=str)}\n\n"
                    except asyncio.TimeoutError:
                        idle_ticks += 1
                        if idle_ticks >= 20:
                            idle_ticks = 0
                            yield ": ping\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            return

    return StreamingResponse(
        _sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
