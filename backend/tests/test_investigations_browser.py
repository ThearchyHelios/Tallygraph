"""Exercise the live investigation routes against a disposable report and Chromium."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import socket

from fastapi import FastAPI
import pytest
import uvicorn

from app.db import base
from app.db.models import DataSource
from app.main import app
from app.web import mount_web
from tests.test_monitoring_facts import diagnosis
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.mark.skipif(not os.getenv("AGENTLAB_INVESTIGATION_DIST"), reason="requires static UI and local Chromium")
@pytest.mark.asyncio
async def test_chromium_investigation(watch_source, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    _, client, source, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    root = Path(__file__).resolve().parents[2]
    out = Path(os.getenv("AGENTLAB_INVESTIGATION_OUT", tmp_path))
    out.mkdir(parents=True, exist_ok=True)
    static = FastAPI()

    @static.post("/test-only/revoke")
    async def revoke():
        async with base.SessionLocal() as db:
            row = await db.get(DataSource, source)
            row.enabled = False
            await db.commit()
        return {"disabled": True}

    mount_web(static, Path(os.environ["AGENTLAB_INVESTIGATION_DIST"]).resolve())

    async def local(scope, receive, send):
        target = app if scope["path"].startswith("/api/") else static
        await target(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(local, lifespan="off", access_log=False, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                assert not task.done()
                await asyncio.sleep(0.05)
            check = await asyncio.create_subprocess_exec(
                "node", str(root / "scripts/check-investigations.mjs"), str(sock.getsockname()[1]), str(out), run, cwd=root)
            try:
                assert await asyncio.wait_for(check.wait(), timeout=90) == 0
            except TimeoutError:
                check.terminate()
                await check.wait()
                raise
        finally:
            server.should_exit = True
            await task
