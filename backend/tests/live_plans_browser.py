"""Real browser plans with isolated uploaded workbooks. No static fake API responses."""
import asyncio
import os
from pathlib import Path
import socket

from fastapi import FastAPI
import pytest
import uvicorn

from app.main import app
from app.web import mount_web
from tests.live_plan_api import add_model
from tests.test_attribution_plans import prepare
from tests.test_plan_worker import watch
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("scene,title,kind,unit", [
    ("retail", "零售销售额", "sum", "元"),
    ("subscription", "订阅月活", "distinct_count", "人"),
    ("support", "客服评分", "weighted_average", "分"),
])
async def test_plan_browser(iso_env, scene, title, kind, unit, tmp_path):
    session, client, _ = iso_env
    key, _ = await prepare(client, title, kind, unit)
    monitor = await watch(client, key, direction="up" if scene == "subscription" else "down")
    await add_model(session)
    root = Path(__file__).resolve().parents[2]
    out = Path(os.getenv("AGENTLAB_PLAN_UI_OUT", tmp_path)) / scene
    out.mkdir(parents=True, exist_ok=True)
    static = FastAPI()
    mount_web(static, Path(os.environ["AGENTLAB_PLAN_UI_DIST"]).resolve())

    async def local(scope, receive, send):
        target = app if scope["path"].startswith("/api/") else static
        await target(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(local, lifespan="off", access_log=False, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(480):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.05)
                check = await asyncio.create_subprocess_exec(
                    "node", str(root / "scripts/check-plans.mjs"), str(sock.getsockname()[1]), str(out), scene, key,
                    monitor["id"],
                    cwd=root,
                )
                try:
                    assert await check.wait() == 0
                finally:
                    if check.returncode is None:
                        check.terminate()
                        await check.wait()
        finally:
            server.should_exit = True
            await task
