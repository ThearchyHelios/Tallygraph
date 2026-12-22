"""Isolated Chromium journey. Set AGENTLAB_CASES_BROWSER_DIST to the built frontend to opt in."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import socket
from uuid import uuid4

from fastapi import FastAPI
import pytest
import uvicorn

from app.main import app
from app.web import mount_web
from tests.fakes import auth_env
from tests.test_monitoring_cases import reviewed_source, watch_case  # noqa: F401


@pytest.mark.skipif(not os.getenv("AGENTLAB_CASES_BROWSER_DIST"), reason="requires a frontend build and local Chromium")
async def test_local_review_in_chromium(reviewed_source, tmp_path):
    case, inc, actor = reviewed_source
    root = Path(__file__).resolve().parents[2]
    out = Path(os.getenv("AGENTLAB_CASES_BROWSER_OUT", tmp_path))
    out.mkdir(exist_ok=True, parents=True)
    static = FastAPI()
    mount_web(static, Path(os.environ["AGENTLAB_CASES_BROWSER_DIST"]).resolve())

    async def local(scope, receive, send):
        target = app if scope["path"].startswith("/api/") else static
        await target(scope, receive, send)

    password = uuid4().hex
    admin = await auth_env.turn_on_local("manager", password)
    try:
        await auth_env.make_user(actor, "builder", password)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(local, lifespan="off", access_log=False, log_level="error"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    assert not task.done()
                    await asyncio.sleep(0.05)
                check = await asyncio.create_subprocess_exec(
                    "node", str(root / "scripts/check-monitoring-cases.mjs"), str(sock.getsockname()[1]),
                    str(out), actor, inc.latest_diagnosis_run_id, cwd=root,
                    env={**os.environ, "CASE_TEST_PASSWORD": password},
                )
                try:
                    assert await asyncio.wait_for(check.wait(), timeout=120) == 0
                except TimeoutError:
                    check.terminate()
                    await check.wait()
                    raise
            finally:
                server.should_exit = True
                await task
    finally:
        await admin.aclose()
        await auth_env.reset()
