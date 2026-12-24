"""全平台统一持久化后台作业中心（断连不丢、防重入、可续传 SSE、同源排队、启动回收与优雅关停）。

用于承接跨模块的异步长耗时任务：
- 本体跨源拓扑自动发现（`ontology_topology`）
- 问数据四步漏斗归因与双盲/反方复核（`turn_attribute`、`turn_audit`）
- 审批质询只读 Agent（`run_inquiry`）
- 表格配方 AI 起草（`table_draft_ai`）
- API 数据源分页拉取同步（`datasource_sync_api`，自动接入 `SourceLanes` 同源排队）
- 蓝图关节批量填充（`copilot_fill_joints`）
- 报告多单元按需评审（`evidence_judge`）
- 知识库文档解析入库与重建索引（`kb_ingest`、`kb_reindex`）
- Full Harness 长耗时子 Agent / 归因 / 本体发现 / 仿真（`harness_subagent`、`harness_attribute`、`harness_ontology_discover`、`harness_decision_simulate`）
"""
from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from contextlib import contextmanager
import copy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Awaitable, Callable, Iterator, Literal
import uuid

logger = logging.getLogger(__name__)

PlatformJobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "interrupted"})


class JobQuotaExceededError(ValueError):
    """单个拥有者并发活跃后台作业数达到安全上限。"""


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _worker_owner() -> str:
    try:
        from app.cluster import identity

        return identity.owner()
    except Exception:  # noqa: BLE001
        import os

        return f"local:{os.getpid()}"


def _mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


@dataclass(frozen=True)
class PlatformJobEvent:
    seq: int
    type: str
    job_id: str
    ts: str = field(default_factory=_utc_iso)
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


SHARED_JOB_KINDS = frozenset({
    "ontology_topology",
    "harness_ontology_discover",
    "kb_ingest",
    "kb_reindex",
    "datasource_sync_api",
    "datasource_introspect",
    "table_draft_ai",
})


@dataclass
class PlatformJob:
    job_id: str
    kind: str
    title: str
    status: PlatformJobStatus = "queued"
    owner: str | None = None
    worker_owner: str | None = field(default_factory=_worker_owner)
    cancel_requested: bool = False
    visibility: Literal["private", "shared"] = "private"
    dedupe_key: str | None = None
    href: str = "/"
    phase: str = "任务已进入后台队列，准备执行…"
    progress_pct: int = 5
    done_items: int = 0
    total_items: int = 0
    source_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: str = field(default_factory=_utc_iso)
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str = field(default_factory=_utc_iso)

    def to_dict(self, *, include_result: bool = True) -> dict[str, Any]:
        raw = asdict(self)
        if not include_result:
            raw["result"] = None
        return raw


