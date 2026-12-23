"""Build the UI and set AGENTLAB_MODELING_DIST to its output directory to run in Chrome."""
import asyncio
from datetime import timedelta
import os
from pathlib import Path
import socket
import sqlite3

from fastapi import FastAPI
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
import uvicorn

from app.data.engine import engines
from app.db.base import utcnow
from app.db.models import DataSource
from app.db.models_modeling import ModelingWorkspace
from app.main import app
from app.web import mount_web
from tests.appdb import isolated_sqlite_app_db


async def _run_browser(out, source_id, draft, *, script="check-modeling-sources.mjs"):
    root = Path(__file__).resolve().parents[2]
    static = FastAPI()
    mount_web(static, Path(os.environ["AGENTLAB_MODELING_DIST"]).resolve())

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
                "node", str(root / "scripts" / script), str(sock.getsockname()[1]),
                str(out), source_id, str(draft), cwd=root,
            )
            try:
                assert await asyncio.wait_for(check.wait(), timeout=90) == 0
            except TimeoutError:
                check.terminate()
                await check.wait()
                raise
        finally:
            server.should_exit = True
            await task


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
async def test_saved_oracle_and_new_draft_are_independent(tmp_path, monkeypatch):
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp_path))
    out.mkdir(parents=True, exist_ok=True)
    draft = tmp_path / "draft.db"
    conn = sqlite3.connect(draft)
    try:
        conn.execute("CREATE TABLE draft_only (value INTEGER)")
    finally:
        conn.close()

    # Keep the real Oracle configuration checks, endpoints, background job and cache.
    # Only the engine is local. A TEMP view handles SELECT 1 FROM DUAL without
    # appearing as a business table. Dictionary lookup falls back to Inspector.
    live = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with live.begin() as db:
            await db.exec_driver_sql("CREATE TEMP VIEW DUAL AS SELECT 1")
            await db.exec_driver_sql("CREATE TABLE yf_orders (order_id INTEGER, amount_due REAL)")
            await db.exec_driver_sql("CREATE TABLE yf_shipments (shipment_id INTEGER)")
        async with isolated_sqlite_app_db(tmp_path) as session:
            before = utcnow() - timedelta(days=1)
            source = DataSource(
                name="yf", kind="oracle", host="yf.invalid", port=1521, username="reader",
                options={"service_name": "YF_TEST"}, readonly=True, schema_synced_at=before,
                schema_cache={"tables": {"yf_orders": {"columns": [{"name": "order_id", "type": "INTEGER"}]}}},
            )
            session.add(source)
            await session.commit()

            async def local_engine(row):
                assert row.id == source.id and row.kind == "oracle" and row.database is None
                return live

            monkeypatch.setattr(engines, "get", local_engine)
            await _run_browser(out, source.id, draft)

            await session.refresh(source)
            assert source.last_check["ok"]
            assert source.schema_synced_at.replace(tzinfo=None) > before.replace(tzinfo=None)
            assert set(source.schema_cache["tables"]) == {"yf_orders", "yf_shipments"}
            assert list(await session.scalars(select(DataSource.id))) == [source.id]
            assert list(await session.scalars(select(ModelingWorkspace.source_ids))) == [[source.id], [source.id]]
    finally:
        await live.dispose()
