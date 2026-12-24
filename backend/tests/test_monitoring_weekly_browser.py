"""Open a busy supervisor's weekly report, find a carried issue and download the report."""
import asyncio
import os
from pathlib import Path
import socket

from fastapi import FastAPI
import pytest
import uvicorn

from app.db.base import SessionLocal
from app.db.models_monitoring import MetricIncident
from app.main import app
from app.web import mount_web
from tests.test_observation_revisions import C, watch_case  # noqa: F401


@pytest.mark.skipif(not os.getenv("AGENTLAB_WEEKLY_DIST"), reason="requires built frontend and Chrome")
async def test_weekly_last_page_and_download(watch_case, tmp_path, monkeypatch):
    from tests.test_monitoring_user_journeys import fill_weekly_history
    await watch_case.tick(C)
    first = await watch_case.incident()
    await fill_weekly_history(first, 200, 21)
    root = Path(__file__).resolve().parents[2]
    out = Path(os.getenv("AGENTLAB_WEEKLY_OUT", tmp_path))
    out.mkdir(parents=True, exist_ok=True)
    static = FastAPI()

    @static.post("/test-only/outage/" + first.id)
    async def interrupt_next_check():
        from app.monitoring import worker
        attempts = []

        async def unavailable(*args, **kwargs):
            attempts.append(kwargs["target_period"])
            raise RuntimeError("scheduled check interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(worker, "execute_watch_check", unavailable)
            for hour in range(8, 13):
                await watch_case.tick("2026-12-02", hour)
        assert attempts == [C, C, C]
        return {"pending": C}

    @static.post("/test-only/next-day/" + first.id)
    async def publish_next_day():
        from tests.test_watch_gap_coverage import add_third_low_period
        async with SessionLocal() as session:
            before = await session.get(MetricIncident, first.id)
        assert before.resolution_state == "rejected" and before.latest_period == first.latest_period
        # Let pending browser reads release their SQLite locks during the write.
        await asyncio.to_thread(add_third_low_period, watch_case)
        await watch_case.tick("2026-12-02", 14)
        async with SessionLocal() as session:
            after = await session.get(MetricIncident, first.id)
        assert after.latest_period == C
        return {"id": after.id}

    mount_web(static, Path(os.environ["AGENTLAB_WEEKLY_DIST"]).resolve())

    async def local(scope, receive, send):
        await (app if scope["path"].startswith("/api/") else static)(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(local, lifespan="off", access_log=False, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                assert not task.done()
                await asyncio.sleep(0.05)
            check = await asyncio.create_subprocess_exec(
                "node", str(root / "scripts/check-monitoring-weekly.mjs"), str(sock.getsockname()[1]),
                str(out), first.id, cwd=root)
            try:
                assert await asyncio.wait_for(check.wait(), timeout=90) == 0
            finally:
                if check.returncode is None:
                    check.terminate()
                    await check.wait()
        finally:
            server.should_exit = True
            await task
