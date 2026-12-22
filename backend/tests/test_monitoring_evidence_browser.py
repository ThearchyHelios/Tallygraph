"""Read the browser response back against the immutable report and independent score."""
import asyncio
import json
from hashlib import sha256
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


@pytest.mark.skipif(not os.getenv("AGENTLAB_EVIDENCE_DIST"), reason="requires static UI and local Chromium")
@pytest.mark.asyncio
async def test_chromium_claim_trace_and_revocation(watch_source, tmp_path):
    from app.core.artifact_store import load, put_json
    from app.db.models import Run
    from app.monitoring.summary_audit import score_final_summary

    session, client, source, key = watch_source
    response = await diagnosis(client, key)
    run = response["diagnosis_run_id"]
    legacy = base.new_id()
    session.add(Run(id=legacy, workflow_id=None, status="succeeded", origin_kind="monitoring_check"))
    await session.commit()
    await put_json({"diagnosis_run_id": legacy, "metric_key": key, "metric_name": "历史样例",
                    "scope": response["scope"], "summary_markdown": "旧读数 62.22%"},
                   kind="diagnosis_report", run_id=legacy, node_id="agent1")
    root = Path(__file__).resolve().parents[2]
    out = Path(os.getenv("AGENTLAB_EVIDENCE_OUT", tmp_path))
    out.mkdir(parents=True, exist_ok=True)
    static = FastAPI()

    @static.post("/test-only/revoke")
    async def revoke():
        async with base.SessionLocal() as db:
            row = await db.get(DataSource, source)
            row.enabled = False
            await db.commit()
        return {"disabled": True}

    mount_web(static, Path(os.environ["AGENTLAB_EVIDENCE_DIST"]).resolve())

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
                "node", str(root / "scripts/check-monitoring-evidence.mjs"), str(sock.getsockname()[1]), str(out), run, legacy, cwd=root)
            try:
                assert await asyncio.wait_for(check.wait(), timeout=90) == 0
            except TimeoutError:
                check.terminate()
                await check.wait()
                raise
        finally:
            server.should_exit = True
            await task

    view = json.loads((out / "display.json").read_text())
    original = load(response["report_artifact"])
    score = score_final_summary(original)
    assert view["run"] == run and view["revision"] == original["report_revision"]
    assert score["body_valid"] and view["summary_markdown"].encode() == original["summary_markdown"].encode()
    assert sha256(view["summary_markdown"].encode()).hexdigest() == score["summary_sha256"]
