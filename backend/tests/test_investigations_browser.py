"""Exercise the live investigation routes against a disposable report and Chromium."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import socket
from uuid import uuid4

from fastapi import FastAPI
import pytest
import uvicorn

from app.db import base
from app.db.models import DataSource
from app.main import app
from app.web import mount_web
from tests.fakes import auth_env
from tests.test_monitoring_facts import diagnosis
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.fixture(params=["off", "builder"])
async def browser_actor(request, watch_source):
    _, client, source, key = watch_source
    if request.param == "off":
        yield client, source, key, ""
        return
    password = uuid4().hex
    admin = await auth_env.turn_on_local("manager", uuid4().hex)
    try:
        await auth_env.make_user("investigator", "builder", password)
        login = await client.post("http://test/api/auth/login", json={"username": "investigator", "password": password})
        assert login.status_code == 200
        yield client, source, key, password
    finally:
        await admin.aclose()
        await auth_env.reset()


@pytest.mark.skipif(not os.getenv("AGENTLAB_INVESTIGATION_DIST"), reason="requires static UI and local Chromium")
@pytest.mark.asyncio
async def test_chromium_investigation(browser_actor, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    client, source, key, password = browser_actor
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    root = Path(__file__).resolve().parents[2]
    out = Path(os.getenv("AGENTLAB_INVESTIGATION_OUT", tmp_path))
    if password:
        out = out / "builder"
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
                "node", str(root / "scripts/check-investigations.mjs"), str(sock.getsockname()[1]), str(out), run,
                cwd=root, env={**os.environ, "INVESTIGATION_TEST_PASSWORD": password})
            try:
                assert await asyncio.wait_for(check.wait(), timeout=90) == 0
            except TimeoutError:
                check.terminate()
                await check.wait()
                raise
        finally:
            server.should_exit = True
            await task
