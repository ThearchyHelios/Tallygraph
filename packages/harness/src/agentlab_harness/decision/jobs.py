"""13h. `decision.jobs` — 企业决策智能后台解耦作业管理器（断连不丢、进度持久化、可重连、可显式取消）。

对标核心平台 `app/chat/job.py` 与 `app/data/entity_discovery.py` 的后台任务架构：
- 所有决策评估（`evaluate`）、历史策略回放（`replay`）与事件触发扇出（`trigger_fire`）均在独立后台
  `asyncio.Task` 中运行，与前端 HTTP/SSE 连接生命周期彻底解耦；
- 刷新页面、切换标签或网络闪断不会取消后端求解与封存；重新进入页面后可通过
  `GET /api/harness/decision-jobs` 与 `GET /api/harness/decision-jobs/{job_id}/events?after_seq=` 恢复实时进度；
- 只有显式调用 `cancel(job_id)` 或进程优雅关停 `shutdown()` 才会中止正在执行的作业；
- 进程重启启动时调用 `reap_interrupted()`，自动回收上次异常退出遗留的 `running/queued` 作业，杜绝界面永久转圈。
"""
from __future__ import annotations

import asyncio
import copy
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any, Literal
import uuid

from agentlab_harness._io import atomic_write_text, default_data_dir, file_mtime_ns, worker_owner
from agentlab_harness.bus import HarnessBus, harness_bus
from agentlab_harness.decision.schema import DecisionRequest, PolicyReplayRequest, utc_iso

if TYPE_CHECKING:
    from agentlab_harness.decision.engine import DecisionEngine

DecisionJobKind = Literal["evaluate", "replay", "trigger_fire"]
DecisionJobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]

_STAGE_LABELS: dict[int, tuple[str, int]] = {
    1: ("阶段 1/5：意图界定与目标约束解析", 16),
    2: ("阶段 2/5：事实快照与新鲜度核验", 32),
    3: ("阶段 3/5：垂直求解方法匹配与准入检查", 48),
    4: ("阶段 4/5：确定性求解、有界仿真与压测", 68),
    5: ("阶段 5/5：风险自检、资源竞争排查与 SHA-256 封存", 88),
}


@dataclass
class DecisionJob:
    job_id: str
    kind: DecisionJobKind
    title: str
    status: DecisionJobStatus = "queued"
    owner: str | None = None
    worker_owner: str | None = field(default_factory=worker_owner)
    cancel_requested: bool = False
    stage: int = 0
    phase: str = "任务已进入后台队列，准备执行…"
    progress_pct: int = 5
    done_items: int = 0
    total_items: int = 0
    decision_id: str | None = None
    method_id: str | None = None
    decision_domain: str = ""
    stream_session_id: str = ""
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: str = field(default_factory=utc_iso)
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str = field(default_factory=utc_iso)

    def to_dict(self, *, include_result: bool = True) -> dict[str, Any]:
        raw = asdict(self)
        if not include_result:
            raw["result"] = None
        return raw