class PlatformJobContext:
    """传递给后台协程的执行上下文：报告阶段进度、发布增量事件、响应协作式取消。"""

    def __init__(self, manager: "PlatformJobManager", job_id: str, cancel_event: asyncio.Event) -> None:
        self._manager = manager
        self.job_id = job_id
        self.cancel_event = cancel_event

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise asyncio.CancelledError()

    def progress(
        self,
        phase: str,
        *,
        progress_pct: int | None = None,
        done_items: int | None = None,
        total_items: int | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        changes: dict[str, Any] = {"phase": phase}
        if progress_pct is not None:
            changes["progress_pct"] = max(0, min(99, int(progress_pct)))
        if done_items is not None:
            changes["done_items"] = int(done_items)
        if total_items is not None:
            changes["total_items"] = int(total_items)
        snap = self._manager._update(self.job_id, meta_patch=meta, **changes)
        if snap is not None:
            self._manager._publish(self.job_id, "job.progress", {"job": snap.to_dict(include_result=False)})

    def emit(self, event_type: str, data: dict[str, Any]) -> None:
        self._manager._publish(self.job_id, event_type, dict(data))


class PlatformJobManager:
    """线程安全、磁盘持久化、按拥有者与 dedupe_key 治理的全平台后台作业调度器。"""

    _MAX_JOBS = 250
    _MAX_EVENTS_PER_JOB = 400
    _MAX_ACTIVE_PER_OWNER = 16

    def __init__(self, *, storage_dir: Path | None = None) -> None:
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._lock = threading.Lock()
        self._loaded_path: str | None = None
        self._loaded_mtime_ns: int = 0
        self._last_persist_at: float = 0.0
        self._jobs: dict[str, PlatformJob] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._seq_by_job: dict[str, int] = defaultdict(int)
        self._events: dict[str, deque[PlatformJobEvent]] = defaultdict(
            lambda: deque(maxlen=self._MAX_EVENTS_PER_JOB)
        )
        self._subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[PlatformJobEvent]]]] = defaultdict(set)

    def _storage_path(self) -> Path:
        if self._explicit_dir is not None:
            self._explicit_dir.mkdir(parents=True, exist_ok=True)
            return self._explicit_dir / "platform_jobs.json"
        from app.core.config import settings

        settings.data_dir.mkdir(parents=True, exist_ok=True)
        return settings.data_dir / "platform_jobs.json"

    def _ensure_loaded(self) -> None:
        path = self._storage_path()
        key = str(path.resolve())
        mtime = _mtime_ns(path)
        with self._lock:
            if self._loaded_path == key and self._loaded_mtime_ns == mtime:
                return
            disk_jobs: dict[str, PlatformJob] = {}
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    rows = raw.get("jobs") if isinstance(raw, dict) else None
                    if isinstance(rows, list):
                        for r in rows:
                            if not isinstance(r, dict) or not r.get("job_id"):
                                continue
                            jid = str(r["job_id"])
                            disk_jobs[jid] = PlatformJob(
                                job_id=jid,
                                kind=str(r.get("kind") or "generic"),
                                title=str(r.get("title") or "后台任务"),
                                status=r.get("status", "failed"),
                                owner=str(r["owner"]) if r.get("owner") else None,
                                worker_owner=str(r["worker_owner"]) if r.get("worker_owner") else None,
                                cancel_requested=bool(r.get("cancel_requested", False)),
                                visibility="shared" if r.get("visibility") == "shared" or str(r.get("kind") or "") in SHARED_JOB_KINDS else "private",
                                dedupe_key=str(r["dedupe_key"]) if r.get("dedupe_key") else None,
                                href=str(r.get("href") or "/"),
                                phase=str(r.get("phase") or ""),
                                progress_pct=int(r.get("progress_pct") or 0),
                                done_items=int(r.get("done_items") or 0),
                                total_items=int(r.get("total_items") or 0),
                                source_id=str(r["source_id"]) if r.get("source_id") else None,
                                meta=dict(r["meta"]) if isinstance(r.get("meta"), dict) else {},
                                result=r.get("result") if isinstance(r.get("result"), dict) else None,
                                error=str(r["error"]) if r.get("error") else None,
                                created_at=str(r.get("created_at") or _utc_iso()),
                                started_at=str(r["started_at"]) if r.get("started_at") else None,
                                finished_at=str(r["finished_at"]) if r.get("finished_at") else None,
                                updated_at=str(r.get("updated_at") or _utc_iso()),
                            )
                except Exception:  # noqa: BLE001
                    logger.warning("读取 platform_jobs.json 失败，已以空列表启动", exc_info=True)
            if self._loaded_path != key:
                self._jobs.clear()
            for jid, dj in disk_jobs.items():
                if jid in self._tasks:
                    if dj.cancel_requested and jid in self._cancel_events:
                        self._cancel_events[jid].set()
                    continue
                self._jobs[jid] = dj
            self._loaded_path = key
            self._loaded_mtime_ns = mtime

    def _persist(self, *, force: bool = True) -> None:
        from app.core import atomic

        now_m = time.monotonic()
        if not force and (now_m - self._last_persist_at) < 0.5:
            return
        path = self._storage_path()
        with self._lock:
            items = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
            if len(items) > self._MAX_JOBS:
                keep_ids = {j.job_id for j in items[: self._MAX_JOBS]}
                for jid in list(self._jobs.keys()):
                    if jid not in keep_ids and jid not in self._tasks:
                        self._jobs.pop(jid, None)
                        self._events.pop(jid, None)
                        self._seq_by_job.pop(jid, None)
                        if not self._subscribers.get(jid):
                            self._subscribers.pop(jid, None)
                items = [j for j in items if j.job_id in self._jobs]
            # 持久化时限制单个超大 result 体积，防止 jobs.json 膨胀
            serialized: list[dict[str, Any]] = []
            for j in items:
                d = j.to_dict(include_result=True)
                if d.get("result") is not None:
                    try:
                        encoded = json.dumps(d["result"], ensure_ascii=False, default=str)
                        if len(encoded) > 256_000:
                            d["result"] = {"_truncated": True, "summary": j.phase}
                    except Exception:  # noqa: BLE001
                        d["result"] = {"_truncated": True, "summary": j.phase}
                serialized.append(d)
            payload = {"jobs": serialized}
            self._loaded_path = str(path.resolve())
            try:
                atomic.write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")
                self._loaded_mtime_ns = _mtime_ns(path)
                self._last_persist_at = time.monotonic()
            except Exception:  # noqa: BLE001
                logger.warning("持久化 platform_jobs.json 失败", exc_info=True)

    @staticmethod
    def _safe_put(queue: asyncio.Queue[PlatformJobEvent], ev: PlatformJobEvent) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(ev)
        except asyncio.QueueFull:
            pass

    def _publish(self, job_id: str, event_type: str, data: dict[str, Any]) -> PlatformJobEvent:
        with self._lock:
            self._seq_by_job[job_id] += 1
            ev = PlatformJobEvent(
                seq=self._seq_by_job[job_id],
                type=event_type,
                job_id=job_id,
                data=dict(data),
            )
            self._events[job_id].append(ev)
            targets = list(self._subscribers.get(job_id, set()))
        for loop, queue in targets:
            if not loop.is_closed():
                loop.call_soon_threadsafe(self._safe_put, queue, ev)
        return ev

    def history(self, job_id: str, *, after_seq: int = 0) -> list[PlatformJobEvent]:
        with self._lock:
            return [e for e in self._events.get(job_id, ()) if e.seq > after_seq]

    @contextmanager
    def open_subscription(
        self,
        job_id: str,
        *,
        after_seq: int = 0,
        replay: bool = True,
    ) -> Iterator[tuple[list[PlatformJobEvent], asyncio.Queue[PlatformJobEvent]]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[PlatformJobEvent] = asyncio.Queue(maxsize=512)
        entry = (loop, queue)
        with self._lock:
            backlog = [e for e in self._events.get(job_id, ()) if e.seq > after_seq] if replay else []
            self._subscribers[job_id].add(entry)
        try:
            yield backlog, queue
        finally:
            with self._lock:
                self._subscribers[job_id].discard(entry)

    def _update(
        self,
        job_id: str,
        *,
        meta_patch: dict[str, Any] | None = None,
        **changes: Any,
    ) -> PlatformJob | None:
        force = "status" in changes or "cancel_requested" in changes
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            for k, v in changes.items():
                if hasattr(job, k):
                    setattr(job, k, v)
            if meta_patch:
                job.meta.update(meta_patch)
            job.updated_at = _utc_iso()
            snap = copy.deepcopy(job)
        self._persist(force=force)
        return snap

    def find_active_by_dedupe(
        self,
        dedupe_key: str,
        *,
        owner: str | None = None,
        visibility: Literal["private", "shared"] = "private",
    ) -> dict[str, Any] | None:
        self._ensure_loaded()
        with self._lock:
            for j in self._jobs.values():
                if j.dedupe_key == dedupe_key and j.status in ("queued", "running"):
                    if visibility == "private" and j.owner != owner:
                        continue
                    return j.to_dict(include_result=False)
        return None

    def get(self, job_id: str, *, include_result: bool = True) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"后台任务 `{job_id}` 不存在")
            return job.to_dict(include_result=include_result)

    def list_jobs(
        self,
        *,
        owner: str | None = None,
        active_only: bool = False,
        kind: str | None = None,
        dedupe_key: str | None = None,
        limit: int = 50,
        include_result: bool = False,
    ) -> list[dict[str, Any]]:
        self._ensure_loaded()
        with self._lock:
            rows = list(self._jobs.values())
        out: list[dict[str, Any]] = []
        for j in rows:
            if owner is not None and j.owner != owner:
                continue
            if active_only and j.status not in ("queued", "running"):
                continue
            if kind is not None and j.kind != kind:
                continue
            if dedupe_key is not None and j.dedupe_key != dedupe_key:
                continue
            out.append(j.to_dict(include_result=include_result))
        out.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return out[: max(1, int(limit))]

    def active_count(self, *, owner: str | None = None) -> int:
        return len(self.list_jobs(owner=owner, active_only=True, limit=300))

    def submit(
        self,
        *,
        kind: str,
        title: str,
        worker: Callable[[PlatformJobContext], Awaitable[dict[str, Any] | None]],
        owner: str | None = None,
        visibility: Literal["private", "shared"] | None = None,
        dedupe_key: str | None = None,
        href: str = "/",
        initial_phase: str = "任务已进入后台队列，准备执行…",
        meta: dict[str, Any] | None = None,
        source_lane: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """提交一个与请求连接彻底解耦的后台作业；若同 `dedupe_key` 已有运行中任务则直接复用返回。"""
        self._ensure_loaded()
        eff_vis: Literal["private", "shared"] = visibility or ("shared" if kind in SHARED_JOB_KINDS else "private")
        jid = f"pjob_{uuid.uuid4().hex[:12]}"
        job = PlatformJob(
            job_id=jid,
            kind=kind,
            title=title,
            status="queued",
            owner=owner,
            visibility=eff_vis,
            dedupe_key=dedupe_key,
            href=href,
            phase=initial_phase,
            progress_pct=5,
            source_id=source_lane[0] if source_lane else None,
            meta=dict(meta or {}),
        )
        with self._lock:
            if dedupe_key:
                for existing_j in self._jobs.values():
                    if existing_j.dedupe_key == dedupe_key and existing_j.status in ("queued", "running"):
                        if eff_vis == "private" and existing_j.owner != owner:
                            continue
                        if str(kind).startswith("harness_") and existing_j.owner != owner:
                            continue
                        return existing_j.to_dict(include_result=False)
            if owner:
                active_for_owner = sum(
                    1
                    for j in self._jobs.values()
                    if j.owner == owner and j.status in ("queued", "running")
                )
                if active_for_owner >= self._MAX_ACTIVE_PER_OWNER:
                    raise JobQuotaExceededError(
                        f"当前运行中的后台任务已达上限（{self._MAX_ACTIVE_PER_OWNER} 个），请等待部分任务完成或取消后再提交"
                    )
            self._jobs[jid] = job
            snap = copy.deepcopy(job)
        self._persist()
        self._publish(jid, "job.queued", {"job": snap.to_dict(include_result=False)})

        cancel_ev = asyncio.Event()
        self._cancel_events[jid] = cancel_ev
        ctx = PlatformJobContext(self, jid, cancel_ev)

        async def execute() -> None:
            from app.cluster import workloads

            workload = workloads.KINDS.get(kind)
            if kind == "monitoring_check" and (meta or {}).get("mode") == "check":
                workload = "check"
            if workload:
                self._update(jid, phase=f"{workloads.LABELS[workload]}排队中，等待可用名额…", progress_pct=8)
            async with workloads.admit(workload):
                await self._execute_body(jid, ctx, worker, cancel_ev)

        async def _runner() -> None:
            try:
                if source_lane is not None:
                    from app.core.job_runtime import lanes

                    source_id, lane_kind = source_lane
                    self._update(jid, phase="同源任务排队中，等待当前数据源空闲…", progress_pct=6)
                    async with lanes.hold(source_id, lane_kind, jid):
                        if cancel_ev.is_set():
                            raise asyncio.CancelledError()
                        await execute()
                else:
                    await execute()
            except asyncio.CancelledError:
                c_snap = self._update(
                    jid,
                    status="cancelled",
                    phase="已由用户取消该后台任务",
                    finished_at=_utc_iso(),
                )
                if c_snap is not None:
                    self._publish(jid, "job.cancelled", {"job": c_snap.to_dict(include_result=False)})
            except Exception as exc:  # noqa: BLE001
                logger.warning("后台任务 %s (%s) 执行失败：%s", jid, kind, exc)
                err_msg = str(exc) or exc.__class__.__name__
                f_snap = self._update(
                    jid,
                    status="failed",
                    phase=f"执行失败：{err_msg[:180]}",
                    error=err_msg,
                    finished_at=_utc_iso(),
                )
                if f_snap is not None:
                    self._publish(jid, "job.failed", {"job": f_snap.to_dict(include_result=False), "error": err_msg})
            finally:
                self._tasks.pop(jid, None)
                self._cancel_events.pop(jid, None)

        def settle_unstarted(task: asyncio.Task[Any]) -> None:
            # If cancelled before its first turn, a coroutine never enters its
            # try/finally. Free its quota, dedupe key and stream in that case too.
            if task.cancelled() and self._tasks.get(jid) is task:
                self._tasks.pop(jid, None)
                self._cancel_events.pop(jid, None)
                self.cancel(jid)

        task = asyncio.create_task(_runner(), name=f"pjob-{kind}-{jid}")
        self._tasks[jid] = task
        task.add_done_callback(settle_unstarted)
        return self.get(jid, include_result=False)

    async def _execute_body(
        self,
        jid: str,
        ctx: PlatformJobContext,
        worker: Callable[[PlatformJobContext], Awaitable[dict[str, Any] | None]],
        cancel_ev: asyncio.Event,
    ) -> None:
        if cancel_ev.is_set():
            raise asyncio.CancelledError()
        s_snap = self._update(jid, status="running", started_at=_utc_iso(), progress_pct=12)
        if s_snap is not None:
            self._publish(jid, "job.started", {"job": s_snap.to_dict(include_result=False)})
        result = await asyncio.wait_for(worker(ctx), timeout=1800.0)
        if cancel_ev.is_set():
            raise asyncio.CancelledError()
        res_dict = result if isinstance(result, dict) else ({"value": result} if result is not None else {})
        summary_phase = str(res_dict.get("_phase") or "后台任务已完成")
        done_snap = self._update(
            jid,
            status="succeeded",
            progress_pct=100,
            phase=summary_phase,
            result=res_dict,
            finished_at=_utc_iso(),
        )
        if done_snap is not None:
            self._publish(jid, "job.completed", {"job": done_snap.to_dict(include_result=True)})

    def cancel(self, job_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"后台任务 `{job_id}` 不存在")
            ev = self._cancel_events.get(job_id)
            task = self._tasks.get(job_id)
        if ev is not None:
            ev.set()
        if task is not None and not task.done():
            task.cancel()
        elif job.status in ("queued", "running"):
            c_snap = self._update(
                job_id,
                status="cancelled",
                cancel_requested=True,
                phase="已取消后台任务",
                finished_at=_utc_iso(),
            )
            if c_snap is not None:
                self._publish(job_id, "job.cancelled", {"job": c_snap.to_dict(include_result=False)})
        return self.get(job_id, include_result=False)

    async def wait(self, job_id: str, timeout: float | None = None) -> dict[str, Any]:
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            await asyncio.wait([task], timeout=timeout)
        return self.get(job_id, include_result=True)

    def reap_interrupted(self, live: Any = None) -> int:
        """多进程安全回收：仅将属主进程已失活且仍处于 queued/running 的作业标为 interrupted，绝不误杀存活 peer worker 任务。"""
        self._ensure_loaded()
        reaped = 0
        now = _utc_iso()
        with self._lock:
            for job in self._jobs.values():
                if job.status not in ("queued", "running"):
                    continue
                if job.job_id in self._tasks:
                    continue
                if live is not None and job.worker_owner and live.alive(job.worker_owner, local=False):
                    continue
                job.status = "interrupted"
                job.phase = "服务重启导致后台任务中断，请重新发起"
                job.error = "服务重启中断了未完成的后台作业"
                job.finished_at = now
                job.updated_at = now
                reaped += 1
        if reaped:
            self._persist(force=True)
        return reaped

    async def shutdown(self, *, timeout_s: float = 3.0) -> None:
        """优雅关停：取消仍在运行的平台后台作业并落盘为 interrupted。"""
        tasks = list(self._tasks.items())
        for _, ev in list(self._cancel_events.items()):
            ev.set()
        for _, t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.wait([t for _, t in tasks], timeout=timeout_s)
        now = _utc_iso()
        changed = False
        with self._lock:
            for jid, _ in tasks:
                job = self._jobs.get(jid)
                if job and job.status in ("queued", "running", "cancelled"):
                    job.status = "interrupted"
                    job.phase = "服务关闭中断了后台任务"
                    job.finished_at = now
                    job.updated_at = now
                    changed = True
        if changed:
            self._persist()


#: 进程内全局单例平台后台作业中心
platform_jobs = PlatformJobManager()
