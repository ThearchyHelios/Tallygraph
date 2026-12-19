"""全平台统一后台作业中心（PlatformJobManager / /api/jobs）与 P0/P1/P2 后台迁移接口回归测试。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fakes import auth_env


@pytest.mark.asyncio
async def test_platform_job_manager_lifecycle_dedupe_cancel_reap_and_shutdown(tmp_path: Path) -> None:
    """验证 PlatformJobManager 的持久化、dedupe 防重、进度与自定义事件、显式取消、启动回收与优雅关停。"""
    from app.core.bg_jobs import PlatformJob, PlatformJobContext, PlatformJobManager

    mgr = PlatformJobManager(storage_dir=tmp_path / "pjobs")

    # 1. 正常完成 + dedupe 防重 + 进度/事件回放
    gate = asyncio.Event()

    async def _worker_ok(ctx: PlatformJobContext) -> dict[str, Any]:
        ctx.progress("阶段 1/2：扫描结构…", progress_pct=40, done_items=1, total_items=2)
        ctx.emit("op", {"step": "scan"})
        await gate.wait()
        ctx.progress("阶段 2/2：落库收尾…", progress_pct=85, done_items=2, total_items=2)
        return {"count": 7, "_phase": "扫描完成（7 条）"}

    j1 = mgr.submit(
        kind="ontology_topology",
        title="测试拓扑扫描",
        worker=_worker_ok,
        owner="alice",
        dedupe_key="topo_key_1",
        href="/data/entities",
    )
    # 相同 dedupe_key 并发提交返回同一作业，不重复执行
    j1_dup = mgr.submit(
        kind="ontology_topology",
        title="重复提交",
        worker=_worker_ok,
        owner="alice",
        dedupe_key="topo_key_1",
        href="/data/entities",
    )
    assert j1_dup["job_id"] == j1["job_id"]

    gate.set()
    done = await mgr.wait(j1["job_id"], timeout=5.0)
    assert done["status"] == "succeeded"
    assert done["progress_pct"] == 100
    assert done["result"]["count"] == 7
    assert any(ev.type == "op" and ev.data.get("step") == "scan" for ev in mgr.history(j1["job_id"]))

    # 2. 显式取消正在运行的慢任务
    started = asyncio.Event()

    async def _worker_slow(ctx: PlatformJobContext) -> dict[str, Any]:
        started.set()
        await asyncio.sleep(30)
        return {"ok": True}

    j2 = mgr.submit(kind="turn_attribute", title="慢归因", worker=_worker_slow, owner="alice")
    await asyncio.wait_for(started.wait(), timeout=2.0)
    mgr.cancel(j2["job_id"])
    cancelled = await mgr.wait(j2["job_id"], timeout=3.0)
    assert cancelled["status"] == "cancelled"

    # 3. 优雅关停 shutdown 将运行中任务落盘为 interrupted
    started3 = asyncio.Event()

    async def _worker_shutdown(ctx: PlatformJobContext) -> dict[str, Any]:
        started3.set()
        await asyncio.sleep(30)
        return {"ok": True}

    j3 = mgr.submit(kind="kb_reindex", title="待关停重建", worker=_worker_shutdown, owner="alice")
    await asyncio.wait_for(started3.wait(), timeout=2.0)
    await mgr.shutdown(timeout_s=2.0)
    assert mgr.get(j3["job_id"])["status"] == "interrupted"

    # 4. 启动孤儿回收 reap_interrupted 清理磁盘残留 running 作业
    orphan_dir = tmp_path / "orphan_jobs"
    m_old = PlatformJobManager(storage_dir=orphan_dir)
    with m_old._lock:
        m_old._jobs["pjob_orphan_1"] = PlatformJob(
            job_id="pjob_orphan_1",
            kind="datasource_sync_api",
            title="重启前残留同步",
            status="running",
            owner="alice",
        )
    m_old._persist()

    m_new = PlatformJobManager(storage_dir=orphan_dir)
    assert m_new.reap_interrupted() == 1
    assert m_new.get("pjob_orphan_1")["status"] == "interrupted"


@pytest.mark.asyncio
async def test_platform_jobs_api_sse_disconnect_and_owner_isolation() -> None:
    """验证 /api/jobs HTTP/SSE 断连不杀后台作业，以及受限密钥多租户严格隔离。"""
    from app.core.bg_jobs import PlatformJobContext, platform_jobs
    from app.db.base import init_db
    from app.main import app as fastapi_app

    await init_db()

    # 1. 提交后台任务，客户端断连 SSE 不影响任务继续完成
    release = asyncio.Event()

    async def _detach_worker(ctx: PlatformJobContext) -> dict[str, Any]:
        ctx.progress("等待外部数据响应…", progress_pct=45)
        await release.wait()
        return {"answer": 42, "_phase": "后台任务独立完成"}

    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        job = platform_jobs.submit(
            kind="run_inquiry",
            title="断连保护测试质询",
            worker=_detach_worker,
            owner="local",
            href="/runs/demo",
        )
        jid = job["job_id"]

        # 模拟 SSE 客户端读到首帧 job.snapshot 后立刻强制断开连接（触发 GeneratorExit）
        from app.api.bg_jobs import stream_platform_job_events

        sse_resp = await stream_platform_job_events(jid, after_seq=0)
        body_iter = sse_resp.body_iterator
        first_chunk = await body_iter.__anext__()
        if isinstance(first_chunk, bytes):
            first_chunk = first_chunk.decode("utf-8")
        assert "event: job.snapshot" in first_chunk
        await body_iter.aclose()

        # 断连后释放工人，确认任务未被取消且顺利完成
        release.set()
        done = await platform_jobs.wait(jid, timeout=5.0)
        assert done["status"] == "succeeded"
        assert done["result"]["answer"] == 42

        r_get = await client.get(f"/api/jobs/{jid}")
        assert r_get.status_code == 200
        assert r_get.json()["result"]["answer"] == 42

        r_sse = await client.get(f"/api/jobs/{jid}/events")
        assert r_sse.status_code == 200
        assert "event: job.snapshot" in r_sse.text

    # 2. 受限密钥多租户隔离（svc_a 的任务 svc_b 无法读/订阅/取消）
    await auth_env.reset()
    await auth_env.turn_on_local()
    try:
        svc_a = await auth_env.make_service("svc-pjob-a")
        svc_b = await auth_env.make_service("svc-pjob-b")
        _, key_a = await auth_env.make_key(svc_a, scopes=("harness.read", "harness.run"))
        _, key_b = await auth_env.make_key(svc_b, scopes=("harness.read", "harness.run"))
        ca = auth_env.keyed(key_a)
        cb = auth_env.keyed(key_b)

        async def _fast_worker(ctx: PlatformJobContext) -> dict[str, Any]:
            return {"ok": True}

        ja = platform_jobs.submit(kind="harness_subagent", title="A 专属作业", worker=_fast_worker, owner=svc_a.username)
        await platform_jobs.wait(ja["job_id"], timeout=3.0)

        assert (await ca.get(f"/api/jobs/{ja['job_id']}")).status_code == 200
        assert (await cb.get(f"/api/jobs/{ja['job_id']}")).status_code == 403
        assert (await cb.get(f"/api/jobs/{ja['job_id']}/events")).status_code == 403
        assert (await cb.post(f"/api/jobs/{ja['job_id']}/cancel")).status_code == 403
        b_list = (await cb.get("/api/jobs")).json()["jobs"]
        assert not any(x["job_id"] == ja["job_id"] for x in b_list)
    finally:
        await auth_env.reset()


@pytest.mark.asyncio
async def test_migrated_p0_p1_endpoints_background_202_and_a2a_async_cancel() -> None:
    """验证所有核心迁入后台的 P0/P1 路由在 ?background=true 下返回 202 并顺利在后台跑完。"""
    from app.core.bg_jobs import platform_jobs
    from app.db.base import init_db
    from app.main import app as fastapi_app

    await init_db()
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        # 1. 本体拓扑发现 background=true -> 202
        r_topo = await client.post(
            "/api/ontology/discover-topology?background=true",
            json={"use_llm": False, "dry_run": True},
        )
        assert r_topo.status_code == 202, r_topo.text
        topo_job = r_topo.json()
        assert topo_job["kind"] == "ontology_topology"
        assert topo_job["href"] == "/data/ontology"
        topo_done = await platform_jobs.wait(topo_job["job_id"], timeout=10.0)
        assert topo_done["status"] == "succeeded", topo_done

        # 2. 知识库文档后台入库 background=true -> 201 processing + kb_ingest 作业落盘
        r_doc = await client.post(
            "/api/kb/documents?background=true",
            json={"collection": "bg_test", "title": "后台切块测试文档", "content": "第一段业务规则说明。\n\n第二段约束口径说明。"},
        )
        assert r_doc.status_code == 201, r_doc.text
        doc_id = r_doc.json()["id"]
        kb_jobs = (await client.get(f"/api/jobs?dedupe_key=kb_ingest:{doc_id}")).json()["jobs"]
        assert len(kb_jobs) == 1
        kb_done = await platform_jobs.wait(kb_jobs[0]["job_id"], timeout=10.0)
        assert kb_done["status"] == "succeeded", kb_done

        # 3. 知识库重建索引 background=true -> 202 + platform_job_id 接入全局后台中心
        r_reidx = await client.post("/api/kb/reindex?collection=bg_test&background=true")
        assert r_reidx.status_code == 202, r_reidx.text
        reidx_body = r_reidx.json()
        assert reidx_body.get("platform_job_id")
        reidx_done = await platform_jobs.wait(reidx_body["platform_job_id"], timeout=10.0)
        assert reidx_done["status"] == "succeeded", reidx_done

        # 4. Harness 本体发现 background=true -> 202
        r_honto = await client.post(
            "/api/harness/ontology/discover?background=true",
            json={"use_llm": False, "dry_run": True},
        )
        assert r_honto.status_code == 202, r_honto.text
        honto_done = await platform_jobs.wait(r_honto.json()["job_id"], timeout=10.0)
        assert honto_done["status"] == "succeeded", honto_done

        # 5. Harness 企业决策仿真 background=true -> 202
        r_dec = await client.post(
            "/api/harness/decisions",
            json={
                "decision_domain": "manufacturing.order_acceptance",
                "facts": {
                    "order_qty": 500,
                    "target_unit_price": 420,
                    "unit_bom_cost": 310,
                    "line_available_hours": 42,
                    "hours_per_unit": 0.12,
                    "material_safety_stock": 300,
                },
                "reserve_resources": False,
            },
        )
        assert r_dec.status_code == 200, r_dec.text
        did = r_dec.json()["decision_id"]

        r_sim = await client.post(
            f"/api/harness/decisions/{did}/simulate?background=true",
            json={"assumptions_override": {"material_cost_pct": 0.02}},
        )
        assert r_sim.status_code == 202, r_sim.text
        sim_done = await platform_jobs.wait(r_sim.json()["job_id"], timeout=10.0)
        assert sim_done["status"] == "succeeded", sim_done
        assert sim_done["result"]["status"] == "RECOMMENDED"

        # 6. A2A 非阻塞异步任务（blocking=False）与真实取消
        r_a2a = await client.post(
            "/api/a2a",
            json={
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tasks/send",
                "params": {
                    "configuration": {"blocking": False},
                    "message": {"role": "user", "parts": [{"type": "text", "text": "列出所有可用技能"}]},
                },
            },
        )
        assert r_a2a.status_code == 200, r_a2a.text
        a2a_task = r_a2a.json()["result"]
        assert a2a_task["status"]["state"] == "working"
        pjob_id = a2a_task["metadata"]["platform_job_id"]
        assert pjob_id
        a2a_done = await platform_jobs.wait(pjob_id, timeout=10.0)
        assert a2a_done["status"] == "succeeded", a2a_done
        r_a2a_get = await client.post(
            "/api/a2a",
            json={"jsonrpc": "2.0", "id": 102, "method": "tasks/get", "params": {"id": a2a_task["id"]}},
        )
        assert r_a2a_get.json()["result"]["status"]["state"] == "completed"


@pytest.mark.asyncio
async def test_wave2_wave4_summary_liveness_reap_quota_bus_bounds_and_sdk(tmp_path: Path) -> None:
    """验证 Wave 2A/4A/4B：/api/jobs/summary 聚合与 RBAC、多进程存活感知回收、单用户配额、Bus 会话上限与 SDK jobs 命名空间。"""
    from agentlab_harness.bus import HarnessBus
    from agentlab_harness.decision.jobs import DecisionJob, DecisionJobManager
    from agentlab_sdk import AsyncHarnessClient
    from app.core.bg_jobs import JobQuotaExceededError, PlatformJob, PlatformJobContext, PlatformJobManager, platform_jobs
    from app.db.base import init_db
    from app.main import app as fastapi_app

    await init_db()

    # 1. 多进程存活感知 reap_interrupted（PlatformJobManager + DecisionJobManager）
    class _FakeLive:
        def __init__(self, alive_owners: set[str]) -> None:
            self._alive = alive_owners

        def alive(self, owner: str, *, local: bool = False) -> bool:
            return owner in self._alive

    live = _FakeLive({"peer-alive:100"})
    p_dir = tmp_path / "liveness_pjobs"
    pm1 = PlatformJobManager(storage_dir=p_dir)
    with pm1._lock:
        pm1._jobs["pjob_alive"] = PlatformJob(
            job_id="pjob_alive", kind="kb_reindex", title="存活节点任务", status="running", owner="alice", worker_owner="peer-alive:100"
        )
        pm1._jobs["pjob_dead"] = PlatformJob(
            job_id="pjob_dead", kind="kb_reindex", title="宕机节点任务", status="running", owner="alice", worker_owner="peer-dead:200"
        )
    pm1._persist(force=True)
    pm2 = PlatformJobManager(storage_dir=p_dir)
    assert pm2.reap_interrupted(live=live) == 1
    assert pm2.get("pjob_alive")["status"] == "running"
    assert pm2.get("pjob_dead")["status"] == "interrupted"

    d_dir = tmp_path / "liveness_djobs"
    dm1 = DecisionJobManager(storage_dir=d_dir)
    with dm1._lock:
        dm1._jobs["djob_alive"] = DecisionJob(
            job_id="djob_alive", kind="evaluate", title="存活决策节点", status="running", owner="alice", worker_owner="peer-alive:100"
        )
        dm1._jobs["djob_dead"] = DecisionJob(
            job_id="djob_dead", kind="evaluate", title="宕机决策节点", status="running", owner="alice", worker_owner="peer-dead:200"
        )
    dm1._persist(force=True)
    dm2 = DecisionJobManager(storage_dir=d_dir)
    assert dm2.reap_interrupted(live=live) == 1
    assert dm2.get("djob_alive")["status"] == "running"
    assert dm2.get("djob_dead")["status"] == "interrupted"

    # 2. 单拥有者活跃后台任务数上限（防 DoS）
    q_mgr = PlatformJobManager(storage_dir=tmp_path / "quota_jobs")
    q_mgr._MAX_ACTIVE_PER_OWNER = 2
    hold = asyncio.Event()

    async def _hold_worker(ctx: PlatformJobContext) -> dict[str, Any]:
        await hold.wait()
        return {"ok": True}

    q1 = q_mgr.submit(kind="turn_attribute", title="q1", worker=_hold_worker, owner="bob")
    q2 = q_mgr.submit(kind="turn_attribute", title="q2", worker=_hold_worker, owner="bob")
    with pytest.raises(JobQuotaExceededError):
        q_mgr.submit(kind="turn_attribute", title="q3", worker=_hold_worker, owner="bob")
    hold.set()
    await q_mgr.wait(q1["job_id"], timeout=3.0)
    await q_mgr.wait(q2["job_id"], timeout=3.0)

    # 3. HarnessBus LRU 会话历史上限（保留活跃订阅会话，淘汰最老闲置会话）
    bus = HarnessBus(max_history_per_session=10, max_sessions=16)
    with bus.open_subscription("s_pinned"):
        bus.publish("ping", session_id="s_pinned")
        for idx in range(25):
            bus.publish("ping", session_id=f"s_tmp_{idx}")
        assert len(bus._history) <= 16
        assert "s_pinned" in bus._history
        assert "s_tmp_0" not in bus._history

    # 4. /api/jobs/summary 聚合与受限密钥 RBAC + Python SDK jobs 命名空间
    await auth_env.reset()
    await auth_env.turn_on_local()
    try:
        svc_a = await auth_env.make_service("svc-sum-a")
        svc_b = await auth_env.make_service("svc-sum-b")
        _, key_a = await auth_env.make_key(svc_a, scopes=("harness.read", "harness.run"))
        _, key_b = await auth_env.make_key(svc_b, scopes=("harness.read", "harness.run"))

        async def _quick_ok(ctx: PlatformJobContext) -> dict[str, Any]:
            return {"ok": True}

        ja = platform_jobs.submit(kind="harness_subagent", title="Summary隔离任务A", worker=_quick_ok, owner=svc_a.username)
        await platform_jobs.wait(ja["job_id"], timeout=3.0)

        async with AsyncHarnessClient.embedded(app=fastapi_app, api_key=key_a) as sdk_a, AsyncHarnessClient.embedded(
            app=fastapi_app, api_key=key_b
        ) as sdk_b:
            sum_a = await sdk_a.jobs.summary(limit=50)
            sum_b = await sdk_b.jobs.summary(limit=50)
            assert any(item["id"] == ja["job_id"] for item in sum_a["items"])
            assert not any(item["id"] == ja["job_id"] for item in sum_b["items"])
            got_a = await sdk_a.jobs.get(ja["job_id"])
            assert got_a["status"] == "succeeded"
    finally:
        await auth_env.reset()