class DecisionJobManager:
    """线程安全、磁盘持久化、按 `owner` 隔离的企业决策后台作业调度中心。"""

    _MAX_JOBS = 150

    def __init__(
        self,
        *,
        storage_dir: Path | None = None,
        bus: HarnessBus | None = None,
    ) -> None:
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._bus = bus or harness_bus
        self._lock = threading.Lock()
        self._loaded_path: str | None = None
        self._loaded_mtime_ns: int = 0
        self._last_persist_at: float = 0.0
        self._jobs: dict[str, DecisionJob] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}

    def _storage_path(self) -> Path:
        if self._explicit_dir is not None:
            self._explicit_dir.mkdir(parents=True, exist_ok=True)
            return self._explicit_dir / "jobs.json"
        d = default_data_dir() / "harness" / "decisions"
        d.mkdir(parents=True, exist_ok=True)
        return d / "jobs.json"

    def _ensure_loaded(self) -> None:
        path = self._storage_path()
        key = str(path.resolve())
        mtime = file_mtime_ns(path)
        with self._lock:
            if self._loaded_path == key and self._loaded_mtime_ns == mtime:
                return
            # 合并磁盘最新记录，同时保留本进程正在执行的内存态任务不被旧快照覆盖
            disk_jobs: dict[str, DecisionJob] = {}
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    rows = raw.get("jobs") if isinstance(raw, dict) else None
                    if isinstance(rows, list):
                        for r in rows:
                            if isinstance(r, dict) and r.get("job_id"):
                                jid = str(r["job_id"])
                                disk_jobs[jid] = DecisionJob(
                                    job_id=jid,
                                    kind=r.get("kind", "evaluate"),
                                    title=str(r.get("title") or "企业决策后台任务"),
                                    status=r.get("status", "failed"),
                                    owner=str(r["owner"]) if r.get("owner") else None,
                                    worker_owner=str(r["worker_owner"]) if r.get("worker_owner") else None,
                                    cancel_requested=bool(r.get("cancel_requested", False)),
                                    stage=int(r.get("stage") or 0),
                                    phase=str(r.get("phase") or ""),
                                    progress_pct=int(r.get("progress_pct") or 0),
                                    done_items=int(r.get("done_items") or 0),
                                    total_items=int(r.get("total_items") or 0),
                                    decision_id=str(r["decision_id"]) if r.get("decision_id") else None,
                                    method_id=str(r["method_id"]) if r.get("method_id") else None,
                                    decision_domain=str(r.get("decision_domain") or ""),
                                    stream_session_id=str(r.get("stream_session_id") or ""),
                                    result=r.get("result") if isinstance(r.get("result"), dict) else None,
                                    error=str(r["error"]) if r.get("error") else None,
                                    created_at=str(r.get("created_at") or utc_iso()),
                                    started_at=str(r["started_at"]) if r.get("started_at") else None,
                                    finished_at=str(r["finished_at"]) if r.get("finished_at") else None,
                                    updated_at=str(r.get("updated_at") or utc_iso()),
                                )
                except Exception:  # noqa: BLE001
                    pass
            if self._loaded_path != key:
                self._jobs.clear()
            for jid, dj in disk_jobs.items():
                if jid in self._tasks:
                    # 若其他 worker 写入了跨进程取消请求，同步触发本进程 cancel_event
                    if dj.cancel_requested and jid in self._cancel_events:
                        self._cancel_events[jid].set()
                    continue
                self._jobs[jid] = dj
            self._loaded_path = key
            self._loaded_mtime_ns = mtime

    def _persist(self, *, force: bool = True) -> None:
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
                items = [j for j in items if j.job_id in self._jobs]
            payload = {"jobs": [j.to_dict(include_result=True) for j in items]}
            self._loaded_path = str(path.resolve())
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            self._loaded_mtime_ns = file_mtime_ns(path)
            self._last_persist_at = time.monotonic()

    def _publish_job_event(self, event_type: str, job: DecisionJob, extra: dict[str, Any] | None = None) -> None:
        data: dict[str, Any] = {
            "job": job.to_dict(include_result=(event_type in ("decision.job.completed",))),
            **(extra or {}),
        }
        self._bus.publish(
            event_type,
            session_id=job.stream_session_id,
            data=data,
        )

    def _update(self, job_id: str, **changes: Any) -> DecisionJob | None:
        terminal_or_state = "status" in changes or "cancel_requested" in changes
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            for k, v in changes.items():
                if hasattr(job, k):
                    setattr(job, k, v)
            job.updated_at = utc_iso()
            snap = copy.deepcopy(job)
        self._persist(force=terminal_or_state)
        return snap

    def reap_interrupted(self, live: Any = None) -> int:
        """多进程安全回收：仅将属主进程已失活且仍处于 queued/running 的作业标记为 interrupted，绝不误杀存活 peer worker 的任务。"""
        self._ensure_loaded()
        reaped = 0
        now = utc_iso()
        with self._lock:
            for job in self._jobs.values():
                if job.status not in ("queued", "running"):
                    continue
                is_local = job.job_id in self._tasks
                if is_local:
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

    def get(self, job_id: str, *, include_result: bool = True) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"决策后台作业 `{job_id}` 不存在")
            return job.to_dict(include_result=include_result)

    def list_jobs(
        self,
        *,
        owner: str | None = None,
        active_only: bool = False,
        kind: DecisionJobKind | None = None,
        limit: int = 40,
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
            out.append(j.to_dict(include_result=include_result))
        out.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return out[: max(1, int(limit))]

    def active_count(self, *, owner: str | None = None) -> int:
        return len(self.list_jobs(owner=owner, active_only=True, limit=200))

    def _register_job(self, job: DecisionJob) -> DecisionJob:
        self._ensure_loaded()
        with self._lock:
            self._jobs[job.job_id] = job
            snap = copy.deepcopy(job)
        self._persist()
        self._publish_job_event("decision.job.queued", snap)
        return snap

    def submit_evaluate(
        self,
        engine: "DecisionEngine",
        raw_request: DecisionRequest | dict[str, Any],
        *,
        owner: str | None = None,
        persist: bool = True,
        seal: bool = True,
    ) -> dict[str, Any]:
        req = raw_request if isinstance(raw_request, DecisionRequest) else DecisionRequest.model_validate(raw_request)
        jid = f"djob_{uuid.uuid4().hex[:12]}"
        stream_sid = f"djob_stream_{jid}"
        req.session_id = stream_sid

        spec = engine.registry.resolve(method_id=req.method_id, decision_domain=req.decision_domain)
        method_label = spec.title if spec else (req.method_id or req.decision_domain or "企业决策评估")
        trigger_hint = (req.trigger_event or "").strip()
        title = f"{method_label} · {trigger_hint[:32]}" if trigger_hint else method_label

        job = DecisionJob(
            job_id=jid,
            kind="evaluate",
            title=title,
            status="queued",
            owner=owner or req.actor,
            stage=0,
            phase="已提交后台队列，正在启动七阶段决策门禁…",
            progress_pct=8,
            method_id=spec.method_id if spec else req.method_id,
            decision_domain=req.decision_domain or (spec.decision_domain if spec else ""),
            stream_session_id=stream_sid,
        )
        self._register_job(job)
        cancel_ev = asyncio.Event()
        self._cancel_events[jid] = cancel_ev

        async def _worker() -> None:
            started = utc_iso()
            snap0 = self._update(jid, status="running", started_at=started, stage=1, phase=_STAGE_LABELS[1][0], progress_pct=12)
            if snap0:
                self._publish_job_event("decision.job.started", snap0)

            def _on_stage(ev: Any) -> None:
                if ev.session_id != stream_sid:
                    return
                if ev.type == "decision.stage.entered":
                    st = int((ev.data or {}).get("stage") or 0)
                    label, pct = _STAGE_LABELS.get(st, (f"阶段 {st} 执行中…", min(90, 15 * st)))
                    u = self._update(jid, stage=st, phase=label, progress_pct=pct)
                    if u:
                        self._publish_job_event("decision.job.progress", u)
                elif ev.type == "decision.solver.completed":
                    u = self._update(jid, stage=4, phase="阶段 4/5：确定性求解与压测完成，正在整理权衡方案…", progress_pct=80)
                    if u:
                        self._publish_job_event("decision.job.progress", u)

            self._bus.on("decision.stage.entered", _on_stage)
            self._bus.on("decision.solver.completed", _on_stage)
            try:
                if cancel_ev.is_set():
                    raise asyncio.CancelledError()
                out = await engine.evaluate(req, persist=persist, seal=seal, owner=owner)
                if cancel_ev.is_set():
                    raise asyncio.CancelledError()
                dumped = out.model_dump()
                done_snap = self._update(
                    jid,
                    status="succeeded",
                    stage=5,
                    phase="七阶段评估与防篡改封存已完成",
                    progress_pct=100,
                    decision_id=out.decision_id,
                    result=dumped,
                    finished_at=utc_iso(),
                )
                if done_snap:
                    self._publish_job_event("decision.job.completed", done_snap, extra={"decision": dumped})
            except asyncio.CancelledError:
                c_snap = self._update(
                    jid,
                    status="cancelled",
                    phase="已由用户取消该后台决策任务",
                    finished_at=utc_iso(),
                )
                if c_snap:
                    self._publish_job_event("decision.job.cancelled", c_snap)
            except Exception as exc:  # noqa: BLE001
                f_snap = self._update(
                    jid,
                    status="failed",
                    phase=f"评估失败：{exc}",
                    error=str(exc),
                    finished_at=utc_iso(),
                )
                if f_snap:
                    self._publish_job_event("decision.job.failed", f_snap, extra={"error": str(exc)})
            finally:
                self._bus.off("decision.stage.entered", _on_stage)
                self._bus.off("decision.solver.completed", _on_stage)
                self._tasks.pop(jid, None)
                self._cancel_events.pop(jid, None)

        task = asyncio.create_task(_worker(), name=f"decision-eval-{jid}")
        self._tasks[jid] = task
        return self.get(jid, include_result=False)

    def submit_replay(
        self,
        engine: "DecisionEngine",
        raw_replay: PolicyReplayRequest | dict[str, Any],
        *,
        owner: str | None = None,
        restrict_owner: bool = False,
    ) -> dict[str, Any]:
        req = raw_replay if isinstance(raw_replay, PolicyReplayRequest) else PolicyReplayRequest.model_validate(raw_replay)
        jid = f"djob_{uuid.uuid4().hex[:12]}"
        stream_sid = f"djob_stream_{jid}"
        target_label = req.method_id or req.decision_domain or "全量历史决策"
        job = DecisionJob(
            job_id=jid,
            kind="replay",
            title=f"策略历史回放 · {target_label}",
            status="queued",
            owner=owner,
            phase="正在读取历史封存决策快照…",
            progress_pct=5,
            method_id=req.method_id,
            decision_domain=req.decision_domain or "",
            stream_session_id=stream_sid,
        )
        self._register_job(job)
        cancel_ev = asyncio.Event()
        self._cancel_events[jid] = cancel_ev

        async def _worker() -> None:
            snap0 = self._update(jid, status="running", started_at=utc_iso(), phase="正在准备历史样本回放…", progress_pct=10)
            if snap0:
                self._publish_job_event("decision.job.started", snap0)

            def _on_progress(done: int, total: int, cur_did: str) -> None:
                pct = 10 + int(85 * (done / max(1, total)))
                u = self._update(
                    jid,
                    done_items=done,
                    total_items=total,
                    progress_pct=min(96, pct),
                    phase=f"已复算 {done}/{total} 笔历史决策（当前：{cur_did}）",
                )
                if u:
                    self._publish_job_event("decision.job.progress", u)

            try:
                rep = await engine.replay_policy(
                    req,
                    owner=owner if restrict_owner else None,
                    on_progress=_on_progress,
                    cancel_event=cancel_ev,
                )
                if cancel_ev.is_set():
                    raise asyncio.CancelledError()
                dumped = rep.model_dump()
                done_snap = self._update(
                    jid,
                    status="succeeded",
                    done_items=rep.cases_evaluated,
                    total_items=rep.cases_evaluated,
                    progress_pct=100,
                    phase=f"策略回放完成：复算 {rep.cases_evaluated} 笔，翻转 {rep.cases_changed} 笔",
                    result=dumped,
                    finished_at=utc_iso(),
                )
                if done_snap:
                    self._publish_job_event("decision.job.completed", done_snap, extra={"replay": dumped})
            except asyncio.CancelledError:
                c_snap = self._update(jid, status="cancelled", phase="已取消历史策略回放任务", finished_at=utc_iso())
                if c_snap:
                    self._publish_job_event("decision.job.cancelled", c_snap)
            except Exception as exc:  # noqa: BLE001
                f_snap = self._update(jid, status="failed", phase=f"回放失败：{exc}", error=str(exc), finished_at=utc_iso())
                if f_snap:
                    self._publish_job_event("decision.job.failed", f_snap, extra={"error": str(exc)})
            finally:
                self._tasks.pop(jid, None)
                self._cancel_events.pop(jid, None)

        task = asyncio.create_task(_worker(), name=f"decision-replay-{jid}")
        self._tasks[jid] = task
        return self.get(jid, include_result=False)

    def submit_trigger_fire(
        self,
        engine: "DecisionEngine",
        event_type: str,
        payload: dict[str, Any],
        *,
        owner: str | None = None,
        restrict_owner: bool = False,
    ) -> dict[str, Any]:
        jid = f"djob_{uuid.uuid4().hex[:12]}"
        stream_sid = f"djob_stream_{jid}"
        job = DecisionJob(
            job_id=jid,
            kind="trigger_fire",
            title=f"业务事件触发 · {event_type}",
            status="queued",
            owner=owner,
            phase=f"正在匹配监听 `{event_type}` 的触发规则…",
            progress_pct=10,
            stream_session_id=stream_sid,
        )
        self._register_job(job)
        cancel_ev = asyncio.Event()
        self._cancel_events[jid] = cancel_ev

        async def _worker() -> None:
            snap0 = self._update(jid, status="running", started_at=utc_iso(), phase=f"正在执行事件 `{event_type}` 关联的决策评估…", progress_pct=30)
            if snap0:
                self._publish_job_event("decision.job.started", snap0)
            try:
                res = await engine.fire_event(
                    event_type,
                    payload,
                    owner=owner,
                    restrict_owner=restrict_owner,
                )
                if cancel_ev.is_set():
                    raise asyncio.CancelledError()
                matched_n = int(res.get("matched_count") or 0)
                hit_rows = res.get("triggered") or res.get("evaluated") or []
                first_did = next(
                    (str(x.get("decision_id")) for x in hit_rows if isinstance(x, dict) and x.get("decision_id")),
                    None,
                )
                done_snap = self._update(
                    jid,
                    status="succeeded",
                    done_items=matched_n,
                    total_items=matched_n,
                    progress_pct=100,
                    decision_id=first_did,
                    phase=f"事件触发完成：命中 {matched_n} 条规则",
                    result=res,
                    finished_at=utc_iso(),
                )
                if done_snap:
                    self._publish_job_event("decision.job.completed", done_snap, extra={"fire_result": res})
            except asyncio.CancelledError:
                c_snap = self._update(jid, status="cancelled", phase="已取消事件触发任务", finished_at=utc_iso())
                if c_snap:
                    self._publish_job_event("decision.job.cancelled", c_snap)
            except Exception as exc:  # noqa: BLE001
                f_snap = self._update(jid, status="failed", phase=f"事件触发失败：{exc}", error=str(exc), finished_at=utc_iso())
                if f_snap:
                    self._publish_job_event("decision.job.failed", f_snap, extra={"error": str(exc)})
            finally:
                self._tasks.pop(jid, None)
                self._cancel_events.pop(jid, None)

        task = asyncio.create_task(_worker(), name=f"decision-fire-{jid}")
        self._tasks[jid] = task
        return self.get(jid, include_result=False)

    def cancel(self, job_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"决策后台作业 `{job_id}` 不存在")
            job.cancel_requested = True
            ev = self._cancel_events.get(job_id)
            task = self._tasks.get(job_id)
        if ev is not None:
            ev.set()
        if task is not None and not task.done():
            task.cancel()
            self._persist(force=True)
        elif job.status in ("queued", "running"):
            c_snap = self._update(
                job_id,
                status="cancelled",
                cancel_requested=True,
                phase="已取消后台任务",
                finished_at=utc_iso(),
            )
            if c_snap:
                self._publish_job_event("decision.job.cancelled", c_snap)
        return self.get(job_id, include_result=False)

    async def shutdown(self, *, timeout_s: float = 3.0) -> None:
        """优雅关停：取消仍在运行的决策后台作业并持久化为 interrupted。"""
        tasks = list(self._tasks.items())
        for jid, ev in list(self._cancel_events.items()):
            ev.set()
        for _, t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.wait([t for _, t in tasks], timeout=timeout_s)
        now = utc_iso()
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
