"""Two empty, synthetic workspaces. Each uses its own server, accounts and browser."""
import asyncio
import os
from pathlib import Path
import socket
from uuid import uuid4

from fastapi import FastAPI
from openpyxl import load_workbook
import pytest
from sqlalchemy import update
import uvicorn

from app.db import base
from app.db.models import DataSource
from app.main import app
from app.web import mount_web
from tests.appdb import isolated_sqlite_app_db
from tests.fakes import auth_env


@pytest.mark.skipif(not os.getenv("AGENTLAB_SCENARIO_DIST"), reason="needs a frontend build and Chromium")
@pytest.mark.asyncio
@pytest.mark.parametrize("scene", ["mfg8", "logistics", "mfg_scrap8"])
async def test_scenarios_from_empty_workspace(tmp_path, monkeypatch, scene):
    monkeypatch.setenv("AGENTLAB_MONITORING_SCENARIOS", "1")
    root = Path(__file__).resolve().parents[2]
    out = Path(os.getenv("AGENTLAB_SCENARIO_OUT", tmp_path)) / scene
    out.mkdir(parents=True, mode=0o700)
    token = uuid4().hex
    static = FastAPI()

    @static.get("/test-only/" + token)
    async def fixture():
        return {"fixture": "monitoring-scenarios", "scene": scene}

    @static.post("/test-only/" + token + "/adjust-scrap")
    async def adjust_scrap():
        # Edit the two actual downloads just like a site preparing a new daily workbook.
        assert scene == "mfg_scrap8"
        for name, sheet, date_col, old, new in [
            ("synthetic_data", "mfg_scrap_log", 0, 4, 8),
            ("reference_answers", None, 1, 62.22, 60.0),
        ]:
            path = out / f"mfg_teep_{name}.xlsx"
            book = load_workbook(path)
            rows = (book[sheet] if sheet else book.active).iter_rows(min_row=2)
            cell, = [row[4] for row in rows if [row[i].value for i in (date_col, 2, 3)]
                     == ["2026-11-30", "F01", "L01"]]
            assert round(cell.value, 2) == old
            cell.value = new
            book.save(path)
        return {"edited": 2}

    @static.post("/test-only/" + token + "/revoke")
    async def revoke():
        async with base.SessionLocal() as db:
            result = await db.execute(update(DataSource).values(enabled=False))
            await db.commit()
            return {"disabled": result.rowcount}

    mount_web(static, Path(os.environ["AGENTLAB_SCENARIO_DIST"]).resolve())

    async def local(scope, receive, send):
        target = app if scope["path"].startswith("/api/") else static
        await target(scope, receive, send)

    async with isolated_sqlite_app_db(tmp_path):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(local, lifespan="off", access_log=False, log_level="error"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    assert not task.done()
                    await asyncio.sleep(0.05)
                check = await asyncio.create_subprocess_exec(
                    "node", str(root / "scripts/check-monitoring-scenarios.mjs"), str(sock.getsockname()[1]),
                    str(out), scene, cwd=root, env={**os.environ, "SCENARIO_FIXTURE": token},
                )
                try:
                    assert await asyncio.wait_for(check.wait(), timeout=240) == 0
                except TimeoutError:
                    check.terminate()
                    await check.wait()
                    raise
            finally:
                server.should_exit = True
                await task
                await auth_env.reset()
